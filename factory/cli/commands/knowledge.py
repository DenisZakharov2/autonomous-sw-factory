"""`factory knowledge` — lessons-learned index over previous runs."""
from __future__ import annotations

import argparse

from ...errors import FactoryError
from ...knowledge import build_knowledge_index, search_lessons
from ..common import _print_json, _runs_root


def cmd_knowledge(args: argparse.Namespace) -> int:
    if args.knowledge_command == "build":
        info = build_knowledge_index(_runs_root(args), args.index_path)
        _print_json(info)
        return 0
    if args.knowledge_command == "search":
        if args.k <= 0:
            raise FactoryError("--k must be a positive integer")
        results = search_lessons(
            args.query, root=_runs_root(args), index_path=args.index_path, k=args.k
        )
        if args.json:
            _print_json(results)
        elif not results:
            print("ничего не найдено")
        else:
            for row in results:
                print(f"{row['path']} [{row['section']}] score={row['score']:.3f}")
                print(row["text"])
                print()
        return 0
    raise SystemExit("factory knowledge requires a subcommand: build or search")


def register(sub: argparse._SubParsersAction) -> None:
    parser = sub.add_parser("knowledge", help="lessons-learned base over previous runs")
    parser.set_defaults(func=cmd_knowledge)
    subparsers = parser.add_subparsers(dest="knowledge_command", required=True)

    build = subparsers.add_parser("build", help="rebuild the JSONL index from runs")
    build.add_argument("--runs-root")
    build.add_argument("--index-path")
    build.set_defaults(func=cmd_knowledge)

    search = subparsers.add_parser("search", help="search lessons-learned entries")
    search.add_argument("--query", required=True)
    search.add_argument("--k", type=int, default=5)
    search.add_argument("--runs-root")
    search.add_argument("--index-path")
    search.add_argument("--json", action="store_true", help="print results as JSON")
    search.set_defaults(func=cmd_knowledge)
