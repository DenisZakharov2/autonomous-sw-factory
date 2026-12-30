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
from factory.errors import ConfigError, RunError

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
    if os.name != "nt":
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

    def fake_run(argv, run_dir, timeout=None, cwd=None):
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


def _signed_run(tmp_path, monkeypatch):
    from factory.checkpoint import sign_run
    from factory.engine import init_run

    runs = tmp_path / "runs"
    runs.mkdir(parents=True)
    run_dir, _state, _event = init_run("run-01", "nano", root=runs)
    key_file = tmp_path / "journal.key"
    key_file.write_bytes(bytes(range(32)).hex().encode("ascii"))
    store = tmp_path / "store"
    sign_run(run_dir, key_file=key_file, store=store)
    return run_dir, key_file, store


def test_sta08_checkpoint_state_is_read_only_without_run_lock(tmp_path, monkeypatch):
    from factory import checkpoint

    run_dir, _key_file, store = _signed_run(tmp_path, monkeypatch)

    def forbidden(_path):
        raise AssertionError("checkpoint_state must not take the write lock")

    monkeypatch.setattr(checkpoint, "run_lock", forbidden)
    assert checkpoint.checkpoint_state(run_dir, store)["status"] == "signed"


def test_sta08_missing_run_copy_is_an_error(tmp_path, monkeypatch):
    from factory.checkpoint import checkpoint_state, verify_checkpoint

    run_dir, key_file, store = _signed_run(tmp_path, monkeypatch)
    (run_dir / "checkpoint.json").unlink()
    state = checkpoint_state(run_dir, store)
    assert state.get("run_copy_missing") is True
    errors = verify_checkpoint(run_dir, key_file=key_file, store=store)
    assert any("missing" in error for error in errors)


def test_sta08_verify_checkpoint_reports_broken_store_and_journal(tmp_path, monkeypatch):
    from factory.checkpoint import verify_checkpoint

    run_dir, key_file, store = _signed_run(tmp_path, monkeypatch)
    (store / "run-01.json").write_text("{broken", encoding="utf-8")
    errors = verify_checkpoint(run_dir, key_file=key_file, store=store)
    assert errors and "cannot be read" in errors[0]

    run_dir2, key_file2, store2 = _signed_run(tmp_path / "second", monkeypatch)
    with (run_dir2 / "blackbox.jsonl").open("a", encoding="utf-8") as handle:
        handle.write("not json\n")
    errors = verify_checkpoint(run_dir2, key_file=key_file2, store=store2)
    assert errors and "cannot be read" in errors[0]


def test_sta08_store_path_validates_run_id(tmp_path):
    from factory.checkpoint import store_path

    with pytest.raises(RunError):
        store_path("../escape", tmp_path)


def _issue(number: int, title: str, path: str = "app/src"):
    return {
        "number": number,
        "title": title,
        "body": "REQ-001",
        "labels": [{"name": f"path:{path}"}],
        "url": f"https://github.com/o/r/issues/{number}",
        "state": "OPEN",
    }


def test_sta09_deliverable_skeleton_matches_artifact_sections(tmp_path):
    from factory.artifacts import validate_markdown
    from factory.engine import init_run
    from factory.gh_import import import_issues
    from factory.state import load_state, save_state

    run_dir, _state, _event = init_run("run-01", "brownfield", root=tmp_path)
    state = load_state(run_dir)
    state["restore_drill_passed"] = True
    save_state(run_dir, state)
    import_issues("run-01", [_issue(1, "Задача")], root=tmp_path)
    deliverable = run_dir / "tasks" / "TASK-GH-1" / "deliverable.md"
    errors = validate_markdown(
        deliverable,
        ["## 1. Что сделано", "## 2. REQ", "## 3. Проверка", "## 4. Diff"],
    )
    assert errors == []


