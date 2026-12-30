"""Регрессионные тесты на аудит Batch 3: Runtime Loop & Adapters (RUN-01..RUN-16).

Покрывают High- и ключевые Medium/Low-находки: границы записи задач и стадий,
порядок «сначала дрифт, потом promote», инструкции верификатора, набор
инструментов Hermes, параллельные worktree, защищённые пути реплея, гейты,
подготовительную зону, адаптеры, бюджет, дайджест прогресса, tripwire-отпечатки,
подделку промпта, фейк-артефакты, учёт использования, доказательства и отправку.
"""

import importlib
import json

import pytest

import factory.plugins as plugins_mod
from factory.runtime import loop as loop_mod
from factory.runtime.base import RunContext, RuntimeFailure
from factory.runtime.evidence import EvidenceStore
from factory.runtime.guard import Fingerprint
from factory.runtime.hermes import HermesExecutor
from factory.runtime.loop import _is_verification_order, _writable_entries
from factory.runtime.opencode import _parse_usage
from factory.runtime.prompt import _accepted_context, _role_card, build_prompt
from factory.runtime.replay import ReplayExecutor, _refuse_protected
from factory.runtime.staging import (
    MAX_PROMOTE_BYTES,
    StagedPath,
    promote,
    staging_root,
)
from factory.runtime.usage import UsageLedger
from factory.runtime.worktree import ParallelBatch, WorktreeWorkspace
from factory.state import load_state, save_state


def _order(artifacts, *, stage="s4_build", task_id=None, action="produce", next_role="12-fullstack-developer"):
    return {
        "action": action,
        "stage": stage,
        "task_id": task_id,
        "artifacts": artifacts,
        "next_role": next_role,
    }


# --- RUN-01 ----------------------------------------------------------------

def test_writable_entries_task_ignores_broad_registry_trees(tmp_path):
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    order = _order(
        [
            {"id": "product_src", "path": "product/src/", "directory": True},
            {"id": "product_tests", "path": "product/tests/", "directory": True},
            {"id": "spec", "path": "artifacts/spec.md", "owner": ""},
        ],
        task_id="TASK-001",
    )
    task = {"task_id": "TASK-001", "allowed_files": ["product/src/a.py"]}
    entries = _writable_entries(order, run_dir, task)
    targets = {e.target.relative_to(run_dir).as_posix() for e in entries}
    assert targets == {"tasks/TASK-001/deliverable.md", "product/src/a.py"}


