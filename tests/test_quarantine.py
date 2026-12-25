import json
import subprocess
from pathlib import Path

import pytest

from factory.quarantine import (
    AUTO_ALLOW,
    BLOCK_INCOMPLETE,
    BLOCK_RETRY,
    ESCALATE_HUMAN,
    REJECT_AND_PURGE,
    decide,
    hash_skill_dir,
    load_lock,
    parse_report,
    quarantine_skill,
    verify_lock,
)


def report(recommendation="SAFE", severity="LOW", complete=True, coverage=100.0, failed=None):
    statuses = [{"analyzer_id": "x", "status": "failed"}] if failed else []
    return {
        "skill": {"name": "demo"},
        "risk_assessment": {"recommendation": recommendation, "severity": severity},
        "analysis_completeness": {
            "is_complete": complete,
            "coverage_percent": coverage,
            "analyzer_statuses": statuses,
        },
        "metadata": {"skillspector_version": "2.12.0"},
    }


def test_parse_report():
    result = parse_report(report())
    assert result.recommendation == "SAFE"
    assert result.severity == "LOW"
    assert result.is_complete is True
    assert result.coverage_percent == 100.0


def test_decision_matrix():
    assert decide(0, parse_report(report())) == AUTO_ALLOW
    assert decide(0, parse_report(report(complete=False))) == BLOCK_INCOMPLETE
    assert decide(0, parse_report(report(failed=True))) == BLOCK_INCOMPLETE
    assert decide(1, parse_report(report())) == BLOCK_RETRY
    assert decide(0, parse_report(report("DO_NOT_INSTALL", "CRITICAL"))) == REJECT_AND_PURGE
    assert decide(0, parse_report(report("SAFE", "HIGH"))) == REJECT_AND_PURGE
    assert decide(0, parse_report(report("CAUTION", "MEDIUM"))) == ESCALATE_HUMAN
    assert decide(0, parse_report(report(coverage=80.0))) == BLOCK_INCOMPLETE
    assert decide(0, parse_report(report("SAFE", "MEDIUM"))) == REJECT_AND_PURGE


def make_skill(tmp_path: Path) -> Path:
    skill = tmp_path / "skill"
    skill.mkdir()
    (skill / "SKILL.md").write_text("---\nname: demo\n---\n# Demo\n", encoding="utf-8")
    return skill


def fake_runner(payload, exit_code=0):
    def run(command, **kwargs):
        output = Path(command[command.index("--output") + 1])
        output.write_text(json.dumps(payload), encoding="utf-8")
        return subprocess.CompletedProcess(command, exit_code, stdout="", stderr="")
    return run


def test_quarantine_writes_lock_on_safe(tmp_path):
    skill = make_skill(tmp_path)
    lock = tmp_path / "skills-lock.json"
    action, _result, entry = quarantine_skill(
        skill, name="demo", pack="local", commit="local", license="MIT",
        lock_path=lock, approved_by="human:test", runner=fake_runner(report()),
    )
    assert action == AUTO_ALLOW
    assert entry and entry["sha256"] == hash_skill_dir(skill)
    data = load_lock(lock)
    assert data["skills"][0]["name"] == "demo"
    assert verify_lock(lock, tmp_path) == []


def test_incomplete_scan_does_not_write_lock(tmp_path):
    skill = make_skill(tmp_path)
    lock = tmp_path / "skills-lock.json"
    action, _, entry = quarantine_skill(
        skill, name="demo", pack="local", commit="local", license="MIT",
        lock_path=lock, runner=fake_runner(report(complete=False)),
    )
    assert action == BLOCK_INCOMPLETE
    assert entry is None
    assert not lock.exists()


def test_substituted_skill_is_detected(tmp_path):
    skill = make_skill(tmp_path)
    lock = tmp_path / "skills-lock.json"
    quarantine_skill(
        skill, name="demo", pack="local", commit="local", license="MIT",
        lock_path=lock, runner=fake_runner(report()),
    )
    (skill / "SKILL.md").write_text("changed", encoding="utf-8")
    errors = verify_lock(lock, tmp_path)
    assert any("sha256 mismatch" in error for error in errors)


def test_caution_goes_to_human(tmp_path):
    skill = make_skill(tmp_path)
    action, _, entry = quarantine_skill(
        skill, name="demo", pack="local", commit="local", license="MIT",
        lock_path=tmp_path / "lock.json", runner=fake_runner(report("CAUTION", "MEDIUM")),
    )
    assert action == ESCALATE_HUMAN
    assert entry is None


def test_scanner_missing_is_error(tmp_path):
    from factory.errors import QuarantineError
    from factory.quarantine import scan_skill

    skill = make_skill(tmp_path)
    with pytest.raises(QuarantineError):
        scan_skill(skill, scanner="/definitely/not/a/scanner")


