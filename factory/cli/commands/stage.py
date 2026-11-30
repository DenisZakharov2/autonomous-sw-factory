"""`factory stage` — stage recovery commands."""
from __future__ import annotations

import argparse

from ...engine import stage_reset
from ..common import _runs_root


def cmd_stage(args: argparse.Namespace) -> int:
    event = stage_reset(
        args.run_id, stage_id=args.stage, approver=args.approver,
        reason=args.reason, root=_runs_root(args),
        approval_token=getattr(args, "approval_token", None),
    )
    print(f"{event['event_type']} {event['event_id']} stage={args.stage}")
    return 0


def register(sub: argparse._SubParsersAction) -> None:
    parser = sub.add_parser("stage", help="stage recovery commands")
    parser.add_argument("stage_command", choices=["reset"])
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--stage", required=True)
    parser.add_argument("--approver", required=True, help="human:<id>")
    parser.add_argument("--reason", required=True)
    parser.add_argument("--approval-token", help="HMAC token required when FACTORY_APPROVAL_KEY is set")
    parser.add_argument("--runs-root")
    parser.set_defaults(func=cmd_stage)
