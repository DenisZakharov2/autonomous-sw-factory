"""Regression tests for the v1.3.0 five-batch code review (Waves 1-4)."""
from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import threading
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from factory.config import load_pipeline, project_root
from factory.engine import gate_approve, gate_reject, init_run, make_approval_token, submit_work
from factory.errors import ConfigError, JournalError, QuarantineError, RunError
from factory.journal import read_events
from factory.runtime.staging import build_plan, prepare, promote, staging_root
from factory.state import load_state, save_state

ROOT = Path(__file__).resolve().parent.parent
EXAMPLE = ROOT / "examples" / "nano-todo"
KEY = b"a" * 32
BRIEF = (
    "## 1. Цель (JTBD)\n\nХранить задачи.\n"
    "## 2. Out-of-Scope\n\nНет синхронизации.\n"
    "## 3. Требования\n\nОдна задача — одна строка.\n"
    "## 4. Профиль\n\nОдин пользователь.\n"
)
GLOSSARY = "## Термины\n\nЗадача — единица работы.\n"


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _advance_to(run: Path, target: str) -> None:
    pipeline = load_pipeline()
    order = {s["id"]: s["order"] for s in pipeline["stages"]}
    state = load_state(run)
    for stage in pipeline["stages"]:
        if stage["order"] < order[target]:
            state["stage_status"][stage["id"]] = "accepted"
            state["gate_status"][stage["gate"]["id"]]["status"] = "approved"
    if order["s_in"] < order[target]:
        state["restore_drill_passed"] = True
    if order["s1_spec"] < order[target]:
        state["human_spec_approved"] = True
    state["stage_status"][target] = "in_progress"
    state["current_stage"] = target
    save_state(run, state)


def _submit_intake(run: Path) -> None:
    _write(run / "artifacts" / "interview-brief.md", BRIEF)
    _write(run / "artifacts" / "GLOSSARY.md", GLOSSARY)
    submit_work(
        run.name,
        stage_id="s00_intake",
        role="01-smart-interviewer",
        artifacts=["artifacts/interview-brief.md", "artifacts/GLOSSARY.md"],
        root=run.parent,
    )


def _token(run: str, subject: str, approver: str, action: str) -> str:
    return make_approval_token(
        key=KEY, run_id=run, subject=subject, approver=approver, action=action
    )


