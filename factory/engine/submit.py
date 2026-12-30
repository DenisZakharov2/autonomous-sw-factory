"""Artifact submission and re-recording."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from ..artifacts import (
    artifact_path,
    collect_artifact_entries,
    pattern_paths,
    resolve_recorded_path,
    validate_acceptance,
    validate_artifact,
    validate_json_artifact,
    validate_markdown,
    validate_plan,
    validate_sbom,
    validate_stage,
    validate_traceability,
)
from ..config import is_human_approver, load_pipeline, load_run_artifacts
from ..errors import JournalError, RunError, VerificationError
from ..journal import ARTIFACT_RECORDS, read_events, record_event, run_lock
from ..paths import run_dir as safe_run_dir
from ..pipeline import effective_owner, effective_roles
from ..quarantine import verify_lock
from ..state import find_stage, load_state, save_state, stage_gate, submit_task
from .common import VERIFIER, _model_for, verification_policy
from .core import (
    _declared_artifact_base,
    _invalidate_review_gate,
    _prepare_plan,
    _require_current,
    _require_stage_status,
    _root_paths,
    _validate_plan_merge,
)
from .work_order import _check_stage_artifact_owners, _task_entries


def submit_work(
    run_id: str,
    *,
    stage_id: str,
    role: str,
    artifacts: list[str],
    task_id: str | None = None,
    root: str | Path | None = None,
    why: str = "Producer submitted artifacts",
) -> dict[str, Any]:
    if not artifacts:
        raise RunError("at least one --artifact must be provided")
    if task_id and stage_id != "s4_build":
        raise RunError("task submissions belong to s4_build")
    run_dir = safe_run_dir(run_id, root)
    pipeline = load_pipeline()
    stage = find_stage(pipeline, stage_id)
    with run_lock(run_dir):
        state = load_state(run_dir)
        registry = load_run_artifacts(run_dir, state)
        _require_current(state, pipeline, stage)
        _require_stage_status(state, stage, {"pending", "in_progress", "review"})
        if role not in effective_roles(pipeline, state["mode"], stage):
            raise RunError(f"role {role} is not active on {stage_id} in mode {state['mode']}")
        if task_id:
            submit_task(state, task_id, role, artifacts, run_dir=run_dir)
            _invalidate_review_gate(state, pipeline, "s4_build")
            # A producer cannot submit the verifier's report: it is not theirs,
            # and binding its hash at submit time would blame them for a file
            # the verifier writes afterwards.
            entries = _task_entries(
                run_dir, state["tasks"][task_id], include_verification=False
            )
            model = _model_for(role)
            event = record_event(
                run_dir,
                state,
                stage=stage_id,
                task_id=task_id,
                role=role,
                event_type="ARTIFACT_SUBMIT",
                why=why,
                for_what=f"Submit artifacts for {stage_id}",
                action=f"Submitted {task_id}: {', '.join(artifacts)}",
                verdict_status="DRAFT",
                verified_by=role,
                artifacts=entries,
                model_tier=model["tier"],
                model_id=model["model_id"],
                reasoning_effort=model["effort"],
            )
            save_state(run_dir, state)
            return event
        roots = _root_paths(pipeline, registry, state["mode"], stage, run_dir)
        entries = collect_artifact_entries(run_dir, artifacts, root_paths=roots)
        _check_stage_artifact_owners(
            run_dir, stage, role, entries, pipeline, state, registry
        )
        errors = validate_stage(
            run_dir, stage, registry, state["tasks"], verification_policy=verification_policy(state)
        )
        state["stage_status"][stage_id] = "review" if not errors else "in_progress"
        if role != VERIFIER:
            # A producer re-submission changes the bytes under review: any prior
            # partial approvals on a multi-approver gate are now stale and must
            # not carry over onto artifacts those approvers never reviewed.
            gate = stage_gate(state, stage)
            if gate.get("status") != "approved" and gate.get("approvals"):
                gate["status"] = "pending"
                gate["approvals"] = []
                gate["decided_by"] = None
                gate["decided_at"] = None
                gate["evidence"] = []
        model = _model_for(role)
        event = record_event(
            run_dir,
            state,
            stage=stage_id,
            task_id=None,
            role=role,
            event_type="ARTIFACT_SUBMIT",
            why=why,
            for_what=f"Submit artifacts for {stage_id}",
            action=f"Submitted {', '.join(artifacts)}",
            verdict_status="DRAFT",
            verified_by=role,
            artifacts=entries,
            model_tier=model["tier"],
            model_id=model["model_id"],
            reasoning_effort=model["effort"],
        )
        save_state(run_dir, state)
        return event


def _declared_specs_for_path(  # noqa: C901
    run_dir: Path,
    pipeline: dict[str, Any],
    registry: dict[str, Any],
    state: dict[str, Any],
    target: Path,
    preferred_stage: str | None = None,
    role: str | None = None,
) -> list[tuple[dict[str, Any], str, str | None, dict[str, Any]]]:
    """Every declaration whose path is `target`: (stage, owner, task_id, spec).

    The registry is walked directly instead of through `stage_artifacts`,
    because per-task declarations (and their `{task.owner}`) are filtered out
    there unless a task id is already known.
    """
    matches: list[tuple[dict[str, Any], str, str | None, dict[str, Any]]] = []

    def task_for_path(stage_id: str) -> dict[str, Any] | None:
        """The task owning *target* under its artifacts/allowed_files, if any.

        Dependent tasks may name the same path; prefer the task that is
        actually working on it — active (in_progress/review) and owned by the
        submitting role, then any active task, then the role's task.
        """

        def resolved(raw: Any) -> Path:
            candidate = Path(str(raw))
            return (candidate if candidate.is_absolute() else run_dir / candidate).resolve()

        exact: list[dict[str, Any]] = []
        broad: list[dict[str, Any]] = []
        for task in (state.get("tasks") or {}).values():
            if not isinstance(task, dict) or task.get("stage") != stage_id:
                continue
            if any(resolved(item) == target for item in task.get("artifacts") or []):
                exact.append(task)
                continue
            for raw in task.get("allowed_files") or []:
                entry = str(raw).strip().strip("`")
                base = resolved(entry)
                is_dir = entry.endswith("/") or base.is_dir()
                if base == target or (is_dir and base in target.parents):
                    broad.append(task)
                    break

        def preference(task: dict[str, Any]) -> int:
            active = task.get("status") in {"in_progress", "review"}
            mine = role is not None and str(task.get("owner") or "") == role
            if active and mine:
                return 0
            if active:
                return 1
            return 2 if mine else 3

        candidates = exact or broad
        return min(candidates, key=preference) if candidates else None

    def scan(stages: list[dict[str, Any]]) -> None:
        for stage in stages:
            for artifact_id in stage["artifacts"]:
                spec = dict(registry["artifacts"][artifact_id])
                spec["id"] = artifact_id
                owner = effective_owner(
                    pipeline, state["mode"], artifact_id, str(spec.get("owner", ""))
                )
                if spec.get("per_task"):
                    for task in state["tasks"].values():
                        if task.get("stage") != stage["id"]:
                            continue
                        base = artifact_path(
                            run_dir, spec, task_id=str(task["task_id"]), stage_id=stage["id"]
                        )
                        if base == target:
                            resolved_owner = (
                                str(task.get("owner") or owner)
                                if owner == "{task.owner}"
                                else owner
                            )
                            matches.append(
                                (
                                    stage,
                                    resolved_owner,
                                    str(task["task_id"]),
                                    spec,
                                )
                            )
                    continue
                if spec.get("per_pattern"):
                    for item in pattern_paths(run_dir, spec):
                        resolved = item.resolve()
                        if resolved == target or (
                            resolved.is_dir() and resolved in target.parents
                        ):
                            matches.append((stage, owner, None, spec))
                    continue
                base, is_dir = _declared_artifact_base(run_dir, spec, stage_id=stage["id"])
                if base == target or (is_dir and base in target.parents):
                    task = task_for_path(stage["id"]) if is_dir else None
                    if task is not None:
                        matches.append(
                            (
                                stage,
                                str(task.get("owner") or owner),
                                str(task.get("task_id")),
                                spec,
                            )
                        )
                    else:
                        matches.append((stage, owner, None, spec))

    if preferred_stage:
        scan([stage for stage in pipeline["stages"] if stage["id"] == preferred_stage])
    if not matches:
        scan(pipeline["stages"])
    return matches


def _declared_for_path(
    run_dir: Path,
    pipeline: dict[str, Any],
    registry: dict[str, Any],
    state: dict[str, Any],
    target: Path,
    preferred_stage: str | None = None,
) -> list[tuple[dict[str, Any], str, str | None]]:
    """Backward-compatible 3-tuple view of `_declared_specs_for_path`."""
    return [
        (stage, owner, task_id)
        for stage, owner, task_id, _spec in _declared_specs_for_path(
            run_dir, pipeline, registry, state, target, preferred_stage=preferred_stage
        )
    ]


def _validate_rerecord_target(  # noqa: C901
    run_dir: Path,
    target: Path,
    spec: dict[str, Any],
    stage_id: str,
    tasks: dict[str, Any],
) -> list[str]:
    """Validate the modified file on disk before re-recording its hash."""
    if spec.get("directory"):
        return validate_artifact(run_dir, spec, tasks, stage_id=stage_id)
    errors: list[str] = []
    if spec.get("schema"):
        errors.extend(validate_json_artifact(target, Path(str(spec["schema"])).name))
    if spec.get("id") == "sbom":
        errors.extend(validate_sbom(target))
    if spec.get("required_sections"):
        errors.extend(validate_markdown(target, list(spec["required_sections"])))
    artifact_id = str(spec.get("id") or "")
    if artifact_id in {"spec", "spec_human", "traceability"}:
        errors.extend(validate_traceability(run_dir))
    elif artifact_id == "plan":
        errors.extend(validate_plan(run_dir))
    elif artifact_id == "acceptance":
        errors.extend(validate_acceptance(run_dir))
    elif artifact_id == "api_contract":
        try:
            text = target.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            errors.append(f"cannot read {artifact_id}: {exc}")
        else:
            if re.search(r"\b(TODO|FIXME)\b", text):
                errors.append(f"{artifact_id} still contains TODO or FIXME")
    elif artifact_id == "skills_lock":
        errors.extend(verify_lock(target))
    return errors


def artifact_rerecord(  # noqa: C901
    run_id: str,
    *,
    path: str,
    role: str,
    reason: str,
    evidence: list[str],
    root: str | Path | None = None,
    approver: str | None = None,
    approval_token: str | None = None,
) -> dict[str, Any]:
    """Record that an already-accepted artifact changed, on purpose.

    This is the legal alternative to a silent rewrite: the file is already on
    disk with its new content, the owner states why, and the journal keeps both
    the hash the gate approved and the hash that now binds.  It does not
    reopen the gate, does not move any stage or task status, and does not
    legitimise a later edit — any byte written after this event is tampering
    again.
    """
    reason = str(reason or "").strip()
    if not reason:
        raise RunError("re-record requires a non-empty --reason")
    evidence_list = [str(item) for item in evidence if str(item).strip()]
    if not evidence_list:
        raise RunError("re-record requires at least one --evidence reference")
    run_dir = safe_run_dir(run_id, root)
    pipeline = load_pipeline()
    with run_lock(run_dir):
        state = load_state(run_dir)
        registry = load_run_artifacts(run_dir, state)
        roots = [
            str(spec["path"])
            for spec in registry["artifacts"].values()
            if spec.get("root")
        ]
        entry = collect_artifact_entries(run_dir, [path], root_paths=roots)[0]
        target = resolve_recorded_path(run_dir, str(entry["path"]), root_paths=roots)
        events = read_events(run_dir / "blackbox.jsonl")
        previous: dict[str, Any] | None = None
        previous_stage = ""
        for event in events:
            if event.get("event_type") not in ARTIFACT_RECORDS:
                continue
            for item in event.get("artifacts") or []:
                recorded = str(item.get("path", ""))
                if not recorded:
                    continue
                if resolve_recorded_path(run_dir, recorded, root_paths=roots) == target:
                    previous = item
                    previous_stage = str(event.get("stage") or "")
        if previous is None:
            raise RunError(
                f"artifact {path!r} was never recorded in this journal; "
                "submit it through its stage instead of re-recording it"
            )
        matches = _declared_specs_for_path(
            run_dir,
            pipeline,
            registry,
            state,
            target,
            preferred_stage=previous_stage,
            role=role,
        )
        if not matches:
            raise RunError(f"artifact {entry['path']!r} is not declared by any stage or task")
        selected = next((match for match in matches if match[1] == role), matches[0])
        stage, owner, task_id, spec = selected
        if spec.get("report") == "verification":
            raise JournalError(
                f"verification report {entry['path']!r} cannot be re-recorded; "
                "re-run independent verification instead"
            )
        if not owner or owner != role:
            raise JournalError(
                f"artifact {entry['path']!r} is owned by {owner}, not {role}"
            )
        # New bytes under review invalidate any partial approvals: the gate
        # cycle restarts against the re-recorded hash (ENG-06).
        if state["stage_status"].get(stage["id"]) == "review":
            gate = stage_gate(state, stage)
            gate["status"] = "pending"
            gate["approvals"] = []
            gate["decided_by"] = None
            gate["decided_at"] = None
            gate["evidence"] = []
        # An accepted human-gated stage is closed by a human signature.  A
        # producer re-recording its bytes must present a fresh human approval
        # token so the gate cannot be quietly rewritten (ENG-06).  The token is
        # validated now and spent only after every precondition passes.
        pending_jti: str | None = None
        if state["stage_status"].get(stage["id"]) == "accepted":
            gate_approvers = [
                str(a)
                for a in stage["gate"].get(
                    "approvers", [stage["gate"].get("approver", "human")]
                )
            ]
            if any(is_human_approver(a) or a == "human" for a in gate_approvers):
                if not approver or not is_human_approver(approver) or not approval_token:
                    raise RunError(
                        f"stage {stage['id']} is accepted under a human gate; "
                        "re-recording requires --approver human:<id> and "
                        "--approval-token"
                    )
                from .gates import _check_gate_approver, _verify_approval_token

                _check_gate_approver(stage, approver)
                pending_jti = _verify_approval_token(
                    run_id,
                    stage["gate"]["id"],
                    approver,
                    approval_token,
                    "artifact-rerecord",
                )
        stage_status = state["stage_status"].get(stage["id"])
        if stage_status in {"pending", "escalated", "blocked"}:
            raise RunError(
                f"stage {stage['id']} is {stage_status}; artifacts cannot be re-recorded there"
            )
        if task_id:
            task = state["tasks"].get(task_id, {})
            if task.get("status") in {"pending", "escalated", "blocked"}:
                raise RunError(
                    f"{task_id} is {task.get('status')}; artifacts cannot be re-recorded there"
                )
        old_hash = str(previous.get("sha256", ""))
        new_hash = str(entry["sha256"])
        # Keep the path exactly as the record being superseded wrote it: `verify`
        # keys the "newest record wins" map by that string.
        recorded_path = str(previous.get("path") or entry["path"])
        if old_hash == new_hash:
            raise RunError(
                f"artifact {recorded_path!r} is unchanged ({new_hash[:8]}); nothing to re-record"
            )
        validation_errors = _validate_rerecord_target(
            run_dir, target, spec, stage["id"], state["tasks"]
        )
        if spec.get("id") == "plan":
            try:
                prepared_plan = _prepare_plan(run_dir, state)
                mode_roles = effective_roles(
                    pipeline, state["mode"], find_stage(pipeline, "s4_build")
                )
                _validate_plan_merge(prepared_plan, state, mode_roles)
            except RunError as exc:
                validation_errors.append(str(exc))
        if validation_errors:
            raise VerificationError(
                f"cannot re-record invalid artifact {recorded_path!r}:\n- "
                + "\n- ".join(validation_errors[:6])
            )
        rerecord_entries = [{**entry, "path": recorded_path, "old_sha256": old_hash}]
        directory_previous: dict[str, dict[str, Any]] = {}
        for event in events:
            if event.get("event_type") not in ARTIFACT_RECORDS:
                continue
            for item in event.get("artifacts") or []:
                if not isinstance(item, dict):
                    continue
                recorded = str(item.get("path", ""))
                if not recorded.endswith("/"):
                    continue
                try:
                    dir_target = resolve_recorded_path(run_dir, recorded, root_paths=roots)
                except RunError:
                    continue
                if dir_target.is_dir() and dir_target in target.parents:
                    directory_previous[recorded] = item
        for recorded_dir, previous_dir in directory_previous.items():
            dir_match = _declared_specs_for_path(
                run_dir,
                pipeline,
                registry,
                state,
                resolve_recorded_path(run_dir, recorded_dir, root_paths=roots),
                preferred_stage=previous_stage,
                role=role,
            )
            if not (
                any(match[1] == role for match in dir_match)
                or (
                    task_id is not None
                    and any(match[0]["id"] == stage["id"] for match in dir_match)
                )
            ):
                continue
            dir_entry = collect_artifact_entries(
                run_dir, [recorded_dir], root_paths=roots
            )[0]
            old_dir_hash = str(previous_dir.get("sha256", ""))
            if old_dir_hash == str(dir_entry["sha256"]):
                continue
            rerecord_entries.append(
                {**dir_entry, "path": recorded_dir, "old_sha256": old_dir_hash}
            )
        if pending_jti is not None:
            from .gates import _spend_jti

            _spend_jti(pending_jti)
        model = _model_for(role)
        event = record_event(
            run_dir,
            state,
            stage=stage["id"],
            task_id=task_id,
            role=role,
            event_type="ARTIFACT_RERECORD",
            why=reason,
            for_what=f"Keep {stage['id']} auditable after the artifact changed",
            action=(
                f"Re-recorded {recorded_path} {old_hash[:8]} -> {new_hash[:8]}: {reason}"
            ),
            verdict_status="DRAFT",
            verified_by=role,
            artifacts=rerecord_entries,
            evidence=evidence_list,
            reason=reason,
            model_tier=model["tier"],
            model_id=model["model_id"],
            reasoning_effort=model["effort"],
        )
        save_state(run_dir, state)
        return event

