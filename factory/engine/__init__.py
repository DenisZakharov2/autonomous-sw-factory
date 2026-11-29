"""The run lifecycle: init, next, submit, gates, tasks and escalation."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from ..config import (
    load_artifacts,
    load_pipeline,
    resolve_model,
)
from ..errors import RunError, VerificationError
from ..journal import (
    record_event,
    run_lock,
)
from ..paths import run_dir as safe_run_dir
from ..paths import validate_task_id
from ..state import (
    accept_task,
    claim_task,
    current_stage,
    find_stage,
    get_task,
    load_state,
    reject_task,
    save_state,
    submit_task,
)

from .common import VERIFIER, VERIFICATION_IDS, _model_for, verification_policy
from .core import (
    _import_plan_state,
    _prepare_plan,
    _reopen_stage_tasks,
    _require_current,
    _require_stage_status,
    _reset_rework_chain,
    _stage_entries,
    _validate_plan_graph,
)
from .verification import (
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


def import_plan(run_id: str, *, root: str | Path | None = None) -> list[dict[str, Any]]:
    run_dir = safe_run_dir(run_id, root)
    with run_lock(run_dir):
        state = load_state(run_dir)
        prepared = _prepare_plan(run_dir, state)
        created = _import_plan_state(run_dir, state, prepared)
        # The state is saved even when no task was added: the plan may have
        # changed the owner, the requirements or the allowed files of a task
        # that already existed.  Losing those changes would leave the
        # producer working against a plan nobody agreed to.
        save_state(run_dir, state)
        return created


def task_claim(run_id: str, task_id: str, owner: str, *, root: str | Path | None = None) -> dict[str, Any]:
    validate_task_id(task_id)
    run_dir = safe_run_dir(run_id, root)
    pipeline = load_pipeline()
    with run_lock(run_dir):
        state = load_state(run_dir)
        _require_current(state, pipeline, find_stage(pipeline, "s4_build"))
        claim_task(state, task_id, owner)
        model = _model_for(owner)
        event = record_event(
            run_dir, state, stage="s4_build", task_id=task_id, role=owner, event_type="TASK_CLAIM",
            why="Task claimed", for_what=f"Build {task_id}", action=f"{owner} claimed {task_id}",
            verdict_status="DRAFT", verified_by=owner, model_tier=model["tier"],
            model_id=model["model_id"], reasoning_effort=model["effort"],
        )
        save_state(run_dir, state)
        return event


def task_submit(run_id: str, task_id: str, role: str, artifacts: list[str], *, root: str | Path | None = None) -> dict[str, Any]:
    validate_task_id(task_id)
    if not artifacts:
        raise RunError("at least one --artifact must be provided")
    run_dir = safe_run_dir(run_id, root)
    pipeline = load_pipeline()
    with run_lock(run_dir):
        state = load_state(run_dir)
        _require_current(state, pipeline, find_stage(pipeline, "s4_build"))
        submit_task(state, task_id, role, artifacts, run_dir=run_dir)
        entries = _task_entries(
            run_dir, state["tasks"][task_id], include_verification=False
        )
        model = _model_for(role)
        event = record_event(
            run_dir, state, stage="s4_build", task_id=task_id, role=role,
            event_type="ARTIFACT_SUBMIT", why="Task submitted", for_what=f"Review {task_id}",
            action=f"Submitted {task_id}", verdict_status="DRAFT", verified_by=role,
            artifacts=entries, model_tier=model["tier"], model_id=model["model_id"],
            reasoning_effort=model["effort"],
        )
        save_state(run_dir, state)
        return event


def task_accept(run_id: str, task_id: str, *, root: str | Path | None = None) -> dict[str, Any]:
    validate_task_id(task_id)
    run_dir = safe_run_dir(run_id, root)
    pipeline = load_pipeline()
    with run_lock(run_dir):
        state = load_state(run_dir)
        registry = load_artifacts(state["mode"])
        _require_current(state, pipeline, find_stage(pipeline, "s4_build"))
        task = get_task(state, task_id)
        if task["status"] != "review":
            raise RunError(f"task {task_id} is {task['status']}, cannot accept")
        if verification_policy(state) == "role":
            report_path, report_errors, verdict, reason = verification_report(
                run_dir, registry, stage_id="s4_build", task_id=task_id
            )
            if report_errors:
                raise VerificationError(
                    f"task {task_id} has no valid verification report:\n- "
                    + "\n- ".join(report_errors[:6])
                )
            if verdict != "PASS":
                raise VerificationError(
                    f"the verifier's report for {task_id} says {verdict}: "
                    f"{reason or 'no reason given'}"
                )
            if not _verdict_is_fresh(
                run_dir, stage_id="s4_build", task_id=task_id, report_path=report_path
            ):
                raise VerificationError(
                    f"the verifier's report for {task_id} predates the last "
                    "submission: the verifier has to look at the current "
                    "artifacts again before the task can be accepted"
                )
            _record_verification_locked(
                run_dir, state, registry, stage_id="s4_build", task_id=task_id,
                evidence=[f"task {task_id} acceptance"],
            )
        else:
            _write_verification(run_dir, task)
        accept_task(state, task_id)
        entries = _task_entries(run_dir, state["tasks"][task_id])
        model = _model_for(VERIFIER, "tier-3-frontier")
        event = record_event(
            run_dir, state, stage="s4_build", task_id=task_id, role=VERIFIER,
            event_type="TASK_DONE", why="Independent verification passed", for_what=f"Accept {task_id}",
            action=f"Accepted {task_id}", verdict_status="PASS", verified_by=VERIFIER,
            evidence=[f"task {task_id} accepted"], artifacts=entries, model_tier=model["tier"],
            model_id=model["model_id"], reasoning_effort=model["effort"],
        )
        save_state(run_dir, state)
        return event


def task_reject(run_id: str, task_id: str, reason: str, *, root: str | Path | None = None) -> dict[str, Any]:
    validate_task_id(task_id)
    run_dir = safe_run_dir(run_id, root)
    pipeline = load_pipeline()
    with run_lock(run_dir):
        state = load_state(run_dir)
        registry = load_artifacts(state["mode"])
        _require_current(state, pipeline, find_stage(pipeline, "s4_build"))
        task = get_task(state, task_id)
        # A task that was never submitted, or already accepted, is not
        # something to reject: the transition would be a state the machine
        # never meant to allow.
        if task["status"] not in {"review", "in_progress"}:
            raise RunError(
                f"task {task_id} is {task['status']}; only a task in review or "
                "in progress can be rejected"
            )
        witness: list[dict[str, Any]] = []
        if verification_policy(state) == "role":
            report_path, report_errors, verdict, _report_reason = verification_report(
                run_dir, registry, stage_id="s4_build", task_id=task_id
            )
            if not report_errors and verdict == "FAIL":
                _record_verification_locked(
                    run_dir, state, registry, stage_id="s4_build", task_id=task_id,
                    evidence=[f"task {task_id} rejected: {reason}"],
                )
            if report_path.is_file():
                # A rejection is a judgement too.  Recording the bytes it
                # looked at is what lets `task_accept` tell a fresh report
                # from one that was already judged before the producer
                # changed the work: the producer can only take the task back
                # through a rejection or a human reset, and both are recorded.
                witness = _judged_entries(
                    run_dir, state, registry,
                    stage_id="s4_build", task_id=task_id, report_path=report_path,
                )
        reject_task(state, task_id, reason)
        model = _model_for(VERIFIER, "tier-3-frontier")
        event = record_event(
            run_dir, state, stage="s4_build", task_id=task_id, role=VERIFIER,
            event_type="REWORK", why="Independent verification failed", for_what=f"Rework {task_id}",
            action=f"Rejected {task_id}: {reason}", verdict_status="FAIL",
            verified_by=VERIFIER, evidence=[reason], reason_code="TASK_REJECTED",
            artifacts=witness,
            model_tier=model["tier"], model_id=model["model_id"], reasoning_effort=model["effort"],
        )
        save_state(run_dir, state)
        return event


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