def test_sta09_reimport_reports_only_changed_pending_tasks(tmp_path):
    from factory.engine import init_run
    from factory.gh_import import import_issues
    from factory.state import load_state, save_state

    run_dir, _state, _event = init_run("run-01", "brownfield", root=tmp_path)
    state = load_state(run_dir)
    state["restore_drill_passed"] = True
    save_state(run_dir, state)
    first = import_issues("run-01", [_issue(1, "Задача")], root=tmp_path)
    assert first["updated"] == []
    meta_path = run_dir / "tasks" / "TASK-GH-1" / "meta.json"
    before = meta_path.read_text(encoding="utf-8")

    same = import_issues("run-01", [_issue(1, "Задача")], root=tmp_path)
    assert same["updated"] == []
    assert meta_path.read_text(encoding="utf-8") == before

    changed = import_issues("run-01", [_issue(1, "Задача (правка)")], root=tmp_path)
    assert changed["updated"] == ["TASK-GH-1"]

    state = load_state(run_dir)
    state["tasks"]["TASK-GH-1"]["status"] = "in_progress"
    save_state(run_dir, state)
    meta_locked = meta_path.read_text(encoding="utf-8")
    skipped = import_issues(
        "run-01", [_issue(1, "Задача (правка 2)")], root=tmp_path
    )
    assert skipped["updated"] == []
    assert meta_path.read_text(encoding="utf-8") == meta_locked


def test_sta09_fetch_gh_issues_uses_safe_decoding_and_timeout():
    import subprocess

    from factory.gh_import import fetch_gh_issues

    seen = {}

    def runner(command, **kwargs):
        seen.update(kwargs)
        return subprocess.CompletedProcess(command, 0, stdout="[]", stderr="")

    fetch_gh_issues("o/r", runner=runner)
    assert seen["timeout"] == 60
    assert seen["encoding"] == "utf-8"
    assert "errors" not in seen  # strict UTF-8: invalid output is refused, not replaced

    def bad_runner(command, **kwargs):  # noqa: ARG001
        raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")

    with pytest.raises(RunError, match="UTF-8"):
        fetch_gh_issues("o/r", runner=bad_runner)


def test_sta09_load_issues_file_refuses_symlink(tmp_path):
    from factory.gh_import import load_issues_file

    target = tmp_path / "real.json"
    target.write_text("[]", encoding="utf-8")
    link = tmp_path / "link.json"
    try:
        link.symlink_to(target)
    except OSError:
        pytest.skip("symlinks unavailable")
    with pytest.raises(RunError, match="symlink"):
        load_issues_file(link)


def test_sta10_field_value_stops_at_the_next_field():
    from factory.artifacts import _field_value

    block = "- Команда: \n- Вывод:\n\n```\nran tests\n```\n"
    assert _field_value(block, "Команда") == (True, "")
    assert _field_value(block, "Вывод") == (True, "ran tests")


def test_sta10_verify_command_requires_explicit_factory_verify():
    from factory.artifacts import VERIFY_COMMAND_RE

    assert VERIFY_COMMAND_RE.search("factory verify --run-id r --stage s4_build")
    assert VERIFY_COMMAND_RE.search(".venv/bin/factory verify --run-id r")
    assert not VERIFY_COMMAND_RE.search("echo verify")
    assert not VERIFY_COMMAND_RE.search("pytest -k verify")
    assert not VERIFY_COMMAND_RE.search("echo factory verify")


def test_sta10_acceptance_requires_exact_pass_status(tmp_path):
    from factory.artifacts import validate_acceptance

    (tmp_path / "artifacts").mkdir()
    (tmp_path / "artifacts" / "spec.md").write_text("REQ-001\n", encoding="utf-8")
    acceptance = tmp_path / "artifacts" / "acceptance.md"
    acceptance.write_text(
        "# Acceptance\n## 1. Матрица приёмки\n"
        "| REQ | Критерий | Доказательство | Статус |\n"
        "| :--- | :--- | :--- | :--- |\n"
        "| `REQ-001` | x | y | `NOT PASS` |\n",
        encoding="utf-8",
    )
    errors = validate_acceptance(tmp_path)
    assert any("lacks an explicit PASS row for REQ-001" in error for error in errors)


