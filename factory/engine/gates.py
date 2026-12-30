"""Human gates, approval tokens, and gate decision logic."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

try:  # Linux/macOS
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]
try:  # Windows
    import msvcrt
except ImportError:  # pragma: no cover - POSIX
    msvcrt = None  # type: ignore[assignment]

from ..checkpoint import store_dir as checkpoint_store_dir
from ..config import is_human_approver, load_budget, load_pipeline, load_run_artifacts
from ..errors import RunError, VerificationError
from ..journal import read_events, record_event, run_lock, utc_now
from ..paths import (
    _read_utf8,
    acquire_windows_lock,
    release_windows_lock,
    validate_task_id,
    write_bytes_nofollow,
)
from ..paths import run_dir as safe_run_dir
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
from ..verify.core import _binding_errors
from .common import VERIFIER, _model_for, open_gate_slots, verification_policy
from .core import (
    _import_plan_state,
    _invalidate_review_gate,
    _prepare_plan,
    _reopen_stage_tasks,
    _require_current,
    _require_stage_status,
    _reset_rework_chain,
    _stage_entries,
    _validate_plan_merge,
)
from .verification import (
    _judged_entries,
    _latest_judgement,
    _latest_verify,
    _record_verification_locked,
    _verdict_is_fresh,
    stage_declares_verification,
    verification_is_stale,
    verification_report,
)

APPROVAL_ACTIONS = frozenset({
    "approve", "reject", "accept-risk", "reset", "task-reset",
    "quarantine-approve", "artifact-rerecord",
})
MAX_APPROVAL_TTL_S = 24 * 60 * 60
DEFAULT_APPROVAL_TTL_S = 15 * 60
MIN_APPROVAL_KEY_BYTES = 32

# JTI (JWT ID) namespace for spent approval tokens
JTI_STORE_NAME = "approval-jti.json"


def _jti_store_path() -> Path:
    """Path to the JTI store (outside runs/)."""
    return checkpoint_store_dir() / JTI_STORE_NAME


def _read_jti_store() -> dict[str, int]:
    """Load the spent JTIs with their expiry timestamps from the store.

    Fail-closed: a missing store means nothing was ever spent, but a store
    that exists and cannot be read or parsed means replay protection has
    lost its memory.  Treating that as "nothing spent" would silently
    re-enable every token ever minted, so it is an error, not an empty set.
    Expired entries are dropped: approval tokens live at most 24 hours, so
    their JTI never needs to be remembered longer than that.
    """
    path = _jti_store_path()
    if path.is_symlink():
        raise RunError(
            f"approval token store is unavailable: {path} is a symlink"
        )
    if not path.exists():
        return {}
    text, read_error = _read_utf8(path)
    if text is None:
        raise RunError(
            f"approval token store is unavailable: cannot read {path}: {read_error}"
        ) from read_error
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise RunError(
            f"approval token store is unavailable: cannot read {path}: {exc}"
        ) from exc
    spent = data.get("spent_jtis") if isinstance(data, dict) else None
    if not isinstance(spent, list) or not all(isinstance(item, str) for item in spent):
        raise RunError(
            f"approval token store is unavailable: {path} does not hold a spent_jtis list"
        )
    raw_expiry = data.get("expires_at") if isinstance(data, dict) else None
    expiry = raw_expiry if isinstance(raw_expiry, dict) else {}
    now = int(time.time())
    legacy_deadline: int | None = None
    active: dict[str, int] = {}
    for jti in spent:
        exp = expiry.get(jti)
        if isinstance(exp, int) and not isinstance(exp, bool):
            if exp > now:
                active[jti] = exp
            continue
        # Legacy/malformed entries get one bounded window measured from the
        # store's last write (its mtime), not a fresh 24h on every read.
        if legacy_deadline is None:
            try:
                legacy_deadline = int(path.stat().st_mtime) + MAX_APPROVAL_TTL_S
            except OSError as exc:
                raise RunError(
                    f"approval token store is unavailable: cannot read {path}: {exc}"
                ) from exc
        if legacy_deadline > now:
            active[jti] = legacy_deadline
    return active


def _load_jti_store() -> set[str]:
    """Return the set of spent, not-yet-expired JTIs."""
    return set(_read_jti_store())


def _write_jti_store(path: Path, jtis: dict[str, int]) -> None:
    """Atomically replace the JTI store without following symlinks.

    `write_bytes_nofollow` writes a unique temp file with O_NOFOLLOW|O_EXCL,
    fsyncs it and renames it over the target, so a symlink at either the
    store path or a path component is refused instead of followed.
    """
    data = {"spent_jtis": sorted(jtis), "expires_at": dict(sorted(jtis.items()))}
    content = (json.dumps(data, indent=2, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
    write_bytes_nofollow(path, content)


def _save_jti_store(jtis: set[str]) -> None:
    """Save a set of spent JTIs with a bounded lifetime."""
    now = int(time.time()) + MAX_APPROVAL_TTL_S
    _write_jti_store(_jti_store_path(), {jti: now for jti in jtis})


@contextmanager
def _jti_store_lock() -> Iterator[None]:
    """Exclusive lock around the JTI store's load-modify-save.

    POSIX uses `flock` on a lock file beside the store; Windows locks one
    byte of the same file with `msvcrt.locking`.  Without the lock, two
    processes can both read "not spent", both spend, and one write erases
    the other's spend — replay protection that only works sequentially.
    """
    if fcntl is None and msvcrt is None:  # pragma: no cover - no known platform
        raise RunError("no file locking primitive is available on this platform")
    path = _jti_store_path()
    lock_path = path.with_name(path.name + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    if lock_path.is_symlink():
        raise RunError(f"refusing symlinked approval JTI lock: {lock_path}")
    if fcntl is not None:
        flags = os.O_RDWR | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
        try:
            descriptor = os.open(lock_path, flags, 0o600)
        except OSError as exc:
            raise RunError(f"cannot open approval JTI lock {lock_path}: {exc}") from exc
        handle = os.fdopen(descriptor, "a+b")
    else:  # Windows has no O_NOFOLLOW
        handle = lock_path.open("a+b")
    with handle:
        if fcntl is not None:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        else:  # Windows
            try:
                acquire_windows_lock(handle)
            except TimeoutError as exc:
                raise RunError(
                    f"timed out waiting for approval JTI lock {lock_path}: {exc}"
                ) from exc
            except OSError as exc:
                raise RunError(
                    f"cannot lock approval JTI lock {lock_path}: {exc}"
                ) from exc
        try:
            yield
        finally:
            if fcntl is not None:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            else:  # Windows
                release_windows_lock(handle)


def _is_jti_spent(jti: str) -> bool:
    """Check if a JTI has already been spent (fail-closed on a broken store)."""
    return jti in _load_jti_store()


def _spend_jti(jti: str) -> None:
    """Spend one JTI: under the store lock, refuse a replay, persist the spend.

    This is the only place a token is consumed.  Callers verify the token
    first (cheap, lock-free) and spend it inside the run lock after every
    precondition of the decision has passed, so a decision that fails its
    preconditions does not burn the operator's token.

    The spend is persisted before the decision event and state are written:
    a crash between the two burns the token without recording the decision.
    That fail-closed trade-off is intentional — a replay must never be possible.
    """
    with _jti_store_lock():
        jtis = _read_jti_store()
        if jti in jtis:
            raise RunError(
                f"approval token replay detected: jti {jti} has already been used"
            )
        # A token cannot outlive MAX_APPROVAL_TTL_S from issuance, so the
        # spend timestamp plus that window is a safe upper bound for pruning.
        jtis[jti] = int(time.time()) + MAX_APPROVAL_TTL_S
        _write_jti_store(_jti_store_path(), jtis)


def _mark_jti_spent(jti: str) -> None:
    """Mark a JTI as spent (kept name; the spend itself is `_spend_jti`)."""
    _spend_jti(jti)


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


def _check_token_field(name: str, value: str) -> None:
    if any(char in value for char in ("|", "\r", "\n", "\x00")):
        raise RunError(
            f"approval token {name} must not contain '|', CR, LF or NUL"
        )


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
    _check_token_field("run_id", run_id)
    _check_token_field("subject", subject)
    _check_token_field("approver", approver)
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


def _verify_approval_token(
    run_id: str, subject: str, approver: str, token: str | None, action: str
) -> str:
    """Verify a human approval token and return its JTI, without spending it.

    A human decision MUST carry a token `exp.jti.hmac` bound to one run,
    one subject, one approver, one action, and a unique JTI. The expiry
    is at most 24 hours ahead. Without FACTORY_APPROVAL_KEY set, human
    gates are refused entirely.

    Verification is deliberately split from spending: this check runs
    before the run lock (it touches no shared state), while `_spend_jti`
    runs inside the lock after the decision's preconditions pass.  A
    decision refused by its preconditions must not burn the token, and
    the spent-check must not race another process spending the same JTI.
    """
    if action not in APPROVAL_ACTIONS:
        raise RunError(f"unknown approval action {action!r}")
    _check_token_field("run_id", run_id)
    _check_token_field("subject", subject)
    _check_token_field("approver", approver)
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
    if exp <= now:
        raise RunError("approval token has expired; mint a new --approval-token")
    if exp > now + MAX_APPROVAL_TTL_S:
        raise RunError("approval token expiry is too far in the future")
    if not re.fullmatch(r"[A-Za-z0-9_-]{8,128}", jti or ""):
        raise RunError(
            f"approval token jti is invalid: must be 8..128 chars of [A-Za-z0-9_-], got {jti!r}"
        )
    expected = hmac.new(
        key,
        f"{run_id}|{subject}|{approver}|{action}|{exp}|{jti}".encode(),
        hashlib.sha256,
    ).hexdigest()
    if not hmac.compare_digest(expected, digest):
        raise RunError(
            "approval token does not match this run, gate, approver and action"
        )
    return jti


def _check_human_approval(
    run_id: str, gate_id: str, approver: str, token: str | None, action: str
) -> str:
    """Verify and immediately spend a human approval token.

    Kept as the verify+spend pair for callers that do not own a run-lock
    transaction; the gate decisions below verify before the lock and spend
    inside it, so a refused decision does not consume the token.
    """
    jti = _verify_approval_token(run_id, gate_id, approver, token, action)
    _spend_jti(jti)
    return "hmac"


def _check_gate_approver(stage: dict[str, Any], approver: str) -> None:
    """A gate is decided only by its declared approvers, on approve and on reject."""
    gate_id = stage["gate"]["id"]
    approvers = stage["gate"].get("approvers", [stage["gate"].get("approver", "human")])
    if not approvers:
        raise RunError(f"gate {gate_id} has no approvers configured")
    # A named approver always counts; the legacy "human" entry additionally
    # admits any human:* identity, so a mixed list like
    # ["02-independent-verifier", "human"] means the verifier plus a human
    # countersignature, not human-only.
    if approver in approvers:
        return
    if "human" in approvers and is_human_approver(approver):
        return
    if "human" in approvers:
        raise RunError(
            f"gate {gate_id} requires a human approver or one of {approvers}, "
            f"got {approver!r}"
        )
    raise RunError(f"gate {gate_id} must be decided by one of {approvers}, got {approver!r}")


def _reset_gate_cycle(gate: dict[str, Any]) -> None:
    """Reset a gate's decision cycle while preserving cumulative attempts."""
    gate["status"] = "pending"
    gate["approvals"] = []
    gate["rejections"] = []
    gate["decided_by"] = None
    gate["decided_at"] = None
    gate["evidence"] = []