@pytest.fixture()
def approval_env(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_APPROVAL_KEY", KEY.decode())
    monkeypatch.setenv("FACTORY_CHECKPOINT_DIR", str(tmp_path / "ckpt"))


# --------------------------------------------------------------------------
# Wave 1
# --------------------------------------------------------------------------
def test_staging_promote_keeps_ignored_dirs(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_ROOT", str(tmp_path))
    runs = tmp_path / "runs"
    runs.mkdir()
    monkeypatch.setenv("FACTORY_RUNS_ROOT", str(runs))
    run_dir, _state, _event = init_run("run-01", "nano", root=runs)
    for rel, text in (
        ("product/src/app.py", "old\n"),
        ("product/src/node_modules/pkg/index.js", "module.exports = 1;\n"),
        ("product/src/.venv/bin/python", "binary\n"),
    ):
        _write(run_dir / rel, text)
    order = {
        "action": "produce",
        "stage": "s4_build",
        "run_id": "run-01",
        "artifacts": [
            {
                "id": "product_src",
                "path": "product/src/",
                "owner": "12-fullstack-developer",
                "directory": True,
            }
        ],
        "pending_artifacts": [],
        "next_role": "12-fullstack-developer",
    }
    from factory.runtime.loop import _writable_entries

    plan = build_plan(
        _writable_entries(order, run_dir, None),
        run_dir=run_dir,
        project=project_root(),
        staging=staging_root(run_dir),
        allow_project_root=True,
    )
    prepare(plan, run_dir=run_dir)
    staged_app = run_dir / "runtime" / "agent" / "out" / "product" / "src" / "app.py"
    staged_app.write_text("new\n", encoding="utf-8")
    promote(plan, run_dir=run_dir, project=project_root())
    assert (run_dir / "product/src/app.py").read_text(encoding="utf-8") == "new\n"
    assert (run_dir / "product/src/node_modules/pkg/index.js").is_file()
    assert (run_dir / "product/src/.venv/bin/python").is_file()


def test_rework_scope_covers_intermediate_stages():
    from factory.pipeline import rework_scope

    pipeline = load_pipeline()
    scope = set(rework_scope(pipeline, "s6_security"))
    assert {"s4_build", "s5_acceptance", "s6_security"} <= scope


def test_recording_executor_after_snapshot_keeps_s_in_backups(tmp_path):
    from factory.runtime.base import ExecutionResult, RunContext
    from factory.runtime.replay import RecordingExecutor

    run_dir = tmp_path / "run"
    (run_dir / "backups").mkdir(parents=True)
    (run_dir / "backups" / "old.txt").write_text("old\n", encoding="utf-8")

    class Writer:
        name = "writer"

        def execute(self, order, context):  # noqa: ARG002
            (run_dir / "backups" / "repo.bundle").write_text("bundle\n", encoding="utf-8")
            return ExecutionResult(exit_code=0)

    cassette = tmp_path / "cassette.json"
    executor = RecordingExecutor(Writer(), cassette)
    context = RunContext(
        run_id="run-01",
        run_dir=run_dir,
        step=1,
        order={"action": "produce", "stage": "s_in"},
        mode="nano",
        prompt="",
    )
    executor.execute({"action": "produce", "stage": "s_in"}, context)
    recorded = json.loads(cassette.read_text(encoding="utf-8"))
    files = {
        item["path"]
        for step in recorded["steps"]
        for item in step.get("files", [])
    }
    deleted = {
        item["path"]
        for step in recorded["steps"]
        for item in step.get("deleted", [])
    }
    assert "backups/repo.bundle" in files
    assert "backups/old.txt" not in deleted


# --------------------------------------------------------------------------
# Wave 2
# --------------------------------------------------------------------------
def test_sandbox_masks_factory_state_and_custom_paths(tmp_path, monkeypatch):
    from factory.runtime.sandbox import home_mask_args

    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    monkeypatch.delenv("FACTORY_OPERATOR_CONFIG", raising=False)
    (tmp_path / ".config" / "factory").mkdir(parents=True)
    (tmp_path / ".local" / "state" / "factory").mkdir(parents=True)
    custom = tmp_path / "custom-checkpoints"
    custom.mkdir()
    monkeypatch.setenv("FACTORY_CHECKPOINT_DIR", str(custom))
    args = home_mask_args(tmp_path)
    for expected in (tmp_path / ".config/factory", tmp_path / ".local/state/factory", custom):
        assert "--tmpfs" in args and str(expected) in args
        assert args[args.index(str(expected)) - 1] == "--tmpfs"


def test_forbidden_execution_flag_catches_separator_and_bundles():
    from factory.host_verify import _forbidden_execution_flag

    assert _forbidden_execution_flag(["cargo", "test", "--", "--list"])
    assert _forbidden_execution_flag(["go", "test", "-list", "."])
    assert _forbidden_execution_flag(["go", "test", "-help"])
    assert _forbidden_execution_flag(["pytest", "-qc", "/dev/null"])
    assert _forbidden_execution_flag(["pytest", "-qh"])
    assert _forbidden_execution_flag(["pytest", "-q", "tests/"]) is None
    assert _forbidden_execution_flag(["cargo", "test", "--", "--nocapture"]) is None
    # Go's single-dash options are whole words, not short-flag bundles:
    # `-cover` must not be read as `-c`, `-race` as `-c`, `-short` as `-h`.
    assert (
        _forbidden_execution_flag(
            [
                "go", "test", "-race", "-count=1", "-cover", "-short",
                "-timeout=30s", "-json", "./...",
            ]
        )
        is None
    )
    assert _forbidden_execution_flag(["pytest", "-q", "-o", "addopts="]) == "-o"


def test_stage_level_reset_on_task_stage_invalidates_task_verdict(tmp_path):
    from factory.engine import verification_is_stale

    verified = {
        "event_type": "VERIFY",
        "stage": "s4_build",
        "task_id": "TASK-001",
        "verdict": {"status": "PASS"},
    }
    for event in (
        {"event_type": "STAGE_RESET", "stage": "s4_build", "task_id": None},
        {"event_type": "VETO", "stage": "s4_build", "task_id": None},
        {
            "event_type": "GATE_DECISION",
            "stage": "s4_build",
            "task_id": None,
            "verdict": {"status": "FAIL"},
        },
    ):
        assert verification_is_stale(
            tmp_path, stage_id="s4_build", task_id="TASK-001", events=[verified, event]
        ), event


def test_quarantine_refuses_intermediate_symlink_directory(tmp_path):
    from factory.quarantine import quarantine_skill

    skills = tmp_path / "skills" / "verified"
    skills.mkdir(parents=True)
    outside = tmp_path / "outside"
    _write(outside / "demo" / "SKILL.md", "---\nname: demo\n---\n# Demo\n")
    (skills / "linked").symlink_to(outside, target_is_directory=True)
    with pytest.raises(QuarantineError, match="symlink"):
        quarantine_skill(
            skills / "linked" / "demo",
            name="demo", pack="local", commit="local", license="MIT",
            lock_path=tmp_path / "skills-lock.json",
        )


def test_quarantine_failed_entry_does_not_burn_human_jti(tmp_path, approval_env):
    from factory.engine.gates import _is_jti_spent
    from factory.quarantine import quarantine_skill

    skill = tmp_path / "skills" / "empty"
    skill.mkdir(parents=True)
    lock = tmp_path / "skills-lock.json"
    payload = {
        "skill": {"name": "demo"},
        "risk_assessment": {"recommendation": "CAUTION", "severity": "MEDIUM"},
        "analysis_completeness": {
            "is_complete": True,
            "coverage_percent": 100.0,
            "analyzer_statuses": [],
        },
        "metadata": {"skillspector_version": "2.12.0"},
    }

    def runner(command, **_kwargs):
        out = Path(command[command.index("--output") + 1])
        out.write_text(json.dumps(payload), encoding="utf-8")
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    approver = "human:alice"
    token = _token("quarantine", "demo", approver, "quarantine-approve")
    jti = token.split(".")[1]
    with pytest.raises(QuarantineError, match="empty"):
        quarantine_skill(
            skill, name="demo", pack="local", commit="local", license="MIT",
            lock_path=lock, approved_by=approver, approval_token=token, runner=runner,
        )
    assert not _is_jti_spent(jti)


def test_rerecord_checks_gate_approver(tmp_path, monkeypatch, approval_env):
    import factory.engine.submit as submit_module
    from factory.engine import artifact_rerecord

    run = tmp_path / "nano-todo"
    shutil.copytree(EXAMPLE, run)
    monkeypatch.setenv("FACTORY_ROOT", str(run))

    pipeline = load_pipeline()
    for stage in pipeline["stages"]:
        if stage["id"] == "s1_spec":
            stage["gate"]["approvers"] = ["human:alice"]
    monkeypatch.setattr(submit_module, "load_pipeline", lambda: pipeline)

    spec = run / "artifacts" / "spec.md"
    _write(spec, spec.read_text(encoding="utf-8") + "\n<!-- edit -->\n")
    token = _token("nano-todo", "gate_s1", "human:mallory", "artifact-rerecord")
    with pytest.raises(RunError, match="must be decided by one of"):
        artifact_rerecord(
            "nano-todo", path="artifacts/spec.md", role="01-smart-interviewer",
            reason="edit", evidence=["e"], root=tmp_path,
            approver="human:mallory", approval_token=token,
        )


def test_failed_slot_check_leaves_journal_untouched(nano_run, monkeypatch, approval_env):
    import factory.engine.gates as gates_module

    run, _, _ = nano_run
    _submit_intake(run)
    before = len(read_events(run / "blackbox.jsonl"))
    pipeline = load_pipeline()
    for stage in pipeline["stages"]:
        if stage["id"] == "s00_intake":
            stage["gate"]["approvers"] = ["02-independent-verifier"]
    monkeypatch.setattr(gates_module, "load_pipeline", lambda: pipeline)
    monkeypatch.setattr(gates_module, "open_gate_slots", lambda *_: [])
    with pytest.raises(RunError, match="no free approval slot"):
        gate_approve(
            "run-01", gate_id="gate_s00", approver="02-independent-verifier",
            evidence=["x"], root=run.parent,
        )
    assert len(read_events(run / "blackbox.jsonl")) == before


# --------------------------------------------------------------------------
# Wave 3
# --------------------------------------------------------------------------
def test_parallel_delete_and_transcript_survive(tmp_path, monkeypatch):
    from factory.runtime.base import ExecutionResult
    from factory.runtime.worktree import run_parallel_tasks
    from factory.state import add_task, find_stage, set_current_stage, stage_gate

    monkeypatch.setenv("FACTORY_ROOT", str(tmp_path))
    runs = tmp_path / "runs"
    runs.mkdir()
    monkeypatch.setenv("FACTORY_RUNS_ROOT", str(runs))
    init_run("run-01", "standard", root=runs)
    run_dir = runs / "run-01"
    pipeline = load_pipeline()
    state = load_state(run_dir)
    for stage in pipeline["stages"]:
        if stage["id"] == "s4_build":
            break
        state["stage_status"][stage["id"]] = "accepted"
        stage_gate(state, stage)["status"] = "approved"
    state["restore_drill_passed"] = True
    state["human_spec_approved"] = True
    state["stage_status"]["s4_build"] = "in_progress"
    add_task(
        state,
        {
            "task_id": "TASK-A", "stage": "s4_build", "owner": "12-fullstack-developer",
            "reqs": ["REQ-001"], "deps": [], "allowed_files": ["product/src/a.py"],
            "status": "pending", "attempts": 0, "artifacts": [], "lease": None,
        },
    )
    add_task(
        state,
        {
            "task_id": "TASK-B", "stage": "s4_build", "owner": "12-fullstack-developer",
            "reqs": ["REQ-001"], "deps": [], "allowed_files": ["product/src/b.py"],
            "status": "pending", "attempts": 0, "artifacts": [], "lease": None,
        },
    )
    set_current_stage(state, pipeline)
    save_state(run_dir, state)
    (run_dir / "product/src").mkdir(parents=True, exist_ok=True)
    (run_dir / "product/src/a.py").write_bytes(b"old\n")
    (run_dir / "product/src/b.py").write_bytes(b"old\n")
    stage = find_stage(pipeline, "s4_build")

    class DeletingExecutor:
        name = "deleting"

        def execute(self, order, context):  # noqa: ARG002
            task_id = str(context.task["task_id"])
            if task_id == "TASK-A":
                target = context.run_dir / "product/src/a.py"
                if target.exists():
                    target.unlink()
            else:
                _write(context.run_dir / "product/src/b.py", "new\n")
            transcript = context.path_in_runtime(f"transcript-{task_id}.md")
            transcript.write_text("worker transcript\n", encoding="utf-8")
            deliverable = context.run_dir / f"tasks/{task_id}/deliverable.md"
            _write(
                deliverable,
                "# Отчёт\n## 1. Что сделано\nok\n## 2. REQ\nREQ-001\n"
                "## 3. Проверка\nok\n## 4. Diff\nok\n",
            )
            return ExecutionResult(
                exit_code=0, stdout="ok", transcript_path=str(transcript),
                usage={"tokens_total": 5},
            )

    state = load_state(run_dir)
    batch = run_parallel_tasks(
        "run-01", run_dir, stage, list(state["tasks"].values()),
        DeletingExecutor(), root=runs, max_workers=2,
    )
    outcomes = batch.outcomes
    assert all(outcome.ok for outcome in outcomes), [o.error for o in outcomes]
    assert not (run_dir / "product/src/a.py").exists()
    transcript = next(o.transcript for o in outcomes if o.task_id == "TASK-A")
    assert Path(transcript).is_file()


def test_backup_force_twice_and_symlink_output(runs_fixture, monkeypatch):
    from factory.backup import create_backup, restore_bundle

    runs, base, bundle = runs_fixture
    first = restore_bundle(bundle, root=runs, force=True)
    second = restore_bundle(bundle, root=runs, force=True)
    assert first["archived"] != second["archived"]
    assert Path(second["restored_to"]).is_dir()
    link = base / "out-link"
    link.symlink_to(base / "nowhere")
    with pytest.raises(RunError, match="symlink"):
        create_backup("nano-todo", link, root=runs)


@pytest.fixture()
def runs_fixture(tmp_path, monkeypatch):
    from factory.backup import create_backup

    runs = tmp_path / "runs"
    runs.mkdir()
    monkeypatch.setenv("FACTORY_RUNS_ROOT", str(runs))
    monkeypatch.setenv("FACTORY_BACKUP_KEY", "z" * 32)
    run = runs / "nano-todo"
    shutil.copytree(EXAMPLE, run)
    (run / "blackbox.lock").touch()
    bundle = create_backup("nano-todo", tmp_path / "bundle", root=runs)["bundle"]
    return runs, tmp_path, Path(bundle)


def test_journal_normalise_rejects_symlinks_and_accepts_root_hash(tmp_path):
    from factory.journal import _normalise_artifacts

    run = tmp_path / "run"
    _write(run / "artifacts" / "real.txt", "real\n")
    (run / "artifacts" / "link.txt").symlink_to(run / "artifacts" / "real.txt")
    with pytest.raises(JournalError, match="symlink"):
        _normalise_artifacts(run, ["artifacts/link.txt"])
    (run / "skills-lock.json").symlink_to("/etc/passwd")
    entries = _normalise_artifacts(
        run, [{"path": "skills-lock.json", "sha256": "a" * 64, "bytes": 1}]
    )
    assert entries[0]["path"] == "skills-lock.json"


def test_checkpoint_corrupt_run_copy_and_event_count(tmp_path, monkeypatch):
    from factory.checkpoint import checkpoint_state, sign_run, store_path

    runs = tmp_path / "runs"
    runs.mkdir()
    run_dir, _state, _event = init_run("run-01", "nano", root=runs)
    key_file = tmp_path / "journal.key"
    key_file.write_bytes(bytes(range(32)).hex().encode("ascii"))
    store = tmp_path / "checkpoints"
    sign_run(run_dir, key_file=key_file, store=store)
    (run_dir / "checkpoint.json").write_bytes(b"\xff\xfe")
    state = checkpoint_state(run_dir, store)
    assert state.get("run_copy_edited") is True
    # A matching head hash with a wrong event_count is not `signed`.
    path = store_path(run_dir.name, store)
    document = json.loads(path.read_text(encoding="utf-8"))
    document["checkpoints"][0]["event_count"] += 5
    path.write_text(json.dumps(document), encoding="utf-8")
    assert checkpoint_state(run_dir, store)["status"] != "signed"


def test_dockerfile_creates_checkpoints_volume():
    text = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "/data/checkpoints" in text


def test_sse_last_event_id_wins_over_from_seq(tmp_path):
    from factory.ui import data
    from factory.ui.server import make_server

    run_dir, _state, _event = init_run("run-01", "nano", root=tmp_path)
    with (run_dir / "blackbox.jsonl").open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({"seq": 2, "event_type": "SECOND"}) + "\n")
    data.clear_cache()
    httpd = make_server(runs_dir=tmp_path, port=0)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        request = urllib.request.Request(  # noqa: S310
            f"http://127.0.0.1:{httpd.server_address[1]}/api/runs/run-01/events/stream?from_seq=0",
            headers={"Last-Event-ID": "1"},
        )
        with urllib.request.urlopen(request, timeout=10) as response:  # noqa: S310
            first_id = None
            for _ in range(10):
                line = response.readline().decode("utf-8").strip()
                if line.startswith("id:"):
                    first_id = line.split(":", 1)[1].strip()
                if line.startswith("data:"):
                    break
        assert first_id == "2"
    finally:
        httpd.shutdown()
        httpd.server_close()
        data.clear_cache()


def test_app_js_wires_drawers_and_validates_event():
    text = (ROOT / "factory/ui/static/app.js").read_text(encoding="utf-8")
    assert 'data-stage="${esc(stage.id)}"' in text
    assert 'data-task="${esc(task.task_id)}"' in text
    assert 'grid.addEventListener("click"' in text
    assert "Number.isInteger(seq) || seq < 1" in text


# --------------------------------------------------------------------------
# Wave 4
# --------------------------------------------------------------------------
def test_mcp_reads_byte_bounded_frames():
    from factory.mcp_server import MAX_MESSAGE_BYTES, _read_limited_line

    giant = "\U0001f600" * (MAX_MESSAGE_BYTES // 4 + 5) + "\n"
    stream = io.StringIO(giant + '{"jsonrpc":"2.0","id":1,"method":"ping"}\n')
    raw, oversized = _read_limited_line(stream)
    assert raw == "" and oversized
    raw, oversized = _read_limited_line(stream)
    assert not oversized and '"method":"ping"' in (raw or "")


def test_mcp_allows_runs_root_under_symlinked_anchor(tmp_path, monkeypatch):
    from factory.mcp_server import _reject_symlinks_between

    real = tmp_path / "real"
    real.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(real, target_is_directory=True)
    allowed = (real / "runs").resolve()
    allowed.mkdir()
    # The configured anchor may itself sit under an OS symlink; only components
    # below it are checked for links.
    candidate = alias / "runs" / "run-01"
    _reject_symlinks_between(allowed, candidate)
    _reject_symlinks_between(allowed, allowed / "run-01")
    outside = tmp_path / "outside"
    outside.mkdir()
    (allowed / "link").symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError, match="symlink"):
        _reject_symlinks_between(allowed, allowed / "link" / "run-01")


def test_mcp_rejects_symlink_looping_back_to_anchor(tmp_path):
    from factory.mcp_server import _reject_symlinks_between

    allowed = (tmp_path / "runs").resolve()
    allowed.mkdir()
    (allowed / "loop").symlink_to(allowed, target_is_directory=True)
    with pytest.raises(ValueError, match="symlink"):
        _reject_symlinks_between(allowed, allowed / "loop" / "sub")


def test_root_helper_env_allowlist_drops_interpreter_hooks():
    from factory.runtime.root_helper import _child_env

    env = _child_env(
        {
            "LANG": "C.UTF-8",
            "PYTHONSTARTUP": "/tmp/hook.py",  # noqa: S108
            "GCONV_PATH": "/tmp/evil",  # noqa: S108
            "HTTP_PROXY": "http://127.0.0.1:9",
            "LC_ALL": "C.UTF-8",
            "OPENCODE_CONFIG": "/run/opencode.json",
        },
        "factory-executor",
    )
    assert "PYTHONSTARTUP" not in env
    assert "GCONV_PATH" not in env
    assert env["HTTP_PROXY"] == "http://127.0.0.1:9"
    assert env["LC_ALL"] == "C.UTF-8"
    assert env["OPENCODE_CONFIG"] == "/run/opencode.json"


def test_sandbox_probe_mirrors_real_flags(monkeypatch):
    from factory.runtime import sandbox as sandbox_module

    captured: list[list[str]] = []

    def run(argv, **_kwargs):
        captured.append(list(argv))
        return SimpleNamespace(returncode=0, stderr="", stdout="")

    monkeypatch.setattr(sandbox_module.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(sandbox_module.subprocess, "run", run)
    sandbox_module.sandbox_capability.cache_clear()
    try:
        usable, _detail = sandbox_module.sandbox_capability(True)
    finally:
        sandbox_module.sandbox_capability.cache_clear()
    assert usable
    argv = captured[0]
    for flag in ("--unshare-pid", "--unshare-ipc", "--unshare-uts", "--new-session"):
        assert flag in argv
    assert "--cap-drop" in argv and "--dev" in argv and "--proc" in argv


def test_home_mask_args_does_not_create_hermes_dirs(tmp_path):
    from factory.runtime.sandbox import home_mask_args

    (tmp_path / ".hermes").mkdir()
    args = home_mask_args(tmp_path, include_hermes=True)
    assert str(tmp_path / ".hermes" / "cache") in args
    assert not (tmp_path / ".hermes" / "cache").exists()


def test_gate_reject_does_not_burn_jti_on_entries_failure(
    nano_run, monkeypatch, approval_env
):
    import factory.engine.gates as gates_module
    from factory.engine.gates import _is_jti_spent

    run, _, _ = nano_run
    _submit_intake(run)
    token = _token("run-01", "gate_s00", "human:alice", "reject")
    jti = token.split(".")[1]
    monkeypatch.setattr(
        gates_module, "_stage_entries",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RunError("entries failed")),
    )
    with pytest.raises(RunError, match="entries failed"):
        gate_reject(
            "run-01", gate_id="gate_s00", approver="human:alice",
            evidence=["no"], root=run.parent, approval_token=token,
        )
    assert not _is_jti_spent(jti)


def test_tamper_drift_cleans_staging_and_records_usage(tmp_path, monkeypatch):
    from factory.runtime.base import ExecutionResult
    from factory.runtime.loop import run_loop

    monkeypatch.setenv("FACTORY_ROOT", str(tmp_path))
    runs = tmp_path / "runs"
    runs.mkdir()
    monkeypatch.setenv("FACTORY_RUNS_ROOT", str(runs))
    run_dir, _state, _event = init_run("run-01", "nano", root=runs)

    class TamperingExecutor:
        name = "tamper"

        def execute(self, order, context):  # noqa: ARG002
            state_path = run_dir / "state.json"
            state_path.write_text(state_path.read_text(encoding="utf-8") + "\n", encoding="utf-8")
            return ExecutionResult(exit_code=0, usage={"tokens_total": 7})

    result = run_loop("run-01", TamperingExecutor(), max_steps=1, root=runs)
    assert result.status == "tampered"
    assert not staging_root(run_dir).exists()
    ledger = run_dir / "runtime" / "usage.jsonl"
    records = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines() if line]
    assert any(record.get("tokens_total") == 7 for record in records)
    loop_text = (ROOT / "factory/runtime/loop.py").read_text(encoding="utf-8")
    assert "먼저" not in loop_text