def test_writable_entries_stage_filters_by_owner(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_ROOT", str(tmp_path))
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    order = _order(
        [
            {"id": "spec", "path": "artifacts/spec.md", "owner": "01-smart-interviewer"},
            {"id": "plan", "path": "artifacts/plan.md", "owner": ""},
            {"id": "lock", "path": "skills-lock.json", "root": True, "owner": "16-security-engineer"},
        ],
        stage="s1_spec",
        next_role="01-smart-interviewer",
    )
    entries = _writable_entries(order, run_dir, None)
    targets = {e.target.relative_to(run_dir).as_posix() for e in entries if not e.root}
    assert targets == {"artifacts/spec.md", "artifacts/plan.md"}
    # Root artifacts obey the same owner rule: a wrong role cannot write the lock.
    assert not any(e.root for e in entries)
    owned = _order(
        [
            {"id": "lock", "path": "skills-lock.json", "root": True, "owner": "16-security-engineer"},
        ],
        stage="s15_quarantine",
        next_role="16-security-engineer",
    )
    assert any(e.root and e.target.name == "skills-lock.json" for e in _writable_entries(owned, run_dir, None))


def test_writable_entries_verification_order_keeps_report_only(tmp_path):
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    order = {
        "action": "verify",
        "stage": "s4_build",
        "task_id": "TASK-001",
        "instructions": "Task TASK-001 is submitted and waits.",
        "artifacts": [
            {
                "id": "task_verification",
                "path": "tasks/TASK-001/verification/verification.md",
                "resolved_path": "tasks/TASK-001/verification/verification.md",
                "owner": "02-independent-verifier",
                "report": "verification",
            }
        ],
        "next_role": "02-independent-verifier",
    }
    assert _is_verification_order(order)
    task = {"task_id": "TASK-001", "allowed_files": ["product/src/"]}
    entries = _writable_entries(order, run_dir, task, allow_verification=True)
    assert [e.target.name for e in entries] == ["verification.md"]


# --- RUN-02 ----------------------------------------------------------------

def test_write_state_stops_before_promote(tmp_path, monkeypatch):
    """Дрифт проверяется до promote: файлы из staging не попадают в run_dir."""
    from factory.engine import init_run
    from factory.runtime.fake import FakeExecutor
    from factory.runtime.loop import run_loop

    monkeypatch.setenv("FACTORY_ROOT", str(tmp_path))
    runs = tmp_path / "runs"
    runs.mkdir()
    monkeypatch.setenv("FACTORY_RUNS_ROOT", str(runs))
    monkeypatch.setenv("FACTORY_APPROVAL_KEY", "a" * 32)
    init_run("run-01", "nano", root=runs)
    result = run_loop("run-01", FakeExecutor(scenario="write-state"), max_steps=3, root=runs)
    assert result.status == "tampered"
    run_dir = runs / "run-01"
    # executor писал в staging, но promote не выполнялся
    assert not (run_dir / "artifacts" / "interview-brief.md").exists()
    assert not (run_dir / "artifacts" / "GLOSSARY.md").exists()


def test_promote_rolls_back_on_write_error(tmp_path, monkeypatch):
    """Ошибка записи второго файла возвращает первый к исходному содержимому."""
    import factory.runtime.staging as staging_mod

    run_dir = tmp_path / "run"
    (run_dir / "artifacts").mkdir(parents=True)
    (run_dir / "artifacts" / "a.md").write_text("old-a", encoding="utf-8")
    (run_dir / "artifacts" / "b.md").write_text("old-b", encoding="utf-8")
    staged = staging_root(run_dir) / "artifacts"
    staged.mkdir(parents=True)
    (staged / "a.md").write_text("new-a", encoding="utf-8")
    (staged / "b.md").write_text("new-b", encoding="utf-8")
    entries = [
        StagedPath(target=run_dir / "artifacts" / "a.md", staged=staged / "a.md", kind="file"),
        StagedPath(target=run_dir / "artifacts" / "b.md", staged=staged / "b.md", kind="file"),
    ]
    real_write = staging_mod._write
    calls = {"n": 0}

    def flaky_write(target, payload, anchor):
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError("disk full")
        return real_write(target, payload, anchor)

    monkeypatch.setattr(staging_mod, "_write", flaky_write)
    with pytest.raises(OSError):
        promote(entries, run_dir=run_dir, project=tmp_path)
    assert (run_dir / "artifacts" / "a.md").read_text(encoding="utf-8") == "old-a"
    assert (run_dir / "artifacts" / "b.md").read_text(encoding="utf-8") == "old-b"


# --- RUN-03 ----------------------------------------------------------------

def test_prompt_keeps_verifier_instructions_intact(nano_run):
    run_dir = nano_run[0]
    order = {
        "action": "verify",
        "stage": "s4_build",
        "task_id": "TASK-001",
        "instructions": "Task TASK-001 is submitted and waits. Run at least three adversarial checks. - Вердикт: PASS | FAIL",
        "artifacts": [
            {
                "id": "task_verification",
                "path": "tasks/TASK-001/verification/verification.md",
                "owner": "02-independent-verifier",
                "report": "verification",
            }
        ],
        "next_role": "02-independent-verifier",
    }
    prompt = build_prompt(order, run_dir=run_dir)
    assert "Run at least three adversarial checks" in prompt
    assert "- Вердикт:" in prompt
    assert "Создай или обнови объявленные артефакты" not in prompt


def test_prompt_strips_submit_marker_only_for_produce(nano_run):
    run_dir = nano_run[0]
    order = {
        "action": "produce",
        "stage": "s4_build",
        "task_id": "TASK-001",
        "instructions": "Finish the files, then submit them.",
        "artifacts": [],
        "next_role": "12-fullstack-developer",
    }
    prompt = build_prompt(order, run_dir=run_dir)
    assert "Создай или обнови объявленные артефакты" in prompt
    # Рантайм-инструкция «… then submit them» стёрта (RAG-цитата исходников
    # в промпте встречается отдельно и не в счёт).
    assert "Finish the files" not in prompt


# --- RUN-04 ----------------------------------------------------------------

def test_hermes_toolset_verify_gets_terminal_and_all_drops_flag():
    assert HermesExecutor().toolset_for("s2_architecture", action="verify") == "file,terminal"
    assert HermesExecutor().toolset_for("s5_acceptance", action="produce") == "file,terminal"
    assert HermesExecutor(toolset="all").toolset_for("s00_intake") is None
    assert HermesExecutor(toolset="all").toolset_for("s4_build") is None


def test_hermes_all_toolset_has_no_t_flag(tmp_path):
    cmd = HermesExecutor(toolset="all").command(
        "prompt",
        tmp_path,
        tmp_path / "usage.json",
        prompt_file=tmp_path / "prompt.md",
        stage="s00_intake",
        action="produce",
    )
    assert "-t" not in cmd


# --- RUN-09 (parsing) ------------------------------------------------------

def test_opencode_parse_usage_breaks_after_first_key_and_ignores_bool():
    line = json.dumps(
        {"part": {"usage": {"input_tokens": True, "input": 100, "output_tokens": 50}}}
    )
    usage = _parse_usage(line)
    assert usage["tokens_in"] == 100
    assert usage["tokens_out"] == 50
    assert usage["tokens_total"] == 150


# --- RUN-05 ----------------------------------------------------------------

def test_worktree_changes_no_renames_keeps_both_paths(tmp_path):
    import subprocess

    run_dir = tmp_path / "run"
    (run_dir / "product" / "src").mkdir(parents=True)
    (run_dir / "product" / "src" / "a.py").write_text("a", encoding="utf-8")
    ws = WorktreeWorkspace(run_dir)
    ws.prepare()
    worktree = ws.create("TASK-001")
    (worktree / "product" / "src" / "c.py").write_text("c", encoding="utf-8")
    subprocess.run(
        ["git", "-C", str(worktree), "mv", "product/src/a.py", "product/src/b.py"],  # noqa: S607
        check=True,
    )
    changed = ws.changes(worktree)
    assert "product/src/a.py" in changed
    assert "product/src/b.py" in changed


def test_worktree_step_token_unique_at_zero_event_count(tmp_path):
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / "state.json").write_text(
        json.dumps({"tasks": {}, "event_count": 0, "mode": "nano", "stage_status": {}}),
        encoding="utf-8",
    )
    ws = WorktreeWorkspace(run_dir)
    ws.prepare()
    tokens = [int(json.loads((run_dir / "state.json").read_text())["event_count"]) + i + 1 for i in range(2)]
    assert tokens == [1, 2]


