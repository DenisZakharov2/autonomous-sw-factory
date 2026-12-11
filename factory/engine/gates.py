"""Human gates, approval tokens, and gate decision logic."""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import os
import secrets
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from ..checkpoint import store_dir as checkpoint_store_dir
from ..config import PACKAGE_ROOT, load_artifacts, load_budget, load_pipeline
from ..errors import RunError, VerificationError
from ..journal import read_events, record_event, run_lock, utc_now
from ..paths import run_dir as safe_run_dir
from ..paths import validate_task_id
from ..pipeline import effective_roles
from ..policies import evaluate_policies
from ..state import (
    effective_max_attempts,
    find_stage,
    gate_record,
    load_state,
    save_state,
    set_current_stage,
    stage_gate,
)
from ..verify import parse_role, verify_run
from .common import VERIFIER, _model_for, verification_policy
from .core import (
    _import_plan_state,
    _prepare_plan,
    _reopen_stage_tasks,
    _require_current,
    _require_stage_status,
    _reset_rework_chain,
    _stage_entries,
)
from .verification import (
    _judged_entries,
    _latest_judgement,
    _record_verification_locked,
    _verdict_is_fresh,
    stage_declares_verification,
    verification_report,
)

APPROVAL_ACTIONS = frozenset({"approve", "reject", "accept-risk", "reset", "task-reset"})
MAX_APPROVAL_TTL_S = 24 * 60 * 60
DEFAULT_APPROVAL_TTL_S = 15 * 60
MIN_APPROVAL_KEY_BYTES = 32

# JTI (JWT ID) namespace for spent approval tokens
JTI_STORE_NAME = "approval-jti.json"


def _jti_store_path() -> Path:
    """Path to the JTI store (outside runs/)."""
    return checkpoint_store_dir() / JTI_STORE_NAME


def _load_jti_store() -> set[str]:
    """Load the set of spent JTIs from the checkpoint store."""
    path = _jti_store_path()
    if not path.is_file():
        return set()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return set(data.get("spent_jtis", []))
    except (json.JSONDecodeError, OSError):
        return set()


