"""Regression tests for Batch 1 (P0/P1 core, gates, verification, config fixes)."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from conftest import write_stage_verification

from factory.artifacts import validate_plan
from factory.config import _normalize_gate, load_pipeline
from factory.engine import (
    artifact_rerecord,
    gate_approve,
    gate_reject,
    make_approval_token,
    stage_reset,
    submit_work,
)
from factory.engine.verification import _verdict_is_fresh
from factory.errors import JournalError, RunError, VerificationError
from factory.journal import read_events
from factory.state import load_state, save_state

ROOT = Path(__file__).resolve().parent.parent
EXAMPLE = ROOT / "examples" / "nano-todo"
KEY = b"b" * 32

BRIEF = (
    "## 1. Цель (JTBD)\n\nХранить задачи.\n"
    "## 2. Out-of-Scope\n\nНет синхронизации.\n"
    "## 3. Требования\n\nОдна задача — одна строка.\n"
    "## 4. Профиль\n\nОдин пользователь.\n"
)
GLOSSARY = "## Термины\n\nЗадача — единица работы.\n"


def _cli(*args: str, runs_root: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    proc_env = dict(os.environ)
    proc_env["FACTORY_RUNS_ROOT"] = str(runs_root)
    proc_env["FACTORY_ROOT"] = str(runs_root.parent)
    proc_env.update(env)
    return subprocess.run(
        [sys.executable, "-m", "factory.cli", *args],
        cwd=ROOT,
        env=proc_env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )


def _write(run: Path, rel: str, text: str) -> Path:
    path = run / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _advance_to(run: Path, target: str) -> None:
    pipeline = load_pipeline()
    order = {stage["id"]: stage["order"] for stage in pipeline["stages"]}
    state = load_state(run)
    for stage in pipeline["stages"]:
        if stage["order"] < order[target]:
            state["stage_status"][stage["id"]] = "accepted"
            state["gate_status"][stage["gate"]["id"]]["status"] = "approved"
    if order["s_in"] < order[target]:
        state["restore_drill_passed"] = True
    if order["s1_spec"] < order[target]:
        state["human_spec_approved"] = True
    state["stage_status"][target] = "in_progress"
    state["current_stage"] = target
    save_state(run, state)


# --- 1. stage_reset HMAC token subject parity with CLI ---------------------


def test_cli_approval_token_reset_works_with_stage_reset(tmp_path: Path) -> None:
    env = {
        "FACTORY_APPROVAL_KEY": KEY.decode(),
        "FACTORY_CHECKPOINT_DIR": str(tmp_path / "ckpt"),
    }
    assert _cli("init", "--run-id", "demo", "--mode", "nano", runs_root=tmp_path, env=env).returncode == 0
    run_dir = tmp_path / "demo"
    _write(run_dir, "artifacts/interview-brief.md", BRIEF)
    _write(run_dir, "artifacts/GLOSSARY.md", GLOSSARY)
    assert _cli(
        "submit", "--run-id", "demo", "--stage", "s00_intake",
        "--role", "01-smart-interviewer",
        "--artifact", "artifacts/interview-brief.md",
        "--artifact", "artifacts/GLOSSARY.md",
        runs_root=tmp_path, env=env,
    ).returncode == 0
    reject_tok = _cli(
        "approval-token",
        "--run-id", "demo",
        "--gate", "gate_s00",
        "--approver", "human:reviewer",
        "--action", "reject",
        runs_root=tmp_path,
        env=env,
    )
    assert reject_tok.returncode == 0, reject_tok.stderr
    assert _cli(
        "gate", "reject",
        "--run-id", "demo",
        "--gate", "gate_s00",
        "--approver", "human:reviewer",
        "--evidence", "needs rework",
        "--approval-token", reject_tok.stdout.strip(),
        runs_root=tmp_path,
        env=env,
    ).returncode == 0

    reset_tok = _cli(
        "approval-token",
        "--run-id", "demo",
        "--stage", "s00_intake",
        "--approver", "human:reviewer",
        "--action", "reset",
        runs_root=tmp_path,
        env=env,
    )
    assert reset_tok.returncode == 0, reset_tok.stderr
    reset_res = _cli(
        "stage", "reset",
        "--run-id", "demo",
        "--stage", "s00_intake",
        "--approver", "human:reviewer",
        "--reason", "retry intake",
        "--approval-token", reset_tok.stdout.strip(),
        runs_root=tmp_path,
        env=env,
    )
    assert reset_res.returncode == 0, reset_res.stderr


def test_stage_reset_rejects_gate_id_subject_token(nano_run, monkeypatch, tmp_path: Path) -> None:
    run, _, _ = nano_run
    monkeypatch.setenv("FACTORY_APPROVAL_KEY", KEY.decode())
    monkeypatch.setenv("FACTORY_CHECKPOINT_DIR", str(tmp_path / "ckpt"))
    _write(run, "artifacts/interview-brief.md", BRIEF)
    _write(run, "artifacts/GLOSSARY.md", GLOSSARY)
    submit_work(
        "run-01", stage_id="s00_intake", role="01-smart-interviewer",
        artifacts=["artifacts/interview-brief.md", "artifacts/GLOSSARY.md"],
        root=run.parent,
    )
    reject_tok = make_approval_token(
        key=KEY, run_id="run-01", subject="gate_s00", approver="human:alice", action="reject"
    )
    gate_reject(
        "run-01", gate_id="gate_s00", approver="human:alice",
        evidence=["reject"], root=run.parent, approval_token=reject_tok,
    )
    wrong_tok = make_approval_token(
        key=KEY, run_id="run-01", subject="gate_s00", approver="human:alice", action="reset"
    )
    with pytest.raises(RunError, match="does not match"):
        stage_reset(
            "run-01", stage_id="s00_intake", approver="human:alice",
            reason="retry", root=run.parent, approval_token=wrong_tok,
        )


# --- 2. Multi-approver partial approval cleared on producer re-submit ------


def test_resubmit_clears_partial_approvals_on_multi_approver_gate(
    nano_run, monkeypatch, tmp_path: Path
) -> None:
    run, _, _ = nano_run
    monkeypatch.setenv("FACTORY_APPROVAL_KEY", KEY.decode())
    monkeypatch.setenv("FACTORY_CHECKPOINT_DIR", str(tmp_path / "ckpt"))

    _write(run, "artifacts/interview-brief.md", BRIEF)
    _write(run, "artifacts/GLOSSARY.md", GLOSSARY)
    submit_work(
        "run-01", stage_id="s00_intake", role="01-smart-interviewer",
        artifacts=["artifacts/interview-brief.md", "artifacts/GLOSSARY.md"],
        root=run.parent,
    )
    state = load_state(run)
    state["gate_status"]["gate_s00"]["required_approvals"] = 2
    save_state(run, state)

    alice_tok = make_approval_token(
        key=KEY, run_id="run-01", subject="gate_s00", approver="human:alice", action="approve"
    )
    first = gate_approve(
        "run-01", gate_id="gate_s00", approver="human:alice",
        evidence=["alice ok"], root=run.parent, approval_token=alice_tok,
    )
    assert first["verdict"]["status"] == "PARTIAL"
    assert len(load_state(run)["gate_status"]["gate_s00"]["approvals"]) == 1

    # Producer modifies brief and re-submits while gate is still open.
    _write(run, "artifacts/interview-brief.md", BRIEF + "\nСкрытая правка.\n")
    submit_work(
        "run-01", stage_id="s00_intake", role="01-smart-interviewer",
        artifacts=["artifacts/interview-brief.md"],
        root=run.parent,
    )
    assert load_state(run)["gate_status"]["gate_s00"]["approvals"] == []

    # Bob's approval must be PARTIAL (1/2), not PASS (2/2).
    bob_tok = make_approval_token(
        key=KEY, run_id="run-01", subject="gate_s00", approver="human:bob", action="approve"
    )
    second = gate_approve(
        "run-01", gate_id="gate_s00", approver="human:bob",
        evidence=["bob ok"], root=run.parent, approval_token=bob_tok,
    )
    assert second["verdict"]["status"] == "PARTIAL"
    assert load_state(run)["stage_status"]["s00_intake"] == "review"


# --- 3. s5_acceptance host-replay + _verdict_is_fresh root_paths -----------


def test_s5_acceptance_requests_executable_host_replay(nano_run, monkeypatch) -> None:
    run, _, _ = nano_run
    _advance_to(run, "s5_acceptance")
    _write(run, "artifacts/spec.md", "## 1. Требования\nREQ-001 add\n## 2. Приёмка\nA-1\n")
    _write(run, "product/src/todo.py", "def add(): return 1\n")
    _write(run, "product/tests/test_todo.py", "def test_ok(): assert True\n")
    _write(
        run, "artifacts/test-report.md",
        "## 1. Прогоны\nOK\n## 2. Покрытие REQ\nREQ-001\n## 3. Flaky\n0\n",
    )
    _write(
        run, "artifacts/acceptance.md",
        "## 1. Матрица приёмки\n| REQ | Критерий | Статус |\n|---|---|---|\n"
        "| REQ-001 | ok | PASS |\n\n## 2. Дефекты\nНет.\n",
    )
    submit_work(
        "run-01", stage_id="s5_acceptance", role="12-fullstack-developer",
        artifacts=["artifacts/test-report.md", "artifacts/acceptance.md"],
        root=run.parent,
    )
    write_stage_verification(run, "s5_acceptance")
    submit_work(
        "run-01", stage_id="s5_acceptance", role="02-independent-verifier",
        artifacts=["artifacts/verification/s5_acceptance/verification.md"],
        root=run.parent,
    )

    seen_flags: list[bool] = []
    from factory import host_verify

    class _StubReplay:
        errors: list[str] = []
        evidence: list[str] = ["stub replay"]

    def _spy(report_path, run_dir, *, require_executable=True, registry=None):
        seen_flags.append(require_executable)
        return _StubReplay()

    monkeypatch.setattr(host_verify, "replay_report", _spy)
    gate_approve(
        "run-01", gate_id="gate_s5", approver="02-independent-verifier",
        evidence=["s5 ok"], root=run.parent,
    )
    assert seen_flags == [True]


def test_verdict_is_fresh_resolves_root_artifacts_against_project_root(
    nano_run, tmp_path: Path, monkeypatch
) -> None:
    run, _, _ = nano_run
    project = tmp_path / "proj"
    project.mkdir()
    monkeypatch.setenv("FACTORY_ROOT", str(project))
    _advance_to(run, "s15_quarantine")
    lock_v1 = json.dumps({"schema_version": "1.0.0", "skills": []})
    (project / "skills-lock.json").write_text(lock_v1, encoding="utf-8")
    _write(
        run, "artifacts/security-review-skills.md",
        "## 1. Сканирование\nOK\n## 2. Вердикты\nSAFE\n## 3. Лок\n0\n",
    )
    submit_work(
        "run-01", stage_id="s15_quarantine", role="00-orchestrator",
        artifacts=["artifacts/security-review-skills.md", "skills-lock.json"],
        root=run.parent,
    )
    report = write_stage_verification(run, "s15_quarantine")
    submit_work(
        "run-01", stage_id="s15_quarantine", role="02-independent-verifier",
        artifacts=["artifacts/verification/s15_quarantine/verification.md"],
        root=run.parent,
    )
    gate_approve(
        "run-01", gate_id="gate_s15", approver="02-independent-verifier",
        evidence=["s15 ok"], root=run.parent,
    )
    # Plant a decoy copy with the old bytes inside run_dir, then mutate the real project_root file.
    (run / "skills-lock.json").write_text(lock_v1, encoding="utf-8")
    (project / "skills-lock.json").write_text(lock_v1 + "\n", encoding="utf-8")
    assert _verdict_is_fresh(run, stage_id="s15_quarantine", task_id=None, report_path=report) is False


# --- 4. artifact_rerecord blocks verification reports & invalid content ----


def test_artifact_rerecord_refuses_verification_reports(tmp_path: Path, monkeypatch) -> None:
    target = tmp_path / "nano-todo"
    shutil.copytree(EXAMPLE, target)
    monkeypatch.setenv("FACTORY_ROOT", str(target))
    report = target / "artifacts/verification/s2_architecture/verification.md"
    report.write_text(report.read_text(encoding="utf-8") + "\n<!-- edit -->\n", encoding="utf-8")
    with pytest.raises(JournalError, match="verification report"):
        artifact_rerecord(
            "nano-todo",
            path="artifacts/verification/s2_architecture/verification.md",
            role="02-independent-verifier",
            reason="trying to edit witness",
            evidence=["e"],
            root=tmp_path,
        )


def test_artifact_rerecord_refuses_invalid_markdown_and_json(tmp_path: Path, monkeypatch) -> None:
    target = tmp_path / "nano-todo"
    shutil.copytree(EXAMPLE, target)
    monkeypatch.setenv("FACTORY_ROOT", str(target))
    monkeypatch.setenv("FACTORY_APPROVAL_KEY", KEY.decode())
    monkeypatch.setenv("FACTORY_CHECKPOINT_DIR", str(tmp_path / "ckpt"))

    def _token() -> str:
        return make_approval_token(
            key=KEY, run_id="nano-todo", subject="gate_s1",
            approver="human:reviewer", action="artifact-rerecord",
        )

    (target / "artifacts/spec.md").write_text("# Broken\nNo required sections\n", encoding="utf-8")
    with pytest.raises(VerificationError, match="cannot re-record invalid artifact"):
        artifact_rerecord(
            "nano-todo",
            path="artifacts/spec.md",
            role="01-smart-interviewer",
            reason="broke spec",
            evidence=["e"],
            root=tmp_path,
            approver="human:reviewer",
            approval_token=_token(),
        )

    (target / "artifacts/traceability.json").write_text("{not valid json", encoding="utf-8")
    with pytest.raises(VerificationError, match="cannot re-record invalid artifact"):
        artifact_rerecord(
            "nano-todo",
            path="artifacts/traceability.json",
            role="01-smart-interviewer",
            reason="broke json",
            evidence=["e"],
            root=tmp_path,
            approver="human:reviewer",
            approval_token=_token(),
        )


# --- 5. Policy failure before VERIFY + _normalize_gate + <br> split --------


def test_failed_gate_policy_writes_no_verify_event(nano_run, tmp_path: Path, monkeypatch) -> None:
    run, _, _ = nano_run
    _advance_to(run, "s15_quarantine")
    monkeypatch.setenv("FACTORY_ROOT", str(tmp_path))
    (tmp_path / "skills-lock.json").write_text(
        json.dumps({"schema_version": "1.0.0", "skills": []}), encoding="utf-8"
    )
    _write(
        run, "artifacts/security-review-skills.md",
        "## 1. Сканирование\nOK\n## 2. Вердикты\nSAFE\n## 3. Лок\n0\n",
    )
    submit_work(
        "run-01", stage_id="s15_quarantine", role="00-orchestrator",
        artifacts=["artifacts/security-review-skills.md", "skills-lock.json"],
        root=run.parent,
    )
    write_stage_verification(run, "s15_quarantine")
    submit_work(
        "run-01", stage_id="s15_quarantine", role="02-independent-verifier",
        artifacts=["artifacts/verification/s15_quarantine/verification.md"],
        root=run.parent,
    )

    policy_file = tmp_path / "policies.yaml"
    policy_file.write_text(
        yaml.safe_dump(
            {
                "schema_version": "1.0",
                "policies": {
                    "gate_s15": [
                        {
                            "id": "missing_heading",
                            "type": "required_sections",
                            "artifact": "security_review_skills",
                            "sections": ["## Missing Required Heading"],
                            "required": True,
                        }
                    ]
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("FACTORY_POLICIES_FILE", str(policy_file))

    with pytest.raises(VerificationError, match="gate policies failed"):
        gate_approve(
            "run-01", gate_id="gate_s15", approver="02-independent-verifier",
            evidence=["attempt"], root=run.parent,
        )

    verify_events = [
        ev for ev in read_events(run / "blackbox.jsonl") if ev.get("event_type") == "VERIFY"
    ]
    assert verify_events == [], "failed required policy must not leave an orphaned VERIFY PASS"


def test_normalize_gate_preserves_webhook_and_ttl() -> None:
    gate = _normalize_gate(
        {
            "id": "gate_s7",
            "approver": "human",
            "blocking": True,
            "evidence": ["ok"],
            "external_webhook": "https://example.invalid/hook",
            "approval_ttl_seconds": 3600,
        }
    )
    assert gate["external_webhook"] == "https://example.invalid/hook"
    assert gate["approval_ttl_seconds"] == 3600


def test_validate_plan_handles_html_br_in_allowed_files(nano_run) -> None:
    run, _, _ = nano_run
    _write(run, "artifacts/spec.md", "## 1. Требования\nREQ-001 add\n## 2. Приёмка\nA-1\n")
    _write(
        run,
        "artifacts/plan.md",
        "## 1. Задачи\n"
        "| `task_id` | Роль | `REQ` | `depends_on` | `Allowed Files` | Проверка |\n"
        "| :--- | :--- | :--- | :--- | :--- | :--- |\n"
        "| `TASK-001` | `12-fullstack-developer` | `REQ-001` | `-` | "
        "`product/src/a.py`<br/>`product/tests/test_a.py` | `pytest` |\n"
        "## 2. Покрытие REQ\nREQ-001 -> TASK-001\n",
    )
    _write(
        run,
        "artifacts/traceability.json",
        json.dumps(
            {
                "schema_version": "1.0.0",
                "requirements": {
                    "REQ-001": {
                        "spec": "artifacts/spec.md#REQ-001",
                        "tasks": ["TASK-001"],
                        "tests": ["product/tests/test_a.py::test_ok"],
                        "acceptance": "A-1",
                    }
                },
            }
        ),
    )
    assert validate_plan(run) == []


# --- 6. Additional hardening: JTI store, all-stage integrity, plugin roles --


def test_jti_store_prunes_expired_and_refuses_symlink(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("FACTORY_CHECKPOINT_DIR", str(tmp_path))
    from factory.engine import gates as gates_mod

    store = gates_mod._jti_store_path()
    store.parent.mkdir(parents=True, exist_ok=True)
    store.write_text(
        json.dumps({"spent_jtis": ["expired-jti"], "expires_at": {"expired-jti": 1}}),
        encoding="utf-8",
    )
    assert not gates_mod._is_jti_spent("expired-jti")

    target = tmp_path / "target.json"
    target.write_text(json.dumps({"spent_jtis": []}), encoding="utf-8")
    store.unlink()
    store.symlink_to(target)
    with pytest.raises(RunError, match="symlink"):
        gates_mod._is_jti_spent("anything")


def test_verify_run_checks_previously_accepted_stages_for_tampering(
    tmp_path: Path, monkeypatch
) -> None:
    from factory.verify import verify_run

    target = tmp_path / "nano-todo"
    shutil.copytree(EXAMPLE, target)
    monkeypatch.setenv("FACTORY_ROOT", str(target))
    brief = target / "artifacts" / "interview-brief.md"
    brief.write_text(brief.read_text(encoding="utf-8") + "\nподмена\n", encoding="utf-8")
    errors = verify_run(target, "s9_learn")
    assert any(
        "tampered after submission/approval" in error and "interview-brief.md" in error
        for error in errors
    )


def test_validate_pipeline_accepts_plugin_role_cards(tmp_path: Path, monkeypatch) -> None:
    from factory.pipeline import validate_pipeline

    plugins = tmp_path / "plugins"
    plugin = plugins / "helper"
    (plugin / "roles").mkdir(parents=True)
    (plugin / "plugin.yaml").write_text(
        yaml.safe_dump(
            {
                "name": "helper",
                "version": "1.0.0",
                "roles": [{"id": "90-helper", "card": "roles/90-helper.md"}],
                "stages": {"s4_build": ["90-helper"]},
            }
        ),
        encoding="utf-8",
    )
    (plugin / "roles" / "90-helper.md").write_text('---\nrole_id: "90-helper"\ntitle: "Helper"\ndefault_model_tier: "tier-3-frontier"\nreasoning_effort: "high"\nactive_stages: ["s4_build"]\nwrite_scopes: ["own_artifacts"]\nveto_type: "advisory"\nveto_scope: "s4_build"\nblackbox_logging: "required"\n---\n\n# Helper\n\n## 1. Назначение\nПомогает команде разработки.\n\n## 2. Входы\nЗадачи и спецификация продукта.\n\n## 3. Процедура\nПроверяет и уточняет результат работы.\n\n## 4. Выходы\nОтчёт и рекомендации команде.\n\n## 5. Критерии готовности\nВсе проверки успешно завершены.\n\n## 6. Право вето\nСоветующее вето без блокировки.\n\n## 7. Запреты\nНе менять чужие артефакты.\n\n## 8. Эскалация\nСообщить лидеру команды.\n', encoding="utf-8")
    monkeypatch.setenv("FACTORY_PLUGINS_DIR", str(plugins))
    assert validate_pipeline(load_pipeline()) == []


def test_resolve_path_rejects_escape(tmp_path: Path) -> None:
    from factory.pipeline import resolve_path

    with pytest.raises(RunError, match="outside"):
        resolve_path(tmp_path, {"path": "../outside.txt"})
