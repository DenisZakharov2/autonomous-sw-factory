"""Parallel `s4_build` tasks in one git worktree per task.

The journal and `state.json` stay single-writer: workers only write files in
their own worktree, and the runtime merges and submits them sequentially after
all workers have finished.  A worktree is a copy of the run's product tree at
a base commit; the control plane (`state.json`, `blackbox.jsonl`, usage,
evidence) is never copied into it.

The merge is deliberately a file copy with a base-hash check, not a `git
merge`.  Tasks are required to have disjoint `Allowed Files`, so a content
conflict means someone wrote outside the declared scope; in that case every
file copied by the batch is restored and the task is not submitted.
"""
from __future__ import annotations

import copy
import os
import shutil
import stat
import subprocess
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..config import load_pipeline, load_run_artifacts, project_root
from ..engine import _task_work_order, submit_work, task_claim
from ..errors import FactoryError
from ..paths import validate_task_id, write_bytes_nofollow
from ..state import load_state
from .base import ExecutionResult, Executor, RunContext, RuntimeFailure, safe_write_text
from .guard import Fingerprint
from .loop import _context_limit_tokens, _estimate_prompt_tokens
from .prompt import build_prompt
from .staging import (
    IGNORED_DIR_NAMES,
    IGNORED_FILE_SUFFIXES,
    MAX_PROMOTE_BYTES,
    MAX_PROMOTE_FILES,
    PreparedStaging,
    _force_rmtree,
    _read_regular,
    staging_root,
)
from .staging import (
    cleanup as cleanup_staging,
)
from .staging import (
    promote as promote_staging,
)

# Trees that must never enter a seed repository: the control plane, previous
# worktrees, VCS metadata and generated mirrors.
SKIP_TOP_LEVEL = {
    "runtime",
    "checks",
    ".git",
    ".archive",
    "state.json",
    "blackbox.jsonl",
    "blackbox.lock",
    "idea.md",
    "AUDIT_TRAIL.md",
    "checkpoint.json",
    "backups",
}
SKIP_ANYWHERE = set(IGNORED_DIR_NAMES)
GIT_TIMEOUT_S = 60


# Командная строка Git имеет приоритет над хост-конфигом (GIT_CONFIG_GLOBAL,
# ~/.gitconfig): autocrlf, gpgsign, hooksPath и excludesFile со стороны хоста
# не должны влиять на коммит базы, worktree и слияние прогона.
_GIT_FORCE_HOST_CONFIG_IGNORE = (
    "-c", "core.autocrlf=false",
    "-c", "core.safecrlf=false",
    "-c", "commit.gpgsign=false",
    "-c", f"core.hooksPath={os.devnull}",
    "-c", "core.excludesFile=",
)


