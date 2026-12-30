"""Run state: stage status, gates, tasks and the journal anchor."""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from .config import load_budget, load_json, load_pipeline, validate_against_schema
from .errors import ConfigError, RunError
from .journal import utc_now
from .paths import validate_task_id, write_bytes_nofollow

STAGE_STATUSES = {"pending", "in_progress", "review", "accepted", "blocked", "escalated"}
GATE_STATUSES = {"pending", "approved", "rejected", "needs_human"}
TASK_STATUSES = {"pending", "in_progress", "blocked", "review", "accepted", "escalated"}

# Autonomy level (independent-audit proposal 01, HANDOFF task 2.7) as an
# attempt-limit multiplier — the sound core of the proposal, without its
# auto-recover-from-`blocked` part: `strict` is the historical behaviour,
# `balanced`/`aggressive` only let the verifier's rework loop run longer
# before escalating to a human. Gates, approvers and the `blocked` action
# are unchanged. `aggressive` is nano-only (audit report §4); the numbers
# are reconciled here: proposal 01 said "3 attempts", §4 said "balanced =
# up to 2 retries" — as a multiplier on the configured base limit that is
# balanced x2, aggressive x3. The level is frozen in state.json at init;
# runs created before it existed have no field and read as `strict`.
AUTONOMY_LEVELS = ("strict", "balanced", "aggressive")
AUTONOMY_MULTIPLIERS = {"strict": 1, "balanced": 2, "aggressive": 3}


def validate_autonomy_level(mode: str, level: str) -> str:
    if level not in AUTONOMY_MULTIPLIERS:
        raise RunError(
            f"unknown autonomy level {level!r}; choose from {sorted(AUTONOMY_MULTIPLIERS)}"
        )
    if level == "aggressive" and mode != "nano":
        raise RunError("autonomy level 'aggressive' is only allowed in nano mode")
    return level


def autonomy_level_of(state: dict[str, Any]) -> str:
    level = state.get("autonomy_level") or "strict"
    if level not in AUTONOMY_MULTIPLIERS:
        raise RunError(f"unknown autonomy level {level!r} in state.json")
    return str(level)


def autonomy_multiplier(state: dict[str, Any]) -> int:
    return AUTONOMY_MULTIPLIERS[autonomy_level_of(state)]


def effective_max_attempts(state: dict[str, Any], base: int) -> int:
    """Attempt limit for a run: configured base times the autonomy multiplier.

    A base of 0 stays 0 (an explicitly configured no-retry limit is not
    widened by the level).
    """
    return int(base) * autonomy_multiplier(state)


def validate_artifact_paths(
    artifact_paths: dict[str, str] | None,
) -> dict[str, str]:
    if not artifact_paths:
        return {}
    from .config import (
        REMAPPABLE_PRODUCT_ARTIFACTS,
        _validate_artifact_path_override,
        load_artifacts,
    )

    if not isinstance(artifact_paths, dict):
        raise RunError("artifact_paths must be a mapping")
    known = load_artifacts()["artifacts"]
    cleaned: dict[str, str] = {}
    for key, raw in artifact_paths.items():
        artifact_id = str(key).strip()
        if artifact_id not in REMAPPABLE_PRODUCT_ARTIFACTS or artifact_id not in known:
            raise RunError(
                f"artifact_paths may only remap product artifacts "
                f"{sorted(REMAPPABLE_PRODUCT_ARTIFACTS)}; got {artifact_id!r}"
            )
        try:
            cleaned[artifact_id] = _validate_artifact_path_override(
                f"artifact_paths[{artifact_id!r}]", raw
            )
        except ConfigError as exc:
            raise RunError(str(exc)) from exc
    try:
        load_artifacts(artifact_paths=cleaned)
    except ConfigError as exc:
        raise RunError(str(exc)) from exc
    return cleaned


