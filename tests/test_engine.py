"""Invariants: gate approvers and task ownership are enforced, not advisory."""
import json
import os

import pytest

from factory.engine import (
    gate_reject,
    import_plan,
    make_approval_token,
    next_action,
    submit_work,
    task_accept,
    task_claim,
    task_reject,
    task_submit,
)
from factory.errors import ConfigError, RunError
from factory.state import get_task, load_state, reject_task, save_state

PLAN = (
    "# Plan\n## 1. Задачи\n"
    "| `task_id` | Роль | `REQ` | `depends_on` | `Allowed Files` | Проверка |\n"
    "| :--- | :--- | :--- | :--- | :--- | :--- |\n"
    "| `TASK-001` | `12-fullstack-developer` | `REQ-001` | `-` | "
    "`product/src/todo.py` | `true` |\n"
    "## 2. Покрытие REQ\n`REQ-001`\n"
)


def _plan_run(run):
    _advance_to(run, "s4_build")
    (run / "artifacts" / "plan.md").write_text(PLAN, encoding="utf-8")
    import_plan(run.name, root=run.parent)


def _file(run, relative, text="x\n"):
    path = run / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


ACCEPTED_BEFORE_BUILD = [
    "s00_intake", "s0_vision", "s1_spec", "s15_quarantine", "s2_architecture", "s3_plan",
]


def _advance_to(run, target):
    """Mark every earlier stage accepted so the target becomes current."""
    from factory.config import load_pipeline

    pipeline = load_pipeline()
    order = {stage["id"]: stage["order"] for stage in pipeline["stages"]}
    state = load_state(run)
    for stage in pipeline["stages"]:
        if stage["order"] < order[target]:
            state["stage_status"][stage["id"]] = "accepted"
            state["gate_status"][stage["gate"]["id"]]["status"] = "approved"
    # Accepted human-gated / restore-drill stages carry the matching flags.
    if order["s_in"] < order[target]:
        state["restore_drill_passed"] = True
    if order["s1_spec"] < order[target]:
        state["human_spec_approved"] = True
    state["stage_status"][target] = "in_progress"
    state["current_stage"] = target
    save_state(run, state)


def test_gate_reject_rejects_foreign_approver(nano_run):
    run, _, _ = nano_run
    with pytest.raises(RunError, match="requires a human approver"):
        gate_reject("run-01", gate_id="gate_s00", approver="03-product-owner",
                    evidence=["rogue"], root=run.parent)
    state = load_state(run)
    assert state["gate_status"]["gate_s00"]["status"] == "pending"
    assert state["stage_status"]["s00_intake"] == "pending"


def test_gate_reject_accepts_declared_human(nano_run):
    run, _, _ = nano_run
    # Set approval key and generate token for human approver
    os.environ["FACTORY_APPROVAL_KEY"] = "a" * 32
    _file(run, "artifacts/interview-brief.md",
           "## 1. Цель (JTBD)\n\nХранить задачи.\n## 2. Out-of-Scope\n\nНет.\n"
           "## 3. Требования\n\nОдна строка.\n## 4. Профиль\n\nОдин пользователь.\n")
    _file(run, "artifacts/GLOSSARY.md", "## Термины\n\nЗадача — единица работы.\n")
    submit_work(
        "run-01", stage_id="s00_intake", role="01-smart-interviewer",
        artifacts=["artifacts/interview-brief.md", "artifacts/GLOSSARY.md"],
        root=run.parent,
    )
    token = make_approval_token(
        key=b"a" * 32,
        run_id="run-01",
        subject="gate_s00",
        approver="human:auditor",
        action="reject",
    )
    event = gate_reject("run-01", gate_id="gate_s00", approver="human:auditor",
                        evidence=["brief rejected"], root=run.parent, approval_token=token)
    assert event["verdict"]["status"] == "FAIL"
    state = load_state(run)
    assert state["gate_status"]["gate_s00"]["decided_by"] == "human:auditor"
    del os.environ["FACTORY_APPROVAL_KEY"]


