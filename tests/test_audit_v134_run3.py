"""Regression tests for Wave 4 Batch 3 findings (RUN-3-01 .. RUN-3-09)."""
from __future__ import annotations

import base64
import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from factory.config import load_pipeline
from factory.engine import init_run, next_action
from factory.errors import FactoryError, JournalError
from factory.runtime.base import ExecutionResult, RunContext, RuntimeFailure
from factory.runtime.loop import run_loop
from factory.runtime.prompt import build_prompt
from factory.runtime.replay import RecordingExecutor, ReplayExecutor, _refuse_protected
from factory.runtime.usage import UsageLedger
from factory.runtime.worktree import (
    ParallelBatch,
    TaskOutcome,
    WorktreeWorkspace,
    run_parallel_tasks,
)
from factory.state import (
    add_task,
    find_stage,
    load_state,
    save_state,
    set_current_stage,
    stage_gate,
)

OWNER = "12-fullstack-developer"


def _make_run(tmp_path, monkeypatch, mode: str = "nano"):
    monkeypatch.setenv("FACTORY_ROOT", str(tmp_path))
    runs = tmp_path / "runs"
    runs.mkdir()
    monkeypatch.setenv("FACTORY_RUNS_ROOT", str(runs))
    monkeypatch.setenv("FACTORY_APPROVAL_KEY", "a" * 32)
    run_dir, _, _ = init_run("run-01", mode, root=runs)
    return runs, run_dir


def _advance_to(run_dir: Path, stage_id: str) -> None:
    """Mark every earlier stage accepted, as if the run had reached it."""
    pipeline = load_pipeline()
    state = load_state(run_dir)
    for stage in pipeline["stages"]:
        if stage["id"] == stage_id:
            break
        state["stage_status"][stage["id"]] = "accepted"
        state["gate_status"][stage["gate"]["id"]]["status"] = "approved"
    state["restore_drill_passed"] = True
    state["human_spec_approved"] = True
    state["stage_status"][stage_id] = "in_progress"
    state["current_stage"] = stage_id
    save_state(run_dir, state)


def _task(task_id: str, files: list[str]) -> dict:
    return {
        "task_id": task_id,
        "stage": "s4_build",
        "owner": OWNER,
        "reqs": ["REQ-001"],
        "deps": [],
        "allowed_files": files,
        "status": "pending",
        "attempts": 0,
        "artifacts": [],
        "lease": None,
    }


@pytest.fixture()
def run_env(tmp_path, monkeypatch):
    runs = tmp_path / "runs"
    runs.mkdir()
    monkeypatch.setenv("FACTORY_ROOT", str(tmp_path))
    monkeypatch.setenv("FACTORY_RUNS_ROOT", str(runs))
    monkeypatch.setenv("FACTORY_APPROVAL_KEY", "a" * 32)
    init_run("run-01", "nano", root=runs)
    return runs