@pytest.mark.skipif(
    not hasattr(os, "O_NOFOLLOW"),
    reason="O_NOFOLLOW is POSIX-only; the Windows writer is a best-effort fallback",
)
def test_paths_write_wraps_anchor_oserror(tmp_path):
    from factory.paths import write_bytes_nofollow

    with pytest.raises(JournalError, match="anchor"):
        write_bytes_nofollow(
            tmp_path / "missing" / "file.txt", b"x", anchor=tmp_path / "missing"
        )


def test_acceptance_status_matches_exact_pass(tmp_path):
    from factory.artifacts import acceptance_status

    run = tmp_path / "run"
    _write(run / "artifacts" / "spec.md", "`REQ-001`\n")
    _write(
        run / "artifacts" / "acceptance.md",
        "## 1. Матрица приёмки\n"
        "| REQ | Критерий | Доказательство | Статус |\n"
        "| --- | --- | --- | --- |\n"
        "| `REQ-001` | add | test | PASS (with caveat) |\n"
        "## 2. Дефекты\n"
        "| ID | Severity | Описание | Статус |\n"
        "| --- | --- | --- | --- |\n",
    )
    status = acceptance_status(run, "run-01")
    assert status["criteria"][0]["status"] == "PARTIAL"
    assert status["all_met"] is False


