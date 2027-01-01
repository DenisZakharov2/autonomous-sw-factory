"""Hermes adapter: `hermes --usage-file <f> chat --query-file <f> --oneshot`.

The prompt travels as a read-only file inside the run's runtime directory and
only its path rides on the command line: a full prompt in argv is visible to
every local process and hits Linux MAX_ARG_STRLEN (~128 KiB) on large roles.
Hermes runs one turn and exits, and `--usage-file` writes real token counts.
That matters twice: the factory can account for cost, and a provider error is
visible even when the CLI itself exits 0.  The adapter maps `failed: true` in
the usage file to a non-zero exit code so the loop stops instead of treating
an error message as an artifact.

Some providers reject a reasoning effort they do not implement (Nemotron, for
example, accepts only none/medium/high), so the adapter sends `medium` by
default instead of leaving the choice to the global config.

The adapter also narrows the toolset: a documentation stage writes files, so
`file` is enough; `s4_build` also needs `terminal` to run the product's check
command.  The full Hermes toolset adds ~16k tokens of schemas to *every* API
call of a step, which was the largest single line item in a real run (see
`docs/runtime.md`, §5.3).
"""
from __future__ import annotations

import argparse
import contextlib
import json
import math
import os
import stat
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

MAX_USAGE_BYTES = 1024 * 1024

# Modular rejects `reasoning_effort: medium` (HTTP 400) for specific models
# that only accept none/low/high/max.
MODEL_REASONING_FALLBACKS: dict[str, dict[str, str]] = {
    "deepseek/deepseek-v4.1-flash-1214": {"medium": "high"},
}


def resolve_reasoning_effort(model: str | None, reasoning: str | None) -> str | None:
    """Return a provider-compatible reasoning effort for known model quirks."""
    if not reasoning or not model:
        return reasoning
    mapping = MODEL_REASONING_FALLBACKS.get(model.strip().lower())
    if not mapping:
        return reasoning
    return mapping.get(reasoning.strip().lower(), reasoning)


def _reject_constant(value: str) -> Any:
    raise ValueError(f"non-finite JSON constant: {value}")


def _read_usage(path: Path) -> dict[str, Any]:
    try:
        if hasattr(os, "O_NOFOLLOW"):
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        else:
            if path.is_symlink():
                return {}
            fd = os.open(path, os.O_RDONLY)
    except OSError:
        return {}
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            return {}
        chunks: list[bytes] = []
        total = 0
        while total <= MAX_USAGE_BYTES:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        raw = b"".join(chunks)
    except OSError:
        return {}
    finally:
        os.close(fd)
    if len(raw) > MAX_USAGE_BYTES:
        return {}
    try:
        data = json.loads(raw.decode("utf-8"), parse_constant=_reject_constant)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _number(value: Any) -> int | float | None:
    """A numeric usage field; booleans and negative numbers are not counts."""
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if value < 0:
        return None
    return value


def _write_prompt_file(run_dir: Path, prompt: str, seq: int | str) -> Path:
    """Store the prompt in the run's runtime dir; only its path rides in argv."""
    path = run_dir / "runtime" / f"prompt-{seq}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    safe_write_text(path, prompt)
    return path


