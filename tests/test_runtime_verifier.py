"""The independent verifier is a step, not a label.

Every role gate and every `TASK_DONE` in a new run must be preceded by a real
`VERIFY` event, written by `02-independent-verifier` from a report it produced.
These tests pin the four things that make that true: the work order, the write
scope, the report grammar, and the journal order.
"""
from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

import pytest
from conftest import (
    verification_report_text,
    write_stage_verification,
    write_task_verification,
)

from factory.artifacts import validate_plan, validate_verification_report, verification_verdict
from factory.config import load_pipeline
from factory.engine import (
    gate_approve,
    gate_reject,
    import_plan,
    init_run,
    make_approval_token,
    next_action,
    submit_work,
    task_accept,
    task_claim,
    task_submit,
)
from factory.errors import JournalError, RunError, VerificationError
from factory.journal import append_event, compute_event_hash, read_events
from factory.runtime.base import ExecutionResult
from factory.runtime.fake import FakeExecutor
from factory.runtime.loop import _collect_writable_paths, run_loop
from factory.runtime.prompt import build_prompt
from factory.runtime.sandbox import sandbox_usable
from factory.state import load_state, save_state
from factory.verify import verification_policy_errors, verify_run

ROOT = Path(__file__).resolve().parent.parent
EXAMPLE = ROOT / "examples" / "nano-todo"
VERIFIER = "02-independent-verifier"
REVIEW = (
    "# Сканирование\n## 1. Сканирование\n\nСкиллов нет.\n"
    "## 2. Вердикты\n\nНет.\n## 3. Лок\n\nПусто.\n"
)
PLAN = (
    "# Plan\n## 1. Задачи\n"
    "| `task_id` | Роль | `REQ` | `depends_on` | `Allowed Files` | Проверка |\n"
    "| :--- | :--- | :--- | :--- | :--- | :--- |\n"
    "| `TASK-001` | `12-fullstack-developer` | `REQ-001` | `-` | `product/src/todo.py` | `true` |\n"
)
DELIVERABLE = (
    "## 1. Что сделано\n\nСделано.\n## 2. REQ\n\nREQ-001.\n"
    "## 3. Проверка\n\npytest.\n## 4. Diff\n\nНовый файл.\n"
)


def _write(run: Path, relative: str, text: str) -> Path:
    path = run / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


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


@pytest.fixture()
def quarantine_run(tmp_path, monkeypatch) -> Path:
    monkeypatch.setenv("FACTORY_ROOT", str(tmp_path))
    runs = tmp_path / "runs"
    runs.mkdir()
    monkeypatch.setenv("FACTORY_RUNS_ROOT", str(runs))
    run_dir, _, _ = init_run("run-01", "nano", root=runs)
    _advance_to(run_dir, "s15_quarantine")
    (tmp_path / "skills-lock.json").write_text(
        json.dumps({"schema_version": "1.0.0", "skills": []}), encoding="utf-8"
    )
    _write(run_dir, "artifacts/security-review-skills.md", REVIEW)
    return run_dir


@pytest.fixture()
def build_run(tmp_path, monkeypatch) -> Path:
    monkeypatch.setenv("FACTORY_ROOT", str(tmp_path))
    runs = tmp_path / "runs"
    runs.mkdir()
    monkeypatch.setenv("FACTORY_RUNS_ROOT", str(runs))
    run_dir, _, _ = init_run("run-01", "nano", root=runs)
    _advance_to(run_dir, "s4_build")
    _write(run_dir, "artifacts/plan.md", PLAN)
    import_plan("run-01", root=runs)
    _write(run_dir, "product/tests/test_cli.py", "def test_ok():\n    assert True\n")
    _write(run_dir, "product/src/todo.py", "TASKS = []\n")
    _write(run_dir, "tasks/TASK-001/deliverable.md", DELIVERABLE)
    task_claim("run-01", "TASK-001", "12-fullstack-developer", root=runs)
    task_submit(
        "run-01",
        "TASK-001",
        "12-fullstack-developer",
        ["product/src/todo.py", "tasks/TASK-001/deliverable.md"],
        root=runs,
    )
    return run_dir


# --- the policy is opt-in for new runs only --------------------------------


def test_a_new_run_opts_into_role_verification(quarantine_run):
    state = load_state(quarantine_run)
    assert state["verification_policy"] == "role"


def test_a_historical_run_without_the_policy_still_verifies(tmp_path, monkeypatch):
    """A run recorded before the verifier step keeps verifying untouched.

    The committed example now demonstrates the new flow, so the historical
    shape is rebuilt from it: no policy, no reports, no VERIFY events, and a
    journal re-chained without them.
    """
    target = tmp_path / "nano-todo"
    shutil.copytree(EXAMPLE, target)
    monkeypatch.setenv("FACTORY_ROOT", str(target))
    state = json.loads((target / "state.json").read_text(encoding="utf-8"))
    state.pop("verification_policy", None)
    (target / "state.json").write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    for report in target.rglob("verification/verification.md"):
        report.unlink()
    events = [
        event
        for event in read_events(target / "blackbox.jsonl")
        if event["event_type"] != "VERIFY"
        and not (
            event["event_type"] == "ARTIFACT_SUBMIT"
            and event["role"] == VERIFIER
        )
    ]
    for event in events:
        event["artifacts"] = [
            item
            for item in event.get("artifacts") or []
            if not str(item.get("path", "")).endswith("verification/verification.md")
        ]
    _rechain(target, events)
    assert "verification_policy" not in json.loads(
        (target / "state.json").read_text(encoding="utf-8")
    )
    assert verify_run(target) == []


