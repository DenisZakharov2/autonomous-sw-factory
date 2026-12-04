"""`factory backup` — write a signed bundle of a run."""
from __future__ import annotations

import argparse
from pathlib import Path

from ...backup import create_backup
from ..common import _print_json, _runs_root


def cmd_backup(args: argparse.Namespace) -> int:
    result = create_backup(
        args.run_id,
        args.output,
        root=_runs_root(args),
        key_file=Path(args.key_file) if args.key_file else None,
    )
    if args.json:
        _print_json(result)
    else:
        print(
            f"BACKUP {result['run_id']}: {result['files']} files "
            f"sha256={result['sha256'][:16]} bundle={result['bundle']}"
        )
    return 0


def register(sub: argparse._SubParsersAction) -> None:
    parser = sub.add_parser("backup", help="write a signed backup bundle of a run")
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--output", required=True, help="bundle directory (must not exist)")
    parser.add_argument("--key-file", help="HMAC key file (or FACTORY_BACKUP_KEY)")
    parser.add_argument("--runs-root")
    parser.add_argument("--json", action="store_true")
    parser.set_defaults(func=cmd_backup)
