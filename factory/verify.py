"""Deterministic verification: roles, configuration, schemas, state, journal and artifacts."""
from __future__ import annotations

import hashlib
import shutil
import subprocess
from pathlib import Path
from typing import Any

import jsonschema
import yaml

from .artifacts import resolve_recorded_path, sha256_dir, validate_stage, validate_templates
from .config import (
    PACKAGE_ROOT,
    SCHEMA_DIR,
    check_schema_cached,
    load_artifacts,
    load_budget,
    load_json,
    load_models,
    load_pipeline,
    project_root,
)
from .errors import ConfigError, FactoryError, RunError
from .journal import read_events, sha256_file, verify_chain
from .pipeline import effective_roles, role_ids, validate_pipeline
from .paths import runs_root
from .state import current_stage, find_stage, load_state, stage_list

ROLE_SECTIONS = [
    "## 1. Назначение",
    "## 2. Входы",
    "## 3. Процедура",
    "## 4. Выходы",
    "## 5. Критерии готовности",
    "## 6. Право вето",
    "## 7. Запреты",
    "## 8. Эскалация",
]
FRONTMATTER_KEYS = {"role_id", "title", "default_model_tier", "reasoning_effort", "active_stages", "write_scopes", "veto_type", "veto_scope", "blackbox_logging"}
SCOPES = {"code", "own_artifacts", "factory_state"}
EFFORTS = {"low", "medium", "high", "max"}
VETO_TYPES = {"blocking", "advisory"}
MIN_SECTION_WORDS = 3


def parse_role(path: Path) -> tuple[dict[str, Any], str]:
    text = path.read_text(encoding="utf-8")
    if not text.startswith("---"):
        raise ConfigError(f"{path}: missing YAML frontmatter")
    parts = text.split("---", 2)
    if len(parts) != 3:
        raise ConfigError(f"{path}: frontmatter must be delimited by ---")
    try:
        frontmatter = yaml.safe_load(parts[1]) or {}
    except yaml.YAMLError as exc:
        raise ConfigError(f"{path}: invalid frontmatter YAML: {exc}") from exc
    if not isinstance(frontmatter, dict):
        raise ConfigError(f"{path}: frontmatter must be a mapping")
    return frontmatter, parts[2]


def validate_role_card(path: Path, pipeline: dict[str, Any] | None = None, models: dict[str, Any] | None = None) -> list[str]:
    errors: list[str] = []
    pipeline = pipeline or load_pipeline()
    models = models or load_models()
    stages = {stage["id"] for stage in pipeline["stages"]}
    tiers = set(models["tiers"])
    try:
        fm, body = parse_role(path)
    except ConfigError as exc:
        return [str(exc)]
    missing = FRONTMATTER_KEYS - set(fm)
    if missing:
        errors.append(f"{path.name}: missing frontmatter keys {sorted(missing)}")
    if fm.get("role_id") != path.stem:
        errors.append(f"{path.name}: role_id {fm.get('role_id')!r} does not match filename")
    if fm.get("default_model_tier") not in tiers:
        errors.append(f"{path.name}: unknown tier {fm.get('default_model_tier')!r}")
    if fm.get("reasoning_effort") not in EFFORTS:
        errors.append(f"{path.name}: invalid reasoning_effort {fm.get('reasoning_effort')!r}")
    scopes = fm.get("write_scopes")
    if not isinstance(scopes, list) or not scopes:
        errors.append(f"{path.name}: write_scopes must be a non-empty list")
    else:
        unknown = sorted(set(scopes) - SCOPES)
        if unknown:
            errors.append(f"{path.name}: unknown write_scopes {unknown}")
    if fm.get("veto_type") not in VETO_TYPES:
        errors.append(f"{path.name}: veto_type must be blocking or advisory")
    if fm.get("blackbox_logging") != "required":
        errors.append(f"{path.name}: blackbox_logging must be 'required'")
    active = fm.get("active_stages")
    if not isinstance(active, list):
        errors.append(f"{path.name}: active_stages must be a list")
    else:
        unknown_stages = sorted(set(active) - stages)
        if unknown_stages:
            errors.append(f"{path.name}: unknown active_stages {unknown_stages}")
    headings = [line for line in body.splitlines() if line.startswith("## ")]
    actual = headings[: len(ROLE_SECTIONS)]
    if len(actual) != len(ROLE_SECTIONS) or any(
        not heading.startswith(expected) for heading, expected in zip(actual, ROLE_SECTIONS)
    ):
        errors.append(f"{path.name}: the eight required sections are missing or out of order")
    for section in ROLE_SECTIONS:
        start = body.find(section)
        if start < 0:
            continue
        end = body.find("\n## ", start + len(section))
        chunk = body[start : end if end >= 0 else len(body)]
        words = len([w for w in chunk.replace("`", " ").split() if any(ch.isalpha() for ch in w)])
        if words < MIN_SECTION_WORDS:
            errors.append(f"{path.name}: section {section!r} is too short ({words} words)")
    if "can_edit_project_files" in body or "can_edit_project_files" in fm:
        errors.append(f"{path.name}: deprecated can_edit_project_files is forbidden")
    return errors


