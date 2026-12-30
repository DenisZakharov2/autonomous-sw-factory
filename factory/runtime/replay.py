"""Deterministic replay of a recorded run (task 3.3): `ReplayExecutor`.

A *cassette* is the record of one executor step: the work order identity
(run, action, stage, task, role), the result (exit code, stdout/stderr, summary, usage)
and every file the step wrote or deleted, by content. `RecordingExecutor`
wraps any executor and snapshots the staging/run tree before and after each
step, rewriting the cassette after every step — a crashed run still leaves
the steps that completed. `ReplayExecutor` plays a cassette back in order:
each work order must match the recorded step identity, file contents are
hash-verified before they touch disk, and a mismatch, corruption or an
exhausted cassette fails closed with `RuntimeFailure` instead of inventing
a model response.

Replay therefore reproduces a run byte-for-byte at the artifact level
without a model or network, while every engine check on the way (declared
artifacts, verifier reports, gates, budgets, tamper drift in the loop) runs
exactly as it did live. Replaying a *recording* obviously proves nothing
about a model — it proves the loop and the engine are deterministic.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..config import PACKAGE_ROOT, load_json, validate_instance
from ..errors import ConfigError
from ..paths import safe_write_text, write_bytes_nofollow
from .base import ExecutionResult, Executor, RunContext, RuntimeFailure
from .guard import PROTECTED_FILES
from .staging import reject_symlink_chain

CASSETTE_SCHEMA = "replay-cassette.schema.json"


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _snapshot(
    root: Path,
    *,
    workspace: bool,
    stage_id: str | None = None,
    cache: dict[Path, tuple[tuple[int, int, int, int], bytes]] | None = None,
) -> dict[str, bytes]:
    """{relative posix path: bytes} for every non-cache file under `root`.

    The run-workspace area additionally skips control files the loop owns
    (`runtime/`, journal/state anchors, lock files): the cassette records
    what the executor produced, not the loop's own bookkeeping.
    """
    result: dict[str, bytes] = {}
    root = Path(root)
    if not root.is_dir():
        return result
    if cache is None:
        cache = {}
    for path in sorted(root.rglob("*")):
        if not path.is_file() or path.is_symlink():
            continue
        rel_parts = path.relative_to(root).parts
        if "__pycache__" in rel_parts or path.suffix in {".pyc", ".pyo"}:
            continue
        relpath = path.relative_to(root).as_posix()
        if workspace and (
            ".git" in rel_parts
            or relpath.startswith(("runtime/", "checks/"))
            or relpath in PROTECTED_FILES
            or relpath.endswith(".lock")
        ):
            continue
        if workspace and relpath.startswith("backups/") and stage_id != "s_in":
            continue
        try:
            st = path.stat()
        except OSError:
            cache.pop(path, None)
            continue
        key = (st.st_mtime_ns, st.st_size, st.st_dev, st.st_ino)
        cached = cache.get(path)
        if cached is not None and cached[0] == key:
            result[relpath] = cached[1]
            continue
        payload = path.read_bytes()
        cache[path] = (key, payload)
        result[relpath] = payload
    return result


def _order_identity(
    order: dict[str, Any], context: RunContext | None = None
) -> tuple[str | None, str | None, str | None, str | None, str | None]:
    """Step identity a cassette binds to: run, action, stage, task, role.

    `run_id` is part of it because recorded bytes legitimately quote it
    (verifier check commands): replaying them into a differently named run
    would produce reports about the wrong run.
    """

    def _text(key: str) -> str | None:
        value = order.get(key)
        return str(value) if value else None

    run_id = _text("run_id") or (context.run_id if context is not None else None)
    return run_id, _text("action"), _text("stage"), _text("task_id"), _text("next_role")


def _refuse_protected(
    area: str, relpath: str, *, stage_id: str | None = None
) -> None:
    """A cassette must never name a control-plane or un-staged witness path.

    Recording already excludes these from its snapshot; a hand-made or
    tampered cassette naming one fails closed at load time instead of
    writing through the engine's own bookkeeping or bypassing staging.
    """
    if "\x00" in relpath or "\\" in relpath:
        raise RuntimeFailure(
            f"replay cassette path is not a relative POSIX path: {relpath!r}"
        )
    path = Path(relpath)
    if path.is_absolute() or ".." in path.parts or not path.parts:
        raise RuntimeFailure(f"replay cassette path escapes the run: {relpath!r}")
    parts = path.parts
    if area == "staging" and parts[:1] == ("_root",):
        parts = parts[1:]
        if not parts or parts[:1] == ("_root",):
            raise RuntimeFailure(
                f"replay cassette path has an invalid staging prefix: {relpath!r}"
            )
    normalized = parts
    joined = "/".join(normalized)
    is_checks = normalized[:1] == ("checks",)
    is_run_witness = area == "run" and (
        normalized[:2] == ("artifacts", "verification")
        or (len(normalized) >= 3 and normalized[0] == "tasks" and normalized[2] == "verification")
    )
    if (
        joined in PROTECTED_FILES
        or normalized[:1] == (".git",)
        or any(part.endswith(".lock") for part in normalized)
        or is_checks
        or is_run_witness
        or normalized[:1] == ("runtime",)
        or (normalized[:1] == ("backups",) and stage_id != "s_in")
    ):
        raise RuntimeFailure(
            f"replay cassette names a protected control-plane path: {relpath!r} (area {area!r})"
        )


def _cassette_path(raw: str | Path) -> Path:
    """Absolute cassette path without resolving symlinks.

    `.resolve()` would follow a symlinked parent directory and let the
    cassette land outside the directory the operator named; `..` and a
    symlinked leaf are refused here instead.
    """
    path = Path(raw).expanduser()
    if ".." in path.parts:
        raise RuntimeFailure(f"replay cassette path must not contain '..': {path}")
    if path.is_symlink():
        raise RuntimeFailure(f"replay cassette path is a symlink: {path}")
    return Path(os.path.abspath(path))


def _ensure_cassette_parent(path: Path) -> None:
    parent = path.parent
    missing: list[Path] = []
    probe = parent
    while True:
        if probe.is_symlink():
            raise RuntimeFailure(f"replay cassette directory is a symlink: {probe}")
        if probe.exists():
            break
        missing.append(probe)
        if probe.parent == probe:
            break
        probe = probe.parent
    for directory in reversed(missing):
        directory.mkdir()


def _validate_cassette(data: dict[str, Any], label: str) -> None:
    schema = load_json(PACKAGE_ROOT / "schemas" / CASSETTE_SCHEMA)
    validate_instance(data, schema, label)


class RecordingExecutor:
    """Wrap an executor and record every step into a replay cassette."""

    def __init__(self, inner: Executor, cassette_path: str | Path) -> None:
        self.inner = inner
        self.name = f"record-{getattr(inner, 'name', type(inner).__name__)}"
        self.cassette_path = _cassette_path(cassette_path)
        self._steps: list[dict[str, Any]] = []
        # Кэш снимков по (путь, mtime_ns, size): неизменённые файлы между
        # снимками before/after не читаются с диска повторно, а тяжёлые
        # backups/ вне s_in не попадают в снимок вообще (RUN-06).
        self._snapshot_cache: dict[
            str, dict[Path, tuple[tuple[int, int, int, int], bytes]]
        ] = {}
        self._lock = threading.Lock()

    def _write_cassette(self) -> None:
        data = {
            "schema_version": "1.0.0",
            "recorded_by": f"RecordingExecutor({getattr(self.inner, 'name', type(self.inner).__name__)})",
            "created_at": _utc_now(),
            "steps": self._steps,
        }
        _validate_cassette(data, str(self.cassette_path))
        _ensure_cassette_parent(self.cassette_path)
        content = (json.dumps(data, indent=2, ensure_ascii=False, sort_keys=True) + "\n").encode(
            "utf-8"
        )
        write_bytes_nofollow(
            self.cassette_path,
            content,
            append=False,
            anchor=self.cassette_path.parent,
        )

    def execute(self, order: dict[str, Any], context: RunContext) -> ExecutionResult:
        with self._lock:
            return self._execute_locked(order, context)

    def _execute_locked(self, order: dict[str, Any], context: RunContext) -> ExecutionResult:
        # Two areas: the staging tree the loop promotes from (where real
        # executors write) and the run workspace itself (where the fake
        # writes metrics.json directly). Both deltas are recorded, tagged
        # by area, so replay reproduces either write path.
        areas: dict[str, Path] = {"run": Path(context.run_dir)}
        if context.staging_dir:
            areas["staging"] = Path(context.staging_dir)
        before = {
            area: _snapshot(
                root,
                workspace=(area == "run"),
                stage_id=order.get("stage"),
                cache=self._snapshot_cache.setdefault(area, {}),
            )
            for area, root in areas.items()
        }
        result = self.inner.execute(order, context)
        files: list[dict[str, Any]] = []
        deleted: list[dict[str, Any]] = []
        for area, root in areas.items():
            after = _snapshot(
                root,
                workspace=(area == "run"),
                stage_id=order.get("stage"),
                cache=self._snapshot_cache.setdefault(area, {}),
            )
            for relpath in sorted(after):
                if before[area].get(relpath) != after[relpath]:
                    files.append(
                        {
                            "path": relpath,
                            "area": area,
                            "sha256": hashlib.sha256(after[relpath]).hexdigest(),
                            "content_b64": base64.b64encode(after[relpath]).decode("ascii"),
                        }
                    )
            for relpath in sorted(before[area]):
                if relpath not in after:
                    deleted.append({"path": relpath, "area": area})
        run_id, action, stage, task_id, next_role = _order_identity(order, context)
        self._steps.append(
            {
                "run_id": run_id,
                "action": action,
                "stage": stage,
                "task_id": task_id,
                "next_role": next_role,
                "exit_code": result.exit_code,
                "stdout": result.stdout or "",
                "stderr": result.stderr or "",
                "summary": result.summary or "",
                "usage": dict(result.usage or {}),
                "files": files,
                "deleted": deleted,
            }
        )
        self._write_cassette()
        return result


class ReplayExecutor:
    """Play a cassette back: fixed responses, no model, no network."""

    name = "replay"

    def __init__(self, cassette_path: str | Path) -> None:
        self.cassette_path = _cassette_path(cassette_path)
        if not self.cassette_path.is_file():
            raise RuntimeFailure(f"replay cassette does not exist: {self.cassette_path}")
        try:
            data = load_json(self.cassette_path, use_cache=False)
            _validate_cassette(data, str(self.cassette_path))
        except (ConfigError, OSError) as exc:
            raise RuntimeFailure(f"replay cassette is invalid: {exc}") from exc
        self.recorded_by = str(data["recorded_by"])
        self._steps: list[dict[str, Any]] = data["steps"]
        self._decoded: list[list[tuple[str, str, bytes]]] = []
        for index, step in enumerate(self._steps):
            stage_value = step.get("stage")
            stage_id = str(stage_value) if stage_value is not None else None
            for entry in step["deleted"]:
                _refuse_protected(
                    str(entry["area"]), str(entry["path"]), stage_id=stage_id
                )
            decoded: list[tuple[str, str, bytes]] = []
            for entry in step["files"]:
                _refuse_protected(
                    str(entry["area"]), str(entry["path"]), stage_id=stage_id
                )
                try:
                    payload = base64.b64decode(entry["content_b64"], validate=True)
                except (binascii.Error, ValueError) as exc:
                    raise RuntimeFailure(
                        f"replay cassette step {index}: file {entry['path']!r} is not valid base64"
                    ) from exc
                if hashlib.sha256(payload).hexdigest() != entry["sha256"]:
                    raise RuntimeFailure(
                        f"replay cassette step {index}: file {entry['path']!r} "
                        "sha256 mismatch (cassette corrupt or tampered)"
                    )
                decoded.append((str(entry["area"]), str(entry["path"]), payload))
            self._decoded.append(decoded)
        self._cursor = 0
        self._lock = threading.Lock()

    @property
    def remaining(self) -> int:
        return len(self._steps) - self._cursor

    def _dest(self, root: Path, relpath: str) -> Path:
        rel = Path(relpath)
        if rel.is_absolute() or ".." in rel.parts or not rel.parts:
            raise RuntimeFailure(f"replay cassette path escapes the run: {relpath!r}")
        root_resolved = Path(root).resolve()
        dest = root_resolved / rel
        # Промежуточный симлинк внутри run_dir не должен вести в защищённый
        # каталог (RUN-06).
        reject_symlink_chain(root_resolved, dest)
        parent = dest.parent.resolve()
        if parent != root_resolved and root_resolved not in parent.parents:
            raise RuntimeFailure(f"replay cassette path escapes the run: {relpath!r}")
        return dest

    def execute(self, order: dict[str, Any], context: RunContext) -> ExecutionResult:
        with self._lock:
            return self._execute_locked(order, context)

    def _execute_locked(self, order: dict[str, Any], context: RunContext) -> ExecutionResult:
        identity = _order_identity(order, context)
        run_id, action, stage, task_id, next_role = identity
        if self._cursor >= len(self._steps):
            raise RuntimeFailure(
                "replay cassette exhausted: no recorded step for work order "
                f"action={action} stage={stage} task_id={task_id} next_role={next_role} "
                f"(cassette {self.cassette_path} has {len(self._steps)} step(s))"
            )
        index = self._cursor
        step = self._steps[index]
        expected = (
            step["run_id"],
            step["action"],
            step["stage"],
            step["task_id"],
            step["next_role"],
        )
        if expected != identity:
            raise RuntimeFailure(
                f"replay mismatch at step {index}: cassette expects "
                f"run_id={expected[0]} action={expected[1]} stage={expected[2]} "
                f"task_id={expected[3]} next_role={expected[4]}; work order is "
                f"run_id={run_id} action={action} stage={stage} task_id={task_id} "
                f"next_role={next_role} (cassette step {index} of {len(self._steps)})"
            )

        def area_root(area: str) -> Path:
            # Faithful to recording: staging files land in the staging tree
            # the loop promotes from; run files land in the workspace itself
            # (the fake's metrics.json path). Without a staging dir a staged
            # file falls back to the workspace, as a direct executor call does.
            root = Path(context.staging_dir or context.run_dir) if area == "staging" else Path(context.run_dir)
            root.mkdir(parents=True, exist_ok=True)
            return root

        for entry in step["deleted"]:
            area = str(entry["area"])
            relpath = str(entry["path"])
            check_area = "run" if area == "staging" and context.staging_dir is None else area
            _refuse_protected(check_area, relpath, stage_id=stage)
            dest = self._dest(area_root(area), relpath)
            if dest.is_file():
                dest.unlink()
        written: list[str] = []
        for area, relpath, payload in self._decoded[index]:
            # Без staging-каталога staged-запись падает напрямую в run_dir,
            # поэтому её защищаем как run-запись (RUN-06).
            check_area = "run" if area == "staging" and context.staging_dir is None else area
            _refuse_protected(check_area, relpath, stage_id=stage)
            root = area_root(area)
            dest = self._dest(root, relpath)
            dest.parent.mkdir(parents=True, exist_ok=True)
            write_bytes_nofollow(dest, payload, anchor=root.resolve())
            written.append(relpath)
        transcript = context.path_in_runtime()
        safe_write_text(
            transcript,
            f"# replay executor, cassette step={index}, recorded_by={self.recorded_by}\n"
            f"role: {context.role}\nstage: {context.stage}\n"
            "written:\n" + "\n".join(f"- {item}" for item in written) + "\n",
        )
        self._cursor += 1
        usage = dict(step["usage"] or {})
        usage["executor"] = self.name
        return ExecutionResult(
            exit_code=int(step["exit_code"]),
            stdout=str(step["stdout"] or ""),
            stderr=str(step["stderr"] or ""),
            summary=str(step["summary"] or ""),
            artifacts=written,
            usage=usage,
            transcript_path=str(transcript),
        )