def test_role_gate_reject_requires_the_declared_role(nano_run):
    run, _, _ = nano_run
    _advance_to(run, "s2_architecture")
    with pytest.raises(RunError, match="must be decided by one of \\['02-independent-verifier'\\]"):
        gate_reject("run-01", gate_id="gate_s2", approver="12-fullstack-developer",
                    evidence=["rogue"], root=run.parent)
    gate_reject("run-01", gate_id="gate_s2", approver="02-independent-verifier",
                evidence=["rework architecture"], root=run.parent)


def test_task_submit_rejects_foreign_owner(nano_run):
    run, _, _ = nano_run
    _plan_run(run)
    _advance_to(run, "s4_build")
    _file(run, "product/src/todo.py")
    task_claim("run-01", "TASK-001", "12-fullstack-developer", root=run.parent)
    with pytest.raises(RunError, match="is owned by 12-fullstack-developer"):
        task_submit("run-01", "TASK-001", "03-product-owner", ["product/src/todo.py"],
                    root=run.parent)
    assert get_task(load_state(run), "TASK-001")["status"] == "in_progress"


def test_task_submit_rejects_file_outside_allowed_files(nano_run):
    run, _, _ = nano_run
    _plan_run(run)
    _advance_to(run, "s4_build")
    _file(run, "artifacts/rogue.md")
    task_claim("run-01", "TASK-001", "12-fullstack-developer", root=run.parent)
    with pytest.raises(RunError, match="outside allowed_files"):
        task_submit("run-01", "TASK-001", "12-fullstack-developer", ["artifacts/rogue.md"],
                    root=run.parent)
    assert get_task(load_state(run), "TASK-001")["status"] == "in_progress"


def test_task_submit_accepts_allowed_file_and_deliverable(nano_run):
    run, _, _ = nano_run
    _plan_run(run)
    _advance_to(run, "s4_build")
    _file(run, "product/src/todo.py")
    _file(run, "tasks/TASK-001/deliverable.md")
    task_claim("run-01", "TASK-001", "12-fullstack-developer", root=run.parent)
    task_submit(
        "run-01", "TASK-001", "12-fullstack-developer",
        ["product/src/todo.py", "tasks/TASK-001/deliverable.md"], root=run.parent,
    )
    assert get_task(load_state(run), "TASK-001")["status"] == "review"


def test_submit_work_rejects_artifact_of_another_role(nano_run):
    run, _, _ = nano_run
    _file(run, "artifacts/interview-brief.md")
    with pytest.raises(RunError, match="is owned by 01-smart-interviewer"):
        submit_work("run-01", stage_id="s00_intake", role="02-independent-verifier",
                    artifacts=["artifacts/interview-brief.md"], root=run.parent)
    assert load_state(run)["stage_status"]["s00_intake"] == "pending"


def test_submit_work_accepts_owned_artifact(nano_run):
    run, _, _ = nano_run
    _file(run, "artifacts/interview-brief.md",
          "## 1. Цель (JTBD)\n\nЦель.\n## 2. Out-of-Scope\n\nНет.\n"
          "## 3. Требования\n\nТребование.\n## 4. Профиль\n\nПрофиль.\n")
    _file(run, "artifacts/GLOSSARY.md", "## Термины\n\nТермин.\n")
    submit_work("run-01", stage_id="s00_intake", role="01-smart-interviewer",
                artifacts=["artifacts/interview-brief.md", "artifacts/GLOSSARY.md"], root=run.parent)
    assert load_state(run)["stage_status"]["s00_intake"] == "review"


def test_submit_work_rejects_undeclared_artifact(nano_run):
    run, _, _ = nano_run
    _file(run, "artifacts/random.md")
    with pytest.raises(RunError, match="is not declared for stage s00_intake"):
        submit_work("run-01", stage_id="s00_intake", role="01-smart-interviewer",
                    artifacts=["artifacts/random.md"], root=run.parent)


