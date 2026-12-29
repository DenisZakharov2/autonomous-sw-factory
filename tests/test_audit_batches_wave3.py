"""Audit batches 1-8, wave 3 regressions: locking, atomicity, timeouts, parity."""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

import pytest
from conftest import write_task_verification

from factory.engine import gate_approve, make_approval_token, submit_work
from factory.engine import gates as gates_mod
from factory.errors import RunError
from factory.journal import read_events
from factory.state import load_state

BRIEF = (
    "## 1. Цель (JTBD)\n\nХранить задачи.\n"
    "## 2. Out-of-Scope\n\nНет синхронизации.\n"
    "## 3. Требования\n\nОдна задача — одна строка.\n"
    "## 4. Профиль\n\nОдин пользователь.\n"
)
GLOSSARY = "## Термины\n\nЗадача — единица работы.\n"


def _write(run: Path, relative: str, text: str) -> Path:
    path = run / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _submit_intake(run: Path) -> dict:
    _write(run, "artifacts/interview-brief.md", BRIEF)
    _write(run, "artifacts/GLOSSARY.md", GLOSSARY)
    return submit_work(
        run.name,
        stage_id="s00_intake",
        role="01-smart-interviewer",
        artifacts=["artifacts/interview-brief.md", "artifacts/GLOSSARY.md"],
        root=run.parent,
    )


# -- ENG-2A-07: JTI store decode errors and bounded legacy expiry ------------


def _jti_store(tmp_path: Path, monkeypatch) -> Path:
    monkeypatch.setenv("FACTORY_CHECKPOINT_DIR", str(tmp_path / "ckpt"))
    store = gates_mod._jti_store_path()
    store.parent.mkdir(parents=True, exist_ok=True)
    return store


def test_non_utf8_jti_store_fails_closed(approval_dir):
    store = gates_mod._jti_store_path()
    store.write_bytes(b"\xff\xfe not utf-8")
    with pytest.raises(RunError, match="approval token store is unavailable"):
        gates_mod._is_jti_spent("any-jti")
    with pytest.raises(RunError, match="approval token store is unavailable"):
        gates_mod._spend_jti("any-jti")


def test_non_utf8_jti_store_leaves_the_gate_decision_untouched(
    nano_run, monkeypatch
):
    run, _, _ = nano_run
    monkeypatch.setenv("FACTORY_APPROVAL_KEY", "a" * 32)
    store = _jti_store(run.parent, monkeypatch)
    _submit_intake(run)
    store.write_bytes(b"\xff\xfe not utf-8")

    token = make_approval_token(
        key=b"a" * 32,
        run_id="run-01",
        subject="gate_s00",
        approver="human:alice",
        action="approve",
    )
    with pytest.raises(RunError, match="approval token store is unavailable"):
        gate_approve(
            "run-01",
            gate_id="gate_s00",
            approver="human:alice",
            evidence=["ok"],
            root=run.parent,
            approval_token=token,
        )
    state = load_state(run)
    assert state["gate_status"]["gate_s00"]["status"] == "pending"
    assert state["stage_status"]["s00_intake"] == "review"
    assert not any(
        event["event_type"] == "GATE_DECISION"
        for event in read_events(run / "blackbox.jsonl")
    )


def test_legacy_jti_entries_expire_on_a_bounded_window(approval_dir):
    store = gates_mod._jti_store_path()
    store.write_text(
        json.dumps({"spent_jtis": ["legacy-jti"]}),
        encoding="utf-8",
    )
    assert gates_mod._is_jti_spent("legacy-jti")
    old = time.time() - gates_mod.MAX_APPROVAL_TTL_S - 60
    os.utime(store, (old, old))
    assert not gates_mod._is_jti_spent("legacy-jti")


def test_malformed_jti_expiry_is_bounded_not_renewed(approval_dir):
    store = gates_mod._jti_store_path()
    store.write_text(
        json.dumps(
            {
                "spent_jtis": ["bad-expiry", "bool-expiry"],
                "expires_at": {"bad-expiry": "soon", "bool-expiry": True},
            }
        ),
        encoding="utf-8",
    )
    old = time.time() - gates_mod.MAX_APPROVAL_TTL_S - 60
    os.utime(store, (old, old))
    assert not gates_mod._is_jti_spent("bad-expiry")
    assert not gates_mod._is_jti_spent("bool-expiry")


