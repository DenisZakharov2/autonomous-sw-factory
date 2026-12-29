"""`factory index` — RAG index of the factory repository."""
from __future__ import annotations

import argparse

from ...errors import FactoryError
from ...retrieval import build_index, retrieve


def cmd_index(args: argparse.Namespace) -> int:
    """RAG index of the factory repository: rebuild and search chunks."""
    if args.k <= 0:
        raise FactoryError("--k must be a positive integer")
    if args.rebuild:
        info = build_index()
        print(
            f"index rebuilt: {info['files']} files, {info['chunks']} chunks -> {info['index_dir']}"
        )
        return 0
    if args.query:
        try:
            results = retrieve(args.query, k=args.k)
        except (OSError, ValueError):
            # The index was not built yet (or is stale/corrupted): build it
            # once and answer the query instead of surfacing a raw OSError.
            build_index()
            results = retrieve(args.query, k=args.k)
        if not results:
            print("no results found")
            return 0
        for r in results:
            print(
                f"{r['path']}:{r['start_line']}-{r['end_line']} score={r['score']:.3f}"
            )
            print(r["text"].strip()[:500])
            print()
        return 0
    print("use --rebuild or --query <text>")
    return 1


def register(sub: argparse._SubParsersAction) -> None:
    parser = sub.add_parser("index", help="RAG index of the factory repository")
    parser.add_argument("--rebuild", action="store_true", help="rebuild the index of tracked files")
    parser.add_argument("--query", help="text query to search chunks")
    parser.add_argument("--k", type=int, default=5, help="number of chunks to return")
    parser.set_defaults(func=cmd_index)
