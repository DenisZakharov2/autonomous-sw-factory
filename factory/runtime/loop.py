"""The stage loop: work order → executor → declared artifacts → verification.

The loop never invents progress.  It submits only declared artifacts that
exist, closes only gates whose approver is a role, and stops on every human
gate.  Anything else (tampering, a crashed executor, an exhausted budget, a
deadlocked task graph) is a stop with exit code 3, not a retry forever.
"""
from __future__ import annotations

import contextlib
import hashlib
import math
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..artifacts import (
    resolve_recorded_path,
    sha256_dir,
    unsafe_producer_path,
    validate_stage,
)
from ..config import load_budget, load_models, load_pipeline, load_run_artifacts, project_root
from ..engine import (
    VERIFIER,
    _model_for,
    _task_deliverable_errors,
    gate_approve,
    gate_reject,
    next_action,
    submit_work,
    task_accept,
    task_claim,
    task_reject,
    verification_policy,
    verification_report,
)
from ..errors import ConfigError, FactoryError, JournalError, RunError
from ..journal import sha256_file
from ..logging import get_logger
from ..observability import SpanHandle, SpanRecorder, record_span, start_span
from ..paths import run_dir as safe_run_dir
from ..state import find_stage, load_state
from ..verify import verify_run
from .base import Executor, RunContext, RuntimeFailure, safe_write_text
from .evidence import EvidenceStore
from .guard import Fingerprint
from .prompt import build_prompt
from .staging import (
    WritableEntry,
    reject_symlink_chain,
    staging_root,
)
from .staging import (
    build_plan as build_staging_plan,
)
from .staging import (
    cleanup as cleanup_staging,
)
from .staging import (
    prepare as prepare_staging,
)
from .staging import (
    promote as promote_staging,
)
from .submit import work_order_submit_plan
from .usage import UsageLedger

HUMAN_STOP = 2
COMPLETE = 0
STOP = 3

# Жёсткий лимит контекста роли в символах: max_tokens модели × 4 символа на
# токен (русский текст) × MAX_CHARS_RATIO. Контекст больше лимита не подаётся
# исполнителю вообще — стадия останавливается с context_exceeded.
MAX_CHARS_RATIO = 0.75


def _estimate_prompt_tokens(text: str) -> int:
    """Estimate token count: ASCII ~4 chars/token, Cyrillic ~1.8 chars/token."""
    ascii_chars = sum(1 for ch in text if ord(ch) < 128)
    non_ascii_chars = len(text) - ascii_chars
    return int((ascii_chars / 4.0) + (non_ascii_chars / 1.8))


def _relative_prompt_path(run_dir: Path, prompt_file: Path) -> str:
    try:
        return prompt_file.relative_to(run_dir).as_posix()
    except ValueError:
        return str(prompt_file)


def _context_limit_tokens(role: str | None) -> int:
    """Context window limit in tokens from factory/models.yaml."""
    tier = "tier-2-balanced"
    if role:
        with contextlib.suppress(Exception):
            tier = str(_model_for(role)["tier"])
    tier_cfg = load_models()["tiers"][tier]
    window = int(tier_cfg.get("context_window") or tier_cfg["max_tokens"])
    return int(window * MAX_CHARS_RATIO)


def _is_verification_order(order: dict[str, Any]) -> bool:
    """A verifier step carries the report and nothing else, and says so in data."""
    specs = order.get("artifacts") or []
    return bool(specs) and all(spec.get("report") == "verification" for spec in specs)


def _is_replay_executor(executor: Executor) -> bool:
    from .replay import ReplayExecutor

    return isinstance(executor, ReplayExecutor)


def _report_verdict(
    run_dir: Path, order: dict[str, Any], registry: dict[str, Any]
) -> tuple[str | None, str]:
    """`(verdict, reason)` of the report this order is about, or `(None, "")`."""
    state = load_state(run_dir)
    if verification_policy(state) != "role":
        return None, ""
    try:
        _path, errors, verdict, reason = verification_report(
            run_dir,
            registry,
            stage_id=str(order["stage"]),
            task_id=str(order["task_id"]) if order.get("task_id") else None,
        )
    except FactoryError:
        return None, ""
    if errors:
        return None, "; ".join(errors[:3])
    return verdict, reason


@dataclass(slots=True)
class LoopResult:
    run_id: str
    status: str
    code: int
    steps: int
    stage: str | None
    message: str
    order: dict[str, Any] | None = None
    usage: dict[str, Any] = field(default_factory=dict)
    evidence_path: str | None = None

    @property
    def ok(self) -> bool:
        return self.code == 0

    @property
    def needs_human(self) -> bool:
        return self.code == HUMAN_STOP


def _artifact_digest(order: dict[str, Any], run_dir: Path, task: dict[str, Any] | None) -> str:
    """Digest of the declared artifacts' current content, to detect a stuck stage."""
    digest = hashlib.sha256()
    roots = [
        str(spec.get("path")) for spec in order.get("artifacts") or [] if spec.get("root")
    ]
    for entry in sorted(work_order_submit_plan(order, run_dir, task=task), key=lambda e: e["path"]):
        path = resolve_recorded_path(run_dir, entry["path"], root_paths=roots)
        try:
            value = sha256_dir(path) if path.is_dir() else sha256_file(path)
        except OSError:
            value = "unreadable"
        digest.update(f"{entry['path']}:{value}\n".encode())
    return digest.hexdigest()


