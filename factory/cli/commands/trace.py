"""`factory trace` — REQ traceability matrix."""
from __future__ import annotations

import argparse

from ...paths import run_dir as safe_run_dir
from ...trace import build_matrix
from ..common import _print_json, _runs_root


def cmd_trace(args: argparse.Namespace) -> int:
    matrix = build_matrix(safe_run_dir(args.run_id, _runs_root(args)))
    if args.json:
        _print_json(matrix)
    else:
        print(f"traceability: {matrix['covered']}/{matrix['total']} ({matrix['coverage']:.0%})")
        for row in matrix["requirements"]:
            mark = "OK" if row["covered"] else "GAP"
            print(f"  {mark} {row['req']}: tasks={row['tasks']} tests={row['tests']} acceptance={row['acceptance']!r}")
            for problem in row.get("test_problems") or []:
                print(f"      ! {problem}")
    return 0 if matrix["covered"] == matrix["total"] else 1


def register(sub: argparse._SubParsersAction) -> None:
    parser = sub.add_parser("trace", help="REQ traceability matrix")
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--runs-root")
    parser.add_argument("--json", action="store_true")
    parser.set_defaults(func=cmd_trace)
