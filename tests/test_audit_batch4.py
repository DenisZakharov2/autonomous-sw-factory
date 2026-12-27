"""Audit batch 4 regressions (STA-05..STA-18, excluding closed phase-1 items)."""
from __future__ import annotations

import contextlib
import json
import os
import shutil
import tarfile
from pathlib import Path

import pytest

from factory import backup
from factory.backup import (
    MANIFEST,
    PAYLOAD,
    SIGNATURE,
    create_backup,
    restore_bundle,
    verify_bundle,
)
from factory.errors import RunError

ROOT = Path(__file__).resolve().parent.parent
EXAMPLE = ROOT / "examples" / "nano-todo"
KEY = "z" * 32


@pytest.fixture()
def runs(tmp_path, monkeypatch):
    base = tmp_path / "runs"
    base.mkdir()
    monkeypatch.setenv("FACTORY_RUNS_ROOT", str(base))
    monkeypatch.setenv("FACTORY_BACKUP_KEY", KEY)
    run = base / "nano-todo"
    shutil.copytree(EXAMPLE, run)
    return base


def test_sta05_backup_keeps_idea_constraints_modes_and_skips_lock(runs, tmp_path):
    run = runs / "nano-todo"
    (run / "idea.md").write_text("# Идея\n", encoding="utf-8")
    (run / "constraints.md").write_text("# Ограничения\n", encoding="utf-8")
    script = run / "artifacts" / "run.sh"
    script.parent.mkdir(exist_ok=True)
    script.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
    script.chmod(0o755)
    (run / "blackbox.lock").write_text("", encoding="utf-8")

    bundle_dir = tmp_path / "bundle"
    create_backup("nano-todo", bundle_dir, root=runs)
    with tarfile.open(bundle_dir / PAYLOAD, "r:gz") as tar:
        names = {member.name for member in tar.getmembers()}
    assert "idea.md" in names
    assert "constraints.md" in names
    assert "blackbox.lock" not in names

    restored_root = tmp_path / "restored"
    restored_root.mkdir()
    restore_bundle(bundle_dir, root=restored_root)
    restored = restored_root / "nano-todo"
    assert (restored / "idea.md").read_text(encoding="utf-8") == "# Идея\n"
    assert (restored / "constraints.md").read_text(encoding="utf-8") == "# Ограничения\n"
    assert restored.joinpath("artifacts", "run.sh").stat().st_mode & 0o777 == 0o755
    assert not (restored / "blackbox.lock").exists()


def test_sta05_backup_holds_the_run_lock(runs, tmp_path, monkeypatch):
    entered: list[Path] = []

    @contextlib.contextmanager
    def fake_lock(path):
        entered.append(Path(path))
        yield

    monkeypatch.setattr(backup, "run_lock", fake_lock)
    create_backup("nano-todo", tmp_path / "locked", root=runs)
    assert entered == [runs / "nano-todo"]


def test_sta05_verify_bundle_rejects_file_count_mismatch(runs, tmp_path):
    bundle_dir = tmp_path / "bundle"
    create_backup("nano-todo", bundle_dir, root=runs)
    manifest = json.loads((bundle_dir / MANIFEST).read_text(encoding="utf-8"))
    manifest["file_count"] += 1
    (bundle_dir / MANIFEST).write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    (bundle_dir / SIGNATURE).write_text(
        backup._signature(KEY.encode("utf-8"), manifest) + "\n", encoding="utf-8"
    )
    with pytest.raises(RunError, match="file_count"):
        verify_bundle(bundle_dir)


def test_sta05_verify_bundle_rejects_symlinked_bundle_files(runs, tmp_path):
    bundle_dir = tmp_path / "bundle"
    create_backup("nano-todo", bundle_dir, root=runs)
    outside = tmp_path / "outside"
    outside.write_text("x", encoding="utf-8")
    (bundle_dir / SIGNATURE).unlink()
    try:
        (bundle_dir / SIGNATURE).symlink_to(outside)
    except OSError:
        pytest.skip("symlinks unavailable")
    with pytest.raises(RunError, match="symlink"):
        verify_bundle(bundle_dir)


def _policy_file(tmp_path, data):
    import yaml

    path = tmp_path / "policies.yaml"
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return path


def test_sta06_policies_config_errors_validate_gate_artifact_and_argv(tmp_path):
    from factory.policies import policies_config_errors

    bad_gate = _policy_file(
        tmp_path,
        {
            "schema_version": "1.0",
            "policies": {
                "gate_missing": [
                    {"id": "a", "type": "required_sections", "artifact": "acceptance", "sections": ["## X"]}
                ]
            },
        },
    )
    assert any("does not exist" in error for error in policies_config_errors(bad_gate))

    bad_artifact = _policy_file(
        tmp_path,
        {
            "schema_version": "1.0",
            "policies": {
                "gate_s5": [
                    {"id": "b", "type": "required_sections", "artifact": "../state.json", "sections": ["## X"]}
                ]
            },
        },
    )
    assert any("artifact" in error for error in policies_config_errors(bad_artifact))

    bad_argv = _policy_file(
        tmp_path,
        {
            "schema_version": "1.0",
            "policies": {
                "gate_s5": [
                    {"id": "c", "type": "command", "argv": ["rm", "-rf", "/"]}
                ]
            },
        },
    )
    assert any("verify_commands" in error for error in policies_config_errors(bad_argv))


def test_sta06_command_policy_passes_run_root_and_cwd(tmp_path, monkeypatch):
    from factory.policies import evaluate_policies

    run_root = tmp_path / "run-01"
    (run_root / "product").mkdir(parents=True)
    path = _policy_file(
        tmp_path,
        {
            "schema_version": "1.0",
            "policies": {
                "gate_s4": [
                    {
                        "id": "suite",
                        "type": "command",
                        "argv": ["pytest"],
                        "cwd_relative": "product",
                    }
                ]
            },
        },
    )
    monkeypatch.setattr("factory.host_verify.sandbox_status", lambda: (True, ""))
    calls = []

    def fake_run(argv, run_dir, timeout=None, *, cwd=None):
        calls.append((argv, run_dir, timeout, cwd))
        return 0, "ok", None

    monkeypatch.setattr("factory.host_verify.run_command", fake_run)
    result = evaluate_policies(run_root, "gate_s4", path=path)
    assert result.ok
    argv, run_dir, _timeout, cwd = calls[0]
    assert argv == ["pytest"]
    assert run_dir == run_root.resolve()
    assert cwd == (run_root / "product").resolve()


def test_sta06_command_policy_requires_existing_cwd(tmp_path, monkeypatch):
    from factory.policies import evaluate_policies

    run_root = tmp_path / "run-01"
    run_root.mkdir()
    path = _policy_file(
        tmp_path,
        {
            "schema_version": "1.0",
            "policies": {
                "gate_s4": [
                    {
                        "id": "suite",
                        "type": "command",
                        "argv": ["pytest"],
                        "cwd_relative": "absent",
                    }
                ]
            },
        },
    )
    monkeypatch.setattr("factory.host_verify.sandbox_status", lambda: (True, ""))
    result = evaluate_policies(run_root, "gate_s4", path=path)
    assert not result.ok
    assert any("not a directory" in failure for failure in result.failures)