def _writable_entries(  # noqa: C901
    order: dict[str, Any],
    run_dir: Path,
    task: dict[str, Any] | None,
    *,
    allow_verification: bool = False,
) -> list[WritableEntry]:
    """Artifact destinations the executor may change, never the run root.

    A file artifact is writable through its parent directory, because an
    atomic writer creates `<target>.tmp` next to the target.  A directory
    artifact is writable as a tree.  A project-root artifact (`skills-lock`)
    is not mounted at all: it is staged separately and promoted by the host,
    so the project root never becomes writable.
    """
    run = run_dir.resolve()
    project = project_root().resolve()
    entries: list[WritableEntry] = []
    seen: set[tuple[Path, str, str, bool]] = set()
    allow_backups = order.get("stage") == "s_in" and not _is_verification_order(order)

    def add(candidate: Path, kind: str, *, root: bool = False, pattern: str = "") -> None:
        base = project if root else run
        reject_symlink_chain(base, candidate)
        resolved = candidate.resolve()
        key = (resolved, kind, pattern, root)
        if key in seen:
            return
        if root:
            if project not in resolved.parents:
                raise RuntimeFailure(f"root artifact escapes the project: {resolved}")
        else:
            if resolved != run and run not in resolved.parents:
                raise RuntimeFailure(f"writable path escapes the run: {resolved}")
            if resolved == run:
                raise RuntimeFailure("refusing to expose the run directory writable")
        if not allow_verification:
            # The last line of defence, whatever the plan or the issue labels
            # said: a producer order never receives a witness or control-plane
            # path writable.  Only a verification order (the verifier writing
            # its own report) may.
            relative = resolved.relative_to(base).as_posix()
            reason = unsafe_producer_path(relative, allow_backups=allow_backups)
            if reason is not None:
                raise RuntimeFailure(
                    f"refusing to expose {relative} writable to a producer: {reason}"
                )
        seen.add(key)
        entries.append(WritableEntry(target=resolved, kind=kind, pattern=pattern, root=root))

    def add_declared(raw: str, *, is_root: bool, kind: str) -> None:
        candidate = Path(raw) if Path(raw).is_absolute() else (project if is_root else run) / raw
        add(candidate, kind, root=is_root)

    next_role = str(order.get("next_role") or "")
    if task is not None and not _is_verification_order(order):
        # Задача пишет только свой deliverable и свои Allowed Files: широкие
        # реестровые деревья и явные файлы этапа из order["artifacts"] для неё
        # не открываются, иначе исполнитель задачи протащил бы в run_dir
        # файлы вне Allowed Files и файлы чужих задач (RUN-01).
        candidates = [f"tasks/{task['task_id']}/deliverable.md"]
        candidates.extend(str(item) for item in task.get("allowed_files") or [])
        for raw in dict.fromkeys(candidates):
            raw = str(raw)
            candidate = Path(raw) if Path(raw).is_absolute() else run / raw
            add_declared(
                raw,
                is_root=False,
                kind="tree" if raw.endswith("/") or candidate.is_dir() else "file",
            )
    else:
        # Этапный порядок монтирует только артефакты без владельца или с
        # владельцем, который действует на этом шаге; корневые артефакты
        # (skills-lock.json и т.п.) подчиняются тому же правилу владельца.
        for spec in order.get("artifacts") or []:
            owner = str(spec.get("owner") or "")
            if owner not in {"", next_role}:
                continue
            raw = str(spec.get("resolved_path") or spec.get("path") or "")
            if not raw:
                continue
            if "{" in raw:
                if spec.get("per_pattern") and "{num}" in raw:
                    candidate = Path(raw)
                    if not candidate.is_absolute():
                        candidate = (project if spec.get("root") else run) / raw
                    add(
                        candidate.parent,
                        "pattern",
                        root=bool(spec.get("root")),
                        pattern=candidate.name.replace("{num}", "*"),
                    )
                continue
            add_declared(raw, is_root=bool(spec.get("root")),
                         kind="tree" if spec.get("directory") else "file")

    if order.get("stage") == "s_in" and not _is_verification_order(order):
        # The drill writes a bundle, a worktree archive and a restore clone
        # here.  They are not registry artifacts, but the stage's own prompt
        # tells the executor to produce them.
        add(run / "backups", "tree")

    return sorted(entries, key=lambda item: str(item.target))


def _collect_writable_paths(
    order: dict[str, Any], run_dir: Path, task: dict[str, Any] | None
) -> dict[Path, bool]:
    """Mount points the executor may write, derived from the work order.

    Kept as the public shape the trust-boundary tests import: a mapping from
    destination to `is_tree`.  Staging maps the same entries to private copies
    under `runtime/agent/out`; `runtime/agent` is opened directly for the CLI's
    own usage and transcript files.
    """
    run = run_dir.resolve()
    staging = staging_root(run)
    entries: dict[Path, bool] = {}
    for item in _writable_entries(
        order, run_dir, task, allow_verification=_is_verification_order(order)
    ):
        if item.root:
            mount = staging / "_root"
        elif item.kind in {"tree", "pattern"}:
            mount = item.target
        else:
            mount = item.target.parent
        entries[mount] = True
    # The Hermes adapter writes its usage file here; everything else under
    # `runtime/` (ledger, evidence) stays read-only for the executor.
    entries[(run / "runtime" / "agent").resolve()] = True
    return entries


