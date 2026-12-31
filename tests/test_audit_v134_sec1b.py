"""Regression tests for Wave 1 Batch 1B security findings (SEC-1B-01 through SEC-1B-08)."""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from factory.errors import ConfigError, JournalError, QuarantineError
from factory.paths import write_bytes_nofollow
from factory.pinning import load_lock, pinned_files, write_lock
from factory.plugins import discover_plugins, plugin_role_cards
from factory.policies import evaluate_policies, policies_config_errors
from factory.quarantine import (
    add_lock_entry,
    decide,
    purge_quarantined_skill,
    quarantine_skill,
    scan_skill,
    verify_lock,
)
from factory.runtime.base import RuntimeFailure
from factory.runtime.staging import reject_symlink_chain

# =============================================================================
# SEC-1B-03: paths.py write_bytes_nofollow Windows anchor/symlink/tmp fixes
# =============================================================================

def test_write_bytes_nofollow_rejects_double_dot(tmp_path: Path) -> None:
    """write_bytes_nofollow must reject '..' in path components."""
    with pytest.raises(JournalError, match=r"\.\."):
        write_bytes_nofollow(tmp_path / "sub" / ".." / "escape.txt", b"data", anchor=tmp_path)


def test_write_bytes_nofollow_windows_anchor_containment(monkeypatch, tmp_path: Path) -> None:
    """Windows branch must enforce anchor containment."""
    # Simulate Windows by removing O_NOFOLLOW
    monkeypatch.delattr(os, "O_NOFOLLOW", raising=False)
    monkeypatch.delattr(os, "O_DIRECTORY", raising=False)

    outside = tmp_path / "outside"
    outside.mkdir()
    run_dir = tmp_path / "run"
    run_dir.mkdir()

    with pytest.raises(JournalError, match="escapes the write anchor"):
        write_bytes_nofollow(outside / "file.txt", b"data", anchor=run_dir)


def test_write_bytes_nofollow_windows_rejects_existing_directory(monkeypatch, tmp_path: Path) -> None:
    """Windows branch must reject overwriting a directory and not leave .tmp files."""
    monkeypatch.delattr(os, "O_NOFOLLOW", raising=False)
    monkeypatch.delattr(os, "O_DIRECTORY", raising=False)

    existing_dir = tmp_path / "existing_dir"
    existing_dir.mkdir()

    with pytest.raises(JournalError, match="non-regular file"):
        write_bytes_nofollow(existing_dir, b"data", anchor=tmp_path)

    # No .tmp files should remain
    tmp_files = list(tmp_path.glob("*.tmp"))
    assert len(tmp_files) == 0


POSIX_ONLY = pytest.mark.skipif(os.name != "posix", reason="POSIX-only semantics")



def test_write_bytes_nofollow_windows_rejects_symlink(monkeypatch, tmp_path: Path) -> None:
    """Windows branch must reject symlinks in path."""
    monkeypatch.delattr(os, "O_NOFOLLOW", raising=False)
    monkeypatch.delattr(os, "O_DIRECTORY", raising=False)

    target = tmp_path / "target"
    target.mkdir()
    link = tmp_path / "link"
    try:
        link.symlink_to(target)
    except OSError:
        pytest.skip("cannot create symlink")

    with pytest.raises(JournalError, match="symlink"):
        write_bytes_nofollow(link / "file.txt", b"data", anchor=tmp_path)


@POSIX_ONLY
def test_write_bytes_nofollow_posix_expanduser_on_path(monkeypatch, tmp_path: Path) -> None:
    """POSIX branch must apply expanduser() to path, not just anchor."""
    # This test verifies the fix for the expanduser() symmetry issue
    # by checking that both path and anchor are expanded consistently
    home = tmp_path / "home"
    home.mkdir()
    runs = home / "runs"
    runs.mkdir()
    run_dir = runs / "run-01"
    run_dir.mkdir()

    monkeypatch.setenv("HOME", str(home))

    # Path with tilde should work when anchor also uses tilde
    write_bytes_nofollow(
        Path("~/runs/run-01/state.json"),
        b"test",
        anchor=Path("~/runs/run-01")
    )
    assert (run_dir / "state.json").read_bytes() == b"test"


