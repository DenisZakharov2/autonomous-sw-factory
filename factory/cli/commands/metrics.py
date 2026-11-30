"""`factory metrics` — compute the eight health metrics."""
from __future__ import annotations

import argparse

from ...metrics import compute_metrics, write_metrics
from ...paths import run_dir as safe_run_dir
from ..common import _print_json, _runs_root


def cmd_metrics(args: argparse.Namespace) -> int:
    run_dir = safe_run_dir(args.run_id, _runs_root(args))
    metrics = write_metrics(run_dir) if args.write else compute_metrics(run_dir)
    _print_json(metrics)
    return 0


def register(sub: argparse._SubParsersAction) -> None:
    parser = sub.add_parser("metrics", help="compute the eight health metrics")
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--runs-root")
    parser.add_argument("--write", action="store_true")
    parser.set_defaults(func=cmd_metrics)