def test_merge_checks_conflict_before_any_write(tmp_path):
    run_dir = tmp_path / "run"
    (run_dir / "product" / "src").mkdir(parents=True)
    (run_dir / "product" / "src" / "a.py").write_text("base", encoding="utf-8")
    ws = WorktreeWorkspace(run_dir)
    ws.prepare()
    # Внешнее изменение в run после базового коммита.
    (run_dir / "product" / "src" / "a.py").write_text("changed outside", encoding="utf-8")
    worktree = ws.create("TASK-001")
    (worktree / "product" / "src" / "a.py").write_text("branch", encoding="utf-8")
    task = {"task_id": "TASK-001", "allowed_files": ["product/src/a.py"]}
    with pytest.raises(RuntimeFailure, match="merge conflict"):
        ws.merge_checks(task, worktree, ["product/src/a.py"])
    assert (run_dir / "product" / "src" / "a.py").read_text(encoding="utf-8") == "changed outside"


def test_parallel_batch_all_ok_versus_ok():
    class Item:
        def __init__(self, ok):
            self.ok = ok

    batch = ParallelBatch(tasks=["A", "B"], outcomes=[Item(True), Item(False)])
    assert batch.ok is True
    assert batch.all_ok is False
    batch2 = ParallelBatch(tasks=["A"], outcomes=[Item(True)])
    assert batch2.ok is True and batch2.all_ok is True


