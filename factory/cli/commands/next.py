"""`factory next` — print the next work order as JSON."""
from __future__ import annotations

import argparse

from ...engine import next_action
from ..common import _print_json, _runs_root


def cmd_next(args: argparse.Namespace) -> int:
    order = next_action(args.run_id, root=_runs_root(args))
    _print_json(order)
    return 0 if order["action"] != "blocked" else 1


def register(sub: argparse._SubParsersAction) -> None:
    parser = sub.add_parser("next", help="print the next work order as JSON")
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--runs-root")
    parser.set_defaults(func=cmd_next)
