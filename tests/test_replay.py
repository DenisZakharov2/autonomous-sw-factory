"""Deterministic replay (task 3.3): record a run, play it back, fail closed.

The cassette binds each recorded step to its work order identity
(run/action/stage/task/role); replay writes the recorded bytes into the
staging or run area they came from, and every engine check on the way
(declared artifacts, verifier reports, gates, budgets, drift) runs exactly
as it did live. A corrupt, mismatched or exhausted cassette is a refusal,
never an invented model response.
"""
from __future__ import annotations

import base64
import hashlib
import json
from types import SimpleNamespace

import pytest

from factory.cli.common import _build_executor
from factory.engine import gate_approve, init_run, make_approval_token
from factory.errors import FactoryError
from factory.runtime.base import ExecutionResult, RunContext, RuntimeFailure
from factory.runtime.fake import FakeExecutor
from factory.runtime.loop import run_loop
from factory.runtime.replay import RecordingExecutor, ReplayExecutor
from factory.runtime.sandbox import sandbox_usable
from factory.verify import verify_run

REPLAY_SANDBOX = pytest.mark.skipif(
    not sandbox_usable(network=False),
    reason="host replay sandbox is not usable in this environment",
)

APPROVAL_KEY = b"a" * 32


def _make_run(base, monkeypatch):
    runs = base / "runs"
    runs.mkdir(parents=True)
    monkeypatch.setenv("FACTORY_ROOT", str(base))
    monkeypatch.setenv("FACTORY_RUNS_ROOT", str(runs))
    monkeypatch.setenv("FACTORY_APPROVAL_KEY", APPROVAL_KEY.decode())
    init_run("run-01", "nano", root=runs)
    return runs


def _approve_human(result, runs):
    token = make_approval_token(
        key=APPROVAL_KEY,
        run_id="run-01",
        subject=result.order["gate"]["id"],
        approver="human:test",
        action="approve",
    )
    gate_approve(
        "run-01",
        gate_id=result.order["gate"]["id"],
        approver="human:test",
        evidence=["test approval"],
        root=runs,
        approval_token=token,
    )


def _run_to_completion(executor, runs):
    result = None
    for _ in range(20):
        result = run_loop("run-01", executor, max_steps=30, root=runs)
        if result.code == 2:
            _approve_human(result, runs)
            continue
        return result
    raise AssertionError("run did not finish within the segment budget")