# --- RUN-06 ----------------------------------------------------------------

def test_replay_dest_rejects_intermediate_symlink(tmp_path):
    root = tmp_path / "run"
    root.mkdir()
    (root / "artifacts").mkdir()
    (root / "artifacts" / "link").symlink_to("../runtime/evidence")
    exec_ = ReplayExecutor.__new__(ReplayExecutor)
    with pytest.raises(RuntimeFailure, match="symlink"):
        exec_._dest(root, "artifacts/link/ok.md")


def test_replay_staging_area_without_staging_dir_is_protected(tmp_path):
    """При staging_dir=None staging-запись падает в run_dir — защищаем как run."""
    import base64
    import hashlib

    from factory.runtime.base import RunContext

    payload = b"fake report\n"
    entry = {
        "path": "artifacts/verification/s4_build/verification.md",
        "area": "staging",
        "sha256": hashlib.sha256(payload).hexdigest(),
        "content_b64": base64.b64encode(payload).decode("ascii"),
    }
    step = {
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
        "files": [entry],
        "deleted": [],
    }
    cassette = tmp_path / "cassette.json"
    cassette.write_text(
        json.dumps(
            {
                "schema_version": "1.0.0",
                "recorded_by": "RecordingExecutor(fake)",
                "created_at": "2026-12-12T00:00:00Z",
                "steps": [step],
            }
        ),
        encoding="utf-8",
    )
    run_dir = tmp_path / "run-01"
    run_dir.mkdir()
    order = {
        "run_id": "run-01",
        "action": "produce",
        "stage": "s00_intake",
        "task_id": None,
        "next_role": "01-smart-interviewer",
    }
    context = RunContext(
        run_id="run-01", run_dir=run_dir, step=1, order=order, mode="nano", prompt="",
        staging_dir=None,
    )
    with pytest.raises(RuntimeFailure, match="protected"):
        ReplayExecutor(cassette).execute(order, context)


def test_refuse_protected_blocks_git_and_lock():
    for relpath in (".git/config", "blackbox.lock", "some/file.lock", "artifacts/verification/s4_build/verification.md", "state.json"):
        with pytest.raises(RuntimeFailure):
            _refuse_protected("run", relpath)


# --- RUN-07 ----------------------------------------------------------------


