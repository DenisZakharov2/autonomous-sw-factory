"""OpenCode adapter: `opencode run --file <prompt_file> ...`.

OpenCode v2 exposes two non-interactive entry points: the global
`--prompt ... --auto` form (which still opens the TUI scaffolding) and
`opencode run`, which streams JSON events and exits.  The adapter uses `run`
by default because a factory step must terminate on its own; `prompt` mode is
kept for older builds where `run` is unavailable.

The prompt travels as a read-only file inside the run's runtime directory and
names only its path on the command line: a full prompt in argv is visible to
every local process and hits Linux MAX_ARG_STRLEN (~128 KiB) on large roles.

The hard timeout is not optional: a build with no provider configured hangs
instead of failing, and an unbounded factory step would hang the whole run.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import subprocess
import time
from pathlib import Path
from typing import Any

from ..credential_proxy import CredentialProxy, start_credential_proxy
from .base import (
    ExecutionResult,
    RunContext,
    RuntimeFailure,
    run_bounded_subprocess,
    safe_write_text,
)
from .sandbox import sandbox_command, sandbox_env

MAX_USAGE_LINE_CHARS = 1024 * 1024


def _reject_constant(value: str) -> Any:
    raise ValueError(f"non-finite JSON constant: {value}")


def _finite_number(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    if isinstance(value, float) and not math.isfinite(value):
        return False
    return value >= 0


def _parse_usage(stdout: str) -> dict[str, Any]:  # noqa: C901
    """Best-effort: OpenCode's JSON events may carry tokens and cost."""
    tokens_in = tokens_out = 0
    usd: float | None = None
    seen_tokens = False
    for line in stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        if len(line) > MAX_USAGE_LINE_CHARS:
            continue
        try:
            event = json.loads(line, parse_constant=_reject_constant)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        part = event.get("part") if isinstance(event.get("part"), dict) else event
        usage = part.get("usage") if isinstance(part, dict) else None
        if not isinstance(usage, dict):
            usage = event.get("tokens") if isinstance(event.get("tokens"), dict) else None
        if isinstance(usage, dict):
            for key in ("input", "input_tokens", "prompt_tokens"):
                value = usage.get(key)
                if _finite_number(value):
                    tokens_in += int(value)
                    seen_tokens = True
                    break
            for key in ("output", "output_tokens", "completion_tokens"):
                value = usage.get(key)
                if _finite_number(value):
                    tokens_out += int(value)
                    seen_tokens = True
                    break
        cost = part.get("cost") if isinstance(part, dict) else None
        if _finite_number(cost):
            usd = (usd or 0.0) + float(cost)
    return {
        "tokens_total": (tokens_in + tokens_out) if seen_tokens else None,
        "tokens_in": tokens_in if seen_tokens else None,
        "tokens_out": tokens_out if seen_tokens else None,
        "usd": usd,
    }


def _error_event(stdout: str) -> str | None:
    for line in stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        if len(line) > MAX_USAGE_LINE_CHARS:
            continue
        try:
            event = json.loads(line, parse_constant=_reject_constant)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        if event.get("type") == "error":
            error = event.get("error") or {}
            message = error.get("message") if isinstance(error, dict) else str(error)
            return str(message or "opencode reported an error")
    return None


def _write_prompt_file(run_dir: Path, prompt: str, seq: int | str) -> Path:
    """Store the prompt in the run's runtime dir; only its path rides in argv."""
    path = run_dir / "runtime" / f"prompt-{seq}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    safe_write_text(path, prompt)
    return path


