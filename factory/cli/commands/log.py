"""`factory log` — journal verification, events and the audit mirror."""
from __future__ import annotations

import argparse
from pathlib import Path

from ...errors import FactoryError
from ...journal import read_events, verify_chain
from ...paths import run_dir as safe_run_dir
from ..common import _print_json, _runs_root


def cmd_log(args: argparse.Namespace) -> int:
    run_dir = safe_run_dir(args.run_id, _runs_root(args))
    if args.log_command == "show":
        _print_json(read_events(run_dir / "blackbox.jsonl"))
        return 0
    if args.log_command == "audit":
        return _cmd_log_audit(args, run_dir)
    errors = verify_chain(run_dir / "blackbox.jsonl", run_dir / "state.json")
    if errors:
        print("CHAIN VERIFICATION FAILED:")
        for error in errors:
            print(f"- {error}")
        return 1
    print(f"CHAIN OK: {run_dir / 'blackbox.jsonl'}")
    return 0


def _cmd_log_audit(args: argparse.Namespace, run_dir: Path) -> int:
    """The readable mirror of the journal, and the way to rebuild it.

    `AUDIT_TRAIL.md` is a view of the journal, never a second source of
    truth.  It can fall behind — a full disk, a permission problem — and the
    journal stays authoritative.  This command says which it is and rebuilds
    it from the journal.
    """
    from ...journal import read_events, render_audit_trail, write_audit_trail

    path = run_dir / "AUDIT_TRAIL.md"
    if path.is_symlink():
        raise FactoryError(f"AUDIT_TRAIL.md must not be a symlink: {path}")
    if getattr(args, "rebuild", False):
        write_audit_trail(run_dir)
        print(f"rebuilt: {path}")
        return 0
    events = read_events(run_dir / "blackbox.jsonl")
    if not path.exists():
        print(f"mirror missing: {path} (rebuild it with --rebuild)")
        return 1
    try:
        current = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise FactoryError(f"cannot read {path}: {exc}") from exc
    expected = render_audit_trail(events)
    if current == expected:
        print(f"mirror in sync: {path} ({len(events)} events)")
        return 0
    print(
        f"mirror out of sync: {path} ({len(events)} events in the journal). "
        "Rebuild it with --rebuild"
    )
    return 1


def register(sub: argparse._SubParsersAction) -> None:
    parser = sub.add_parser("log", help="journal commands")
    parser.add_argument("log_command", choices=["verify", "show", "audit"])
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--runs-root")
    parser.add_argument(
        "--rebuild",
        action="store_true",
        help="rebuild the AUDIT_TRAIL.md mirror from the journal (with `log audit`)",
    )
    parser.set_defaults(func=cmd_log)
