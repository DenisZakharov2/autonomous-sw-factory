"""`factory gate` — approve, reject or accept risk on a gate."""
from __future__ import annotations

import argparse

from ...engine import accept_risk, gate_approve, gate_reject
from ..common import _runs_root


def cmd_gate(args: argparse.Namespace) -> int:
    token = getattr(args, "approval_token", None)
    if args.gate_command == "approve":
        event = gate_approve(
            args.run_id, gate_id=args.gate, approver=args.approver,
            evidence=args.evidence or [], root=_runs_root(args), approval_token=token,
        )
    elif args.gate_command == "accept-risk":
        event = accept_risk(
            args.run_id, gate_id=args.gate, approver=args.approver,
            risk=args.risk or "", mitigation=args.mitigation or "",
            expires=args.expires, root=_runs_root(args), approval_token=token,
        )
    else:
        event = gate_reject(
            args.run_id, gate_id=args.gate, approver=args.approver,
            evidence=args.evidence or [], root=_runs_root(args), approval_token=token,
        )
    print(f"{event['verdict']['status']} {event['event_id']} gate={args.gate} by={args.approver}")
    return 0


def register(sub: argparse._SubParsersAction) -> None:
    parser = sub.add_parser("gate", help="approve, reject or accept risk on a gate")
    parser.add_argument("gate_command", choices=["approve", "reject", "accept-risk"])
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--gate", required=True)
    parser.add_argument("--approver", required=True, help="human:<id> or the role that owns the gate")
    parser.add_argument("--evidence", action="append")
    parser.add_argument("--risk", help="risk description for accept-risk")
    parser.add_argument("--mitigation", help="mitigation for accept-risk")
    parser.add_argument("--expires", help="risk acceptance expiry date")
    parser.add_argument("--approval-token", help="exp.HMAC token required when FACTORY_APPROVAL_KEY is set")
    parser.add_argument("--runs-root")
    parser.set_defaults(func=cmd_gate)
