"""Gate policies: schema, evaluation and real gate_approve integration."""
from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from factory.config import PACKAGE_ROOT, SCHEMA_DIR, load_json, validate_instance
from factory.engine import gate_approve, make_approval_token, submit_work
from factory.errors import ConfigError, VerificationError
from factory.policies import (
    evaluate_policies,
    load_policies,
    policies_config_errors,
)

BRIEF = (
    "## 1. Цель (JTBD)\n\nХранить задачи.\n"
    "## 2. Out-of-Scope\n\nНет синхронизации.\n"
    "## 3. Требования\n\nОдна задача — одна строка.\n"
    "## 4. Профиль\n\nОдин пользователь.\n"
)
GLOSSARY = "## Термины\n\nЗадача — единица работы.\n"


def _write_policy(tmp_path: Path, name: str, data: dict) -> Path:
    path = tmp_path / name
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return path


def _sections_policy(sections: list[str], *, required: bool = True) -> dict:
    return {
        "id": "verdict",
        "type": "required_sections",
        "artifact": "interview_brief",
        "sections": sections,
        "required": required,
    }


def _approve(run: Path, key: bytes) -> dict:
    submit_work(
        run.name,
        stage_id="s00_intake",
        role="01-smart-interviewer",
        artifacts=["artifacts/interview-brief.md", "artifacts/GLOSSARY.md"],
        root=run.parent,
    )
    token = make_approval_token(
        key=key,
        run_id=run.name,
        subject="gate_s00",
        approver="human:reviewer",
        action="approve",
    )
    return gate_approve(
        run.name,
        gate_id="gate_s00",
        approver="human:reviewer",
        evidence=["brief accepted"],
        root=run.parent,
        approval_token=token,
    )


def test_example_policy_file_validates_against_the_schema():
    example = PACKAGE_ROOT / "policies.example.yaml"
    data = yaml.safe_load(example.read_text(encoding="utf-8"))
    schema = load_json(SCHEMA_DIR / "policies.schema.json")
    validate_instance(data, schema, str(example))


def test_missing_policy_file_means_no_policies(tmp_path):
    data = load_policies(tmp_path / "absent.yaml")
    assert data == {"schema_version": "1.0", "policies": {}}


def test_invalid_schema_is_rejected(tmp_path):
    path = _write_policy(
        tmp_path,
        "broken.yaml",
        {
            "schema_version": "1.0",
            "policies": {"gate_s0": [{"id": "bad", "type": "required_sections"}]},
        },
    )
    with pytest.raises(ConfigError, match="policies"):
        load_policies(path)
    assert policies_config_errors(path), "doctor must report the broken file"


def test_unknown_policy_type_is_rejected(tmp_path):
    path = _write_policy(
        tmp_path,
        "unknown.yaml",
        {
            "schema_version": "1.0",
            "policies": {"gate_s0": [{"id": "bad", "type": "magic"}]},
        },
    )
    with pytest.raises(ConfigError):
        load_policies(path)


def test_required_sections_pass_fail_and_missing_artifact(tmp_path):
    (tmp_path / "artifacts").mkdir()
    (tmp_path / "artifacts" / "interview-brief.md").write_text(BRIEF, encoding="utf-8")

    good = evaluate_policies(
        tmp_path, "gate_s0", path=_write_policy(
            tmp_path, "good.yaml",
            {"schema_version": "1.0", "policies": {"gate_s0": [_sections_policy(["## 1. Цель (JTBD)"])]}},
        )
    )
    assert good.ok
    assert any("PASS" in item for item in good.evidence)

    bad = evaluate_policies(
        tmp_path, "gate_s0", path=_write_policy(
            tmp_path, "bad.yaml",
            {"schema_version": "1.0", "policies": {"gate_s0": [_sections_policy(["## Verdict"])]}},
        )
    )
    assert not bad.ok
    assert any("## Verdict" in failure for failure in bad.failures)

    (tmp_path / "artifacts" / "interview-brief.md").unlink()
    missing = evaluate_policies(
        tmp_path, "gate_s0", path=_write_policy(
            tmp_path, "missing.yaml",
            {"schema_version": "1.0", "policies": {"gate_s0": [_sections_policy(["## Verdict"])]}},
        )
    )
    assert any("artifact is missing" in failure for failure in missing.failures)


def test_optional_policy_failure_is_only_a_warning(tmp_path):
    path = _write_policy(
        tmp_path,
        "optional.yaml",
        {
            "schema_version": "1.0",
            "policies": {"gate_s0": [_sections_policy(["## Verdict"], required=False)]},
        },
    )
    result = evaluate_policies(tmp_path, "gate_s0", path=path)
    assert result.ok
    assert result.failures == []
    assert any("WARN" in item for item in result.evidence)