def _save_jti_store(jtis: set[str]) -> None:
    """Save the set of spent JTIs to the checkpoint store atomically."""
    path = _jti_store_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {"spent_jtis": sorted(jtis)}
    content = (json.dumps(data, indent=2, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
    # Use atomic write via temp file
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_bytes(content)
    tmp.replace(path)
    path.chmod(0o600)


def _is_jti_spent(jti: str) -> bool:
    """Check if a JTI has already been spent."""
    return jti in _load_jti_store()


def _mark_jti_spent(jti: str) -> None:
    """Mark a JTI as spent."""
    jtis = _load_jti_store()
    jtis.add(jti)
    _save_jti_store(jtis)


def approval_key_bytes() -> bytes | None:
    """HMAC key for human decisions, or None when the gate is unauthenticated.

    A set but short key is refused: falling through to "unauthenticated" would
    turn a typo into a bypass. The key is the raw bytes of the variable — the
    same convention as the journal key file — and must be at least 32 bytes.
    """
    env = os.environ.get("FACTORY_APPROVAL_KEY", "")
    if not env.strip():
        return None
    raw = env.strip().encode("utf-8")
    if len(raw) < MIN_APPROVAL_KEY_BYTES:
        raise RunError(
            f"FACTORY_APPROVAL_KEY is {len(raw)} bytes; "
            f"need at least {MIN_APPROVAL_KEY_BYTES}"
        )
    return raw


def make_approval_token(
    *,
    key: bytes,
    run_id: str,
    subject: str,
    approver: str,
    action: str,
    ttl_s: int = DEFAULT_APPROVAL_TTL_S,
    now: int | None = None,
) -> str:
    """Token `exp.jti.hmac` bound to one run, one subject, one approver, one action.

    The JTI (JWT ID) is a unique identifier for this token, generated using
    cryptographically secure random bytes. It enables replay protection by
    tracking spent tokens in a checkpoint store outside runs/.
    """
    if action not in APPROVAL_ACTIONS:
        raise RunError(f"unknown approval action {action!r}")
    if not 1 <= int(ttl_s) <= MAX_APPROVAL_TTL_S:
        raise RunError(f"approval ttl must be 1..{MAX_APPROVAL_TTL_S} seconds")
    exp = int(now if now is not None else time.time()) + int(ttl_s)
    jti = secrets.token_urlsafe(16)
    digest = hmac.new(
        key,
        f"{run_id}|{subject}|{approver}|{action}|{exp}|{jti}".encode(),
        hashlib.sha256,
    ).hexdigest()
    return f"{exp}.{jti}.{digest}"


def _check_human_approval(
    run_id: str, gate_id: str, approver: str, token: str | None, action: str
) -> str:
    """Mandatory HMAC check for human gates (fail-closed).

    A human decision MUST carry a token `exp.jti.hmac` bound to one run,
    one subject, one approver, one action, and a unique JTI. The expiry
    is at most 24 hours ahead. The JTI is stored in a checkpoint store
    outside runs/ to prevent replay across runs and machine restarts.
    Without FACTORY_APPROVAL_KEY set, human gates are refused entirely.
    """
    if action not in APPROVAL_ACTIONS:
        raise RunError(f"unknown approval action {action!r}")
    key = approval_key_bytes()
    if key is None:
        raise RunError(
            "FACTORY_APPROVAL_KEY is not set: human gate decisions require "
            "an approval key. Set FACTORY_APPROVAL_KEY (at least 32 bytes) "
            "in the environment to enable human gates."
        )
    if not token or token.count(".") != 2:
        raise RunError(
            "FACTORY_APPROVAL_KEY is set: a valid --approval-token is required "
            "for human gate decisions (format: exp.jti.hmac)"
        )
    exp_text, jti, digest = token.split(".", 2)
    try:
        exp = int(exp_text)
    except ValueError as exc:
        raise RunError("approval token expiry is not an integer") from exc
    now = int(time.time())
    if exp < now:
        raise RunError("approval token has expired; mint a new --approval-token")
    if exp > now + MAX_APPROVAL_TTL_S:
        raise RunError("approval token expiry is too far in the future")
    # Check JTI replay protection
    if _is_jti_spent(jti):
        raise RunError(f"approval token replay detected: jti {jti} has already been used")
    expected = hmac.new(
        key,
        f"{run_id}|{gate_id}|{approver}|{action}|{exp}|{jti}".encode(),
        hashlib.sha256,
    ).hexdigest()
    if not hmac.compare_digest(expected, digest):
        raise RunError(
            "approval token does not match this run, gate, approver and action"
        )
    # Mark JTI as spent
    _mark_jti_spent(jti)
    return "hmac"


def _check_gate_approver(stage: dict[str, Any], approver: str) -> None:
    """A gate is decided only by its declared approvers, on approve and on reject."""
    gate_id = stage["gate"]["id"]
    approvers = stage["gate"].get("approvers", [stage["gate"].get("approver", "human")])
    if not approvers:
        raise RunError(f"gate {gate_id} has no approvers configured")
    # Check if approver is in the allowed list
    if "human" in approvers:
        # Legacy: any human:* is allowed
        if not approver.startswith("human:"):
            raise RunError(f"gate {gate_id} requires a human approver, got {approver!r}")
    elif approver not in approvers:
        raise RunError(f"gate {gate_id} must be decided by one of {approvers}, got {approver!r}")


def gate_approve(  # noqa: C901
    run_id: str,
    *,
    gate_id: str,
    approver: str,
    evidence: list[str],
    root: str | Path | None = None,
    approval_token: str | None = None,
) -> dict[str, Any]:
    run_dir = safe_run_dir(run_id, root)
    pipeline = load_pipeline()
    stage = next((s for s in pipeline["stages"] if s["gate"]["id"] == gate_id), None)
    if stage is None:
        raise RunError(f"unknown gate: {gate_id}")
    _check_gate_approver(stage, approver)
    approval = (
        _check_human_approval(run_id, gate_id, approver, approval_token, "approve")
        if approver.startswith("human:")
        else "role"
    )
    with run_lock(run_dir):
        state = load_state(run_dir)
        registry = load_artifacts(state["mode"])
        _require_current(state, pipeline, stage)
        _require_stage_status(state, stage, {"review"})
        errors = verify_run(run_dir, stage["id"], require_gate=False)
        if errors:
            raise VerificationError("gate preconditions failed:\n- " + "\n- ".join(errors))
        if verification_policy(state) == "role" and stage_declares_verification(
            registry, stage
        ):
            if approver != VERIFIER:
                raise VerificationError(
                    f"gate {gate_id} closes a stage that requires an independent "
                    f"verification report; only {VERIFIER} may approve it"
                )
            path, report_errors, verdict, reason = verification_report(
                run_dir, registry, stage_id=stage["id"]
            )
            if report_errors:
                raise VerificationError(
                    "gate requires a valid verification report:\n- "
                    + "\n- ".join(report_errors[:6])
                )
            if verdict != "PASS":
                raise VerificationError(
                    f"the verifier's report says {verdict}: {reason or 'no reason given'}"
                )
            if not _verdict_is_fresh(
                run_dir, stage_id=stage["id"], task_id=None, report_path=path
            ):
                raise VerificationError(
                    f"the verifier's report for {stage['id']} predates the last "
                    "submission: the verifier has to look at the current "
                    "artifacts again before this gate can close"
                )
            # The verdict is recorded before the gate decision, so the journal
            # always reads producer → VERIFY → GATE_DECISION.
            verify_event = _record_verification_locked(
                run_dir, state, registry, stage_id=stage["id"], task_id=None,
                evidence=[f"gate {gate_id} approval"],
            )
            evidence = list(evidence) + [f"VERIFY {verify_event['event_id']}"]
        # Operator policies are evaluated after all built-in gates and before
        # the decision is recorded.  A required failure is a VerificationError,
        # not a journaled FAIL: the gate never closes and the stage stays in
        # review for rework.  Optional failures are recorded as evidence only.
        policy_result = evaluate_policies(run_dir, gate_id, registry=registry)
        if not policy_result.ok:
            raise VerificationError(
                "gate policies failed:\n- " + "\n- ".join(policy_result.failures)
            )
        evidence = list(evidence) + policy_result.evidence
        entries = _stage_entries(run_dir, stage, pipeline, registry, state)
       
        # Multi-approver logic
        gate = stage_gate(state, stage)
        _validate_gate_external_webhook(gate)
        _validate_gate_approval_ttl(gate)
        
        if gate["status"] == "approved":
            raise RunError(f"gate {gate_id} already approved")

        # A rejection closes the decision about the previous artifacts.  The
        # reject reopened the stage for rework; by now `_require_stage_status`
        # and the verdict-freshness checks above have established that new work
        # reached review with a PASS about the current bytes.  That starts a
        # new approval cycle: old partial approvals do not carry over.  The
        # attempts counter stays, so three failed decisions still escalate.
        if gate["status"] == "rejected":
            gate["status"] = "pending"
            gate["approvals"] = []
            gate["decided_by"] = None
            gate["decided_at"] = None

        # Check for duplicate approval
        if any(a["approver"] == approver for a in gate["approvals"]):
            raise RunError(f"{approver} already approved this gate")
        
        # Add approval
        jti = None
        if approval != "role":  # noqa: SIM102
            # Extract JTI from token for human approvals
            # The token format is exp.jti.hmac
            if approval_token and approval_token.count(".") == 2:
                with contextlib.suppress(ValueError, IndexError):
                    jti = approval_token.split(".")[1]
        gate["approvals"].append({
            "approver": approver,
            "action": "approve",
            "at": utc_now(),
            "jti": jti,
        })
        
        required = gate["required_approvals"]
        if len(gate["approvals"]) >= required:
            # All required approvals reached - approve the gate
            gate["status"] = "approved"
            gate["decided_by"] = approver
            gate["decided_at"] = utc_now()
            gate["evidence"] = evidence
            state["stage_status"][stage["id"]] = "accepted"
            
            # Handle special stages
            if stage["id"] == "s1_spec":
                state["human_spec_approved"] = True
            if stage["id"] == "s_in":
                state["restore_drill_passed"] = True
            set_current_stage(state, pipeline)
            
            model = _model_for("00-orchestrator" if approver.startswith("human:") else approver, "tier-3-frontier")
            role = "00-orchestrator" if approver.startswith("human:") else approver
            event = record_event(
                run_dir,
                state,
                stage=stage["id"],
                task_id=None,
                role=role,
                event_type="GATE_DECISION",
                why=f"Gate {gate_id} decision",
                for_what=f"Close {stage['id']}",
                action=f"Gate {gate_id} approved by {approver} (approval: {approval})",
                verdict_status="PASS",
                verified_by=approver,
                evidence=evidence or ["gate approved"],
                artifacts=entries,
                model_tier=model["tier"],
                model_id=model["model_id"],
                reasoning_effort=model["effort"],
            )
        else:  # noqa: RET505
            # Partial approval - gate stays pending
            gate["status"] = "pending"
            # Record partial approval event
            model = _model_for("00-orchestrator" if approver.startswith("human:") else approver, "tier-3-frontier")
            role = "00-orchestrator" if approver.startswith("human:") else approver
            event = record_event(
                run_dir,
                state,
                stage=stage["id"],
                task_id=None,
                role=role,
                event_type="GATE_DECISION",
                why=f"Gate {gate_id} partial approval",
                for_what=f"Close {stage['id']}",
                action=f"Gate {gate_id} partial approval by {approver} ({len(gate['approvals'])}/{gate['required_approvals']})",
                verdict_status="PARTIAL",
                verified_by=approver,
                evidence=evidence or ["gate partial approval"],
                artifacts=[],
                model_tier=model["tier"],
                model_id=model["model_id"],
                reasoning_effort=model["effort"],
            )
        
        if stage["id"] == "s3_plan":
            _import_plan_state(run_dir, state, _prepare_plan(run_dir, state) if stage["id"] == "s3_plan" else None)
        save_state(run_dir, state)
        return event  # noqa: RET503


def gate_reject(  # noqa: RET503
    run_id: str,
    *,
    gate_id: str,
    approver: str,
    evidence: list[str],
    root: str | Path | None = None,
    approval_token: str | None = None,
) -> dict[str, Any]:
    run_dir = safe_run_dir(run_id, root)
    pipeline = load_pipeline()
    stage = next((s for s in pipeline["stages"] if s["gate"]["id"] == gate_id), None)
    if stage is None:
        raise RunError(f"unknown gate: {gate_id}")
    _check_gate_approver(stage, approver)
    approval = (
        _check_human_approval(run_id, gate_id, approver, approval_token, "reject")
        if approver.startswith("human:")
        else "role"
    )
    with run_lock(run_dir):
        state = load_state(run_dir)
        registry = load_artifacts(state["mode"])
        _require_current(state, pipeline, stage)
        if verification_policy(state) == "role" and stage_declares_verification(
            registry, stage
        ):
            _path, report_errors, verdict, _reason = verification_report(
                run_dir, registry, stage_id=stage["id"]
            )
            if not report_errors and verdict == "FAIL":
                _record_verification_locked(
                    run_dir, state, registry, stage_id=stage["id"], task_id=None,
                    evidence=evidence or ["gate rejected"],
                )
        entries = _stage_entries(run_dir, stage, pipeline, registry, state)
        
        # Multi-approver logic for reject
        gate = stage_gate(state, stage)
        
        # An approved gate is final.  A rejected gate is not: the reject itself
        # reopens the stage for rework, so a later reject of the reworked work
        # is a new failed decision, not an illegal second decision about the
        # same bytes.  Every rejection is recorded and counts towards
        # max_attempts, which is what escalates the stage.
        if gate["status"] == "approved":
            raise RunError(f"gate {gate_id} already approved")

        # Add rejection (reject immediately overrides any partial approvals)
        jti = None
        if approval != "role" and approval_token and approval_token.count(".") == 2:
            with contextlib.suppress(ValueError, IndexError):
                jti = approval_token.split(".")[1]
        gate["rejections"].append({
            "approver": approver,
            "action": "reject",
            "at": utc_now(),
            "jti": jti,
        })
        
        # Reject immediately - overrides any partial approvals
        gate["status"] = "rejected"
        gate["decided_by"] = approver
        gate["decided_at"] = utc_now()
        gate["evidence"] = evidence
        state["stage_status"][stage["id"]] = "in_progress"
        gate["attempts"] += 1
        
        budget = load_budget()
        # The autonomy level widens the rework loop before escalation; it
        # never touches approvers, required approvals or human gates.
        max_attempts = effective_max_attempts(
            state,
            min(
                int(stage.get("max_attempts", budget["default_max_attempts"])),
                int(budget["max_veto_retries"]),
            ),
        )
        if gate["attempts"] >= max_attempts:
            exhausted = str(budget.get("on_attempts_exhausted", "escalate"))
            state["stage_status"][stage["id"]] = "blocked" if exhausted == "pause" else "escalated"
            state["veto_counters"][stage["id"]] = state["veto_counters"].get(stage["id"], 0) + 1
            summary = (
                f"Gate {gate_id} rejected by {approver}; "
                f"{gate['attempts']}/{max_attempts} attempts exhausted, escalated to human"
            )
        else:
            if stage["rework_to"] != stage["id"]:
                _reset_rework_chain(state, pipeline, stage["rework_to"], stage)
            else:
                _reopen_stage_tasks(state, stage["id"])
            summary = f"Gate {gate_id} rejected by {approver}; rework returned to {stage['rework_to']}"
        set_current_stage(state, pipeline)
        model = _model_for("00-orchestrator" if approver.startswith("human:") else approver)
        role = "00-orchestrator" if approver.startswith("human:") else approver
        event = record_event(
            run_dir,
            state,
            stage=stage["id"],
            task_id=None,
            role=role,
            event_type="GATE_DECISION",
            why=f"Gate {gate_id} rejected",
            for_what=f"Rework {stage['rework_to']}",
            action=f"{summary} (approval: {approval})",
            verdict_status="FAIL",
            verified_by=approver,
            evidence=evidence or ["gate rejected"],
            artifacts=entries,
            model_tier=model["tier"],
            model_id=model["model_id"],
            reasoning_effort=model["effort"],
            reason_code="GATE_REJECTED",
        )
        save_state(run_dir, state)
        return event


def accept_risk(
    run_id: str,
    *,
    gate_id: str,
    approver: str,
    risk: str,
    mitigation: str,
    expires: str | None = None,
    root: str | Path | None = None,
    approval_token: str | None = None,
) -> dict[str, Any]:
    """Close an escalated gate under an explicit, journaled human risk acceptance."""
    if not approver.startswith("human:"):
        raise RunError("risk acceptance requires a human approver (human:<id>)")
    if not risk.strip() or not mitigation.strip():
        raise RunError("risk and mitigation are required for a risk acceptance")
    run_dir = safe_run_dir(run_id, root)
    pipeline = load_pipeline()
    stage = next((s for s in pipeline["stages"] if s["gate"]["id"] == gate_id), None)
    if stage is None:
        raise RunError(f"unknown gate: {gate_id}")
    approval = _check_human_approval(run_id, gate_id, approver, approval_token, "accept-risk")
    with run_lock(run_dir):
        state = load_state(run_dir)
        registry = load_artifacts(state["mode"])
        _require_current(state, pipeline, stage)
        status = state["stage_status"].get(stage["id"])
        if status not in {"escalated", "blocked"}:
            # A stage in `review` is waiting for its verdict, not carrying a
            # risk: accepting one there would close the stage behind the
            # verifier's back.
            raise RunError(f"stage {stage['id']} is {status}; there is no risk to accept")
        events = read_events(run_dir / "blackbox.jsonl")
        overridden = _latest_judgement(events, stage_id=stage["id"], task_id=None)
        entries = _stage_entries(run_dir, stage, pipeline, registry, state)
        evidence = [f"risk: {risk}", f"mitigation: {mitigation}"]
        if expires:
            evidence.append(f"expires: {expires}")
        if overridden is not None:
            evidence.append(
                f"overrides {overridden.get('event_id')} "
                f"({(overridden.get('verdict') or {}).get('status', 'unknown')})"
            )
        gate_record(state, stage, status="approved", decided_by=approver, evidence=evidence)
        if stage["id"] == "s_in":
            state["restore_drill_passed"] = True
        if stage["id"] == "s1_spec":
            state["human_spec_approved"] = True
        set_current_stage(state, pipeline)
        model = _model_for("00-orchestrator", "tier-3-frontier")
        event = record_event(
            run_dir,
            state,
            stage=stage["id"],
            task_id=None,
            role="00-orchestrator",
            event_type="RISK_ACCEPTANCE",
            why=f"Risk accepted for gate {gate_id}",
            for_what=f"Close {stage['id']} under accepted risk",
            action=f"Risk accepted by {approver}: {risk} (approval: {approval})",
            verdict_status="ACCEPTED_RISK",
            verified_by=approver,
            evidence=evidence,
            artifacts=entries,
            # The verdict this decision stands against, if there was one.  A
            # risk acceptance that overrides nothing is not an override.
            parent_event_id=(
                str(overridden.get("event_id")) if overridden is not None else None
            ),
            model_tier=model["tier"],
            model_id=model["model_id"],
            reasoning_effort=model["effort"],
        )
        save_state(run_dir, state)
        return event


def stage_reset(
    run_id: str,
    *,
    stage_id: str,
    approver: str,
    reason: str,
    root: str | Path | None = None,
    approval_token: str | None = None,
) -> dict[str, Any]:
    """Reset an escalated/blocked stage after a human decision."""
    if not approver.startswith("human:"):
        raise RunError("stage reset requires a human approver (human:<id>)")
    if not reason.strip():
        raise RunError("a reset reason is required")
    run_dir = safe_run_dir(run_id, root)
    pipeline = load_pipeline()
    stage = find_stage(pipeline, stage_id)
    gate_id = stage["gate"]["id"]
    _check_human_approval(run_id, gate_id, approver, approval_token, "reset")
    with run_lock(run_dir):
        state = load_state(run_dir)
        _require_current(state, pipeline, stage)
        status = state["stage_status"].get(stage["id"])
        if status not in {"escalated", "blocked", "review", "in_progress"}:
            raise RunError(f"stage {stage['id']} is {status}; nothing to reset")
        state["stage_status"][stage["id"]] = "pending"
        gate = stage_gate(state, stage)
        gate["status"] = "pending"
        # A fresh cycle starts after a human reset: old partial approvals and
        # rejections must not decide the next round.  Attempts are kept so a
        # reset cannot be used to bypass escalation.
        gate["approvals"] = []
        gate["rejections"] = []
        gate["decided_by"] = None
        gate["decided_at"] = None
        gate["evidence"] = []
        state["veto_counters"][stage["id"]] = 0
        for task in state["tasks"].values():
            if task.get("stage") == stage["id"] and task.get("status") in {
                "escalated", "blocked", "review", "in_progress",
            }:
                task["status"] = "pending"
                task["attempts"] = 0
                task["lease"] = None
        set_current_stage(state, pipeline)
        model = _model_for("00-orchestrator", "tier-3-frontier")
        event = record_event(
            run_dir,
            state,
            stage=stage["id"],
            task_id=None,
            role="00-orchestrator",
            event_type="STAGE_RESET",
            why="Human reset an escalated stage",
            for_what=f"Retry {stage['id']}",
            action=f"Stage {stage['id']} reset by {approver}: {reason}",
            verdict_status="BLOCKED",
            verified_by=approver,
            evidence=[reason],
            model_tier=model["tier"],
            model_id=model["model_id"],
            reasoning_effort=model["effort"],
        )
        save_state(run_dir, state)
        return event


def task_reset(
    run_id: str,
    *,
    task_id: str,
    approver: str,
    reason: str,
    root: str | Path | None = None,
    approval_token: str | None = None,
) -> dict[str, Any]:
    if not approver.startswith("human:"):
        raise RunError("task reset requires a human approver (human:<id>)")
    validate_task_id(task_id)
    _check_human_approval(run_id, task_id, approver, approval_token, "task-reset")
    run_dir = safe_run_dir(run_id, root)
    pipeline = load_pipeline()
    stage = find_stage(pipeline, "s4_build")
    with run_lock(run_dir):
        state = load_state(run_dir)
        registry = load_artifacts(state["mode"])
        _require_current(state, pipeline, stage)
        task = state["tasks"].get(task_id)
        if task is None:
            raise RunError(f"unknown task: {task_id}")
        if task["status"] not in {"escalated", "blocked", "review", "in_progress"}:
            raise RunError(f"task {task_id} is {task['status']}; nothing to reset")
        task["status"] = "pending"
        task["attempts"] = 0
        task["lease"] = None
        witness: list[dict[str, Any]] = []
        if verification_policy(state) == "role":
            report_path, _errors, _verdict, _reason = verification_report(
                run_dir, registry, stage_id="s4_build", task_id=task_id
            )
            if report_path.is_file():
                # A reset sends the task back to the producer, so the report
                # that was on disk stops being a verdict about the new work.
                witness = _judged_entries(
                    run_dir, state, registry,
                    stage_id="s4_build", task_id=task_id, report_path=report_path,
                )
        model = _model_for("00-orchestrator", "tier-3-frontier")
        event = record_event(
            run_dir,
            state,
            stage="s4_build",
            task_id=task_id,
            role="00-orchestrator",
            event_type="TASK_RESET",
            why="Human reset an escalated task",
            for_what=f"Retry {task_id}",
            action=f"Task {task_id} reset by {approver}: {reason}",
            verdict_status="BLOCKED",
            verified_by=approver,
            evidence=[reason],
            artifacts=witness,
            model_tier=model["tier"],
            model_id=model["model_id"],
            reasoning_effort=model["effort"],
        )
        save_state(run_dir, state)
        return event


def veto(
    run_id: str,
    *,
    stage_id: str,
    role: str,
    code: str,
    evidence: list[str],
    root: str | Path | None = None,
) -> dict[str, Any]:
    """Blocking veto by a role that owns one on the current stage."""
    if not evidence:
        raise RunError("a veto requires evidence")
    run_dir = safe_run_dir(run_id, root)
    pipeline = load_pipeline()
    stage = find_stage(pipeline, stage_id)
    card = PACKAGE_ROOT / "roles" / f"{role}.md"
    if not card.exists():
        raise RunError(f"unknown role: {role}")
    frontmatter, _ = parse_role(card)
    if frontmatter.get("veto_type") != "blocking":
        raise RunError(f"role {role} has no blocking veto")
    with run_lock(run_dir):
        state = load_state(run_dir)
        _require_current(state, pipeline, stage)
        if role not in effective_roles(pipeline, state["mode"], stage):
            raise RunError(f"role {role} is not active on {stage_id}")
        budget = load_budget()
        limit = int(budget["max_veto_retries"])
        state["veto_counters"][stage["id"]] = state["veto_counters"].get(stage["id"], 0) + 1
        count = state["veto_counters"][stage["id"]]
        if count >= limit:
            state["stage_status"][stage["id"]] = "escalated"
            action = f"Veto {code} by {role}: limit {limit} reached, escalated to human"
        else:
            state["stage_status"][stage["id"]] = "in_progress"
            _reopen_stage_tasks(state, stage["id"])
            if stage["id"] == "s1_spec":
                state["human_spec_approved"] = False
            elif stage["id"] == "s_in":
                state["restore_drill_passed"] = False
            gate = stage_gate(state, stage)
            gate["status"] = "pending"
            action = f"Veto {code} by {role}: stage reopened for rework"
        set_current_stage(state, pipeline)
        model = _model_for(role)
        record_event(
            run_dir,
            state,
            stage=stage["id"],
            task_id=None,
            role=role,
            event_type="VETO",
            why=f"Blocking veto {code}",
            for_what=f"Rework {stage['id']}",
            action=action,
            verdict_status="FAIL",
            verified_by=role,
            evidence=evidence,
            reason_code=code,
            model_tier=model["tier"],
            model_id=model["model_id"],
            reasoning_effort=model["effort"],
        )
        save_state(run_dir, state)



def _validate_gate_external_webhook(gate: dict[str, Any]) -> None:
    """external_webhook, если задан, должен быть валидным HTTP(S) URL."""
    webhook = gate.get("external_webhook")
    if webhook is None:
        return
    if not isinstance(webhook, str) or not webhook:
        raise RunError(f"external_webhook must be a non-empty string, got {webhook!r}")
    parsed = urlparse(webhook)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise RunError(f"external_webhook must be a valid http(s) URL: {webhook!r}")

def _validate_gate_approval_ttl(gate: dict[str, Any]) -> None:
    """approval_ttl_seconds, если задан, должен быть неотрицательным целым."""
    ttl = gate.get("approval_ttl_seconds")
    if ttl is None:
        return
    if not isinstance(ttl, int) or isinstance(ttl, bool) or ttl < 0:
        raise RunError(f"approval_ttl_seconds must be a non-negative integer, got {ttl!r}")