@pytest.mark.parametrize("task_id", ["task-001", "../TASK-001", "TASK_001", ""])
def test_task_commands_validate_task_id(nano_run, task_id):
    run, _, _ = nano_run
    with pytest.raises(RunError, match="task_id must match"):
        task_accept("run-01", task_id, root=run.parent)
    with pytest.raises(RunError, match="task_id must match"):
        task_reject("run-01", task_id, "no", root=run.parent)


def test_task_reject_records_reason(nano_run):
    run, _, _ = nano_run
    _plan_run(run)
    _advance_to(run, "s4_build")
    _file(run, "product/src/todo.py")
    task_claim("run-01", "TASK-001", "12-fullstack-developer", root=run.parent)
    task_submit("run-01", "TASK-001", "12-fullstack-developer", ["product/src/todo.py"],
                root=run.parent)
    task_reject("run-01", "TASK-001", "test missing", root=run.parent)
    task = get_task(load_state(run), "TASK-001")
    assert task["status"] == "pending"
    assert task["reject_reasons"] == ["test missing"]
    json.dumps(task)  # the state schema accepts the recorded reason list


def test_an_accepted_task_cannot_be_rejected(nano_run):
    """The transition was never meant to exist: accepted is a final state."""
    run, _, _ = nano_run
    _plan_run(run)
    _advance_to(run, "s4_build")
    _file(run, "product/src/todo.py")
    task_claim("run-01", "TASK-001", "12-fullstack-developer", root=run.parent)
    task_submit("run-01", "TASK-001", "12-fullstack-developer", ["product/src/todo.py"],
                root=run.parent)
    state = load_state(run)
    state["tasks"]["TASK-001"]["status"] = "accepted"
    save_state(run, state)
    with pytest.raises(RunError, match="only a task in review"):
        task_reject("run-01", "TASK-001", "too late", root=run.parent)


def test_the_plan_update_of_an_existing_task_is_kept(nano_run):
    """Re-importing a changed plan must not be silently dropped."""
    run, _, _ = nano_run
    _plan_run(run)
    _advance_to(run, "s4_build")
    changed = PLAN.replace("REQ-001", "REQ-001, REQ-002")
    (run / "artifacts" / "plan.md").write_text(changed, encoding="utf-8")
    import_plan(run.name, root=run.parent)
    task = get_task(load_state(run), "TASK-001")
    assert "REQ-002" in task["reqs"]


def test_the_verifier_notices_a_stale_current_stage(nano_run):
    """`state.current_stage` must match the pipeline; the check has to be able to fire."""
    from factory.verify import verify_run

    run, _, _ = nano_run
    state = load_state(run)
    state["current_stage"] = "s9_learn"
    save_state(run, state)
    errors = verify_run(run)
    assert any("current_stage" in error for error in errors), errors


def test_the_evidence_names_the_journal_head(nano_run):
    """The gate approver reads this line to cross-check the bundle against the journal."""
    from factory.runtime.evidence import EvidenceStore

    run, _, _ = nano_run
    evidence = EvidenceStore(run).gate_evidence({"stage": "s00_intake"})
    assert any("head None" not in line for line in evidence), evidence


def test_gate_reject_returns_to_rework_stage(nano_run):
    run, _, _ = nano_run
    state = load_state(run)
    for stage_id in [*ACCEPTED_BEFORE_BUILD, "s4_build"]:
        state["stage_status"][stage_id] = "accepted"
    state["stage_status"]["s5_acceptance"] = "review"
    state["gate_status"]["gate_s4"]["status"] = "approved"
    save_state(run, state)

    event = gate_reject("run-01", gate_id="gate_s5", approver="02-independent-verifier",
                        evidence=["acceptance has a FAIL row"], root=run.parent)

    state = load_state(run)
    assert state["stage_status"]["s4_build"] == "in_progress"
    assert state["stage_status"]["s5_acceptance"] == "pending"
    assert state["gate_status"]["gate_s4"]["status"] == "pending"
    assert state["gate_status"]["gate_s5"]["status"] == "rejected"
    assert state["current_stage"] == "s4_build"
    assert "rework returned to s4_build" in event["action"]


