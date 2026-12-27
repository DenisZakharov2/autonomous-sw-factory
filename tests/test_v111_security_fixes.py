"""Regression tests for v1.1.1 code review security fixes (Batch A)."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from factory.engine import gate_reject, init_run, submit_work
from factory.engine.gates import make_approval_token
from factory.errors import RunError
from factory.quarantine import ESCALATE_HUMAN, quarantine_skill
from factory.ui.data import _read_artifact


def test_bare_human_approver_requires_hmac_token(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FACTORY_APPROVAL_KEY", raising=False)
    init_run("run-sec-1", mode="nano", idea="Security check", root=tmp_path)
    with pytest.raises(RunError, match="FACTORY_APPROVAL_KEY"):
        gate_reject(
            "run-sec-1",
            gate_id="gate_s00",
            approver="human",
            evidence=["no token"],
            root=tmp_path,
            approval_token=None,
        )


def test_bare_human_approver_with_valid_token_succeeds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    key = b"t" * 32
    monkeypatch.setenv("FACTORY_APPROVAL_KEY", key.decode("ascii"))
    monkeypatch.setenv("FACTORY_CHECKPOINT_DIR", str(tmp_path / "cp"))
    run_dir, _, _ = init_run("run-sec-2", mode="nano", idea="Security check", root=tmp_path)
    (run_dir / "artifacts").mkdir(parents=True, exist_ok=True)
    (run_dir / "artifacts" / "interview-brief.md").write_text(
        "## 1. Цель (JTBD)\n\nПроверка.\n## 2. Out-of-Scope\n\nНет.\n"
        "## 3. Требования\n\nREQ-001.\n## 4. Профиль\n\nОператор.\n",
        encoding="utf-8",
    )
    (run_dir / "artifacts" / "GLOSSARY.md").write_text(
        "## Термины\n\nТермин — слово.\n", encoding="utf-8"
    )
    submit_work(
        "run-sec-2", stage_id="s00_intake", role="01-smart-interviewer",
        artifacts=["artifacts/interview-brief.md", "artifacts/GLOSSARY.md"],
        root=tmp_path,
    )
    token = make_approval_token(
        key=key,
        run_id="run-sec-2",
        subject="gate_s00",
        approver="human",
        action="reject",
    )
    event = gate_reject(
        "run-sec-2",
        gate_id="gate_s00",
        approver="human",
        evidence=["valid token"],
        root=tmp_path,
        approval_token=token,
    )
    assert event["event_type"] == "GATE_DECISION"
    assert event["role"] == "00-orchestrator"
    assert "(approval: hmac)" in event["action"]


def test_ui_read_artifact_rejects_symlink(tmp_path: Path) -> None:
    run = tmp_path / "run-ui-1"
    (run / "artifacts").mkdir(parents=True)
    secret = tmp_path / "outside.md"
    secret.write_text("TOP SECRET", encoding="utf-8")
    link = run / "artifacts" / "spec.md"
    try:
        link.symlink_to(secret)
    except OSError:
        pytest.skip("symlinks unavailable")
    assert _read_artifact(run, "spec") is None


def test_quarantine_caution_human_approval_requires_token(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    skill = tmp_path / "skill-caution"
    skill.mkdir()
    (skill / "SKILL.md").write_text("---\nname: skill-caution\n---\n# Demo\n", encoding="utf-8")
    lock = tmp_path / "skills-lock.json"

    def fake_runner(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        report = Path(command[command.index("--output") + 1])
        report.write_text(
            json.dumps(
                {
                    "skill": {"name": "skill-caution"},
                    "risk_assessment": {"recommendation": "CAUTION", "severity": "MEDIUM"},
                    "analysis_completeness": {
                        "is_complete": True,
                        "coverage_percent": 100.0,
                        "analyzer_statuses": [],
                    },
                    "metadata": {"skillspector_version": "2.12.0"},
                }
            ),
            encoding="utf-8",
        )
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.delenv("FACTORY_APPROVAL_KEY", raising=False)
    with pytest.raises(RunError, match="FACTORY_APPROVAL_KEY"):
        quarantine_skill(
            skill,
            name="skill-caution",
            pack="local",
            commit="local",
            license="MIT",
            lock_path=lock,
            approved_by="human:alice",
            runner=fake_runner,
        )

    key = b"q" * 32
    monkeypatch.setenv("FACTORY_APPROVAL_KEY", key.decode("ascii"))
    monkeypatch.setenv("FACTORY_CHECKPOINT_DIR", str(tmp_path / "cp"))
    token = make_approval_token(
        key=key,
        run_id="quarantine",
        subject="skill-caution",
        approver="human:alice",
        action="quarantine-approve",
    )
    action, _res, entry = quarantine_skill(
        skill,
        name="skill-caution",
        pack="local",
        commit="local",
        license="MIT",
        lock_path=lock,
        approved_by="human:alice",
        approval_token=token,
        runner=fake_runner,
    )
    assert action == ESCALATE_HUMAN
    assert entry is not None