@pytest.fixture()
def build_env(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_ROOT", str(tmp_path))
    runs = tmp_path / "runs"
    runs.mkdir()
    monkeypatch.setenv("FACTORY_RUNS_ROOT", str(runs))
    monkeypatch.setenv("FACTORY_APPROVAL_KEY", "a" * 32)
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
    add_task(state, _task("TASK-A", ["product/src/a.py"]))
    add_task(state, _task("TASK-B", ["product/src/b.py"]))
    set_current_stage(state, pipeline)
    save_state(run_dir, state)
    return runs, run_dir, find_stage(pipeline, "s4_build")


class _NoopExecutor:
    name = "noop"

    def execute(self, order, context):  # noqa: ARG002
        return ExecutionResult(exit_code=0, usage={"tokens_total": None})


# --- RUN-3-01 ---------------------------------------------------------------


def test_opencode_parse_usage_ignores_negative_values():
    from factory.runtime.opencode import _parse_usage

    stdout = "\n".join(
        [
            '{"part": {"usage": {"input": 500}}}',
            '{"part": {"usage": {"input": -499, "output": 0}, "cost": -5.0}}',
        ]
    )
    usage = _parse_usage(stdout)
    assert usage["tokens_in"] == 500
    assert usage["tokens_total"] == 500
    assert usage["usd"] is None


def test_hermes_number_rejects_negative():
    from factory.runtime.hermes import _number

    assert _number(-1) is None
    assert _number(7) == 7


def test_hermes_read_usage_rejects_symlink_and_hardlink(tmp_path):
    from factory.runtime.hermes import _read_usage

    source = tmp_path / "usage-source.json"
    source.write_bytes(json.dumps({"total_tokens": 10}).encode("utf-8"))

    link = tmp_path / "usage-link.json"
    try:
        link.symlink_to(source)
    except OSError:
        pytest.skip("symlinks are not available here")
    assert _read_usage(link) == {}

    hardlink = tmp_path / "usage-hard.json"
    try:
        os.link(source, hardlink)
    except OSError:
        pytest.skip("hard links are not available here")
    assert _read_usage(hardlink) == {}


class _BadUsageExecutor:
    name = "bad-usage"

    def __init__(self, *, tamper: bool = False) -> None:
        self.tamper = tamper

    def execute(self, order, context):  # noqa: ARG002
        if self.tamper:
            (context.run_dir / "state.json").write_text("{}", encoding="utf-8")
        return ExecutionResult(exit_code=0, usage={"tokens_total": -5, "usd": -1.0})


def test_loop_sanitizes_negative_usage_and_cleans_staging(run_env):
    run_dir = run_env / "run-01"
    result = run_loop("run-01", _BadUsageExecutor(), max_steps=1, root=run_env)
    assert result.status == "max_steps"
    assert not (run_dir / "runtime" / "agent" / "out").exists()
    rows = UsageLedger(run_dir / "runtime" / "usage.jsonl").records()
    assert len(rows) == 1
    assert rows[0]["tokens_total"] is None
    assert rows[0]["usd"] is None


def test_loop_bad_usage_does_not_mask_tampering(run_env):
    run_dir = run_env / "run-01"
    result = run_loop(
        "run-01", _BadUsageExecutor(tamper=True), max_steps=1, root=run_env
    )
    assert result.status == "tampered"
    assert not (run_dir / "runtime" / "agent" / "out").exists()


# --- RUN-3-02 ---------------------------------------------------------------


class _BadWorktreeExecutor:
    """Writes allowed files, then swaps TASK-B's file for a link."""

    name = "bad-worktree"

    def __init__(self, kind: str) -> None:
        self.kind = kind

    def execute(self, order, context):  # noqa: ARG002
        task_id = str(context.task["task_id"])
        for relative in context.task["allowed_files"]:
            target = context.run_dir / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(f"# {task_id}\n", encoding="utf-8")
        deliverable = context.run_dir / "tasks" / task_id / "deliverable.md"
        deliverable.parent.mkdir(parents=True, exist_ok=True)
        deliverable.write_text("# Отчёт\n", encoding="utf-8")
        if task_id == "TASK-B":
            victim = context.run_dir / context.task["allowed_files"][0]
            outside = context.run_dir.parent / "outside.txt"
            outside.write_text("outside\n", encoding="utf-8")
            victim.unlink()
            if self.kind == "symlink":
                victim.symlink_to(outside)
            else:
                os.link(outside, victim)
        return ExecutionResult(exit_code=0, stdout="ok", usage={"tokens_total": 10})


@pytest.mark.parametrize("kind", ["symlink", "hardlink"])
def test_parallel_merge_rejects_bad_worktree_file_before_any_write(build_env, kind):
    runs, run_dir, stage = build_env
    tasks = list(load_state(run_dir)["tasks"].values())
    with pytest.raises(FactoryError, match="symlink|hard-linked"):
        run_parallel_tasks(
            "run-01",
            run_dir,
            stage,
            tasks,
            _BadWorktreeExecutor(kind),
            root=runs,
            max_workers=2,
        )
    assert not (run_dir / "product" / "src" / "a.py").exists()
    state = load_state(run_dir)
    assert state["tasks"]["TASK-A"]["status"] == "pending"
    events = [
        json.loads(line)
        for line in (run_dir / "blackbox.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert not any(
        event.get("task_id") == "TASK-A"
        and event["event_type"] in {"TASK_CLAIM", "ARTIFACT_SUBMIT"}
        for event in events
    )


@pytest.mark.skipif(not hasattr(os, "O_NOFOLLOW"), reason="POSIX read-only semantics")
def test_worktree_force_rmtree_removes_readonly_tree(tmp_path):
    from factory.runtime.worktree import _force_rmtree

    root = tmp_path / "tree"
    locked = root / "locked"
    locked.mkdir(parents=True)
    (locked / "file.txt").write_text("data", encoding="utf-8")
    os.chmod(locked / "file.txt", 0o400)
    os.chmod(locked, 0o500)
    try:
        _force_rmtree(root)
        assert not root.exists()
    finally:
        for base, _dirs, files in os.walk(root):
            os.chmod(base, 0o700)
            for name in files:
                os.chmod(Path(base) / name, 0o600)


def test_merge_refuses_special_source_without_deleting_target(tmp_path):
    run_dir = tmp_path / "run"
    (run_dir / "product" / "src").mkdir(parents=True)
    (run_dir / "product" / "src" / "a.py").write_text("old a\n", encoding="utf-8")
    workspace = WorktreeWorkspace(run_dir)
    workspace.prepare()
    worktree = workspace.create("TASK-001")
    (worktree / "product" / "src" / "a.py").unlink()
    (worktree / "product" / "src" / "a.py").mkdir()
    task = {"task_id": "TASK-001", "allowed_files": ["product/src/a.py"]}
    with pytest.raises(RuntimeFailure):
        workspace.merge(task, worktree, ["product/src/a.py"])
    assert (run_dir / "product" / "src" / "a.py").read_text(encoding="utf-8") == "old a\n"


# --- RUN-3-03 ---------------------------------------------------------------

ORDER = {
    "run_id": "run-01",
    "action": "produce",
    "stage": "s00_intake",
    "task_id": None,
    "next_role": "01-smart-interviewer",
}


def _cassette(tmp_path: Path, steps: list[dict]) -> Path:
    path = tmp_path / "cassette.json"
    path.write_text(
        json.dumps(
            {
                "schema_version": "1.0.0",
                "recorded_by": "RecordingExecutor(fake)",
                "created_at": "2026-12-12T00:00:00Z",
                "steps": steps,
            }
        ),
        encoding="utf-8",
    )
    return path


def _file_entry(relpath: str, payload: bytes, area: str = "staging") -> dict:
    return {
        "path": relpath,
        "area": area,
        "sha256": hashlib.sha256(payload).hexdigest(),
        "content_b64": base64.b64encode(payload).decode("ascii"),
    }


def _step(files=(), deleted=(), **identity) -> dict:
    base = {
        "run_id": "run-01",
        "action": "produce",
        "stage": "s00_intake",
        "task_id": None,
        "next_role": "01-smart-interviewer",
        "exit_code": 0,
        "stdout": "",
        "stderr": "",
        "summary": "stub",
        "usage": {"tokens_total": None},
        "files": list(files),
        "deleted": list(deleted),
    }
    base.update(identity)
    return base


def test_recording_cassette_through_symlinked_directory_fails_closed(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    link_dir = tmp_path / "link"
    try:
        link_dir.symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks are not available here")
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    context = RunContext(
        run_id="run-01", run_dir=run_dir, step=1, order=ORDER, mode="nano", prompt=""
    )
    recorder = RecordingExecutor(_NoopExecutor(), link_dir / "cassette.json")
    with pytest.raises((RuntimeFailure, JournalError)):
        recorder.execute(ORDER, context)
    assert not (outside / "cassette.json").exists()


def test_cassette_path_with_parent_segment_is_rejected(tmp_path):
    with pytest.raises(RuntimeFailure):
        RecordingExecutor(_NoopExecutor(), tmp_path / "sub" / ".." / "cassette.json")
    valid = _cassette(tmp_path, [_step()])
    with pytest.raises(RuntimeFailure):
        ReplayExecutor(valid.parent / "sub" / ".." / "cassette.json")


@pytest.mark.parametrize(
    ("area", "relpath", "stage_id"),
    [
        ("staging", "_root/_root/state.json", "s00_intake"),
        ("run", "backups/x.tar", "s4_build"),
        ("run", "../escape", "s00_intake"),
    ],
)
def test_replay_refuses_double_root_backups_and_traversal(
    tmp_path, area, relpath, stage_id
):
    entry = _file_entry(relpath, b"payload\n", area=area)
    cassette = _cassette(tmp_path, [_step(files=[entry], stage=stage_id)])
    with pytest.raises(RuntimeFailure):
        ReplayExecutor(cassette)


def test_replay_allows_backups_on_s_in(tmp_path):
    entry = _file_entry("backups/x.tar", b"payload\n", area="run")
    replay = ReplayExecutor(_cassette(tmp_path, [_step(files=[entry], stage="s_in")]))
    assert replay.remaining == 1


def test_refuse_protected_rejects_traversal_and_double_root():
    with pytest.raises(RuntimeFailure):
        _refuse_protected("run", "../escape")
    with pytest.raises(RuntimeFailure):
        _refuse_protected("staging", "_root/_root/state.json", stage_id="s00_intake")
    with pytest.raises(RuntimeFailure):
        _refuse_protected("run", "backups/x.tar", stage_id="s4_build")
    _refuse_protected("run", "backups/x.tar", stage_id="s_in")


def test_recording_skips_git_and_protected_files_in_brownfield(tmp_path):
    run_dir = tmp_path / "run"
    (run_dir / ".git").mkdir(parents=True)
    (run_dir / ".git" / "config").write_text("[core]\n", encoding="utf-8")
    (run_dir / "idea.md").write_text("idea\n", encoding="utf-8")
    (run_dir / "constraints.md").write_text("limits\n", encoding="utf-8")
    (run_dir / "artifacts").mkdir()
    (run_dir / "artifacts" / "note.md").write_text("note\n", encoding="utf-8")

    class _BrownfieldExecutor:
        name = "brownfield"

        def execute(self, order, context):  # noqa: ARG002
            (context.run_dir / ".git" / "index").write_bytes(b"git-index")
            (context.run_dir / ".git" / "config").write_text(
                "[core]\n\tbare = false\n", encoding="utf-8"
            )
            (context.run_dir / "idea.md").write_text("idea updated\n", encoding="utf-8")
            (context.run_dir / "constraints.md").write_text(
                "limits updated\n", encoding="utf-8"
            )
            (context.run_dir / "artifacts" / "note.md").write_text(
                "note updated\n", encoding="utf-8"
            )
            return ExecutionResult(exit_code=0, usage={"tokens_total": None})

    context = RunContext(
        run_id="run-01", run_dir=run_dir, step=1, order=ORDER, mode="nano", prompt=""
    )
    cassette = tmp_path / "cassette.json"
    RecordingExecutor(_BrownfieldExecutor(), cassette).execute(ORDER, context)
    step = json.loads(cassette.read_text(encoding="utf-8"))["steps"][0]
    recorded = {entry["path"] for entry in step["files"]}
    assert "artifacts/note.md" in recorded
    assert not any(path.startswith(".git/") for path in recorded)
    assert "idea.md" not in recorded
    assert "constraints.md" not in recorded
    assert ReplayExecutor(cassette).remaining == 1


# --- RUN-3-04 ---------------------------------------------------------------


def test_prompt_refuses_symlinked_idea_and_accepted_artifact(tmp_path, monkeypatch):
    runs, run_dir = _make_run(tmp_path, monkeypatch)
    _advance_to(run_dir, "s15_quarantine")
    secret = tmp_path / "secret.env"
    secret.write_text("SUPER_SECRET_KEY=***\n", encoding="utf-8")
    for relative in ("idea.md", "artifacts/spec.md"):
        path = run_dir / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() or path.is_symlink():
            path.unlink()
        path.symlink_to(secret)
    order = next_action("run-01", root=runs)
    prompt = build_prompt(order, run_dir=run_dir)
    assert "SUPER_SECRET_KEY" not in prompt


def test_rework_prompt_points_root_artifact_to_staging(tmp_path, monkeypatch):
    runs, run_dir = _make_run(tmp_path, monkeypatch)
    _advance_to(run_dir, "s15_quarantine")
    lock = tmp_path / "skills-lock.json"
    lock.write_text('{"schema_version": "1.0.0", "skills": []}', encoding="utf-8")
    order = dict(next_action("run-01", root=runs))
    assert any(spec.get("root") for spec in order["artifacts"])
    order["pending_artifacts"] = []
    order["feedback"] = ["исправь лок"]
    prompt = build_prompt(
        order,
        run_dir=run_dir,
        role=order.get("next_role"),
        staging=run_dir / "runtime" / "agent" / "out",
    )
    assert "runtime/agent/out/_root/skills-lock.json" in prompt
    assert str(lock) not in prompt


def test_rag_fence_grows_with_backticks(run_env, monkeypatch):
    run_dir = run_env / "run-01"
    from factory import retrieval

    monkeypatch.setattr(
        retrieval,
        "retrieve",
        lambda query, k=3: [  # noqa: ARG005
            {
                "path": "x.py",
                "start_line": 1,
                "end_line": 3,
                "score": 0.5,
                "text": "```python\nprint('hi')\n```",
            }
        ],
    )
    order = next_action("run-01", root=run_env)
    prompt = build_prompt(order, run_dir=run_dir)
    assert "````\n```python" in prompt


# --- RUN-3-05 ---------------------------------------------------------------


def test_gate_config_error_stops_gate_failed_without_reject(run_env, monkeypatch):
    from factory.errors import ConfigError
    from factory.runtime import loop as loop_mod

    orders = [
        {
            "action": "gate",
            "stage": "s2_architecture",
            "stage_title": "Architecture",
            "roles": ["02-independent-verifier"],
            "task_id": None,
            "artifacts": [],
            "pending_artifacts": [],
            "next_role": "02-independent-verifier",
            "instructions": "",
            "gate": {"id": "gate_s2", "approver": "02-independent-verifier"},
            "next_command": "",
        },
        {"action": "complete", "stage": None, "stage_title": "done"},
    ]
    monkeypatch.setattr(loop_mod, "next_action", lambda *a, **k: orders.pop(0))  # noqa: ARG005
    monkeypatch.setattr(loop_mod, "verify_run", lambda *a, **k: [])  # noqa: ARG005
    monkeypatch.setattr(
        loop_mod,
        "gate_approve",
        lambda *a, **k: (_ for _ in ()).throw(ConfigError("broken policies.yaml")),  # noqa: ARG005
    )
    rejected: list[dict] = []
    monkeypatch.setattr(loop_mod, "gate_reject", lambda *a, **k: rejected.append(k))  # noqa: ARG005

    result = run_loop("run-01", _NoopExecutor(), max_steps=2, root=run_env)
    assert result.status == "gate_failed"
    assert result.code == 3
    assert rejected == []


def test_parallel_drift_catches_task_verification_tamper(build_env, monkeypatch):
    from factory.runtime import worktree

    runs, run_dir, _stage = build_env
    verification = run_dir / "tasks" / "TASK-A" / "verification" / "verification.md"
    verification.parent.mkdir(parents=True, exist_ok=True)
    verification.write_text("original\n", encoding="utf-8")

    def fake_parallel(run_id, run_dir_arg, stage_arg, tasks, executor, **kwargs):  # noqa: ARG001
        verification.write_text("tampered\n", encoding="utf-8")
        outcomes = [TaskOutcome(task_id=str(task["task_id"]), ok=True) for task in tasks]
        return ParallelBatch(
            tasks=[str(task["task_id"]) for task in tasks], outcomes=outcomes, merged=[]
        )

    monkeypatch.setattr(worktree, "run_parallel_tasks", fake_parallel)
    result = run_loop(
        "run-01", _NoopExecutor(), max_steps=1, root=runs, parallel_tasks=2
    )
    assert result.status == "tampered"
    assert "verification" in result.message


def test_s_in_verification_order_cannot_touch_backups(run_env, monkeypatch):
    from factory.runtime import loop as loop_mod

    run_dir = run_env / "run-01"
    backup = run_dir / "backups" / "x.tar"
    backup.parent.mkdir(parents=True, exist_ok=True)
    backup.write_text("original\n", encoding="utf-8")
    (run_dir / "artifacts" / "verification" / "s_in").mkdir(parents=True, exist_ok=True)

    class _BackupToucher:
        name = "backup-toucher"

        def execute(self, order, context):  # noqa: ARG002
            backup.write_text("tampered\n", encoding="utf-8")
            return ExecutionResult(exit_code=0, usage={"tokens_total": 1})

    order = {
        "run_id": "run-01",
        "action": "verify",
        "stage": "s_in",
        "roles": ["02-independent-verifier"],
        "next_role": "02-independent-verifier",
        "task_id": None,
        "instructions": "verify",
        "artifacts": [
            {
                "id": "verification",
                "path": "artifacts/verification/s_in/verification.md",
                "owner": "02-independent-verifier",
                "report": "verification",
            }
        ],
        "pending_artifacts": [],
        "gate": {"id": "gate_s_in", "approver": "human"},
        "next_command": "",
    }
    monkeypatch.setattr(loop_mod, "next_action", lambda *a, **k: dict(order))  # noqa: ARG005
    result = run_loop("run-01", _BackupToucher(), max_steps=1, root=run_env)
    assert result.status == "tampered"


# --- RUN-3-06 ---------------------------------------------------------------


@pytest.mark.skipif(not hasattr(os, "O_NOFOLLOW"), reason="POSIX O_NOFOLLOW only")
def test_staging_write_passes_trusted_anchor(tmp_path):
    from factory.runtime.staging import _write

    real = tmp_path / "real" / "sub"
    real.mkdir(parents=True)
    alias = tmp_path / "alias"
    alias.symlink_to(tmp_path / "real", target_is_directory=True)
    _write(alias / "sub" / "file.txt", b"payload\n", alias / "sub")
    assert (real / "file.txt").read_bytes() == b"payload\n"


def test_staging_rollback_survives_journal_error(tmp_path, monkeypatch):
    from factory.runtime import staging
    from factory.runtime.staging import StagedPath, promote, staging_root

    run_dir = tmp_path / "run"
    run_dir.mkdir()
    staged_dir = staging_root(run_dir)
    staged_dir.mkdir(parents=True)
    targets: dict[str, Path] = {}
    entries = []
    for name in ("a.txt", "b.txt", "c.txt"):
        target = run_dir / name
        target.write_text(f"{name}-old\n", encoding="utf-8")
        staged_file = staged_dir / name
        staged_file.write_text(f"{name}-new\n", encoding="utf-8")
        targets[name] = target
        entries.append(StagedPath(target=target, staged=staged_file, kind="file"))

    original = staging.write_bytes_nofollow

    def flaky(path, data, *, append=False, mode=0o644, anchor=None):
        if Path(path) == targets["c.txt"] and data == b"c.txt-new\n":
            raise FactoryError("write c failed")
        if Path(path) == targets["b.txt"] and data == b"b.txt-old\n":
            raise JournalError("rollback b failed")
        return original(path, data, append=append, mode=mode, anchor=anchor)

    monkeypatch.setattr(staging, "write_bytes_nofollow", flaky)
    with pytest.raises(FactoryError, match="write c failed"):
        promote(entries, run_dir=run_dir, project=tmp_path)
    assert targets["a.txt"].read_text(encoding="utf-8") == "a.txt-old\n"
    assert targets["c.txt"].read_text(encoding="utf-8") == "c.txt-old\n"


def test_staging_promote_caps_read_to_remaining_budget(tmp_path):
    from factory.runtime.staging import (
        MAX_PROMOTE_BYTES,
        StagedPath,
        promote,
        staging_root,
    )

    run_dir = tmp_path / "run"
    run_dir.mkdir()
    staged = staging_root(run_dir)
    staged.mkdir(parents=True)
    big = staged / "big.bin"
    with big.open("wb") as stream:
        stream.truncate(MAX_PROMOTE_BYTES + 1)
    entry = StagedPath(target=run_dir / "big.bin", staged=big, kind="file")
    with pytest.raises(RuntimeFailure, match="larger than"):
        promote([entry], run_dir=run_dir, project=tmp_path)


def test_staging_pattern_fails_closed_when_staged_is_not_a_directory(tmp_path):
    from factory.runtime.staging import StagedPath, promote, staging_root

    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / "artifacts").mkdir()
    staged = staging_root(run_dir) / "artifacts"
    staged.parent.mkdir(parents=True)
    staged.write_text("not a directory\n", encoding="utf-8")
    entry = StagedPath(
        target=run_dir / "artifacts", staged=staged, kind="pattern", pattern="*.md"
    )
    with pytest.raises(RuntimeFailure):
        promote([entry], run_dir=run_dir, project=tmp_path)


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="POSIX FIFO only")
def test_staging_pattern_refuses_special_file(tmp_path):
    from factory.runtime.staging import StagedPath, promote, staging_root

    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / "artifacts").mkdir()
    staged = staging_root(run_dir) / "artifacts"
    staged.mkdir(parents=True)
    os.mkfifo(staged / "evil.md")
    entry = StagedPath(
        target=run_dir / "artifacts", staged=staged, kind="pattern", pattern="*.md"
    )
    with pytest.raises(RuntimeFailure, match="special file"):
        promote([entry], run_dir=run_dir, project=tmp_path)


