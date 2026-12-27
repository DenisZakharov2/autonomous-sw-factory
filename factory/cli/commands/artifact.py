"""`factory artifact` — re-record an accepted artifact."""
from __future__ import annotations

import argparse

from ...engine import artifact_rerecord
from ..common import _print_json, _runs_root


def cmd_artifact(args: argparse.Namespace) -> int:
    event = artifact_rerecord(
        args.run_id,
        path=args.path,
        role=args.role,
        reason=args.reason,
        evidence=args.evidence or [],
        root=_runs_root(args),
        approver=getattr(args, "approver", None),
        approval_token=getattr(args, "approval_token", None),
    )
    item = event["artifacts"][0]
    if getattr(args, "json", False):
        _print_json(
            {
                "event_id": event["event_id"],
                "stage": event["stage"],
                "task_id": event["task_id"],
                "role": event["role"],
                "path": item["path"],
                "old_sha256": item["old_sha256"],
                "sha256": item["sha256"],
                "reason": event["reason"],
            }
        )
    else:
        print(
            f"RE-RECORDED {event['event_id']} {item['path']} "
            f"{item['old_sha256'][:8]} -> {item['sha256'][:8]} "
            f"stage={event['stage']} role={event['role']}"
        )
    return 0


def register(sub: argparse._SubParsersAction) -> None:
    parser = sub.add_parser(
        "artifact", help="artifact commands (re-record an accepted artifact)"
    )
    parser.add_argument(
        "artifact_command", choices=["re-record"],
        help="re-record: journal that an accepted artifact changed on purpose",
    )
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--path", required=True, help="path as written in the journal")
    parser.add_argument("--role", required=True, help="the role that owns the artifact")
    parser.add_argument("--reason", required=True, help="why the artifact changed")
    parser.add_argument("--evidence", action="append", help="evidence reference (repeatable)")
    parser.add_argument(
        "--approver",
        help="human:<id> confirming re-record of an accepted human-gated stage",
    )
    parser.add_argument("--approval-token", help="single-use token for that human approval")
    parser.add_argument("--runs-root")
    parser.add_argument("--json", action="store_true")
    parser.set_defaults(func=cmd_artifact)
