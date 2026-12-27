"""Multi-approver gates, veto return value, and JTI replay protection.

The multi-approver feature shipped in v1.0.31 without a single test and
could not work: a partial approval journaled verdict ``PARTIAL``, which
the journal, the event schema and the typing literals did not know, so
the first of two approvers crashed the gate — after burning their
single-use token.  These tests pin the repaired behaviour end to end.
"""
from __future__ import annotations

import copy
import threading
from pathlib import Path

import pytest
from conftest import write_stage_verification

from factory.config import load_pipeline
from factory.engine import gate_approve, gate_reject, make_approval_token, submit_work
from factory.engine import gates as gates_mod
from factory.engine.gates import _is_jti_spent, _spend_jti
from factory.engine.verification import verification_is_stale
from factory.errors import RunError, VerificationError
from factory.journal import read_events, verify_chain
from factory.state import load_state, save_state

KEY = b"a" * 32
BRIEF = (
    "## 1. Цель (JTBD)\n\nХранить задачи.\n"
    "## 2. Out-of-Scope\n\nНет синхронизации.\n"
    "## 3. Требования\n\nОдна задача — одна строка.\n"
    "## 4. Профиль\n\nОдин пользователь.\n"
)
GLOSSARY = "## Термины\n\nЗадача — единица работы.\n"
PLAN = (
    "# Plan\n## 1. Задачи\n"
    "| `task_id` | Роль | `REQ` | `depends_on` | `Allowed Files` | Проверка |\n"
    "| :--- | :--- | :--- | :--- | :--- | :--- |\n"
    "| `TASK-001` | `12-fullstack-developer` | `REQ-001` | `-` | "
    "`product/src/todo.py` | `true` |\n"
    "## 2. Покрытие REQ\n`REQ-001`\n"
)


@pytest.fixture()
def approval_env(monkeypatch, tmp_path):
    """Approval key set, JTI store isolated in the test's tmp dir."""
    monkeypatch.setenv("FACTORY_APPROVAL_KEY", KEY.decode())
    monkeypatch.setenv("FACTORY_CHECKPOINT_DIR", str(tmp_path / "ckpt"))
    return KEY


def _token(run: Path, subject: str, approver: str, action: str) -> str:
    return make_approval_token(
        key=KEY, run_id=run.name, subject=subject, approver=approver, action=action
    )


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


def _set_required(
    run: Path, gate_id: str, required: int, monkeypatch=None
) -> None:
    state = load_state(run)
    gate = state["gate_status"][gate_id]
    gate["required_approvals"] = required
    approvers = list(gate.get("approvers") or ["human"])
    while len(approvers) < required:
        approvers.append(approvers[-1] if approvers else "human")
    gate["approvers"] = approvers
    save_state(run, state)
    if monkeypatch is not None:
        # Gate approval reads the declared slots from the pipeline config:
        # a second human approval needs a second declared human slot (ENG-05).
        patched = copy.deepcopy(load_pipeline())
        for stage in patched["stages"]:
            if stage["gate"]["id"] == gate_id:
                stage["gate"]["approvers"] = approvers
                stage["gate"].pop("approver", None)
                stage["gate"]["required_approvals"] = required
        monkeypatch.setattr(gates_mod, "load_pipeline", lambda: copy.deepcopy(patched))


def _approve(run: Path, approver: str, token: str, gate_id: str = "gate_s00") -> dict:
    return gate_approve(
        run.name,
        gate_id=gate_id,
        approver=approver,
        evidence=[f"approved by {approver}"],
        root=run.parent,
        approval_token=token,
    )


def _gate(run: Path, gate_id: str = "gate_s00") -> dict:
    return load_state(run)["gate_status"][gate_id]


def _advance_to(run: Path, target: str) -> None:
    pipeline = load_pipeline()
    order = {stage["id"]: stage["order"] for stage in pipeline["stages"]}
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


def test_multi_approver_partial_then_pass(nano_run, approval_env, monkeypatch):
    run, _, _ = nano_run
    _submit_intake(run)
    _set_required(run, "gate_s00", 2, monkeypatch)

    event = _approve(run, "human:alice", _token(run, "gate_s00", "human:alice", "approve"))
    assert event["event_type"] == "GATE_DECISION"
    assert event["verdict"]["status"] == "PARTIAL"
    gate = _gate(run)
    assert gate["status"] == "pending"
    assert [a["approver"] for a in gate["approvals"]] == ["human:alice"]
    assert load_state(run)["stage_status"]["s00_intake"] == "review"
    assert verify_chain(run / "blackbox.jsonl", run / "state.json") == []

    event = _approve(run, "human:bob", _token(run, "gate_s00", "human:bob", "approve"))
    assert event["verdict"]["status"] == "PASS"
    gate = _gate(run)
    assert gate["status"] == "approved"
    assert gate["decided_by"] == "human:bob"
    assert load_state(run)["stage_status"]["s00_intake"] == "accepted"
    assert verify_chain(run / "blackbox.jsonl", run / "state.json") == []