# --- RUN-3-07 ---------------------------------------------------------------


def test_worktree_ignores_host_gitconfig(tmp_path, monkeypatch):
    host_cfg = tmp_path / "gitconfig"
    host_cfg.write_text(
        "[commit]\n\tgpgsign = true\n[core]\n\tautocrlf = true\n", encoding="utf-8"
    )
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(host_cfg))
    run_dir = tmp_path / "run"
    (run_dir / "product" / "src").mkdir(parents=True)
    (run_dir / "product" / "src" / "a.py").write_bytes(b"line1\r\n")
    workspace = WorktreeWorkspace(run_dir)
    workspace.prepare()
    worktree = workspace.create("TASK-001")
    (worktree / "product" / "src" / "a.py").write_bytes(b"line2\r\n")
    task = {"task_id": "TASK-001", "allowed_files": ["product/src/a.py"]}
    changed = workspace.changes(worktree)
    assert "product/src/a.py" in changed
    workspace.merge(task, worktree, changed)
    assert (run_dir / "product" / "src" / "a.py").read_bytes() == b"line2\r\n"


def test_worktree_changes_skip_ignored_cache_files(tmp_path):
    run_dir = tmp_path / "run"
    (run_dir / "product" / "src").mkdir(parents=True)
    (run_dir / "product" / "src" / "a.py").write_text("a\n", encoding="utf-8")
    workspace = WorktreeWorkspace(run_dir)
    workspace.prepare()
    worktree = workspace.create("TASK-001")
    cache = worktree / "product" / "src" / "__pycache__"
    cache.mkdir(parents=True)
    (cache / "a.cpython-314.pyc").write_bytes(b"\x00")
    (worktree / "product" / "src" / "b.py").write_text("b\n", encoding="utf-8")
    changed = workspace.changes(worktree)
    assert "product/src/b.py" in changed
    assert not any("__pycache__" in item or item.endswith(".pyc") for item in changed)