def test_command_policy_requires_the_allowlist(tmp_path, monkeypatch):
    monkeypatch.setattr("factory.host_verify.sandbox_status", lambda: (True, ""))

    def _unexpected(*args, **kwargs):
        raise AssertionError("a non-allowlisted command must never be executed")

    monkeypatch.setattr("factory.host_verify.run_command", _unexpected)
    path = _write_policy(
        tmp_path,
        "command.yaml",
        {
            "schema_version": "1.0",
            "policies": {
                "gate_s0": [
                    {"id": "unsafe", "type": "command", "argv": ["rm", "-rf", "/"]}
                ]
            },
        },
    )
    result = evaluate_policies(tmp_path, "gate_s0", path=path)
    assert not result.ok
    assert any("verify_commands" in failure for failure in result.failures)


def test_command_policy_pass_fail_and_no_sandbox(tmp_path, monkeypatch):
    calls: list[tuple] = []
    policy = {"id": "suite", "type": "command", "argv": ["python3", "-m", "pytest"]}
    path = _write_policy(
        tmp_path,
        "command.yaml",
        {"schema_version": "1.0", "policies": {"gate_s0": [policy]}},
    )
    monkeypatch.setattr("factory.host_verify.sandbox_status", lambda: (True, ""))

    monkeypatch.setattr(
        "factory.host_verify.run_command",
        lambda *args, **kwargs: calls.append((args, kwargs)) or (0, "1 passed", None),
    )
    ok = evaluate_policies(tmp_path, "gate_s0", path=path)
    assert ok.ok
    assert len(calls) == 1

    monkeypatch.setattr(
        "factory.host_verify.run_command",
        lambda *args, **kwargs: (1, "1 failed", None),  # noqa: ARG005
    )
    failed = evaluate_policies(tmp_path, "gate_s0", path=path)
    assert not failed.ok
    assert any("exited 1" in message for message in failed.failures)

    monkeypatch.setattr(
        "factory.host_verify.sandbox_status",
        lambda: (False, "loopback: Failed RTM_NEWADDR"),
    )
    no_sandbox = evaluate_policies(tmp_path, "gate_s0", path=path)
    assert not no_sandbox.ok
    assert any("sandbox unavailable" in message for message in no_sandbox.failures)
    assert any("loopback: Failed RTM_NEWADDR" in message for message in no_sandbox.failures)


def test_gate_approve_is_blocked_by_a_required_policy(nano_run, monkeypatch, tmp_path):
    run, _, _ = nano_run
    (run / "artifacts" / "interview-brief.md").write_text(BRIEF, encoding="utf-8")
    (run / "artifacts" / "GLOSSARY.md").write_text(GLOSSARY, encoding="utf-8")
    key = b"a" * 32
    monkeypatch.setenv("FACTORY_APPROVAL_KEY", "a" * 32)
    path = _write_policy(
        tmp_path,
        "block.yaml",
        {
            "schema_version": "1.0",
            "policies": {"gate_s00": [_sections_policy(["## Verdict"])]},
        },
    )
    monkeypatch.setenv("FACTORY_POLICIES_FILE", str(path))

    with pytest.raises(VerificationError, match="gate policies failed"):
        _approve(run, key)

    from factory.state import load_state

    state = load_state(run)
    assert state["gate_status"]["gate_s00"]["status"] == "pending"


def test_gate_approve_records_passing_policy_evidence(nano_run, monkeypatch, tmp_path):
    run, _, _ = nano_run
    (run / "artifacts" / "interview-brief.md").write_text(BRIEF, encoding="utf-8")
    (run / "artifacts" / "GLOSSARY.md").write_text(GLOSSARY, encoding="utf-8")
    key = b"a" * 32
    monkeypatch.setenv("FACTORY_APPROVAL_KEY", "a" * 32)
    path = _write_policy(
        tmp_path,
        "allow.yaml",
        {
            "schema_version": "1.0",
            "policies": {
                "gate_s00": [_sections_policy(["## 1. Цель (JTBD)"])],
            },
        },
    )
    monkeypatch.setenv("FACTORY_POLICIES_FILE", str(path))

    _approve(run, key)
    from factory.journal import read_events

    decisions = [
        event for event in read_events(run / "blackbox.jsonl")
        if event.get("event_type") == "GATE_DECISION"
    ]
    assert decisions
    evidence = (decisions[-1].get("verdict") or {}).get("evidence") or []
    assert any("policy verdict" in item and "PASS" in item for item in evidence)
