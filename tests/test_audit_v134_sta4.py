"""Regression tests for Batch 4 findings (STA-4-01 .. STA-4-10)."""
from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import stat
import tarfile
from pathlib import Path

import pytest
from conftest import verification_report_text

import factory.backup as backup_module
import factory.mcp_server as mcp_server
import factory.verify.core as verify_core
from factory import checkpoint as checkpoint_module
from factory.artifacts import (
    _field_value,
    _masked_lines,
    acceptance_status,
    collect_artifact_entries,
    pattern_paths,
    unsafe_producer_path,
    validate_acceptance,
    validate_artifact,
    validate_plan,
    validate_traceability,
    validate_verification_report,
    verification_verdict,
)
from factory.checkpoint import checkpoint_state, load_key, sign_run, verify_checkpoint
from factory.config import load_artifacts
from factory.engine import init_run
from factory.errors import ConfigError, JournalError, RunError
from factory.eval import (
    _artifact_errors,
    _load_baseline,
    _run_checks,
    _seed_into,
    load_case,
    write_baseline,
)
from factory.journal import (
    GENESIS_PREV_HASH,
    _load_state_file,
    append_event,
    canonical_json,
    compute_event_hash,
    read_events,
    record_event,
    verify_chain,
)
from factory.reliability import reliability_check
from factory.runtime import isolation
from factory.runtime import root_helper as root_helper_module
from factory.runtime.base import RuntimeFailure
from factory.runtime.loop import _writable_entries
from factory.trace import _test_problem, build_matrix, load_traceability
from factory.verify import verify_run

# =============================================================================
# STA-4-01 — collect_artifact_entries root_paths bypass
# =============================================================================


def test_collect_artifact_entries_rejects_project_file_without_root(tmp_path: Path, monkeypatch) -> None:
    project = tmp_path / "project"
    project.mkdir()
    (project / ".env").write_text("SECRET=1\n", encoding="utf-8")
    (project / "skills-lock.json").write_text('{"skills": []}\n', encoding="utf-8")
    monkeypatch.setenv("FACTORY_ROOT", str(project))

    run_inside = project / "runs" / "run-01"
    (run_inside / "artifacts").mkdir(parents=True)
    with pytest.raises(RunError):
        collect_artifact_entries(
            run_inside, [str(project / ".env")], root_paths=["skills-lock.json"]
        )

    run_outside = tmp_path / "standalone" / "run-02"
    run_outside.mkdir(parents=True)
    with pytest.raises(RunError):
        collect_artifact_entries(
            run_outside, [str(project / ".env")], root_paths=["skills-lock.json"]
        )