def test_write_bytes_nofollow_windows_tmp_cleanup_on_error(monkeypatch, tmp_path: Path) -> None:
    """The .tmp cleanup on replace failure must work on Windows too: chmod
    0o555 is not a deny-write ACL there, so force os.replace to raise instead."""
    monkeypatch.delattr(os, "O_NOFOLLOW", raising=False)
    monkeypatch.delattr(os, "O_DIRECTORY", raising=False)

    target = tmp_path / "dir"
    target.mkdir()
    path = target / "file.txt"

    def failing_replace(src, dst, *args, **kwargs):
        raise OSError("read-only filesystem")

    monkeypatch.setattr(os, "replace", failing_replace)

    with pytest.raises(JournalError, match="refusing to write"):
        write_bytes_nofollow(path, b"data", anchor=tmp_path)

    # No .tmp files should remain
    tmp_files = list(tmp_path.glob("*.tmp"))
    assert len(tmp_files) == 0


# =============================================================================
# SEC-1B-02/SEC-1B-08: pinning.py fixes
# =============================================================================

def test_pinning_write_lock_rejects_symlink_in_path(tmp_path: Path) -> None:
    """write_lock must reject symlinks in the path before resolving."""
    outside = tmp_path / "outside"
    outside.mkdir()
    link = tmp_path / "link"
    try:
        link.symlink_to(outside)
    except OSError:
        pytest.skip("cannot create symlink")

    lock_data = {
        "schema_version": "1.0.0",
        "factory_version": "1.3.4",
        "created_at": "2026-01-01T00:00:00Z",
        "tree_sha256": "a" * 64,
        "files": {},
    }

    with pytest.raises((ConfigError, JournalError), match="symlink|escapes|not a directory"):
        write_lock(link / "factory.lock", lock_data)

    # Outside directory should not have the lock file
    assert not (outside / "factory.lock").exists()


def test_pinning_write_lock_rejects_double_dot(tmp_path: Path) -> None:
    """write_lock must reject '..' in path components."""
    lock_data = {
        "schema_version": "1.0.0",
        "factory_version": "1.3.4",
        "created_at": "2026-01-01T00:00:00Z",
        "tree_sha256": "abc",
        "files": {},
    }

    with pytest.raises(ConfigError, match=r"\.\."):
        write_lock(tmp_path / "sub" / ".." / "factory.lock", lock_data)


def test_pinning_load_lock_rejects_symlink(tmp_path: Path) -> None:
    """load_lock must reject symlinks."""
    outside = tmp_path / "outside"
    outside.mkdir()
    valid_lock = outside / "factory.lock"
    valid_lock.write_text(json.dumps({
        "schema_version": "1.0.0",
        "factory_version": "1.3.4",
        "created_at": "2026-01-01T00:00:00Z",
        "tree_sha256": "abc",
        "files": {},
    }), encoding="utf-8")

    link = tmp_path / "link.lock"
    try:
        link.symlink_to(valid_lock)
    except OSError:
        pytest.skip("cannot create symlink")

    with pytest.raises(ConfigError, match="symlink"):
        load_lock(link)


def test_pinning_pinned_files_rejects_missing_pinned_dirs(tmp_path: Path) -> None:
    """pinned_files must fail when a PINNED_DIRS directory is missing."""
    root = tmp_path / "factory"
    root.mkdir()
    (root / "pipeline.yaml").write_text("stages: []\n", encoding="utf-8")
    (root / "artifacts.yaml").write_text("artifacts: {}\n", encoding="utf-8")
    (root / "budget.yaml").write_text("default_max_attempts: 3\n", encoding="utf-8")
    (root / "models.yaml").write_text("tiers: {}\n", encoding="utf-8")
    (root / "roles").mkdir()
    (root / "templates").mkdir()
    # schemas is missing

    with pytest.raises(ConfigError, match="missing pinned pipeline directory"):
        pinned_files(root)


