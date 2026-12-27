"""Signed backup bundles: roundtrip, tampering, exclusions and conflict handling."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

from factory.backup import (
    MANIFEST,
    PAYLOAD,
    SIGNATURE,
    create_backup,
    restore_bundle,
    verify_bundle,
)
from factory.errors import ConfigError, RunError
from factory.journal import verify_chain

ROOT = Path(__file__).resolve().parent.parent
EXAMPLE = ROOT / "examples" / "nano-todo"
KEY = "z" * 32  # not valid hex → used as 32 raw bytes


@pytest.fixture()
def runs(tmp_path, monkeypatch):
    base = tmp_path / "runs"
    base.mkdir()
    monkeypatch.setenv("FACTORY_RUNS_ROOT", str(base))
    monkeypatch.setenv("FACTORY_BACKUP_KEY", KEY)
    run = base / "nano-todo"
    shutil.copytree(EXAMPLE, run)
    # Runtime lock files are gitignored, so a fresh CI checkout has none.
    # The backup contract preserves an existing lock; create it explicitly
    # to make the roundtrip test independent of the local working tree.
    (run / "blackbox.lock").touch()
    return base


def _bundle(runs: Path, monkeypatch, destination: Path | None = None) -> Path:
    output = destination or runs.parent / "backup.factory-backup"
    return Path(create_backup("nano-todo", output, root=runs)["bundle"])


def test_backup_restore_roundtrip(runs, tmp_path, monkeypatch):
    bundle = _bundle(runs, monkeypatch)
    assert verify_bundle(bundle)["run_id"] == "nano-todo"
    other = tmp_path / "other-runs"
    other.mkdir()
    result = restore_bundle(bundle, root=other)
    assert result["files"] > 20
    restored = other / "nano-todo"
    for name in ("state.json", "blackbox.jsonl"):
        assert (restored / name).read_bytes() == (runs / "nano-todo" / name).read_bytes()
    # A runtime lock is recreated by the next writer, never restored from a bundle.
    assert not (restored / "blackbox.lock").exists()
    assert verify_chain(restored / "blackbox.jsonl", restored / "state.json") == []


def test_backup_signature_covers_payload(runs, monkeypatch):
    bundle = _bundle(runs, monkeypatch)
    with (bundle / PAYLOAD).open("r+b") as stream:
        stream.seek(-1, 2)
        byte = stream.read(1)
        stream.seek(-1, 2)
        stream.write(bytes([byte[0] ^ 0xFF]))
    with pytest.raises(RunError, match="payload hash"):
        verify_bundle(bundle)


def test_backup_signature_refuses_a_different_key(runs, monkeypatch):
    bundle = _bundle(runs, monkeypatch)
    monkeypatch.setenv("FACTORY_BACKUP_KEY", "y" * 32)
    with pytest.raises(RunError, match="signature does not match"):
        verify_bundle(bundle)


def test_backup_rejects_a_changed_manifest(runs, monkeypatch):
    bundle = _bundle(runs, monkeypatch)
    manifest = json.loads((bundle / MANIFEST).read_text(encoding="utf-8"))
    manifest["file_count"] += 1
    (bundle / MANIFEST).write_text(json.dumps(manifest, sort_keys=True), encoding="utf-8")
    with pytest.raises(RunError, match="signature does not match"):
        verify_bundle(bundle)


def test_backup_excludes_secrets_and_symlinks(runs, monkeypatch, tmp_path):
    run = runs / "nano-todo"
    secret = tmp_path / "outside-secret"
    secret.write_text("do not copy", encoding="utf-8")
    (run / ".env").write_text("SECRET=1", encoding="utf-8")
    (run / ".env.local").write_text("SECRET=2", encoding="utf-8")
    (run / "auth.json").write_text("{}", encoding="utf-8")
    (run / "artifacts" / "key.pem").write_text("private", encoding="utf-8")
    (run / "artifacts" / "cert.p12").write_bytes(b"private")
    (run / "artifacts" / "cert.pfx").write_bytes(b"private")
    (run / "id_rsa").write_text("private", encoding="utf-8")
    (run / "artifacts" / "link").symlink_to(secret)
    bundle = _bundle(runs, monkeypatch, tmp_path / "secrets.factory-backup")
    with tarfile.open(bundle / PAYLOAD, "r:gz") as tar:
        names = {member.name.rsplit("/", 1)[-1] for member in tar.getmembers()}
    forbidden = {
        ".env", ".env.local", "auth.json", "key.pem", "cert.p12", "cert.pfx",
        "id_rsa", "link",
    }
    assert not (names & forbidden)


def test_backup_refuses_a_key_inside_the_run(runs, monkeypatch):
    key_file = runs / "nano-todo" / "artifacts" / "backup.key"
    key_file.write_text(KEY, encoding="utf-8")
    with pytest.raises(ConfigError, match="outside the run"):
        create_backup(
            "nano-todo", runs.parent / "inside-key.factory-backup", root=runs, key_file=key_file
        )


def test_backup_refuses_a_broken_journal(runs, monkeypatch):
    journal = runs / "nano-todo" / "blackbox.jsonl"
    lines = journal.read_text(encoding="utf-8").splitlines()
    journal.write_text("\n".join(lines[:-1]) + "\n", encoding="utf-8")
    with pytest.raises(RunError, match="broken journal"):
        create_backup("nano-todo", runs.parent / "bad.factory-backup", root=runs)


def test_restore_requires_force_for_an_existing_run(runs, monkeypatch, tmp_path):
    bundle = _bundle(runs, monkeypatch)
    with pytest.raises(RunError, match="--force"):
        restore_bundle(bundle, root=runs)
    result = restore_bundle(bundle, root=runs, force=True)
    assert result["archived"] and Path(result["archived"]).is_dir()
    assert verify_chain(runs / "nano-todo" / "blackbox.jsonl", runs / "nano-todo" / "state.json") == []


def test_restore_refuses_a_different_run_id(runs, monkeypatch, tmp_path):
    bundle = _bundle(runs, monkeypatch)
    other = tmp_path / "other-runs"
    other.mkdir()
    with pytest.raises(RunError, match="original run id"):
        restore_bundle(bundle, root=other, run_id="another-run")


def test_backup_key_is_required(runs, monkeypatch):
    monkeypatch.delenv("FACTORY_BACKUP_KEY", raising=False)
    monkeypatch.delenv("FACTORY_JOURNAL_KEY", raising=False)
    with pytest.raises(ConfigError, match="no key"):
        create_backup("nano-todo", runs.parent / "unused-backup", root=runs)


def test_backup_and_restore_via_cli(runs, tmp_path):
    def cli(*args, runs_root):
        env = dict(os.environ)
        env["FACTORY_RUNS_ROOT"] = str(runs_root)
        env["FACTORY_BACKUP_KEY"] = KEY
        return subprocess.run(
            [sys.executable, "-m", "factory.cli", *args],
            cwd=ROOT, env=env, capture_output=True, text=True, encoding="utf-8", check=False,
        )

    bundle = runs.parent / "cli.factory-backup"
    made = cli("backup", "--run-id", "nano-todo", "--output", str(bundle), "--json", runs_root=runs)
    assert made.returncode == 0, made.stderr
    assert json.loads(made.stdout)["run_id"] == "nano-todo"
    assert (bundle / SIGNATURE).is_file()
    other = tmp_path / "cli-runs"
    other.mkdir()
    restored = cli("restore", "--bundle", str(bundle), "--json", runs_root=other)
    assert restored.returncode == 0, restored.stderr
    assert json.loads(restored.stdout)["restored_to"].endswith("nano-todo")