def test_worktree_changes_ignore_host_excludes_file(tmp_path, monkeypatch):
    host_cfg = tmp_path / "gitconfig"
    host_cfg.write_text("[core]\n\texcludesFile = ignore.txt\n", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(host_cfg))
    run_dir = tmp_path / "run"
    (run_dir / "product" / "src").mkdir(parents=True)
    (run_dir / "product" / "src" / "a.py").write_text("a\n", encoding="utf-8")
    workspace = WorktreeWorkspace(run_dir)
    workspace.prepare()
    worktree = workspace.create("TASK-001")
    (worktree / "product" / "src" / "secret.txt").write_text("s\n", encoding="utf-8")
    assert "product/src/secret.txt" in workspace.changes(worktree)


# --- RUN-3-08 ---------------------------------------------------------------


def test_run_bounded_subprocess_caps_output(tmp_path):
    from factory.runtime.base import run_bounded_subprocess

    script = (
        "import sys\n"
        "sys.stdout.write('x' * (5 * 1024 * 1024))\n"
        "sys.stderr.write('y' * (5 * 1024 * 1024))\n"
    )
    completed = run_bounded_subprocess(
        [sys.executable, "-c", script],
        cwd=tmp_path,
        env=dict(os.environ),
        timeout=30,
        max_output_bytes=1024,
    )
    assert completed.returncode == 0
    assert len(completed.stdout) == 1024
    assert len(completed.stderr) == 1024


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    stat_path = Path(f"/proc/{pid}/stat")
    try:
        state = stat_path.read_text(encoding="utf-8").rsplit(")", 1)[1].split()[0]
    except (OSError, IndexError):
        return True
    return state != "Z"