def test_duplicate_approver_is_refused_without_burning_the_token(nano_run, approval_env, monkeypatch):
    run, _, _ = nano_run
    _submit_intake(run)
    _set_required(run, "gate_s00", 2, monkeypatch)
    _approve(run, "human:alice", _token(run, "gate_s00", "human:alice", "approve"))

    second = _token(run, "gate_s00", "human:alice", "approve")
    with pytest.raises(RunError, match="already approved"):
        _approve(run, "human:alice", second)
    # The refusal is a precondition failure: the token was verified but
    # not spent, so it is still usable once the gate cycle allows it.
    assert not _is_jti_spent(second.split(".")[1])
    assert _gate(run)["status"] == "pending"


def test_reject_resets_partial_approvals(nano_run, approval_env, monkeypatch):
    run, _, _ = nano_run
    _submit_intake(run)
    _set_required(run, "gate_s00", 2, monkeypatch)
    _approve(run, "human:alice", _token(run, "gate_s00", "human:alice", "approve"))

    gate_reject(
        run.name,
        gate_id="gate_s00",
        approver="human:bob",
        evidence=["brief needs rework"],
        root=run.parent,
        approval_token=_token(run, "gate_s00", "human:bob", "reject"),
    )
    assert _gate(run)["status"] == "rejected"
    assert load_state(run)["stage_status"]["s00_intake"] == "in_progress"

    _submit_intake(run)
    # Alice's pre-reject approval does not carry over: her fresh approval
    # is the first of the new cycle, not the second.
    event = _approve(run, "human:alice", _token(run, "gate_s00", "human:alice", "approve"))
    assert event["verdict"]["status"] == "PARTIAL"
    assert [a["approver"] for a in _gate(run)["approvals"]] == ["human:alice"]

    event = _approve(run, "human:bob", _token(run, "gate_s00", "human:bob", "approve"))
    assert event["verdict"]["status"] == "PASS"
    assert load_state(run)["stage_status"]["s00_intake"] == "accepted"
    assert verify_chain(run / "blackbox.jsonl", run / "state.json") == []


def test_spent_token_replay_is_refused(nano_run, approval_env, monkeypatch):
    run, _, _ = nano_run
    _submit_intake(run)
    _set_required(run, "gate_s00", 2, monkeypatch)
    alice_token = _token(run, "gate_s00", "human:alice", "approve")
    _approve(run, "human:alice", alice_token)

    gate_reject(
        run.name,
        gate_id="gate_s00",
        approver="human:bob",
        evidence=["rework"],
        root=run.parent,
        approval_token=_token(run, "gate_s00", "human:bob", "reject"),
    )
    _submit_intake(run)
    # Approvals were reset by the reject, so only replay protection can
    # refuse alice's original token now.
    with pytest.raises(RunError, match="replay"):
        _approve(run, "human:alice", alice_token)


def test_token_survives_a_decision_refused_by_its_preconditions(nano_run, approval_env):
    run, _, _ = nano_run
    token = _token(run, "gate_s00", "human:alice", "approve")
    with pytest.raises(RunError, match="expected one of"):
        _approve(run, "human:alice", token)  # nothing submitted yet

    _submit_intake(run)
    event = _approve(run, "human:alice", token)
    assert event["verdict"]["status"] == "PASS"