# --- the gate needs the verifier's report ----------------------------------


def test_a_gate_does_not_reach_review_without_the_report(quarantine_run):
    event = submit_work(
        "run-01",
        stage_id="s15_quarantine",
        role="00-orchestrator",
        artifacts=["artifacts/security-review-skills.md", "skills-lock.json"],
        root=quarantine_run.parent,
    )
    assert event["event_type"] == "ARTIFACT_SUBMIT"
    # Everything the producer owes is on disk, but the stage is not reviewable:
    # the verifier has not written its report yet.
    assert load_state(quarantine_run)["stage_status"]["s15_quarantine"] == "in_progress"
    with pytest.raises(RunError):
        gate_approve(
            "run-01",
            gate_id="gate_s15",
            approver=VERIFIER,
            evidence=["premature"],
            root=quarantine_run.parent,
        )


def test_a_forged_review_status_still_cannot_skip_the_report(quarantine_run):
    submit_work(
        "run-01",
        stage_id="s15_quarantine",
        role="00-orchestrator",
        artifacts=["artifacts/security-review-skills.md", "skills-lock.json"],
        root=quarantine_run.parent,
    )
    state = load_state(quarantine_run)
    state["stage_status"]["s15_quarantine"] = "review"
    save_state(quarantine_run, state)
    with pytest.raises(VerificationError, match="verification"):
        gate_approve(
            "run-01",
            gate_id="gate_s15",
            approver=VERIFIER,
            evidence=["forced"],
            root=quarantine_run.parent,
        )


def test_the_gate_order_for_the_verifier_carries_only_the_report(quarantine_run):
    submit_work(
        "run-01",
        stage_id="s15_quarantine",
        role="00-orchestrator",
        artifacts=["artifacts/security-review-skills.md", "skills-lock.json"],
        root=quarantine_run.parent,
    )
    order = next_action("run-01", root=quarantine_run.parent)
    assert order["action"] == "verify"
    assert order["roles"] == [VERIFIER]
    assert order["next_role"] == VERIFIER
    assert [spec["id"] for spec in order["artifacts"]] == ["verification"]
    assert {item["id"] for item in order["pending_artifacts"]} == {"verification"}
    assert "artifacts/verification/s15_quarantine/verification.md" in order["instructions"]


def test_gate_approval_records_verify_before_the_decision(quarantine_run):
    submit_work(
        "run-01",
        stage_id="s15_quarantine",
        role="00-orchestrator",
        artifacts=["artifacts/security-review-skills.md", "skills-lock.json"],
        root=quarantine_run.parent,
    )
    write_stage_verification(quarantine_run, "s15_quarantine")
    submit_work(
        "run-01",
        stage_id="s15_quarantine",
        role=VERIFIER,
        artifacts=["artifacts/verification/s15_quarantine/verification.md"],
        root=quarantine_run.parent,
    )
    gate_approve(
        "run-01",
        gate_id="gate_s15",
        approver=VERIFIER,
        evidence=["verified"],
        root=quarantine_run.parent,
    )
    kinds = [event["event_type"] for event in read_events(quarantine_run / "blackbox.jsonl")]
    assert kinds.index("VERIFY") < kinds.index("GATE_DECISION")
    assert kinds[-1] == "GATE_DECISION"
    verify_event = next(
        event
        for event in read_events(quarantine_run / "blackbox.jsonl")
        if event["event_type"] == "VERIFY"
    )
    assert verify_event["role"] == VERIFIER
    assert verify_event["verdict"]["status"] == "PASS"
    assert verify_event["artifacts"][0]["path"] == (
        "artifacts/verification/s15_quarantine/verification.md"
    )
    assert verify_run(quarantine_run, "s15_quarantine", require_gate=True) == []


def test_a_failed_report_does_not_close_the_gate(quarantine_run):
    submit_work(
        "run-01",
        stage_id="s15_quarantine",
        role="00-orchestrator",
        artifacts=["artifacts/security-review-skills.md", "skills-lock.json"],
        root=quarantine_run.parent,
    )
    write_stage_verification(
        quarantine_run, "s15_quarantine", verdict="FAIL", reason="lock has no hashes"
    )
    submit_work(
        "run-01",
        stage_id="s15_quarantine",
        role=VERIFIER,
        artifacts=["artifacts/verification/s15_quarantine/verification.md"],
        root=quarantine_run.parent,
    )
    with pytest.raises(VerificationError, match="FAIL"):
        gate_approve(
            "run-01",
            gate_id="gate_s15",
            approver=VERIFIER,
            evidence=["looks fine, honestly"],
            root=quarantine_run.parent,
        )
    state = load_state(quarantine_run)
    assert state["stage_status"]["s15_quarantine"] == "review"
    assert state["gate_status"]["gate_s15"]["status"] == "pending"


# --- tasks ------------------------------------------------------------------


def test_task_accept_without_a_report_fails(build_run):
    with pytest.raises(VerificationError, match="no valid verification report"):
        task_accept("run-01", "TASK-001", root=build_run.parent)


def test_a_task_report_with_two_checks_is_not_a_report(build_run):
    write_task_verification(build_run, "TASK-001", checks=2)
    with pytest.raises(VerificationError, match="at least 3"):
        task_accept("run-01", "TASK-001", root=build_run.parent)


def test_a_task_report_with_the_template_choice_is_not_a_verdict(build_run):
    path = write_task_verification(build_run, "TASK-001")
    path.write_text(
        path.read_text(encoding="utf-8").replace("- Вердикт: PASS", "- Вердикт: PASS | FAIL"),
        encoding="utf-8",
    )
    assert any("unresolved" in error for error in validate_verification_report(path))
    with pytest.raises(VerificationError):
        task_accept("run-01", "TASK-001", root=build_run.parent)