def _precheck_gate_approval(
    stage: dict[str, Any], gate: dict[str, Any], approver: str
) -> None:
    """Every precondition gate_approve can check before journaling VERIFY.

    A rejection closes the previous decision cycle, so its stale partial
    approvals do not count: the slot check runs against an empty list.
    """
    gate_id = stage["gate"]["id"]
    _validate_gate_external_webhook(gate)
    _validate_gate_approval_ttl(gate)
    if gate["status"] == "approved":
        raise RunError(f"gate {gate_id} already approved")
    approvals = [] if gate["status"] == "rejected" else gate["approvals"]
    if any(a["approver"] == approver for a in approvals):
        raise RunError(f"{approver} already approved this gate")
    gate_approvers = [
        str(a)
        for a in stage["gate"].get(
            "approvers", [stage["gate"].get("approver", "human")]
        )
    ]
    open_slots = open_gate_slots(gate_approvers, approvals)
    if approver in open_slots or (is_human_approver(approver) and "human" in open_slots):
        return
    if is_human_approver(approver):
        raise RunError(f"gate {gate_id} has no free human approval slot for {approver}")
    raise RunError(f"gate {gate_id} has no free approval slot for {approver}")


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
    # Verify now, spend inside the lock: a decision refused by its
    # preconditions (stale verdict, failed policy, duplicate approver)
    # must not burn the operator's single-use token.
    jti = (
        _verify_approval_token(run_id, gate_id, approver, approval_token, "approve")
        if is_human_approver(approver)
        else None
    )
    approval = "hmac" if jti is not None else "role"
    with run_lock(run_dir):
        state = load_state(run_dir)
        registry = load_run_artifacts(run_dir, state)
        _require_current(state, pipeline, stage)
        _require_stage_status(state, stage, {"review"})
        errors = verify_run(run_dir, stage["id"], require_gate=False)
        if errors:
            raise VerificationError("gate preconditions failed:\n- " + "\n- ".join(errors))
        # Pre-check gate state before writing any VERIFY event so a failed
        # precondition never leaves blackbox.jsonl ahead of state.json.
        pre_gate = stage_gate(state, stage)
        _precheck_gate_approval(stage, pre_gate, approver)
        needs_role_verification = verification_policy(state) == "role" and (
            stage_declares_verification(registry, stage)
        )
        if needs_role_verification:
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
        # Operator policies are evaluated before any VERIFY or GATE_DECISION
        # event is journaled: a required policy failure raises VerificationError
        # without leaving an orphaned VERIFY PASS in blackbox.jsonl.
        policy_result = evaluate_policies(run_dir, gate_id, registry=registry)
        if not policy_result.ok:
            raise VerificationError(
                "gate policies failed:\n- " + "\n- ".join(policy_result.failures)
            )
        # Validate the plan before anything is journaled or any token is
        # spent: an invalid plan.md must refuse the decision without burning
        # the operator's approval token or recording a VERIFY PASS (ENG-07).
        prepared_plan = (
            _prepare_plan(run_dir, state) if stage["id"] == "s3_plan" else None
        )
        if prepared_plan is not None:
            _validate_plan_merge(
                prepared_plan,
                state,
                effective_roles(pipeline, state["mode"], find_stage(pipeline, "s4_build")),
            )
        entries = _stage_entries(run_dir, stage, pipeline, registry, state)
        if needs_role_verification:
            # The verdict is recorded before the gate decision, so the journal
            # always reads producer → VERIFY → GATE_DECISION.  The verifier
            # records it with their own approval; a co-approver may only
            # countersign a PASS that is already journaled and fresh — a
            # countersignature cannot substitute for the witness.
            if approver == VERIFIER:
                verify_event = _record_verification_locked(
                    run_dir, state, registry, stage_id=stage["id"], task_id=None,
                    evidence=[f"gate {gate_id} approval"],
                )
                save_state(run_dir, state)
            else:
                events = read_events(run_dir / "blackbox.jsonl")
                latest = _latest_verify(events, stage_id=stage["id"], task_id=None)
                latest_status = (
                    str((latest.get("verdict") or {}).get("status")) if latest else None
                )
                if (
                    latest is None
                    or latest_status != "PASS"
                    or verification_is_stale(
                        run_dir, stage_id=stage["id"], events=events
                    )
                ):
                    raise VerificationError(
                        f"gate {gate_id} closes a stage that requires an independent "
                        f"verification report; {VERIFIER} must approve first so the "
                        "PASS is recorded, then a co-approver may countersign it"
                    )
                binding_errors = _binding_errors(
                    f"gate {gate_id}", latest, {"artifacts": entries}
                )
                if binding_errors:
                    raise VerificationError(
                        "gate preconditions failed:\n- "
                        + "\n- ".join(binding_errors)
                    )
                verify_event = latest
            evidence = list(evidence) + [f"VERIFY {verify_event['event_id']}"]
        evidence = list(evidence) + policy_result.evidence

        # Multi-approver logic
        gate = stage_gate(state, stage)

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

        # Add approval
        gate["approvals"].append({
            "approver": approver,
            "action": "approve",
            "at": utc_now(),
            "jti": jti,
        })

        # Every precondition has passed; spend the token now, immediately
        # before the decision is journaled.  A replayed token fails here
        # and leaves state and journal untouched.
        if jti is not None:
            _spend_jti(jti)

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

            model = _model_for("00-orchestrator" if is_human_approver(approver) else approver, "tier-3-frontier")
            role = "00-orchestrator" if is_human_approver(approver) else approver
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
            # Persist the journal anchor before importing tasks: a failure
            # while creating task directories must not leave blackbox ahead
            # of state.json.
            save_state(run_dir, state)
            # The plan becomes tasks only when the gate actually closes:
            # a partial approval must not import tasks for a stage that
            # is still in review.
            if prepared_plan is not None:
                _import_plan_state(run_dir, state, prepared_plan)
        else:  # noqa: RET505
            # Partial approval - gate stays pending
            gate["status"] = "pending"
            # Record partial approval event
            model = _model_for("00-orchestrator" if is_human_approver(approver) else approver, "tier-3-frontier")
            role = "00-orchestrator" if is_human_approver(approver) else approver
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
    jti = (
        _verify_approval_token(run_id, gate_id, approver, approval_token, "reject")
        if is_human_approver(approver)
        else None
    )
    approval = "hmac" if jti is not None else "role"
    with run_lock(run_dir):
        state = load_state(run_dir)
        registry = load_run_artifacts(run_dir, state)
        _require_current(state, pipeline, stage)
        # A reject reopens work in progress or under review; pending,
        # escalated and blocked stages carry no live decision to reject.
        _require_stage_status(state, stage, {"in_progress", "review"})
        # Multi-approver logic for reject: validate gate status before writing any journal event
        gate = stage_gate(state, stage)
        if gate["status"] == "approved":
            raise RunError(f"gate {gate_id} already approved")
        # Validate the FAIL report before spending the token or journaling:
        # a FAIL report that predates the last producer submission describes
        # bytes that moved since it was written, and rejecting on it would
        # close the stage on old work (ENG-07).
        fail_report_path: Path | None = None
        if verification_policy(state) == "role" and stage_declares_verification(
            registry, stage
        ):
            path, report_errors, verdict, _reason = verification_report(
                run_dir, registry, stage_id=stage["id"]
            )
            if not report_errors and verdict == "FAIL":
                from .verification import _report_is_current

                if not _report_is_current(
                    run_dir, stage_id=stage["id"], task_id=None, report_path=path
                ):
                    raise VerificationError(
                        f"gate {gate_id}: the FAIL report predates the last "
                        "submission; re-verify before rejecting"
                    )
                fail_report_path = path
        entries = _stage_entries(run_dir, stage, pipeline, registry, state)
        # Spend the human token after every precondition passed, immediately
        # before the journal is written (fail-closed replay protection, ENG-07).
        if jti is not None:
            _spend_jti(jti)
        if fail_report_path is not None:
            _record_verification_locked(
                run_dir, state, registry, stage_id=stage["id"], task_id=None,
                evidence=evidence or ["gate rejected"],
            )
            save_state(run_dir, state)

        # Add rejection (reject immediately overrides any partial approvals)
        gate["rejections"].append({
            "approver": approver,
            "action": "reject",
            "at": utc_now(),
            "jti": jti,
        })

        # Reject immediately - overrides any partial approvals
        gate["approvals"] = []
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
        model = _model_for("00-orchestrator" if is_human_approver(approver) else approver)
        role = "00-orchestrator" if is_human_approver(approver) else approver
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
    if not approver.startswith("human:") or not is_human_approver(approver):
        raise RunError(
            "risk acceptance requires a valid human approver (human:<id>)"
        )
    if not risk.strip() or not mitigation.strip():
        raise RunError("risk and mitigation are required for a risk acceptance")
    run_dir = safe_run_dir(run_id, root)
    pipeline = load_pipeline()
    stage = next((s for s in pipeline["stages"] if s["gate"]["id"] == gate_id), None)
    if stage is None:
        raise RunError(f"unknown gate: {gate_id}")
    # Risk acceptance is a human act by definition: the human check above
    # and a spent approval token are both mandatory, with no role path.
    jti = _verify_approval_token(run_id, gate_id, approver, approval_token, "accept-risk")
    approval = "hmac"
    with run_lock(run_dir):
        state = load_state(run_dir)
        registry = load_run_artifacts(run_dir, state)
        _require_current(state, pipeline, stage)
        status = state["stage_status"].get(stage["id"])
        if status not in {"escalated", "blocked"}:
            # A stage in `review` is waiting for its verdict, not carrying a
            # risk: accepting one there would close the stage behind the
            # verifier's back.
            raise RunError(f"stage {stage['id']} is {status}; there is no risk to accept")
        events = read_events(run_dir / "blackbox.jsonl")
        overridden = _latest_judgement(events, stage_id=stage["id"], task_id=None)
        # A role-gated stage cannot be closed under accepted risk when there is
        # no verdict to override: that would let a human close a stage the
        # verifier never looked at (ENG-04).
        if (
            verification_policy(state) == "role"
            and stage_declares_verification(registry, stage)
            and overridden is None
        ):
            raise RunError(
                f"stage {stage['id']} has no recorded verdict to accept risk "
                "against; the verifier must judge it first"
            )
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
        _spend_jti(jti)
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
    if not approver.startswith("human:") or not is_human_approver(approver):
        raise RunError(
            "stage reset requires a valid human approver (human:<id>)"
        )
    if not reason.strip():
        raise RunError("a reset reason is required")
    run_dir = safe_run_dir(run_id, root)
    pipeline = load_pipeline()
    stage = find_stage(pipeline, stage_id)
    # Match `factory approval-token --action reset --stage <stage_id>`,
    # which binds the HMAC token subject to `stage_id`, not `gate_id`.
    jti = _verify_approval_token(run_id, stage["id"], approver, approval_token, "reset")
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
        # rejections must not decide the next round, and attempts are reset so
        # the stage does not escalate on the first reject after a manual reset
        # (the history stays in blackbox.jsonl) (ENG-16).
        gate["approvals"] = []
        gate["rejections"] = []
        gate["decided_by"] = None
        gate["decided_at"] = None
        gate["evidence"] = []
        gate["attempts"] = 0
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
        _spend_jti(jti)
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
    if not approver.startswith("human:") or not is_human_approver(approver):
        raise RunError(
            "task reset requires a valid human approver (human:<id>)"
        )
    if not reason.strip():
        raise RunError("a reset reason is required")
    validate_task_id(task_id)
    jti = _verify_approval_token(run_id, task_id, approver, approval_token, "task-reset")
    run_dir = safe_run_dir(run_id, root)
    pipeline = load_pipeline()
    stage = find_stage(pipeline, "s4_build")
    with run_lock(run_dir):
        state = load_state(run_dir)
        registry = load_run_artifacts(run_dir, state)
        _require_current(state, pipeline, stage)
        task = state["tasks"].get(task_id)
        if task is None:
            raise RunError(f"unknown task: {task_id}")
        if task["status"] not in {"escalated", "blocked", "review", "in_progress"}:
            raise RunError(f"task {task_id} is {task['status']}; nothing to reset")
        task["status"] = "pending"
        task["attempts"] = 0
        task["lease"] = None
        _invalidate_review_gate(state, pipeline, "s4_build")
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
        _spend_jti(jti)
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
    from ..plugins import resolve_role_card

    card = resolve_role_card(role)
    if card is None or not card.exists():
        raise RunError(f"unknown role: {role}")
    frontmatter, _ = parse_role(card)
    if frontmatter.get("veto_type") != "blocking":
        raise RunError(f"role {role} has no blocking veto")
    with run_lock(run_dir):
        state = load_state(run_dir)
        _require_current(state, pipeline, stage)
        # A veto on an already-closed stage would silently reopen a decision a
        # human already made (or an escalation nobody resolved).  Only work in
        # progress or under review may be vetoed back to rework.
        _require_stage_status(state, stage, {"in_progress", "review"})
        if role not in effective_roles(pipeline, state["mode"], stage):
            raise RunError(f"role {role} is not active on {stage_id}")
        budget = load_budget()
        limit = effective_max_attempts(
            state,
            min(
                int(stage.get("max_attempts", budget["default_max_attempts"])),
                int(budget["max_veto_retries"]),
            ),
        )
        state["veto_counters"][stage["id"]] = state["veto_counters"].get(stage["id"], 0) + 1
        count = state["veto_counters"][stage["id"]]
        if count >= limit:
            exhausted = str(budget.get("on_attempts_exhausted", "escalate"))
            state["stage_status"][stage["id"]] = (
                "blocked" if exhausted == "pause" else "escalated"
            )
            gate = stage_gate(state, stage)
            gate["approvals"] = []
            action = (
                f"Veto {code} by {role}: limit {limit} reached, "
                f"{'blocked' if exhausted == 'pause' else 'escalated'} to human"
            )
        else:
            state["stage_status"][stage["id"]] = "in_progress"
            # Veto returns work to its rework target.  When the target is a
            # different stage (s5_acceptance / s6_security -> s4_build) the
            # whole chain between them reopens; otherwise just this stage's
            # tasks go back to pending.
            if stage["rework_to"] != stage["id"]:
                _reset_rework_chain(state, pipeline, stage["rework_to"], stage)
            else:
                _reopen_stage_tasks(state, stage["id"])
            if stage["id"] == "s1_spec":
                state["human_spec_approved"] = False
            elif stage["id"] == "s_in":
                state["restore_drill_passed"] = False
            gate = stage_gate(state, stage)
            _reset_gate_cycle(gate)
            action = f"Veto {code} by {role}: stage reopened for rework"
        set_current_stage(state, pipeline)
        model = _model_for(role)
        event = record_event(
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
        return event



def _validate_gate_external_webhook(gate: dict[str, Any]) -> None:
    """Validate reserved `external_webhook` field (not yet invoked by the engine).

    Requires HTTPS so future webhook dispatch cannot downgrade to plaintext HTTP;
    see specs/gate-webhooks-and-ttl.md before wiring an HTTP client.
    """
    webhook = gate.get("external_webhook")
    if webhook is None:
        return
    if not isinstance(webhook, str) or not webhook:
        raise RunError(f"external_webhook must be a non-empty string, got {webhook!r}")
    parsed = urlparse(webhook)
    if parsed.scheme != "https" or not parsed.netloc:
        raise RunError(f"external_webhook must be a valid https URL: {webhook!r}")

def _validate_gate_approval_ttl(gate: dict[str, Any]) -> None:
    """Validate reserved `approval_ttl_seconds` field (not yet enforced by the engine)."""
    ttl = gate.get("approval_ttl_seconds")
    if ttl is None:
        return
    if not isinstance(ttl, int) or isinstance(ttl, bool) or ttl < 0:
        raise RunError(f"approval_ttl_seconds must be a non-negative integer, got {ttl!r}")