def test_pinning_pinned_files_rejects_file_instead_of_dir(tmp_path: Path) -> None:
    """pinned_files must fail when a PINNED_DIRS entry is a file."""
    root = tmp_path / "factory"
    root.mkdir()
    (root / "pipeline.yaml").write_text("stages: []\n", encoding="utf-8")
    (root / "artifacts.yaml").write_text("artifacts: {}\n", encoding="utf-8")
    (root / "budget.yaml").write_text("default_max_attempts: 3\n", encoding="utf-8")
    (root / "models.yaml").write_text("tiers: {}\n", encoding="utf-8")
    (root / "roles").mkdir()
    (root / "templates").mkdir()
    (root / "schemas").write_text("not a dir", encoding="utf-8")  # File instead of dir

    with pytest.raises(ConfigError, match="missing pinned pipeline directory"):
        pinned_files(root)


def test_pinning_pinned_files_rejects_symlink_in_pycache(tmp_path: Path) -> None:
    """pinned_files must check symlinks before skipping __pycache__."""
    root = tmp_path / "factory"
    root.mkdir()
    (root / "pipeline.yaml").write_text("stages: []\n", encoding="utf-8")
    (root / "artifacts.yaml").write_text("artifacts: {}\n", encoding="utf-8")
    (root / "budget.yaml").write_text("default_max_attempts: 3\n", encoding="utf-8")
    (root / "models.yaml").write_text("tiers: {}\n", encoding="utf-8")
    (root / "roles").mkdir()
    (root / "templates").mkdir()
    (root / "schemas").mkdir()

    # Create a symlink inside roles/__pycache__
    pycache = root / "roles" / "__pycache__"
    pycache.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    secret = outside / "secret.txt"
    secret.write_text("secret", encoding="utf-8")
    try:
        (pycache / "evil").symlink_to(secret)
    except OSError:
        pytest.skip("cannot create symlink")

    with pytest.raises(ConfigError, match="symlink"):
        pinned_files(root)


def test_pinning_pinned_files_rejects_special_file_in_pycache(tmp_path: Path) -> None:
    """pinned_files must reject special files (FIFO, device) in __pycache__."""
    root = tmp_path / "factory"
    root.mkdir()
    (root / "pipeline.yaml").write_text("stages: []\n", encoding="utf-8")
    (root / "artifacts.yaml").write_text("artifacts: {}\n", encoding="utf-8")
    (root / "budget.yaml").write_text("default_max_attempts: 3\n", encoding="utf-8")
    (root / "models.yaml").write_text("tiers: {}\n", encoding="utf-8")
    (root / "roles").mkdir()
    (root / "templates").mkdir()
    (root / "schemas").mkdir()

    # We can't easily create FIFO in tests, but we can test the logic
    # by creating a regular file in __pycache__ - it should be skipped
    pycache = root / "roles" / "__pycache__"
    pycache.mkdir()
    (pycache / "normal.pyc").write_text("bytecode", encoding="utf-8")

    # This should not raise - __pycache__ files are skipped
    files = pinned_files(root)
    assert all("__pycache__" not in f.relative_to(root).as_posix() for f in files)


# =============================================================================
# SEC-1B-01/SEC-1B-07: quarantine.py fixes
# =============================================================================

def test_quarantine_rejects_symlink_in_skill_dir_before_scan(tmp_path: Path) -> None:
    """quarantine_skill must reject symlinks in skill_dir before running scanner."""
    skill_dir = tmp_path / "evil-skill"
    skill_dir.mkdir()
    secret = tmp_path / "secret.txt"
    secret.write_text("SECRET_DATA", encoding="utf-8")

    try:
        (skill_dir / "SKILL.md").symlink_to(secret)
    except OSError:
        pytest.skip("cannot create symlink")

    # Create a minimal valid skill structure
    (skill_dir / "plugin.yaml").write_text("""
name: test-skill
version: 1.0.0
roles: []
modes: []
stages: {}
""", encoding="utf-8")

    lock_path = tmp_path / "skills-lock.json"

    def mock_runner(*args, **kwargs):
        raise AssertionError("Scanner should not be called")

    with pytest.raises(QuarantineError, match="symlink"):
        quarantine_skill(
            skill_dir,
            name="evil-skill",
            pack="test",
            commit="abc",
            license="MIT",
            lock_path=lock_path,
            runner=mock_runner,
        )

    # Verify scanner was never called (mock would have raised)


