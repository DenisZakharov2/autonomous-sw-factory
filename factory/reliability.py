"""Read-only reliability check and budget summary for one run.

`factory reliability check` answers the agent's pre-submit question — "are the
components of this run consistent?" — without writing anything: the journal
hash chain, the `state.json` anchor, artifact presence/schema for the current
stage, deliverable completeness for tasks in review, and spend against the
mode budget from `runtime/usage.jsonl`. Unknown numbers stay `null` (the same
honesty rule as `factory/usage_report.py`): a missing ledger is not zero
spend, and there is no invented cost projection.

The same budget summary is attached to every work order by `factory next`
(`budget` block) so an agent sees `budget_low` before it burns the cap.
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from .artifacts import (
    artifact_path,
    pattern_paths,
    policy_allows,
    validate_acceptance,
    validate_json_artifact,
    validate_markdown,
    validate_plan,
    validate_sbom,
    validate_traceability,
    validate_verification_report,
)
from .checkpoint import verify_checkpoint
from .config import load_pipeline, load_run_artifacts, validate_against_schema
from .errors import FactoryError
from .journal import read_events, utc_now, verify_chain
from .paths import run_dir as safe_run_dir
from .state import current_stage, load_state
from .usage_report import build_usage_report
from .verify.artifacts import artifact_integrity_errors

RECOMMENDED_CHECKS = [
    "hash_chain",
    "state_anchor",
    "artifact_integrity",
    "checkpoint",
    "artifacts_present",
    "schema_valid",
    "deliverable_complete",
    "budget_ok",
]

_BUDGET_ALERT_PCT = 15.0


def budget_block(run_id: str, *, root: str | Path | None = None) -> dict[str, Any]:
    """Spend against the mode budget caps, from `runtime/usage.jsonl` only.

    `remaining_pct` is the minimum over the measured dimensions (tokens,
    minutes, usd); a dimension the runtime could not measure stays out
    instead of counting as zero spend. No ledger at all -> every spend field
    is `null` and `remaining_pct` is `null`.
    """
    run_dir = safe_run_dir(run_id, root)
    state = load_state(run_dir)
    pipeline = load_pipeline()
    caps = (
        pipeline["modes"][state["mode"]].get("budget") or {}
        if state["mode"] in pipeline["modes"]
        else {}
    )
    block: dict[str, Any] = {
        "tokens_spent": None,
        "tokens_cap": caps.get("tokens"),
        "usd_spent": None,
        "usd_cap": caps.get("usd"),
        "minutes_spent": None,
        "minutes_cap": caps.get("minutes"),
        "remaining_pct": None,
        "alert": None,
    }
    report, warning = build_usage_report(run_id, root=root)
    if warning is not None:
        return block
    totals = report["totals"]
    if not totals.get("steps"):
        # An initialized but never-used ledger measures nothing; reporting a
        # confident 100% remaining would be inventing a measurement.
        return block
    block["tokens_spent"] = totals.get("tokens")
    block["usd_spent"] = totals.get("usd")
    seconds = totals.get("seconds")
    block["minutes_spent"] = round(seconds / 60.0, 4) if isinstance(seconds, (int, float)) else None

    remaining: list[float] = []
    for spent_key, cap_key in (
        ("tokens_spent", "tokens_cap"),
        ("usd_spent", "usd_cap"),
        ("minutes_spent", "minutes_cap"),
    ):
        spent, cap = block[spent_key], block[cap_key]
        if isinstance(spent, (int, float)) and isinstance(cap, (int, float)) and cap > 0:
            remaining.append(max(0.0, 100.0 * (1.0 - float(spent) / float(cap))))
    if remaining:
        block["remaining_pct"] = round(min(remaining), 1)
        if block["remaining_pct"] < _BUDGET_ALERT_PCT:
            block["alert"] = "budget_low"
    return block


def _check(name: str, status: str, details: str) -> dict[str, str]:
    return {"name": name, "status": status, "details": details}


def _spec_paths(
    run_dir: Path, spec: dict[str, Any], stage_id: str, tasks: dict[str, Any]
) -> tuple[list[Path], bool]:
    """Existing files for a spec and whether every required file is present."""
    if spec.get("per_task"):
        owners = [t for t in tasks.values() if t.get("stage") == stage_id]
        if not owners:
            return [], False
        paths = [
            artifact_path(run_dir, spec, task_id=t["task_id"], stage_id=stage_id)
            for t in owners
        ]
        existing = [path for path in paths if path.is_file() and not path.is_symlink()]
        return existing, len(existing) == len(paths)
    if spec.get("per_pattern"):
        found = pattern_paths(run_dir, spec)
        return found, bool(found)
    path = artifact_path(run_dir, spec, stage_id=stage_id)
    present = path.is_file() and not path.is_symlink()
    return ([path] if present else []), present


def _validate_spec_files(spec: dict[str, Any], paths: list[Path]) -> list[str]:
    errors: list[str] = []
    for path in paths:
        if spec.get("schema") and not spec.get("per_task") and not spec.get("per_pattern"):
            errors.extend(validate_json_artifact(path, Path(str(spec["schema"])).name))
        if spec.get("required_sections"):
            errors.extend(validate_markdown(path, list(spec["required_sections"])))
        if spec.get("report") == "verification" and path.is_file():
            errors.extend(
                validate_verification_report(
                    path, require_deterministic_check=not spec.get("per_task")
                )
            )
    return errors


def _presence_and_schema(  # noqa: C901
    run_dir: Path, stage: dict[str, Any], registry: dict[str, Any], state: dict[str, Any]
) -> tuple[list[str], list[str], int]:
    """Return (missing artifact ids, schema/section errors, files validated)."""
    missing: list[str] = []
    errors: list[str] = []
    validated = 0
    tasks = state.get("tasks") or {}
    for artifact_id in stage["artifacts"]:
        spec = dict(registry["artifacts"][artifact_id])
        spec["id"] = artifact_id
        if not policy_allows(spec, state.get("verification_policy")):
            continue
        if spec.get("directory"):
            try:
                path = artifact_path(run_dir, spec, stage_id=stage["id"])
            except FactoryError as exc:
                errors.append(str(exc))
                missing.append(artifact_id)
                continue
            present = path.is_dir() and any(
                item.is_file()
                and not item.is_symlink()
                and "__pycache__" not in item.relative_to(path).parts
                and item.suffix not in {".pyc", ".pyo"}
                for item in path.rglob("*")
            )
            if not present:
                missing.append(artifact_id)
            continue
        try:
            paths, complete = _spec_paths(run_dir, spec, stage["id"], tasks)
        except FactoryError as exc:
            errors.append(str(exc))
            missing.append(artifact_id)
            continue
        if not complete:
            missing.append(artifact_id)
        if paths:
            validated += len(paths)
            errors.extend(_validate_spec_files(spec, paths))
    if stage["id"] == "s1_spec" and (run_dir / "artifacts" / "spec.md").exists():
        errors.extend(validate_traceability(run_dir))
    if stage["id"] == "s3_plan" and (run_dir / "artifacts" / "plan.md").exists():
        errors.extend(validate_plan(run_dir))
    if stage["id"] == "s5_acceptance" and (run_dir / "artifacts" / "acceptance.md").exists():
        errors.extend(validate_acceptance(run_dir))
    if stage["id"] == "s2_architecture":
        contract_spec = (registry.get("artifacts") or {}).get("api_contract")
        if contract_spec:
            spec = dict(contract_spec)
            spec["id"] = "api_contract"
            try:
                contract = artifact_path(run_dir, spec, stage_id=stage["id"])
            except FactoryError as exc:
                errors.append(str(exc))
            else:
                if contract.is_file() and not contract.is_symlink():
                    try:
                        contract_text = contract.read_text(encoding="utf-8")
                    except (OSError, UnicodeDecodeError) as exc:
                        errors.append(f"{contract.name}: cannot read api contract: {exc}")
                    else:
                        if re.search(r"\b(TODO|FIXME)\b", contract_text):
                            errors.append(f"{contract.name}: api contract still has TODO/FIXME markers")
    if stage["id"] == "s15_quarantine":
        from .quarantine import verify_lock

        lock_spec = dict((registry.get("artifacts") or {}).get("skills_lock") or {})
        if lock_spec:
            lock_spec["id"] = "skills_lock"
            try:
                errors.extend(verify_lock(artifact_path(run_dir, lock_spec, stage_id=stage["id"])))
            except FactoryError as exc:
                errors.append(str(exc))
    if stage["id"] == "s6_security":
        sbom_spec = (registry.get("artifacts") or {}).get("sbom")
        if sbom_spec:
            try:
                sbom_path = artifact_path(run_dir, sbom_spec, stage_id=stage["id"])
            except FactoryError as exc:
                errors.append(str(exc))
            else:
                if sbom_path.is_file():
                    errors.extend(validate_sbom(sbom_path))
    return missing, errors, validated


def _deliverable_check(run_dir: Path, state: dict[str, Any]) -> dict[str, str]:
    tasks = (state.get("tasks") or {}).values()
    review = [t for t in tasks if t.get("stage") == "s4_build" and t.get("status") == "review"]
    in_progress = [
        t for t in tasks if t.get("stage") == "s4_build" and t.get("status") == "in_progress"
    ]
    problems: list[str] = []
    for task in review:
        deliverable = run_dir / "tasks" / str(task["task_id"]) / "deliverable.md"
        if deliverable.is_symlink() or not deliverable.is_file():
            problems.append(f"{task['task_id']}: deliverable.md missing")
            continue
        try:
            text = deliverable.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            problems.append(f"{task['task_id']}: deliverable.md is unreadable")
            continue
        if not re.search(
            r"(?:exit_code|код\s+возврата)\s*[:=]?\s*`?0`?(?![\d.])",
            text,
            re.IGNORECASE,
        ):
            problems.append(f"{task['task_id']}: deliverable.md has no exit_code 0")
    if problems:
        return _check("deliverable_complete", "FAIL", "; ".join(problems[:3]))
    if review:
        return _check("deliverable_complete", "PASS", f"{len(review)} build deliverable(s) verified")
    if in_progress:
        return _check(
            "deliverable_complete",
            "WARN",
            f"no tasks in review; {len(in_progress)} in progress",
        )
    return _check("deliverable_complete", "PASS", "no build tasks awaiting review")


def _budget_check(run_id: str, root: str | Path | None) -> dict[str, str]:
    try:
        block = budget_block(run_id, root=root)
    except Exception as exc:
        return _check("budget_ok", "WARN", f"usage unknown: {exc}")
    overspent = []
    for spent_key, cap_key, label in (
        ("tokens_spent", "tokens_cap", "tokens"),
        ("usd_spent", "usd_cap", "usd"),
        ("minutes_spent", "minutes_cap", "minutes"),
    ):
        spent, cap = block.get(spent_key), block.get(cap_key)
        if isinstance(spent, (int, float)) and isinstance(cap, (int, float)) and spent > cap:
            overspent.append(f"{label} {spent} > {cap}")
    if overspent:
        return _check("budget_ok", "FAIL", "budget exceeded: " + ", ".join(overspent))
    remaining = block["remaining_pct"]
    if remaining is None:
        return _check("budget_ok", "WARN", "usage unknown: no measured spend")
    if remaining < _BUDGET_ALERT_PCT:
        return _check("budget_ok", "WARN", f"budget_low: remaining_pct={remaining}")
    return _check("budget_ok", "PASS", f"remaining_pct={remaining}")


def _integrity_checks(
    run_dir: Path, state: dict[str, Any], log_path: Path
) -> list[dict[str, str]]:
    """Anchor, artifact-hash and checkpoint checks: the tamper-evidence trio."""
    checks: list[dict[str, str]] = []
    try:
        events = read_events(log_path)
        anchor_ok = bool(events) and (
            state.get("last_event_hash") == events[-1].get("hash")
            and state.get("event_count") == len(events)
        )
        checks.append(
            _check(
                "state_anchor",
                "PASS" if anchor_ok else "FAIL",
                "state anchor matches journal head"
                if anchor_ok
                else "state last_event_hash/event_count does not match the journal head",
            )
        )
    except Exception as exc:  # unreadable journal is a failed anchor, not a crash
        checks.append(_check("state_anchor", "FAIL", f"journal unreadable: {exc}"))
        checks.append(_check("artifact_integrity", "FAIL", f"journal unreadable: {exc}"))
    else:
        try:
            integrity_errors = artifact_integrity_errors(run_dir, state, events)
        except Exception as exc:
            integrity_errors = [f"artifact integrity cannot be checked: {exc}"]
        checks.append(
            _check(
                "artifact_integrity",
                "PASS" if not integrity_errors else "FAIL",
                "every recorded artifact matches the journal"
                if not integrity_errors
                else f"{len(integrity_errors)} error(s): {'; '.join(integrity_errors[:3])}",
            )
        )
    try:
        checkpoint_errors = verify_checkpoint(run_dir)
    except Exception as exc:
        checkpoint_errors = [f"checkpoint cannot be verified: {exc}"]
    checks.append(
        _check(
            "checkpoint",
            "PASS" if not checkpoint_errors else "FAIL",
            "checkpoint state is consistent"
            if not checkpoint_errors
            else f"{len(checkpoint_errors)} error(s): {'; '.join(checkpoint_errors[:3])}",
        )
    )
    return checks


def reliability_check(run_id: str, *, root: str | Path | None = None) -> dict[str, Any]:
    """Consistency report for one run; validated against its own schema."""
    run_dir = safe_run_dir(run_id, root)
    state = load_state(run_dir)
    pipeline = load_pipeline()
    registry = load_run_artifacts(run_dir, state)
    stage = current_stage(state, pipeline)
    log_path = run_dir / "blackbox.jsonl"

    checks: list[dict[str, str]] = []

    chain_errors = verify_chain(log_path, run_dir / "state.json")
    checks.append(
        _check(
            "hash_chain",
            "PASS" if not chain_errors else "FAIL",
            "journal hash chain verified"
            if not chain_errors
            else f"{len(chain_errors)} error(s): {'; '.join(chain_errors[:3])}",
        )
    )
    checks.extend(_integrity_checks(run_dir, state, log_path))

    if stage is None:
        checks.append(_check("artifacts_present", "PASS", "run complete: no current stage"))
        checks.append(_check("schema_valid", "PASS", "run complete: no current stage"))
    else:
        missing, errors, validated = _presence_and_schema(run_dir, stage, registry, state)
        checks.append(
            _check(
                "artifacts_present",
                "PASS" if not missing else "WARN",
                f"all {len(stage['artifacts'])} artifact(s) of {stage['id']} present"
                if not missing
                else f"pending: {', '.join(missing)}",
            )
        )
        if errors:
            checks.append(
                _check("schema_valid", "FAIL", f"{len(errors)} error(s): {'; '.join(errors[:3])}")
            )
        elif validated:
            checks.append(_check("schema_valid", "PASS", f"{validated} artifact file(s) validate"))
        else:
            checks.append(_check("schema_valid", "WARN", "no artifacts to validate yet"))

    checks.append(_deliverable_check(run_dir, state))
    checks.append(_budget_check(run_id, root))

    failed = [c["name"] for c in checks if c["status"] == "FAIL"]
    if any(
        name in {"hash_chain", "state_anchor", "artifact_integrity", "checkpoint"}
        for name in failed
    ):
        overall = "FAIL"
        action = (
            "escalate to a human with this report; do not edit state.json or the "
            "journal by hand"
        )
    elif failed:
        overall = "NEEDS_RECOVERY"
        action = (
            f"resolve failed checks ({', '.join(failed)}) per the recovery-loop "
            "protocol, then re-run factory reliability check"
        )
    else:
        overall = "PASS"
        action = f"continue: factory next --run-id {run_id}"

    result: dict[str, Any] = {
        "run_id": run_id,
        "stage": stage["id"] if stage else "complete",
        "checks": checks,
        "overall_status": overall,
        "timestamp": utc_now(),
        "next_recommended_action": action,
    }
    validate_against_schema(result, "reliability-check.schema.json", "reliability check")
    return result
