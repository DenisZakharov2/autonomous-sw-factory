"""Next-action logic: blocked detection and work-order dispatch."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..config import load_pipeline, load_run_artifacts, validate_against_schema
from ..errors import RunError
from ..paths import run_dir as safe_run_dir
from ..pipeline import effective_roles
from ..state import current_stage, load_state, stage_gate
from .work_order import _stage_work_order, _task_work_order


def _blocked_reason(state: dict[str, Any], stage: dict[str, Any]) -> tuple[str, str | None]:
    status = state["stage_status"].get(stage["id"])
    if status in {"escalated", "blocked"}:
        return f"stage {stage['id']} is {status}", None
    for task in state["tasks"].values():
        if task.get("stage") == stage["id"] and task["status"] in {"escalated", "blocked"}:
            return f"task {task['task_id']} is {task['status']}", str(task["task_id"])
    return "", None


def _blocked_work_order(
    run_id: str,
    stage: dict[str, Any],
    reason: str,
    task_id: str | None,
    pipeline: dict[str, Any],
    state: dict[str, Any],
) -> dict[str, Any]:
    if task_id:
        next_command = (
            f"factory task reset --run-id {run_id} --task-id {task_id} "
            "--approver human:<id> --reason <text>"
        )
    else:
        next_command = (
            f"factory gate accept-risk --run-id {run_id} --gate {stage['gate']['id']} "
            "--approver human:<id> --risk <text> --mitigation <text>"
        )
    return {
        "schema_version": "1.0.0",
        "action": "blocked",
        "run_id": run_id,
        "stage": stage["id"],
        "stage_title": stage["title"],
        "roles": effective_roles(pipeline, state["mode"], stage),
        "task_id": task_id,
        "artifacts": [],
        "pending_artifacts": [],
        "next_role": None,
        "instructions": (
            f"Human decision required: {reason}. Review the journal with "
            f"`factory log show --run-id {run_id}`, then accept the risk or reset the stage."
        ),
        "gate": stage["gate"],
        "next_command": next_command,
    }


def _next_action(
    run_id: str, *, root: str | Path | None = None
) -> tuple[dict[str, Any], dict[str, Any]]:
    run_dir = safe_run_dir(run_id, root)
    state = load_state(run_dir)
    pipeline = load_pipeline()
    registry = load_run_artifacts(run_dir, state)
    stage = current_stage(state, pipeline)
    if stage is None:
        return {
            "schema_version": "1.0.0",
            "action": "complete",
            "run_id": run_id,
            "stage": None,
            "stage_title": "Run complete",
            "roles": [],
            "task_id": None,
            "artifacts": [],
            "pending_artifacts": [],
            "next_role": None,
            "instructions": "All stages are accepted.",
            "gate": None,
            "next_command": f"factory metrics --run-id {run_id}",
        }, state
    blocked, blocked_task = _blocked_reason(state, stage)
    if blocked:
        return (
            _blocked_work_order(run_id, stage, blocked, blocked_task, pipeline, state),
            state,
        )
    gate = stage_gate(state, stage)
    if gate.get("status") == "approved":
        raise RunError(
            f"stage {stage['id']}: gate is approved but the stage is "
            f"{state['stage_status'].get(stage['id'])!r}; run factory verify"
        )
    if stage["id"] == "s4_build":
        tasks = [task for task in state["tasks"].values() if task.get("stage") == "s4_build"]
        if not tasks:
            # `factory next` is read-only: it never imports the plan.  Tell the
            # caller to run `factory task import` explicitly instead of
            # silently mutating state, the journal and the filesystem.
            return {
                "schema_version": "1.0.0",
                "action": "blocked",
                "run_id": run_id,
                "stage": stage["id"],
                "stage_title": stage["title"],
                "roles": effective_roles(pipeline, state["mode"], stage),
                "task_id": None,
                "artifacts": [],
                "pending_artifacts": [],
                "next_role": None,
                "instructions": (
                    f"stage {stage['id']} has no imported tasks yet. Run "
                    f"`factory task import --run-id {run_id}` to create them "
                    "from the plan, then `factory next` again."
                ),
                "gate": stage["gate"],
                "next_command": f"factory task import --run-id {run_id}",
            }, state
        if tasks:
            review = [task for task in tasks if task["status"] == "review"]
            active = [task for task in tasks if task["status"] == "in_progress"]
            ready = [
                task
                for task in tasks
                if task["status"] == "pending"
                and all(
                    state["tasks"].get(dep, {}).get("status") == "accepted"
                    for dep in task.get("deps", [])
                )
            ]
            if review:
                return (
                    _task_work_order(run_dir, run_id, stage, review[0], pipeline, registry),
                    state,
                )
            if active:
                return (
                    _task_work_order(run_dir, run_id, stage, active[0], pipeline, registry),
                    state,
                )
            if ready:
                return (
                    _task_work_order(run_dir, run_id, stage, ready[0], pipeline, registry),
                    state,
                )
            if any(task["status"] == "pending" for task in tasks):
                return {
                    "schema_version": "1.0.0",
                    "action": "wait",
                    "run_id": run_id,
                    "stage": stage["id"],
                    "stage_title": stage["title"],
                    "roles": [],
                    "task_id": None,
                    "artifacts": [],
                    "pending_artifacts": [],
                    "next_role": None,
                    "instructions": "All remaining tasks wait on unfinished dependencies.",
                    "gate": stage["gate"],
                    "next_command": f"factory status --run-id {run_id} --json",
                }, state
    return _stage_work_order(run_dir, run_id, state, stage, pipeline, registry), state


def _decorate_work_order(
    order: dict[str, Any],
    run_id: str,
    root: str | Path | None,
    state: dict[str, Any],
) -> dict[str, Any]:
    """Attach budget/reliability context (and recovery hints when blocked).

    Additive only: `action` is never rewritten — a `blocked` order stays
    `blocked` and its unblocking still requires a human approver. The
    `recovery` block tells the agent what it may prepare on its own
    (regenerate artifacts, fix the deliverable, re-run verify) while the
    human decides; attempt counters are the engine's existing ones.
    """
    from ..config import load_budget, load_pipeline
    from ..reliability import RECOMMENDED_CHECKS, budget_block
    from ..state import autonomy_level_of, effective_max_attempts

    try:
        order["budget"] = budget_block(run_id, root=root)
    except Exception:  # a broken usage ledger must not break `factory next`
        order["budget"] = {
            "tokens_spent": None,
            "tokens_cap": None,
            "usd_spent": None,
            "usd_cap": None,
            "minutes_spent": None,
            "minutes_cap": None,
            "remaining_pct": None,
            "alert": "budget_unknown",
        }
    order["reliability"] = {
        "recommended_checks": list(RECOMMENDED_CHECKS),
        "hint": (
            f"Run `factory reliability check --run-id {run_id}` before submit/verify; "
            "on NEEDS_RECOVERY follow the recovery-loop protocol (skill "
            "reliability-autonomy) within the attempt caps in `factory budget`."
        ),
        "customer_criteria_ref": "artifacts/acceptance.md",
    }
    if order.get("action") == "blocked":
        budget = load_budget()
        task_id = order.get("task_id")
        if task_id and task_id in state.get("tasks", {}):
            attempts = int(state["tasks"][task_id].get("attempts") or 0)
            base_attempts = int(budget["default_max_attempts"])
        else:
            gate = order.get("gate") or {}
            record = (state.get("gate_status") or {}).get(str(gate.get("id")), {})
            attempts = int(record.get("attempts") or 0)
            stage: dict[str, Any] = next(
                (s for s in load_pipeline()["stages"] if s["id"] == order.get("stage")),
                {},
            )
            # Same base the gate enforcer uses, then the autonomy multiplier:
            # the hint must quote the limit that actually escalated the run.
            base_attempts = min(
                int(stage.get("max_attempts", budget["default_max_attempts"])),
                int(budget["max_veto_retries"]),
            )
        order["recovery"] = {
            "max_attempts": effective_max_attempts(state, base_attempts),
            "current_attempt": attempts,
            "allowed_actions": ["regenerate_artifact", "fix_deliverable", "rerun_verify"],
            "human_action_required": True,
            "autonomy_level": autonomy_level_of(state),
        }
    return order


def next_action(run_id: str, *, root: str | Path | None = None) -> dict[str, Any]:
    """Return the next work order, validated against its own schema."""
    order, state = _next_action(run_id, root=root)
    order = _decorate_work_order(order, run_id, root, state)
    validate_against_schema(order, "work-order.schema.json", f"work order ({order['action']})")
    return order