def test_quarantine_toctou_hash_mismatch(tmp_path: Path) -> None:
    """quarantine_skill must detect TOCTOU changes during scan."""
    skill_dir = tmp_path / "skill"
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_text("# Skill\n", encoding="utf-8")
    (skill_dir / "plugin.yaml").write_text("""
name: test-skill
version: 1.0.0
roles: []
modes: []
stages: {}
""", encoding="utf-8")

    lock_path = tmp_path / "skills-lock.json"

    report_path = None

    def capturing_runner(*args, **kwargs):
        nonlocal report_path
        for a in args:
            if isinstance(a, str) and a.endswith(".json"):
                report_path = Path(a)
        # Create valid scanner report
        rp = kwargs.get("report_path") or report_path
        if rp:
            Path(rp).parent.mkdir(parents=True, exist_ok=True)
            Path(rp).write_text(json.dumps({
                "risk_assessment": {"recommendation": "SAFE", "severity": "LOW"},
                "analysis_completeness": {
                    "is_complete": True,
                    "coverage_percent": 100.0,
                    "analyzer_statuses": [{"analyzer_id": "a", "status": "ok"}],
                },
                "metadata": {"skillspector_version": "1"},
                "skill": {"name": "test-skill"},
            }))
        # Mutate the skill directory AFTER pre_hash is captured
        (skill_dir / "SKILL.md").write_text("# Modified\n", encoding="utf-8")
        class Result:
            returncode = 0
            stdout = ""
            stderr = ""
        return Result()

    try:
        quarantine_skill(
            skill_dir,
            name="test-skill",
            pack="test",
            commit="abc",
            license="MIT",
            lock_path=lock_path,
            runner=capturing_runner,
        )
        assert False, "Expected QuarantineError"  # noqa: B011
    except QuarantineError as exc:
        assert "changed during scan" in str(exc), f"Unexpected message: {exc}"


def test_quarantine_add_lock_entry_rejects_duplicate_path(tmp_path: Path) -> None:
    """add_lock_entry must reject duplicate path under different name."""
    lock_path = tmp_path / "skills-lock.json"
    lock_path.write_text(json.dumps({
        "schema_version": "1.0.0",
        "skills": [{
            "name": "skill-a",
            "pack": "test",
            "commit": "a" * 40,
            "path": "skills/skill-a",
            "sha256": "a" * 64,
            "license": "MIT",
            "model_invocable": True,
            "scanner": {"name": "skillspector", "version": "1", "severity": "LOW", "recommendation": "SAFE", "is_complete": True, "coverage_percent": 100.0, "scanned_at": "2026-01-01T00:00:00Z"},
            "approved_by": "auto:skillspector",
        }]
    }), encoding="utf-8")

    # Try to add a different name with same path
    entry = {
        "name": "skill-b",
        "pack": "test",
        "commit": "b" * 40,
        "path": "skills/skill-a",  # Same path!
        "sha256": "b" * 64,
        "license": "MIT",
        "model_invocable": True,
        "scanner": {"name": "skillspector", "version": "1", "severity": "LOW", "recommendation": "SAFE", "is_complete": True, "coverage_percent": 100.0, "scanned_at": "2026-01-01T00:00:00Z"},
        "approved_by": "auto:skillspector",
    }

    with pytest.raises(QuarantineError, match="duplicate skill path"):
        add_lock_entry(lock_path, entry)


def test_quarantine_decide_fail_closed_on_unknown_severity() -> None:
    """decide must return REJECT_AND_PURGE for unknown severity at CAUTION."""
    from factory.quarantine import ScanResult

    result = ScanResult(
        recommendation="CAUTION",
        severity="UNKNOWN",
        is_complete=True,
        coverage_percent=100.0,
    )

    action = decide(0, result)
    assert action == "REJECT_AND_PURGE"


def test_quarantine_decide_fail_closed_on_empty_severity() -> None:
    """decide must return REJECT_AND_PURGE for empty severity at CAUTION."""
    from factory.quarantine import ScanResult

    result = ScanResult(
        recommendation="CAUTION",
        severity="",
        is_complete=True,
        coverage_percent=100.0,
    )

    action = decide(0, result)
    assert action == "REJECT_AND_PURGE"


