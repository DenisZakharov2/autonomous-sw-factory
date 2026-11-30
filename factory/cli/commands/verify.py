"""`factory verify` — deterministic run verification."""
from __future__ import annotations

import argparse
from pathlib import Path

from ...checkpoint import checkpoint_state, verify_checkpoint
from ...paths import run_dir as safe_run_dir
from ...verify import rerecord_summary, verify_run
from ..common import _print_json, _runs_root


def cmd_verify(args: argparse.Namespace) -> int:
    run_dir = safe_run_dir(args.run_id, _runs_root(args))
    errors = verify_run(run_dir, args.stage, require_gate=args.require_gate)
    errors.extend(
        verify_checkpoint(
            run_dir,
            key_file=Path(args.key_file) if args.key_file else None,
            store=Path(args.store) if args.store else None,
        )
    )
    status = checkpoint_state(
        run_dir, Path(args.store) if args.store else None
    )
    rerecords = rerecord_summary(run_dir)
    if args.json:
        _print_json(
            {
                "run_id": args.run_id,
                "stage": args.stage,
                "ok": not errors,
                "errors": errors,
                "checkpoint": status,
                "re_records": rerecords,
            }
        )
    else:
        if rerecords:
            total = sum(row["count"] for row in rerecords)
            where = ", ".join(
                f"{row['stage']}" + (f"/{row['task_id']}" if row["task_id"] else "") + f": {row['count']}"
                for row in rerecords
            )
            print(f"re-records: {total} artifact record(s) changed after acceptance ({where})")
        if errors:
            print("VERIFY FAILED:")
            for error in errors:
                print(f"- {error}")
        else:
            print(f"VERIFY OK: {run_dir} stage={args.stage or 'current'}")
            if status["status"] == "unsigned":
                print("checkpoint: unsigned (factory sign --run-id ... anchors the journal head)")
            elif status["status"] == "stale":
                print(
                    f"checkpoint: stale (signed {status['signed_event_count']} events, "
                    f"journal has {status['event_count']}) - re-sign to move the anchor"
                )
            else:
                print(f"checkpoint: {status['status']} ({status['event_count']} events)")
    return 1 if errors else 0


def register(sub: argparse._SubParsersAction) -> None:
    parser = sub.add_parser("verify", help="deterministic run verification")
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--stage")
    parser.add_argument("--require-gate", action="store_true")
    parser.add_argument("--key-file", help="HMAC key for the signed checkpoint")
    parser.add_argument("--store", help="checkpoint store directory")
    parser.add_argument("--runs-root")
    parser.add_argument("--json", action="store_true")
    parser.set_defaults(func=cmd_verify)
