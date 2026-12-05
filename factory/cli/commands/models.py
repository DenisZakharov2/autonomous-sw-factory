"""`factory models` — show resolved model tiers."""
from __future__ import annotations

import argparse

from ...engine import model_for
from ..common import _print_json


def cmd_models(_args: argparse.Namespace) -> int:
    _print_json({tier: model_for(tier) for tier in ("tier-1-economy", "tier-2-balanced", "tier-3-frontier")})
    return 0


def register(sub: argparse._SubParsersAction) -> None:
    parser = sub.add_parser("models", help="show resolved model tiers")
    parser.set_defaults(func=cmd_models)