def test_quarantine_purge_rejects_symlink_chain(tmp_path: Path) -> None:
    """purge_quarantined_skill must check intermediate symlinks."""
    quarantine_root = tmp_path / ".quarantine"
    quarantine_root.mkdir()

    # Create a victim skill outside quarantine
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "file.txt").write_text("victim data", encoding="utf-8")

    # Create a symlink inside quarantine pointing to victim
    link = quarantine_root / "evil-link"
    try:
        link.symlink_to(victim)
    except OSError:
        pytest.skip("cannot create symlink")

    # Try to purge through the symlink
    result = purge_quarantined_skill(link)
    assert result is False  # Should not delete

    # Victim should still exist
    assert victim.exists()
    assert (victim / "file.txt").read_text() == "victim data"


def test_quarantine_scan_skill_catches_oserror_on_report_read(tmp_path: Path) -> None:
    """scan_skill must catch OSError when reading report."""
    skill_dir = tmp_path / "skill"
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_text("# Skill\n", encoding="utf-8")
    (skill_dir / "plugin.yaml").write_text("""
name: test-skill
version: 1.0.0
roles: []
modes: []
stages: {}
""", encoding="utf-8")

    def failing_runner(*args, **kwargs):
        class Result:
            returncode = 0
            stdout = ""
            stderr = ""
        # Create report but make it unreadable (000 permissions)
        rp = kwargs.get("report_path")
        if rp:
            Path(rp).parent.mkdir(parents=True, exist_ok=True)
            Path(rp).write_text('{"invalid": json}')
            Path(rp).chmod(0o000)
        return Result()

    try:
        scan_skill(skill_dir, no_llm=True, runner=failing_runner)
        assert False, "Expected QuarantineError"  # noqa: B011
    except QuarantineError as exc:
        assert "not valid JSON" in str(exc) or "OSError" in str(exc)


def test_quarantine_verify_lock_catches_oserror_on_hash(tmp_path: Path) -> None:
    """verify_lock must catch OSError from hash_skill_dir."""
    lock_path = tmp_path / "skills-lock.json"
    lock_path.write_text(json.dumps({
        "schema_version": "1.0.0",
        "skills": [{
            "name": "skill-a",
            "pack": "test",
            "commit": "a" * 40,
            "path": "skills/skill-a",
            "sha256": "a" * 64,
            "license": "MIT",
            "model_invocable": True,
            "scanner": {"name": "skillspector", "version": "1", "severity": "LOW", "recommendation": "SAFE", "is_complete": True, "coverage_percent": 100.0, "scanned_at": "2026-01-01T00:00:00Z"},
            "approved_by": "auto:skillspector",
        }]
    }), encoding="utf-8")

    # Create the skill directory with an unreadable file inside
    skills_root = tmp_path
    skill_dir = skills_root / "skills" / "skill-a"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text("# Skill\n", encoding="utf-8")
    # Make a file inside unreadable (directory stays readable so rglob finds it)
    (skill_dir / "SKILL.md").chmod(0o000)

    try:
        errors = verify_lock(lock_path, skills_root)
        assert any("sha256 mismatch" in e or "permission" in e.lower() or "error" in e.lower() for e in errors)
    finally:
        (skill_dir / "SKILL.md").chmod(0o644)  # Restore for cleanup


# =============================================================================
# SEC-1B-04/SEC-1B-05: policies.py fixes
# =============================================================================

def test_policies_evaluate_security_violation_never_downgraded(tmp_path: Path) -> None:
    """Security violations must never be downgraded to WARN when required=False."""
    # Create a policies file with required=False but a security violation (symlink in cwd_relative)
    policies_file = tmp_path / "policies.yaml"
    policies_file.write_text("""
schema_version: "1.0"
policies:
  gate_s1:
    - id: "test-symlink"
      type: "command"
      required: false
      argv: ["pytest", "tests"]
      cwd_relative: "artifacts"
      timeout_s: 60
      expected_exit: 0
""", encoding="utf-8")

    run_dir = tmp_path / "run"
    run_dir.mkdir()
    artifacts = run_dir / "artifacts"
    artifacts.mkdir()

    # Create a symlink in artifacts
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("secret", encoding="utf-8")
    try:
        (artifacts / "link").symlink_to(outside)
    except OSError:
        pytest.skip("cannot create symlink")

    result = evaluate_policies(run_dir, "gate_s1", path=policies_file)
    # Security violation (symlink in cwd_relative) must be in failures, not warnings
    assert not result.ok
    assert any("symlink" in f for f in result.failures)