def test_collect_artifact_entries_still_accepts_declared_roots_and_run_files(
    tmp_path: Path, monkeypatch
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    (project / "skills-lock.json").write_text('{"skills": []}\n', encoding="utf-8")
    monkeypatch.setenv("FACTORY_ROOT", str(project))
    run = project / "runs" / "run-01"
    (run / "artifacts").mkdir(parents=True)
    (run / "artifacts" / "spec.md").write_text("REQ-001\n", encoding="utf-8")

    root_entries = collect_artifact_entries(
        run, [str(project / "skills-lock.json")], root_paths=["skills-lock.json"]
    )
    assert root_entries[0]["path"] == "skills-lock.json"
    local_entries = collect_artifact_entries(run, [str(run / "artifacts" / "spec.md")])
    assert local_entries[0]["path"] == "artifacts/spec.md"

    with pytest.raises(RunError):
        collect_artifact_entries(run, ["product/../artifacts/spec.md"])
    with pytest.raises(RunError):
        collect_artifact_entries(run, ["artifacts/spec\x00.md"])


# =============================================================================
# STA-4-02 — verification command regex, CommonMark fences, field parsing
# =============================================================================


@pytest.mark.parametrize(
    "command",
    [
        "true; factory verify --run-id run-01 --stage s4_build",
        "echo done; factory verify --run-id run-01 --stage s4_build",
    ],
)
def test_validate_verification_report_rejects_chained_commands(
    tmp_path: Path, command: str
) -> None:
    path = tmp_path / "verification.md"
    text = verification_report_text("stage s4_build").replace(
        "factory verify --run-id run-01 --stage s4_build", command
    )
    path.write_text(text, encoding="utf-8")
    errors = validate_verification_report(path)
    assert any("factory verify" in error for error in errors), errors


@pytest.mark.parametrize(
    "command",
    [
        "factory verify --run-id run-01 --stage s4_build",
        "python3 -m factory.cli verify --run-id run-01 --stage s4_build",
    ],
)
def test_validate_verification_report_accepts_supported_verify_commands(
    tmp_path: Path, command: str
) -> None:
    path = tmp_path / "verification.md"
    text = verification_report_text("stage s4_build").replace(
        "factory verify --run-id run-01 --stage s4_build", command
    )
    path.write_text(text, encoding="utf-8")
    assert validate_verification_report(path) == []


def test_masked_lines_handles_long_commonmark_fences() -> None:
    text = (
        "# Проверка\n\n"
        "````text\n"
        "## 3. Вердикт\n"
        "Вердикт: FAIL\n"
        "```\n"
        "````\n\n"
        "## 3. Вердикт\n\n"
        "Вердикт: PASS\n"
    )
    visible = "\n".join(_masked_lines(text))
    assert "## 3. Вердикт" in visible
    assert "Вердикт: FAIL" not in visible
    assert verification_verdict(text) == ("PASS", [])


def test_field_value_reads_multiline_output_and_ignores_nested_fields() -> None:
    block = (
        "### Проверка 1: вывод\n\n"
        "- Команда: `pytest`\n"
        "- Вывод:\n\n"
        "```text\n"
        "- Код возврата: 0\n"
        "некоторый вывод\n"
        "```\n"
        "- Код возврата: 1\n"
    )
    found, output = _field_value(block, "Вывод")
    assert found
    assert "- Код возврата: 0" in output
    assert "некоторый вывод" in output
    assert _field_value(block, "Код возврата") == (True, "1")


# =============================================================================
# STA-4-03 — unsafe_producer_path gaps, symlink checks, .pyc exclusion, loop
# =============================================================================


@pytest.mark.parametrize(
    "path",
    [
        "constraints.md",
        "backups/state.json",
        "product/a/../b.py",
        "product/a\x00b",
    ],
)
def test_unsafe_producer_path_rejects_control_plane_and_traversal(path: str) -> None:
    assert unsafe_producer_path(path) is not None


def test_s_in_writable_entries_allow_backups_task_does_not(tmp_path: Path) -> None:
    run, _state, _event = init_run("run-01", "nano", root=tmp_path)
    s_in_order = {"stage": "s_in", "artifacts": [], "next_role": "00-orchestrator"}
    entries = _writable_entries(s_in_order, run, None)
    assert "backups" in {entry.target.name for entry in entries}

    task = {"task_id": "TASK-001", "allowed_files": ["backups/x.tar"]}
    s4_order = {"stage": "s4_build", "artifacts": [], "next_role": "12-fullstack-developer"}
    with pytest.raises(RuntimeFailure, match="refusing to expose"):
        _writable_entries(s4_order, run, task)


def test_pattern_paths_rejects_symlinked_match(tmp_path: Path) -> None:
    run, _state, _event = init_run("run-01", "nano", root=tmp_path)
    adr = run / "artifacts" / "adr"
    adr.mkdir(parents=True, exist_ok=True)
    target = tmp_path / "outside.md"
    target.write_text("## Контекст\n", encoding="utf-8")
    try:
        (adr / "ADR-001.md").symlink_to(target)
    except OSError:
        pytest.skip("symlinks unavailable")
    with pytest.raises(RunError, match="symlink"):
        pattern_paths(run, {"path": "artifacts/adr/ADR-{num}.md"})


def test_validate_artifacts_reject_symlinked_inputs(tmp_path: Path) -> None:
    run, _state, _event = init_run("run-01", "nano", root=tmp_path)
    artifacts = run / "artifacts"
    spec_target = tmp_path / "spec-target.md"
    spec_target.write_text("REQ-001\n", encoding="utf-8")
    try:
        (artifacts / "spec.md").symlink_to(spec_target)
    except OSError:
        pytest.skip("symlinks unavailable")
    errors = validate_traceability(run)
    assert errors and any("symlink" in error for error in errors)

    plan_target = tmp_path / "plan-target.md"
    plan_target.write_text(
        "| `TASK-001` | `12-fullstack-developer` | `REQ-001` | `-` | `product/src/` | `true` |\n",
        encoding="utf-8",
    )
    try:
        (artifacts / "plan.md").symlink_to(plan_target)
    except OSError:
        pytest.skip("symlinks unavailable")
    errors = validate_plan(run)
    assert errors and any("symlink" in error for error in errors)

    acceptance_target = tmp_path / "acceptance-target.md"
    acceptance_target.write_text(
        "# Acceptance\n## 1. Матрица приёмки\n"
        "| REQ | Критерий | Доказательство | Статус |\n"
        "| :--- | :--- | :--- | :--- |\n"
        "| `REQ-001` | x | y | `PASS` |\n",
        encoding="utf-8",
    )
    try:
        (artifacts / "acceptance.md").symlink_to(acceptance_target)
    except OSError:
        pytest.skip("symlinks unavailable")
    errors = validate_acceptance(run)
    assert errors and any("symlink" in error for error in errors)
    status = acceptance_status(run, "run-01")
    assert any("symlink" in blocker for blocker in status["remaining_blockers"])


def test_validate_artifact_directory_ignores_pyc(tmp_path: Path) -> None:
    run = tmp_path / "run-01"
    src = run / "product" / "src"
    src.mkdir(parents=True)
    (src / "main.pyc").write_bytes(b"x")
    errors = validate_artifact(
        run, {"path": "product/src/", "directory": True, "id": "product_src"}
    )
    assert any("directory is empty" in error for error in errors)


# =============================================================================
# STA-4-06 — journal symlinks, type guards, RISK_ACCEPTANCE, NaN
# =============================================================================


def test_read_events_rejects_symlink(tmp_path: Path) -> None:
    target = tmp_path / "real.jsonl"
    target.write_text("{}\n", encoding="utf-8")
    link = tmp_path / "blackbox.jsonl"
    try:
        link.symlink_to(target)
    except OSError:
        pytest.skip("symlinks unavailable")
    with pytest.raises(JournalError, match="symlink"):
        read_events(link)


def test_append_event_rejects_symlinked_state_before_journal_write(tmp_path: Path) -> None:
    run = tmp_path / "run-01"
    run.mkdir()
    other = tmp_path / "other-state.json"
    other.write_text("{}", encoding="utf-8")
    try:
        (run / "state.json").symlink_to(other)
    except OSError:
        pytest.skip("symlinks unavailable")
    with pytest.raises(JournalError, match="symlink"):
        append_event(
            run,
            stage="s4_build",
            task_id=None,
            role="00-orchestrator",
            event_type="STAGE_RESET",
            why="test",
            for_what="test",
            action="test",
            verdict_status="DRAFT",
            verified_by="00-orchestrator",
        )
    assert not (run / "blackbox.jsonl").exists()


def _journal_event(verdict, artifacts) -> dict:
    event = {
        "event_id": "EVT-000001",
        "run_id": "run-01",
        "seq": 1,
        "timestamp_utc": "2026-01-01T00:00:00Z",
        "stage": "s4_build",
        "task_id": None,
        "role": "00-orchestrator",
        "event_type": "INIT",
        "model": {"tier": "tier-1", "model_id": "m", "effort": "low"},
        "why": "test",
        "for_what": "test",
        "action": "test",
        "artifacts": artifacts,
        "verdict": verdict,
        "parent_event_id": None,
        "prev_hash": GENESIS_PREV_HASH,
    }
    event["hash"] = compute_event_hash(GENESIS_PREV_HASH, event)
    return event


@pytest.mark.parametrize(
    ("verdict", "artifacts"),
    [
        ("PASS", 123),
        ({"status": "PASS", "verified_by": "02-independent-verifier", "evidence": 123}, "bad"),
    ],
)
def test_verify_chain_returns_errors_on_bad_field_types(
    tmp_path: Path, verdict, artifacts
) -> None:
    run = tmp_path / "run-01"
    run.mkdir()
    log = run / "blackbox.jsonl"
    log.write_text(
        canonical_json(_journal_event(verdict, artifacts)) + "\n", encoding="utf-8"
    )
    errors = verify_chain(log)
    assert isinstance(errors, list)
    assert errors


@pytest.mark.parametrize("approver", ["human:", "human:alice\nbob"])
def test_risk_acceptance_requires_named_human(tmp_path: Path, approver: str) -> None:
    run = tmp_path / "run-01"
    run.mkdir()
    with pytest.raises(JournalError):
        record_event(
            run,
            None,
            stage="s4_build",
            task_id=None,
            role="00-orchestrator",
            event_type="RISK_ACCEPTANCE",
            why="test",
            for_what="test",
            action="test",
            verdict_status="ACCEPTED_RISK",
            verified_by=approver,
            evidence=["e"],
        )


def test_state_reads_reject_nan(tmp_path: Path) -> None:
    run = tmp_path / "run-01"
    run.mkdir()
    (run / "state.json").write_text('{"event_count": NaN}\n', encoding="utf-8")
    with pytest.raises(JournalError):
        _load_state_file(run)

    run2, _state, _event = init_run("run-02", "nano", root=tmp_path)
    state_path = run2 / "state.json"
    text = state_path.read_text(encoding="utf-8").replace('"event_count": 1', '"event_count": NaN')
    state_path.write_text(text, encoding="utf-8")
    errors = verify_chain(run2 / "blackbox.jsonl", state_path)
    assert any("invalid JSON" in error for error in errors)


# =============================================================================
# STA-4-07 — corrupt checkpoint store, unreadable key, write anchor
# =============================================================================


@pytest.mark.parametrize(
    "checkpoints",
    [123, ["bad"], [{"event_count": "oops"}], [{"event_count": True}]],
)
def test_verify_checkpoint_survives_corrupt_store(tmp_path: Path, checkpoints) -> None:
    runs = tmp_path / "runs"
    runs.mkdir()
    run, _state, _event = init_run("run-01", "nano", root=runs)
    store = tmp_path / "store"
    store.mkdir()
    (store / "run-01.json").write_text(
        json.dumps({"run_id": "run-01", "key_id": "x", "checkpoints": checkpoints}),
        encoding="utf-8",
    )
    state = checkpoint_state(run, store)
    assert state["status"] == "diverged"
    errors = verify_checkpoint(run, store=store, key=b"k" * 32)
    assert errors and all(isinstance(error, str) for error in errors)


def test_verify_checkpoint_wraps_unreadable_key_file(tmp_path: Path, monkeypatch) -> None:
    runs = tmp_path / "runs"
    runs.mkdir()
    run, _state, _event = init_run("run-01", "nano", root=runs)
    key_file = tmp_path / "key.bin"
    key_file.write_bytes(bytes(range(32)).hex().encode("ascii"))
    store = tmp_path / "store"
    sign_run(run, key_file=key_file, store=store)

    original = Path.read_bytes

    def deny(self: Path) -> bytes:
        if self == key_file:
            raise PermissionError("denied")
        return original(self)

    monkeypatch.setattr(Path, "read_bytes", deny)
    errors = verify_checkpoint(run, key_file=key_file, store=store)
    assert errors and any("cannot be verified" in error for error in errors)


def test_load_key_wraps_oserror(tmp_path: Path, monkeypatch) -> None:
    key_file = tmp_path / "key.bin"
    key_file.write_bytes(b"k" * 32)
    original = Path.read_bytes

    def deny(self: Path) -> bytes:
        if self == key_file:
            raise PermissionError("denied")
        return original(self)

    monkeypatch.setattr(Path, "read_bytes", deny)
    with pytest.raises(ConfigError, match="cannot read journal key file"):
        load_key(key_file)


def test_write_atomic_passes_parent_anchor(tmp_path: Path, monkeypatch) -> None:
    captured: dict = {}

    def fake_write(path, data, *, append=False, mode=0o644, anchor=None):
        captured["path"] = path
        captured["anchor"] = anchor

    monkeypatch.setattr(checkpoint_module, "write_bytes_nofollow", fake_write)
    target = tmp_path / "sub" / "store.json"
    target.parent.mkdir()
    checkpoint_module._write_atomic(target, {"a": 1}, 0o600)
    assert captured["anchor"] == target.parent


# =============================================================================
# STA-4-04 — backup brownfield roots, output symlinks, signature order, NaN
# =============================================================================

_BACKUP_KEY = b"k" * 32
_EXAMPLE = Path(__file__).resolve().parent.parent / "examples" / "nano-todo"


def _write_brownfield_intake(run_dir: Path) -> None:
    artifacts = run_dir / "artifacts"
    artifacts.mkdir(parents=True, exist_ok=True)
    sections = {
        "onboarding-plan.md": (
            "## 1. Исходное состояние",
            "## 2. Бэкап",
            "## 3. Восстановление",
            "## 4. Untouchable Paths",
        ),
        "restore-drill.md": (
            "## 1. Метод",
            "## 2. Команды",
            "## 3. Результат",
            "## 4. Вывод",
        ),
        "brownfield-audit.md": (
            "## 1. Границы скана",
            "## 2. Найденное",
            "## 3. Риски",
        ),
    }
    for name, headings in sections.items():
        body = "\n\n".join(f"{heading}\ntext" for heading in headings) + "\n"
        (artifacts / name).write_text(body, encoding="utf-8")


def test_sta4_04_brownfield_docs_and_readme_survive_backup_restore(
    tmp_path: Path, monkeypatch
) -> None:
    runs = tmp_path / "runs"
    run_dir, _state, _event = init_run(
        "bf-docs",
        "brownfield",
        root=runs,
        artifact_paths={
            "product_src": "src",
            "product_tests": "tests",
            "product_docs": "docs/guide.md",
            "product_readme": "README.md",
        },
    )
    _write_brownfield_intake(run_dir)
    (run_dir / "README.md").write_text("# Demo\n", encoding="utf-8")
    (run_dir / "docs").mkdir()
    (run_dir / "docs" / "guide.md").write_text("# Guide\n", encoding="utf-8")

    bundle = tmp_path / "bf-docs.backup"
    backup_module.create_backup("bf-docs", bundle, root=runs, key=_BACKUP_KEY)

    restored_root = tmp_path / "restored"
    backup_module.restore_bundle(bundle, root=restored_root, key=_BACKUP_KEY)
    restored = restored_root / "bf-docs"
    assert (restored / "README.md").read_text(encoding="utf-8") == "# Demo\n"
    assert (restored / "docs" / "guide.md").read_text(encoding="utf-8") == "# Guide\n"
    monkeypatch.setenv("FACTORY_ROOT", str(restored))
    assert verify_run(restored) == []


def test_sta4_04_create_backup_rejects_dotdot_and_symlinked_output_parent(
    tmp_path: Path,
) -> None:
    runs = tmp_path / "runs"
    runs.mkdir()
    init_run("run-01", "nano", root=runs)
    real = tmp_path / "real-output"
    real.mkdir()
    link = tmp_path / "link-output"
    try:
        link.symlink_to(real, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks unavailable")

    with pytest.raises(RunError, match="symlink"):
        backup_module.create_backup("run-01", link / "bundle", root=runs, key=_BACKUP_KEY)
    with pytest.raises(RunError, match="\\.\\."):
        backup_module.create_backup(
            "run-01", tmp_path / "a" / ".." / "bundle", root=runs, key=_BACKUP_KEY
        )


def test_sta4_04_verify_bundle_checks_signature_before_payload_hash(
    tmp_path: Path, monkeypatch
) -> None:
    runs = tmp_path / "runs"
    runs.mkdir()
    init_run("run-01", "nano", root=runs)
    bundle = tmp_path / "bundle"
    backup_module.create_backup("run-01", bundle, root=runs, key=_BACKUP_KEY)
    (bundle / backup_module.SIGNATURE).write_text("0" * 64 + "\n", encoding="utf-8")
    calls: list[Path] = []
    original = backup_module._sha256

    def counted(path: Path) -> str:
        calls.append(path)
        return original(path)

    monkeypatch.setattr(backup_module, "_sha256", counted)
    with pytest.raises(RunError, match="signature does not match"):
        backup_module.verify_bundle(bundle, key=_BACKUP_KEY)
    assert calls == []


def _signed_bundle(
    base: Path,
    members: dict[str, bytes],
    *,
    key: bytes = _BACKUP_KEY,
) -> Path:
    base.mkdir(parents=True, exist_ok=True)
    payload = base / backup_module.PAYLOAD
    with tarfile.open(payload, "w:gz") as tar:
        for name, data in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    manifest = {
        "format": backup_module.FORMAT,
        "run_id": "run-01",
        "payload_sha256": hashlib.sha256(payload.read_bytes()).hexdigest(),
        "file_count": len(members),
    }
    (base / backup_module.MANIFEST).write_text(json.dumps(manifest), encoding="utf-8")
    (base / backup_module.SIGNATURE).write_text(
        backup_module._signature(key, manifest) + "\n", encoding="utf-8"
    )
    return base


def test_sta4_04_verify_bundle_rejects_nan_manifest(tmp_path: Path) -> None:
    bundle = _signed_bundle(tmp_path / "bundle", {"x.txt": b"x"})
    (bundle / backup_module.MANIFEST).write_text(
        '{"format": "factory-backup-v1", "run_id": "run-01", '
        f'"payload_sha256": "{"a" * 64}", "file_count": NaN}}\n',
        encoding="utf-8",
    )
    with pytest.raises(RunError, match="not valid JSON"):
        backup_module.verify_bundle(bundle, key=_BACKUP_KEY)


def test_sta4_04_restore_bundle_rejects_nan_state(tmp_path: Path) -> None:
    bundle = _signed_bundle(
        tmp_path / "bundle",
        {"state.json": b'{"run_id": "run-01", "event_count": NaN}\n'},
    )
    restored = tmp_path / "restored"
    restored.mkdir()
    with pytest.raises(RunError, match="restored state.json is not valid JSON"):
        backup_module.restore_bundle(bundle, root=restored, key=_BACKUP_KEY)


def test_sta4_04_verify_bundle_rejects_windows_drive_member(tmp_path: Path) -> None:
    bundle = _signed_bundle(tmp_path / "bundle", {"C:evil.txt": b"x"})
    with pytest.raises(RunError, match="unsafe path"):
        backup_module.verify_bundle(bundle, key=_BACKUP_KEY)


# =============================================================================
# STA-4-05 — verify_run survives symlinked artifacts; root-helper uid/mode
# =============================================================================


def test_sta4_05_verify_run_reports_symlinked_artifact_without_crashing(
    tmp_path: Path, monkeypatch
) -> None:
    runs = tmp_path / "runs"
    runs.mkdir()
    run_dir = runs / "nano-todo"
    shutil.copytree(_EXAMPLE, run_dir)
    monkeypatch.setenv("FACTORY_ROOT", str(run_dir))
    spec = run_dir / "artifacts" / "spec.md"
    target = tmp_path / "spec-target.md"
    target.write_text(spec.read_text(encoding="utf-8"), encoding="utf-8")
    spec.unlink()
    try:
        spec.symlink_to(target)
    except OSError:
        pytest.skip("symlinks unavailable")
    errors = verify_run(run_dir)
    assert errors
    assert any("symlink" in error for error in errors), errors


POSIX_ONLY = pytest.mark.skipif(os.name != "posix", reason="POSIX-only semantics")



@POSIX_ONLY
def test_sta4_05_executor_boundary_errors_refuses_writable_helper(
    tmp_path: Path, monkeypatch
) -> None:
    helper = tmp_path / "factory-root-helper"
    helper.write_text(root_helper_module.render_helper_script(), encoding="utf-8")
    helper.chmod(0o777)
    monkeypatch.setattr(isolation, "HELPER_PATH", helper)
    monkeypatch.setattr(isolation, "LEGACY_POLKIT_RULE", tmp_path / "absent.rules")
    errors = verify_core._executor_boundary_errors()
    assert errors
    assert any("root-helper" in error for error in errors), errors


@pytest.mark.parametrize(
    ("uid", "extra_mode", "message"),
    [(0, 0o022, "group/world writable"), (1000, 0, "owned by root")],
)
def test_sta4_05_read_root_helper_checks_posix_owner_and_mode(
    tmp_path: Path, monkeypatch, uid: int, extra_mode: int, message: str
) -> None:
    if os.name != "posix":
        pytest.skip("POSIX ownership check")
    helper = tmp_path / "factory-root-helper"
    helper.write_text("echo hi\n", encoding="utf-8")
    real_fstat = os.fstat

    def fake_fstat(fd: int):
        info = real_fstat(fd)
        return os.stat_result(
            (
                info.st_mode | extra_mode,
                info.st_ino,
                info.st_dev,
                info.st_nlink,
                uid,
                0,
                info.st_size,
                info.st_atime,
                info.st_mtime,
                info.st_ctime,
            )
        )

    monkeypatch.setattr(verify_core.os, "fstat", fake_fstat)
    with pytest.raises(ValueError, match=message):
        verify_core._read_root_helper(helper, 1024)


# =============================================================================
# STA-4-08 — eval symlinks, seed TOCTOU, exec mode, baseline and checks
# =============================================================================


def _eval_case_dir(tmp_path: Path, name: str = "case") -> Path:
    case_dir = tmp_path / name
    case_dir.mkdir()
    (case_dir / "case.json").write_text(
        json.dumps(
            {
                "schema_version": "1.0.0",
                "id": name,
                "mode": "nano",
                "title": "symlink case",
                "max_steps": 5,
            }
        ),
        encoding="utf-8",
    )
    (case_dir / "idea.md").write_text("idea\n", encoding="utf-8")
    (case_dir / "expected.json").write_text(
        json.dumps({"schema_version": "1.0.0", "status": "complete"}),
        encoding="utf-8",
    )
    return case_dir


@pytest.mark.parametrize("part", ["case.json", "idea.md", "expected.json", "constraints.md"])
def test_sta4_08_load_case_rejects_symlinked_inputs(tmp_path: Path, part: str) -> None:
    case_dir = _eval_case_dir(tmp_path)
    target = tmp_path / "outside.txt"
    target.write_text("outside\n", encoding="utf-8")
    link = case_dir / part
    if link.exists() or link.is_symlink():
        link.unlink()
    try:
        link.symlink_to(target)
    except OSError:
        pytest.skip("symlinks unavailable")
    with pytest.raises(ConfigError, match="symlink"):
        load_case(case_dir)


def test_sta4_08_load_case_rejects_symlinked_directories(tmp_path: Path) -> None:
    real_checks = tmp_path / "real-checks"
    real_checks.mkdir()
    case_dir = _eval_case_dir(tmp_path)
    try:
        (case_dir / "checks").symlink_to(real_checks, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks unavailable")
    with pytest.raises(ConfigError, match="symlink"):
        load_case(case_dir)

    real_case = _eval_case_dir(tmp_path, "real-case")
    link = tmp_path / "linked-case"
    link.symlink_to(real_case, target_is_directory=True)
    with pytest.raises(ConfigError, match="symlink"):
        load_case(link)


@POSIX_ONLY
def test_sta4_08_seed_into_verifies_digest_and_preserves_exec_mode(
    tmp_path: Path,
) -> None:
    archive = tmp_path / "repo.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        info = tarfile.TarInfo("run.sh")
        data = b"#!/bin/sh\necho ok\n"
        info.size = len(data)
        info.mode = 0o755
        tar.addfile(info, io.BytesIO(data))
    case_dir = _eval_case_dir(tmp_path, "seeded")
    seed_dir = case_dir / "seed"
    seed_dir.mkdir()
    stored = seed_dir / "repo.tar.gz"
    shutil.copy2(archive, stored)
    manifest = {
        "schema_version": "1.0.0",
        "source": "https://example.invalid/repo",
        "commit": "0" * 40,
        "archive": "repo.tar.gz",
        "sha256": hashlib.sha256(stored.read_bytes()).hexdigest(),
        "require_git": False,
    }
    (seed_dir / "seed.json").write_text(json.dumps(manifest), encoding="utf-8")
    bundle = load_case(case_dir)
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    _seed_into(run_dir, bundle["seed"])
    assert stat.S_IMODE((run_dir / "run.sh").stat().st_mode) == 0o755

    replacement = tmp_path / "replacement.tar.gz"
    with tarfile.open(replacement, "w:gz") as tar:
        info = tarfile.TarInfo("Cargo.toml")
        data = b'[package]\nname = "demo"\n'
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    shutil.copy2(replacement, stored)
    with pytest.raises(ConfigError, match="sha256 mismatch"):
        _seed_into(run_dir, bundle["seed"])


def test_sta4_08_seed_into_rejects_symlinked_archive(tmp_path: Path) -> None:
    archive = tmp_path / "repo.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        info = tarfile.TarInfo("Cargo.toml")
        data = b"x\n"
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    link = tmp_path / "link.tar.gz"
    try:
        link.symlink_to(archive)
    except OSError:
        pytest.skip("symlinks unavailable")
    seed = {
        "archive": link,
        "manifest": {"sha256": hashlib.sha256(archive.read_bytes()).hexdigest()},
    }
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    with pytest.raises(ConfigError, match="symlink"):
        _seed_into(run_dir, seed)


def test_sta4_08_baseline_paths_reject_symlink_and_dotdot(tmp_path: Path) -> None:
    target = tmp_path / "real.json"
    target.write_text("{}", encoding="utf-8")
    link = tmp_path / "baseline.json"
    try:
        link.symlink_to(target)
    except OSError:
        pytest.skip("symlinks unavailable")
    with pytest.raises(ConfigError, match="symlink"):
        _load_baseline(link)
    with pytest.raises(ConfigError, match="symlink"):
        write_baseline(link, [])
    traversal = tmp_path / "sub" / ".." / "baseline.json"
    with pytest.raises(ConfigError, match="\\.\\."):
        _load_baseline(traversal)
    with pytest.raises(ConfigError, match="\\.\\."):
        write_baseline(traversal, [])


def test_sta4_08_run_checks_rejects_symlinked_roots(tmp_path: Path) -> None:
    checks = tmp_path / "checks"
    checks.mkdir()
    link = tmp_path / "checks-link"
    try:
        link.symlink_to(checks, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks unavailable")
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    with pytest.raises(ConfigError, match="symlink"):
        _run_checks(run_dir, link)

    real_target = tmp_path / "real-checks-target"
    real_target.mkdir()
    (run_dir / "checks").symlink_to(real_target, target_is_directory=True)
    with pytest.raises(ConfigError, match="symlink"):
        _run_checks(run_dir, checks)


def test_sta4_08_artifact_errors_directory_skips_symlinks_and_pyc(tmp_path: Path) -> None:
    run, state, _event = init_run("run-01", "nano", root=tmp_path)
    src = run / "product" / "src"
    src.mkdir(parents=True, exist_ok=True)
    (src / "stale.pyc").write_bytes(b"x")
    outside = tmp_path / "outside.py"
    outside.write_text("x = 1\n", encoding="utf-8")
    try:
        (src / "link.py").symlink_to(outside)
    except OSError:
        pytest.skip("symlinks unavailable")
    errors = _artifact_errors(
        run, state, {"artifacts": ["product_src"]}, load_artifacts()
    )
    assert any("directory artifact is empty" in error for error in errors), errors


# =============================================================================
# STA-4-09 — trace path checks, symlinks and UTF-8 errors
# =============================================================================


def test_sta4_09_reference_path_rejects_traversal_absolute_nul_and_drive(
    tmp_path: Path,
) -> None:
    run, _state, _event = init_run("run-01", "nano", root=tmp_path)
    tests = run / "product" / "tests"
    tests.mkdir(parents=True, exist_ok=True)
    (tests / "test_a.py").write_text("def test_a():\n    pass\n", encoding="utf-8")
    for reference in (
        "product/tests/sub/../test_a.py",
        str(tests / "test_a.py"),
        "product/tests/a\x00.py",
        "product\\tests\\test_a.py",
        "C:product/tests/test_a.py",
    ):
        assert _test_problem(run, reference) is not None, reference


def test_sta4_09_load_traceability_rejects_symlink(tmp_path: Path) -> None:
    run, _state, _event = init_run("run-01", "nano", root=tmp_path)
    artifacts = run / "artifacts"
    artifacts.mkdir(parents=True, exist_ok=True)
    target = tmp_path / "trace.json"
    target.write_text(
        json.dumps(
            {
                "schema_version": "1.0.0",
                "requirements": {
                    "REQ-001": {
                        "spec": "x",
                        "tasks": [],
                        "tests": [],
                        "acceptance": "x",
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    try:
        (artifacts / "traceability.json").symlink_to(target)
    except OSError:
        pytest.skip("symlinks unavailable")
    with pytest.raises(RunError, match="symlink"):
        load_traceability(run)


def test_sta4_09_build_matrix_rejects_bad_spec_utf8(tmp_path: Path) -> None:
    run, _state, _event = init_run("run-01", "nano", root=tmp_path)
    artifacts = run / "artifacts"
    artifacts.mkdir(parents=True, exist_ok=True)
    (artifacts / "spec.md").write_bytes(b"\xff\xfe\x00bad")
    with pytest.raises(RunError):
        build_matrix(run)


def _write_minimal_traceability(run: Path) -> None:
    artifacts = run / "artifacts"
    artifacts.mkdir(parents=True, exist_ok=True)
    (artifacts / "spec.md").write_text("REQ-001\n", encoding="utf-8")
    (artifacts / "traceability.json").write_text(
        json.dumps(
            {
                "schema_version": "1.0.0",
                "requirements": {
                    "REQ-001": {
                        "spec": "x",
                        "tasks": [],
                        "tests": [],
                        "acceptance": "x",
                    }
                },
            }
        ),
        encoding="utf-8",
    )


def test_sta4_09_build_matrix_rejects_symlinked_acceptance(tmp_path: Path) -> None:
    run, _state, _event = init_run("run-01", "nano", root=tmp_path)
    _write_minimal_traceability(run)
    target = tmp_path / "acceptance.md"
    target.write_text("# Acceptance\n", encoding="utf-8")
    try:
        (run / "artifacts" / "acceptance.md").symlink_to(target)
    except OSError:
        pytest.skip("symlinks unavailable")
    with pytest.raises(RunError, match="symlink"):
        build_matrix(run)


# =============================================================================
# STA-4-10 — MCP verify diagnostics, strict JSON-RPC, reliability FAIL
# =============================================================================


def test_sta4_10_tool_verify_keeps_errors_when_checkpoint_state_fails(
    tmp_path: Path, monkeypatch
) -> None:
    runs = tmp_path / "runs"
    runs.mkdir()
    run_dir = runs / "nano-todo"
    shutil.copytree(_EXAMPLE, run_dir)
    monkeypatch.setenv("FACTORY_ROOT", str(run_dir))
    checkpoint_dir = tmp_path / "checkpoints"
    checkpoint_dir.mkdir()
    (checkpoint_dir / "nano-todo.json").write_text("not json\n", encoding="utf-8")
    monkeypatch.setenv("FACTORY_CHECKPOINT_DIR", str(checkpoint_dir))
    spec = run_dir / "artifacts" / "spec.md"
    spec.write_text(spec.read_text(encoding="utf-8") + "\ntampered\n", encoding="utf-8")

    envelope = mcp_server._tool_verify({"run_id": "nano-todo"}, str(runs))
    assert envelope["ok"] is False
    assert envelope["details"]["checkpoint"]["status"] == "error"
    assert any("checkpoint" in error for error in envelope["errors"])
    assert any("tampered" in error for error in envelope["errors"]), envelope["errors"]


def test_sta4_10_serve_rejects_nan_and_writes_strict_json() -> None:
    stream_in = io.StringIO('{"jsonrpc": "2.0", "id": NaN, "method": "ping"}\n')
    stream_out = io.StringIO()
    mcp_server.serve(stream_in, stream_out)
    text = stream_out.getvalue().strip()
    assert text

    def reject(token: str):
        raise ValueError(token)

    response = json.loads(text, parse_constant=reject)
    assert response["error"]["code"] == -32700
    assert response["id"] is None


def test_sta4_10_reliability_tampered_artifact_escalates_to_fail(
    tmp_path: Path, monkeypatch
) -> None:
    runs = tmp_path / "runs"
    runs.mkdir()
    run_dir = runs / "nano-todo"
    shutil.copytree(_EXAMPLE, run_dir)
    monkeypatch.setenv("FACTORY_ROOT", str(run_dir))
    monkeypatch.setenv("FACTORY_CHECKPOINT_DIR", str(tmp_path / "checkpoints"))
    clean = reliability_check("nano-todo", root=runs)
    assert clean["overall_status"] == "PASS"
    spec = run_dir / "artifacts" / "spec.md"
    spec.write_text(spec.read_text(encoding="utf-8") + "\ntampered\n", encoding="utf-8")
    report = reliability_check("nano-todo", root=runs)
    assert report["overall_status"] == "FAIL"
    assert "escalate" in report["next_recommended_action"]


def test_sta4_10_reliability_symlinked_current_artifact_is_schema_fail(
    tmp_path: Path, monkeypatch
) -> None:
    run, _state, _event = init_run("run-01", "nano", root=tmp_path)
    monkeypatch.setenv("FACTORY_CHECKPOINT_DIR", str(tmp_path / "checkpoints"))
    artifacts = run / "artifacts"
    artifacts.mkdir(parents=True, exist_ok=True)
    target = tmp_path / "outside.md"
    target.write_text("# Brief\n", encoding="utf-8")
    try:
        (artifacts / "interview-brief.md").symlink_to(target)
    except OSError:
        pytest.skip("symlinks unavailable")

    result = reliability_check("run-01", root=tmp_path)
    schema = next(check for check in result["checks"] if check["name"] == "schema_valid")
    assert schema["status"] == "FAIL"
    assert "symlink" in schema["details"]
