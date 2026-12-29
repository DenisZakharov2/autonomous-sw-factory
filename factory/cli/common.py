"""Helpers shared by the CLI command modules."""
from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path

from ..errors import FactoryError


def _require_positive_finite(flag: str, value: float) -> None:
    """Reject NaN, infinities and non-positive values for numeric CLI flags."""
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value <= 0
    ):
        raise FactoryError(f"{flag} must be a finite number greater than 0")


def _print_json(data: object) -> None:
    print(json.dumps(data, indent=2, ensure_ascii=False))


def _json_envelope(
    ok: bool,
    *,
    errors: list[str] | None = None,
    warnings: list[str] | None = None,
    details: dict | None = None,
) -> dict:
    """Stable shape for diagnostic `--json` output and the read-only MCP server."""
    return {
        "ok": bool(ok),
        "errors": list(errors or []),
        "warnings": list(warnings or []),
        "details": dict(details or {}),
    }


def _runs_root(args: argparse.Namespace) -> Path | None:
    value = getattr(args, "runs_root", None)
    return Path(value) if value else None


def add_executor_arguments(parser: argparse.ArgumentParser) -> None:
    """Executor options shared by `factory run` and `factory eval`."""
    parser.add_argument(
        "--executor", default="fake", choices=["fake", "opencode", "hermes", "replay"]
    )
    parser.add_argument(
        "--replay-from",
        help="replay cassette for --executor replay (recorded with --record-replay)",
    )
    parser.add_argument(
        "--record-replay",
        dest="record_replay",
        help="also record this run into a replay cassette at this path",
    )
    parser.add_argument(
        "--spans-path",
        help="append OpenTelemetry-style spans JSONL to this path "
        "(the FACTORY_SPANS_PATH env var does the same without the flag)",
    )
    parser.add_argument("--executor-model", help="model override handed to the executor CLI")
    # Adapter-owned flags: each runtime module declares the options only it
    # reads, so this shared block stays generic.
    from ..runtime.hermes import HermesExecutor
    from ..runtime.opencode import OpenCodeExecutor

    HermesExecutor.add_arguments(parser)
    OpenCodeExecutor.add_arguments(parser)
    parser.add_argument("--timeout", type=float, default=1800.0, help="per-step timeout in seconds")
    sandbox = parser.add_mutually_exclusive_group()
    sandbox.add_argument(
        "--sandbox",
        dest="sandbox",
        action="store_true",
        default=None,
        help="wrap the executor in bubblewrap (default for hermes/opencode)",
    )
    sandbox.add_argument(
        "--no-sandbox",
        dest="sandbox",
        action="store_false",
        help="run the executor without the trust boundary (debugging only)",
    )
    parser.add_argument("--sandbox-rw", action="append", help="extra path the sandboxed executor may write (repeatable)")
    parser.add_argument(
        "--allow-unsafe-no-sandbox",
        action="store_true",
        help="allow --no-sandbox together with --executor-user (the control "
        "plane is left without a boundary; debugging only)",
    )
    parser.add_argument(
        "--executor-user",
        nargs="?",
        const="factory-executor",
        default=None,
        metavar="USER",
        help="EXPERIMENTAL: run the executor as a separate Unix user via the "
        "root helper (default: factory-executor; one-time `factory setup-executor` "
        "required; live adapters with the sandbox are refused fail-closed)",
    )
    parser.add_argument(
        "--fake-scenario",
        default="ok",
        choices=[
            "ok",
            "break-artifact",
            "write-state",
            "escape",
            "slow",
            "verification-fail",
            "verification-invalid",
        ],
    )


def _maybe_record(args: argparse.Namespace, executor):
    """Wrap `executor` in a cassette recorder when --record-replay is set."""
    record_path = getattr(args, "record_replay", None)
    if not record_path:
        return executor
    from ..runtime.replay import RecordingExecutor

    return RecordingExecutor(executor, record_path)


def _build_executor(args: argparse.Namespace):
    if args.executor == "replay":
        from ..runtime.replay import ReplayExecutor

        if getattr(args, "record_replay", None):
            raise FactoryError("--record-replay cannot record a replay; replay is already fixed")
        source = getattr(args, "replay_from", None)
        if not source:
            raise FactoryError("--executor replay requires --replay-from <cassette>")
        return ReplayExecutor(source)
    if args.executor == "fake":
        from ..runtime.fake import FakeExecutor

        return _maybe_record(args, FakeExecutor(scenario=args.fake_scenario))
    # A real CLI is untrusted code: the sandbox is the trust boundary and is on
    # unless the operator explicitly turns it off.
    sandbox = True if args.sandbox is None else bool(args.sandbox)
    executor_user = getattr(args, "executor_user", None)
    if not sandbox:
        if executor_user and not getattr(args, "allow_unsafe_no_sandbox", False):
            # Without the sandbox the separate user is the only boundary left,
            # and it is not a boundary for the control plane: the executor can
            # write the report, the journal and the state.  A warning in
            # stderr is easy to miss in a log; a refusal is not.
            raise FactoryError(
                "--no-sandbox together with --executor-user leaves the control "
                "plane without a boundary: the executor can write the journal "
                "and close its own gates. Run with the sandbox, or pass "
                "--allow-unsafe-no-sandbox if you know what you are doing."
            )
        print(
            "WARNING: --no-sandbox disables the trust boundary; the executor can "
            "write state.json and close its own gates (tripwire detects it, but "
            "after the fact).",
            file=sys.stderr,
        )
    if args.executor == "opencode":
        from ..runtime.opencode import OpenCodeExecutor

        return _maybe_record(
            args,
            OpenCodeExecutor(
                model=args.executor_model,
                mode=args.opencode_mode,
                timeout=args.timeout,
                sandbox=sandbox,
                read_write=tuple(args.sandbox_rw or ()),
                executor_user=executor_user,
            ),
        )
    from ..runtime.hermes import HermesExecutor

    toolset = None if (args.executor_tools or "").strip().lower() in {"", "all"} else args.executor_tools
    return _maybe_record(args, HermesExecutor(
        model=args.executor_model,
        reasoning=args.reasoning,
        timeout=args.timeout,
        sandbox=sandbox,
        read_write=tuple(args.sandbox_rw or ()),
        yolo=args.yolo,
        toolset=toolset,
        skills=args.executor_skills,
        executor_user=executor_user,
    ))
