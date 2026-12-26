"""Stable `--json` envelope for diagnostic commands."""
from __future__ import annotations

import argparse
import json
import subprocess
from pathlib import Path

from factory.cli import main as cli_main
from factory.cli.commands import doctor as doctor_module
from factory.errors import QuarantineError
from factory.pinning import build_lock, write_lock
from factory.quarantine import AUTO_ALLOW, ESCALATE_HUMAN, ScanResult, quarantine_skill


def _doctor_report(*, errors=None, warnings=None) -> dict:
    return {
        "errors": list(errors or []),
        "warnings": list(warnings or []),
        "roles": 22,
        "templates": 39,
        "schemas": 19,
        "stages": 13,
        "artifacts": 45,
        "modes": ["nano"],
    }


def test_doctor_json_uses_stable_envelope(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(doctor_module, "doctor_report", lambda: _doctor_report())
    monkeypatch.setattr(doctor_module, "project_root", lambda: tmp_path)
    code = doctor_module.cmd_doctor(
        argparse.Namespace(json=True, strict=False, strict_lock=False)
    )
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert set(payload) == {"ok", "errors", "warnings", "details"}
    assert payload["ok"] is True
    assert payload["errors"] == []
    assert payload["warnings"] == []
    assert payload["details"]["roles"] == 22
    assert payload["details"]["strict"] is False


def test_doctor_json_strict_promotes_warnings(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(
        doctor_module, "doctor_report", lambda: _doctor_report(warnings=["drift"])
    )
    monkeypatch.setattr(doctor_module, "project_root", lambda: tmp_path)
    code = doctor_module.cmd_doctor(
        argparse.Namespace(json=True, strict=True, strict_lock=False)
    )
    assert code == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload["errors"] == []
    assert payload["warnings"] == ["drift"]
    assert payload["details"]["strict"] is True


def _skill_and_lock(tmp_path: Path) -> tuple[Path, Path]:
    skill = tmp_path / "skill"
    skill.mkdir()
    (skill / "SKILL.md").write_text("---\nname: demo\n---\n# Demo\n", encoding="utf-8")

    def runner(command, **kwargs):  # noqa: ARG001
        output = Path(command[command.index("--output") + 1])
        report = {
            "skill": {"name": "demo"},
            "risk_assessment": {"recommendation": "SAFE", "severity": "LOW"},
            "analysis_completeness": {
                "is_complete": True,
                "coverage_percent": 100.0,
                "analyzer_statuses": [],
            },
            "metadata": {"skillspector_version": "2.12.0"},
        }
        output.write_text(json.dumps(report), encoding="utf-8")
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    lock = tmp_path / "skills-lock.json"
    quarantine_skill(
        skill, name="demo", pack="local", commit="local", license="MIT",
        lock_path=lock, runner=runner,
    )
    return skill, lock


def test_quarantine_verify_lock_json_envelope(tmp_path, capsys):
    skill, lock = _skill_and_lock(tmp_path)
    code = cli_main([
        "quarantine", "verify-lock", "--lock", str(lock),
        "--skills-root", str(tmp_path), "--json",
    ])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert set(payload) == {"ok", "errors", "warnings", "details"}
    assert payload["ok"] is True
    assert payload["errors"] == []
    assert payload["details"]["command"] == "quarantine verify-lock"

    (skill / "SKILL.md").write_text("changed", encoding="utf-8")
    code = cli_main([
        "quarantine", "verify-lock", "--lock", str(lock),
        "--skills-root", str(tmp_path), "--json",
    ])
    assert code == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert any("sha256 mismatch" in error for error in payload["errors"])


def test_quarantine_scan_json_envelope(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(
        "factory.cli.commands.quarantine.quarantine_skill",
        lambda *args, **kwargs: (  # noqa: ARG005
            AUTO_ALLOW,
            ScanResult(
                recommendation="SAFE", severity="LOW", is_complete=True,
                coverage_percent=100.0
            ),
            {"name": "demo", "sha256": "b" * 64},
        ),
    )
    skill = tmp_path / "skill"
    skill.mkdir()
    code = cli_main([
        "quarantine", "scan", str(skill), "--name", "demo",
        "--lock", str(tmp_path / "lock.json"), "--json",
    ])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["details"]["action"] == AUTO_ALLOW
    assert payload["details"]["lock_entry_written"] is True

    monkeypatch.setattr(
        "factory.cli.commands.quarantine.quarantine_skill",
        lambda *args, **kwargs: (  # noqa: ARG005
            ESCALATE_HUMAN,
            ScanResult(
                recommendation="CAUTION", severity="MEDIUM", is_complete=True,
                coverage_percent=100.0
            ),
            None,
        ),
    )
    code = cli_main([
        "quarantine", "scan", str(skill), "--name", "demo",
        "--lock", str(tmp_path / "lock.json"), "--json",
    ])
    assert code == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload["errors"]
    assert payload["details"]["action"] == ESCALATE_HUMAN
    assert payload["details"]["lock_entry_written"] is False


def test_quarantine_scan_json_reports_errors_as_envelope(tmp_path, monkeypatch, capsys):
    def boom(*args, **kwargs):  # noqa: ARG001
        raise QuarantineError("scanner missing")

    monkeypatch.setattr("factory.cli.commands.quarantine.quarantine_skill", boom)
    skill = tmp_path / "skill"
    skill.mkdir()
    code = cli_main([
        "quarantine", "scan", str(skill), "--json",
    ])
    assert code == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload == {
        "ok": False,
        "errors": ["scanner missing"],
        "warnings": [],
        "details": {
            "command": "quarantine scan",
            "path": str(skill),
            "approved_by": "auto:skillspector",
        },
    }


def test_lock_check_json_envelope(tmp_path, capsys):
    missing = tmp_path / "absent.lock"
    code = cli_main(["lock", "check", "--lock", str(missing), "--json"])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert set(payload) == {"ok", "errors", "warnings", "details"}
    assert payload["ok"] is True
    assert payload["details"]["status"] == "absent"

    lock = tmp_path / "factory.lock"
    write_lock(lock, build_lock())
    code = cli_main(["lock", "check", "--lock", str(lock), "--json"])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["details"]["status"] == "ok"

    bad = tmp_path / "broken.lock"
    bad.write_text("not json", encoding="utf-8")
    code = cli_main(["lock", "check", "--lock", str(bad), "--json"])
    assert code == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload["details"]["status"] == "invalid"
    assert payload["errors"]
