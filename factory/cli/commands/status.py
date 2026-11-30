"""`factory status` — show run state."""
from __future__ import annotations

import argparse

from ...engine import status_summary
from ..common import _print_json, _runs_root


def cmd_status(args: argparse.Namespace) -> int:
    summary = status_summary(args.run_id, root=_runs_root(args))
    if args.json:
        _print_json(summary)
    else:
        print(f"run: {summary['run_id']}  mode: {summary['mode']}  stage: {summary['current_stage']} ({summary['stage_title']})")
        print(f"events: {summary['event_count']}  tasks: {summary['tasks']}")
        print(f"human_spec_approved: {summary['human_spec_approved']}  restore_drill_passed: {summary['restore_drill_passed']}")
        print("gates:")
        for name, status in summary["gate_status"].items():
            print(f"  {name}: {status}")
    return 0


def register(sub: argparse._SubParsersAction) -> None:
    parser = sub.add_parser("status", help="show run state")
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--runs-root")
    parser.add_argument("--json", action="store_true")
    parser.set_defaults(func=cmd_status)
