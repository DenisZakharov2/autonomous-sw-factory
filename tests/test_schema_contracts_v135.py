"""Regression tests for the v1.3.5 schemas-and-configs audit (SCH-01..SCH-09)."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

import factory.config as config_module
from factory.config import (
    PACKAGE_ROOT,
    SCHEMA_DIR,
    ConfigError,
    load_artifacts,
    load_budget,
    load_json,
    load_models,
    validate_instance,
)
from factory.verify.schemas import validate_schemas

REPO_ROOT = Path(__file__).resolve().parent.parent
SKILL_SCHEMAS = REPO_ROOT / "skills" / "verified" / "reliability-autonomy" / "schemas"


def test_reliability_check_schema_parity():
    factory_rc = load_json(SCHEMA_DIR / "reliability-check.schema.json")
    skill_rc = load_json(
        PACKAGE_ROOT.parent
        / "skills"
        / "verified"
        / "reliability-autonomy"
        / "schemas"
        / "reliability-check.schema.json"
    )
    assert skill_rc == factory_rc
    assert validate_schemas() == []


def test_policies_example_matches_artifact_sections():
    pol = yaml.safe_load((PACKAGE_ROOT / "policies.example.yaml").read_text(encoding="utf-8"))
    arts = load_artifacts()["artifacts"]
    for gate_id, entries in pol["policies"].items():
        for entry in entries:
            if entry["type"] == "required_sections":
                expected = set(arts[entry["artifact"]]["required_sections"])
                assert set(entry["sections"]).issubset(expected), f"{gate_id}/{entry['id']} drift"
            elif entry["type"] == "command":
                assert entry.get("required", True) is True, (
                    f"{gate_id}/{entry['id']} contradicts fail-closed command policy"
                )


def test_sbom_rejects_unexpected_top_level_and_component_fields():
    schema = load_json(SCHEMA_DIR / "sbom.schema.json")
    with pytest.raises(ConfigError):
        validate_instance(
            {"bomFormat": "CycloneDX", "specVersion": "1.5", "components": [], "evil": 1},
            schema,
            "sbom-top",
        )
    with pytest.raises(ConfigError):
        validate_instance(
            {
                "bomFormat": "CycloneDX",
                "specVersion": "1.5",
                "components": [{"type": "library", "name": "x", "extra": 1}],
            },
            schema,
            "sbom-comp",
        )


def test_customer_acceptance_rejects_unexpected_fields():
    schema = load_json(SKILL_SCHEMAS / "customer-acceptance.schema.json")
    base = {
        "run_id": "run-01",
        "criteria": [
            {"id": "REQ-001", "description": "done", "status": "MET", "evidence": "ok"}
        ],
        "all_met": True,
    }
    validate_instance(base, schema, "valid acceptance")
    with pytest.raises(ConfigError):
        validate_instance({**base, "evil": 1}, schema, "acceptance-top")
    bad_item = {**base, "criteria": [{**base["criteria"][0], "extra": 1}]}
    with pytest.raises(ConfigError):
        validate_instance(bad_item, schema, "acceptance-item")


def test_recovery_plan_rejects_unexpected_action_fields_and_bad_step():
    schema = load_json(SKILL_SCHEMAS / "recovery-plan.schema.json")
    base = {
        "run_id": "run-01",
        "stage": "s4_build",
        "failed_checks": ["hash_chain"],
        "actions": [
            {
                "step": 1,
                "command_or_instruction": "factory reliability check --run-id run-01",
                "expected_outcome": "PASS",
                "role": "00-orchestrator",
            }
        ],
        "max_attempts": 3,
    }
    validate_instance(base, schema, "valid recovery plan")
    with pytest.raises(ConfigError):
        validate_instance(
            {**base, "actions": [{**base["actions"][0], "extra": 1}]},
            schema,
            "recovery-action-extra",
        )
    with pytest.raises(ConfigError):
        validate_instance(
            {**base, "actions": [{**base["actions"][0], "step": 0}]},
            schema,
            "recovery-step-zero",
        )


def _work_order(**overrides: object) -> dict:
    order: dict = {
        "schema_version": "1.0.0",
        "action": "produce",
        "run_id": "run-01",
        "stage": "s4_build",
        "stage_title": "Build",
        "roles": ["12-fullstack-developer"],
        "artifacts": [],
        "pending_artifacts": [],
        "next_role": None,
        "instructions": "Produce the listed artifacts.",
        "gate": None,
        "next_command": "factory next --run-id run-01",
    }
    order.update(overrides)
    return order


def test_work_order_rejects_negative_budget_and_recovery_metrics():
    schema = load_json(SCHEMA_DIR / "work-order.schema.json")
    validate_instance(_work_order(), schema, "valid work order")
    for bad in (
        _work_order(budget={"tokens_spent": -1}),
        _work_order(budget={"remaining_pct": 101}),
        _work_order(recovery={"max_attempts": 0}),
        _work_order(recovery={"current_attempt": -1}),
    ):
        with pytest.raises(ConfigError):
            validate_instance(bad, schema, "work-order-bounds")


def _cassette(**step_overrides: object) -> dict:
    step: dict = {
        "run_id": "run-01",
        "action": "produce",
        "stage": "s4_build",
        "task_id": None,
        "next_role": "12-fullstack-developer",
        "exit_code": 0,
        "stdout": "",
        "stderr": "",
        "summary": "",
        "usage": {},
        "files": [],
        "deleted": [],
    }
    step.update(step_overrides)
    return {
        "schema_version": "1.0.0",
        "recorded_by": "test",
        "created_at": "2026-01-01T00:00:00Z",
        "steps": [step],
    }


def test_replay_cassette_rejects_out_of_range_exit_code():
    schema = load_json(SCHEMA_DIR / "replay-cassette.schema.json")
    validate_instance(_cassette(), schema, "valid cassette")
    for exit_code in (256, -256):
        with pytest.raises(ConfigError):
            validate_instance(_cassette(exit_code=exit_code), schema, "cassette-exit-code")


BASE_BUDGET = "default_max_attempts: 3\nmax_veto_retries: 3\n"
VALID_MODELS = (
    'default_tier: "tier-2"\n'
    "tiers:\n"
    '  tier-2:\n    effort: "medium"\n'
    '  tier-1:\n    effort: "low"\n'
    'fallback: ["tier-2", "tier-1"]\n'
)


def _config_root(tmp_path: Path, monkeypatch, filename: str, text: str) -> None:
    root = tmp_path / "cfg"
    root.mkdir(exist_ok=True)
    (root / filename).write_text(text, encoding="utf-8")
    operator = tmp_path / "operator.yaml"
    operator.write_text("{}\n", encoding="utf-8")
    monkeypatch.setenv("FACTORY_OPERATOR_CONFIG", str(operator))
    monkeypatch.setattr(config_module, "PACKAGE_ROOT", root)


def test_load_models_and_budget_accept_valid_config(tmp_path, monkeypatch):
    _config_root(tmp_path, monkeypatch, "models.yaml", VALID_MODELS)
    assert load_models()["default_tier"] == "tier-2"
    _config_root(tmp_path, monkeypatch, "budget.yaml", BASE_BUDGET + 'on_budget_exhausted: "pause"\n')
    budget = load_budget()
    assert budget["on_budget_exhausted"] == "pause"


@pytest.mark.parametrize(
    "text, match",
    [
        (VALID_MODELS.replace('default_tier: "tier-2"', 'default_tier: "missing"'), "default_tier"),
        (VALID_MODELS.replace('["tier-2", "tier-1"]', '["missing"]'), "fallback"),
        (VALID_MODELS.replace('effort: "low"', 'effort: "turbo"'), "effort"),
    ],
)
def test_load_models_rejects_invalid_tiers(tmp_path, monkeypatch, text, match):
    _config_root(tmp_path, monkeypatch, "models.yaml", text)
    with pytest.raises(ConfigError, match=match):
        load_models()


@pytest.mark.parametrize(
    "extra, match",
    [
        ('on_budget_exhausted: "warn"\n', "on_budget_exhausted"),
        ('on_model_unavailable: "retry"\n', "on_model_unavailable"),
        ("enforce:\n  tokens: 1\n", "enforce must be a mapping of booleans"),
    ],
)
def test_load_budget_rejects_invalid_control_values(tmp_path, monkeypatch, extra, match):
    _config_root(tmp_path, monkeypatch, "budget.yaml", BASE_BUDGET + extra)
    with pytest.raises(ConfigError, match=match):
        load_budget()


def test_state_rejects_unknown_current_stage():
    schema = load_json(SCHEMA_DIR / "state.schema.json")
    state_path = REPO_ROOT / "examples" / "nano-todo" / "state.json"
    valid = json.loads(state_path.read_text(encoding="utf-8"))
    validate_instance(valid, schema, "example state")
    validate_instance({**valid, "current_stage": "s4_build"}, schema, "known stage")
    with pytest.raises(ConfigError):
        validate_instance({**valid, "current_stage": "s_unknown"}, schema, "bad stage")