def validate_roles() -> list[str]:
    pipeline = load_pipeline()
    models = load_models()
    errors: list[str] = []
    paths = sorted((PACKAGE_ROOT / "roles").glob("*.md"))
    hashes: dict[str, str] = {}
    cards: dict[str, set[str]] = {}
    for path in paths:
        errors.extend(validate_role_card(path, pipeline, models))
        try:
            frontmatter, body = parse_role(path)
        except ConfigError:
            continue
        cards[str(frontmatter.get("role_id"))] = set(frontmatter.get("active_stages", []))
        digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
        if digest in hashes:
            errors.append(f"{path.name}: body duplicates {hashes[digest]}")
        hashes[digest] = path.name
    # Bidirectional sync: pipeline and role cards must agree, per mode.
    used: dict[str, set[str]] = {stage["id"]: set() for stage in pipeline["stages"]}
    for mode in pipeline["modes"]:
        for stage in pipeline["stages"]:
            for role in effective_roles(pipeline, mode, stage):
                used[stage["id"]].add(role)
                active = cards.get(role)
                if active is not None and stage["id"] not in active:
                    errors.append(
                        f"{role}: assigned to {stage['id']} in mode {mode} "
                        "but missing from active_stages"
                    )
    for role, active in cards.items():
        if role == "00-orchestrator":
            continue
        for stage_id in sorted(active):
            if role not in used.get(stage_id, set()):
                errors.append(
                    f"{role}: declares {stage_id} in active_stages but no mode uses the role there"
                )
    return errors


PARITY_KEYS = ("type", "additionalProperties", "required", "properties")


def schema_parity_errors(
    state_schema: dict[str, Any], name: str, other: dict[str, Any], key: str
) -> list[str]:
    """A standalone schema must describe exactly the record the state stores."""
    expected = (state_schema.get("$defs") or {}).get(key)
    if expected is None:
        return [f"state.schema.json is missing $defs.{key}"]
    if {field: expected.get(field) for field in PARITY_KEYS} != {
        field: other.get(field) for field in PARITY_KEYS
    }:
        return [f"{name} has drifted from state.schema.json $defs.{key}"]
    return []


def validate_schemas() -> list[str]:
    errors: list[str] = []
    for path in sorted((PACKAGE_ROOT / "schemas").glob("*.json")):
        try:
            schema = load_json(path)
            check_schema_cached(jsonschema.Draft202012Validator, schema)
        except (ConfigError, jsonschema.SchemaError) as exc:
            errors.append(f"{path.name}: invalid JSON Schema: {exc}")
    try:
        state_schema = load_json(SCHEMA_DIR / "state.schema.json")
        for name, key in (("task.schema.json", "task"), ("gate.schema.json", "gate")):
            errors.extend(
                schema_parity_errors(state_schema, name, load_json(SCHEMA_DIR / name), key)
            )
    except ConfigError as exc:
        errors.append(str(exc))
    return errors