def new_state(
    run_id: str,
    mode: str,
    pipeline: dict[str, Any],
    *,
    autonomy_level: str = "strict",
    artifact_paths: dict[str, str] | None = None,
) -> dict[str, Any]:
    validate_autonomy_level(mode, autonomy_level)
    validated_paths = validate_artifact_paths(artifact_paths)
    stages = pipeline["stages"]
    stage_status = {stage["id"]: "pending" for stage in stages}
    gate_status = {
        stage["gate"]["id"]: {
            "status": "pending",
            "approvers": stage["gate"].get("approvers", [stage["gate"].get("approver", "human")]),
            "required_approvals": stage["gate"].get("required_approvals", 1),
            "approvals": [],
            "rejections": [],
            "decided_by": None,
            "decided_at": None,
            "evidence": [],
            "attempts": 0,
            "external_webhook": stage["gate"].get("external_webhook"),
            "approval_ttl_seconds": stage["gate"].get("approval_ttl_seconds"),
        }
        for stage in stages
    }
    if mode != "brownfield":
        # A greenfield run never enters s_in. Mark it accepted so the stage
        # machine starts at intake instead of asking for a backup that does
        # not exist.
        stage_status["s_in"] = "accepted"
        gate_status["gate_s_in"] = {
            "status": "approved",
            "approvers": ["system"],
            "required_approvals": 1,
            "approvals": [{"approver": "system", "action": "approve", "at": utc_now(), "jti": None}],
            "rejections": [],
            "decided_by": "system:greenfield",
            "decided_at": utc_now(),
            "evidence": ["greenfield mode: s_in not applicable"],
            "attempts": 0,
            "external_webhook": None,
            "approval_ttl_seconds": None,
            }
    start = "s_in" if mode == "brownfield" else "s00_intake"
    now = utc_now()
    state: dict[str, Any] = {
        "schema_version": "1.0.0",
        "run_id": run_id,
        "mode": mode,
        # New runs execute `02-independent-verifier` before every role gate
        # and every TASK_DONE.  Historical runs have no such field, and their
        # journals keep validating exactly as they were written.
        "verification_policy": "role",
        "autonomy_level": autonomy_level,
        "current_stage": start,
        "stage_status": stage_status,
        "gate_status": gate_status,
        "tasks": {},
        "veto_counters": {},
        "human_spec_approved": False,
        "restore_drill_passed": mode != "brownfield",
        "last_event_hash": "0" * 64,
        "event_count": 0,
        "created_at": now,
        "updated_at": now,
    }
    if validated_paths:
        state["artifact_paths"] = validated_paths
    return state


def state_path(run_dir: Path) -> Path:
    return run_dir / "state.json"


def load_state(run_dir: Path) -> dict[str, Any]:
    path = state_path(run_dir)
    if path.is_symlink():
        raise RunError(f"run state must not be a symlink: {path}")
    if not path.exists():
        raise RunError(f"run state not found: {path}")
    # state.json is the journal anchor and changes on every mutation; reading
    # it through the shared JSON cache risks handing back the previous anchor.
    state: dict[str, Any] = load_json(path, use_cache=False)
    validate_against_schema(state, "state.schema.json", str(path))
    return state


def _fsync_directory(directory: Path) -> None:
    """Make a rename durable by syncing the directory that holds it.

    POSIX only: Windows has no directory handle to sync, and opening a
    directory as a file fails there.
    """
    if not hasattr(os, "O_DIRECTORY"):
        return
    try:
        descriptor = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(descriptor)
    except OSError:
        pass
    finally:
        os.close(descriptor)


