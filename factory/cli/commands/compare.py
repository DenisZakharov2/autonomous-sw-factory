"""`factory compare` — delta between two runs."""
from __future__ import annotations

import argparse

from ..common import _print_json, _runs_root


def cmd_compare(args: argparse.Namespace) -> int:
    from ...compare import compare_runs, format_compare

    report = compare_runs(args.left, args.right, root=_runs_root(args))
    if args.json:
        _print_json(report)
    else:
        print(format_compare(report))
    return 0


def register(sub: argparse._SubParsersAction) -> None:
    parser = sub.add_parser("compare", help="delta between two runs")
    parser.add_argument("--left", required=True, help="left run id")
    parser.add_argument("--right", required=True, help="right run id")
    parser.add_argument("--runs-root")
    parser.add_argument("--json", action="store_true")
    parser.set_defaults(func=cmd_compare)