def test_empty_jti_store_without_expires_at_stays_valid(approval_dir):
    store = gates_mod._jti_store_path()
    store.write_text(json.dumps({"spent_jtis": []}), encoding="utf-8")
    assert gates_mod._load_jti_store() == set()


@pytest.fixture()
def approval_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_APPROVAL_KEY", "a" * 32)
    return _jti_store(tmp_path, monkeypatch)


# -- ENG-2A-13: init_run holds the init lock through full initialisation ------


def test_concurrent_force_init_cannot_archive_a_half_initialised_run(
    tmp_path, monkeypatch
):
    from factory.engine import lifecycle
    from factory.journal import read_events, verify_chain
    from factory.state import load_state

    base = tmp_path / "runs"
    base.mkdir()
    entered = threading.Event()
    release = threading.Event()
    paused = {"done": False}
    original = lifecycle.safe_write_text

    def paused_write(path, text):
        if not paused["done"]:
            paused["done"] = True
            entered.set()
            assert release.wait(timeout=10)
        return original(path, text)

    monkeypatch.setattr(lifecycle, "safe_write_text", paused_write)
    results: dict[str, tuple] = {}
    errors: list[BaseException] = []

    def run_init(tag: str) -> None:
        try:
            results[tag] = lifecycle.init_run(
                "run-01", "nano", root=base, force=True
            )
        except BaseException as exc:  # noqa: BLE001 - collected for the assertion
            errors.append(exc)

    first = threading.Thread(target=run_init, args=("first",), daemon=True)
    first.start()
    assert entered.wait(timeout=10)
    second = threading.Thread(target=run_init, args=("second",), daemon=True)
    second.start()
    second.join(timeout=1.0)
    blocked = second.is_alive()
    release.set()
    first.join(timeout=20)
    second.join(timeout=20)

    assert not errors, errors
    assert not first.is_alive() and not second.is_alive()
    assert blocked, "second init_run archived a half-initialised run"
    target = base / "run-01"
    for sub in (
        "backups", "artifacts", "artifacts/verification", "runtime/evidence",
        "tasks", "product/src",
    ):
        assert (target / sub).is_dir(), sub
    assert (target / "runtime" / "usage.jsonl").is_file()
    assert (target / "state.json").is_file()
    events = read_events(target / "blackbox.jsonl")
    assert [event["event_type"] for event in events] == ["INIT"]
    assert load_state(target)["event_count"] == 1
    assert verify_chain(target / "blackbox.jsonl", target / "state.json") == []
    assert results["second"][2]["event_type"] == "INIT"

    archives = list((base / ".archive").iterdir())
    assert len(archives) == 1
    archived = archives[0]
    assert (archived / "state.json").is_file()
    assert (archived / "runtime" / "usage.jsonl").is_file()
    archived_events = read_events(archived / "blackbox.jsonl")
    assert [event["event_type"] for event in archived_events] == ["INIT"]
    archived_state = json.loads((archived / "state.json").read_text(encoding="utf-8"))
    assert archived_state["event_count"] == 1
    assert archived_state["last_event_hash"] == archived_events[-1]["hash"]


# -- ENG-2B-01: blocked work order reuses the loaded state snapshot ----------

PLAN = (
    "# Plan\n## 1. Задачи\n"
    "| `task_id` | Роль | `REQ` | `depends_on` | `Allowed Files` | Проверка |\n"
    "| :--- | :--- | :--- | :--- | :--- | :--- |\n"
    "| `TASK-001` | `12-fullstack-developer` | `REQ-001` | `-` | "
    "`product/src/todo.py` | `true` |\n"
    "## 2. Покрытие REQ\n`REQ-001`\n"
)


