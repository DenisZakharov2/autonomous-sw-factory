"""`factory lock generate|check` — pipeline pinning (factory.lock)."""
from __future__ import annotations

import argparse
from pathlib import Path

from ...pinning import build_lock, check_lock, default_lock_path, write_lock
from ..common import _json_envelope, _print_json


def _lock_path(args: argparse.Namespace) -> Path:
    value = getattr(args, "lock", None)
    return Path(value).expanduser() if value else default_lock_path()


def cmd_lock(args: argparse.Namespace) -> int:
    path = _lock_path(args)
    if args.lock_command == "generate":
        data = build_lock()
        written = write_lock(path, data)
        _print_json(
            {
                "status": "written",
                "lock_path": str(written),
                "tree_sha256": data["tree_sha256"],
                "files": len(data["files"]),
            }
        )
        return 0
    if args.lock_command == "check":
        result = check_lock(lock_path=path)
        ok = result["status"] in {"ok", "absent"}
        if getattr(args, "json", False):
            _print_json(_json_envelope(ok, errors=result["problems"], details=result))
        else:
            _print_json(result)
        return 0 if ok else 1
    raise SystemExit("factory lock requires a subcommand: generate or check")


def register(sub: argparse._SubParsersAction) -> None:
    parser = sub.add_parser("lock", help="pipeline pinning (factory.lock tree hash)")
    parser.set_defaults(func=cmd_lock)
    subparsers = parser.add_subparsers(dest="lock_command", required=True)
    for name, help_text in (
        ("generate", "write factory.lock for the pipeline files on disk"),
        ("check", "compare factory.lock with the pipeline files on disk"),
    ):
        subparser = subparsers.add_parser(name, help=help_text)
        subparser.add_argument(
            "--lock",
            help="factory.lock path (default: factory/factory.lock next to pipeline.yaml)",
        )
        if name == "check":
            subparser.add_argument(
                "--json",
                action="store_true",
                help="stable envelope: {ok, errors, warnings, details}",
            )
        subparser.set_defaults(func=cmd_lock)
