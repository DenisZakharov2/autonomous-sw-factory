"""Command-line interface for the Autonomous Software Factory.

The parser is assembled from `factory.cli.commands`: one module per top-level
subcommand.  This module only wires the parser, keeps the historical
`factory.cli` imports working, and turns exceptions into exit codes.
"""
from __future__ import annotations

import argparse
import sys

from .. import __version__
from ..errors import FactoryError
from .commands import COMMANDS
from .commands.acceptance import cmd_acceptance
from .commands.approval_token import APPROVAL_SUBJECT, cmd_approval_token
from .commands.artifact import cmd_artifact
from .commands.artifacts import cmd_artifacts
from .commands.backup import cmd_backup
from .commands.budget import cmd_budget
from .commands.compare import cmd_compare
from .commands.doctor import cmd_doctor
from .commands.eval import cmd_eval
from .commands.gate import cmd_gate
from .commands.index import cmd_index
from .commands.init import cmd_init
from .commands.knowledge import cmd_knowledge
from .commands.lock import cmd_lock
from .commands.log import cmd_log
from .commands.metrics import cmd_metrics
from .commands.models import cmd_models
from .commands.next import cmd_next
from .commands.quarantine import cmd_quarantine
from .commands.quickstart import cmd_quickstart
from .commands.reliability import cmd_reliability
from .commands.restore import cmd_restore
from .commands.run import cmd_run
from .commands.setup_executor import cmd_setup_executor
from .commands.sign import cmd_sign
from .commands.stage import cmd_stage
from .commands.status import cmd_status
from .commands.submit import cmd_submit
from .commands.task import cmd_task
from .commands.trace import cmd_trace
from .commands.ui import cmd_ui
from .commands.usage import cmd_usage
from .commands.verify import cmd_verify
from .commands.veto import cmd_veto
from .common import _build_executor, _print_json, _runs_root, add_executor_arguments

__all__ = [
    "APPROVAL_SUBJECT",
    "COMMANDS",
    "_build_executor",
    "_print_json",
    "_runs_root",
    "add_executor_arguments",
    "build_parser",
    "cmd_acceptance",
    "cmd_approval_token",
    "cmd_artifact",
    "cmd_artifacts",
    "cmd_backup",
    "cmd_budget",
    "cmd_compare",
    "cmd_doctor",
    "cmd_eval",
    "cmd_gate",
    "cmd_index",
    "cmd_init",
    "cmd_knowledge",
    "cmd_lock",
    "cmd_log",
    "cmd_metrics",
    "cmd_models",
    "cmd_next",
    "cmd_quarantine",
    "cmd_quickstart",
    "cmd_reliability",
    "cmd_restore",
    "cmd_run",
    "cmd_setup_executor",
    "cmd_sign",
    "cmd_stage",
    "cmd_status",
    "cmd_submit",
    "cmd_task",
    "cmd_trace",
    "cmd_ui",
    "cmd_usage",
    "cmd_verify",
    "cmd_veto",
    "main",
]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="factory", description="Autonomous Software Factory")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)
    for module in COMMANDS:
        module.register(sub)
    return parser


def main(argv: list[str] | None = None) -> int:
    # Windows consoles default to a legacy code page (cp1252); the CLI prints
    # Russian text and JSON with non-ASCII, so pin UTF-8 on the streams.
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:  # noqa: SIM105
                reconfigure(encoding="utf-8")
            except (OSError, ValueError):  # pragma: no cover - exotic stream
                pass
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except FactoryError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return exc.exit_code
    except OSError as exc:
        # A sandboxed caller hits EROFS/EPERM on state.json or blackbox.lock;
        # that is the boundary working, not a crash worth a traceback.
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        return 130
