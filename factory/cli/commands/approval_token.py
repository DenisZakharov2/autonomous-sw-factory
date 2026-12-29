"""`factory approval-token` — mint a short-lived HMAC for one human decision."""
from __future__ import annotations

import argparse

from ...engine import approval_key_bytes, make_approval_token
from ...errors import FactoryError

APPROVAL_SUBJECT = {
    "approve": "gate",
    "reject": "gate",
    "accept-risk": "gate",
    "reset": "stage",
    "task-reset": "task-id",
    "quarantine-approve": "skill",
    "artifact-rerecord": "gate",
}


def cmd_approval_token(args: argparse.Namespace) -> int:
    if args.ttl <= 0:
        raise FactoryError("--ttl must be a positive integer")
    key = approval_key_bytes()
    if key is None:
        raise FactoryError(
            "set FACTORY_APPROVAL_KEY (at least 32 bytes) before minting a token"
        )
    wanted = APPROVAL_SUBJECT[args.action]
    given = {
        "gate": args.gate,
        "stage": args.stage,
        "task-id": args.task_id,
        "skill": getattr(args, "skill", None),
    }
    if not given[wanted] or not str(given[wanted]).strip():
        raise FactoryError(f"--{wanted} is required for action {args.action!r}")
    extra = [name for name, value in given.items() if value and name != wanted]
    if extra:
        raise FactoryError(
            f"action {args.action!r} takes only --{wanted}; drop --{', --'.join(extra)}"
        )
    subject = str(given[wanted]).strip()
    token = make_approval_token(
        key=key,
        run_id=args.run_id,
        subject=subject,
        approver=args.approver,
        action=args.action,
        ttl_s=args.ttl,
    )
    print(token)
    return 0


def register(sub: argparse._SubParsersAction) -> None:
    parser = sub.add_parser(
        "approval-token",
        help="mint a short-lived HMAC for one human decision",
        description="Mint a short-lived HMAC for one human decision. The printed "
        "token is a bearer credential — do not log it or store it in tickets.",
    )
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--approver", required=True, help="human:<id>")
    parser.add_argument(
        "--action",
        required=True,
        choices=["approve", "reject", "accept-risk", "reset", "task-reset", "quarantine-approve", "artifact-rerecord"],
    )
    parser.add_argument(
        "--gate", help="gate id for approve, reject, accept-risk and artifact-rerecord"
    )
    parser.add_argument("--stage", help="stage id for reset")
    parser.add_argument("--task-id", help="task id for task-reset")
    parser.add_argument("--skill", help="skill name for quarantine-approve")
    parser.add_argument("--ttl", type=int, default=900, help="lifetime in seconds, at most 24h")
    parser.set_defaults(func=cmd_approval_token)
