"""`factory restore` — verify and install a signed backup bundle."""
from __future__ import annotations

import argparse
from pathlib import Path

from ...backup import restore_bundle
from ..common import _print_json, _runs_root


def cmd_restore(args: argparse.Namespace) -> int:
    result = restore_bundle(
        args.bundle,
        root=_runs_root(args),
        run_id=args.run_id,
        force=args.force,
        key_file=Path(args.key_file) if args.key_file else None,
    )
    if args.json:
        _print_json(result)
    else:
        message = f"RESTORED {result['run_id']} to {result['restored_to']} ({result['files']} files)"
        if result.get("archived"):
            message += f"; previous run archived to {result['archived']}"
        print(message)
    return 0


def register(sub: argparse._SubParsersAction) -> None:
    parser = sub.add_parser("restore", help="verify and restore a signed backup bundle")
    parser.add_argument("--bundle", required=True, help="bundle directory")
    parser.add_argument("--run-id", help="expected run id (must match the manifest)")
    parser.add_argument("--force", action="store_true", help="archive an existing run first")
    parser.add_argument("--key-file", help="HMAC key file (or FACTORY_BACKUP_KEY)")
    parser.add_argument("--runs-root")
    parser.add_argument("--json", action="store_true")
    parser.set_defaults(func=cmd_restore)