def _advance_to_build(run: Path) -> None:
    from factory.config import load_pipeline
    from factory.state import save_state

    pipeline = load_pipeline()
    state = load_state(run)
    order = {stage["id"]: stage["order"] for stage in pipeline["stages"]}
    for stage in pipeline["stages"]:
        if stage["order"] < order["s4_build"]:
            state["stage_status"][stage["id"]] = "accepted"
            state["gate_status"][stage["gate"]["id"]]["status"] = "approved"
    state["restore_drill_passed"] = True
    state["human_spec_approved"] = True
    state["stage_status"]["s4_build"] = "in_progress"
    state["current_stage"] = "s4_build"
    save_state(run, state)


def test_blocked_stage_work_order_uses_the_loaded_state_snapshot(
    nano_run, monkeypatch
):
    from factory.engine import next as next_mod
    from factory.engine.next import next_action
    from factory.state import save_state

    run, _, _ = nano_run
    state = load_state(run)
    state["stage_status"]["s00_intake"] = "escalated"
    state["gate_status"]["gate_s00"]["attempts"] = 2
    save_state(run, state)

    calls: list[Path] = []
    original = next_mod.load_state

    def counting(path):
        calls.append(path)
        return original(path)

    monkeypatch.setattr(next_mod, "load_state", counting)
    order = next_action("run-01", root=run.parent)
    assert order["action"] == "blocked"
    assert order["task_id"] is None
    assert len(calls) == 1
    assert order["recovery"]["current_attempt"] == 2
    assert order["recovery"]["autonomy_level"] == "strict"
    assert isinstance(order["recovery"]["max_attempts"], int)


def test_blocked_task_work_order_uses_the_loaded_state_snapshot(
    nano_run, monkeypatch
):
    from factory.engine import import_plan
    from factory.engine import next as next_mod
    from factory.engine.next import next_action
    from factory.state import save_state

    run, _, _ = nano_run
    _advance_to_build(run)
    _write(run, "artifacts/plan.md", PLAN)
    import_plan("run-01", root=run.parent)
    state = load_state(run)
    state["tasks"]["TASK-001"]["status"] = "escalated"
    state["tasks"]["TASK-001"]["attempts"] = 3
    save_state(run, state)

    calls: list[Path] = []
    original = next_mod.load_state

    def counting(path):
        calls.append(path)
        return original(path)

    monkeypatch.setattr(next_mod, "load_state", counting)
    order = next_action("run-01", root=run.parent)
    assert order["action"] == "blocked"
    assert order["task_id"] == "TASK-001"
    assert len(calls) == 1
    assert order["recovery"]["current_attempt"] == 3
    assert order["recovery"]["autonomy_level"] == "strict"
    assert isinstance(order["recovery"]["max_attempts"], int)


# -- ENG-2B-08: task_reject checks FAIL report freshness ----------------------

DELIVERABLE = (
    "## 1. Что сделано\n\nСделано.\n"
    "## 2. REQ\n\nREQ-001.\n"
    "## 3. Проверка\n\npytest.\n"
    "## 4. Diff\n\nНовый файл.\n"
)


@pytest.fixture()
def task_run(tmp_path):
    from factory.engine import import_plan, init_run

    run_dir, _, _ = init_run("run-01", "nano", root=tmp_path)
    _advance_to_build(run_dir)
    _write(run_dir, "artifacts/plan.md", PLAN)
    _write(run_dir, "product/tests/test_cli.py", "def test_ok():\n    assert True\n")
    import_plan("run-01", root=tmp_path)
    return run_dir


def _submit_task(run: Path, body: str) -> None:
    from factory.engine import task_claim, task_submit

    _write(run, "product/src/todo.py", body)
    _write(run, "tasks/TASK-001/deliverable.md", DELIVERABLE)
    if load_state(run)["tasks"]["TASK-001"]["status"] == "pending":
        task_claim("run-01", "TASK-001", "12-fullstack-developer", root=run.parent)
    task_submit(
        "run-01",
        "TASK-001",
        "12-fullstack-developer",
        ["product/src/todo.py", "tasks/TASK-001/deliverable.md"],
        root=run.parent,
    )