def test_sta10_traceability_uses_exact_task_ids(tmp_path):
    from factory.artifacts import validate_plan
    from factory.trace import build_matrix

    (tmp_path / "artifacts").mkdir()
    (tmp_path / "artifacts" / "spec.md").write_text("REQ-001\n", encoding="utf-8")
    (tmp_path / "artifacts" / "plan.md").write_text(
        "## 1. Задачи\n"
        "| `task_id` | Роль | `REQ` | `depends_on` | `Allowed Files` | Команда проверки |\n"
        "| :--- | :--- | :--- | :--- | :--- | :--- |\n"
        "| `TASK-10` | role | `REQ-001` | `-` | `product/src/x.py` | `true` |\n",
        encoding="utf-8",
    )
    (tmp_path / "artifacts" / "traceability.json").write_text(
        json.dumps(
            {
                "schema_version": "1.0.0",
                "requirements": {
                    "REQ-001": {
                        "spec": "artifacts/spec.md#REQ-001",
                        "tasks": ["TASK-1"],
                        "tests": [],
                        "acceptance": "A-1",
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    errors = validate_plan(tmp_path)
    assert any("task TASK-1 does not exist" in error for error in errors)
    (tmp_path / "product" / "tests").mkdir(parents=True)
    matrix = build_matrix(tmp_path)
    assert matrix["requirements"][0]["tasks_ok"] is False


def test_sta10_directory_artifact_ignores_pycache(tmp_path):
    from factory.artifacts import validate_artifact

    run_dir = tmp_path / "run-01"
    cache = run_dir / "product" / "src" / "__pycache__"
    cache.mkdir(parents=True)
    (cache / "x.pyc").write_bytes(b"x")
    errors = validate_artifact(
        run_dir,
        {"path": "product/src/", "directory": True, "id": "product_src"},
    )
    assert any("directory is empty" in error for error in errors)


def _run_at_stage(tmp_path, stage_id):
    from factory.config import load_pipeline
    from factory.engine import init_run
    from factory.state import load_state, save_state

    runs = tmp_path / "runs"
    runs.mkdir(parents=True, exist_ok=True)
    run_dir, _state, _event = init_run("run-01", "nano", root=runs)
    state = load_state(run_dir)
    for stage in load_pipeline()["stages"]:
        if stage["id"] == stage_id:
            state["stage_status"][stage_id] = "in_progress"
            state["current_stage"] = stage_id
            break
        state["stage_status"][stage["id"]] = "accepted"
        state["gate_status"][stage["gate"]["id"]]["status"] = "approved"
    save_state(run_dir, state)
    return run_dir


def test_sta11_budget_block_not_poisoned_by_a_null_row(tmp_path, monkeypatch):
    from factory.reliability import budget_block
    from factory.runtime.usage import UsageLedger

    run_dir = _run_at_stage(tmp_path, "s4_build")
    monkeypatch.setenv("FACTORY_RUNS_ROOT", str(run_dir.parent))
    ledger = UsageLedger(run_dir / "runtime" / "usage.jsonl")
    ledger.append(
        {"tokens_total": 7_000_000, "usd": 5.9, "seconds": 60.0, "stage": "s4_build"}
    )
    ledger.append({"tokens_total": None, "usd": None, "seconds": None, "stage": "s4_build"})
    block = budget_block("run-01", root=run_dir.parent)
    assert block["tokens_spent"] == 7_000_000
    assert block["alert"] == "budget_low"


def test_sta11_per_task_requires_every_task_deliverable(tmp_path, monkeypatch):
    from factory.reliability import reliability_check
    from factory.state import load_state, save_state

    run_dir = _run_at_stage(tmp_path, "s4_build")
    state = load_state(run_dir)
    for task_id in ("TASK-001", "TASK-002"):
        state["tasks"][task_id] = {
            "task_id": task_id,
            "stage": "s4_build",
            "owner": "12-fullstack-developer",
            "reqs": ["REQ-001"],
            "allowed_files": [],
            "deps": [],
            "status": "pending",
            "attempts": 0,
            "artifacts": [],
            "lease": None,
        }
    save_state(run_dir, state)
    deliverable = run_dir / "tasks" / "TASK-001" / "deliverable.md"
    deliverable.parent.mkdir(parents=True, exist_ok=True)
    deliverable.write_text(
        "# TASK-001\n## 1. Что сделано\n\n- x\n## 2. REQ\n\nREQ-001\n"
        "## 3. Проверка\n\n- команда: true\n- exit_code: 0\n## 4. Diff\n\n- x\n",
        encoding="utf-8",
    )
    result = reliability_check("run-01", root=run_dir.parent)
    present = next(c for c in result["checks"] if c["name"] == "artifacts_present")
    assert "deliverable" in present["details"]


def test_sta11_reliability_runs_acceptance_and_verification_validators(tmp_path):
    from factory.reliability import reliability_check

    run_dir = _run_at_stage(tmp_path, "s5_acceptance")
    (run_dir / "artifacts").mkdir(exist_ok=True)
    (run_dir / "artifacts" / "spec.md").write_text("REQ-001\n", encoding="utf-8")
    (run_dir / "artifacts" / "acceptance.md").write_text(
        "# Acceptance\n## 1. Матрица приёмки\n"
        "| REQ | Критерий | Доказательство | Статус |\n"
        "| :--- | :--- | :--- | :--- |\n"
        "| `REQ-001` | x | y | `NOT PASS` |\n"
        "## 2. Дефекты\n\n| ID | Severity | Описание | Статус |\n"
        "| :--- | :--- | :--- | :--- |\n",
        encoding="utf-8",
    )
    result = reliability_check("run-01", root=run_dir.parent)
    schema = next(c for c in result["checks"] if c["name"] == "schema_valid")
    assert schema["status"] == "FAIL"
    assert "explicit PASS" in schema["details"]

    report = run_dir / "artifacts" / "verification" / "s5_acceptance" / "verification.md"
    report.parent.mkdir(parents=True, exist_ok=True)
    checks = ""
    for number in (1, 2, 3):
        checks += (
            f"### Проверка {number}\n"
            "- Команда: `pytest -q`\n"
            "- Код возврата: 0\n"
            "- Вывод: `ok`\n\n"
        )
    report.write_text(
        "# Verification\n## 1. Проверено\n\n- x\n\n## 2. Проверки\n\n"
        + checks
        + "## 3. Вердикт\n\nВердикт: PASS\n",
        encoding="utf-8",
    )
    result = reliability_check("run-01", root=run_dir.parent)
    schema = next(c for c in result["checks"] if c["name"] == "schema_valid")
    assert schema["status"] == "FAIL"
    assert "factory verify" in schema["details"]


def test_sta12_pinning_rejects_missing_root_files_and_symlinks(tmp_path):
    from factory.pinning import build_lock, check_lock, pinned_files, write_lock

    root = tmp_path / "pkg"
    (root / "roles").mkdir(parents=True)
    (root / "templates").mkdir()
    (root / "schemas").mkdir()
    for name in ("pipeline.yaml", "artifacts.yaml", "budget.yaml"):
        (root / name).write_text("x: 1\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="missing pinned pipeline file"):
        pinned_files(root)
    (root / "models.yaml").write_text("tiers: {}\n", encoding="utf-8")

    real = tmp_path / "real.lock"
    real.write_text("{}\n", encoding="utf-8")
    link = tmp_path / "link.lock"
    try:
        link.symlink_to(real)
    except OSError:
        pytest.skip("symlinks unavailable")
    data = build_lock(root)
    with pytest.raises(ConfigError, match="symlink"):
        write_lock(link, data)
    result = check_lock(root, lock_path=link)
    assert result["status"] == "invalid"
    assert "symlink" in result["problems"][0]


def test_sta13_reject_task_checks_status_and_pause_policy(tmp_path, monkeypatch):
    from factory.engine import init_run
    from factory.state import get_task, load_state, reject_task

    run_dir, _state, _event = init_run("run-01", "nano", root=tmp_path)
    state = load_state(run_dir)
    state["tasks"]["TASK-001"] = {
        "task_id": "TASK-001",
        "stage": "s4_build",
        "owner": "12-fullstack-developer",
        "reqs": ["REQ-001"],
        "allowed_files": [],
        "deps": [],
        "status": "pending",
        "attempts": 0,
        "artifacts": [],
        "lease": None,
    }
    with pytest.raises(RunError, match="only a task in progress or review"):
        reject_task(state, "TASK-001", "not started")
    state["tasks"]["TASK-001"]["status"] = "in_progress"
    monkeypatch.setattr(
        "factory.state.load_budget",
        lambda: {"default_max_attempts": 1, "on_attempts_exhausted": "pause"},
    )
    reject_task(state, "TASK-001", "exhausted")
    assert get_task(state, "TASK-001")["status"] == "blocked"


def test_sta13_check_allowed_files_rejects_symlinks_and_escapes(tmp_path):
    from factory.state import check_allowed_files

    run_dir = tmp_path / "run-01"
    (run_dir / "product" / "src").mkdir(parents=True)
    outside = tmp_path / "secret.txt"
    outside.write_text("x", encoding="utf-8")
    try:
        (run_dir / "product" / "src" / "link.py").symlink_to(outside)
    except OSError:
        pytest.skip("symlinks unavailable")
    task = {"task_id": "TASK-001", "allowed_files": ["product/src"]}
    with pytest.raises(RunError, match="symlink"):
        check_allowed_files(task, ["product/src/link.py"], run_dir)
    with pytest.raises(RunError):
        check_allowed_files(task, ["../secret.txt"], run_dir)


def test_sta13_stage_gate_fallback_keeps_gate_options():
    from factory.state import stage_gate

    state = {"gate_status": {}}
    stage = {
        "id": "s00_intake",
        "gate": {
            "id": "gate_s00",
            "approvers": ["human"],
            "required_approvals": 1,
            "external_webhook": "https://example.invalid/hook",
            "approval_ttl_seconds": 900,
        },
    }
    gate = stage_gate(state, stage)
    assert gate["external_webhook"] == "https://example.invalid/hook"
    assert gate["approval_ttl_seconds"] == 900


def test_sta14_stage_durations_include_risk_acceptance_in_journal_order():
    from factory.metrics import _stage_durations

    events = [
        {"event_type": "INIT", "timestamp_utc": "2026-01-01T00:00:00Z", "verdict": {"status": "INIT_OK"}},
        {
            "event_type": "GATE_DECISION",
            "stage": "s1_spec",
            "timestamp_utc": "2026-01-01T00:10:00Z",
            "verdict": {"status": "PASS"},
        },
        {
            "event_type": "RISK_ACCEPTANCE",
            "stage": "s3_plan",
            "timestamp_utc": "2026-01-01T00:20:00Z",
            "verdict": {"status": "ACCEPTED_RISK"},
        },
    ]
    assert _stage_durations(events) == [10.0, 10.0]


def test_sta14_first_pass_rate_counts_journal_rework(tmp_path):
    from factory.engine import init_run
    from factory.journal import append_event
    from factory.metrics import compute_metrics
    from factory.state import load_state, save_state

    run_dir, _state, _event = init_run("run-01", "nano", root=tmp_path)
    append_event(
        run_dir,
        stage="s4_build",
        task_id="TASK-001",
        role="02-independent-verifier",
        event_type="REWORK",
        why="failed verification",
        for_what="TASK-001",
        action="reject",
        verdict_status="FAIL",
        verified_by="02-independent-verifier",
        evidence=["tests failed"],
        reason_code="TASK_REJECTED",
    )
    append_event(
        run_dir,
        stage="s4_build",
        task_id="TASK-001",
        role="00-orchestrator",
        event_type="TASK_RESET",
        why="human reset attempts",
        for_what="TASK-001",
        action="reset",
        verdict_status="DRAFT",
        verified_by="00-orchestrator",
    )
    state = load_state(run_dir)
    state["tasks"]["TASK-001"] = {
        "task_id": "TASK-001",
        "stage": "s4_build",
        "owner": "12-fullstack-developer",
        "reqs": ["REQ-001"],
        "allowed_files": [],
        "deps": [],
        "status": "accepted",
        "attempts": 0,
        "artifacts": [],
        "lease": None,
    }
    save_state(run_dir, state)
    metrics = compute_metrics(run_dir)
    assert metrics["first_pass_rate"] == 0.0


def test_sta14_compare_empty_usage_and_excluded_trees(tmp_path, monkeypatch):
    from factory.compare import artifact_hashes, compare_runs
    from factory.engine import init_run

    monkeypatch.setenv("FACTORY_ROOT", str(tmp_path))
    runs = tmp_path / "runs"
    init_run("left", "nano", root=runs)
    init_run("right", "nano", root=runs)
    (runs / "left" / ".git").mkdir()
    (runs / "left" / ".git" / "config").write_text("x", encoding="utf-8")
    (runs / "left" / "backups").mkdir(exist_ok=True)
    (runs / "left" / "backups" / "old.tar.gz").write_text("x", encoding="utf-8")
    hashes = artifact_hashes(runs / "left")
    assert ".git/config" not in hashes
    assert "backups/old.tar.gz" not in hashes
    report = compare_runs("left", "right", root=runs)
    for key in ("seconds", "tokens", "tokens_billable", "usd", "api_calls"):
        assert report["totals"][key]["left"] is None
    assert report["totals"]["steps"]["left"] == 0


def test_sta15_retrieval_keeps_custom_index_and_fixes_end_line(tmp_path, monkeypatch):
    from factory import retrieval
    from factory.errors import JournalError

    index_dir = tmp_path / "idx"
    index_dir.mkdir()
    stale = {
        "root": str(tmp_path / "old-root"),
        "chunks": [
            {
                "path": "doc.md",
                "start_line": 1,
                "end_line": 2,
                "text": "factory token",
                "tokens": ["factory", "token"],
            }
        ],
        "df": {"factory": 1, "token": 1},
        "avgdl": 2.0,
        "doc_lens": [2],
    }
    (index_dir / "index.json").write_text(json.dumps(stale), encoding="utf-8")
    built = []
    real_build = retrieval.build_index
    monkeypatch.setattr(retrieval, "build_index", lambda *a, **k: built.append((a, k)))
    results = retrieval.retrieve("factory", index_dir=index_dir)
    assert results and results[0]["path"] == "doc.md"
    assert built == []

    retrieval.retrieve("factory", index_dir=index_dir, root=tmp_path / "new-root")
    assert len(built) == 1
    monkeypatch.setattr(retrieval, "build_index", real_build)

    root = tmp_path / "repo"
    root.mkdir()
    source = root / "a.md"
    source.write_text("line1\nline2\nline3\n", encoding="utf-8")
    monkeypatch.setattr(retrieval, "_tracked_files", lambda _root: [source])
    info = retrieval.build_index(root, index_dir=tmp_path / "idx2")
    data = json.loads((tmp_path / "idx2" / "index.json").read_text(encoding="utf-8"))
    assert info["chunks"] == 1
    assert data["chunks"][0]["start_line"] == 1
    assert data["chunks"][0]["end_line"] == 3

    target = tmp_path / "outside.json"
    target.write_text("x", encoding="utf-8")
    link_dir = tmp_path / "linkidx"
    link_dir.mkdir()
    if not hasattr(os, "O_NOFOLLOW"):
        pytest.skip("O_NOFOLLOW unavailable on this platform")
    try:
        (link_dir / "index.json").symlink_to(target)
    except OSError:
        pytest.skip("symlinks unavailable")
    with pytest.raises(JournalError):
        retrieval.build_index(root, index_dir=link_dir)


def test_sta15_knowledge_rebuilds_on_root_change_and_skips_symlinks(tmp_path):
    from factory.errors import JournalError
    from factory.knowledge import build_knowledge_index, collect_entries, search_lessons

    def lessons(root, run_id, text):
        path = root / run_id / "artifacts" / "lessons-learned.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            "## 1. Что сработало\n- " + text + "\n", encoding="utf-8"
        )

    root_a = tmp_path / "runs-a"
    root_b = tmp_path / "runs-b"
    lessons(root_a, "run-a", "alpha lesson")
    lessons(root_b, "run-b", "beta lesson")
    index = tmp_path / "index.jsonl"
    build_knowledge_index(root_a, index)
    assert search_lessons("alpha", root=root_a, index_path=index)

    hits = search_lessons("beta", root=root_b, index_path=index)
    assert hits and hits[0]["run_id"] == "run-b"

    outside = tmp_path / "outside-run"
    lessons(outside, "run-x", "leaked lesson")
    try:
        (root_b / "link-run").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks unavailable")
    entries, _scanned = collect_entries(root_b)
    assert all("leaked" not in entry["text"] for entry in entries)

    target = tmp_path / "outside-index.jsonl"
    target.write_text("keep\n", encoding="utf-8")
    link = tmp_path / "link-index.jsonl"
    if not hasattr(os, "O_NOFOLLOW"):
        pytest.skip("O_NOFOLLOW unavailable on this platform")
    link.symlink_to(target)
    with pytest.raises(JournalError):
        build_knowledge_index(root_b, link)


def test_sta16_observability_appends_under_lock_without_touch(tmp_path, monkeypatch):
    from factory import observability
    from factory.observability import SpanRecorder, record_span

    used = []

    @contextlib.contextmanager
    def fake_lock(path):
        used.append(path)
        yield

    monkeypatch.setattr(observability, "_locked", fake_lock)
    path = tmp_path / "spans.jsonl"
    recorder = SpanRecorder(path)
    with record_span(recorder, "factory.test"):
        pass
    assert path.is_file()
    assert json.loads(path.read_text(encoding="utf-8").splitlines()[0])["name"] == "factory.test"
    assert used == [path.with_name(path.name + ".lock")]


def test_sta17_human_approver_and_mode_roles_with_plugins(tmp_path, monkeypatch):
    import yaml

    from factory.config import is_human_approver, mode_roles

    assert is_human_approver("human")
    assert is_human_approver("human:alice_1-x")
    assert not is_human_approver("human:")
    assert not is_human_approver("human:a|b")
    assert not is_human_approver("human:a:b")

    plugins = tmp_path / "plugins"
    plugin_dir = plugins / "helper"
    (plugin_dir / "roles").mkdir(parents=True)
    (plugin_dir / "plugin.yaml").write_text(
        yaml.safe_dump(
            {
                "name": "helper",
                "roles": [{"id": "90-helper", "card": "roles/90-helper.md"}],
            }
        ),
        encoding="utf-8",
    )
    (plugin_dir / "roles" / "90-helper.md").write_text("# Helper\n", encoding="utf-8")
    monkeypatch.setenv("FACTORY_PLUGINS_DIR", str(plugins))
    pipeline = {"modes": {"enterprise": {"roles": ["*"]}}, "stages": []}
    roles = mode_roles(pipeline, "enterprise")
    assert "00-orchestrator" in roles
    assert "90-helper" in roles


def test_sta18_rust_multiline_attributes_are_supported():
    from factory.trace import _rust_test_attribute

    multiline = (
        "#[test]\n"
        "#[should_panic(\n"
        '    expected = "boom"\n'
        ")]\n"
        "fn boom() {}\n"
    )
    offset = multiline.index("fn boom")
    assert _rust_test_attribute(multiline, offset) is True

    plain = "#[test]\nfn plain() {}\n"
    assert _rust_test_attribute(plain, plain.index("fn plain")) is True

    not_test = "#[test]\nfn first() {}\nfn second() {}\n"
    assert _rust_test_attribute(not_test, not_test.index("fn second")) is False

    only_panic = "#[should_panic(\n    expected = \"x\"\n)]\nfn x() {}\n"
    assert _rust_test_attribute(only_panic, only_panic.index("fn x")) is False
