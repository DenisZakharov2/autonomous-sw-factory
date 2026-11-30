"""`factory submit` — submit artifacts for a stage."""
from __future__ import annotations

import argparse

from ...engine import submit_work
from ..common import _runs_root


def cmd_submit(args: argparse.Namespace) -> int:
    event = submit_work(
        args.run_id, stage_id=args.stage, role=args.role, artifacts=args.artifact or [],
        task_id=args.task_id, root=_runs_root(args),
    )
    print(f"SUBMITTED {event['event_id']} stage={args.stage} role={args.role}")
    return 0


def register(sub: argparse._SubParsersAction) -> None:
    parser = sub.add_parser("submit", help="submit artifacts for a stage")
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--stage", required=True)
    parser.add_argument("--role", required=True)
    parser.add_argument("--artifact", action="append")
    parser.add_argument("--task-id")
    parser.add_argument("--runs-root")
    parser.set_defaults(func=cmd_submit)