def save_state(run_dir: Path, state: dict[str, Any]) -> None:
    state["updated_at"] = utc_now()
    validate_against_schema(state, "state.schema.json", "state.json")
    path = state_path(run_dir)
    payload = (json.dumps(state, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    # The journal fsyncs its line; the anchor has to be as durable as the
    # line it points at, or a power cut leaves the two disagreeing.
    write_bytes_nofollow(path, payload, append=False)
    _fsync_directory(path.parent)


def stage_list(pipeline: dict[str, Any]) -> list[dict[str, Any]]:
    return sorted(pipeline["stages"], key=lambda stage: stage["order"])


def find_stage(pipeline: dict[str, Any], stage_id: str) -> dict[str, Any]:
    stages: list[dict[str, Any]] = pipeline["stages"]
    for stage in stages:
        if stage["id"] == stage_id:
            return stage
    raise RunError(f"unknown stage: {stage_id}")


def current_stage(state: dict[str, Any], pipeline: dict[str, Any]) -> dict[str, Any] | None:
    """The first stage that is not accepted yet.

    The function answers and does not write.  A reader that compares
    `state["current_stage"]` with the pipeline must not have the answer
    written over the evidence first — otherwise the check can never fire.
    `set_current_stage` is the one that moves the field.
    """
    for stage in stage_list(pipeline):
        if state["stage_status"].get(stage["id"]) != "accepted":
            return stage
    return None


def set_current_stage(state: dict[str, Any], pipeline: dict[str, Any]) -> dict[str, Any] | None:
    """Move `current_stage` to the first stage that is not accepted yet."""
    stage = current_stage(state, pipeline)
    state["current_stage"] = stage["id"] if stage else None
    return stage


def stage_gate(state: dict[str, Any], stage: dict[str, Any]) -> dict[str, Any]:
    gates: dict[str, dict[str, Any]] = state["gate_status"]
    gate_id = stage["gate"]["id"]
    if gate_id not in gates:
        # New multi-approver structure
        gate_def = stage["gate"]
        gates[gate_id] = {
            "status": "pending",
            "approvers": gate_def.get("approvers", [gate_def.get("approver", "human")]),
            "required_approvals": gate_def.get("required_approvals", 1),
            "approvals": [],  # list of {"approver": "...", "action": "approve", "at": "...", "jti": "..."}
            "rejections": [],  # list of {"approver": "...", "action": "reject", "at": "...", "jti": "..."}
            "decided_by": None,
            "decided_at": None,
            "evidence": [],
            "attempts": 0,
            "external_webhook": gate_def.get("external_webhook"),
            "approval_ttl_seconds": gate_def.get("approval_ttl_seconds"),
        }
    return gates[gate_id]


def add_task(state: dict[str, Any], task: dict[str, Any]) -> None:
    task_id = task["task_id"]
    if task_id in state["tasks"]:
        raise RunError(f"task already exists: {task_id}")
    if task.get("status") not in TASK_STATUSES:
        raise RunError(f"invalid task status: {task.get('status')}")
    state["tasks"][task_id] = task


def get_task(state: dict[str, Any], task_id: str) -> dict[str, Any]:
    tasks: dict[str, dict[str, Any]] = state["tasks"]
    if task_id not in tasks:
        raise RunError(f"unknown task: {task_id}")
    return tasks[task_id]


def claim_task(state: dict[str, Any], task_id: str, owner: str) -> dict[str, Any]:
    task = get_task(state, task_id)
    if task["owner"] != owner:
        raise RunError(f"task {task_id} is owned by {task['owner']}, not {owner}")
    if task["status"] != "pending":
        raise RunError(f"task {task_id} is {task['status']}, cannot claim")
    for dep in task["deps"]:
        if dep not in state["tasks"] or state["tasks"][dep]["status"] != "accepted":
            raise RunError(f"task {task_id} is blocked by dependency {dep}")
    task["status"] = "in_progress"
    task["lease"] = owner
    return task


def _resolve_under(run_dir: Path, raw: str) -> Path:
    if not isinstance(raw, str):
        raise RunError(f"path must be a string: {raw!r}")
    if "\x00" in raw:
        raise RunError(f"path contains a NUL byte: {raw!r}")
    candidate_path = Path(raw)
    if ".." in candidate_path.parts:
        raise RunError(f"path must not contain '..': {raw}")
    run_root = run_dir.resolve()
    candidate = candidate_path
    if not candidate.is_absolute():
        candidate = run_root / candidate
    lexical = Path(os.path.normpath(str(candidate)))
    if lexical == run_root or run_root not in lexical.parents:
        raise RunError(f"path escapes {run_root}: {raw}")
    from .runtime.base import RuntimeFailure
    from .runtime.staging import reject_symlink_chain

    try:
        reject_symlink_chain(run_root, lexical)
    except RuntimeFailure as exc:
        raise RunError(str(exc)) from exc
    resolved = lexical.resolve()
    if resolved == run_root or run_root not in resolved.parents:
        raise RunError(f"path escapes {run_root}: {raw}")
    return resolved


def _allowed_paths(task: dict[str, Any], run_dir: Path) -> list[tuple[Path, bool]]:
    """Allowed files resolved against the run directory, plus the task deliverable.

    A directory grant must be declared: a trailing slash always scopes a tree,
    and a suffix-less entry (``product/src``) may scope the directory that
    exists at that path (GitHub path labels work this way).  A path with a
    suffix (``product/src/app.py``) is a file declaration — a directory that
    appeared under that name must not widen it into an undeclared subtree.
    """
    allowed: list[tuple[Path, bool]] = []
    for entry in task["allowed_files"]:
        raw = str(entry)
        base = _resolve_under(run_dir, raw)
        is_dir = raw.endswith("/") or (base.is_dir() and not Path(raw).suffix)
        allowed.append((base, is_dir))
    allowed.append((_resolve_under(run_dir, f"tasks/{task['task_id']}/deliverable.md"), False))
    return allowed


def check_allowed_files(task: dict[str, Any], artifacts: list[str], run_dir: Path) -> None:
    allowed = _allowed_paths(task, run_dir)
    for item in artifacts:
        candidate = _resolve_under(run_dir, str(item))
        if any(
            candidate == path or (is_dir and path in candidate.parents)
            for path, is_dir in allowed
        ):
            continue
        raise RunError(
            f"artifact {item!r} is outside allowed_files for {task['task_id']}: "
            f"{task['allowed_files']}"
        )


def submit_task(
    state: dict[str, Any],
    task_id: str,
    role: str,
    artifacts: list[str],
    *,
    run_dir: Path,
) -> dict[str, Any]:
    validate_task_id(task_id)
    task = get_task(state, task_id)
    if task["owner"] != role:
        raise RunError(f"task {task_id} is owned by {task['owner']}, not {role}")
    if task["status"] != "in_progress":
        raise RunError(f"task {task_id} is {task['status']}, cannot submit")
    check_allowed_files(task, artifacts, run_dir)
    run_root = run_dir.resolve()
    canonical: list[str] = []
    for item in artifacts:
        raw = str(item)
        resolved = _resolve_under(run_dir, raw)
        relative = resolved.relative_to(run_root).as_posix()
        if resolved.is_dir() and raw.endswith("/"):
            relative += "/"
        canonical.append(relative)
    task["status"] = "review"
    task["artifacts"] = list(dict.fromkeys(canonical))
    task["lease"] = None
    return task


def accept_task(state: dict[str, Any], task_id: str) -> dict[str, Any]:
    task = get_task(state, task_id)
    if task["status"] != "review":
        raise RunError(f"task {task_id} is {task['status']}, cannot accept")
    task["status"] = "accepted"
    return task


def reject_task(
    state: dict[str, Any],
    task_id: str,
    reason: str,
    *,
    max_attempts: int | None = None,
) -> dict[str, Any]:
    validate_task_id(task_id)
    task = get_task(state, task_id)
    if task["status"] not in {"in_progress", "review"}:
        raise RunError(
            f"task {task_id} is {task['status']}; only a task in progress or review can be rejected"
        )
    budget = load_budget()
    if max_attempts is None:
        max_attempts = int(budget["default_max_attempts"])
    limit = effective_max_attempts(state, int(max_attempts))
    task["attempts"] += 1
    if task["attempts"] >= limit:
        policy = str(budget.get("on_attempts_exhausted", "escalate"))
        task["status"] = "blocked" if policy == "pause" else "escalated"
    else:
        task["status"] = "pending"
    task["lease"] = None
    task.setdefault("reject_reasons", []).append(reason)
    return task


def gate_record(state: dict[str, Any], stage: dict[str, Any], *, status: str, decided_by: str, evidence: list[str]) -> dict[str, Any]:
    if status not in GATE_STATUSES:
        raise RunError(f"invalid gate status: {status}")
    gate = stage_gate(state, stage)
    gate["status"] = status
    gate["decided_by"] = decided_by
    gate["decided_at"] = utc_now()
    gate["evidence"] = evidence
    if status == "approved":
        state["stage_status"][stage["id"]] = "accepted"
    elif status == "rejected":
        state["stage_status"][stage["id"]] = "in_progress"
        gate["attempts"] += 1
    elif status == "needs_human":
        state["stage_status"][stage["id"]] = "blocked"
    return gate


def initialise_pipeline_state(
    run_dir: Path,
    run_id: str,
    mode: str,
    *,
    autonomy_level: str = "strict",
    artifact_paths: dict[str, str] | None = None,
) -> dict[str, Any]:
    pipeline = load_pipeline()
    state = new_state(
        run_id,
        mode,
        pipeline,
        autonomy_level=autonomy_level,
        artifact_paths=artifact_paths,
    )
    save_state(run_dir, state)
    return state