def test_task_accept_records_verify_then_task_done(build_run):
    write_task_verification(build_run, "TASK-001")
    task_accept("run-01", "TASK-001", root=build_run.parent)
    events = read_events(build_run / "blackbox.jsonl")
    kinds = [event["event_type"] for event in events if event.get("task_id") == "TASK-001"]
    assert kinds[-2:] == ["VERIFY", "TASK_DONE"]
    done = events[-1]
    assert done["role"] == VERIFIER and done["verdict"]["status"] == "PASS"
    assert any(
        item["path"] == "tasks/TASK-001/verification/verification.md"
        for item in done["artifacts"]
    )
    # The task is closed; the stage still owes its own report, which is a
    # different subject and a different event.
    errors = verify_run(build_run, "s4_build")
    assert not any("TASK-001/verification" in error for error in errors), errors


def test_a_failed_task_report_returns_the_task_to_rework(build_run):
    write_task_verification(build_run, "TASK-001", verdict="FAIL", reason="no tests")
    with pytest.raises(VerificationError, match="FAIL"):
        task_accept("run-01", "TASK-001", root=build_run.parent)
    assert load_state(build_run)["tasks"]["TASK-001"]["status"] == "review"


# --- write scope ------------------------------------------------------------


def test_the_verifier_can_write_only_its_own_report(build_run):
    order = next_action("run-01", root=build_run.parent)
    assert order["action"] == "verify" and order["task_id"] == "TASK-001"
    state = load_state(build_run)
    entries = _collect_writable_paths(order, build_run, state["tasks"]["TASK-001"])
    paths = {str(path) for path in entries}
    assert str((build_run / "tasks" / "TASK-001" / "verification").resolve()) in paths
    assert not any("product" in path for path in paths), paths
    assert not any(path.endswith("state.json") for path in paths)
    assert str(build_run.resolve()) not in paths


def test_the_verifier_cannot_submit_a_producer_artifact(build_run):
    with pytest.raises(RunError):
        submit_work(
            "run-01",
            stage_id="s4_build",
            role=VERIFIER,
            artifacts=["product/src/todo.py"],
            task_id="TASK-001",
            root=build_run.parent,
        )


def test_a_producer_cannot_write_a_verify_event(quarantine_run):
    with pytest.raises(JournalError, match="02-independent-verifier"):
        append_event(
            quarantine_run,
            stage="s15_quarantine",
            task_id=None,
            role="00-orchestrator",
            event_type="VERIFY",
            why="self approval",
            for_what="close the stage",
            action="VERIFY PASS",
            verdict_status="PASS",
            verified_by="00-orchestrator",
            evidence=["trust me"],
            artifacts=["artifacts/security-review-skills.md"],
        )


# --- the journal is the witness --------------------------------------------