def test_policies_config_and_eval_reject_forbidden_commands(tmp_path, monkeypatch):
    from factory import policies as policies_module
    from factory.policies import _eval_command, policies_config_errors

    assert _eval_command(tmp_path, {"id": "p", "argv": ["pytest", "-qc", "/dev/null"]})[0]
    path = tmp_path / "policies.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "schema_version": "1.0",
                "policies": {"gate_s00": [{"id": "p", "type": "command", "argv": ["pytest", "-qh"]}]},
            }
        ),
        encoding="utf-8",
    )
    errors = policies_config_errors(path)
    assert any("forbidden" in error for error in errors)

    templated = tmp_path / "policies-templated.yaml"
    templated.write_text(
        yaml.safe_dump(
            {
                "schema_version": "1.0",
                "policies": {
                    "gate_s00": [
                        {
                            "id": "s", "type": "required_sections",
                            "artifact": "brief", "sections": ["x"],
                        }
                    ]
                },
            }
        ),
        encoding="utf-8",
    )
    real_artifacts = policies_module.load_artifacts

    def fake_artifacts():
        data = real_artifacts()
        data["artifacts"]["brief"] = {"path": "artifacts/{stage}/brief.md"}
        return data

    monkeypatch.setattr(policies_module, "load_artifacts", fake_artifacts)
    errors = policies_config_errors(templated)
    assert any("templated path" in error for error in errors)