def test_stale_fail_report_cannot_reject_changed_task_bytes(task_run):
    from factory.engine import task_reject
    from factory.errors import VerificationError

    run = task_run
    _submit_task(run, "TASKS = []\n")
    write_task_verification(run, "TASK-001", verdict="FAIL", reason="no tests")
    event = task_reject("run-01", "TASK-001", "no tests", root=run.parent)
    assert event["event_type"] == "REWORK"
    assert load_state(run)["tasks"]["TASK-001"]["status"] == "pending"

    _submit_task(run, "TASKS = []\n\n\ndef add(title):\n    return title\n")
    events_before = read_events(run / "blackbox.jsonl")
    with pytest.raises(VerificationError, match="predates the last submission"):
        task_reject("run-01", "TASK-001", "still no tests", root=run.parent)
    assert load_state(run)["tasks"]["TASK-001"]["status"] == "review"
    assert read_events(run / "blackbox.jsonl") == events_before

    write_task_verification(run, "TASK-001", verdict="FAIL", reason="re-checked after the fix")
    event = task_reject("run-01", "TASK-001", "still no tests", root=run.parent)
    assert event["event_type"] == "REWORK"
    assert load_state(run)["tasks"]["TASK-001"]["status"] == "pending"


# -- B3-35: sign_run keeps checkpoint.json inside the store lock -------------


def test_concurrent_sign_run_keeps_run_copy_in_sync_with_the_store(
    tmp_path, monkeypatch
):
    import factory.checkpoint as checkpoint_mod
    from factory.checkpoint import checkpoint_state, sign_run
    from factory.engine import init_run

    runs = tmp_path / "runs"
    runs.mkdir()
    run_dir, _, _ = init_run("run-01", "nano", root=runs)
    key_file = tmp_path / "journal.key"
    key_file.write_bytes(bytes(range(32)).hex().encode("ascii"))
    store = tmp_path / "checkpoints"
    expected_store = checkpoint_mod.store_path(run_dir.name, store)
    expected_copy = run_dir.resolve() / checkpoint_mod.RUN_COPY

    original = checkpoint_mod._write_atomic
    a_store_written = threading.Event()
    b_done = threading.Event()

    def delayed(path, data, mode):
        if path == expected_copy and threading.current_thread().name == "sign-A":
            b_done.wait(timeout=2.0)
        result = original(path, data, mode)
        if path == expected_store and threading.current_thread().name == "sign-A":
            a_store_written.set()
        return result

    monkeypatch.setattr(checkpoint_mod, "_write_atomic", delayed)
    errors: list[BaseException] = []

    def sign(name: str) -> None:
        try:
            sign_run(run_dir, key_file=key_file, store=store)
        except BaseException as exc:  # noqa: BLE001 - collected for the assertion
            errors.append(exc)
        finally:
            if name == "B":
                b_done.set()

    first = threading.Thread(target=sign, args=("A",), name="sign-A", daemon=True)
    first.start()
    assert a_store_written.wait(timeout=5)
    second = threading.Thread(target=sign, args=("B",), name="sign-B", daemon=True)
    second.start()
    first.join(timeout=15)
    second.join(timeout=15)
    assert not errors, errors
    assert not first.is_alive() and not second.is_alive()

    state = checkpoint_state(run_dir, store)
    assert state["status"] == "signed"
    assert not state.get("run_copy_edited")
    document = json.loads(expected_copy.read_text(encoding="utf-8"))
    assert len(document["checkpoints"]) == 2


# -- B6-M-04: git invocations are bounded by a timeout ------------------------