def test_default_approver_matches_the_cli_default():
    import inspect

    from factory.cli import build_parser

    cli_default = build_parser().parse_args(["quarantine", "scan", "x"]).approved_by
    function_default = inspect.signature(quarantine_skill).parameters["approved_by"].default
    assert cli_default == function_default == "auto:skillspector"


def test_lock_records_the_scanner_that_was_used(tmp_path):
    skill = make_skill(tmp_path)
    lock = tmp_path / "skills-lock.json"
    action, _result, entry = quarantine_skill(
        skill, name="demo", pack="local", commit="local", license="MIT",
        lock_path=lock, scanner="other-scanner", runner=fake_runner(report()),
    )
    assert action == AUTO_ALLOW
    assert entry["scanner"]["name"] == "other-scanner"
    assert verify_lock(lock, tmp_path) == []


def test_verify_lock_uses_the_given_coverage_threshold(tmp_path):
    skill = make_skill(tmp_path)
    lock = tmp_path / "skills-lock.json"
    action, _result, _entry = quarantine_skill(
        skill, name="demo", pack="local", commit="local", license="MIT",
        lock_path=lock, min_coverage=80.0, runner=fake_runner(report(coverage=90.0)),
    )
    assert action == AUTO_ALLOW
    assert verify_lock(lock, tmp_path)  # default 95.0 rejects 90%
    assert verify_lock(lock, tmp_path, min_coverage=80.0) == []


def test_cli_quarantine_logs_skill_install(tmp_path, monkeypatch):
    from factory import cli as cli_module
    from factory.journal import read_events
    from factory.quarantine import ScanResult

    skill = make_skill(tmp_path)
    result = ScanResult(
        recommendation="SAFE", severity="LOW", is_complete=True, coverage_percent=100.0,
        scanner_version="2.12.0",
    )
    entry = {"name": "demo", "sha256": "b" * 64}
    monkeypatch.setattr(
        "factory.cli.commands.quarantine.quarantine_skill",
        lambda *args, **kwargs: (AUTO_ALLOW, result, entry),  # noqa: ARG005
    )
    assert cli_module.main(["init", "--run-id", "run-01", "--runs-root", str(tmp_path)]) == 0
    code = cli_module.main([
        "quarantine", "scan", str(skill), "--name", "demo",
        "--lock", str(tmp_path / "skills-lock.json"),
        "--run-id", "run-01", "--runs-root", str(tmp_path),
    ])
    assert code == 0
    events = read_events(tmp_path / "run-01" / "blackbox.jsonl")
    installs = [event for event in events if event["event_type"] == "SKILL_INSTALL"]
    assert len(installs) == 1
    assert installs[0]["role"] == "00-orchestrator"
    assert installs[0]["verdict"]["status"] == "DRAFT"
    assert installs[0]["stage"] == "s15_quarantine"
    assert entry["sha256"][:12] in installs[0]["action"]


def test_approved_by_must_name_a_human_or_the_scanner():
    from factory.errors import QuarantineError
    from factory.quarantine import validate_approved_by

    assert validate_approved_by("human:auditor") == "human:auditor"
    assert validate_approved_by("human:maintainer-1") == "human:maintainer-1"
    assert validate_approved_by("auto:skillspector") == "auto:skillspector"
    for bad in ("maintainer", "human:", "auto:other", "HUMAN:x", "", "robot:bender"):
        with pytest.raises(QuarantineError, match="approved_by"):
            validate_approved_by(bad)


def test_bad_approved_by_fails_before_the_scan_runs(tmp_path):
    from factory.errors import QuarantineError

    skill = make_skill(tmp_path)
    calls: list = []

    def runner(command, **kwargs):  # noqa: ARG001
        calls.append(command)
        raise AssertionError("scanner must not run for an invalid approver")

    with pytest.raises(QuarantineError, match="approved_by"):
        quarantine_skill(
            skill, name="demo", pack="local", commit="local", license="MIT",
            lock_path=tmp_path / "skills-lock.json", approved_by="maintainer",
            runner=runner,
        )
    assert calls == []


def test_lock_schema_rejects_a_nonconforming_approved_by(tmp_path):
    from factory.errors import ConfigError

    skill = make_skill(tmp_path)
    lock = tmp_path / "skills-lock.json"
    quarantine_skill(
        skill, name="demo", pack="local", commit="local", license="MIT",
        lock_path=lock, runner=fake_runner(report()),
    )
    data = json.loads(lock.read_text(encoding="utf-8"))
    data["skills"][0]["approved_by"] = "maintainer"
    lock.write_text(json.dumps(data, indent=2), encoding="utf-8")
    with pytest.raises(ConfigError):
        load_lock(lock)
    assert verify_lock(lock, tmp_path)  # surfaced as a verification error, not a crash
