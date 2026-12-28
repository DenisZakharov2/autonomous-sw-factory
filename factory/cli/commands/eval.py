"""`factory eval` — run the external eval cases against a baseline."""
from __future__ import annotations

import argparse
from pathlib import Path

from ...errors import FactoryError
from ..common import _build_executor, _print_json, _runs_root, add_executor_arguments


def cmd_eval(args: argparse.Namespace) -> int:
    from ...eval import format_eval_report, run_eval_set
    from ...observability import SpanRecorder

    if getattr(args, "timeout", None) is not None and args.timeout <= 0:
        raise FactoryError("--timeout must be greater than 0")
    for flag, value in (
        ("--budget-tokens", args.budget_tokens),
        ("--budget-minutes", args.budget_minutes),
        ("--budget-usd", args.budget_usd),
    ):
        if value is not None and value <= 0:
            raise FactoryError(f"{flag} must be greater than 0")
    budget = {
        key: value
        for key, value in (
            ("tokens", args.budget_tokens),
            ("minutes", args.budget_minutes),
            ("usd", args.budget_usd),
        )
        if value is not None
    }
    report = run_eval_set(
        Path(args.cases),
        _build_executor(args),
        root=_runs_root(args),
        baseline=Path(args.baseline) if args.baseline else None,
        update_baseline=Path(args.update_baseline) if args.update_baseline else None,
        stamp=args.stamp,
        budget=budget or None,
        only=set(args.cases_only) if args.cases_only else None,
        span_recorder=(
            SpanRecorder(args.spans_path) if getattr(args, "spans_path", None) else None
        ),
    )
    if args.json:
        _print_json(report)
    else:
        print(format_eval_report(report))
    return 0 if report["ok"] else 1


def register(sub: argparse._SubParsersAction) -> None:
    parser = sub.add_parser("eval", help="run the external eval cases against a baseline")
    parser.add_argument("--cases", default="eval/cases", help="directory with one subdirectory per case")
    parser.add_argument(
        "--case",
        action="append",
        dest="cases_only",
        metavar="ID",
        help="run only this case id (repeatable); the full set stays the default",
    )
    parser.add_argument("--baseline", help="baseline JSON (default: <cases>/../baseline.json)")
    parser.add_argument(
        "--update-baseline",
        help="rewrite this baseline from the current results (refuses a failing case)",
    )
    parser.add_argument("--stamp", help="run-id suffix (default: UTC timestamp)")
    parser.add_argument("--budget-tokens", type=int, help="override every case token budget")
    parser.add_argument("--budget-minutes", type=float, help="override every case minute budget")
    parser.add_argument("--budget-usd", type=float, help="override every case usd budget")
    parser.add_argument("--runs-root")
    parser.add_argument("--json", action="store_true")
    add_executor_arguments(parser)
    parser.set_defaults(func=cmd_eval)
