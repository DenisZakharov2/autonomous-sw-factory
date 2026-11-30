"""`factory sign` — sign the journal head into a checkpoint store."""
from __future__ import annotations

import argparse
from pathlib import Path

from ...checkpoint import sign_run
from ...paths import run_dir as safe_run_dir
from ..common import _print_json, _runs_root


def cmd_sign(args: argparse.Namespace) -> int:
    run_dir = safe_run_dir(args.run_id, _runs_root(args))
    result = sign_run(
        run_dir,
        key_file=Path(args.key_file) if args.key_file else None,
        store=Path(args.store) if args.store else None,
    )
    if args.json:
        _print_json(result)
    else:
        print(
            f"SIGNED {args.run_id}: events={result['event_count']} "
            f"key={result['key_id']} store={result['store']}"
        )
    return 0


def register(sub: argparse._SubParsersAction) -> None:
    parser = sub.add_parser("sign", help="sign the journal head into a checkpoint store")
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--key-file", help="HMAC key file (or FACTORY_JOURNAL_KEY)")
    parser.add_argument("--store", help="checkpoint store directory (outside runs/)")
    parser.add_argument("--runs-root")
    parser.add_argument("--json", action="store_true")
    parser.set_defaults(func=cmd_sign)
