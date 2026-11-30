"""The run lifecycle: init, next, submit, gates, tasks and escalation."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from ..config import load_pipeline, resolve_model
from ..paths import run_dir as safe_run_dir
from ..state import current_stage, load_state

from .common import VERIFIER, VERIFICATION_IDS, _model_for, verification_policy  # noqa: F401
from .core import (  # noqa: F401
    _import_plan_state,
    _prepare_plan,
    _reopen_stage_tasks,
    _require_current,
    _require_stage_status,
    _reset_rework_chain,
    _stage_entries,
    _validate_plan_graph,
)
from .verification import (  # noqa: F401
    _declared_tests,
    _feedback,
    _judged_entries,
    _latest_judgement,
    _record_verification_locked,
    _relative,
    _report_is_current,
    _task_deliverable_errors as _task_deliverable_errors,
    _verdict_is_fresh,
    _write_verification,
    record_verification as record_verification,
    stage_declares_verification,
    verification_is_stale as verification_is_stale,
    verification_report,
)

from .lifecycle import _archive_existing, init_run  # noqa: F401
from .work_order import (  # noqa: F401
    _check_stage_artifact_owners,
    _collect_paths,
    _declared_artifact_base,
    _next_role,
    _pending_artifacts,
    _root_paths,
    _stage_work_order,
    _task_entries,
    _task_work_order,
)
from .submit import artifact_rerecord, submit_work  # noqa: F401
from .next import (  # noqa: F401
    _blocked_reason,
    _blocked_work_order,
    _next_action,
    next_action,
)
from .tasks import (  # noqa: F401
    import_plan,
    task_accept,
    task_claim,
    task_reject,
    task_submit,
)

# Gate functions (moved to gates.py, re-exported here for the public surface)
from .gates import (
    APPROVAL_ACTIONS,
    DEFAULT_APPROVAL_TTL_S,
    MAX_APPROVAL_TTL_S,
    MIN_APPROVAL_KEY_BYTES,
    accept_risk,
    approval_key_bytes,
    gate_approve,
    gate_reject,
    make_approval_token,
    stage_reset,
    task_reset,
    veto,
)

__all__ = [
    # Run lifecycle
    "init_run",
    "next_action",
    "submit_work",
    "artifact_rerecord",
    "import_plan",
    "task_claim",
    "task_submit",
    "task_accept",
    "task_reject",
    "status_summary",
    "model_for",
    # Gates
    "APPROVAL_ACTIONS",
    "DEFAULT_APPROVAL_TTL_S",
    "MAX_APPROVAL_TTL_S",
    "MIN_APPROVAL_KEY_BYTES",
    "accept_risk",
    "approval_key_bytes",
    "gate_approve",
    "gate_reject",
    "make_approval_token",
    "stage_reset",
    "task_reset",
    "veto",
    # Shared constants and helpers
    "VERIFIER",
    "VERIFICATION_IDS",
    "_model_for",
    "verification_policy",
    "_import_plan_state",
    "_prepare_plan",
    "_reopen_stage_tasks",
    "_require_current",
    "_require_stage_status",
    "_reset_rework_chain",
    "_stage_entries",
    "_validate_plan_graph",
    # Verification
    "_declared_tests",
    "_feedback",
    "_judged_entries",
    "_latest_judgement",
    "_record_verification_locked",
    "_relative",
    "_report_is_current",
    "_task_deliverable_errors",
    "_verdict_is_fresh",
    "_write_verification",
    "record_verification",
    "stage_declares_verification",
    "verification_is_stale",
    "verification_report",
]


def status_summary(run_id: str, *, root: str | Path | None = None) -> dict[str, Any]:
    run_dir = safe_run_dir(run_id, root)
    state = load_state(run_dir)
    pipeline = load_pipeline()
    stage = current_stage(state, pipeline)
    tasks = list(state["tasks"].values())
    return {
        "run_id": run_id,
        "mode": state["mode"],
        "current_stage": stage["id"] if stage else None,
        "stage_title": stage["title"] if stage else "complete",
        "stage_status": state["stage_status"],
        "gate_status": {k: v["status"] for k, v in state["gate_status"].items()},
        "tasks": {
            "total": len(tasks),
            "accepted": sum(1 for task in tasks if task["status"] == "accepted"),
            "review": sum(1 for task in tasks if task["status"] == "review"),
            "escalated": sum(1 for task in tasks if task["status"] == "escalated"),
        },
        "event_count": state["event_count"],
        "last_event_hash": state["last_event_hash"],
        "human_spec_approved": state["human_spec_approved"],
        "restore_drill_passed": state["restore_drill_passed"],
    }


def model_for(tier: str) -> dict[str, str]:
    return resolve_model(tier)