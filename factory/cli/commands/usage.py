"""`factory usage` — read-only spend report from a run's usage ledger."""
from __future__ import annotations

import argparse
import sys

from ..common import _print_json, _runs_root


def cmd_usage(args: argparse.Namespace) -> int:
    from ...usage_report import build_usage_report, format_usage

    report, warning = build_usage_report(
        args.run_id, group_by=args.group_by, root=_runs_root(args)
    )
    if warning:
        print(warning, file=sys.stderr)
    if args.json:
        _print_json(report)
    else:
        print(format_usage(report))
    return 0


def register(sub: argparse._SubParsersAction) -> None:
    parser = sub.add_parser(
        "usage", help="read-only spend report from a run's runtime/usage.jsonl"
    )
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--runs-root")
    parser.add_argument(
        "--by",
        dest="group_by",
        default="stage",
        choices=["stage", "task", "role"],
        help="group by pipeline stage (default), task id or role",
    )
    parser.add_argument("--json", action="store_true")
    parser.set_defaults(func=cmd_usage)