def _artifact_tree(base):
    """Run artifacts by relative path, minus engine bookkeeping.

    `state.json`/journal/`runtime/` are the loop's own files (timestamps and
    hash chain differ between any two runs); `metrics.json` is computed from
    the journal, so it differs too. `AUDIT_TRAIL.md` is generated from the
    journal for the same reason. Everything an executor produced must match.
    """
    run_dir = base / "runs" / "run-01"
    excluded = {"state.json", "blackbox.jsonl", "blackbox.lock", "AUDIT_TRAIL.md",
                "artifacts/metrics.json"}
    tree = {}
    for path in sorted(run_dir.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(run_dir).as_posix()
        if rel.startswith("runtime/") or rel in excluded:
            continue
        tree[rel] = path.read_bytes()
    lock = base / "skills-lock.json"
    if lock.is_file():
        tree["<project>/skills-lock.json"] = lock.read_bytes()
    return tree


def _cassette(tmp_path, steps):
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


def _file_entry(relpath, payload: bytes, area: str = "staging"):
    return {
        "path": relpath,
        "area": area,
        "sha256": hashlib.sha256(payload).hexdigest(),
        "content_b64": base64.b64encode(payload).decode("ascii"),
    }


def _step(files=(), deleted=(), **identity):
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


def _context(tmp_path, order):
    run_dir = tmp_path / "run-01"
    run_dir.mkdir(parents=True, exist_ok=True)
    staging = tmp_path / "staging"
    staging.mkdir(parents=True, exist_ok=True)
    return RunContext(
        run_id="run-01",
        run_dir=run_dir,
        step=1,
        order=order,
        mode="nano",
        prompt="",
        staging_dir=staging,
    )


ORDER = {
    "run_id": "run-01",
    "action": "produce",
    "stage": "s00_intake",
    "task_id": None,
    "next_role": "01-smart-interviewer",
}


@REPLAY_SANDBOX
def test_record_then_replay_reproduces_the_run(tmp_path, monkeypatch):
    base_a = tmp_path / "a"
    runs_a = _make_run(base_a, monkeypatch)
    cassette = tmp_path / "cassette.json"
    recorded = _run_to_completion(RecordingExecutor(FakeExecutor(), cassette), runs_a)
    assert recorded.code == 0
    data = json.loads(cassette.read_text(encoding="utf-8"))
    assert data["steps"], "cassette must contain the recorded steps"
    assert all(step["run_id"] == "run-01" for step in data["steps"])

    base_b = tmp_path / "b"
    runs_b = _make_run(base_b, monkeypatch)
    replay = ReplayExecutor(cassette)
    replayed = _run_to_completion(replay, runs_b)
    assert replayed.code == 0
    assert replay.remaining == 0
    assert _artifact_tree(base_a) == _artifact_tree(base_b)
    run_dir_b = runs_b / "run-01"
    assert verify_run(run_dir_b, "s9_learn", require_gate=True) == []


def test_recording_rewrites_the_cassette_after_every_step(tmp_path, monkeypatch):
    runs = _make_run(tmp_path / "a", monkeypatch)
    cassette = tmp_path / "cassette.json"
    run_loop("run-01", RecordingExecutor(FakeExecutor(), cassette), max_steps=1, root=runs)
    steps = json.loads(cassette.read_text(encoding="utf-8"))["steps"]
    assert len(steps) == 1
    assert steps[0]["stage"] == "s00_intake"


def test_replay_writes_each_file_to_its_recorded_area(tmp_path):
    step = _step(
        files=[
            _file_entry("artifacts/staged.md", b"from staging\n", area="staging"),
            _file_entry("artifacts/direct.md", b"from run\n", area="run"),
        ]
    )
    executor = ReplayExecutor(_cassette(tmp_path, [step]))
    context = _context(tmp_path, ORDER)
    result = executor.execute(ORDER, context)
    assert result.ok
    assert (context.staging_dir / "artifacts" / "staged.md").read_bytes() == b"from staging\n"
    assert (context.run_dir / "artifacts" / "direct.md").read_bytes() == b"from run\n"


class _DeletingExecutor:
    name = "stub-deleter"

    def execute(self, order, context):  # noqa: ARG002
        (context.run_dir / "artifacts" / "gone.md").unlink()
        return ExecutionResult(exit_code=0, usage={"tokens_total": None})


def test_recording_and_replay_capture_deleted_files(tmp_path):
    context = _context(tmp_path, ORDER)
    gone = context.run_dir / "artifacts" / "gone.md"
    gone.parent.mkdir(parents=True, exist_ok=True)
    gone.write_text("to be deleted\n", encoding="utf-8")
    cassette = tmp_path / "cassette.json"
    RecordingExecutor(_DeletingExecutor(), cassette).execute(ORDER, context)
    step = json.loads(cassette.read_text(encoding="utf-8"))["steps"][0]
    assert step["deleted"] == [{"area": "run", "path": "artifacts/gone.md"}]

    replay_context = _context(tmp_path, ORDER)
    victim = replay_context.staging_dir / "artifacts" / "old.md"
    victim.parent.mkdir(parents=True, exist_ok=True)
    victim.write_text("stale\n", encoding="utf-8")
    replay = ReplayExecutor(
        _cassette(
            tmp_path,
            [_step(deleted=[{"area": "staging", "path": "artifacts/old.md"}])],
        )
    )
    assert replay.execute(ORDER, replay_context).ok
    assert not victim.exists()


def test_corrupt_cassette_sha_mismatch_fails_closed(tmp_path):
    entry = _file_entry("artifacts/x.md", b"payload\n")
    entry["content_b64"] = ("A" if entry["content_b64"][0] != "A" else "B") + entry["content_b64"][1:]
    with pytest.raises(RuntimeFailure, match="sha256 mismatch"):
        ReplayExecutor(_cassette(tmp_path, [_step(files=[entry])]))


def test_schema_invalid_cassette_fails_closed(tmp_path):
    entry = _file_entry("artifacts/x.md", b"payload\n", area="nowhere")
    with pytest.raises(RuntimeFailure, match="replay cassette is invalid"):
        ReplayExecutor(_cassette(tmp_path, [_step(files=[entry])]))


def test_missing_cassette_fails_closed(tmp_path):
    with pytest.raises(RuntimeFailure, match="does not exist"):
        ReplayExecutor(tmp_path / "absent.json")


def test_identity_mismatch_fails_closed(tmp_path):
    executor = ReplayExecutor(_cassette(tmp_path, [_step(run_id="other-run")]))
    with pytest.raises(RuntimeFailure, match="replay mismatch"):
        executor.execute(ORDER, _context(tmp_path, ORDER))


def test_exhausted_cassette_fails_closed(tmp_path):
    executor = ReplayExecutor(_cassette(tmp_path, [_step()]))
    context = _context(tmp_path, ORDER)
    assert executor.execute(ORDER, context).ok
    with pytest.raises(RuntimeFailure, match="cassette exhausted"):
        executor.execute(ORDER, context)


def test_protected_path_in_cassette_fails_closed(tmp_path):
    entry = _file_entry("state.json", b"{}\n", area="run")
    with pytest.raises(RuntimeFailure, match="protected"):
        ReplayExecutor(_cassette(tmp_path, [_step(files=[entry])]))


def test_traversal_path_in_cassette_fails_closed(tmp_path):
    entry = _file_entry("../escape.txt", b"escape\n")
    executor = ReplayExecutor(_cassette(tmp_path, [_step(files=[entry])]))
    with pytest.raises(RuntimeFailure, match="escapes"):
        executor.execute(ORDER, _context(tmp_path, ORDER))
    assert not (tmp_path / "escape.txt").exists()


def test_cli_replay_requires_a_cassette(tmp_path):
    missing = SimpleNamespace(executor="replay", replay_from=None, record_replay=None)
    with pytest.raises(FactoryError, match="requires --replay-from"):
        _build_executor(missing)
    recording_a_replay = SimpleNamespace(
        executor="replay", replay_from=str(tmp_path / "c.json"), record_replay=str(tmp_path / "d.json")
    )
    with pytest.raises(FactoryError, match="cannot record a replay"):
        _build_executor(recording_a_replay)
    cassette = _cassette(tmp_path, [_step()])
    built = _build_executor(
        SimpleNamespace(executor="replay", replay_from=str(cassette), record_replay=None)
    )
    assert isinstance(built, ReplayExecutor)