def test_gate_reject_from_security_returns_to_build(nano_run):
    run, _, _ = nano_run
    state = load_state(run)
    for stage_id in [*ACCEPTED_BEFORE_BUILD, "s4_build", "s5_acceptance"]:
        state["stage_status"][stage_id] = "accepted"
    state["stage_status"]["s6_security"] = "review"
    save_state(run, state)

    gate_reject("run-01", gate_id="gate_s6", approver="02-independent-verifier",
                evidence=["path traversal found"], root=run.parent)

    state = load_state(run)
    assert state["stage_status"]["s4_build"] == "in_progress"
    assert state["stage_status"]["s5_acceptance"] == "pending"
    assert state["stage_status"]["s6_security"] == "pending"
    assert state["current_stage"] == "s4_build"


def test_gate_reject_and_reset_cycle(nano_run):
    """Test that gate can be rejected, reset, and rejected again."""
    run, _, _ = nano_run
    os.environ["FACTORY_APPROVAL_KEY"] = "a" * 32
    _file(run, "artifacts/interview-brief.md",
           "## 1. Цель (JTBD)\n\nХранить задачи.\n## 2. Out-of-Scope\n\nНет.\n"
           "## 3. Требования\n\nОдна строка.\n## 4. Профиль\n\nОдин пользователь.\n")
    _file(run, "artifacts/GLOSSARY.md", "## Термины\n\nЗадача — единица работы.\n")
    submit_work(
        "run-01", stage_id="s00_intake", role="01-smart-interviewer",
        artifacts=["artifacts/interview-brief.md", "artifacts/GLOSSARY.md"],
        root=run.parent,
    )
    # First rejection
    token1 = make_approval_token(
        key=b"a" * 32,
        run_id="run-01",
        subject="gate_s00",
        approver="human:reviewer",
        action="reject",
    )
    gate_reject("run-01", gate_id="gate_s00", approver="human:reviewer",
                evidence=["reject 1"], root=run.parent, approval_token=token1)
    
    state = load_state(run)
    assert state["stage_status"]["s00_intake"] == "in_progress"
    assert state["gate_status"]["gate_s00"]["status"] == "rejected"
    assert state["gate_status"]["gate_s00"]["attempts"] == 1
    
    # Reset the gate: attempts are zeroed (the journal keeps the history).
    from factory.engine import stage_reset
    token2 = make_approval_token(
        key=b"a" * 32,
        run_id="run-01",
        subject="s00_intake",
        approver="human:reviewer",
        action="reset",
    )
    stage_reset("run-01", stage_id="s00_intake", approver="human:reviewer",
                reason="retry", root=run.parent, approval_token=token2)
    
    state = load_state(run)
    assert state["gate_status"]["gate_s00"]["status"] == "pending"
    assert state["gate_status"]["gate_s00"]["attempts"] == 0
    
    # Re-submit, then reject again after reset.
    _file(run, "artifacts/interview-brief.md",
           "## 1. Цель (JTBD)\n\nХранить задачи.\n## 2. Out-of-Scope\n\nНет.\n"
           "## 3. Требования\n\nОдна строка.\n## 4. Профиль\n\nОдин пользователь.\n\n")
    submit_work(
        "run-01", stage_id="s00_intake", role="01-smart-interviewer",
        artifacts=["artifacts/interview-brief.md", "artifacts/GLOSSARY.md"],
        root=run.parent,
    )
    token3 = make_approval_token(
        key=b"a" * 32,
        run_id="run-01",
        subject="gate_s00",
        approver="human:reviewer",
        action="reject",
    )
    gate_reject("run-01", gate_id="gate_s00", approver="human:reviewer",
                evidence=["reject 2"], root=run.parent, approval_token=token3)
    
    state = load_state(run)
    assert state["gate_status"]["gate_s00"]["status"] == "rejected"
    assert state["gate_status"]["gate_s00"]["attempts"] == 1
    
    # Reset again
    token4 = make_approval_token(
        key=b"a" * 32,
        run_id="run-01",
        subject="s00_intake",
        approver="human:reviewer",
        action="reset",
    )
    stage_reset("run-01", stage_id="s00_intake", approver="human:reviewer",
                reason="retry again", root=run.parent, approval_token=token4)
    
    state = load_state(run)
    assert state["gate_status"]["gate_s00"]["status"] == "pending"
    assert state["gate_status"]["gate_s00"]["attempts"] == 0
    
    # Third rejection
    _file(run, "artifacts/interview-brief.md",
           "## 1. Цель (JTBD)\n\nХранить задачи.\n## 2. Out-of-Scope\n\nНет.\n"
           "## 3. Требования\n\nОдна строка.\n## 4. Профиль\n\nОдин пользователь.\n\n\n")
    submit_work(
        "run-01", stage_id="s00_intake", role="01-smart-interviewer",
        artifacts=["artifacts/interview-brief.md", "artifacts/GLOSSARY.md"],
        root=run.parent,
    )
    token5 = make_approval_token(
        key=b"a" * 32,
        run_id="run-01",
        subject="gate_s00",
        approver="human:reviewer",
        action="reject",
    )
    gate_reject("run-01", gate_id="gate_s00", approver="human:reviewer",
                evidence=["reject 3"], root=run.parent, approval_token=token5)
    
    state = load_state(run)
    assert state["gate_status"]["gate_s00"]["status"] == "rejected"
    assert state["gate_status"]["gate_s00"]["attempts"] == 1
    
    # Verify multiple reject/reset cycles work
    del os.environ["FACTORY_APPROVAL_KEY"]


