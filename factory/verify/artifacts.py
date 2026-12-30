"""Artifact integrity checks (extracted from factory/verify.py)."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from ..artifacts import resolve_recorded_path, sha256_dir
from ..config import load_pipeline, load_run_artifacts
from ..errors import ConfigError, FactoryError
from ..journal import read_events, sha256_file


def _check_recorded_artifacts(
    run_dir: Path,
    entries: list[dict[str, Any]],
    label: str,
    root_paths: list[str] | None = None,
    latest: dict[str, dict[str, Any]] | None = None,
) -> list[str]:
    errors: list[str] = []
    if root_paths is None:
        root_paths = [
            str(spec["path"])
            for spec in load_run_artifacts(run_dir)["artifacts"].values()
            if spec.get("root")
        ]
    for entry in entries:
        recorded = str(entry.get("path", ""))
        if latest is not None and recorded and latest.get(recorded) is not None:  # noqa: SIM102
            # A later submission of the same path supersedes this record: a
            # dependent task may legitimately rewrite a file its predecessor
            # submitted.  Only the newest recorded hash binds the file.
            if latest[recorded] is not entry:
                continue
        expected = str(entry.get("sha256", ""))
        try:
            target = resolve_recorded_path(run_dir, recorded, root_paths=root_paths)
        except FactoryError as exc:
            errors.append(f"{label}: invalid artifact path {recorded}: {exc}")
            continue
        if not target.exists():
            errors.append(f"{label}: artifact is missing: {recorded}")
            continue
        try:
            actual = sha256_dir(target) if recorded.endswith("/") else sha256_file(target)
        except (OSError, ConfigError) as exc:
            errors.append(f"{label}: cannot hash {recorded}: {exc}")
            continue
        if actual != expected:
            errors.append(f"{label}: artifact tampered after submission/approval: {recorded}")
    return errors


def artifact_integrity_errors(  # noqa: C901
    run_dir: Path,
    state: dict[str, Any],
    events: list[dict[str, Any]],
    stage_id: str | None = None,
) -> list[str]:
    """Re-hash every recorded artifact and compare it with the journal.

    The journal is the source of truth: `GATE_DECISION` and `TASK_DONE` carry
    the hashes of what was approved, `ARTIFACT_SUBMIT` the hashes of what was
    submitted.  This is what turns the flight recorder from a log into a
    tamper-evident artifact store.
    """
    approved: dict[str, list[dict[str, Any]]] = {}
    submitted: dict[str, dict[str, dict[str, Any]]] = {}
    task_done: dict[str, list[dict[str, Any]]] = {}
    task_submitted: dict[str, dict[str, dict[str, Any]]] = {}
    for event in events:
        artifacts = event.get("artifacts") or []
        verdict = (event.get("verdict") or {}).get("status")
        event_type = event.get("event_type")
        stage = str(event.get("stage") or "")
        task = event.get("task_id")
        # Clearing events drop previously recorded submissions so a rejected
        # or reworked stage/task is verified only against its current bytes.
        # A producer that deleted or renamed a file after a rework must not
        # make `verify` fail on the artifact that is no longer there (ENG-08).
        # REWORK/TASK_RESET may carry no artifacts, so this branch runs before
        # the artifacts-empty check below.
        if event_type in {"STAGE_RESET", "VETO", "REWORK", "TASK_RESET"} or (
            event_type == "GATE_DECISION" and verdict in {"FAIL", "BLOCKED", "NEEDS_HUMAN"}
        ):
            if task:
                task_submitted.pop(str(task), None)
                task_done.pop(str(task), None)
            elif stage:
                # A rejecting decision or veto sends work back down the
                # `rework_to` chain: submissions on every stage it reopens
                # are stale too.  Resetting a stage reopens it alone.
                reopened = {stage}
                if event_type in {"GATE_DECISION", "VETO"}:
                    from ..pipeline import rework_scope

                    reopened = set(rework_scope(load_pipeline(), stage))
                for reopened_stage in reopened:
                    submitted.pop(reopened_stage, None)
                    approved.pop(reopened_stage, None)
                # Reopened stages put their tasks back to `pending`: drop
                # their submissions and accepted verdicts so a stale record
                # cannot bind a removed or changed file.
                for task_id, task_record in state["tasks"].items():
                    if task_record.get("stage") in reopened:
                        task_submitted.pop(str(task_id), None)
                        task_done.pop(str(task_id), None)
            continue
        if not isinstance(artifacts, list) or not artifacts:
            continue
        if (
            event_type in {"GATE_DECISION", "RISK_ACCEPTANCE"}
            and verdict in {"PASS", "ACCEPTED_RISK"}
            and not task
        ):
            approved[stage] = artifacts
        elif event_type == "TASK_DONE" and task:
            task_done[str(task)] = artifacts
        elif event_type == "ARTIFACT_SUBMIT" and task:
            task_submitted.setdefault(str(task), {}).update(
                {str(item.get("path")): item for item in artifacts}
            )
        elif event_type == "ARTIFACT_SUBMIT" and stage:
            submitted.setdefault(stage, {}).update(
                {str(item.get("path")): item for item in artifacts}
            )

    errors: list[str] = []
    root_paths = [
        str(spec["path"])
        for spec in load_run_artifacts(run_dir, state)["artifacts"].values()
        if spec.get("root")
    ]
    groups: list[tuple[str, list[dict[str, Any]]]] = []
    for stage, status in state["stage_status"].items():
        if stage_id and stage != stage_id:
            continue
        if status == "accepted":
            entries = approved.get(stage) or list(submitted.get(stage, {}).values())
        elif status == "review":
            entries = list(submitted.get(stage, {}).values())
        else:
            entries = []
        if entries:
            groups.append((f"stage {stage}", entries))
    for task_id, task in state["tasks"].items():
        if stage_id and task.get("stage") != stage_id:
            continue
        if task.get("status") == "accepted":
            entries = task_done.get(task_id) or list(task_submitted.get(task_id, {}).values())
        elif task.get("status") == "review":
            entries = list(task_submitted.get(task_id, {}).values())
        else:
            entries = []
        if entries:
            groups.append((f"task {task_id}", entries))

    # `nano` shares `product/src/todo.py` between dependent tasks, so the same
    # path is recorded several times across the run.  Only the newest recorded
    # hash binds the file; older records are history, not a second witness.
    # The newest record is chosen among the entries checked in this call, so a
    # file left behind by a rejected task still fails against its accepted
    # predecessor.
    checked = {id(entry) for _, entries in groups for entry in entries}
    bound_paths = {
        str(entry.get("path", ""))
        for _, entries in groups
        for entry in entries
        if isinstance(entry, dict) and entry.get("path")
    }
    latest: dict[str, dict[str, Any]] = {}
    rerecords: dict[str, list[dict[str, Any]]] = {}
    # Single chronological pass: whichever of a checked record or ARTIFACT_RERECORD
    # appeared later in the journal binds the path.
    for event in events:
        artifacts = event.get("artifacts") or []
        if not isinstance(artifacts, list):
            continue
        if event.get("event_type") == "ARTIFACT_RERECORD":
            label = f"re-record {event.get('stage')}"
            if event.get("task_id"):
                label += f"/{event.get('task_id')}"
            for item in artifacts:
                if not isinstance(item, dict):
                    continue
                path = str(item.get("path", ""))
                if path not in bound_paths:
                    continue
                latest[path] = item
                rerecords.setdefault(label, []).append(item)
            continue
        for item in artifacts:
            if id(item) in checked:
                latest[str(item.get("path", ""))] = item

    for label, entries in groups:
        errors.extend(_check_recorded_artifacts(run_dir, entries, label, root_paths, latest))
    for label, entries in rerecords.items():
        errors.extend(_check_recorded_artifacts(run_dir, entries, label, root_paths, latest))
    return errors


def rerecord_summary(run_dir: Path) -> list[dict[str, Any]]:
    """Every `ARTIFACT_RERECORD` in the journal, grouped by stage and task.

    `verify` prints this so an auditor sees that an artifact changed after it
    was accepted, without having to read the journal by hand.
    """
    try:
        events = read_events(run_dir / "blackbox.jsonl")
    except FactoryError:
        return []
    grouped: dict[tuple[str, str | None], dict[str, Any]] = {}
    for event in events:
        if event.get("event_type") != "ARTIFACT_RERECORD":
            continue
        key = (str(event.get("stage") or ""), event.get("task_id"))
        row = grouped.setdefault(
            key,
            {"stage": key[0], "task_id": key[1], "count": 0, "paths": []},
        )
        row["count"] += 1
        for item in event.get("artifacts") or []:
            if isinstance(item, dict) and item.get("path"):
                row["paths"].append(str(item["path"]))
    return list(grouped.values())
