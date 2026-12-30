"""`factory ui` — serve the read-only dashboard."""
from __future__ import annotations

import argparse


def cmd_ui(args: argparse.Namespace) -> int:
    from ...errors import FactoryError
    from ...ui.server import serve

    if not 0 <= args.port <= 65535:
        raise FactoryError(f"--port must be between 0 and 65535, got {args.port}")
    return serve(
        runs_dir=args.runs_dir,
        host=args.host,
        port=args.port,
        open_browser=args.open,
    )


def register(sub: argparse._SubParsersAction) -> None:
    parser = sub.add_parser("ui", help="serve the read-only dashboard (GET only, 127.0.0.1)")
    parser.add_argument("ui_command", nargs="?", default="serve", choices=["serve"])
    parser.add_argument("--runs-dir", help="runs directory to read (default: $FACTORY_RUNS_ROOT or ./runs)")
    parser.add_argument("--host", default="127.0.0.1", help="bind address; keep 127.0.0.1, never expose the port")
    parser.add_argument("--port", type=int, default=8420, help="port (0 picks a free one)")
    parser.add_argument("--open", action="store_true", help="open the dashboard in the default browser")
    parser.set_defaults(func=cmd_ui)