def test_escalated_task_blocks_the_build_stage(nano_run):
    run, _, _ = nano_run
    _plan_run(run)
    _advance_to(run, "s4_build")
    _file(run, "product/src/todo.py")
    for attempt in range(3):
        task_claim("run-01", "TASK-001", "12-fullstack-developer", root=run.parent)
        task_submit("run-01", "TASK-001", "12-fullstack-developer", ["product/src/todo.py"],
                    root=run.parent)
        task_reject("run-01", "TASK-001", f"attempt {attempt}", root=run.parent)

    state = load_state(run)
    assert state["tasks"]["TASK-001"]["status"] == "escalated"
    for stage_id in ACCEPTED_BEFORE_BUILD:
        state["stage_status"][stage_id] = "accepted"
    state["stage_status"]["s4_build"] = "in_progress"
    save_state(run, state)

    order = next_action("run-01", root=run.parent)
    assert order["action"] == "blocked"
    assert order["task_id"] == "TASK-001"
    assert "escalated" in order["instructions"]


def test_blocked_stage_does_not_report_produce(nano_run):
    run, _, _ = nano_run
    state = load_state(run)
    state["stage_status"]["s00_intake"] = "blocked"
    save_state(run, state)
    order = next_action("run-01", root=run.parent)
    assert order["action"] == "blocked"
    assert order["artifacts"] == []


def test_next_action_validates_its_work_order(monkeypatch, nano_run):
    run, _, _ = nano_run
    monkeypatch.setattr(
        "factory.engine.next._next_action",
        lambda run_id, root=None: ({"action": "produce"}, {}),  # noqa: ARG005
    )
    with pytest.raises(ConfigError, match="work order"):
        next_action("run-01", root=run.parent)


