"""State consistency checks (extracted from factory/verify.py)."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from ..state import current_stage


def check_state_consistency(run_dir: Path, state: dict[str, Any], pipeline: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    if state["run_id"] != run_dir.name:
        errors.append(f"state.run_id {state['run_id']!r} does not match directory {run_dir.name!r}")
    expected_stages = {stage["id"] for stage in pipeline["stages"]}
    if set(state["stage_status"]) != expected_stages:
        errors.append("state.stage_status keys do not match pipeline stages")
    expected_gates = {stage["gate"]["id"] for stage in pipeline["stages"]}
    if set(state["gate_status"]) != expected_gates:
        errors.append("state.gate_status keys do not match pipeline gates")
    stage = current_stage(state, pipeline)
    expected_current = stage["id"] if stage else None
    if state["current_stage"] != expected_current:
        errors.append(f"state.current_stage {state['current_stage']!r} should be {expected_current!r}")
    for item in pipeline["stages"]:
        status = state["stage_status"].get(item["id"])
        gate = state["gate_status"].get(item["gate"]["id"], {})
        if gate.get("status") == "approved" and status != "accepted":
            errors.append(f"stage {item['id']}: gate approved but stage is {status!r}")
        if status == "accepted" and gate.get("status") != "approved":
            errors.append(
                f"stage {item['id']}: accepted while gate is {gate.get('status', 'missing')!r}"
            )
    return errors
