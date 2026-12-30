"""Wave 3 code-review regressions: staging, replay, worktrees and replay checks."""
from __future__ import annotations

import base64
import hashlib
import json
import os
import sys
from pathlib import Path

import pytest

from factory.engine import init_run
from factory.host_verify import (
    OUTPUT_LIMIT,
    _forbidden_execution_flag,
    _product_has_files,
    _run,
)
from factory.runtime import hermes, staging
from factory.runtime.base import RunContext, RuntimeFailure
from factory.runtime.loop import (
    _is_verification_order,
    _writable_entries,
    run_loop,
)
from factory.runtime.opencode import _parse_usage
from factory.runtime.prompt import build_prompt
from factory.runtime.replay import ReplayExecutor, _refuse_protected
from factory.runtime.staging import (
    WritableEntry,
    _copy_tree,
    _tree_files,
    build_plan,
    cleanup,
    prepare,
    promote,
    staging_root,
)
from factory.runtime.worktree import WorktreeWorkspace


@pytest.fixture()
def run_env(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_ROOT", str(tmp_path))
    runs = tmp_path / "runs"
    runs.mkdir()
    monkeypatch.setenv("FACTORY_RUNS_ROOT", str(runs))
    run_dir, _state, _event = init_run("run-01", "nano", root=runs)
    return runs, run_dir


def test_tree_files_enforces_limits_before_reading(tmp_path, monkeypatch):
    root = tmp_path / "tree"
    root.mkdir()
    for name in ("a.txt", "b.txt", "c.txt"):
        (root / name).write_text("payload\n", encoding="utf-8")
    calls: list[str] = []
    original = staging._read_regular

    def recording(path, *, max_bytes=staging.MAX_FILE_BYTES):
        calls.append(path.name)
        return original(path, max_bytes=max_bytes)

    monkeypatch.setattr(staging, "_read_regular", recording)
    monkeypatch.setattr(staging, "MAX_PROMOTE_FILES", 2)
    with pytest.raises(RuntimeFailure, match="promote"):
        _tree_files(root, ("product", "src"))
    assert len(calls) == 2

    monkeypatch.setattr(staging, "MAX_PROMOTE_FILES", 4096)
    monkeypatch.setattr(staging, "MAX_PROMOTE_BYTES", 5)
    with pytest.raises(RuntimeFailure):
        _tree_files(root, ("product", "src"))


def test_root_artifact_prepare_rejects_nonregular_and_hardlinked(tmp_path):
    run = tmp_path / "run"
    run.mkdir()
    project = tmp_path / "project"
    project.mkdir()
    target = project / "skills-lock.json"

    def plan_for(entry_target: Path):
        return build_plan(
            [WritableEntry(target=entry_target, kind="file", root=True)],
            run_dir=run,
            project=project,
            staging=staging_root(run),
            allow_project_root=True,
        )

    target.mkdir()
    with pytest.raises(RuntimeFailure, match="non-regular root artifact"):
        prepare(plan_for(target), run_dir=run)

    target.rmdir()
    source = project / "other.json"
    source.write_text("{}\n", encoding="utf-8")
    try:
        os.link(source, target)
    except OSError:
        pytest.skip("hard links are not available here")
    with pytest.raises(RuntimeFailure, match="hard-linked root artifact"):
        prepare(plan_for(target), run_dir=run)


def test_promote_rejects_hardlinked_existing_target(tmp_path):
    run = tmp_path / "run"
    run.mkdir()
    (run / "state.json").write_text("{}\n", encoding="utf-8")
    target_dir = run / "product" / "src"
    target_dir.mkdir(parents=True)
    try:
        os.link(run / "state.json", target_dir / "a.txt")
    except OSError:
        pytest.skip("hard links are not available here")
    plan = build_plan(
        [WritableEntry(target=target_dir, kind="tree")],
        run_dir=run,
        project=tmp_path,
        staging=staging_root(run),
        allow_project_root=True,
    )
    prepared = prepare(plan, run_dir=run)
    staged = staging_root(run) / "product" / "src" / "a.txt"
    staged.write_text("new\n", encoding="utf-8")
    with pytest.raises(RuntimeFailure, match="hard-linked"):
        promote(plan, run_dir=run, project=tmp_path)
    cleanup(prepared, run_dir=run)


@pytest.mark.skipif(os.name != "posix", reason="chmod semantics are POSIX-only")
def test_staging_cleanup_removes_readonly_tree(tmp_path):
    run = tmp_path / "run"
    locked = staging_root(run) / "product" / "src"
    locked.mkdir(parents=True)
    (locked / "a.txt").write_text("x\n", encoding="utf-8")
    locked.chmod(0o500)
    (locked / "a.txt").chmod(0o400)
    cleanup(staging.PreparedStaging(), run_dir=run)
    assert not staging_root(run).exists()


def test_copy_tree_rejects_symlink_subdirectory(tmp_path):
    source = tmp_path / "source"
    (source / "real").mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    try:
        (source / "linked").symlink_to(outside, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not available here")
    with pytest.raises(RuntimeFailure, match="symlinked directory"):
        _copy_tree(source, tmp_path / "destination")


def test_build_plan_deduplicates_nested_entries(tmp_path):
    run = tmp_path / "run"
    run.mkdir()
    tree = WritableEntry(target=run / "product" / "src", kind="tree")
    nested = WritableEntry(target=run / "product" / "src" / "a.py", kind="file")
    for entries in ([tree, nested], [nested, tree]):
        plan = build_plan(
            entries,
            run_dir=run,
            project=tmp_path,
            staging=staging_root(run),
            allow_project_root=True,
        )
        assert len(plan) == 1
        assert plan[0].kind == "tree"


def _cassette(tmp_path: Path, steps: list[dict]) -> Path:
    path = tmp_path / "cassette.json"
    path.write_text(
        json.dumps(
            {
                "schema_version": "1.0.0",
                "recorded_by": "RecordingExecutor(fake)",
                "created_at": "2026-12-28T00:00:00Z",
                "steps": steps,
            }
        ),
        encoding="utf-8",
    )
    return path


def _step(files=(), deleted=()) -> dict:
    return {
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


def _file_entry(relpath: str, payload: bytes, area: str = "staging") -> dict:
    return {
        "path": relpath,
        "area": area,
        "sha256": hashlib.sha256(payload).hexdigest(),
        "content_b64": base64.b64encode(payload).decode("ascii"),
    }


def test_replay_deleted_staging_fallback_blocks_witness(tmp_path):
    order = {
        "run_id": "run-01",
        "action": "produce",
        "stage": "s00_intake",
        "task_id": None,
        "next_role": "01-smart-interviewer",
    }
    run_dir = tmp_path / "run-01"
    victim = run_dir / "artifacts" / "verification" / "s4_build" / "verification.md"
    victim.parent.mkdir(parents=True)
    victim.write_text("witness\n", encoding="utf-8")
    cassette = _cassette(
        tmp_path,
        [
            _step(
                deleted=[
                    {
                        "area": "staging",
                        "path": "artifacts/verification/s4_build/verification.md",
                    }
                ]
            )
        ],
    )
    executor = ReplayExecutor(cassette)
    context = RunContext(
        run_id="run-01",
        run_dir=run_dir,
        step=1,
        order=order,
        mode="nano",
        prompt="",
        staging_dir=None,
    )
    with pytest.raises(RuntimeFailure, match="protected"):
        executor.execute(order, context)
    assert victim.is_file()


def test_replay_refuses_normalized_runtime_paths():
    for area, path in (
        ("staging", "_root/runtime/usage.jsonl"),
        ("run", "runtime/usage.jsonl"),
        ("staging", "runtime/agent/out/x"),
        ("staging", "_root/_root/state.json"),
    ):
        with pytest.raises(RuntimeFailure, match="protected|invalid"):
            _refuse_protected(area, path)


def test_verifier_on_s_in_has_no_backups_write_or_prompt(run_env):
    _runs, run_dir = run_env
    order = {
        "action": "verify",
        "stage": "s_in",
        "run_id": "run-01",
        "task_id": None,
        "artifacts": [
            {
                "id": "stage_verification",
                "path": "artifacts/verification/s_in/verification.md",
                "resolved_path": "artifacts/verification/s_in/verification.md",
                "owner": "02-independent-verifier",
                "report": "verification",
            }
        ],
        "pending_artifacts": [],
        "next_role": "02-independent-verifier",
    }
    assert _is_verification_order(order)
    entries = _writable_entries(
        order, run_dir, None, allow_verification=_is_verification_order(order)
    )
    assert "backups" not in {item.target.name for item in entries}
    prompt = build_prompt(order, run_dir=run_dir, role="02-independent-verifier")
    allowed = prompt.split("# Разрешённые пути", 1)[1].split("\n# ", 1)[0]
    assert "- `backups/`" not in allowed

    produce = dict(
        order,
        action="produce",
        next_role="01-smart-interviewer",
        artifacts=[dict(order["artifacts"][0], report=None)],
    )
    produce_entries = _writable_entries(
        produce, run_dir, None, allow_verification=_is_verification_order(produce)
    )
    assert "backups" in {item.target.name for item in produce_entries}


def test_worktree_rejects_directory_substitution_and_rolls_back(tmp_path):
    run_dir = tmp_path / "run"
    (run_dir / "product" / "src").mkdir(parents=True)
    (run_dir / "product" / "src" / "a.py").write_text("old a\n", encoding="utf-8")
    (run_dir / "product" / "src" / "b.py").write_text("old b\n", encoding="utf-8")
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    workspace = WorktreeWorkspace(run_dir)

    task = {"task_id": "TASK-1", "allowed_files": ["product/src/a.py"]}
    with pytest.raises(RuntimeFailure, match="outside Allowed Files"):
        workspace.merge_checks(task, worktree, ["product/src/a.py/inner.py"])

    source_dir = worktree / "product" / "src"
    source_dir.mkdir(parents=True)
    (source_dir / "a.py").write_text("new a\n", encoding="utf-8")
    outside = tmp_path / "outside.txt"
    outside.write_text("outside\n", encoding="utf-8")
    try:
        os.link(outside, source_dir / "b.py")
    except OSError:
        pytest.skip("hard links are not available here")
    checks = [
        (run_dir / "product" / "src" / "a.py", b"old a\n", b"old a\n"),
        (run_dir / "product" / "src" / "b.py", b"old b\n", b"old b\n"),
    ]
    with pytest.raises(RuntimeFailure, match="hard-linked"):
        workspace.apply_merge(
            checks, ["product/src/a.py", "product/src/b.py"], worktree
        )
    assert (run_dir / "product" / "src" / "a.py").read_text(encoding="utf-8") == "old a\n"
    assert (run_dir / "product" / "src" / "b.py").read_text(encoding="utf-8") == "old b\n"


def test_host_verify_forbidden_flags():
    assert _forbidden_execution_flag(["go", "test", "-exec=true", "./..."]) == "-exec"
    assert _forbidden_execution_flag(["go", "test", "-n", "./..."]) == "-n"
    assert _forbidden_execution_flag(["pytest", "-kcheckout"]) is None
    assert _forbidden_execution_flag(["pytest", "-mcore"]) is None
    assert _forbidden_execution_flag(["pytest", "-Wonce"]) is None
    assert _forbidden_execution_flag(["pytest", "-qc"]) == "-c"
    assert _forbidden_execution_flag(["pytest", "--setup-plan"]) == "--setup-plan"
    assert _forbidden_execution_flag(["pytest", "--cache-show"]) == "--cache-show"
    assert _forbidden_execution_flag(["cargo", "test", "--no-run"]) == "--no-run"
    assert _forbidden_execution_flag(["vitest", "run", "--showConfig"]) == "--showConfig"


def test_host_verify_refuses_symlinked_product_root(tmp_path):
    run = tmp_path / "run-01"
    run.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "x.py").write_text("x = 1\n", encoding="utf-8")
    try:
        (run / "product").symlink_to(outside, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not available here")
    with pytest.raises(RuntimeFailure, match="symlink"):
        _product_has_files(run)


def test_host_verify_caps_streamed_output(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "factory.host_verify.sandbox_capability",
        lambda network=False: (True, ""),  # noqa: ARG005
    )
    monkeypatch.setattr(
        "factory.host_verify._sandboxed",
        lambda argv, run_dir, cwd=None: list(argv),  # noqa: ARG005
    )
    monkeypatch.setattr("factory.host_verify.OUTPUT_LIMIT", 100)
    code, output, problem = _run(
        [sys.executable, "-c", "print('x' * 1000)"], tmp_path, 10
    )
    assert problem is None
    assert code == 0
    assert output.count("x") == 100
    assert "output truncated" in output
    assert OUTPUT_LIMIT == 4 * 1024 * 1024


def test_adapter_usage_parsers_reject_bad_values(tmp_path, monkeypatch):
    monkeypatch.setattr(hermes, "MAX_USAGE_BYTES", 64)
    bad = tmp_path / "bad.json"
    bad.write_text('{"total_tokens": NaN}', encoding="utf-8")
    assert hermes._read_usage(bad) == {}
    bad.write_text("[1, 2, 3]", encoding="utf-8")
    assert hermes._read_usage(bad) == {}
    bad.write_text('{"total_tokens": ' + "1" * 100 + "}", encoding="utf-8")
    assert hermes._read_usage(bad) == {}
    assert hermes._number(float("inf")) is None
    assert hermes._number(float("nan")) is None
    assert hermes._number(True) is None
    assert hermes._number(10) == 10

    parsed = _parse_usage('{"part":{"usage":{"input":10,"output":5},"cost":0.5}}')
    assert parsed["tokens_total"] == 15
    assert parsed["usd"] == pytest.approx(0.5)
    assert _parse_usage('{"part":{"usage":{"input":10},"cost":NaN}}')["tokens_total"] is None
    assert _parse_usage('{"part":{"usage":{"input":NaN}}}')["tokens_total"] is None


def test_hermes_removes_stale_usage_before_running(run_env, monkeypatch):
    _runs, run_dir = run_env
    order = {"action": "produce", "stage": "s00_intake", "next_role": "role", "run_id": "run-01"}
    context = RunContext(
        run_id="run-01",
        run_dir=run_dir,
        step=1,
        order=order,
        mode="nano",
        prompt="prompt",
        runtime_dir=run_dir / "runtime",
    )
    usage_path = context.path_in_executor(f"usage-{context.step_token}.json")
    usage_path.parent.mkdir(parents=True, exist_ok=True)
    usage_path.write_text('{"total_tokens": 999}\n', encoding="utf-8")
    observed: list[bool] = []

    class Completed:
        returncode = 0
        stdout = "ok"
        stderr = ""

    def fake_run(*args, **kwargs):  # noqa: ARG001
        observed.append(usage_path.exists())
        return Completed()

    monkeypatch.setattr(hermes, "run_bounded_subprocess", fake_run)
    result = hermes.HermesExecutor(binary="hermes", timeout=5).execute(order, context)
    assert result.exit_code == 0
    assert observed == [False]


def test_hermes_keeps_pid_file_when_stop_fails(run_env, monkeypatch):
    _runs, run_dir = run_env
    order = {"action": "produce", "stage": "s00_intake", "next_role": "role", "run_id": "run-01"}
    context = RunContext(
        run_id="run-01",
        run_dir=run_dir,
        step=1,
        order=order,
        mode="nano",
        prompt="prompt",
        runtime_dir=run_dir / "runtime",
    )
    removed: list[tuple[str, int | str]] = []
    monkeypatch.setattr(
        "factory.runtime.isolation.remove_pid_file",
        lambda run_id, seq: removed.append((run_id, seq)),
    )
    monkeypatch.setattr(
        hermes,
        "sandbox_command",
        lambda cmd, *a, **k: list(cmd),  # noqa: ARG005
    )

    def timeout(*args, **kwargs):  # noqa: ARG001
        raise hermes.subprocess.TimeoutExpired(cmd=["hermes"], timeout=1)

    monkeypatch.setattr(hermes, "run_bounded_subprocess", timeout)
    executor = hermes.HermesExecutor(
        binary="hermes", timeout=1, executor_user="factory-executor"
    )
    monkeypatch.setattr(executor, "_stop_executor", lambda _ctx: "failed to stop")
    result = executor.execute(order, context)
    assert result.exit_code == 124
    assert removed == []

    monkeypatch.setattr(executor, "_stop_executor", lambda _ctx: "")
    executor.execute(order, context)
    assert removed == [("run-01", 1)]


def test_loop_closes_span_when_next_action_raises(run_env, monkeypatch):
    from factory.observability import SpanRecorder
    from factory.runtime import loop

    runs, _run_dir = run_env
    recorder = SpanRecorder()

    def boom(*args, **kwargs):  # noqa: ARG001
        raise ValueError("engine blew up")

    monkeypatch.setattr(loop, "next_action", boom)
    with pytest.raises(ValueError, match="engine blew up"):
        run_loop("run-01", hermes.HermesExecutor(), max_steps=1, root=runs, span_recorder=recorder)
    loop_spans = [span for span in recorder.spans if span.name == "factory.run_loop"]
    assert len(loop_spans) == 1
    assert loop_spans[0].status == "error"


def test_loop_budget_stop_happens_before_staging(run_env, monkeypatch):
    from factory.runtime import loop
    from factory.runtime.fake import FakeExecutor

    runs, run_dir = run_env
    monkeypatch.setattr(
        loop.UsageLedger,
        "budget_violation",
        lambda self, budget, enforce=None: "over budget",  # noqa: ARG005
    )
    result = run_loop(
        "run-01", FakeExecutor(), max_steps=1, root=runs, budget={"tokens": 0}
    )
    assert result.status == "budget"
    assert not staging_root(run_dir).exists()