def test_plugins_reject_intermediate_symlink_card(tmp_path, monkeypatch):
    from factory.plugins import discover_plugins

    root = tmp_path / "plugins"
    plugin = root / "helper"
    (plugin).mkdir(parents=True)
    outside = tmp_path / "outside"
    _write(outside / "role.md", "---\nrole_id: \"90-helper\"\n---\n# Role\n")
    (plugin / "roles").symlink_to(outside, target_is_directory=True)
    (plugin / "plugin.yaml").write_text(
        yaml.safe_dump(
            {
                "name": "helper",
                "version": "1.0.0",
                "roles": [{"id": "90-helper", "card": "roles/role.md"}],
                "stages": {"s4_build": ["90-helper"]},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("FACTORY_PLUGINS_DIR", str(root))
    with pytest.raises(ConfigError, match="symlink"):
        discover_plugins()


def test_trace_rust_attribute_survives_semicolon_in_string():
    from factory.trace import _rust_test_attribute

    text = (
        "#[test]\n"
        "#[should_panic(\n"
        '    expected = "boom; {x}",\n'
        ")]\n"
        "fn sample() {\n"
        "}\n"
    )
    assert _rust_test_attribute(text, text.index("fn sample")) is True


def test_ui_etag_tracks_limit_and_artifact_stamp(tmp_path):
    from factory.ui import data

    run_dir, _state, _event = init_run("run-01", "nano", root=tmp_path)
    first = data.revision("run-01", tmp_path, limit=10)
    assert data.revision("run-01", tmp_path, limit=20) != first
    _write(run_dir / "artifacts" / "spec.md", "updated\n")
    assert data.revision("run-01", tmp_path, limit=10) != first


def test_eval_seed_rejects_intra_run_symlink(tmp_path):
    from factory.eval import _seed_errors

    archive = tmp_path / "seed.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        info = tarfile.TarInfo("a.txt")
        info.size = 2
        tar.addfile(info, io.BytesIO(b"ok"))
        link = tarfile.TarInfo("link.txt")
        link.type = tarfile.SYMTYPE
        link.linkname = "a.txt"
        tar.addfile(link)
    errors = _seed_errors(
        {"archive": archive, "manifest": {"require_git": False}}
    )
    assert any("link" in error for error in errors)


def test_cli_rejects_invalid_eval_and_quarantine_options(tmp_path):
    env = {
        "FACTORY_RUNS_ROOT": str(tmp_path),
        "FACTORY_ROOT": str(tmp_path),
    }
    def run_cli(*args):
        return subprocess.run(
            [sys.executable, "-m", "factory.cli", *args],
            cwd=ROOT, env={**__import__("os").environ, **env},
            capture_output=True, text=True, encoding="utf-8", check=False,
        )

    bad_eval = run_cli("eval", "--budget-tokens", "0")
    assert bad_eval.returncode != 0
    bad_quarantine = run_cli("quarantine", "verify-lock", "--lock", str(tmp_path / "l.json"), "--min-coverage", "-1")
    assert bad_quarantine.returncode != 0


def test_cli_log_audit_refuses_symlinked_mirror(tmp_path):
    env = {**__import__("os").environ, "FACTORY_RUNS_ROOT": str(tmp_path), "FACTORY_ROOT": str(tmp_path)}
    run_dir, _state, _event = init_run("run-01", "nano", root=tmp_path)
    target = tmp_path / "outside.md"
    target.write_text("x\n", encoding="utf-8")
    mirror = run_dir / "AUDIT_TRAIL.md"
    if mirror.exists():
        mirror.unlink()
    mirror.symlink_to(target)
    result = subprocess.run(
        [sys.executable, "-m", "factory.cli", "log", "audit", "--run-id", "run-01"],
        cwd=ROOT, env=env, capture_output=True, text=True, encoding="utf-8", check=False,
    )
    assert result.returncode != 0
    assert "symlink" in result.stderr


def test_text_hygiene_scans_source_files(tmp_path):
    script = ROOT / "scripts" / "check_text_hygiene.py"
    (tmp_path / "README.md").write_text("ok\n", encoding="utf-8")
    (tmp_path / "README.en.md").write_text("ok\n", encoding="utf-8")
    (tmp_path / "PROJECT_STATUS.md").write_text("**Версия:** 1.2.3\n", encoding="utf-8")
    (tmp_path / "HANDOFF.md").write_text("**Версия репозитория:** 1.2.3\n", encoding="utf-8")
    (tmp_path / "VERSION").write_text("1.2.3\n", encoding="utf-8")
    _write(tmp_path / "factory" / "bad.py", "# 먼저\n")
    result = subprocess.run(
        [sys.executable, str(script), str(tmp_path)],
        cwd=ROOT, capture_output=True, text=True, encoding="utf-8", check=False,
    )
    assert result.returncode == 1
    assert "factory/bad.py:1:" in result.stdout


def test_mypy_scope_includes_security_modules():
    text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    for module in (
        "factory/mcp_server.py",
        "factory/host_verify.py",
        "factory/quarantine.py",
        "factory/checkpoint.py",
        "factory/backup.py",
        "factory/policies.py",
        "factory/engine/",
    ):
        assert module in text
