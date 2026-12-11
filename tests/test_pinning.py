"""Pipeline pinning (task 3.2): factory.lock tree hash.

The lock is an operator artifact: absent means "not pinned" and doctor
stays green; present and drifted is INV-09 (warning, error under
`--strict-lock`); present and invalid is an error outright.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

import pytest

from factory.cli import main as cli_main
from factory.cli.commands.doctor import cmd_doctor
from factory.errors import ConfigError
from factory.invariants import check_invariants
from factory.pinning import build_lock, check_lock, pinned_files, write_lock

PINNED = {
    "pipeline.yaml",
    "artifacts.yaml",
    "budget.yaml",
    "models.yaml",
    "roles/00-x.md",
    "templates/a.tmpl",
    "schemas/a.schema.json",
}


def _tiny_package(tmp_path: Path) -> Path:
    root = tmp_path / "factory"
    (root / "roles").mkdir(parents=True)
    (root / "templates").mkdir()
    (root / "schemas").mkdir()
    (root / "pipeline.yaml").write_text("stages: []\n", encoding="utf-8")
    (root / "artifacts.yaml").write_text("artifacts: {}\n", encoding="utf-8")
    (root / "budget.yaml").write_text("default_max_attempts: 3\n", encoding="utf-8")
    (root / "models.yaml").write_text("tiers: {}\n", encoding="utf-8")
    (root / "roles" / "00-x.md").write_text("# Role\n", encoding="utf-8")
    (root / "templates" / "a.tmpl").write_text("template\n", encoding="utf-8")
    (root / "schemas" / "a.schema.json").write_text("{}\n", encoding="utf-8")
    return root


def _inv09(root: Path) -> list:
    pipeline = {"stages": [{} for _ in range(13)], "modes": {}}
    registry = {"artifacts": {}}
    return [
        f for f in check_invariants(root, pipeline, registry) if f.id == "INV-09"
    ]


def test_build_lock_covers_exactly_the_pinned_tree(tmp_path):
    root = _tiny_package(tmp_path)
    lock = build_lock(root)
    assert set(lock["files"]) == PINNED
    assert [p.relative_to(root).as_posix() for p in pinned_files(root)] == sorted(PINNED)
    again = build_lock(root)
    assert again["tree_sha256"] == lock["tree_sha256"]
    assert again["files"] == lock["files"]


def test_write_then_check_is_ok(tmp_path):
    root = _tiny_package(tmp_path)
    path = write_lock(root / "factory.lock", build_lock(root))
    result = check_lock(root)
    assert result["status"] == "ok"
    assert result["problems"] == []
    assert result["lock_path"] == str(path)


def test_absent_lock_is_not_a_problem(tmp_path):
    root = _tiny_package(tmp_path)
    result = check_lock(root)
    assert result["status"] == "absent"
    assert result["problems"] == []
    assert _inv09(root) == []


def test_changed_added_removed_are_reported(tmp_path):
    root = _tiny_package(tmp_path)
    write_lock(root / "factory.lock", build_lock(root))

    (root / "roles" / "00-x.md").write_text("# Role changed\n", encoding="utf-8")
    (root / "templates" / "new.tmpl").write_text("new\n", encoding="utf-8")
    (root / "models.yaml").unlink()

    result = check_lock(root)
    assert result["status"] == "mismatch"
    assert "changed: roles/00-x.md" in result["problems"]
    assert "added: templates/new.tmpl" in result["problems"]
    assert "removed: models.yaml" in result["problems"]

    findings = _inv09(root)
    assert len(findings) == 1
    assert findings[0].severity == "warning"
    assert "factory lock generate" in findings[0].message


def test_crlf_checkout_still_matches(tmp_path):
    root = _tiny_package(tmp_path)
    write_lock(root / "factory.lock", build_lock(root))
    target = root / "roles" / "00-x.md"
    # Normalise first: on Windows write_text already emits CRLF, so a naive
    # \n -> \r\n replace would produce \r\r\n and hash differently.
    lf = target.read_bytes().replace(b"\r\n", b"\n")
    target.write_bytes(lf.replace(b"\n", b"\r\n"))
    assert check_lock(root)["status"] == "ok"


def test_invalid_lock_is_an_error(tmp_path):
    root = _tiny_package(tmp_path)
    (root / "factory.lock").write_text("not json\n", encoding="utf-8")
    result = check_lock(root)
    assert result["status"] == "invalid"
    findings = _inv09(root)
    assert len(findings) == 1
    assert findings[0].severity == "error"


def test_symlink_in_pinned_tree_is_refused(tmp_path):
    root = _tiny_package(tmp_path)
    try:
        (root / "roles" / "link.md").symlink_to(root / "templates" / "a.tmpl")
    except OSError as exc:  # Windows without symlink privilege
        pytest.skip(f"cannot create symlink: {exc}")
    with pytest.raises(ConfigError, match="symlink"):
        build_lock(root)


def test_doctor_strict_lock_promotes_inv09(monkeypatch, capsys):
    message = "factory.lock does not match the pipeline files on disk (1 problem(s): changed: roles/x.md)"
    report = {
        "roles": 0,
        "templates": 0,
        "schemas": 0,
        "stages": 0,
        "artifacts": 0,
        "modes": [],
        "errors": [],
        "warnings": [f"INV-09: {message}"],
        "invariants": [{"id": "INV-09", "severity": "warning", "message": message}],
        "executor_masks": None,
        "host_verify": None,
        "credential_proxy": None,
    }
    monkeypatch.setattr(
        "factory.cli.commands.doctor.doctor_report", lambda: dict(report)
    )
    plain = argparse.Namespace(json=False, strict=False, strict_lock=False)
    assert cmd_doctor(plain) == 0
    capsys.readouterr()

    strict_lock = argparse.Namespace(json=False, strict=False, strict_lock=True)
    assert cmd_doctor(strict_lock) == 1
    out = capsys.readouterr().out
    assert "DOCTOR FAILED" in out
    assert "INV-09" in out


def test_cli_generate_and_check_roundtrip(tmp_path, capsys):
    lock_path = tmp_path / "factory.lock"
    assert cli_main(["lock", "generate", "--lock", str(lock_path)]) == 0
    generated = json.loads(capsys.readouterr().out)
    assert generated["status"] == "written"
    assert generated["files"] > 50  # the real pipeline tree, not a toy subset
    assert lock_path.is_file()

    assert cli_main(["lock", "check", "--lock", str(lock_path)]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "ok"

    data = json.loads(lock_path.read_text(encoding="utf-8"))
    first = sorted(data["files"])[0]
    original = data["files"][first]
    data["files"][first] = ("0" if original[0] != "0" else "1") + original[1:]
    lock_path.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")

    assert cli_main(["lock", "check", "--lock", str(lock_path)]) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "mismatch"
    assert f"changed: {first}" in result["problems"]


def test_cli_check_without_lock_is_absent_not_a_failure(tmp_path, capsys):
    missing = tmp_path / "nope" / "factory.lock"
    assert cli_main(["lock", "check", "--lock", str(missing)]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "absent"