class HermesExecutor:
    name = "hermes"

    @staticmethod
    def add_arguments(parser: argparse.ArgumentParser) -> None:
        """CLI flags only Hermes reads; shared executor flags stay in cli/common."""
        parser.add_argument(
            "--executor-tools",
            default="auto",
            help="Hermes toolsets for a step (`auto`: file, plus terminal on s4_build and every verify step; `all` keeps the full set)",
        )
        parser.add_argument(
            "--executor-skills",
            default=None,
            help="value for Hermes --skills (default: leave the host setting untouched)",
        )
        parser.add_argument("--yolo", action="store_true", help="pass --yolo to hermes")
        parser.add_argument("--reasoning", default="medium", help="reasoning effort passed to hermes")

    def __init__(
        self,
        *,
        binary: str = "hermes",
        model: str | None = None,
        reasoning: str = "medium",
        timeout: float = 1800.0,
        sandbox: bool = False,
        read_write: tuple[str, ...] = (),
        yolo: bool = False,
        toolset: str | None = "auto",
        skills: str | None = None,
        extra_args: tuple[str, ...] = (),
        executor_user: str | None = None,
    ) -> None:
        self.binary = binary
        self.model = model or os.environ.get("FACTORY_HERMES_MODEL")
        self.reasoning = reasoning
        self.timeout = timeout
        self.sandbox = sandbox
        self.read_write = tuple(read_write)
        self.yolo = yolo
        self.toolset = toolset
        self.skills = skills
        self.extra_args = tuple(extra_args)
        self.executor_user = executor_user

    def toolset_for(self, stage: str | None, *, action: str | None = None) -> str | None:
        """The narrowest toolset that can do this stage's work.

        `s4_build` runs the product's check command and `s_in` runs the real
        backup/restore drill (`git bundle`, `tar`, a restore clone), so both
        keep `terminal`.  Every verification step (`action == "verify"`) also
        needs `terminal` — the verifier runs `factory verify` and the stage's
        check commands.  Every other stage produces Markdown/JSON, which the
        `file` toolset covers; loading web, browser, delegation and image
        schemas there costs tokens without changing the artifact.
        """
        if self.toolset and self.toolset.strip().lower() == "all":
            return None
        if self.toolset and self.toolset.strip().lower() == "auto":
            verify_stages = {
                "s_in",
                "s4_build",
                "s5_acceptance",
                "s6_security",
                "s7_release",
                "s8_docs",
            }
            if action == "verify" or stage in verify_stages:
                return "file,terminal"
            return "file"
        return self.toolset

    def command(
        self,
        prompt: str,
        run_dir: Path,
        usage_file: Path,
        extra_read_write: tuple[str, ...] = (),
        stage: str | None = None,
        run_id: str = "run",
        seq: int | str = 0,
        staged: tuple[tuple[str, str], ...] = (),
        credential_proxy: CredentialProxy | None = None,
        prompt_file: Path | None = None,
        action: str | None = None,
    ) -> list[str]:
        if prompt_file is None:
            prompt_file = _write_prompt_file(run_dir, prompt, seq)
        cmd = [
            self.binary,
            "--usage-file",
            str(usage_file),
            "chat",
            "--query-file",
            str(prompt_file),
            "--oneshot",
            "--in",
            str(run_dir),
        ]
        if self.model:
            cmd.extend(["-m", self.model])
        effective_reasoning = resolve_reasoning_effort(self.model, self.reasoning)
        if effective_reasoning:
            cmd.extend(["--reasoning", effective_reasoning])
        toolset = self.toolset_for(stage, action=action)
        if toolset:
            cmd.extend(["-t", toolset])
        if self.skills is not None:
            cmd.extend(["--skills", self.skills])
        if self.yolo:
            cmd.append("--yolo")
        cmd.extend(self.extra_args)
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
            include_hermes=True,
        )

    def _stop_executor(self, context: RunContext) -> str:
        """Остановить процесс исполнителя после таймаута; вернуть заметку об ошибке."""
        if not self.executor_user:
            return ""
        # Убит только клиент pkexec; процесс исполнителя продолжает работу.
        from . import isolation

        try:
            isolation.stop_unit(context.run_id, context.step_token, self.executor_user)
        except RuntimeFailure as stop_exc:
            return f"\nfailed to stop executor process: {stop_exc}"
        return ""

    def execute(  # noqa: C901
        self, _order: dict[str, Any], context: RunContext
    ) -> ExecutionResult:
        transcript = context.path_in_runtime()
        prompt_file = context.path_in_runtime("prompt.md")
        safe_write_text(prompt_file, context.prompt)
        usage_path = context.path_in_executor(f"usage-{context.step_token}.json")
        proxy: CredentialProxy | None = None
        if self.sandbox:
            if self.executor_user:
                raise RuntimeFailure(
                    "a live Hermes run under --executor-user has no credential "
                    "path yet: the sandbox masks ~/.hermes and strips provider "
                    "keys (PR-C1), and the credential proxy does not own the "
                    "executor user's socket. Run without --executor-user."
                )
            proxy = start_credential_proxy(self.model)
            proxy.start()
        try:
            cmd = self.command(
                context.prompt,
                context.run_dir,
                usage_path,
                extra_read_write=context.extra_read_write,
                staged=context.extra_staged,
                stage=context.stage,
                run_id=context.run_id,
                seq=context.step_token,
                credential_proxy=proxy,
                prompt_file=prompt_file,
                action=_order.get("action"),
            )
        except Exception:
            if proxy is not None:
                proxy.stop()
            raise
        with contextlib.suppress(FileNotFoundError):
            usage_path.unlink()
        if self.sandbox:
            env = sandbox_env()
        else:
            # Без песочницы ключи провайдеров в окружении не вырезаются:
            # это ответственность ОС. Runtime только не подсовывает свои
            # контрольные переменные.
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
            elapsed = time.monotonic() - started
            stop_note = self._stop_executor(context)
            exited = not stop_note
            stdout = (
                exc.stdout.decode("utf-8", "replace")
                if isinstance(exc.stdout, bytes)
                else (exc.stdout or "")
            )
            stderr = (
                exc.stderr.decode("utf-8", "replace")
                if isinstance(exc.stderr, bytes)
                else (exc.stderr or "")
            )
            safe_write_text(
                transcript,
                f"# hermes timeout after {elapsed:.1f}s\n\n## stdout\n{stdout[-20000:]}"
                f"\n\n## stderr\n{stderr[-20000:]}{stop_note}\n",
            )
            return ExecutionResult(
                exit_code=124,
                stdout=stdout,
                stderr=f"hermes timed out after {self.timeout:.0f}s{stop_note}",
                summary="hermes timed out",
                usage={"seconds": round(elapsed, 3)},
                transcript_path=str(transcript),
            )
        except FileNotFoundError:
            exited = True
            return ExecutionResult(
                exit_code=127,
                stderr=f"hermes binary not found: {self.binary}",
                summary="hermes is not installed",
            )
        finally:
            if proxy is not None:
                proxy.stop()
            if self.executor_user and exited:
                # pid-файл шага больше не нужен: процесс исполнителя завершён.
                from . import isolation

                isolation.remove_pid_file(context.run_id, context.step_token)
        elapsed = time.monotonic() - started
        usage_raw = _read_usage(usage_path)
        failed = bool(usage_raw.get("failed")) or usage_raw.get("completed") is False
        exit_code = completed.returncode
        if failed and exit_code == 0:
            exit_code = 1
        tokens = _number(usage_raw.get("total_tokens"))
        usage = {
            "seconds": round(elapsed, 3),
            "tokens_total": int(tokens) if tokens is not None else None,
            "tokens_in": _number(usage_raw.get("input_tokens")),
            "tokens_out": _number(usage_raw.get("output_tokens")),
            "cache_read": _number(usage_raw.get("cache_read_tokens")),
            "api_calls": _number(usage_raw.get("api_calls")),
            "usd": _number(usage_raw.get("estimated_cost_usd")),
            "model": usage_raw.get("model"),
        }
        display = [("<prompt>" if item == context.prompt else item) for item in cmd]
        safe_write_text(
            transcript,
            f"# hermes step {context.step} — {context.role} @ {context.stage}\n"
            f"exit_code: {exit_code}\ncommand: {' '.join(display)}\n\n"
            f"## usage\n{json.dumps(usage, ensure_ascii=False, indent=2)}\n\n"
            f"## stdout\n{completed.stdout[-40000:]}\n\n## stderr\n{completed.stderr[-20000:]}\n",
        )
        stderr_text = completed.stderr or ("" if not failed else "hermes reported a failed turn")
        if exit_code != 0 and "400" in stderr_text and "reasoning_effort" in stderr_text.lower():
            stderr_text = (
                f"{stderr_text.rstrip()}\n"
                "Hint: the provider rejected reasoning_effort; retry with "
                "--reasoning high or --reasoning low."
            )
        summary = (completed.stdout or "").strip()[-2000:] or stderr_text.strip()[-2000:]
        return ExecutionResult(
            exit_code=exit_code,
            stdout=completed.stdout,
            stderr=stderr_text,
            summary=summary,
            usage=usage,
            transcript_path=str(transcript),
        )
