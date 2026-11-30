"""`factory init` — create a new isolated run."""
from __future__ import annotations

import argparse

from ...engine import init_run
from ..common import _print_json, _runs_root


def cmd_init(args: argparse.Namespace) -> int:
    run_dir, state, event = init_run(
        args.run_id, args.mode, root=_runs_root(args), force=args.force, idea=args.idea
    )
    if args.json:
        _print_json({"run_dir": str(run_dir), "state": state, "event": event})
    else:
        print(f"INIT_OK: {run_dir} mode={state['mode']} stage={state['current_stage']} event={event['event_id']}")
    return 0


def register(sub: argparse._SubParsersAction) -> None:
    parser = sub.add_parser("init", help="create a new isolated run")
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--mode", default="nano", choices=["nano", "standard", "enterprise", "brownfield"])
    parser.add_argument("--runs-root")
    parser.add_argument("--force", action="store_true", help="archive an existing run and start over")
    parser.add_argument("--idea", help="one-paragraph product idea handed to the intake stage")
    parser.add_argument("--json", action="store_true")
    parser.set_defaults(func=cmd_init)
