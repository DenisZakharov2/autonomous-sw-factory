"""`factory veto` — blocking veto by a role."""
from __future__ import annotations

import argparse

from ...engine import veto
from ..common import _runs_root


def cmd_veto(args: argparse.Namespace) -> int:
    event = veto(
        args.run_id, stage_id=args.stage, role=args.role, code=args.code,
        evidence=args.evidence or [], root=_runs_root(args),
    )
    print(f"{event['verdict']['status']} {event['event_id']} veto={args.code} stage={args.stage}")
    return 0


def register(sub: argparse._SubParsersAction) -> None:
    parser = sub.add_parser("veto", help="blocking veto by a role")
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--stage", required=True)
    parser.add_argument("--role", required=True)
    parser.add_argument("--code", required=True, help="veto code, e.g. VETO-SEC-01")
    parser.add_argument("--evidence", action="append", required=True)
    parser.add_argument("--runs-root")
    parser.set_defaults(func=cmd_veto)