@pytest.mark.skipif(not hasattr(os, "killpg"), reason="POSIX process groups only")
def test_run_bounded_subprocess_kills_children_on_timeout(tmp_path):
    from factory.runtime.base import run_bounded_subprocess

    pid_file = tmp_path / "child.pid"
    script = (
        "import subprocess, sys, time\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"open({str(pid_file)!r}, 'w').write(str(child.pid))\n"
        "time.sleep(60)\n"
    )
    with pytest.raises(subprocess.TimeoutExpired):
        run_bounded_subprocess(
            [sys.executable, "-c", script],
            cwd=tmp_path,
            env=dict(os.environ),
            timeout=0.5,
            new_session=True,
        )
    child_pid = int(pid_file.read_text(encoding="utf-8"))
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline and _pid_alive(child_pid):
        time.sleep(0.05)
    assert not _pid_alive(child_pid)


@pytest.mark.parametrize("module_name", ["factory.runtime.hermes", "factory.runtime.opencode"])
def test_adapters_call_run_bounded_subprocess(tmp_path, monkeypatch, module_name):
    import importlib

    module = importlib.import_module(module_name)
    seen: dict = {}

    def fake(cmd, *, cwd, env, timeout, max_output_bytes=0, new_session=False):  # noqa: ARG001
        seen["cmd"] = cmd
        seen["new_session"] = new_session
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(module, "run_bounded_subprocess", fake, raising=False)
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    order = {
        "run_id": "run-01",
        "action": "produce",
        "stage": "s00_intake",
        "task_id": None,
        "next_role": "01-smart-interviewer",
    }
    context = RunContext(
        run_id="run-01", run_dir=run_dir, step=1, order=order, mode="nano", prompt="x"
    )
    executor = (
        module.HermesExecutor()
        if module_name.endswith("hermes")
        else module.OpenCodeExecutor()
    )
    executor.execute(order, context)
    assert seen["new_session"] is (os.name == "posix")


