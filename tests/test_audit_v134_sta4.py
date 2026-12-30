"""Regression tests for Wave 2 Batch 4 findings (STA-4-01 .. STA-4-03, 06, 07)."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from conftest import verification_report_text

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
from factory.engine import init_run
from factory.errors import ConfigError, JournalError, RunError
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
from factory.runtime.base import RuntimeFailure
from factory.runtime.loop import _writable_entries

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