def _prepare_writable_paths(entries: dict[Path, bool]) -> tuple[list[str], list[Path]]:
    created: list[Path] = []
    for path in sorted(entries):
        is_dir = entries[path]
        if path.is_symlink():
            raise RuntimeFailure(f"refusing to expose a symlink to the executor: {path}")
        if is_dir:
            if path.exists() and not path.is_dir():
                raise RuntimeFailure(f"expected a directory for the executor: {path}")
            path.mkdir(parents=True, exist_ok=True)
            continue
        if path.exists():
            if not path.is_file():
                raise RuntimeFailure(f"expected a file for the executor: {path}")
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
        created.append(path)
    return [str(path) for path in sorted(entries)], created


def _cleanup_placeholders(paths: list[Path]) -> None:
    """Remove placeholder files the executor never wrote.

    A pre-created empty artifact would otherwise look "populated" to
    `work_order_submit_plan` and be submitted as if the executor had produced
    it.
    """
    for path in paths:
        try:
            if path.is_file() and not path.is_symlink() and path.stat().st_size == 0:
                path.unlink()
        except OSError:
            continue


def _submit_order(
    run_id: str,
    order: dict[str, Any],
    run_dir: Path,
    root: str | Path | None,
    state: dict[str, Any],
    *,
    role: str | None = None,
) -> list[str]:
    """Submit the declared artifacts this step's role is responsible for.

    A stage order lists every artifact of the stage.  Submitting the whole
    plan after each step re-submits artifacts that other roles produced
    earlier, attributes them to a role that did not run, and inflates the
    journal.  The acting role filters the plan.
    """
    task = state["tasks"].get(str(order.get("task_id"))) if order.get("task_id") else None
    plan = work_order_submit_plan(order, run_dir, task=task)
    if role:
        plan = [entry for entry in plan if entry["owner"] == role]
    if not plan:
        return []
    task_id = order.get("task_id")
    if task_id:
        task = state["tasks"][str(task_id)]
        owner = str(task["owner"])
        if task["status"] == "pending":
            task_claim(run_id, str(task_id), owner, root=root)
        submit_work(
            run_id,
            stage_id=str(order["stage"]),
            role=owner,
            artifacts=[entry["path"] for entry in plan],
            task_id=str(task_id),
            root=root,
            why=f"Runtime submitted declared artifacts for {task_id}",
        )
        return [entry["path"] for entry in plan]
    grouped: dict[str, list[str]] = {}
    for entry in plan:
        grouped.setdefault(entry["owner"], []).append(entry["path"])
    for owner, paths in grouped.items():
        submit_work(
            run_id,
            stage_id=str(order["stage"]),
            role=owner,
            artifacts=paths,
            root=root,
            why=f"Runtime submitted declared artifacts for {order['stage']}",
        )
    return [entry["path"] for entry in plan]


def _complete_verification(
    run_id: str,
    order: dict[str, Any],
    run_dir: Path,
    root: str | Path | None,
    registry: dict[str, Any],
) -> tuple[str, dict[str, Any] | None]:
    """Act on the verifier's report; return a note when the step did not land.

    PASS closes the task or advances the stage to its gate.  FAIL is not a
    crash and not an approval: the task or the stage goes back to rework with
    the verifier's reason in the journal.  An invalid report returns the
    validation errors as well, so the loop can leave an evidence step: a retry
    is otherwise invisible in the audit.
    """
    stage_id = str(order["stage"])
    task_id = str(order["task_id"]) if order.get("task_id") else None
    path, errors, verdict, reason = verification_report(
        run_dir, registry, stage_id=stage_id, task_id=task_id
    )
    if errors:
        try:
            report_rel = path.relative_to(run_dir.resolve()).as_posix()
        except ValueError:
            report_rel = path.as_posix()
        return (
            "verification report is not valid: " + "; ".join(errors[:3]),
            {"errors": errors, "report": report_rel},
        )
    if task_id:
        if verdict == "FAIL":
            task_reject(
                run_id, task_id, reason or "the verifier's report says FAIL", root=root
            )
            return "", None
        try:
            task_accept(run_id, task_id, root=root)
        except FactoryError as exc:
            return str(exc), None
        return "", None
    state = load_state(run_dir)
    submitted = _submit_order(run_id, order, run_dir, root, state, role=VERIFIER)
    if not submitted:
        return "the verification report exists but was not submitted", None
    if verdict == "FAIL":
        gate_reject(
            run_id,
            gate_id=str(order["gate"]["id"]),
            approver=VERIFIER,
            evidence=[f"verifier report FAIL: {reason or 'no reason given'}"],
            root=root,
        )
    return "", None


def _ready_build_tasks(state: dict[str, Any]) -> list[dict[str, Any]]:
    """Pending build tasks whose dependencies are already accepted.

    A task in `review` or `in_progress` means the sequential path owns the
    next step; parallel work must not jump ahead of it.
    """
    tasks = [task for task in state["tasks"].values() if task.get("stage") == "s4_build"]
    if any(task["status"] in {"review", "in_progress", "escalated", "blocked"} for task in tasks):
        return []
    return [
        task
        for task in tasks
        if task["status"] == "pending"
        and all(
            state["tasks"].get(dep, {}).get("status") == "accepted"
            for dep in task.get("deps", [])
        )
    ]