def test_s3_partial_approval_does_not_import_the_plan(nano_run, approval_env, monkeypatch):
    run, _, _ = nano_run
    _advance_to(run, "s3_plan")
    _write(run, "artifacts/spec.md", "## Требования\n\n`REQ-001` хранить задачи.\n")
    _write(run, "artifacts/plan.md", PLAN)
    _write(run, "artifacts/technical-debt.md", "## 1. Долг\n\nНет.\n## 2. План\n\nНет.\n")
    write_stage_verification(run, "s3_plan")
    submit_work(
        run.name,
        stage_id="s3_plan",
        role="01-smart-interviewer",
        artifacts=["artifacts/plan.md", "artifacts/technical-debt.md"],
        root=run.parent,
    )
    submit_work(
        run.name,
        stage_id="s3_plan",
        role="02-independent-verifier",
        artifacts=["artifacts/verification/s3_plan/verification.md"],
        root=run.parent,
    )
    assert load_state(run)["stage_status"]["s3_plan"] == "review"
    _set_required(run, "gate_s3", 2)

    # The shipped pipeline names the verifier as gate_s3's only approver.
    # Inject a human co-approver: a countersignature may only follow the
    # verifier's recorded PASS, never substitute for it.
    patched = copy.deepcopy(load_pipeline())
    for stage in patched["stages"]:
        if stage["id"] == "s3_plan":
            stage["gate"]["approvers"] = ["02-independent-verifier", "human"]
            stage["gate"].pop("approver", None)
    monkeypatch.setattr(gates_mod, "load_pipeline", lambda: patched)

    alice_token = _token(run, "gate_s3", "human:alice", "approve")
    with pytest.raises(VerificationError, match="must approve first"):
        _approve(run, "human:alice", alice_token, gate_id="gate_s3")
    assert not _is_jti_spent(alice_token.split(".")[1])

    event = gate_approve(
        run.name,
        gate_id="gate_s3",
        approver="02-independent-verifier",
        evidence=["plan verified"],
        root=run.parent,
    )
    assert event["verdict"]["status"] == "PARTIAL"
    assert _gate(run, "gate_s3")["status"] == "pending"
    assert load_state(run)["stage_status"]["s3_plan"] == "review"
    assert load_state(run)["tasks"] == {}
    assert not any(
        e["event_type"] == "TASK_ADD" for e in read_events(run / "blackbox.jsonl")
    )
    # A partial approval says nothing about the judged bytes: the
    # verifier's PASS is still fresh for the second approver.
    assert not verification_is_stale(run, stage_id="s3_plan")

    # The verifier's VERIFY PASS is journaled and fresh, so the human
    # countersignature closes the gate — with the same token the refused
    # first attempt did not burn.
    event = _approve(run, "human:alice", alice_token, gate_id="gate_s3")
    assert event["verdict"]["status"] == "PASS"
    assert load_state(run)["stage_status"]["s3_plan"] == "accepted"
    assert set(load_state(run)["tasks"]) == {"TASK-001"}
    assert any(
        e["event_type"] == "TASK_ADD" for e in read_events(run / "blackbox.jsonl")
    )
    assert verify_chain(run / "blackbox.jsonl", run / "state.json") == []


def test_cli_veto_returns_the_event_and_counts_once(nano_run, approval_env, capsys):
    from factory.cli import main as cli_main

    run, _, _ = nano_run
    _submit_intake(run)
    rc = cli_main(
        [
            "veto",
            "--run-id", "run-01",
            "--stage", "s00_intake",
            "--role", "01-smart-interviewer",
            "--code", "VETO-001",
            "--evidence", "brief is ambiguous",
            "--runs-root", str(run.parent),
        ]
    )
    out = capsys.readouterr().out
    assert rc == 0
    vetoes = [e for e in read_events(run / "blackbox.jsonl") if e["event_type"] == "VETO"]
    assert len(vetoes) == 1
    assert vetoes[0]["event_id"] in out
    assert load_state(run)["veto_counters"]["s00_intake"] == 1
    assert verify_chain(run / "blackbox.jsonl", run / "state.json") == []


def test_corrupt_jti_store_fails_closed(nano_run, approval_env):
    run, _, _ = nano_run
    _submit_intake(run)
    store = gates_mod._jti_store_path()
    store.parent.mkdir(parents=True, exist_ok=True)
    store.write_text("{not json", encoding="utf-8")

    with pytest.raises(RunError, match="approval token store is unavailable"):
        _approve(run, "human:alice", _token(run, "gate_s00", "human:alice", "approve"))
    # Nothing was decided or journaled behind the broken store.
    assert _gate(run)["status"] == "pending"
    assert load_state(run)["stage_status"]["s00_intake"] == "review"
    assert not any(
        e["event_type"] == "GATE_DECISION" for e in read_events(run / "blackbox.jsonl")
    )


def test_concurrent_spend_of_one_jti_succeeds_once(approval_env):
    barrier = threading.Barrier(8)
    successes: list[str] = []
    failures: list[str] = []

    def spend() -> None:
        barrier.wait(timeout=10)
        try:
            _spend_jti("race-jti")
        except RunError as exc:
            failures.append(str(exc))
        else:
            successes.append("race-jti")

    threads = [threading.Thread(target=spend) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert successes == ["race-jti"]
    assert len(failures) == 7
    assert all("replay" in failure for failure in failures)
    assert _is_jti_spent("race-jti")