def _rechain(run_dir: Path, events: list[dict]) -> None:
    """Rewrite a journal as a self-consistent chain of the events given."""
    prev = "0" * 64
    lines = []
    for index, event in enumerate(events, 1):
        payload = {key: value for key, value in event.items() if key != "hash"}
        payload["seq"] = index
        payload["event_id"] = f"EVT-{index:06d}"
        payload["prev_hash"] = prev
        digest = compute_event_hash(prev, payload)
        lines.append(json.dumps({**payload, "hash": digest}, ensure_ascii=False))
        prev = digest
    (run_dir / "blackbox.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
    state = load_state(run_dir)
    state["last_event_hash"] = prev
    state["event_count"] = len(events)
    save_state(run_dir, state)


def test_verify_catches_a_gate_closed_without_a_verify_event(quarantine_run):
    submit_work(
        "run-01",
        stage_id="s15_quarantine",
        role="00-orchestrator",
        artifacts=["artifacts/security-review-skills.md", "skills-lock.json"],
        root=quarantine_run.parent,
    )
    write_stage_verification(quarantine_run, "s15_quarantine")
    submit_work(
        "run-01",
        stage_id="s15_quarantine",
        role=VERIFIER,
        artifacts=["artifacts/verification/s15_quarantine/verification.md"],
        root=quarantine_run.parent,
    )
    gate_approve(
        "run-01",
        gate_id="gate_s15",
        approver=VERIFIER,
        evidence=["verified"],
        root=quarantine_run.parent,
    )
    state = load_state(quarantine_run)
    assert verification_policy_errors(state, read_events(quarantine_run / "blackbox.jsonl")) == []

    events = [e for e in read_events(quarantine_run / "blackbox.jsonl") if e["event_type"] != "VERIFY"]
    _rechain(quarantine_run, events)
    errors = verification_policy_errors(state, read_events(quarantine_run / "blackbox.jsonl"))
    assert any("without a preceding VERIFY PASS" in error for error in errors), errors


def test_a_task_done_without_verify_is_caught(build_run):
    write_task_verification(build_run, "TASK-001")
    task_accept("run-01", "TASK-001", root=build_run.parent)
    events = [e for e in read_events(build_run / "blackbox.jsonl") if e["event_type"] != "VERIFY"]
    _rechain(build_run, events)
    errors = verification_policy_errors(load_state(build_run), read_events(build_run / "blackbox.jsonl"))
    assert any("TASK_DONE without a preceding VERIFY PASS" in error for error in errors), errors


def test_a_report_changed_after_verify_is_tampering(build_run):
    write_task_verification(build_run, "TASK-001")
    task_accept("run-01", "TASK-001", root=build_run.parent)
    path = build_run / "tasks" / "TASK-001" / "verification" / "verification.md"
    path.write_text(path.read_text(encoding="utf-8") + "\n<!-- edited -->\n", encoding="utf-8")
    errors = verify_run(build_run, "s4_build")
    assert any("tampered after submission/approval" in error for error in errors), errors


def test_a_new_submission_makes_the_old_verdict_stale(build_run):
    """A PASS about old bytes is not a licence for new ones."""
    from factory.engine import verification_is_stale

    subject = {"stage_id": "s4_build", "task_id": "TASK-001"}
    assert verification_is_stale(build_run, **subject) is True
    write_task_verification(build_run, "TASK-001")
    task_accept("run-01", "TASK-001", root=build_run.parent)
    assert verification_is_stale(build_run, **subject) is False

    state = load_state(build_run)
    state["tasks"]["TASK-001"]["status"] = "in_progress"
    save_state(build_run, state)
    task_submit(
        "run-01",
        "TASK-001",
        "12-fullstack-developer",
        ["product/src/todo.py", "tasks/TASK-001/deliverable.md"],
        root=build_run.parent,
    )
    assert verification_is_stale(build_run, **subject) is True


# --- report grammar ---------------------------------------------------------


def test_report_grammar_rejects_a_missing_output(tmp_path):
    path = tmp_path / "verification.md"
    path.write_text(
        "# Проверка\n\n## 1. Проверено\n\nВсё.\n\n## 2. Проверки\n\n"
        + "".join(
            f"### Проверка {index}: проверка\n\n- Команда: `true`\n- Вывод: ``\n\n"
            for index in (1, 2, 3)
        )
        + "## 3. Вердикт\n\n- Вердикт: PASS\n",
        encoding="utf-8",
    )
    errors = validate_verification_report(path)
    assert any("empty 'Вывод:'" in error for error in errors), errors
    assert verification_verdict(path.read_text(encoding="utf-8"))[0] == "PASS"


def test_a_stage_semantic_defect_goes_back_to_the_producer(tmp_path, monkeypatch):
    """A verifier cannot fix a bad acceptance matrix; asking it again only burns an attempt."""
    monkeypatch.setenv("FACTORY_ROOT", str(tmp_path))
    runs = tmp_path / "runs"
    runs.mkdir()
    monkeypatch.setenv("FACTORY_RUNS_ROOT", str(runs))
    run_dir, _, _ = init_run("run-01", "nano", root=runs)
    _advance_to(run_dir, "s5_acceptance")
    _write(
        run_dir,
        "artifacts/spec.md",
        "## 1. Требования\n\nREQ-001.\n## 2. Приёмка\n\nREQ-001 PASS.\n",
    )
    _write(
        run_dir,
        "artifacts/test-report.md",
        "## 1. Прогоны\n\nТри прогона.\n## 2. Покрытие REQ\n\nREQ-001.\n## 3. Flaky\n\nНет.\n",
    )
    _write(
        run_dir,
        "artifacts/acceptance.md",
        "## 1. Матрица приёмки\n"
        "| REQ | Критерий | Доказательство | Статус |\n"
        "| :--- | :--- | :--- | :--- |\n"
        "| `REQ-001` | работает | тест | пройдено тестом |\n"
        "## 2. Дефекты\n"
        "| ID | Severity | Описание | Статус |\n"
        "| :--- | :--- | :--- | :--- |\n",
    )
    order = next_action("run-01", root=runs)
    assert order["action"] == "produce"
    assert order["next_role"] == "12-fullstack-developer"
    # The producer is not handed the verifier's report writable.
    assert "verification" not in [spec.get("id") for spec in order["artifacts"]]


def test_a_semantically_invalid_stage_runs_the_step_instead_of_resubmitting(tmp_path, monkeypatch):
    """The "nothing pending" shortcut must not spin on a stage that still fails its rules."""
    monkeypatch.setenv("FACTORY_ROOT", str(tmp_path))
    runs = tmp_path / "runs"
    runs.mkdir()
    monkeypatch.setenv("FACTORY_RUNS_ROOT", str(runs))
    run_dir, _, _ = init_run("run-01", "nano", root=runs)
    _advance_to(run_dir, "s5_acceptance")
    _write(
        run_dir,
        "artifacts/spec.md",
        "## 1. Требования\n\nREQ-001.\n## 2. Приёмка\n\nREQ-001 PASS.\n",
    )
    _write(
        run_dir,
        "artifacts/test-report.md",
        "## 1. Прогоны\n\nТри прогона.\n## 2. Покрытие REQ\n\nREQ-001.\n## 3. Flaky\n\nНет.\n",
    )
    _write(
        run_dir,
        "artifacts/acceptance.md",
        "## 1. Матрица приёмки\n"
        "| REQ | Критерий | Доказательство | Статус |\n"
        "| :--- | :--- | :--- | :--- |\n"
        "| `REQ-001` | работает | тест | пройдено тестом |\n"
        "## 2. Матрица дефектов\n"
        "| ID | Severity | Описание | Статус |\n"
        "| :--- | :--- | :--- | :--- |\n",
    )

    class Recorder:
        name = "recorder"

        def __init__(self):
            self.calls: list[str] = []

        def execute(self, order, context):  # noqa: ARG002
            self.calls.append(str(order.get("stage")))
            return ExecutionResult(exit_code=0)

    executor = Recorder()
    result = run_loop("run-01", executor, max_steps=4, root=runs)
    assert executor.calls and executor.calls[0] == "s5_acceptance"
    submits = [
        event
        for event in read_events(run_dir / "blackbox.jsonl")
        if event["event_type"] == "ARTIFACT_SUBMIT" and event["stage"] == "s5_acceptance"
    ]
    # The bug this guards against: 60 loop steps, zero executor calls and one
    # ARTIFACT_SUBMIT per iteration.  At most one submit per executed step.
    assert len(submits) <= len(executor.calls), (len(submits), executor.calls)
    assert result.status in {"no_progress", "max_steps"}


# --- end to end -------------------------------------------------------------


@pytest.mark.skipif(not sandbox_usable(network=False), reason="host replay sandbox is not usable in this environment")
def test_verification_fail_rework_converges(tmp_path, monkeypatch):
    """A FAIL is a rework loop, not a crash and not an approval."""
    monkeypatch.setenv("FACTORY_ROOT", str(tmp_path))
    runs = tmp_path / "runs"
    runs.mkdir()
    monkeypatch.setenv("FACTORY_RUNS_ROOT", str(runs))
    monkeypatch.setenv("FACTORY_APPROVAL_KEY", "a" * 32)
    init_run("run-01", "nano", root=runs)
    executor = FakeExecutor(scenario="verification-fail")
    result = None
    for _ in range(20):
        result = run_loop("run-01", executor, max_steps=80, root=runs)
        if result.code == 2:
            token = make_approval_token(
                key=b"a" * 32,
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
            continue
        break
    assert result is not None
    assert result.code == 0, result.message
    run_dir = runs / "run-01"
    events = read_events(run_dir / "blackbox.jsonl")
    verdicts = [
        (event.get("task_id"), event["verdict"]["status"])
        for event in events
        if event["event_type"] == "VERIFY"
    ]
    assert ("TASK-001", "FAIL") in verdicts
    assert any(
        event["event_type"] == "GATE_DECISION"
        and event["verdict"].get("reason_code") == "GATE_REJECTED"
        for event in events
    )
    assert any(event["event_type"] == "REWORK" for event in events)
    assert verify_run(run_dir, "s9_learn", require_gate=True) == []
    for stage in ("s15_quarantine", "s2_architecture", "s3_plan", "s4_build",
                  "s5_acceptance", "s6_security", "s8_docs"):
        assert any(
            event["event_type"] == "VERIFY" and event["stage"] == stage and not event.get("task_id")
            for event in events
        ), stage
    # The old behaviour never asked a producer to act on a stage FAIL: the run
    # that reproduced this (standard-mini, 2026-11-01) verified the same bytes
    # three times and escalated.  After a stage FAIL the next thing that
    # happens on that stage is work, not another verification.
    build = [event for event in events if event.get("stage") == "s4_build"]
    for index, event in enumerate(build):
        if (
            event["event_type"] != "VERIFY"
            or event["verdict"]["status"] != "FAIL"
            or event.get("task_id")
        ):
            continue
        following = [
            item for item in build[index + 1:]
            if item["event_type"] in {"VERIFY", "ARTIFACT_SUBMIT", "TASK_CLAIM", "TASK_DONE"}
        ]
        assert following and following[0]["event_type"] != "VERIFY", following[:1]


# --- the deterministic check is a rule, not a sentence ---------------------


def test_a_stage_report_without_the_deterministic_check_is_not_a_report(tmp_path):
    """`§3.3` promised one `factory verify` check; only the validator can keep it."""
    path = tmp_path / "verification.md"
    path.write_text(verification_report_text("stage s4_build"), encoding="utf-8")
    assert validate_verification_report(path) == []

    without = path.read_text(encoding="utf-8").replace(
        "factory verify --run-id run-01 --stage s4_build", "rg -n TODO artifacts"
    )
    path.write_text(without, encoding="utf-8")
    errors = validate_verification_report(path)
    assert any("deterministic" in error for error in errors), errors
    # The same report is fine as a task report: `factory verify` has no task
    # scope, and the task's own check command is the deterministic evidence.
    assert validate_verification_report(path, require_deterministic_check=False) == []


def test_every_committed_example_report_satisfies_the_rule():
    """The reference example is the CI-visible twin of the nine measured reports."""
    stage_reports = sorted(EXAMPLE.glob("artifacts/verification/*/verification.md"))
    task_reports = sorted(EXAMPLE.glob("tasks/*/verification/verification.md"))
    assert len(stage_reports) + len(task_reports) == 9, (stage_reports, task_reports)
    for path in stage_reports:
        assert validate_verification_report(path) == [], path
    for path in task_reports:
        assert validate_verification_report(path, require_deterministic_check=False) == [], path


def test_the_acceptance_prompt_requires_a_verbatim_pass(tmp_path, monkeypatch):
    """`пройдено тестом` cost two runs a rework cycle; the prompt names the word."""
    monkeypatch.setenv("FACTORY_ROOT", str(tmp_path))
    runs = tmp_path / "runs"
    runs.mkdir()
    monkeypatch.setenv("FACTORY_RUNS_ROOT", str(runs))
    run_dir, _, _ = init_run("run-01", "nano", root=runs)
    _advance_to(run_dir, "s5_acceptance")
    order = next_action("run-01", root=runs)
    prompt = build_prompt(order, run_dir=run_dir)
    assert "дословно `PASS`" in prompt
    assert "пройдено тестом" in prompt
    assert "Предзаполнять `PASS` до проверки запрещено" in prompt


def test_the_verifier_is_told_to_write_exactly_one_word(quarantine_run):
    """The template's `PASS | FAIL` left in place is what made two steps repeat."""
    submit_work(
        "run-01",
        stage_id="s15_quarantine",
        role="00-orchestrator",
        artifacts=["artifacts/security-review-skills.md", "skills-lock.json"],
        root=quarantine_run.parent,
    )
    order = next_action("run-01", root=quarantine_run.parent)
    assert order["action"] == "verify"
    assert "`- Вердикт:` line write exactly one word" in order["instructions"]
    assert "PASS | FAIL" in order["instructions"]
    prompt = build_prompt(order, run_dir=quarantine_run)
    assert "`- Вердикт:` line write exactly one word" in prompt
    # The stage prompt runs the deterministic check the validator now requires.
    assert "factory verify --run-id run-01 --stage s15_quarantine" in prompt


def test_the_task_verifier_is_told_to_write_exactly_one_word(build_run):
    order = next_action("run-01", root=build_run.parent)
    assert order["action"] == "verify" and order["task_id"] == "TASK-001"
    assert "`- Вердикт:` line write exactly one word" in order["instructions"]
    assert "the task's own check command from `plan.md`" in order["instructions"]


def test_a_plan_check_with_a_missing_tool_is_deferred_not_reported_as_127(build_run):
    """Inside bwrap the Unity editor is not installed: a 127 check voids a PASS.

    The verifier otherwise keeps rewriting the report against the validator
    (the live brownfield run burned a 900 s step on exactly that loop) and
    never reaches the three checks the validator does accept.
    """
    instructions = next_action("run-01", root=build_run.parent)["instructions"]
    assert "exits 127 invalidates a PASS report" in instructions
    assert "`- Код возврата: DEFERRED_TO_HOST`" in instructions
    assert "does not count" in instructions


DEFERRED_BLOCK = (
    "### Проверка 4: команда проверки задачи из `plan.md`\n\n"
    "- Команда: `Unity -batchmode -nographics -runTests -quit`\n"
    "- Код возврата: `DEFERRED_TO_HOST`\n"
    "- Вывод:\n\n"
    "```text\n"
    "в песочнице исполнителя нет Unity Editor; прогон на хосте перед gate_s7\n"
    "```\n\n"
)


def _with_deferred_block(text: str) -> str:
    head, tail = text.split("## 3. Вердикт", 1)
    return head + DEFERRED_BLOCK + "## 3. Вердикт" + tail


def test_a_task_report_may_defer_a_check_its_sandbox_cannot_run(tmp_path):
    """A Unity plan command exits 127 in bwrap; a PASS needs an honest
    'not runnable here' and three checks of its own."""
    path = tmp_path / "verification.md"
    path.write_text(
        _with_deferred_block(verification_report_text("task TASK-001")), encoding="utf-8"
    )
    assert validate_verification_report(path, require_deterministic_check=False) == []
    # A stage report runs in the sandbox it describes: no deferral there.
    assert any(
        "DEFERRED_TO_HOST" in error for error in validate_verification_report(path)
    )


@pytest.mark.skipif(os.name != "posix", reason="fake adds the product check block only on POSIX")
def test_stage_report_keeps_the_real_product_check_but_never_defers(tmp_path):
    """A stage PASS needs a replayable product check when the tool exists, and
    it may not borrow the task-only DEFERRED_TO_HOST escape hatch."""
    from factory.runtime.fake import _verification_report

    run_dir, _, _ = init_run(
        "bf-fake",
        "brownfield",
        root=tmp_path,
        artifact_paths={"product_src": "src", "product_tests": "tests"},
    )
    (run_dir / "tests").mkdir()
    (run_dir / "tests" / "test_ok.py").write_text(
        "def test_ok():\n    assert True\n", encoding="utf-8"
    )
    plan_head = (
        "| `task_id` | Роль | `REQ` | `depends_on` | `Allowed Files` | Команда проверки |\n"
        "| :--- | :--- | :--- | :--- | :--- | :--- |\n"
    )
    spec = {
        "template": "templates/verification.tmpl",
        "resolved_path": "artifacts/verification/s4_build/verification.md",
    }
    order = {"run_id": "bf-fake", "stage": "s4_build", "task_id": None}

    (run_dir / "artifacts" / "plan.md").write_text(
        plan_head
        + "| `TASK-001` | `12-fullstack-developer` | `REQ-001` | `-` | `tests/test_ok.py` | "
        "`python3 -m pytest -q tests` |\n",
        encoding="utf-8",
    )
    stage_text = _verification_report(spec, order, run_dir, [], "PASS")
    assert "### Проверка 4: тесты продукта" in stage_text
    assert "- Код возврата: `DEFERRED_TO_HOST`" not in stage_text

    (run_dir / "artifacts" / "plan.md").write_text(
        plan_head
        + "| `TASK-001` | `12-fullstack-developer` | `REQ-001` | `-` | `tests/test_ok.py` | "
        "`Unity -batchmode -runTests` |\n",
        encoding="utf-8",
    )
    stage_missing = _verification_report(spec, order, run_dir, [], "PASS")
    assert "- Код возврата: `DEFERRED_TO_HOST`" not in stage_missing
    assert "### Проверка 4" not in stage_missing

    task_missing = _verification_report(
        spec, {**order, "task_id": "TASK-001"}, run_dir, [], "PASS"
    )
    assert "DEFERRED_TO_HOST" in task_missing


def test_a_deferred_check_does_not_count_toward_the_three(tmp_path):
    path = tmp_path / "verification.md"
    path.write_text(
        _with_deferred_block(verification_report_text("task TASK-001", checks=2)),
        encoding="utf-8",
    )
    errors = validate_verification_report(path, require_deterministic_check=False)
    assert any("does not count" in error for error in errors), errors


@pytest.mark.skipif(not sandbox_usable(network=False), reason="host replay sandbox is not usable in this environment")
def test_an_invalid_report_leaves_evidence_and_retries(tmp_path, monkeypatch):
    """A retry after a rejected report must be visible in the audit, not silent."""
    monkeypatch.setenv("FACTORY_ROOT", str(tmp_path))
    runs = tmp_path / "runs"
    runs.mkdir()
    monkeypatch.setenv("FACTORY_RUNS_ROOT", str(runs))
    monkeypatch.setenv("FACTORY_APPROVAL_KEY", "a" * 32)
    init_run("run-01", "nano", root=runs)
    executor = FakeExecutor(scenario="verification-invalid")
    result = None
    for _ in range(20):
        result = run_loop("run-01", executor, max_steps=80, root=runs)
        if result.code == 2:
            token = make_approval_token(
                key=b"a" * 32,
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
            continue
        break
    assert result is not None
    assert result.code == 0, result.message

    run_dir = runs / "run-01"
    steps = [
        json.loads(path.read_text(encoding="utf-8"))
        for path in sorted((run_dir / "runtime" / "evidence").glob("*.json"))
    ]
    invalid = [step for step in steps if step.get("status") == "report_invalid"]
    assert invalid, [step.get("status") for step in steps]
    for step in invalid:
        assert step["errors"], step
        assert step["report"].endswith("verification.md"), step
        assert not Path(step["report"]).is_absolute(), step
    # The run continued after the invalid report and still converged.
    assert verify_run(run_dir, "s9_learn", require_gate=True) == []


# --- a rejection reaches the producer ---------------------------------------


def _reject_s4(run_dir: Path, reason: str = "тесты не покрывают REQ-003") -> None:
    """Close TASK-001, then reject the stage the way the verifier's runtime does."""
    write_task_verification(run_dir, "TASK-001")
    task_accept("run-01", "TASK-001", root=run_dir.parent)
    write_stage_verification(run_dir, "s4_build", verdict="FAIL", reason=reason)
    submit_work(
        "run-01",
        stage_id="s4_build",
        role=VERIFIER,
        artifacts=["artifacts/verification/s4_build/verification.md"],
        root=run_dir.parent,
    )
    gate_reject(
        "run-01",
        gate_id="gate_s4",
        approver=VERIFIER,
        evidence=[f"verifier report FAIL: {reason}"],
        root=run_dir.parent,
    )


def test_a_stage_reject_reopens_the_tasks_it_closed(build_run):
    """`s4_build` reworks into itself; a rejected stage used to keep every task.

    On `standard-mini` (2026-11-01) that produced three identical FAILs and
    `s4_build escalated`: no producer was ever asked to fix anything.
    """
    _reject_s4(build_run)
    state = load_state(build_run)
    assert state["tasks"]["TASK-001"]["status"] == "pending"
    assert state["tasks"]["TASK-001"]["lease"] is None
    assert state["stage_status"]["s4_build"] == "in_progress"

    order = next_action("run-01", root=build_run.parent)
    assert order["action"] == "produce"
    assert order["task_id"] == "TASK-001"
    assert order["next_role"] == "12-fullstack-developer"
    # The witness is not part of the repair's write scope — neither as a spec
    # nor as a directory the runtime mounts writable.
    assert "verification" not in [spec.get("id") for spec in order["artifacts"]]
    entries = _collect_writable_paths(order, build_run, state["tasks"]["TASK-001"])
    assert not any("verification" in str(path) for path in entries), entries


def test_the_verifier_reason_reaches_the_producer_prompt(build_run):
    """The reason lived only in `GATE_DECISION.evidence`, invisible to the producer."""
    reason = "тесты product/tests не покрывают REQ-003"
    _reject_s4(build_run, reason=reason)
    order = next_action("run-01", root=build_run.parent)
    assert order["feedback"], order["feedback"]
    assert reason in order["feedback"][0]

    prompt = build_prompt(order, run_dir=build_run)
    assert "# Замечания предыдущей проверки" in prompt
    assert reason in prompt
    # The stage has nothing pending by shape; the producer still has a scope.
    assert "`product/src/todo.py`" in prompt


def test_the_run_loop_hands_the_stage_fail_to_a_producer(build_run):
    """Order and runtime agree: the step after a stage FAIL is a producer's."""
    reason = "REQ-003 не покрыт тестом"
    _reject_s4(build_run, reason=reason)

    class Recorder:
        name = "recorder"

        def __init__(self) -> None:
            self.orders: list[dict] = []
            self.prompts: list[str] = []

        def execute(self, order, context):
            self.orders.append(order)
            self.prompts.append(context.prompt)
            return ExecutionResult(exit_code=0)

    recorder = Recorder()
    run_loop("run-01", recorder, max_steps=1, root=build_run.parent)
    assert recorder.orders, "no step ran"
    first = recorder.orders[0]
    assert (first["action"], first["task_id"]) == ("produce", "TASK-001")
    assert reason in recorder.prompts[0]


# --- the declared test names are a contract --------------------------------


def _write_traceability(run_dir: Path, *, tests: list[str], tasks: list[str] | None = None) -> None:
    _write(
        run_dir,
        "artifacts/traceability.json",
        json.dumps(
            {
                "schema_version": "1.0.0",
                "requirements": {
                    "REQ-001": {
                        "spec": "artifacts/spec.md#REQ-001",
                        "tasks": tasks or ["TASK-001"],
                        "tests": tests,
                        "acceptance": "A-1",
                    }
                },
            }
        ),
    )


def test_the_task_order_carries_the_declared_test_names(build_run):
    """The names are frozen at `s1_spec`; a builder that invents its own breaks REQ coverage."""
    _write_traceability(
        build_run, tests=["product/tests/test_todo.py::test_req_001_add_creates_task"]
    )
    _reject_s4(build_run)
    order = next_action("run-01", root=build_run.parent)
    assert order["declared_tests"] == [
        "product/tests/test_todo.py::test_req_001_add_creates_task"
    ]
    prompt = build_prompt(order, run_dir=build_run)
    assert "# Тесты, объявленные в `traceability.json`" in prompt
    assert "test_req_001_add_creates_task" in prompt
    assert "объяви в тестах ровно эти имена" in prompt


def test_the_verifier_order_does_not_carry_the_declared_test_names(build_run):
    """`declared_tests` is a builder's contract, not a reviewer's checklist."""
    _write_traceability(
        build_run, tests=["product/tests/test_todo.py::test_req_001_add_creates_task"]
    )
    order = next_action("run-01", root=build_run.parent)
    assert order["action"] == "verify" and order["task_id"] == "TASK-001"
    assert order["declared_tests"] == []


def test_a_plan_must_give_a_declared_test_file_to_a_task_that_owns_the_req(build_run):
    """A test name no task may write can never be honoured — the plan gate says so."""
    _write(
        build_run,
        "artifacts/spec.md",
        "## 1. Требования\n\nREQ-001.\n## 2. Приёмка\n\nREQ-001 PASS.\n",
    )
    _write(build_run, "product/tests/test_todo.py", "def test_req_001_add_creates_task():\n    assert True\n")
    _write_traceability(
        build_run, tests=["product/tests/test_todo.py::test_req_001_add_creates_task"]
    )
    errors = validate_plan(build_run)
    assert any("outside the Allowed Files" in error for error in errors), errors

    plan = (build_run / "artifacts" / "plan.md").read_text(encoding="utf-8")
    plan = plan.replace(
        "`product/src/todo.py` | `true`",
        "`product/src/todo.py`, `product/tests/test_todo.py` | `true`",
    )
    _write(build_run, "artifacts/plan.md", plan)
    assert validate_plan(build_run) == []


# --- the host replays the verifier's stage checks ----------------------------


def _submit_stage_report(build_run: Path) -> None:
    write_task_verification(build_run, "TASK-001")
    task_accept("run-01", "TASK-001", root=build_run.parent)
    submit_work(
        "run-01",
        stage_id="s4_build",
        role=VERIFIER,
        artifacts=["artifacts/verification/s4_build/verification.md"],
        root=build_run.parent,
    )


@pytest.mark.skipif(not sandbox_usable(network=False), reason="host replay sandbox is not usable in this environment")
def test_a_stage_gate_replays_the_verifiers_checks(build_run):
    write_stage_verification(build_run, "s4_build")
    _submit_stage_report(build_run)
    event = gate_approve(
        "run-01",
        gate_id="gate_s4",
        approver=VERIFIER,
        evidence=["tests pass"],
        root=build_run.parent,
    )
    assert event["verdict"]["status"] == "PASS"
    verify = next(
        item
        for item in read_events(build_run / "blackbox.jsonl")
        if item["event_type"] == "VERIFY"
        and item["stage"] == "s4_build"
        and not item.get("task_id")
        and item.get("verdict", {}).get("status") == "PASS"
    )
    assert any("host replay" in item for item in verify["verdict"]["evidence"]), verify["verdict"]["evidence"]


@pytest.mark.skipif(not sandbox_usable(network=False), reason="host replay sandbox is not usable in this environment")
def test_a_stage_gate_refuses_a_pass_the_host_cannot_reproduce(build_run):
    _write(
        build_run,
        "product/tests/test_broken.py",
        "def test_broken():\n    assert False\n",
    )
    text = verification_report_text("stage s4_build").replace(
        "## 3. Вердикт",
        "### Проверка 4: тесты продукта\n\n"
        "- Команда: `python3 -m pytest -q product`\n"
        "- Код возврата: `0`\n"
        "- Вывод:\n\n"
        "```text\n"
        "1 passed in 0.01s\n"
        "```\n\n"
        "## 3. Вердикт",
    )
    _write(build_run, "artifacts/verification/s4_build/verification.md", text)
    _submit_stage_report(build_run)
    with pytest.raises(VerificationError) as caught:
        gate_approve(
            "run-01",
            gate_id="gate_s4",
            approver=VERIFIER,
            evidence=["tests pass"],
            root=build_run.parent,
        )
    assert "got exit 1" in str(caught.value), caught.value
    state = load_state(build_run)
    assert state["gate_status"]["gate_s4"]["status"] != "approved"
    recorded = [
        event
        for event in read_events(build_run / "blackbox.jsonl")
        if event["event_type"] == "VERIFY"
        and event["stage"] == "s4_build"
        and not event.get("task_id")
    ]
    assert recorded == []


@pytest.mark.skipif(not sandbox_usable(network=False), reason="host replay sandbox is not usable in this environment")
def test_a_stage_gate_refuses_a_pass_with_no_replayable_check(build_run):
    _write(
        build_run,
        "artifacts/verification/s4_build/verification.md",
        verification_report_text("stage s4_build"),
    )
    _submit_stage_report(build_run)
    with pytest.raises(VerificationError, match="no replayable check"):
        gate_approve(
            "run-01",
            gate_id="gate_s4",
            approver=VERIFIER,
            evidence=["tests pass"],
            root=build_run.parent,
        )