def _run_git(
    repo: Path, *args: str, text: bool = True
) -> subprocess.CompletedProcess[Any]:
    try:
        return subprocess.run(
            ["git", "-C", str(repo), *_GIT_FORCE_HOST_CONFIG_IGNORE, *args],  # noqa: S607
            capture_output=True,
            text=text,
            check=False,
            timeout=GIT_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeFailure(
            f"git {' '.join(args)} timed out after {GIT_TIMEOUT_S}s in {repo}"
        ) from exc


def _git(repo: Path, *args: str) -> str:
    completed = _run_git(repo, *args)
    if completed.returncode != 0:
        raise RuntimeFailure(
            f"git {' '.join(args)} failed in {repo}: {completed.stderr.strip()[-800:]}"
        )
    return completed.stdout


def _is_within(path: Path, parent: Path) -> bool:
    resolved = path.resolve()
    root = parent.resolve()
    return resolved == root or root in resolved.parents


def normalise_allowed(path: str) -> str:
    """A run-relative POSIX path, with no escape and no leading `./`."""
    raw = str(path).strip().strip("`").replace("\\", "/")
    while raw.startswith("./"):
        raw = raw[2:]
    if not raw or raw.startswith("/"):
        raise RuntimeFailure(f"Allowed Files entry must be run-relative: {path!r}")
    is_dir = raw.endswith("/")
    parts = [part for part in raw.split("/") if part not in {"", "."}]
    if not parts:
        raise RuntimeFailure(f"Allowed Files entry must not be empty: {path!r}")
    if any(part == ".." for part in parts):
        raise RuntimeFailure(f"Allowed Files entry escapes the run: {path!r}")
    normalised = "/".join(parts)
    return f"{normalised}/" if is_dir else normalised


def _entry_is_dir(entry: str) -> bool:
    return entry.endswith("/")


def paths_overlap(left: str, right: str) -> bool:
    """True when two Allowed Files entries can touch the same file."""
    a = normalise_allowed(left).rstrip("/")
    b = normalise_allowed(right).rstrip("/")
    if a == b:
        return True
    return a.startswith(b + "/") or b.startswith(a + "/")


def _reject_symlink_chain(root: Path, candidate: Path) -> None:
    """Refuse any symlink in the path from root to candidate.

    Both leaf symlinks and intermediate directory symlinks are blocked.
    """
    rel_parts = candidate.relative_to(root).parts
    probe = root
    for part in rel_parts:
        probe = probe / part
        if probe.is_symlink():
            raise RuntimeFailure(f"refusing symlink in worktree merge path: {probe}")


def parallel_conflicts(tasks: list[dict[str, Any]]) -> list[str]:
    """Pairs of tasks whose Allowed Files intersect, with the shared path."""
    conflicts: list[str] = []
    for index, left in enumerate(tasks):
        for right in tasks[index + 1 :]:
            for a in left.get("allowed_files") or []:
                for b in right.get("allowed_files") or []:
                    if paths_overlap(str(a), str(b)):
                        conflicts.append(
                            f"{left['task_id']} and {right['task_id']} both declare "
                            f"{normalise_allowed(str(a))}"
                        )
                        break
                else:
                    continue
                break
    return conflicts


def _copy_run_tree(source: Path, destination: Path) -> None:
    """Copy the product tree without the control plane or symlinks."""
    destination.mkdir(parents=True, exist_ok=True)
    for root, dirs, files in os.walk(source):
        current = Path(root)
        relative = current.relative_to(source)
        if not relative.parts:
            dirs[:] = [name for name in dirs if name not in SKIP_TOP_LEVEL and name not in SKIP_ANYWHERE]
        else:
            dirs[:] = [name for name in dirs if name not in SKIP_ANYWHERE]
        target_dir = destination / relative
        target_dir.mkdir(parents=True, exist_ok=True)
        for name in files:
            if relative.parts == () and name in SKIP_TOP_LEVEL:
                continue
            source_file = current / name
            if source_file.is_symlink() or not source_file.is_file():
                continue
            shutil.copy2(source_file, target_dir / name)


def _rebase_order(order: dict[str, Any], run_dir: Path, worktree: Path) -> dict[str, Any]:
    """Point the order's resolved paths at the worktree, keeping display paths."""
    scoped = copy.deepcopy(order)
    for spec in scoped.get("artifacts") or []:
        raw = str(spec.get("resolved_path") or spec.get("path") or "")
        if not raw or spec.get("root"):
            continue
        candidate = Path(raw)
        if candidate.is_absolute():
            try:
                relative = candidate.relative_to(run_dir)
            except ValueError:
                # A root artifact is handled by the main runtime, not a worker.
                continue
        else:
            relative = candidate
        spec["resolved_path"] = str(worktree / relative)
    return scoped


def _scope_order_to_task(order: dict[str, Any], task: dict[str, Any]) -> dict[str, Any]:
    """Drop stage artifacts owned by other roles.

    The sandbox opens every directory in the order writable.  A task order
    carries the whole stage, so `product/tests/` (owned by the QA role) would
    be writable for a developer task even though it is outside `Allowed
    Files`.  Filtering the order is what keeps the sandbox to one task's scope.
    """
    owner = str(task["owner"])
    scoped = copy.deepcopy(order)
    scoped["artifacts"] = [
        spec
        for spec in order.get("artifacts") or []
        if spec.get("per_task") or str(spec.get("owner") or "") in {"", owner}
    ]
    scoped["pending_artifacts"] = [
        item
        for item in order.get("pending_artifacts") or []
        if str(item.get("owner") or "") in {"", owner}
    ]
    return scoped


@dataclass(slots=True)
class TaskOutcome:
    task_id: str
    ok: bool
    changed: list[str] = field(default_factory=list)
    error: str | None = None
    usage: dict[str, Any] = field(default_factory=dict)
    seconds: float = 0.0
    prompt_chars: int = 0
    transcript: str | None = None
    worktree: str | None = None
    role: str | None = None


@dataclass(slots=True)
class ParallelBatch:
    tasks: list[str]
    outcomes: list[TaskOutcome]
    merged: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return any(item.ok for item in self.outcomes)

    @property
    def all_ok(self) -> bool:
        return all(item.ok for item in self.outcomes)


class WorktreeWorkspace:
    """A seed repository plus one detached worktree per task."""

    def __init__(self, run_dir: Path) -> None:
        self.run_dir = run_dir.resolve()
        self.base = self.run_dir / "runtime" / "worktrees"
        self.seed = self.base / "seed"
        self.trees = self.base / "trees"
        self.commit = ""
        self._created: list[Path] = []

    def prepare(self) -> None:
        if shutil.which("git") is None:
            raise RuntimeFailure("parallel worktrees need git, which is not installed")
        self.cleanup()
        self.base.mkdir(parents=True, exist_ok=True)
        self.seed.mkdir(parents=True, exist_ok=True)
        _copy_run_tree(self.run_dir, self.seed)
        _git(self.seed, "init", "-q")
        _git(self.seed, "config", "user.email", "factory@localhost")
        _git(self.seed, "config", "user.name", "factory runtime")
        # The host git config (gpgsign, autocrlf, global hooks/excludes) must
        # not change what a worktree commit and merge compare.
        _git(self.seed, "config", "commit.gpgsign", "false")
        _git(self.seed, "config", "core.autocrlf", "false")
        _git(self.seed, "config", "core.safecrlf", "false")
        _git(self.seed, "config", "core.hooksPath", os.devnull)
        _git(self.seed, "config", "core.excludesFile", "")
        _git(self.seed, "add", "-A")
        _git(
            self.seed,
            "commit",
            "-q",
            "--no-gpg-sign",
            "--allow-empty",
            "-m",
            "factory worktree base",
        )
        self.commit = _git(self.seed, "rev-parse", "HEAD").strip()

    def create(self, task_id: str) -> Path:
        validate_task_id(task_id)
        path = (self.trees / task_id).resolve()
        if not _is_within(path, self.trees.resolve()):
            raise RuntimeFailure(f"worktree path escapes trees directory: {task_id!r}")
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            _force_rmtree(path)
        _git(self.seed, "worktree", "add", "--detach", str(path), self.commit)
        self._created.append(path)
        return path

    def base_bytes(self, relative: str) -> bytes | None:
        completed = _run_git(self.seed, "show", f"{self.commit}:{relative}", text=False)
        if completed.returncode != 0:
            return None
        return completed.stdout

    def changes(self, worktree: Path) -> list[str]:
        output = _git(
            worktree,
            "-c",
            "core.quotePath=false",
            "status",
            "--no-renames",
            "--porcelain=v1",
            "-z",
            "--untracked-files=all",
        )
        changed: list[str] = []
        for entry in output.split("\0"):
            if len(entry) <= 3:
                continue
            raw = entry[3:]
            if not raw:
                continue
            parts = Path(raw).parts
            if any(part in IGNORED_DIR_NAMES for part in parts):
                continue
            if Path(raw).suffix in IGNORED_FILE_SUFFIXES:
                continue
            changed.append(raw)
        return sorted(dict.fromkeys(changed))

    def _allowed_entry_is_dir(self, entry: str) -> bool:
        if _entry_is_dir(entry):
            return True
        candidate = self.run_dir / entry
        return (
            candidate.is_dir()
            and not candidate.is_symlink()
            and not Path(entry).suffix
        )

    def merge_checks(
        self, task: dict[str, Any], worktree: Path, changed: list[str]
    ) -> list[tuple[Path, bytes | None, bytes | None]]:
        """Проверка всех изменений задачи перед любой записью.

        Возвращает (цель, базовый хеш, текущее содержимое) на каждую
        переменную.  Любой конфликт, выход за Allowed Files или
        недопустимый файл в worktree (симлинк, жёсткая ссылка, каталог,
        спецфайл, размер сверх лимита) выбрасывает RuntimeFailure до того,
        как в run_dir попадёт хотя бы один байт.
        """
        allowed = [normalise_allowed(item) for item in task.get("allowed_files") or []]
        deliverable = f"tasks/{task['task_id']}/deliverable.md"
        for relative in changed:
            normalised = normalise_allowed(relative)
            if normalised != deliverable and not any(
                normalised == entry.rstrip("/")
                or (
                    self._allowed_entry_is_dir(entry)
                    and normalised.startswith(entry.rstrip("/") + "/")
                )
                for entry in allowed
            ):
                raise RuntimeFailure(
                    f"task {task['task_id']} wrote outside Allowed Files: {normalised}"
                )

        checks: list[tuple[Path, bytes | None, bytes | None]] = []
        file_total = 0
        byte_total = 0
        for relative in changed:
            normalised = normalise_allowed(relative)
            source = worktree / normalised
            _reject_symlink_chain(worktree, source)
            if os.path.lexists(source):
                if file_total >= MAX_PROMOTE_FILES:
                    raise RuntimeFailure(
                        "партия promote слишком велика: "
                        f"больше {MAX_PROMOTE_FILES} файлов "
                        f"(лимит {MAX_PROMOTE_FILES} / {MAX_PROMOTE_BYTES})"
                    )
                remaining = MAX_PROMOTE_BYTES - byte_total
                if remaining < 0:
                    raise RuntimeFailure(
                        "партия promote слишком велика: "
                        f"{byte_total} байт (лимит {MAX_PROMOTE_BYTES})"
                    )
                payload = _read_regular(source, max_bytes=remaining)
                file_total += 1
                byte_total += len(payload)

            raw_target = self.run_dir / normalised
            _reject_symlink_chain(self.run_dir, raw_target)
            target = raw_target.resolve()
            if not _is_within(target, self.run_dir.resolve()):
                raise RuntimeFailure(f"merge target escapes the run: {target}")
            try:
                target_info = target.lstat()
            except FileNotFoundError:
                target_info = None
            if target_info is not None and not stat.S_ISREG(target_info.st_mode):
                raise RuntimeFailure(
                    f"worktree merge target is not a regular file: {normalised}"
                )
            current = _read_regular(target) if target_info is not None else None
            base = self.base_bytes(normalised)
            if base is None and current is not None:
                raise RuntimeFailure(
                    f"worktree merge conflict: {normalised} appeared in the run after the base commit"
                )
            if base is not None and current != base:
                raise RuntimeFailure(
                    f"worktree merge conflict: {normalised} changed in the run after the base commit"
                )
            checks.append((target, base, current))
        return checks

    def apply_merge(
        self,
        checks: list[tuple[Path, bytes | None, bytes | None]],
        changed: list[str],
        worktree: Path,
    ) -> list[tuple[Path, bytes | None]]:
        """Переносит проверенные файлы задачи в run_dir и возвращает бэкапы."""
        backups: list[tuple[Path, bytes | None]] = []
        try:
            for relative, (_target, _base, current) in zip(changed, checks, strict=False):
                rel_norm = normalise_allowed(relative)
                source = worktree / rel_norm
                _reject_symlink_chain(worktree, source)
                raw_target = self.run_dir / rel_norm
                _reject_symlink_chain(self.run_dir, raw_target)
                target = raw_target
                if os.path.lexists(source):
                    payload = _read_regular(source)
                    backups.append((target, current))
                    target.parent.mkdir(parents=True, exist_ok=True)
                    write_bytes_nofollow(target, payload, anchor=self.run_dir)
                elif target.exists():
                    backups.append((target, current))
                    target.unlink()
        except Exception:
            self.rollback(backups)
            raise
        return backups

    def merge(
        self, task: dict[str, Any], worktree: Path, changed: list[str]
    ) -> list[tuple[Path, bytes | None]]:
        """Проверить и перенести файлы задачи (обёртка над merge_checks/apply_merge)."""
        return self.apply_merge(self.merge_checks(task, worktree, changed), changed, worktree)

    def rollback(self, backups: list[tuple[Path, bytes | None]]) -> None:
        for target, previous in reversed(backups):
            try:
                if previous is None:
                    if target.exists() and not target.is_symlink():
                        target.unlink()
                else:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    write_bytes_nofollow(target, previous, anchor=self.run_dir)
            except (OSError, FactoryError):
                continue

    def cleanup(self) -> None:
        if self.seed.is_dir():
            for path in list(self._created):
                _run_git(self.seed, "worktree", "remove", "--force", str(path))
            _run_git(self.seed, "worktree", "prune")
        for path in (self.trees, self.base):
            if path.exists():
                _force_rmtree(path)
        self._created.clear()


def _writable_paths(
    order: dict[str, Any], worktree: Path, task: dict[str, Any], control_dir: Path
) -> tuple[list[str], PreparedStaging]:
    from .loop import _is_verification_order, _writable_entries
    from .staging import build_plan, prepare

    entries = _writable_entries(
        order, worktree, task, allow_verification=_is_verification_order(order)
    )
    plan = build_plan(
        entries,
        run_dir=worktree,
        project=project_root(),
        staging=staging_root(worktree),
        allow_project_root=False,
    )
    prepared = prepare(plan, run_dir=worktree)
    agent = control_dir / "runtime" / "agent"
    agent.mkdir(parents=True, exist_ok=True)
    # The Hermes usage file belongs to the run, not the tree; the tree is a
    # copy of the product and has no control plane of its own.
    writable = [str(agent.resolve())]
    return writable, prepared


def run_parallel_tasks(  # noqa: C901
    run_id: str,
    run_dir: Path,
    stage: dict[str, Any],
    tasks: list[dict[str, Any]],
    executor: Executor,
    *,
    root: str | Path | None = None,
    max_workers: int | None = None,
    progress: Callable[[str, str], None] | None = None,
) -> ParallelBatch:
    """Execute independent tasks concurrently; merge and submit sequentially.

    Only `produce` work happens in parallel.  `task_claim`, `submit_work`,
    journal events and `state.json` are written here, on the calling thread,
    after every worker has stopped.
    """
    if len(tasks) < 2:
        raise RuntimeFailure("parallel build needs at least two ready tasks")
    conflicts = parallel_conflicts(tasks)
    if conflicts:
        raise RuntimeFailure("parallel tasks rejected: " + "; ".join(conflicts))

    run_dir = run_dir.resolve()
    pipeline = load_pipeline()
    state = load_state(run_dir)
    registry = load_run_artifacts(run_dir, state)
    workspace = WorktreeWorkspace(run_dir)
    workspace.prepare()
    by_id = {str(task["task_id"]): task for task in tasks}
    worktrees: dict[str, Path] = {}
    outcomes: list[TaskOutcome] = []

    try:
        for task in tasks:
            worktrees[str(task["task_id"])] = workspace.create(str(task["task_id"]))

        def worker(task: dict[str, Any], index: int) -> TaskOutcome:
            task_id = str(task["task_id"])
            worktree = worktrees[task_id]
            order = _scope_order_to_task(
                _task_work_order(run_dir, run_id, stage, task, pipeline, registry), task
            )
            scoped = _rebase_order(order, run_dir, worktree)
            staging = staging_root(worktree)
            prompt = build_prompt(
                order,
                run_dir=run_dir,
                role=str(task["owner"]),
                workspace=worktree,
                staging=staging,
            )
            # Check context limit before sending to executor (same as loop.py)
            prompt_tokens = _estimate_prompt_tokens(prompt)
            context_limit = _context_limit_tokens(str(task["owner"]))
            if prompt_tokens > context_limit:
                error = (
                    f"контекст слишком велик для окна модели "
                    f"({prompt_tokens} токенов > {context_limit}); "
                    "разбей задачу на подзадачи, а не подавай с обрезанным промптом"
                )
                safe_write_text(
                    run_dir / "runtime" / f"parallel-{task_id}.prompt.md", prompt
                )
                return TaskOutcome(
                    task_id=task_id,
                    ok=False,
                    error=error,
                    prompt_chars=len(prompt),
                    role=str(task.get("owner") or ""),
                )
            writable, prepared = _writable_paths(scoped, worktree, task, run_dir)
            context = RunContext(
                run_id=run_id,
                run_dir=worktree,
                step=index + 1,
                order=scoped,
                mode=str(state["mode"]),
                prompt=prompt,
                allowed_paths=[str(item.get("path")) for item in order.get("pending_artifacts") or []],
                control_dir=run_dir,
                sequence=int(state["event_count"]) + index + 1,
                extra_read_write=tuple(writable),
                extra_staged=tuple((str(dest), str(src)) for dest, src in prepared.binds),
                staging_dir=staging,
                task=task,
            )
            safe_write_text(
                run_dir / "runtime" / f"parallel-{task_id}.prompt.md", prompt
            )
            started = time.monotonic()
            try:
                result = executor.execute(scoped, context)
                error = None if result.ok else (result.stderr or result.stdout or "executor failed")
            except Exception as exc:  # noqa: BLE001 - one worker's crash is not the batch's
                result = ExecutionResult(exit_code=1, stderr=repr(exc))
                error = f"{type(exc).__name__}: {exc}"
            elapsed = time.monotonic() - started
            changed: list[str] = []
            if error is None:
                try:
                    promote_staging(
                        prepared.plan,
                        run_dir=worktree,
                        project=project_root(),
                        guard_shrinkage=state["mode"] == "brownfield",
                    )
                except FactoryError as exc:
                    error = f"{type(exc).__name__}: {exc}"
            try:
                cleanup_staging(prepared, run_dir=worktree)
            except FactoryError as exc:
                error = error or f"staging cleanup failed: {exc}"
            if error is None:
                changed = workspace.changes(worktree)
                if not (worktree / "tasks" / task_id / "deliverable.md").is_file():
                    error = f"task {task_id} did not write tasks/{task_id}/deliverable.md"
                if error is None and not changed:
                    error = f"task {task_id} changed no files"
            if progress is not None:
                progress(task_id, "ok" if error is None else "failed")
            return TaskOutcome(
                task_id=task_id,
                ok=error is None,
                changed=changed,
                error=error,
                usage=dict(result.usage or {}),
                seconds=round(elapsed, 3),
                prompt_chars=len(prompt),
                transcript=result.transcript_path,
                worktree=str(worktree),
                role=str(task.get("owner") or ""),
            )

        from .replay import ReplayExecutor

        workers = (
            1
            if isinstance(executor, ReplayExecutor)
            else (max_workers or len(tasks))
        )
        drift_before = Fingerprint.capture(run_dir)
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [
                pool.submit(worker, task, index) for index, task in enumerate(tasks)
            ]
            failure: Exception | None = None
            for future in futures:
                try:
                    outcomes.append(future.result())
                except Exception as exc:  # noqa: BLE001 - collect every completed worker
                    if failure is None:
                        failure = exc
            if failure is not None:
                if isinstance(failure, FactoryError):
                    failure.outcomes = outcomes  # type: ignore[attr-defined]
                    raise failure
                wrapped = RuntimeFailure(f"{type(failure).__name__}: {failure}")
                wrapped.outcomes = outcomes  # type: ignore[attr-defined]
                raise wrapped from failure
    except Exception:
        workspace.cleanup()
        raise

    # Пока воркеры писали только в свои деревья, run_dir не должен был
    # измениться ничем внешним — проверяем до любого слияния в прогон
    # (RUN-11), иначе слияние закрепило бы постороннее вмешательство.
    drift_after_workers = Fingerprint.capture(run_dir)
    worker_drift = drift_before.drift(drift_after_workers)
    if worker_drift:
        workspace.cleanup()
        exc = RuntimeFailure("; ".join(worker_drift))
        exc.outcomes = outcomes  # type: ignore[attr-defined]
        raise exc

    try:
        # Все проверки (конфликты + Allowed Files) для ВСЕЙ пачки — до любой
        # записи в run_dir (RUN-05): одна упавшая проверка не оставляет уже
        # закоммиченную половину пачки.
        planned: list[tuple[TaskOutcome, list[tuple[Path, bytes | None, bytes | None]]]] = []
        for outcome in outcomes:
            if not outcome.ok:
                continue
            task = by_id[outcome.task_id]
            worktree = worktrees[outcome.task_id]
            planned.append(
                (outcome, workspace.merge_checks(task, worktree, outcome.changed))
            )

        merged: list[str] = []
        for outcome, checks in planned:
            task = by_id[outcome.task_id]
            worktree = worktrees[outcome.task_id]
            backups = workspace.apply_merge(checks, outcome.changed, worktree)
            try:
                current = load_state(run_dir)["tasks"][outcome.task_id]
                if current["status"] == "pending":
                    task_claim(run_id, outcome.task_id, str(task["owner"]), root=root)
                paths = [
                    item
                    for item in dict.fromkeys(outcome.changed)
                    if (run_dir / normalise_allowed(item)).is_file()
                ]
                submit_work(
                    run_id,
                    stage_id=str(stage["id"]),
                    role=str(task["owner"]),
                    artifacts=paths,
                    task_id=outcome.task_id,
                    root=root,
                    why=f"Runtime merged worktree for {outcome.task_id}",
                )
            except Exception:
                workspace.rollback(backups)
                raise
            merged.extend(outcome.changed)
    except FactoryError as exc:
        # Токены уже потрачены: outcomes едут с исключением, чтобы loop.py
        # записал usage и при сбое слияния (RUN-05).
        exc.outcomes = outcomes  # type: ignore[attr-defined]
        raise
    finally:
        workspace.cleanup()

    return ParallelBatch(tasks=[str(task["task_id"]) for task in tasks], outcomes=outcomes, merged=merged)
