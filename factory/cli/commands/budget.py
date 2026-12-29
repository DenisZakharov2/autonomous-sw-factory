"""`factory budget` — show attempt limits and mode budgets."""
from __future__ import annotations

import argparse

from ...config import load_budget, load_pipeline
from ...errors import FactoryError
from ...paths import run_dir as safe_run_dir
from ...state import autonomy_level_of, autonomy_multiplier, load_state
from ..common import _print_json, _runs_root


def cmd_budget(args: argparse.Namespace) -> int:
    budget = load_budget()
    pipeline = load_pipeline()
    payload: dict[str, object] = {
        "default_max_attempts": budget["default_max_attempts"],
        "max_veto_retries": budget["max_veto_retries"],
        "on_attempts_exhausted": budget.get("on_attempts_exhausted", "escalate"),
        "on_budget_exhausted": budget.get("on_budget_exhausted"),
        "on_model_unavailable": budget.get("on_model_unavailable"),
        "enforced_by_engine": ["attempts", "veto_retries"],
        "runtime_responsibility": sorted(
            name for name, enabled in (budget.get("enforce") or {}).items() if enabled
        ),
    }
    if args.run_id:
        state = load_state(safe_run_dir(args.run_id, _runs_root(args)))
        payload["mode"] = state["mode"]
        payload["autonomy_level"] = autonomy_level_of(state)
        payload["autonomy_multiplier"] = autonomy_multiplier(state)
        payload["mode_budget"] = pipeline["modes"][state["mode"]].get("budget")
        payload["attempts_used"] = {
            "gates": {
                gate_id: record["attempts"]
                for gate_id, record in state["gate_status"].items()
                if record.get("attempts")
            },
            "tasks": {
                task_id: task["attempts"]
                for task_id, task in state["tasks"].items()
                if task.get("attempts")
            },
        }
        from ...reliability import budget_block

        try:
            payload["spend"] = budget_block(args.run_id, root=_runs_root(args))
        except (FactoryError, OSError, ValueError):  # spend must never break the limits report
            payload["spend"] = {
                "tokens_spent": None,
                "tokens_cap": None,
                "usd_spent": None,
                "usd_cap": None,
                "minutes_spent": None,
                "minutes_cap": None,
                "remaining_pct": None,
                "alert": "budget_unknown",
                "error": "budget unavailable",
            }
    else:
        payload["mode_budgets"] = {
            mode: cfg.get("budget") for mode, cfg in pipeline["modes"].items()
        }
    _print_json(payload)
    return 0


def register(sub: argparse._SubParsersAction) -> None:
    parser = sub.add_parser("budget", help="show attempt limits and mode budgets")
    parser.add_argument("--run-id")
    parser.add_argument("--runs-root")
    parser.set_defaults(func=cmd_budget)