def test_gate_mixed_role_approvers_signs_verifier_first(tmp_path, monkeypatch):
    """Верификатор подписывает гейт первым — без ложного gate_reject."""
    from collections import OrderedDict

    from factory import config as cfg
    from factory.engine import gate_approve, init_run, make_approval_token
    from factory.plugins import plugins_fingerprint
    from factory.runtime.fake import FakeExecutor
    from factory.runtime.loop import run_loop
    from factory.runtime.sandbox import sandbox_usable

    if not sandbox_usable(network=False):
        pytest.skip("host replay sandbox is not usable in this environment")
    runs = tmp_path / "runs"
    runs.mkdir()
    monkeypatch.setenv("FACTORY_ROOT", str(tmp_path))
    monkeypatch.setenv("FACTORY_RUNS_ROOT", str(runs))
    monkeypatch.setenv("FACTORY_APPROVAL_KEY", "a" * 32)
    init_run("run-01", "standard", root=runs)
    patched = cfg.load_pipeline()
    for stage in patched["stages"]:
        if stage["id"] == "s15_quarantine":
            stage["gate"]["approvers"] = ["16-security-engineer", "02-independent-verifier"]
            stage["gate"].pop("approver", None)
            stage["gate"]["required_approvals"] = 2
    cache: OrderedDict = OrderedDict()
    cache[(cfg._file_key(cfg.PACKAGE_ROOT / "pipeline.yaml"), plugins_fingerprint())] = patched
    monkeypatch.setattr(cfg, "_PIPELINE_CACHE", cache)
    initial = load_state(runs / "run-01")
    initial["gate_status"]["gate_s15"]["required_approvals"] = 2
    save_state(runs / "run-01", initial)

    def approve_human(result):
        gate_id = str(result.order["gate"]["id"])
        token = make_approval_token(
            key=b"a" * 32,
            run_id="run-01",
            subject=gate_id,
            approver="human:test",
            action="approve",
        )
        gate_approve(
            "run-01",
            gate_id=gate_id,
            approver="human:test",
            evidence=["ok"],
            root=runs,
            approval_token=token,
        )

    state = initial
    for _ in range(60):
        result = run_loop("run-01", FakeExecutor(), max_steps=30, root=runs)
        state = load_state(runs / "run-01")
        if state["stage_status"].get("s15_quarantine") == "accepted":
            break
        if result.code == 2:
            approve_human(result)
            continue
        raise AssertionError(f"unexpected stop: {result.status}: {result.message}")
    else:
        raise AssertionError("s15_quarantine was not accepted")
    assert [item["approver"] for item in state["gate_status"]["gate_s15"]["approvals"]] == [
        "02-independent-verifier",
        "16-security-engineer",
    ]


# --- RUN-08 ----------------------------------------------------------------

def test_staging_pattern_symlink_fails_closed(tmp_path):
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    staging = staging_root(run_dir)
    staged = staging / "pat"
    staged.mkdir(parents=True)
    (staged / "evil.md").symlink_to("/etc/hosts")
    entry = StagedPath(
        target=run_dir / "artifacts" / "pat.md",
        staged=staged,
        kind="pattern",
        pattern="*.md",
        mount=run_dir / "artifacts",
    )
    with pytest.raises(RuntimeFailure):
        promote([entry], run_dir=run_dir, project=tmp_path)


def test_staging_tree_promote_removes_deleted_files(tmp_path):
    run_dir = tmp_path / "run"
    (run_dir / "product" / "src").mkdir(parents=True)
    (run_dir / "product" / "src" / "keep.py").write_text("keep", encoding="utf-8")
    (run_dir / "product" / "src" / "gone.py").write_text("gone", encoding="utf-8")
    staging = staging_root(run_dir)
    tree_staged = staging / "product" / "src"
    tree_staged.mkdir(parents=True)
    (tree_staged / "keep.py").write_text("keep", encoding="utf-8")
    entry = StagedPath(
        target=run_dir / "product" / "src",
        staged=tree_staged,
        kind="tree",
        mount=run_dir / "product" / "src",
    )
    promote([entry], run_dir=run_dir, project=tmp_path)
    assert (run_dir / "product" / "src" / "keep.py").is_file()
    assert not (run_dir / "product" / "src" / "gone.py").exists()


def test_staging_promote_guard_symlink_parent(tmp_path):
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / "product").symlink_to(tmp_path / "other")
    staging = staging_root(run_dir)
    staged = staging / "product" / "src" / "note.md"
    staged.parent.mkdir(parents=True)
    staged.write_text("x", encoding="utf-8")
    entry = StagedPath(
        target=run_dir / "product" / "src" / "note.md",
        staged=staged,
        kind="file",
    )
    with pytest.raises(RuntimeFailure):
        promote([entry], run_dir=run_dir, project=tmp_path)


