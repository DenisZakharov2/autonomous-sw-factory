"""`factory acceptance status` — derived customer-acceptance progress."""
from __future__ import annotations

import argparse

from ...artifacts import acceptance_status
from ...paths import run_dir as safe_run_dir
from ..common import _print_json, _runs_root


def cmd_acceptance(args: argparse.Namespace) -> int:
    if args.acceptance_command != "status":
        raise SystemExit("factory acceptance requires a subcommand: status")
    run_dir = safe_run_dir(args.run_id, _runs_root(args))
    _print_json(acceptance_status(run_dir, args.run_id))
    return 0


def register(sub: argparse._SubParsersAction) -> None:
    parser = sub.add_parser("acceptance", help="customer acceptance (derived, read-only)")
    parser.set_defaults(func=cmd_acceptance)
    subparsers = parser.add_subparsers(dest="acceptance_command", required=True)
    status = subparsers.add_parser(
        "status", help="acceptance progress derived from artifacts/acceptance.md"
    )
    status.add_argument("--run-id", required=True)
    status.add_argument("--runs-root")
    status.set_defaults(func=cmd_acceptance)