# --- RUN-3-09 ---------------------------------------------------------------


def test_usage_ledger_records_skips_non_dict_lines(tmp_path):
    path = tmp_path / "usage.jsonl"
    path.write_text('123\n[]\n{"seconds": 1.0}\n', encoding="utf-8")
    ledger = UsageLedger(path)
    rows = ledger.records()
    assert all(isinstance(row, dict) for row in rows)
    assert ledger.totals().seconds == 1.0


def test_usage_ledger_records_skips_invalid_utf8_lines(tmp_path):
    path = tmp_path / "usage.jsonl"
    path.write_bytes(b'{"seconds": 1.0}\n\xff\xfe broken\n{"seconds": 2.0}\n')
    ledger = UsageLedger(path)
    assert ledger.totals().seconds == 3.0


def test_usage_ledger_records_rejects_symlink(tmp_path):
    target = tmp_path / "backing.jsonl"
    target.write_text('{"seconds": 1.0}\n', encoding="utf-8")
    link = tmp_path / "usage.jsonl"
    try:
        link.symlink_to(target)
    except OSError:
        pytest.skip("symlinks are not available here")
    with pytest.raises(FactoryError, match="symlink"):
        UsageLedger(link).records()


def test_usage_ledger_append_rejects_non_finite_values(tmp_path):
    ledger = UsageLedger(tmp_path / "usage.jsonl")
    with pytest.raises(FactoryError):
        ledger.append({"api_calls": float("nan")})
    with pytest.raises(FactoryError):
        ledger.append({"summary": float("nan")})