def _usage_number(value: Any) -> int | float | None:
    """Adapter usage is untrusted: record only finite non-negative numbers."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if value < 0:
        return None
    return value


def _record_parallel_usage(
    ledger: UsageLedger, outcomes: list[Any], *, executor_name: str
) -> None:
    for outcome in outcomes:
        usage = dict(outcome.usage or {})
        ledger.append(
            {
                "step": ledger.next_step(),
                "parallel": True,
                "task_id": outcome.task_id,
                "stage": "s4_build",
                "role": outcome.role,
                "executor": executor_name,
                "exit_code": 0 if outcome.ok else 1,
                "seconds": outcome.seconds,
                "tokens_total": _usage_number(usage.get("tokens_total")),
                "tokens_in": _usage_number(usage.get("tokens_in")),
                "tokens_out": _usage_number(usage.get("tokens_out")),
                "cache_read": _usage_number(usage.get("cache_read")),
                "api_calls": _usage_number(usage.get("api_calls")),
                "model": usage.get("model"),
                "usd": _usage_number(usage.get("usd")),
                "prompt_chars": outcome.prompt_chars,
                "summary": (outcome.error or "worktree task merged")[:500],
                "transcript": outcome.transcript,
            }
        )


def run_loop(
    run_id: str,
    executor: Executor,
    *,
    max_steps: int = 60,
    root: str | Path | None = None,
    budget: dict[str, Any] | None = None,
    enforce: dict[str, Any] | None = None,
    parallel_tasks: int = 0,
    progress: Callable[[int, dict[str, Any]], None] | None = None,
    span_recorder: SpanRecorder | None = None,
) -> LoopResult:
    """Run one loop segment, closing the loop span even when it raises."""
    run_dir = safe_run_dir(run_id, root)
    if not run_dir.is_dir():
        raise RunError(f"run {run_id!r} does not exist; run `factory init` first")
    state = load_state(run_dir)
    mode = str(state["mode"])
    if span_recorder is None:
        span_recorder = SpanRecorder.from_env()
    loop_span = start_span(
        span_recorder,
        "factory.run_loop",
        {"run.id": run_id, "factory.mode": mode, "factory.max_steps": max_steps},
    )
    try:
        return _run_loop_impl(
            run_id,
            executor,
            max_steps=max_steps,
            root=root,
            budget=budget,
            enforce=enforce,
            parallel_tasks=parallel_tasks,
            progress=progress,
            span_recorder=span_recorder,
            loop_span=loop_span,
        )
    finally:
        loop_span.finish("error", {"factory.status": "error", "factory.code": STOP})


def _run_loop_impl(  # noqa: C901
    run_id: str,
    executor: Executor,
    *,
    max_steps: int = 60,
    root: str | Path | None = None,
    budget: dict[str, Any] | None = None,
    enforce: dict[str, Any] | None = None,
    parallel_tasks: int = 0,
    progress: Callable[[int, dict[str, Any]], None] | None = None,
    span_recorder: SpanRecorder | None = None,
    loop_span: SpanHandle,
) -> LoopResult:
    run_dir = safe_run_dir(run_id, root)
    pipeline = load_pipeline()
    state = load_state(run_dir)
    registry = load_run_artifacts(run_dir, state)
    mode = str(state["mode"])
    if budget is None:
        budget = pipeline["modes"][mode].get("budget")
    if enforce is None:
        enforce = load_budget().get("enforce")
    ledger = UsageLedger(run_dir / "runtime" / "usage.jsonl")
    evidence_store = EvidenceStore(run_dir)
    evidence: list[str] = []
    steps = 0
    last_order: dict[str, Any] | None = None
    last_digest: str | None = None
    last_progress_key: tuple[str, str, str, str] | None = None
    no_progress_strikes = 0
    log = get_logger("factory.runtime.loop")
    log.info(
        "run loop started",
        extra={"run_id": run_id, "stage": state.get("current_stage"), "mode": mode},
    )
    if span_recorder is None:
        span_recorder = SpanRecorder.from_env()

    def finish(status: str, code: int, message: str, stage: str | None = None) -> LoopResult:
        loop_span.finish(
            "ok" if code == 0 else "error",
            {
                "factory.status": status,
                "factory.code": code,
                "factory.steps": steps,
                "factory.stage": stage or "",
            },
        )
        totals = ledger.totals().as_dict()
        log.info(
            "run loop finished",
            extra={
                "run_id": run_id,
                "status": status,
                "steps": steps,
                "stage": stage,
            },
        )
        return LoopResult(
            run_id=run_id,
            status=status,
            code=code,
            steps=steps,
            stage=stage,
            message=message,
            order=last_order,
            usage=totals,
        )

    def stop_with_error(
        step_number: int,
        work_order: dict[str, Any],
        stage: str | None,
        status: str,
        exc: Exception,
    ) -> LoopResult:
        path = evidence_store.write_step(
            step_number, work_order, {"status": status, "error": str(exc)}
        )
        result = finish(status, STOP, str(exc), stage)
        result.evidence_path = str(path)
        return result

    for step in range(1, max_steps + 1):
        steps = step
        try:
            order = next_action(run_id, root=root)
        except FactoryError as exc:
            return finish("error", STOP, str(exc))
        last_order = order
        if progress is not None:
            progress(step, order)
        action = str(order["action"])
        stage_id = order.get("stage")
        log.info(
            "step executed",
            extra={"run_id": run_id, "step": step, "action": action, "stage": stage_id},
        )

        if (
            parallel_tasks > 1
            and action == "produce"
            and stage_id == "s4_build"
            and not _is_replay_executor(executor)
        ):
            current = load_state(run_dir)
            ready = _ready_build_tasks(current)
            if len(ready) >= 2:
                from .worktree import run_parallel_tasks

                stage = find_stage(pipeline, "s4_build")
                before_parallel = Fingerprint.capture(run_dir)
                violation = ledger.budget_violation(budget, enforce)
                if violation:
                    path = evidence_store.write_step(
                        step, order, {"status": "budget", "violation": violation}
                    )
                    stop = finish("budget", STOP, violation, stage_id)
                    stop.evidence_path = str(path)
                    return stop
                try:
                    batch = run_parallel_tasks(
                        run_id,
                        run_dir,
                        stage,
                        ready[:parallel_tasks],
                        executor,
                        root=root,
                        max_workers=parallel_tasks,
                    )
                except FactoryError as exc:
                    # Воркеры уже могли потратить токены: usage пишется и при
                    # сбое слияния (RUN-05).
                    outcomes = getattr(exc, "outcomes", None)
                    if outcomes:
                        _record_parallel_usage(
                            ledger,
                            outcomes,
                            executor_name=getattr(executor, "name", type(executor).__name__),
                        )
                    path = evidence_store.write_step(
                        step, order, {"status": "parallel_failed", "error": str(exc)}
                    )
                    stop = finish("parallel_failed", STOP, str(exc), stage_id)
                    stop.evidence_path = str(path)
                    return stop
                # Parallel merge legitimately updates state.json, blackbox.jsonl
                # and AUDIT_TRAIL.md via the engine; check only unexpected
                # tampering of immutable control files (idea.md, checkpoint.json,
                # usage.jsonl) and external sibling entries in runs_root.
                after_parallel = Fingerprint.capture(run_dir)
                parallel_drift = before_parallel.drift(
                    after_parallel,
                    allowed_paths={
                        "state.json",
                        "blackbox.jsonl",
                        "blackbox.lock",
                        "AUDIT_TRAIL.md",
                    },
                    # The merge may create the task directory itself, but not
                    # its verification subtree: an exact match, not a prefix.
                    allowed_exact={f"tasks/{item.task_id}" for item in batch.outcomes},
                )
                _record_parallel_usage(
                    ledger,
                    batch.outcomes,
                    executor_name=getattr(executor, "name", type(executor).__name__),
                )
                if parallel_drift:
                    path = evidence_store.write_step(
                        step,
                        order,
                        {"status": "tampered", "drift": parallel_drift},
                    )
                    stop = finish("tampered", STOP, "; ".join(parallel_drift), stage_id)
                    stop.evidence_path = str(path)
                    return stop
                evidence_store.write_step(
                    step,
                    order,
                    {
                        "status": "parallel_batch",
                        "tasks": batch.tasks,
                        "merged": sorted(batch.merged),
                        "outcomes": [
                            {
                                "task_id": item.task_id,
                                "ok": item.ok,
                                "error": item.error,
                                "changed": item.changed,
                                "worktree": item.worktree,
                            }
                            for item in batch.outcomes
                        ],
                    },
                )
                violation = ledger.budget_violation(budget, enforce)
                if violation:
                    path = evidence_store.write_step(
                        step, order, {"status": "budget", "violation": violation}
                    )
                    stop = finish("budget", STOP, violation, stage_id)
                    stop.evidence_path = str(path)
                    return stop
                if not batch.all_ok:
                    errors = [item.error for item in batch.outcomes if item.error]
                    return finish(
                        "parallel_failed",
                        STOP,
                        "; ".join(errors) or "no parallel task produced artifacts",
                        stage_id,
                    )
                last_digest = None
                evidence = []
                continue

        if action == "complete":
            return finish("complete", COMPLETE, "all gates approved", None)
        if action == "blocked":
            # `factory next` is read-only and refuses to import the plan
            # itself (ENG-02).  The runner is the orchestrator here: it runs
            # the explicit import when the work order names that command.
            if str(order.get("next_command") or "").startswith("factory task import"):
                from ..engine import import_plan

                try:
                    created = import_plan(run_id, root=root)
                except FactoryError as exc:
                    return stop_with_error(step, order, stage_id, "error", exc)
                if created:
                    evidence = []
                    continue
            return finish("blocked", STOP, str(order.get("instructions")))
        if action == "wait":
            path = evidence_store.write_step(
                step, order, {"status": "wait", "message": order.get("instructions")}
            )
            result = finish("deadlock", STOP, str(order.get("instructions")), stage_id)
            result.evidence_path = str(path)
            return result

        if action == "gate":
            from ..config import is_human_approver

            approvers = [
                str(a)
                for a in order["gate"].get("approvers", [order["gate"].get("approver", "human")])
            ]
            is_human_gate = any(is_human_approver(a) for a in approvers)
            role_approvers = [a for a in approvers if not is_human_approver(a)]
            if role_approvers:
                gate_state = (load_state(run_dir).get("gate_status") or {}).get(
                    str(order["gate"]["id"]), {}
                )
                signed = {
                    str(item.get("approver"))
                    for item in gate_state.get("approvals") or []
                    if isinstance(item, dict)
                }
                pending_role = [a for a in role_approvers if a not in signed]
                # Верификатор подписывает гейт первым: иначе другой аппрувер
                # получит VerificationError, который цикл превращает в ложный
                # gate_reject (RUN-07).
                if VERIFIER in pending_role:
                    pending_role.remove(VERIFIER)
                    pending_role.insert(0, VERIFIER)
            else:
                pending_role = []
            if pending_role:
                approver = pending_role[0]
            elif is_human_gate:
                path = evidence_store.write_human_stop(
                    order,
                    {
                        "status": "needs_human",
                        "next_command": order.get("next_command"),
                        "evidence": evidence_store.gate_evidence(order),
                        "pending_artifacts": order.get("pending_artifacts"),
                    },
                )
                result = finish(
                    "human_gate",
                    HUMAN_STOP,
                    str(order.get("next_command")),
                    stage_id,
                )
                result.evidence_path = str(path)
                return result
            else:
                # Ролевые аппруверы кончились, а человеческого гейта нет:
                # required_approvals больше числа ролей или все уже подписали.
                # Повторный gate_approve/gate_reject здесь — ложный reject;
                # останавливаем цикл с gate_failed.
                path = evidence_store.write_step(
                    step,
                    order,
                    {"status": "gate_failed", "reason": "no role approvers left to sign"},
                )
                result = finish(
                    "gate_failed",
                    STOP,
                    "нет ролевых аппруверов, которые могли бы подписать гейт",
                    stage_id,
                )
                result.evidence_path = str(path)
                return result

            gate_errors = verify_run(run_dir, str(stage_id), require_gate=False)
            if gate_errors:
                try:
                    gate_reject(
                        run_id,
                        gate_id=str(order["gate"]["id"]),
                        approver=approver,
                        evidence=gate_errors[:5],
                        root=root,
                    )
                except FactoryError as exc:
                    return stop_with_error(step, order, stage_id, "gate_failed", exc)
                evidence = gate_errors[:5]
                continue
            verdict, reason = _report_verdict(run_dir, order, registry)
            if verdict == "FAIL":
                # The verifier said no.  The gate is not closed; the stage goes
                # back to rework with the verifier's own words as evidence.
                try:
                    gate_reject(
                        run_id,
                        gate_id=str(order["gate"]["id"]),
                        approver=approver,
                        evidence=[f"verifier report FAIL: {reason or 'no reason given'}"],
                        root=root,
                    )
                except FactoryError as exc:
                    return stop_with_error(step, order, stage_id, "gate_failed", exc)
                evidence = [f"verifier report FAIL: {reason or 'no reason given'}"]
                continue
            gate_evidence = evidence_store.gate_evidence(order)
            try:
                gate_approve(
                    run_id,
                    gate_id=str(order["gate"]["id"]),
                    approver=approver,
                    evidence=gate_evidence,
                    root=root,
                )
            except (ConfigError, JournalError) as exc:
                # A broken config or journal is not the producer's fault: stop
                # without rejecting the stage back to rework.
                return stop_with_error(step, order, stage_id, "gate_failed", exc)
            except FactoryError as exc:
                # A verifier that cannot approve must reject, so the stage goes
                # back to the producer with the engine's own words as evidence.
                try:
                    gate_reject(
                        run_id,
                        gate_id=str(order["gate"]["id"]),
                        approver=approver,
                        evidence=[str(exc)],
                        root=root,
                    )
                except FactoryError as reject_exc:
                    path = evidence_store.write_step(
                        step,
                        order,
                        {
                            "status": "gate_failed",
                            "approver": approver,
                            "error": str(exc),
                            "reject_error": str(reject_exc),
                        },
                    )
                    result = finish("gate_failed", STOP, str(exc), stage_id)
                    result.evidence_path = str(path)
                    return result
                evidence = [str(exc)]
                continue
            evidence = []
            continue

        if action == "verify" and order.get("task_id") and verification_policy(load_state(run_dir)) != "role":
            # Historical run without the verifier policy: keep the old
            # behaviour so an interrupted pre-1.0.2 run can still be finished.
            state = load_state(run_dir)
            task = state["tasks"][str(order["task_id"])]
            errors = _task_deliverable_errors(run_dir, task, registry)
            if errors:
                try:
                    task_reject(
                        run_id, str(order["task_id"]), "; ".join(errors[:3]), root=root
                    )
                except FactoryError as exc:
                    return stop_with_error(step, order, stage_id, "error", exc)
                evidence = errors[:2]
            else:
                try:
                    task_accept(run_id, str(order["task_id"]), root=root)
                except FactoryError as exc:
                    return stop_with_error(step, order, stage_id, "error", exc)
                evidence = []
            continue

        if action not in {"produce", "verify"}:
            return finish("unsupported", STOP, f"work order action {action!r} is not executable")

        if (
            action == "produce"
            and not order.get("task_id")
            and not order.get("pending_artifacts")
            and not order.get("feedback")
            and not evidence
        ):
            # Nothing is missing *by shape*, but the stage has rules of its own
            # (acceptance rows, REQ parity, the plan and task graphs).  If one
            # of them fails, a producer has work to do and the step must run;
            # submitting the same files again would loop forever and mint an
            # ARTIFACT_SUBMIT per iteration.  A rejection handed back as
            # `feedback` is rework too: resubmitting unchanged bytes would
            # silently skip the executor that has to read the note.
            current = load_state(run_dir)
            stage_errors = validate_stage(
                run_dir,
                find_stage(pipeline, str(stage_id)),
                registry,
                current["tasks"],
                verification_policy=None,
            )
            if stage_errors:
                evidence = stage_errors[:3]
            else:
                try:
                    submitted = _submit_order(
                        run_id, order, run_dir, root, current, role=order.get("next_role")
                    )
                except FactoryError as exc:
                    return stop_with_error(step, order, stage_id, "error", exc)
                if not submitted:
                    evidence = [
                        "стадия не имеет незакрытых артефактов, но и сдавать нечего"
                    ]
                continue

        before = Fingerprint.capture(run_dir)
        state = load_state(run_dir)
        task = state["tasks"].get(str(order.get("task_id"))) if order.get("task_id") else None
        writable_entries = _writable_entries(
            order, run_dir, task, allow_verification=_is_verification_order(order)
        )
        staging = staging_root(run_dir)
        prompt = build_prompt(
            order,
            run_dir=run_dir,
            role=order.get("next_role"),
            evidence=evidence,
            staging=staging,
        )
        prompt_chars = _estimate_prompt_tokens(prompt)
        context_limit = _context_limit_tokens(order.get("next_role"))
        if prompt_chars > context_limit:
            # Роль никогда не получает обрезанное вслепую сообщение: если
            # свои артефакты + RAG-фрагменты не влезают в окно модели,
            # задача останавливается с ошибкой и ждёт дробления.
            try:
                model_tier: str | None = str(_model_for(order.get("next_role") or "")["tier"])
            except FactoryError:
                model_tier = None
            path = evidence_store.write_step(
                step,
                order,
                {
                    "status": "context_exceeded",
                    "prompt_tokens": prompt_chars,
                    "limit_tokens": context_limit,
                    "model_tier": model_tier,
                },
            )
            stop = finish(
                "context_exceeded",
                STOP,
                (
                    f"контекст слишком велик для окна модели "
                    f"({prompt_chars} токенов > {context_limit}); "
                    "разбей задачу на подзадачи, а не подавай с обрезанным промптом"
                ),
                stage_id,
            )
            stop.evidence_path = str(path)
            return stop
        plan = build_staging_plan(
            writable_entries,
            run_dir=run_dir,
            project=project_root(),
            staging=staging,
            allow_project_root=True,
        )
        violation = ledger.budget_violation(budget, enforce)
        if violation:
            path = evidence_store.write_step(
                step, order, {"status": "budget", "violation": violation}
            )
            stop = finish("budget", STOP, violation, stage_id)
            stop.evidence_path = str(path)
            return stop
        prepared = prepare_staging(plan, run_dir=run_dir)
        agent_dir = (run_dir / "runtime" / "agent").resolve()
        writable = [str(agent_dir)]
        context = RunContext(
            run_id=run_id,
            run_dir=run_dir,
            step=step,
            order=order,
            mode=mode,
            prompt=prompt,
            allowed_paths=[str(item.get("path")) for item in order.get("pending_artifacts") or []],
            evidence=list(evidence),
            runtime_dir=run_dir / "runtime",
            sequence=int(state["event_count"]),
            extra_read_write=tuple(writable),
            extra_staged=tuple((str(dest), str(src)) for dest, src in prepared.binds),
            staging_dir=staging,
        )
        prompt_file = context.path_in_runtime("prompt.md")
        safe_write_text(prompt_file, prompt)
        started = time.monotonic()
        try:
            with record_span(
                span_recorder,
                "factory.executor.execute",
                {
                    "run.id": run_id,
                    "factory.stage": stage_id,
                    "factory.task_id": order.get("task_id"),
                    "factory.role": order.get("next_role"),
                    "factory.action": action,
                    "factory.step": step,
                    "factory.executor": getattr(executor, "name", type(executor).__name__),
                },
                trace_id=loop_span.trace_id,
                parent_span_id=loop_span.span_id,
            ) as step_span:
                result = executor.execute(order, context)
                step_span.set_attribute("factory.exit_code", result.exit_code)
                step_span.set_attribute(
                    "factory.tokens_total", (result.usage or {}).get("tokens_total")
                )
        except Exception as exc:  # noqa: BLE001 - an adapter crash is a stop, not a traceback
            with contextlib.suppress(FactoryError):
                cleanup_staging(prepared, run_dir=run_dir)
            path = evidence_store.write_step(
                step,
                order,
                {
                    "status": "executor_crash",
                    "error": f"{type(exc).__name__}: {exc}"[:500],
                    "prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
                    "prompt_chars": len(prompt),
                    "prompt_path": _relative_prompt_path(run_dir, prompt_file),
                },
            )
            stop = finish("executor_failed", STOP, f"{type(exc).__name__}: {exc}", stage_id)
            stop.evidence_path = str(path)
            return stop
        elapsed = time.monotonic() - started
        after = Fingerprint.capture(run_dir)
        usage: dict[str, Any] = dict(result.usage or {})
        ledger_step = ledger.next_step()
        ledger.append(
            {
                "step": ledger_step,
                "loop_step": step,
                "stage": stage_id,
                "task_id": order.get("task_id"),
                "role": order.get("next_role"),
                "executor": getattr(executor, "name", type(executor).__name__),
                "exit_code": result.exit_code,
                "seconds": round(elapsed, 3),
                "tokens_total": _usage_number(usage.get("tokens_total")),
                "tokens_in": _usage_number(usage.get("tokens_in")),
                "tokens_out": _usage_number(usage.get("tokens_out")),
                "cache_read": _usage_number(usage.get("cache_read")),
                "api_calls": _usage_number(usage.get("api_calls")),
                "model": usage.get("model"),
                "usd": _usage_number(usage.get("usd")),
                "prompt_chars": len(prompt),
                "stdout_chars": len(result.stdout or ""),
                "stderr_chars": len(result.stderr or ""),
                "summary": (result.summary or "")[:500],
                "transcript": result.transcript_path,
            }
        )

        allowed_drift: set[str] = set()
        if _is_verification_order(order):
            resolved_run = run_dir.resolve()
            for item in writable_entries:
                if item.kind != "file" or item.root:
                    continue
                try:
                    relative = item.target.relative_to(resolved_run)
                except ValueError:
                    continue
                allowed_drift.add(relative.as_posix())
                if relative.parent != Path("."):
                    allowed_drift.add(relative.parent.as_posix())
        if stage_id == "s_in" and not _is_verification_order(order):
            allowed_drift.add("backups")
        drift = before.drift(after, allowed_paths=allowed_drift)
        if drift:
            # Не доверяем исполнителю: после его шага run_dir уже не тот, и
            # переносить staging ещё рано — сначала стоп со статусом tampered.
            with contextlib.suppress(FactoryError):
                cleanup_staging(prepared, run_dir=run_dir)
            path = evidence_store.write_step(
                step,
                order,
                {
                    "status": "tampered",
                    "drift": drift,
                    "stdout": (result.stdout or "")[-4000:],
                    "stderr": (result.stderr or "")[-4000:],
                },
            )
            stop = finish("tampered", STOP, "; ".join(drift), stage_id)
            stop.evidence_path = str(path)
            return stop

        promote_note = ""
        if result.ok:
            try:
                promote_staging(
                    plan,
                    run_dir=run_dir,
                    project=project_root(),
                    guard_shrinkage=mode == "brownfield",
                )
            except FactoryError as exc:
                promote_note = f"{type(exc).__name__}: {exc}"
        try:
            cleanup_staging(prepared, run_dir=run_dir)
        except FactoryError as exc:
            promote_note = promote_note or f"staging cleanup failed: {exc}"
        if promote_note:
            path = evidence_store.write_step(
                step, order, {"status": "staging_rejected", "error": promote_note}
            )
            stop = finish("staging_rejected", STOP, promote_note, stage_id)
            stop.evidence_path = str(path)
            return stop
        if not result.ok:
            path = evidence_store.write_step(
                step,
                order,
                {
                    "status": "executor_failed",
                    "exit_code": result.exit_code,
                    "stdout": (result.stdout or "")[-4000:],
                    "stderr": (result.stderr or "")[-4000:],
                },
            )
            message = (result.stderr or result.stdout or "executor returned a non-zero exit code").strip()
            stop = finish("executor_failed", STOP, message[-800:], stage_id)
            stop.evidence_path = str(path)
            return stop

        violation = ledger.budget_violation(budget, enforce)
        if violation:
            path = evidence_store.write_step(
                step, order, {"status": "budget", "violation": violation}
            )
            stop = finish("budget", STOP, violation, stage_id)
            stop.evidence_path = str(path)
            return stop

        state = load_state(run_dir)
        task = state["tasks"].get(str(order.get("task_id"))) if order.get("task_id") else None
        submit_note = ""
        if _is_verification_order(order):
            try:
                submit_note, invalid_report = _complete_verification(
                    run_id, order, run_dir, root, registry
                )
            except FactoryError as exc:
                return stop_with_error(step, order, stage_id, "error", exc)
            if invalid_report:
                # A retry after a rejected report must be visible in the audit,
                # not only in the executor transcript.
                evidence_store.write_step(
                    step, order, {"status": "report_invalid", **invalid_report}
                )
        else:
            try:
                submitted = _submit_order(
                    run_id, order, run_dir, root, state, role=order.get("next_role")
                )
            except FactoryError as exc:
                return stop_with_error(step, order, stage_id, "error", exc)
            if not submitted:
                submit_note = (
                    "исполнитель завершился успешно, но ни один объявленный артефакт "
                    "не появился на диске"
                )
        progress_key = (
            str(stage_id),
            str(order.get("task_id") or ""),
            action,
            str(order.get("next_role") or ""),
        )
        digest = _artifact_digest(order, run_dir, task)
        stage_now = load_state(run_dir)["stage_status"].get(str(order.get("stage")))
        if (
            progress_key == last_progress_key
            and digest == last_digest
            and digest
        ):
            # Те же объявленные артефакты того же шага не менялись два шага
            # подряд — стадия застряла без участия человека.
            no_progress_strikes += 1
        else:
            # Новый шаг, стадия или роль — отсчёт сбрасывается; совпадение
            # пустого дайджеста при переходе между стадиями не считается
            # отсутствием прогресса.
            no_progress_strikes = 0
        last_progress_key = progress_key
        last_digest = digest
        if no_progress_strikes >= 2:
            path = evidence_store.write_step(
                step,
                order,
                {
                    "status": "no_progress",
                    "digest": digest,
                    "stage_status": stage_now,
                    "message": "declared artifacts did not change across two consecutive steps",
                },
            )
            stop = finish(
                "no_progress",
                STOP,
                "declared artifacts did not change across two consecutive steps; "
                "the stage cannot converge without a human",
                stage_id,
            )
            stop.evidence_path = str(path)
            return stop
        if submit_note:
            evidence = [submit_note]
            continue
        evidence = []

    return finish(
        "max_steps",
        STOP,
        f"stopped after {max_steps} steps without reaching a gate or completion",
        last_order.get("stage") if last_order else None,
    )