def test_git_calls_turn_timeouts_into_runtime_failure(tmp_path, monkeypatch):
    import subprocess

    from factory.runtime import worktree as worktree_mod
    from factory.runtime.base import RuntimeFailure
    from factory.runtime.worktree import WorktreeWorkspace, _git

    timeout = getattr(worktree_mod, "GIT_TIMEOUT_S", None)
    assert isinstance(timeout, (int, float)) and timeout > 0
    calls: list[object] = []

    def explode(cmd, **kwargs):
        calls.append(kwargs.get("timeout"))
        raise subprocess.TimeoutExpired(cmd, kwargs.get("timeout") or 1)

    monkeypatch.setattr(worktree_mod.subprocess, "run", explode)

    with pytest.raises(RuntimeFailure, match="timed out"):
        _git(tmp_path, "status")

    workspace = WorktreeWorkspace(tmp_path)
    workspace.seed.mkdir(parents=True)
    workspace.commit = "abc"
    with pytest.raises(RuntimeFailure, match="timed out"):
        workspace.base_bytes("product/src/todo.py")

    workspace._created.append(tmp_path / "tree")
    with pytest.raises(RuntimeFailure, match="timed out"):
        workspace.cleanup()

    assert calls and all(value == timeout for value in calls)


# -- B6-M-07: evidence fallback numbering scans existing step/human names ----


def test_evidence_fallback_sequence_does_not_overwrite_existing_files(nano_run):
    from factory.runtime.evidence import EvidenceStore

    run_dir, _state, _event = nano_run
    store = EvidenceStore(run_dir)
    store.directory.mkdir(parents=True, exist_ok=True)
    old_step = store.directory / "step-0001-s00_intake-01.json"
    old_step.write_text('{"marker": "old-step"}\n', encoding="utf-8")
    old_human = store.directory / "human-0001-s00_intake.json"
    old_human.write_text('{"marker": "old-human"}\n', encoding="utf-8")
    (store.directory / "unrelated.txt").write_text("x\n", encoding="utf-8")
    (run_dir / "state.json").write_bytes(b"\xff\xfe broken")
    (run_dir / "blackbox.jsonl").write_bytes(b"\xff\xfe broken\n")

    order = {"stage": "s00_intake"}
    step_path = store.write_step(1, order, {"ok": True})
    assert step_path.name == "step-0002-s00_intake-01.json"
    assert json.loads(old_step.read_text(encoding="utf-8")) == {"marker": "old-step"}
    human_path = store.write_human_stop(order, {"ok": True})
    assert human_path.name == "human-0003-s00_intake.json"
    assert json.loads(old_human.read_text(encoding="utf-8")) == {"marker": "old-human"}


# -- B8-M-03: UI revision helpers fail as JSON 500/404 ------------------------


@pytest.fixture()
def ui_served(tmp_path):
    from factory.engine import init_run
    from factory.ui import data as ui_data
    from factory.ui.server import make_server

    init_run("run-01", "nano", root=tmp_path)
    init_run("run-02", "nano", root=tmp_path)
    ui_data.clear_cache()
    httpd = make_server(runs_dir=tmp_path, port=0)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_address[1]}", tmp_path
    finally:
        httpd.shutdown()
        httpd.server_close()
        ui_data.clear_cache()


def _http_get(base: str, path: str) -> tuple[int, bytes]:
    import urllib.error
    import urllib.request

    request = urllib.request.Request(base + path)  # noqa: S310
    try:
        with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310
            return response.status, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


def test_ui_revision_failures_return_json_500(ui_served, monkeypatch):
    from factory.errors import FactoryError
    from factory.ui import data as ui_data
    from factory.ui import server as ui_server

    base, _root = ui_served

    def boom(*_args, **_kwargs):
        raise FactoryError("boom")

    endpoints = [
        (ui_data, "revision", "/api/runs/run-01"),
        (ui_server, "compare_revision", "/api/compare?a=run-01&b=run-02"),
        (
            ui_data,
            "compare_timeseries_revision",
            "/api/compare/timeseries?a=run-01&b=run-02&metrics=tokens&bucket=stage",
        ),
        (
            ui_server,
            "compare_artifact_revision",
            "/api/compare/artifact?a=run-01&b=run-02&name=spec",
        ),
        (
            ui_data,
            "timeseries_revision",
            "/api/runs/run-01/timeseries?metrics=tokens&bucket=stage",
        ),
    ]
    for module, attr, path in endpoints:
        monkeypatch.setattr(module, attr, boom)
        status, body = _http_get(base, path)
        assert status == 500, (path, status, body)
        assert json.loads(body)["error"] == "internal error", path
    status, _body = _http_get(base, "/health")
    assert status == 200