class OpenCodeExecutor:
    name = "opencode"

    @staticmethod
    def add_arguments(parser: argparse.ArgumentParser) -> None:
        """CLI flags only OpenCode reads; shared executor flags stay in cli/common."""
        parser.add_argument("--opencode-mode", default="run", choices=["run", "prompt"])

    def __init__(
        self,
        *,
        binary: str = "opencode",
        model: str | None = None,
        mode: str = "run",
        timeout: float = 1800.0,
        sandbox: bool = False,
        read_write: tuple[str, ...] = (),
        extra_args: tuple[str, ...] = (),
        executor_user: str | None = None,
    ) -> None:
        if mode not in {"run", "prompt"}:
            raise ValueError("opencode mode must be 'run' or 'prompt'")
        self.binary = binary
        self.model = model or os.environ.get("FACTORY_OPENCODE_MODEL")
        self.mode = mode
        self.timeout = timeout
        self.sandbox = sandbox
        self.read_write = tuple(read_write)
        self.extra_args = tuple(extra_args)
        self.executor_user = executor_user

    def command(
        self,
        prompt: str,
        run_dir: Path,
        extra_read_write: tuple[str, ...] = (),
        run_id: str = "run",
        seq: int | str = 0,
        staged: tuple[tuple[str, str], ...] = (),
        credential_proxy: CredentialProxy | None = None,
        prompt_file: Path | None = None,
    ) -> list[str]:
        if prompt_file is None:
            prompt_file = _write_prompt_file(run_dir, prompt, seq)
        pointer = (
            f"Задание на этот шаг — в приложенном файле {prompt_file}. "
            "Прочитай его и выполни."
        )
        # With a credential proxy the model is the proxy provider's model:
        # the sandbox has no direct network path to the real provider.
        model = self.model
        if credential_proxy is not None:
            model = f"factory-proxy/{credential_proxy.settings.model}"
        if self.mode == "prompt":
            cmd = [self.binary, "--prompt", pointer, "--auto", "--standalone"]
            if model:
                cmd.extend(["--model", model])
            cmd.extend(self.extra_args)
            cmd.append(str(run_dir))
        else:
            cmd = [self.binary, "run", "--auto", "--standalone", "--format", "json"]
            if model:
                cmd.extend(["--model", model])
            cmd.extend(self.extra_args)
            cmd.extend(["--file", str(prompt_file), pointer])
        return sandbox_command(
            cmd,
            run_dir,
            read_write=self.read_write + tuple(extra_read_write),
            read_only=(str(prompt_file.resolve()),),
            staged=staged,
            enabled=self.sandbox,
            executor_user=self.executor_user,
            run_id=run_id,
            seq=seq,
            network=credential_proxy is None,
            credential_proxy=credential_proxy,
        )

    def _timeout_result(
        self,
        exc: subprocess.TimeoutExpired,
        context: RunContext,
        transcript: Path,
        started: float,
    ) -> tuple[ExecutionResult, bool]:
        elapsed = time.monotonic() - started
        stop_note = ""
        stopped = True
        if self.executor_user:
            # Убит только клиент pkexec; процесс исполнителя продолжает работу.
            from . import isolation

            try:
                isolation.stop_unit(context.run_id, context.step_token, self.executor_user)
            except RuntimeFailure as stop_exc:
                stop_note = f"stop_unit failed: {stop_exc}"
                stopped = False
        stdout = (
            exc.stdout.decode("utf-8", errors="replace")
            if isinstance(exc.stdout, bytes)
            else (exc.stdout or "")
        )
        stderr = (
            exc.stderr.decode("utf-8", errors="replace")
            if isinstance(exc.stderr, bytes)
            else (exc.stderr or "")
        )
        if stop_note:
            stderr = f"{stderr}\n{stop_note}" if stderr else stop_note
        safe_write_text(
            transcript,
            f"# opencode timeout after {elapsed:.1f}s\n\n## stdout\n{stdout[-20000:]}"
            f"\n\n## stderr\n{stderr[-20000:]}\n",
        )
        return (
            ExecutionResult(
                exit_code=124,
                stdout=stdout,
                stderr=(
                    f"opencode timed out after {self.timeout:.0f}s"
                    + (f"; {stop_note}" if stop_note else "")
                ),
                summary="opencode timed out",
                usage={"seconds": round(elapsed, 3)},
                transcript_path=str(transcript),
            ),
            stopped,
        )

    def execute(  # noqa: C901
        self, _order: dict[str, Any], context: RunContext
    ) -> ExecutionResult:
        transcript = context.path_in_runtime()
        prompt_file = context.path_in_runtime("prompt.md")
        safe_write_text(prompt_file, context.prompt)
        proxy: CredentialProxy | None = None
        if self.sandbox:
            if self.executor_user:
                raise RuntimeFailure(
                    "a live OpenCode run under --executor-user has no credential "
                    "path yet: the sandbox masks the operator's provider "
                    "credentials, and the credential proxy does not own the "
                    "executor user's socket. Run without --executor-user."
                )
            proxy = start_credential_proxy(self.model, kind="opencode")
            proxy.start()
        try:
            cmd = self.command(
                context.prompt,
                context.run_dir,
                extra_read_write=context.extra_read_write,
                staged=context.extra_staged,
                run_id=context.run_id,
                seq=context.step_token,
                credential_proxy=proxy,
                prompt_file=prompt_file,
            )
        except Exception:
            if proxy is not None:
                proxy.stop()
            raise
        if self.sandbox:
            env = sandbox_env()
        else:
            env = os.environ.copy()
            env.pop("PYTHONPATH", None)
            for key in list(env):
                if key.startswith("FACTORY_"):
                    env.pop(key, None)
        if proxy is not None:
            env.update(proxy.environment())
        started = time.monotonic()
        exited = False
        try:
            completed = run_bounded_subprocess(
                cmd,
                cwd=context.run_dir,
                env=env,
                timeout=self.timeout,
                new_session=os.name == "posix" and not self.executor_user,
            )
            exited = True
        except subprocess.TimeoutExpired as exc:
            result, exited = self._timeout_result(exc, context, transcript, started)
            return result
        except FileNotFoundError:
            exited = True
            return ExecutionResult(
                exit_code=127,
                stderr=f"opencode binary not found: {self.binary}",
                summary="opencode is not installed",
            )
        finally:
            if proxy is not None:
                proxy.stop()
            if self.executor_user and exited:
                # pid-файл шага больше не нужен: процесс исполнителя завершён.
                from . import isolation

                isolation.remove_pid_file(context.run_id, context.step_token)
        elapsed = time.monotonic() - started
        error = _error_event(completed.stdout)
        exit_code = completed.returncode
        if error and exit_code == 0:
            exit_code = 1
        usage = _parse_usage(completed.stdout)
        usage["seconds"] = round(elapsed, 3)
        display = [("<prompt>" if item == context.prompt else item) for item in cmd]
        last_line = ""
        if completed.stdout.strip():
            last_line = completed.stdout.strip().splitlines()[-1][:500]
        safe_write_text(
            transcript,
            f"# opencode ({self.mode}) step {context.step} — {context.role} @ {context.stage}\n"
            f"exit_code: {exit_code}\ncommand: {' '.join(display)}\n\n"
            f"## stdout\n{completed.stdout[-40000:]}\n\n## stderr\n{completed.stderr[-20000:]}\n",
        )
        summary = error or last_line or f"opencode exited with {exit_code}"
        return ExecutionResult(
            exit_code=exit_code,
            stdout=completed.stdout,
            stderr=completed.stderr or (error or ""),
            summary=str(summary)[:2000],
            usage=usage,
            transcript_path=str(transcript),
        )
