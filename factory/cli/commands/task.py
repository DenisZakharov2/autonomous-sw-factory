"""`factory task` — task lifecycle commands."""
from __future__ import annotations

import argparse

from ...engine import (
    import_plan,
    task_accept,
    task_claim,
    task_reject,
    task_reset,
    task_submit,
)
from ...errors import FactoryError
from ...paths import run_dir as safe_run_dir
from ...state import load_state
from ..common import _print_json, _runs_root


def cmd_task(args: argparse.Namespace) -> int:
    if args.task_command not in {"import", "list"} and not args.task_id:
        raise FactoryError("--task-id is required for this task command")
    if args.task_command == "import":
        tasks = import_plan(args.run_id, root=_runs_root(args))
        print(f"imported {len(tasks)} tasks")
        return 0
    if args.task_command == "list":
        state = load_state(safe_run_dir(args.run_id, _runs_root(args)))
        _print_json(state["tasks"])
        return 0
    if args.task_command == "claim":
        event = task_claim(args.run_id, args.task_id, args.role, root=_runs_root(args))
    elif args.task_command == "submit":
        event = task_submit(args.run_id, args.task_id, args.role, args.artifact or [], root=_runs_root(args))
    elif args.task_command == "accept":
        event = task_accept(args.run_id, args.task_id, root=_runs_root(args))
    elif args.task_command == "reject":
        event = task_reject(args.run_id, args.task_id, args.reason, root=_runs_root(args))
    elif args.task_command == "reset":
        event = task_reset(
            args.run_id, task_id=args.task_id, approver=args.approver or "",
            reason=args.reason, root=_runs_root(args),
            approval_token=getattr(args, "approval_token", None),
        )
    else:
        raise FactoryError(f"unknown task command: {args.task_command}")
    print(f"{event['event_type']} {event['event_id']} task={args.task_id}")
    return 0


def register(sub: argparse._SubParsersAction) -> None:
    parser = sub.add_parser("task", help="task commands")
    parser.add_argument("task_command", choices=["import", "list", "claim", "submit", "accept", "reject", "reset"])
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--task-id")
    parser.add_argument("--role")
    parser.add_argument("--artifact", action="append")
    parser.add_argument("--reason", default="verification failed")
    parser.add_argument("--approver", help="human:<id> for reset")
    parser.add_argument("--approval-token", help="HMAC token required when FACTORY_APPROVAL_KEY is set")
    parser.add_argument("--runs-root")
    parser.set_defaults(func=cmd_task)
