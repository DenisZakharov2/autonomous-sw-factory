"""`factory artifacts` — list the artifact registry."""
from __future__ import annotations

import argparse

from ...config import load_artifacts
from ..common import _print_json


def cmd_artifacts(args: argparse.Namespace) -> int:
    registry = load_artifacts()["artifacts"]
    rows = []
    for artifact_id, spec in registry.items():
        rows.append({"id": artifact_id, **{k: spec.get(k) for k in ("path", "owner", "template", "schema")}})
    if args.json:
        _print_json(rows)
    else:
        for row in rows:
            print(f"{row['id']:24} {row['path']:55} owner={row['owner']}")
    return 0


def register(sub: argparse._SubParsersAction) -> None:
    parser = sub.add_parser("artifacts", help="list the artifact registry")
    parser.add_argument("--json", action="store_true")
    parser.set_defaults(func=cmd_artifacts)
