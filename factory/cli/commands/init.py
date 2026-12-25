"""`factory init` — create a new isolated run."""
from __future__ import annotations

import argparse

from ...engine import init_run
from ..common import _print_json, _runs_root


def _artifact_paths_from_args(args: argparse.Namespace) -> dict[str, str] | None:
    overrides: dict[str, str] = {}
    if getattr(args, "src_dir", None):
        overrides["product_src"] = str(args.src_dir)
    if getattr(args, "tests_dir", None):
        overrides["product_tests"] = str(args.tests_dir)
    return overrides or None


def cmd_init(args: argparse.Namespace) -> int:
    run_dir, state, event = init_run(
        args.run_id,
        args.mode,
        root=_runs_root(args),
        force=args.force,
        idea=args.idea,
        autonomy_level=getattr(args, "autonomy_level", "strict"),
        artifact_paths=_artifact_paths_from_args(args),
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
    parser.add_argument(
        "--src-dir",
        help="run-relative path for product_src (useful in brownfield mode, e.g. src)",
    )
    parser.add_argument(
        "--tests-dir",
        help="run-relative path for product_tests (useful in brownfield mode, e.g. tests)",
    )
    parser.add_argument(
        "--autonomy-level",
        default="strict",
        choices=["strict", "balanced", "aggressive"],
        help="attempt-limit multiplier frozen in state.json: strict x1 (default), "
        "balanced x2, aggressive x3 (nano only); human gates unchanged",
    )
    parser.add_argument("--json", action="store_true")
    parser.set_defaults(func=cmd_init)