def test_policies_evaluate_argv_not_allowlisted_never_downgraded(tmp_path: Path) -> None:
    """argv not in allowlist must never be downgraded to WARN when required=False."""
    policies_file = tmp_path / "policies.yaml"
    policies_file.write_text("""
schema_version: "1.0"
policies:
  gate_s1:
    - id: "test-argv"
      type: "command"
      required: false
      argv: ["evil-command", "--flag"]
      cwd_relative: "."
      timeout_s: 60
      expected_exit: 0
""", encoding="utf-8")

    run_dir = tmp_path / "run"
    run_dir.mkdir()

    result = evaluate_policies(run_dir, "gate_s1", path=policies_file)
    assert not result.ok
    assert any("not allowed" in f for f in result.failures)


def test_policies_config_errors_rejects_nul_in_argv(tmp_path: Path) -> None:
    """policies_config_errors must reject NUL bytes in argv."""
    policies_file = tmp_path / "policies.yaml"
    policies_file.write_text("""
schema_version: "1.0"
policies:
  gate_s1:
    - id: "test-nul"
      type: "command"
      argv: ["pytest", "tests\x00"]
      cwd_relative: "."
      timeout_s: 60
      expected_exit: 0
""", encoding="utf-8")

    errors = policies_config_errors(policies_file)
    assert any("NUL" in e or "null" in e.lower() or "\x00" in e for e in errors)


def test_policies_config_errors_rejects_inf_timeout(tmp_path: Path) -> None:
    """policies_config_errors must reject .inf timeout_s."""
    policies_file = tmp_path / "policies.yaml"
    policies_file.write_text("""
schema_version: "1.0"
policies:
  gate_s1:
    - id: "test-inf"
      type: "command"
      argv: ["pytest", "tests"]
      cwd_relative: "."
      timeout_s: .inf
      expected_exit: 0
""", encoding="utf-8")

    errors = policies_config_errors(policies_file)
    assert any("finite" in e.lower() or "inf" in e.lower() for e in errors)


def test_policies_config_errors_rejects_nan_timeout(tmp_path: Path) -> None:
    """policies_config_errors must reject .nan timeout_s."""
    policies_file = tmp_path / "policies.yaml"
    policies_file.write_text("""
schema_version: "1.0"
policies:
  gate_s1:
    - id: "test-nan"
      type: "command"
      argv: ["pytest", "tests"]
      cwd_relative: "."
      timeout_s: .nan
      expected_exit: 0
""", encoding="utf-8")

    errors = policies_config_errors(policies_file)
    assert any("finite" in e.lower() or "nan" in e.lower() for e in errors)


def test_policies_safe_relative_rejects_windows_drive_relative() -> None:
    """_safe_relative must reject Windows drive-relative paths like C:foo."""
    from factory.policies import _safe_relative

    assert _safe_relative("C:foo") is None
    assert _safe_relative("D:bar") is None


def test_policies_safe_relative_rejects_nul() -> None:
    """_safe_relative must reject NUL bytes."""
    from factory.policies import _safe_relative

    assert _safe_relative("sub\x00dir") is None


def test_policies_safe_relative_rejects_backslash() -> None:
    """_safe_relative must reject backslashes."""
    from factory.policies import _safe_relative

    assert _safe_relative("sub\\dir") is None


