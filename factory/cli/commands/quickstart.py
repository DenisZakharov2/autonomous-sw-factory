"""`factory quickstart` — guided first run for new users.

Interactive flow:

    factory quickstart
    -> asks mode (nano/standard/enterprise/brownfield)
    -> asks run_id (validated with retry)
    -> asks sandbox (y/n)
    -> calls init_run
    -> prints the next commands

Non-interactive (for CI and scripts):

    factory quickstart --mode nano --run-id demo --yes

The command does not start a run loop; it only creates the isolated run and
points the user at `factory next` / `factory run`.
"""
from __future__ import annotations

import argparse
import sys

from ...engine import init_run
from ...errors import RunError
from ...paths import validate_run_id
from ..common import _print_json, _runs_root

MODES = ("nano", "standard", "enterprise", "brownfield")


def _ask(prompt: str, default: str | None = None) -> str:
    suffix = f" [{default}]" if default else ""
    try:
        value = input(f"{prompt}{suffix}: ").strip()
    except EOFError:
        value = ""
    if not value and default is not None:
        return default
    return value


def _ask_mode() -> str:
    while True:
        modes_str = "/".join(MODES)
        value = _ask(f"Mode ({modes_str})", "nano").lower()
        if value in MODES:
            return value
        print(f"Unknown mode '{value}'. Choose one of: {modes_str}")


def _ask_run_id() -> str:
    while True:
        value = _ask("Run id (lowercase, digits, hyphens, 1-63 chars)", "demo")
        try:
            return validate_run_id(value)
        except RunError as exc:
            print(f"Invalid run id: {exc}. Try again.")


def _ask_sandbox() -> bool:
    while True:
        value = _ask("Use sandbox (bubblewrap)?", "y").lower()
        if value in {"y", "yes", "1", "true"}:
            return True
        if value in {"n", "no", "0", "false"}:
            return False
        print("Answer yes or no.")


def cmd_quickstart(args: argparse.Namespace) -> int:
    if args.yes:
        # Non-interactive: never prompt for a value the caller omitted.
        if not args.mode:
            print("ERROR: --mode is required with --yes", file=sys.stderr)
            return 1
        if not args.run_id:
            print("ERROR: --run-id is required with --yes", file=sys.stderr)
            return 1
        mode = args.mode
        try:
            run_id = validate_run_id(args.run_id)
        except RunError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1
        sandbox = True if args.sandbox is None else bool(args.sandbox)
    else:
        # Interactive flow: flags that were passed win over the prompts.
        mode = args.mode or _ask_mode()
        if args.run_id:
            try:
                run_id = validate_run_id(args.run_id)
            except RunError as exc:
                print(f"ERROR: Invalid run id: {exc}", file=sys.stderr)
                return 1
        else:
            run_id = _ask_run_id()
        sandbox = _ask_sandbox() if args.sandbox is None else bool(args.sandbox)

    root = _runs_root(args)
    try:
        target, state, event = init_run(
            run_id,
            mode,
            root=root,
            force=False,
        )
    except RunError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    if args.json:
        _print_json(
            {
                "run_id": run_id,
                "mode": mode,
                "run_dir": str(target),
                "stage": state["current_stage"],
                "event": event["event_id"],
                "sandbox": sandbox,
                "next_command": f"factory next --run-id {run_id}",
            }
        )
    else:
        print(f"QUICKSTART_OK: {target} mode={mode} stage={state['current_stage']}")
        print()
        print("Next steps:")
        print(f"  1. factory next --run-id {run_id}    # see your first task")
        run_command = f"factory run --run-id {run_id} --executor fake"
        if not sandbox:
            run_command += " --no-sandbox"
        print(f"  2. {run_command}   # run the cycle (stops at human gates)")
        print()
        if sandbox:
            print("Sandbox: on (bubblewrap). Use --no-sandbox to disable (debugging only).")
        else:
            print("Sandbox: off. Disables the trust boundary; debugging only.")

    return 0


def register(sub: argparse._SubParsersAction) -> None:
    parser = sub.add_parser("quickstart", help="guided first run for new users")
    parser.add_argument("--mode", choices=MODES, help="run mode (nano/standard/enterprise/brownfield)")
    parser.add_argument("--run-id", help="run id (validated: lowercase, digits, hyphens)")
    parser.add_argument(
        "--yes",
        action="store_true",
        help="non-interactive: accept defaults and skip prompts (requires --mode and --run-id)",
    )
    parser.add_argument(
        "--sandbox",
        dest="sandbox",
        action="store_true",
        default=None,
        help="wrap the executor in bubblewrap (default: on for hermes/opencode)",
    )
    parser.add_argument(
        "--no-sandbox",
        dest="sandbox",
        action="store_false",
        default=None,
        help="run without the trust boundary (debugging only)",
    )
    parser.add_argument("--runs-root", help="root directory for runs (default: ./runs or FACTORY_RUNS_ROOT)")
    parser.add_argument("--json", action="store_true", help="emit JSON instead of human text")
    parser.set_defaults(func=cmd_quickstart)