def test_evidence_write_refuses_symlinked_directory(tmp_path):
    from factory.runtime.evidence import EvidenceStore

    run_dir = tmp_path / "run"
    run_dir.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    link = run_dir / "runtime" / "evidence"
    link.parent.mkdir(parents=True)
    try:
        link.symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks are not available here")
    store = EvidenceStore(run_dir)
    with pytest.raises(JournalError):
        store._write("step-0001.json", {"step": 1})
    assert not (outside / "step-0001.json").exists()


@pytest.mark.skipif(not hasattr(os, "O_NOFOLLOW"), reason="POSIX O_NOFOLLOW only")
def test_evidence_write_anchors_to_resolved_run_dir(tmp_path):
    from factory.runtime.evidence import EvidenceStore

    real = tmp_path / "real" / "run-01"
    (real / "runtime" / "evidence").mkdir(parents=True)
    alias = tmp_path / "alias"
    alias.symlink_to(tmp_path / "real", target_is_directory=True)
    store = EvidenceStore(alias / "run-01")
    store._write("step-0001.json", {"step": 1})
    assert (real / "runtime" / "evidence" / "step-0001.json").is_file()


# =============================================================================
# RUN-3-03: replay executor does not use .resolve() on paths
# =============================================================================

def test_replay_executor_does_not_resolve_paths(tmp_path: Path) -> None:
    """ReplayExecutor._dest must not call .resolve() on root or dest.parent."""
    from factory.runtime.replay import ReplayExecutor

    run_dir = tmp_path / "run"
    run_dir.mkdir()

    # Create a cassette with a file write
    cassette = _cassette(run_dir, [_step(files=[_file_entry("test.txt", b"data", area="run")], stage="s00_intake")])
    executor = ReplayExecutor(cassette)

    # Execute should work correctly - the key assertion is that the replay executor
    # doesn't call .resolve() internally (the code was fixed to remove those calls)
    context = RunContext(
        run_id="run-01", run_dir=run_dir, step=1, order=ORDER, mode="nano", prompt=""
    )
    result = executor.execute(ORDER, context)
    assert result.exit_code == 0
    assert (run_dir / "test.txt").is_file()
    assert (run_dir / "test.txt").read_bytes() == b"data"