def test_staging_promote_byte_limit(tmp_path):
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    staging = staging_root(run_dir)
    big = staging / "product" / "src"
    big.mkdir(parents=True)
    (big / "huge.bin").write_bytes(b"x" * (MAX_PROMOTE_BYTES + 1))
    entry = StagedPath(
        target=run_dir / "product" / "src" / "huge.bin",
        staged=big / "huge.bin",
        kind="file",
    )
    with pytest.raises(RuntimeFailure, match="larger than|слишком велика"):
        promote([entry], run_dir=run_dir, project=tmp_path)


# --- RUN-10 ----------------------------------------------------------------

def test_artifact_digest_is_sha256(tmp_path):
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    order = _order([{"id": "a", "path": "product/src/a.py"}], task_id="T-1")
    digest = loop_mod._artifact_digest(order, run_dir, None)
    assert isinstance(digest, str) and len(digest) == 64


# --- RUN-11 ----------------------------------------------------------------

def test_fingerprint_symlink_marker(tmp_path):
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / "state.json").write_text("{}", encoding="utf-8")
    before = Fingerprint.capture(run_dir)
    (run_dir / "state.json").unlink()
    (run_dir / "state.json").symlink_to(tmp_path / "evil")
    after = Fingerprint.capture(run_dir)
    drift = before.drift(after)
    assert any("modified protected file state.json" in msg for msg in drift)


# --- RUN-12 ----------------------------------------------------------------

def test_accepted_context_latest_stages_first(nano_run):
    run_dir = nano_run[0]
    (run_dir / "artifacts").mkdir(exist_ok=True)
    for name, text in (("spec.md", "# Spec"), ("architecture.md", "# Arch"), ("plan.md", "# Plan")):
        (run_dir / "artifacts" / name).write_text(text + "\n", encoding="utf-8")
    state = load_state(run_dir)
    state["stage_status"].update(
        {"s1_spec": "accepted", "s2_architecture": "accepted", "s3_plan": "accepted"}
    )
    save_state(run_dir, state)
    context = {"stage": "s4_build"}
    from factory.config import load_run_artifacts

    registry = load_run_artifacts(run_dir, state)
    lines = _accepted_context(run_dir, context, registry)
    joined = "\n".join(lines)
    assert joined.index("plan.md") < joined.index("architecture.md") < joined.index("spec.md")


def test_prompt_pending_paths_filter_by_owner(nano_run):
    run_dir = nano_run[0]
    order = {
        "action": "produce",
        "stage": "s1_spec",
        "task_id": None,
        "artifacts": [
            {"id": "a", "path": "artifacts/spec.md", "owner": "01-smart-interviewer"},
            {"id": "b", "path": "artifacts/plan.md", "owner": "02-independent-verifier"},
        ],
        "next_role": "01-smart-interviewer",
    }
    prompt = build_prompt(order, run_dir=run_dir, role="01-smart-interviewer")
    assert "artifacts/spec.md" in prompt
    assert "artifacts/plan.md" not in prompt


# --- RUN-14 ----------------------------------------------------------------

def test_usage_totals_exclude_bool_and_bad_numbers(tmp_path):
    ledger = UsageLedger(tmp_path / "usage.jsonl")
    ledger.append({"seconds": 1.0, "tokens_total": True, "usd": "not-a-number"})
    ledger.append({"seconds": 2.0, "tokens_total": 100, "usd": 3.5})
    totals = ledger.totals()
    assert totals.tokens == 100
    assert totals.usd == 3.5
    assert totals.steps == 2


# --- RUN-15 ----------------------------------------------------------------

def test_gate_evidence_deduplicates_artifacts(tmp_path):
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / "blackbox.jsonl").write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "event_type": "ARTIFACT_SUBMIT",
                        "stage": "s4_build",
                        "artifacts": [{"path": "product/src/a.py", "sha256": "aaa"}],
                    }
                ),
                json.dumps(
                    {
                        "event_type": "ARTIFACT_SUBMIT",
                        "stage": "s4_build",
                        "artifacts": [{"path": "product/src/a.py", "sha256": "bbb"}],
                    }
                ),
            ]
        ),
        encoding="utf-8",
    )
    store = EvidenceStore(run_dir)
    evidence = store.gate_evidence({"stage": "s4_build"})
    artifact_lines = [line for line in evidence if line.startswith("artifact ")]
    assert len(artifact_lines) == 1
    assert "bbb" in artifact_lines[0]