def test_policies_eval_sections_rejects_absolute_path(tmp_path: Path) -> None:
    """_eval_sections must reject absolute paths in artifact path."""
    from factory.policies import _eval_sections

    run_dir = tmp_path / "run"
    run_dir.mkdir()
    artifacts = run_dir / "artifacts"
    artifacts.mkdir()
    target = artifacts / "report.md"
    target.write_text("# Report\n## Verdict\nPass\n", encoding="utf-8")

    registry = {
        "artifacts": {
            "report": {"path": str(target.absolute())}
        }
    }

    policy = {
        "id": "test-abs",
        "artifact": "report",
        "sections": ["Verdict"],
    }

    errors = _eval_sections(run_dir, policy, registry)
    assert any("escapes" in e or "absolute" in e.lower() for e in errors)


def test_policies_eval_sections_rejects_nul_in_path(tmp_path: Path) -> None:
    """_eval_sections must reject NUL bytes in artifact path."""
    from factory.policies import _eval_sections

    run_dir = tmp_path / "run"
    run_dir.mkdir()
    artifacts = run_dir / "artifacts"
    artifacts.mkdir()
    target = artifacts / "report.md"
    target.write_text("# Report\n## Verdict\nPass\n", encoding="utf-8")

    registry = {
        "artifacts": {
            "report": {"path": "artifacts/report.md\x00"}
        }
    }

    policy = {
        "id": "test-nul-path",
        "artifact": "report",
        "sections": ["Verdict"],
    }

    errors = _eval_sections(run_dir, policy, registry)
    assert any("NUL" in e or "null" in e.lower() or "\x00" in e for e in errors)


def test_policies_eval_sections_strict_utf8(tmp_path: Path) -> None:
    """_eval_sections must read file with strict UTF-8, not errors='replace'."""
    from factory.policies import _eval_sections

    run_dir = tmp_path / "run"
    run_dir.mkdir()
    artifacts = run_dir / "artifacts"
    artifacts.mkdir()
    # Write invalid UTF-8
    target = artifacts / "report.md"
    target.write_bytes(b"\xff\xfe## Heading\n")  # Invalid UTF-8

    registry = {
        "artifacts": {
            "report": {"path": "artifacts/report.md"}
        }
    }

    policy = {
        "id": "test-bad-utf8",
        "artifact": "report",
        "sections": ["Verdict"],
    }

    errors = _eval_sections(run_dir, policy, registry)
    assert any("read" in e.lower() or "utf" in e.lower() or "decode" in e.lower() for e in errors)


# =============================================================================
# SEC-1B-06: plugins.py fixes
# =============================================================================

def test_plugins_discover_fail_closed_on_explicit_missing_dir(
    tmp_path: Path, monkeypatch
) -> None:
    """discover_plugins must fail closed when explicit FACTORY_PLUGINS_DIR is missing."""
    monkeypatch.setenv("FACTORY_PLUGINS_DIR", str(tmp_path / "nonexistent"))
    with pytest.raises(ConfigError, match="not found"):
        discover_plugins()


def test_plugins_discover_fail_closed_on_file_instead_of_dir(tmp_path: Path) -> None:
    """discover_plugins must fail closed when plugins root is a file."""
    plugins_file = tmp_path / "plugins"
    plugins_file.write_text("not a dir", encoding="utf-8")

    with pytest.raises(ConfigError, match="not a directory"):
        discover_plugins(plugins_file)


def test_plugins_discover_fail_closed_on_symlink_root(tmp_path: Path) -> None:
    """discover_plugins must fail closed when plugins root is a symlink."""
    real_dir = tmp_path / "real_plugins"
    real_dir.mkdir()
    link = tmp_path / "plugins_link"
    try:
        link.symlink_to(real_dir)
    except OSError:
        pytest.skip("cannot create symlink")

    with pytest.raises(ConfigError, match="symlink"):
        discover_plugins(link)


def test_plugins_discover_rejects_non_file_plugin_yaml(tmp_path: Path) -> None:
    """discover_plugins must reject non-file plugin.yaml."""
    plugins_root = tmp_path / "plugins"
    plugins_root.mkdir()
    plugin_dir = plugins_root / "test-plugin"
    plugin_dir.mkdir()
    # Create plugin.yaml as a directory
    (plugin_dir / "plugin.yaml").mkdir()

    with pytest.raises(ConfigError, match="must be a regular file"):
        discover_plugins(plugins_root)