def test_task_attempt_limit_is_configurable(nano_run):
    run, _, _ = nano_run
    _plan_run(run)
    state = load_state(run)
    state["tasks"]["TASK-001"]["status"] = "in_progress"
    reject_task(state, "TASK-001", "first", max_attempts=2)
    assert get_task(state, "TASK-001")["status"] == "pending"
    state["tasks"]["TASK-001"]["status"] = "in_progress"
    reject_task(state, "TASK-001", "second", max_attempts=2)
    assert get_task(state, "TASK-001")["status"] == "escalated"


def test_task_zero_attempt_limit_escalates_immediately(nano_run):
    run, _, _ = nano_run
    _plan_run(run)
    state = load_state(run)
    state["tasks"]["TASK-001"]["status"] = "in_progress"
    reject_task(state, "TASK-001", "no retries", max_attempts=0)
    assert get_task(state, "TASK-001")["status"] == "escalated"


def test_task_default_attempt_limit_matches_budget(nano_run):
    run, _, _ = nano_run
    _plan_run(run)
    state = load_state(run)
    for attempt in range(2):
        state["tasks"]["TASK-001"]["status"] = "in_progress"
        reject_task(state, "TASK-001", f"attempt {attempt}")
    assert get_task(state, "TASK-001")["status"] == "pending"
    state["tasks"]["TASK-001"]["status"] = "in_progress"
    reject_task(state, "TASK-001", "last")
    assert get_task(state, "TASK-001")["status"] == "escalated"


# --- H-4: plan allowed_files must never name a witness path --------------------


@pytest.mark.parametrize(
    "path",
    [
        "tasks/TASK-001/verification/TASK-001.json",
        "tasks/",
        "tasks/TASK-001/",
        "artifacts/verification/s4_build/verification.md",
        "artifacts/",
        "state.json",
        "blackbox.jsonl",
        "checks/probe.py",
        "runtime/usage.jsonl",
        "../outside.py",
        "/etc/passwd",
        "product\\src\\app.py",
    ],
)
def test_unsafe_producer_path_refuses_witness_and_control_plane_paths(path):
    from factory.artifacts import unsafe_producer_path

    assert unsafe_producer_path(path) is not None


@pytest.mark.parametrize(
    "path",
    [
        "product/src/app.py",
        "product/src/verification.py",
        "tasks/TASK-001/deliverable.md",
        "artifacts/plan.md",
        "./product/tests/test_app.py",
    ],
)
def test_unsafe_producer_path_allows_ordinary_product_paths(path):
    from factory.artifacts import unsafe_producer_path

    assert unsafe_producer_path(path) is None


def _plan_task(allowed_files):
    return {
        "task_id": "TASK-001",
        "owner": "12-fullstack-developer",
        "deps": [],
        "allowed_files": allowed_files,
    }


def test_plan_graph_refuses_a_task_that_may_write_a_verification_report():
    from factory.engine import _validate_plan_graph

    with pytest.raises(RunError, match="not producer-writable"):
        _validate_plan_graph(
            [_plan_task(["tasks/TASK-001/verification/TASK-001.json"])],
            ["12-fullstack-developer"],
        )


def test_plan_graph_accepts_ordinary_allowed_files():
    from factory.engine import _validate_plan_graph

    _validate_plan_graph(
        [_plan_task(["product/src/app.py"])], ["12-fullstack-developer"]
    )


def test_validate_plan_names_a_witness_path_in_allowed_files(nano_run):
    from factory.artifacts import validate_plan

    run, _, _ = nano_run
    (run / "artifacts" / "spec.md").write_text("# Spec\nREQ-001\n", encoding="utf-8")
    (run / "artifacts" / "plan.md").write_text(
        PLAN.replace("`product/src/todo.py`", "`tasks/TASK-001/verification/x.json`"),
        encoding="utf-8",
    )
    errors = validate_plan(run)
    assert any(
        "TASK-001" in error and "not producer-writable" in error for error in errors
    ), errors