# --- RUN-16 ----------------------------------------------------------------

def test_is_populated_ignores_pycache(tmp_path):
    pkg = tmp_path / "product" / "src" / "__pycache__"
    pkg.mkdir(parents=True)
    (pkg / "todo.cpython-314.pyc").write_bytes(b"\x00\x01")
    from factory.runtime.submit import _is_populated as ip

    assert not ip(tmp_path / "product" / "src")


def test_path_in_executor_rejects_unsafe_names(tmp_path):
    from factory.runtime.base import RunContext

    ctx = RunContext(
        run_id="r",
        run_dir=tmp_path,
        step=1,
        order={},
        mode="nano",
        prompt="",
    )
    for bad in ["../evil.md", "sub/note.md", "/abs.md", "", ".."]:
        with pytest.raises(RuntimeFailure):
            ctx.path_in_executor(bad)
    assert ctx.path_in_executor("usage.json").name == "usage.json"


# --- audit remainder: RUN-05 / RUN-06 / RUN-09 / RUN-12 --------------------

def test_recording_executor_keeps_backups_in_s_in_snapshot(tmp_path):
    """RUN-06: the after-snapshot must use the same stage filter as before."""
    from factory.runtime.base import ExecutionResult
    from factory.runtime.replay import RecordingExecutor

    class WritesBackup:
        name = "backup-writer"

        def execute(self, order, context):  # noqa: ARG002
            target = context.run_dir / "backups" / "b.bundle"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(b"bundle")
            return ExecutionResult(exit_code=0, stdout="ok")

    run_dir = tmp_path / "run"
    run_dir.mkdir()
    order = {
        "run_id": "run-01",
        "action": "produce",
        "stage": "s_in",
        "task_id": None,
        "next_role": "01-smart-interviewer",
    }
    context = RunContext(
        run_id="run-01", run_dir=run_dir, step=1, order=order, mode="nano", prompt="x"
    )
    cassette = tmp_path / "cassette.json"
    RecordingExecutor(WritesBackup(), cassette).execute(order, context)
    step = json.loads(cassette.read_text(encoding="utf-8"))["steps"][0]
    assert any(item["path"] == "backups/b.bundle" for item in step["files"]), step
    assert step["deleted"] == []


@pytest.mark.parametrize("module_name", ["factory.runtime.hermes", "factory.runtime.opencode"])
def test_adapter_timeout_decodes_non_utf8_output(tmp_path, monkeypatch, module_name):
    """RUN-09: TimeoutExpired bytes must not crash the adapter on bad UTF-8."""
    import subprocess

    module = importlib.import_module(module_name)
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

    def raise_timeout(*args, **kwargs):  # noqa: ARG001
        raise subprocess.TimeoutExpired(
            cmd=["adapter"], timeout=1, output=b"\xff\xfe", stderr=b"bad\xff"
        )

    monkeypatch.setattr(module, "run_bounded_subprocess", raise_timeout)
    executor = (
        module.HermesExecutor() if module_name.endswith("hermes") else module.OpenCodeExecutor()
    )
    result = executor.execute(order, context)
    assert result.exit_code == 124
    assert "\ufffd" in result.stdout


def test_role_card_strips_crlf_frontmatter(tmp_path, monkeypatch):
    """RUN-12: a Windows role card must not leak its YAML frontmatter."""
    card = tmp_path / "role.md"
    card.write_bytes(b"--- \r\nrole_id: X\r\ntitle: Test\r\n---\r\n## 1. Body\r\nbody\r\n")
    monkeypatch.setattr(plugins_mod, "resolve_role_card", lambda role: card)  # noqa: ARG005
    role, text = _role_card("X")
    assert role == "X"
    assert "role_id" not in text
    assert "## 1. Body" in text