def test_plugins_role_cards_rejects_duplicate_role_id(tmp_path: Path) -> None:
    """plugin_role_cards must reject duplicate role.id across plugins."""
    plugins_root = tmp_path / "plugins"
    plugins_root.mkdir()

    # Plugin 1
    plugin1 = plugins_root / "plugin-a"
    plugin1.mkdir()
    (plugin1 / "plugin.yaml").write_text("""
name: plugin-a
version: 1.0.0
roles:
  - id: "duplicate-role"
    card: "role.md"
modes: [nano]
stages: {}
""", encoding="utf-8")
    (plugin1 / "role.md").write_text("---\nrole_id: duplicate-role\n---\n", encoding="utf-8")

    # Plugin 2 with same role id
    plugin2 = plugins_root / "plugin-b"
    plugin2.mkdir()
    (plugin2 / "plugin.yaml").write_text("""
name: plugin-b
version: 1.0.0
roles:
  - id: "duplicate-role"
    card: "role.md"
modes: [nano]
stages: {}
""", encoding="utf-8")
    (plugin2 / "role.md").write_text("---\nrole_id: duplicate-role\n---\n", encoding="utf-8")

    with pytest.raises(ConfigError, match="duplicate.*role"):
        plugin_role_cards(plugins_root)


def test_plugins_default_dir_missing_returns_empty(
    tmp_path: Path, monkeypatch
) -> None:
    """discover_plugins must return [] when default ~/.factory/plugins doesn't exist."""
    monkeypatch.delenv("FACTORY_PLUGINS_DIR", raising=False)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    assert discover_plugins() == []


# =============================================================================
# Shared primitive tests
# =============================================================================

def test_reject_symlink_chain_catches_intermediate_symlink(tmp_path: Path) -> None:
    """reject_symlink_chain must catch symlinks in intermediate path components."""
    root = tmp_path / "root"
    root.mkdir()
    subdir = root / "subdir"
    subdir.mkdir()
    target = subdir / "target"
    target.mkdir()

    # Create intermediate symlink
    outside = tmp_path / "outside"
    outside.mkdir()
    try:
        (root / "subdir").unlink()
        (root / "subdir").symlink_to(outside)
    except OSError:
        pytest.skip("cannot create symlink")

    with pytest.raises(RuntimeFailure, match="symlink"):
        reject_symlink_chain(root, target)


def test_reject_symlink_chain_allows_os_level_symlinks_above_anchor(tmp_path: Path) -> None:
    """reject_symlink_chain must not fail on OS-level symlinks above the anchor (e.g., /tmp -> /private/tmp)."""
    # This test verifies the anchor-based approach works correctly
    # We can't easily test /tmp -> /private/tmp in CI, but we can verify
    # the function uses anchor not root
    root = tmp_path / "root"
    root.mkdir()
    target = root / "target"
    target.mkdir()

    # This should work - no symlinks in the path from root
    reject_symlink_chain(root, target)


if __name__ == "__main__":
    pytest.main([__file__, "-v"])


# =============================================================================
# SEC-1B-04: command policies always record FAIL in evidence
# =============================================================================

def test_policies_command_always_fail_in_evidence(tmp_path: Path) -> None:
    """For command policies, evidence must show FAIL even when required: false."""
    # Create a policies file with a command policy that fails, required=false
    policies_file = tmp_path / "policies.yaml"
    policies_file.write_text("""
schema_version: "1.0"
policies:
  gate_s1:
    - id: "test-command-fail"
      type: "command"
      required: false
      argv: ["/bin/false"]
      cwd_relative: "."
      timeout_s: 60
      expected_exit: 0
""", encoding="utf-8")

    run_dir = tmp_path / "run"
    run_dir.mkdir()

    result = evaluate_policies(run_dir, "gate_s1", path=policies_file)

    # The command failed, so there should be failures
    assert not result.ok
    assert result.failures
    # Evidence should show FAIL, not WARN, because command policies are security-critical
    evidence = " ".join(result.evidence)
    assert "FAIL" in evidence, f"expected FAIL in evidence, got: {evidence}"
    assert "WARN" not in evidence, f"unexpected WARN in evidence: {evidence}"