def test_ui_second_revision_failures_return_json_500(ui_served, monkeypatch):
    from factory.errors import FactoryError
    from factory.ui import data as ui_data
    from factory.ui import server as ui_server

    base, _root = ui_served

    def fails_on_second(*_args, **_kwargs):
        fails_on_second.calls += 1
        if fails_on_second.calls == 1:
            return "etag-first"
        raise FactoryError("second boom")

    endpoints = [
        (ui_server, "compare_revision", "/api/compare?a=run-01&b=run-02"),
        (
            ui_data,
            "compare_timeseries_revision",
            "/api/compare/timeseries?a=run-01&b=run-02&metrics=tokens&bucket=stage",
        ),
        (
            ui_server,
            "compare_artifact_revision",
            "/api/compare/artifact?a=run-01&b=run-02&name=spec",
        ),
        (
            ui_data,
            "timeseries_revision",
            "/api/runs/run-01/timeseries?metrics=tokens&bucket=stage",
        ),
    ]
    for module, attr, path in endpoints:
        fails_on_second.calls = 0
        monkeypatch.setattr(module, attr, fails_on_second)
        status, body = _http_get(base, path)
        assert status == 500, (path, status, body)
        assert json.loads(body)["error"] == "internal error", path
        assert fails_on_second.calls == 2, path


def test_ui_revision_run_not_found_returns_json_404(ui_served, monkeypatch):
    from factory.ui import data as ui_data

    base, _root = ui_served

    def missing(*_args, **_kwargs):
        raise ui_data.RunNotFound("run vanished")

    monkeypatch.setattr(ui_data, "timeseries_revision", missing)
    status, body = _http_get(
        base, "/api/runs/run-01/timeseries?metrics=tokens&bucket=stage"
    )
    assert status == 404
    assert "run vanished" in json.loads(body)["error"]

    monkeypatch.setattr(ui_data, "revision", missing)
    status, body = _http_get(base, "/api/runs/run-01")
    assert status == 404
    assert "run vanished" in json.loads(body)["error"]
    status, _body = _http_get(base, "/health")
    assert status == 200


# -- B8-M-04: sync_nano_fixture --check skips generated artifacts -------------


def _run_sync(monkeypatch, examples: Path, fixture: Path, mode: str) -> int:
    import sys

    scripts = str(Path(__file__).resolve().parent.parent / "scripts")
    sys.path.insert(0, scripts)
    try:
        import sync_nano_fixture as sync
    finally:
        sys.path.pop(0)
    monkeypatch.setattr(sync, "EXAMPLES", examples)
    monkeypatch.setattr(sync, "FIXTURE", fixture)
    monkeypatch.setattr(sys, "argv", ["sync_nano_fixture.py", mode])
    return sync.main()


def test_sync_nano_fixture_check_ignores_differing_generated_artifacts(
    tmp_path, monkeypatch
):
    examples = tmp_path / "examples"
    fixture = tmp_path / "fixture"
    examples.mkdir()
    fixture.mkdir()
    (examples / "same.txt").write_text("same\n", encoding="utf-8")
    (fixture / "same.txt").write_text("same\n", encoding="utf-8")
    for rel in ("metrics.json", "artifacts/verification/s4_build/verification.md"):
        e_path = examples / rel
        f_path = fixture / rel
        e_path.parent.mkdir(parents=True, exist_ok=True)
        f_path.parent.mkdir(parents=True, exist_ok=True)
        e_path.write_text('{"value": 1}\n', encoding="utf-8")
        f_path.write_text('{"value": 2}\n', encoding="utf-8")

    assert _run_sync(monkeypatch, examples, fixture, "--check") == 0
    assert _run_sync(monkeypatch, examples, fixture, "--fix") == 0
    (fixture / "same.txt").write_text("changed\n", encoding="utf-8")
    assert _run_sync(monkeypatch, examples, fixture, "--check") == 1
