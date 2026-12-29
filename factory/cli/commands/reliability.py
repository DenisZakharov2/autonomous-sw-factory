"""`factory reliability check` — read-only component consistency report."""
from __future__ import annotations

import argparse

from ...reliability import reliability_check
from ..common import _print_json, _runs_root


def cmd_reliability(args: argparse.Namespace) -> int:
    if args.reliability_command != "check":
        raise SystemExit("factory reliability requires a subcommand: check")
    result = reliability_check(args.run_id, root=_runs_root(args))
    # `--pretty` is accepted for compatibility; `_print_json` always indents.
    _print_json(result)
    return 0 if result["overall_status"] == "PASS" else 1


def register(sub: argparse._SubParsersAction) -> None:
    parser = sub.add_parser("reliability", help="component consistency checks (read-only)")
    parser.set_defaults(func=cmd_reliability)
    subparsers = parser.add_subparsers(dest="reliability_command", required=True)
    check = subparsers.add_parser("check", help="verify journal, state anchor, artifacts and budget")
    check.add_argument("--run-id", required=True)
    check.add_argument("--runs-root")
    check.add_argument("--pretty", action="store_true", help="pretty-print JSON (indent=2)")
    check.set_defaults(func=cmd_reliability)