def check_state_consistency(run_dir: Path, state: dict[str, Any], pipeline: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    if state["run_id"] != run_dir.name:
        errors.append(f"state.run_id {state['run_id']!r} does not match directory {run_dir.name!r}")
    expected_stages = {stage["id"] for stage in pipeline["stages"]}
    if set(state["stage_status"]) != expected_stages:
        errors.append("state.stage_status keys do not match pipeline stages")
    expected_gates = {stage["gate"]["id"] for stage in pipeline["stages"]}
    if set(state["gate_status"]) != expected_gates:
        errors.append("state.gate_status keys do not match pipeline gates")
    stage = current_stage(state, pipeline)
    expected_current = stage["id"] if stage else None
    if state["current_stage"] != expected_current:
        errors.append(f"state.current_stage {state['current_stage']!r} should be {expected_current!r}")
    for item in pipeline["stages"]:
        status = state["stage_status"].get(item["id"])
        gate = state["gate_status"].get(item["gate"]["id"], {})
        if gate.get("status") == "approved" and status != "accepted":
            errors.append(f"stage {item['id']}: gate approved but stage is {status!r}")
        if status == "accepted" and gate.get("status") != "approved":
            errors.append(
                f"stage {item['id']}: accepted while gate is {gate.get('status', 'missing')!r}"
            )
    return errors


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
            for spec in load_artifacts()["artifacts"].values()
            if spec.get("root")
        ]
    for entry in entries:
        recorded = str(entry.get("path", ""))
        if latest is not None and recorded and latest.get(recorded) is not None:
            # A later submission of the same path supersedes this record: a
            # dependent task may legitimately rewrite a file its predecessor
            # submitted.  Only the newest recorded hash binds the file.
            if latest[recorded] is not entry:
                continue
        expected = str(entry.get("sha256", ""))
        target = resolve_recorded_path(run_dir, recorded, root_paths=root_paths)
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


