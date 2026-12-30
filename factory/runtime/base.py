"""The runtime contract: an executor turns a work order into files on disk.

The engine decides *what* must exist; an executor decides *how* it appears.
Nothing in this module imports an agent CLI, so the same loop drives a fake
executor in tests and a real one on a workstation.
"""
from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import threading
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from ..errors import FactoryError
from ..paths import safe_write_text  # noqa: F401  (re-export)

MAX_SUBPROCESS_OUTPUT_BYTES = 8 * 1024 * 1024


def _drain(stream: Any, limit: int, chunks: list[bytes]) -> None:
    """Read a pipe to EOF, keeping at most `limit` bytes.

    The child must never block on a full pipe, so every byte is consumed;
    bytes past the cap are discarded instead of buffered in host memory.
    """
    total = 0
    try:
        while True:
            chunk = stream.read(65536)
            if not chunk:
                break
            if total < limit:
                chunks.append(chunk[: limit - total])
            total += len(chunk)
    except (OSError, ValueError):
        pass
    finally:
        with contextlib.suppress(OSError):
            stream.close()


def run_bounded_subprocess(
    cmd: Sequence[str],
    *,
    cwd: str | Path,
    env: dict[str, str] | None,
    timeout: float,
    max_output_bytes: int = MAX_SUBPROCESS_OUTPUT_BYTES,
    new_session: bool = False,
) -> subprocess.CompletedProcess[str]:
    """Run a command with bounded stdout/stderr and a hard timeout.

    `subprocess.run(capture_output=True)` buffers unbounded output in host
    memory and kills only the direct child on timeout.  Two drain threads
    keep the pipes empty while storing at most `max_output_bytes` per
    stream; on timeout the whole process group is signalled when
    `new_session` created one, so --no-sandbox children do not outlive the
    step.  Raises `subprocess.TimeoutExpired` with bytes in `output`/`stderr`.
    """
    proc = subprocess.Popen(
        cmd,
        cwd=str(cwd),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=new_session,
    )
    out_chunks: list[bytes] = []
    err_chunks: list[bytes] = []
    out_thread = threading.Thread(
        target=_drain, args=(proc.stdout, max_output_bytes, out_chunks), daemon=True
    )
    err_thread = threading.Thread(
        target=_drain, args=(proc.stderr, max_output_bytes, err_chunks), daemon=True
    )
    out_thread.start()
    err_thread.start()
    try:
        returncode = proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        if new_session and hasattr(os, "killpg"):
            with contextlib.suppress(OSError):
                os.killpg(proc.pid, signal.SIGTERM)
            try:
                proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                with contextlib.suppress(OSError):
                    os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()
        else:
            proc.kill()
            proc.wait()
        out_thread.join(timeout=5)
        err_thread.join(timeout=5)
        raise subprocess.TimeoutExpired(
            cmd, timeout, output=b"".join(out_chunks), stderr=b"".join(err_chunks)
        ) from None
    out_thread.join()
    err_thread.join()
    return subprocess.CompletedProcess(
        cmd,
        returncode,
        b"".join(out_chunks).decode("utf-8", errors="replace"),
        b"".join(err_chunks).decode("utf-8", errors="replace"),
    )


class RuntimeFailure(FactoryError):
    """The runtime cannot continue without a human or a configuration fix."""

    exit_code = 3


@dataclass(slots=True)
class ExecutionResult:
    """What one executor call produced.

    `artifacts` is informational: the loop never submits what an executor
    claims, only declared artifacts that exist on disk.
    """

    exit_code: int
    stdout: str = ""
    stderr: str = ""
    artifacts: list[str] = field(default_factory=list)
    summary: str = ""
    usage: dict[str, Any] = field(default_factory=dict)
    transcript_path: str | None = None

    @property
    def ok(self) -> bool:
        return self.exit_code == 0


@dataclass(slots=True)
class RunContext:
    """Everything an executor needs that is not the work order itself."""

    run_id: str
    run_dir: Path
    step: int
    order: dict[str, Any]
    mode: str
    prompt: str
    allowed_paths: list[str] = field(default_factory=list)
    evidence: list[str] = field(default_factory=list)
    runtime_dir: Path | None = None
    sequence: int = 0
    extra_read_write: tuple[str, ...] = ()
    extra_staged: tuple[tuple[str, str], ...] = ()
    staging_dir: Path | None = None
    control_dir: Path | None = None
    task: dict[str, Any] | None = None

    @property
    def role(self) -> str:
        next_role = self.order.get("next_role")
        if next_role:
            return str(next_role)
        roles = self.order.get("roles") or []
        return str(roles[0]) if roles else ""

    @property
    def stage(self) -> str:
        return str(self.order.get("stage") or "")

    @property
    def step_token(self) -> int | str:
        """Step identity for pid/usage/prompt files: task-scoped when it has a task."""
        marker = self.sequence or self.step
        task_id = str((self.task or {}).get("task_id") or self.order.get("task_id") or "")
        return f"{task_id}-{marker}" if task_id else marker

    def log_stem(self, suffix: str = "log") -> str:
        role = self.role or "role"
        stage = self.stage or "stage"
        marker = self.sequence or self.step
        task_id = str((self.task or {}).get("task_id") or self.order.get("task_id") or "")
        if task_id:
            return f"ev-{marker:04d}-{stage}-{task_id}-{role}.{suffix}"
        return f"ev-{marker:04d}-{stage}-{role}.{suffix}"

    def _safe_base(self) -> Path:
        """Runtime directory, refusing a symlinked or escaping path.

        `run_dir` is the workspace an executor writes (a worktree for a
        parallel task); `control_dir` is the run whose `runtime/` holds the
        prompt and usage files.  They differ for worktree steps.
        """
        control = Path(self.control_dir or self.run_dir)
        base = Path(self.runtime_dir or (control / "runtime"))
        run = control.resolve()
        if base.is_symlink():
            raise RuntimeFailure(f"runtime directory is a symlink: {base}")
        resolved = base.resolve()
        if resolved != run and run not in resolved.parents:
            raise RuntimeFailure(f"runtime directory escapes the run: {resolved}")
        resolved.mkdir(parents=True, exist_ok=True)
        return resolved

    def path_in_runtime(self, suffix: str = "log") -> Path:
        return self._safe_base() / self.log_stem(suffix)

    def path_in_executor(self, name: str = "usage.json") -> Path:
        """A path under `runtime/agent`, the only runtime subtree an adapter
        (and therefore the sandbox) may write to.

        `name` — одно безопасное имя файла без разделителей и без `..`,
        чтобы адаптер не мог записать туда что угодно (RUN-16).
        """
        base = self._safe_base() / "agent"
        parsed = Path(name)
        if not name or parsed.is_absolute() or ".." in parsed.parts or parsed.name != name:
            raise RuntimeFailure(f"refusing executor output path with separators: {name!r}")
        if base.is_symlink():
            raise RuntimeFailure(f"executor output directory is a symlink: {base}")
        base.mkdir(parents=True, exist_ok=True)
        return base / name


@runtime_checkable
class Executor(Protocol):
    """A host runtime adapter."""

    name: str

    def execute(self, order: dict[str, Any], context: RunContext) -> ExecutionResult:
        ...
