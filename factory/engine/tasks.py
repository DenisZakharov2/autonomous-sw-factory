"""Task planning, claiming, submission, acceptance and rejection."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..config import load_pipeline, load_run_artifacts
from ..errors import RunError, VerificationError
from ..journal import record_event, run_lock
from ..paths import run_dir as safe_run_dir
from ..paths import validate_task_id
from ..state import (
    accept_task,
    claim_task,
    find_stage,
    get_task,
    load_state,
    reject_task,
    save_state,
    submit_task,
)
from .common import VERIFIER, _model_for, verification_policy
from .core import (
    _import_plan_state,
    _invalidate_review_gate,
    _prepare_plan,
    _require_current,
    _require_stage_status,
)
from .verification import (
    _judged_entries,
    _record_verification_locked,
    _task_deliverable_errors,
    _verdict_is_fresh,
    _write_verification,
    verification_report,
)
from .work_order import _task_entries


def _require_build_open(state: dict[str, Any], pipeline: dict[str, Any]) -> None:
    stage = find_stage(pipeline, "s4_build")
    _require_current(state, pipeline, stage)
    _require_stage_status(state, stage, {"pending", "in_progress", "review"})


def import_plan(run_id: str, *, root: str | Path | None = None) -> list[dict[str, Any]]:
    run_dir = safe_run_dir(run_id, root)
    pipeline = load_pipeline()
    stage = find_stage(pipeline, "s4_build")
    with run_lock(run_dir):
        state = load_state(run_dir)
        _require_current(state, pipeline, stage)
        _require_stage_status(state, stage, {"pending", "in_progress", "review"})
        prepared = _prepare_plan(run_dir, state)
        snapshot = {
            str(task_id): {
                key: task.get(key) for key in ("owner", "reqs", "allowed_files", "deps")
            }
            for task_id, task in state["tasks"].items()
            if task.get("status") == "pending"
        }
        created = _import_plan_state(run_dir, state, prepared)
        updated = any(
            str(task_id) in snapshot
            and snapshot[str(task_id)]
            != {key: task.get(key) for key in ("owner", "reqs", "allowed_files", "deps")}
            for task_id, task in state["tasks"].items()
            if task.get("status") == "pending"
        )
        if created or updated:
            _invalidate_review_gate(state, pipeline, "s4_build")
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
        _require_build_open(state, pipeline)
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
        _require_build_open(state, pipeline)
        submit_task(state, task_id, role, artifacts, run_dir=run_dir)
        _invalidate_review_gate(state, pipeline, "s4_build")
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
        registry = load_run_artifacts(run_dir, state)
        _require_build_open(state, pipeline)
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
            deliverable_errors = _task_deliverable_errors(run_dir, task, registry)
            if deliverable_errors:
                raise VerificationError(
                    f"task {task_id} has no valid deliverable:\n- "
                    + "\n- ".join(deliverable_errors[:6])
                )
            entries = _task_entries(run_dir, task)
            _record_verification_locked(
                run_dir, state, registry, stage_id="s4_build", task_id=task_id,
                evidence=[f"task {task_id} acceptance"],
            )
            save_state(run_dir, state)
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
        registry = load_run_artifacts(run_dir, state)
        _require_build_open(state, pipeline)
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
                if not _verdict_is_fresh(
                    run_dir, stage_id="s4_build", task_id=task_id, report_path=report_path
                ):
                    raise VerificationError(
                        "FAIL report predates the last submission; re-verify before rejecting"
                    )
                _task_entries(run_dir, task)
                _record_verification_locked(
                    run_dir, state, registry, stage_id="s4_build", task_id=task_id,
                    evidence=[f"task {task_id} rejected: {reason}"],
                )
                save_state(run_dir, state)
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
        _invalidate_review_gate(state, pipeline, "s4_build")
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