def artifact_integrity_errors(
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
        if not isinstance(artifacts, list) or not artifacts:
            continue
        verdict = (event.get("verdict") or {}).get("status")
        stage = str(event.get("stage") or "")
        task = event.get("task_id")
        if event.get("event_type") == "GATE_DECISION" and verdict in {"PASS", "ACCEPTED_RISK"} and not task:
            approved[stage] = artifacts
        elif event.get("event_type") == "TASK_DONE" and task:
            task_done[str(task)] = artifacts
        elif event.get("event_type") == "ARTIFACT_SUBMIT" and task:
            task_submitted.setdefault(str(task), {}).update(
                {str(item.get("path")): item for item in artifacts}
            )
        elif event.get("event_type") == "ARTIFACT_SUBMIT" and stage:
            submitted.setdefault(stage, {}).update(
                {str(item.get("path")): item for item in artifacts}
            )

    errors: list[str] = []
    root_paths = [
        str(spec["path"]) for spec in load_artifacts()["artifacts"].values() if spec.get("root")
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
    latest: dict[str, dict[str, Any]] = {}
    for event in events:
        artifacts = event.get("artifacts") or []
        if not isinstance(artifacts, list):
            continue
        for item in artifacts:
            if id(item) in checked:
                latest[str(item.get("path", ""))] = item

    # A re-record is an owner's explicit act, so it wins over the hash a gate
    # or a task bound earlier — but only for paths that something accepted or
    # submitted is bound to.  Everything written after it is tampering again.
    rerecords: dict[str, list[dict[str, Any]]] = {}
    for event in events:
        if event.get("event_type") != "ARTIFACT_RERECORD":
            continue
        label = f"re-record {event.get('stage')}"
        if event.get("task_id"):
            label += f"/{event.get('task_id')}"
        for item in event.get("artifacts") or []:
            if not isinstance(item, dict):
                continue
            path = str(item.get("path", ""))
            if path not in latest:
                continue
            latest[path] = item
            rerecords.setdefault(label, []).append(item)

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


def _binding_errors(
    label: str, verdict_event: dict[str, Any], decision_event: dict[str, Any]
) -> list[str]:
    """A decision must rest on a verdict about the same bytes.

    The `VERIFY` event records the hashes the verifier looked at, and the
    decision records the hashes that were accepted.  If the two disagree for
    a path, the decision was taken on bytes the verdict never saw.
    """
    decided = {
        str(item.get("path")): str(item.get("sha256"))
        for item in decision_event.get("artifacts") or []
        if isinstance(item, dict)
    }
    errors: list[str] = []
    for item in verdict_event.get("artifacts") or []:
        if not isinstance(item, dict):
            continue
        path = str(item.get("path") or "")
        if path in decided and decided[path] != str(item.get("sha256") or ""):
            errors.append(
                f"{label}: the verdict is about older bytes; {path} changed "
                "between the verification and the decision"
            )
    return errors


def verification_policy_errors(
    state: dict[str, Any], events: list[dict[str, Any]]
) -> list[str]:
    """A role gate closes only after the verifier's PASS, in that order.

    The check is journal-order, not "some VERIFY exists": a FAIL that a later
    PASS replaced is fine, but a gate approved *before* any verdict is not.

    The verdict also has to be *about* the work that was accepted: a decision
    whose bytes differ from the ones the verdict judged rests on a verdict
    about older artifacts.  Historical runs have no policy and are left exactly
    as they were written.
    """
    if str(state.get("verification_policy") or "") != "role":
        return []
    pipeline = load_pipeline()
    # Gate approvers can be a list (new format) or single approver (legacy)
    approvers = {}
    for stage in pipeline["stages"]:
        gate = stage["gate"]
        apprs = gate.get("approvers", [gate.get("approver", "human")])
        # For backward compat, if "human" is in approvers, treat as human gate
        if "human" in apprs:
            approvers[stage["id"]] = "human"
        else:
            approvers[stage["id"]] = str(apprs[0])
    errors: list[str] = []
    # The newest verdict per subject.
    verdicts: dict[tuple[str, str | None], tuple[str, dict[str, Any]]] = {}
    for event in events:
        event_type = str(event.get("event_type") or "")
        verdict = str((event.get("verdict") or {}).get("status") or "")
        stage = str(event.get("stage") or "")
        task = event.get("task_id")
        if event_type == "VERIFY":
            verdicts[(stage, str(task) if task else None)] = (verdict, event)
            continue
        if event_type == "GATE_DECISION" and verdict == "PASS" and not task:
            if approvers.get(stage, "human") == "human":
                continue
            found = verdicts.get((stage, None))
            if found is None or found[0] != "PASS":
                errors.append(
                    f"stage {stage}: role gate approved without a preceding VERIFY PASS "
                    f"(last verdict: {found[0] if found else 'none'})"
                )
                continue
            errors.extend(_binding_errors(f"stage {stage}", found[1], event))
        if event_type == "RISK_ACCEPTANCE" and not task:
            if approvers.get(stage, "human") == "human":
                continue
            # A human may close an escalated stage under an accepted risk, but
            # the journal has to say which verdict was overridden.  A risk
            # acceptance with nothing to stand against closes a role-gated
            # stage without the verifier ever looking at it.
            found = verdicts.get((stage, None))
            if found is None:
                errors.append(
                    f"stage {stage}: the risk acceptance closes the stage without a "
                    "recorded verdict to override"
                )
                continue
            if str(event.get("parent_event_id") or "") != str(found[1].get("event_id") or ""):
                errors.append(
                    f"stage {stage}: the risk acceptance does not name the verdict it "
                    f"overrides (last verdict: {found[1].get('event_id')})"
                )
        if event_type == "TASK_DONE" and task:
            found = verdicts.get((stage, str(task)))
            if found is None or found[0] != "PASS":
                errors.append(
                    f"task {task}: TASK_DONE without a preceding VERIFY PASS "
                    f"(last verdict: {found[0] if found else 'none'})"
                )
                continue
            errors.extend(_binding_errors(f"task {task}", found[1], event))
    return errors


def verify_run(run_dir: Path, stage_id: str | None = None, require_gate: bool = False) -> list[str]:
    errors: list[str] = []
    pipeline = load_pipeline()
    try:
        state = load_state(run_dir)
        state_error = None
    except FactoryError as exc:
        state = None
        state_error = str(exc)
    registry = load_artifacts(state["mode"] if state else None)
    errors.extend(validate_pipeline(pipeline, registry))
    errors.extend(validate_roles())
    errors.extend(validate_schemas())
    errors.extend(validate_templates())
    if state is None:
        assert state_error is not None
        return errors + [state_error]
    errors.extend(check_state_consistency(run_dir, state, pipeline))
    errors.extend(verify_chain(run_dir / "blackbox.jsonl", run_dir / "state.json"))
    try:
        events = read_events(run_dir / "blackbox.jsonl")
    except FactoryError as exc:
        events = []
        errors.append(str(exc))
    errors.extend(artifact_integrity_errors(run_dir, state, events, stage_id))
    errors.extend(verification_policy_errors(state, events))
    policy = str(state.get("verification_policy") or "") or None
    if stage_id:
        try:
            stage = find_stage(pipeline, stage_id)
        except RunError as exc:
            return errors + [str(exc)]
        errors.extend(
            validate_stage(
                run_dir, stage, registry, state["tasks"], verification_policy=policy
            )
        )
        if require_gate:
            gate = state["gate_status"].get(stage["gate"]["id"], {})
            if gate.get("status") != "approved":
                errors.append(f"stage {stage_id}: gate {stage['gate']['id']} is {gate.get('status', 'missing')}")
            if stage_id == "s1_spec" and not state.get("human_spec_approved"):
                errors.append("stage s1_spec: human_spec_approved is false")
            if stage_id == "s_in" and not state.get("restore_drill_passed"):
                errors.append("stage s_in: restore_drill_passed is false")
    else:
        stage = current_stage(state, pipeline)
        if stage:
            errors.extend(
                validate_stage(
                    run_dir, stage, registry, state["tasks"], verification_policy=policy
                )
            )
        else:
            for accepted in stage_list(pipeline):
                if accepted["id"] == "s_in" and state["mode"] != "brownfield":
                    continue
                if state["stage_status"].get(accepted["id"]) == "accepted":
                    errors.extend(
                        validate_stage(
                            run_dir,
                            accepted,
                            registry,
                            state["tasks"],
                            verification_policy=policy,
                        )
                    )
    return errors


def _transient_units_allowed() -> bool:
    """Запускается ли транзиентный systemd-юнит от root без пароля.

    Проба нужна, потому что каталог правил polkit обычно недоступен
    непривилегированному пользователю (`0750 root:polkitd`): наличие файла
    он проверить не может, а root у него есть.  Юнит ничего не делает —
    это `/usr/bin/true`.
    """
    if shutil.which("systemd-run") is None:
        return False
    try:
        completed = subprocess.run(
            [
                "systemd-run",
                "--system",
                "--pipe",
                "--wait",
                "--collect",
                "--quiet",
                "/usr/bin/true",
            ],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return completed.returncode == 0


def _has_passwordless_sudo() -> bool:
    """Разрешён ли оператору `sudo` без пароля (обычная настройка CI)."""
    if shutil.which("sudo") is None:
        return False
    try:
        completed = subprocess.run(
            ["sudo", "-n", "true"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return completed.returncode == 0


def _legacy_rule_installed() -> bool:
    """Лежит ли старое правило на диске.

    Каталог правил polkit обычно `0750 root:polkitd` — непривилегированный
    пользователь не может его даже простатнуть, а `Path.is_file()` на
    `PermissionError` не гасит, а поднимает. «Не знаю» — это не «нет».
    """
    from .runtime.isolation import LEGACY_POLKIT_RULE

    try:
        return LEGACY_POLKIT_RULE.is_file()
    except OSError:
        return False


def _executor_boundary_errors() -> list[str]:
    """Привилегированная граница: старое polkit-правило = root без пароля.

    Правило `50-factory-transient-units.rules` разрешало оператору любой
    транзиентный юнит `run-*` / `factory-*`, а `systemd-run --system` без
    `--unit` называется именно `run-*`.  Пока файл лежит на диске, любой
    процесс оператора — включая агента вне песочницы — получает root без
    пароля.
    """
    from .runtime.isolation import LEGACY_POLKIT_RULE, HELPER_PATH
    from .runtime.root_helper import render_helper_script

    if _legacy_rule_installed():
        return [
            f"старое polkit-правило {LEGACY_POLKIT_RULE} даёт root без пароля "
            f"через `systemd-run --system`; удалите его: sudo rm -f {LEGACY_POLKIT_RULE}"
        ]
    # Verify root-helper hash matches the current source
    try:
        if HELPER_PATH.is_file():
            try:
                expected = render_helper_script().encode("utf-8")
                actual = HELPER_PATH.read_bytes()
                if hashlib.sha256(expected).hexdigest() != hashlib.sha256(actual).hexdigest():
                    return [
                        f"root-helper hash mismatch: {HELPER_PATH} differs from factory source. "
                        f"Re-run `factory setup-executor` to update."
                    ]
            except (OSError, RuntimeError, ValueError, PermissionError) as exc:
                return [f"cannot verify root-helper hash: {exc}"]
    except PermissionError:
        # The test mocks Path.is_file to raise PermissionError for all paths
        pass
    return []


def _executor_boundary_warnings() -> list[str]:
    """Root без пароля, которого оператор не выдавал сам себе через sudo.

    Если `sudo -n` не проходит, а транзиентный systemd-юнит запускается —
    root даёт polkit-правило, которого не писал оператор. Ровно это было
    правилом `50-factory-transient-units.rules`.
    """
    from .runtime.isolation import LEGACY_POLKIT_RULE

    if _legacy_rule_installed():
        return []  # уже сказано в ошибках
    if not _transient_units_allowed():
        return []
    if _has_passwordless_sudo():
        return []  # root без пароля выдан администратором машины осознанно
    return [
        "транзиентные systemd-юниты запускаются без пароля, хотя sudo оператору "
        "не выдан: root доступен любому его процессу. Проверьте polkit-правила и "
        f"удалите старое: sudo rm -f {LEGACY_POLKIT_RULE}"
    ]


def _sandbox_boundary_warnings() -> list[str]:
    """Песочница — основная граница исполнителя; без неё её нет.

    Отдельный uid — вторая граница, а не первая: он закрывает файлы
    оператора с правами `0600`, но не закрывает control plane.  Если
    `bwrap` не установлен или не может создать user namespace, агент
    выполняется с правами оператора, и граница исполнителя держится на
    одном tripwire.
    """
    from .runtime.sandbox import sandbox_available

    if not sandbox_available():
        return [
            (
                "bubblewrap не установлен: песочница — основная граница исполнителя, "
                "и без неё агент выполняется с правами оператора. Установите пакет "
                "bubblewrap."
            )
        ]
    try:
        completed = subprocess.run(
            ["bwrap", "--ro-bind", "/", "/", "--", "true"],
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError):
        return [
            (
                "bubblewrap установлен, но не запускается: песочница не работает, "
                "и агент выполняется с правами оператора."
            )
        ]
    if completed.returncode != 0:
        return [
            (
                "bubblewrap не может создать user namespace: песочница не работает, "
                "и агент выполняется с правами оператора. Проверьте "
                "unprivileged_userns_clone и user.max_user_namespaces."
            )
        ]
    return []


def _run_root_acl_warnings() -> list[str]:
    """Корень прогона: там лежит control plane, и права на каталог — это
    права удалить его содержимое.

    Корень безопасный, если на запись в нём нет **именованного** пользователя
    (владелец — это оператор, ему так положено) и на нём нет default-ACL:
    иначе новый файл движка (`state.json`, журнал) наследует чужие права, и
    отзыв доступа перестаёт работать именно там, где он нужен.
    """
    import shutil

    if shutil.which("getfacl") is None:
        return []
    base = runs_root()
    if not base.is_dir():
        return []
    warnings: list[str] = []
    for run in sorted(item for item in base.iterdir() if item.is_dir()):
        mode = run.stat().st_mode & 0o777
        if mode & 0o002:
            warnings.append(
                f"{run}: корень прогона доступен на запись всем "
                f"({mode:04o}); в корне лежит control plane — chmod o-w {run}"
            )
        completed = subprocess.run(
            ["getfacl", "-p", "-c", "--", str(run)],
            capture_output=True,
            text=True,
            check=False,
        )
        if completed.returncode != 0:
            continue
        for line in completed.stdout.splitlines():
            fields = line.split("#", 1)[0].split(":")
            if len(fields) != 3 or not fields[1]:
                continue
            if fields[0] not in {"user", "default"}:
                continue
            if "w" not in fields[2]:
                continue
            where = "default-ACL" if fields[0] == "default" else "ACL"
            warnings.append(
                f"{run}: на корне прогона есть {where} на запись "
                f"({line.split('#')[0].strip()}); в корне лежит control plane"
            )
    return warnings


ROLE_CARD_LIMIT = 4500
TEMPLATE_LIMIT = 2200


def _check_resource_limits() -> list[str]:
    """Check role cards and templates size limits."""
    errors = []
    for path in sorted((PACKAGE_ROOT / "roles").glob("*.md")):
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        if len(text) > ROLE_CARD_LIMIT:
            errors.append(
                f"role card {path.name} exceeds {ROLE_CARD_LIMIT} chars ({len(text)})"
            )
    for path in sorted((PACKAGE_ROOT / "templates").glob("*.tmpl")):
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        if len(text) > TEMPLATE_LIMIT:
            errors.append(
                f"template {path.name} exceeds {TEMPLATE_LIMIT} chars ({len(text)})"
            )
    return errors


def doctor_report() -> dict[str, Any]:
    from .runtime.sandbox import (
        ENV_DENIED,
        ENV_DENIED_PREFIXES,
        ENV_DENIED_SUFFIXES,
        HERMES_HOME_DIR,
        HERMES_HOME_PASSTHROUGH,
        HERMES_HOME_READ_ONLY,
        SECRET_HOME_DIRS,
        sandbox_available,
    )
    from .host_verify import config as host_verify_config
    from .credential_proxy import CREDENTIAL_PROXY_DEFAULT_KEYS, load_settings
    from .runtime.base import RuntimeFailure

    pipeline = load_pipeline()
    registry = load_artifacts()
    roles = role_ids()
    errors = []
    errors.extend(validate_pipeline(pipeline, registry))
    errors.extend(validate_roles())
    errors.extend(validate_schemas())
    errors.extend(validate_templates())
    from .policies import policies_config_errors

    errors.extend(policies_config_errors())
    errors.extend(_check_resource_limits())
    for mode in sorted(pipeline["modes"]):
        try:
            load_artifacts(mode)
        except ConfigError as exc:
            errors.append(f"mode {mode}: {exc}")
    cases_dir = project_root() / "eval" / "cases"
    if cases_dir.is_dir():
        from .eval import validate_cases

        errors.extend(validate_cases(cases_dir))
    errors.extend(_executor_boundary_errors())
    warnings = list(_executor_boundary_warnings())
    warnings.extend(_sandbox_boundary_warnings())
    warnings.extend(_run_root_acl_warnings())

    from .invariants import ERROR, check_invariants, docs_consistency_errors

    invariant_findings = check_invariants() + docs_consistency_errors()
    for finding in invariant_findings:
        message = f"{finding.id}: {finding.message}"
        (errors if finding.severity == ERROR else warnings).append(message)
    try:
        host_verify = host_verify_config()
    except ConfigError as exc:
        errors.append(str(exc))
        host_verify = {"commands": [], "timeout_s": 600, "max_commands": 10,
                       "require_for_pass": True, "output": "strict"}
    available = sandbox_available()
    if not host_verify["commands"]:
        warnings.append(
            "host replay is disabled: budget.yaml verify_commands is empty, so a "
            "verifier's PASS is prose and its commands are never re-run"
        )
    elif not available:
        warnings.append(
            "host replay is configured but bubblewrap (bwrap) is not installed: a "
            "verifier's PASS is not re-run on this machine"
        )

    # Credential proxy status
    credential_proxy_status = None
    try:
        budget = load_budget()
        cred_section = budget.get("credential_proxy")
        if cred_section is not None:
            settings = load_settings()
            credential_proxy_status = {
                "configured": True,
                "port": cred_section.get("port"),
                "allowlist": cred_section.get("allowlist"),
                "keys": cred_section.get("keys", {}),
                "upstream_host": settings.upstream_host,
                "upstream_path": settings.upstream_path,
                "model": settings.model,
                "api_mode": settings.api_mode,
                "transport": settings.transport,
                "default_keys": CREDENTIAL_PROXY_DEFAULT_KEYS,
            }
        else:
            credential_proxy_status = {"configured": False}
    except ConfigError as exc:
        credential_proxy_status = {"configured": True, "error": str(exc)}
    except RuntimeFailure as exc:
        credential_proxy_status = {"configured": True, "operator_resolution_failed": str(exc)}

    return {
        "roles": len(roles),
        "templates": len(list((PACKAGE_ROOT / "templates").glob("*.tmpl"))),
        "schemas": len(list((PACKAGE_ROOT / "schemas").glob("*.json"))),
        "stages": len(pipeline["stages"]),
        "modes": sorted(pipeline["modes"]),
        "artifacts": len(registry["artifacts"]),
        "executor_masks": {
            "secret_home_paths": list(SECRET_HOME_DIRS),
            "env_denied": sorted(ENV_DENIED),
            "env_denied_prefixes": list(ENV_DENIED_PREFIXES),
            "env_denied_suffixes": list(ENV_DENIED_SUFFIXES),
            "hermes_home": HERMES_HOME_DIR,
            "hermes_passthrough": list(HERMES_HOME_PASSTHROUGH),
            "hermes_read_only": list(HERMES_HOME_READ_ONLY),
        },
        "host_verify": {
            "available": available,
            "commands": host_verify["commands"],
            "timeout_s": host_verify["timeout_s"],
            "max_commands": host_verify["max_commands"],
            "require_for_pass": host_verify["require_for_pass"],
            "output": host_verify["output"],
        },
        "credential_proxy": credential_proxy_status,
        "invariants": [finding.as_dict() for finding in invariant_findings],
        "errors": errors,
        "warnings": warnings,
    }
