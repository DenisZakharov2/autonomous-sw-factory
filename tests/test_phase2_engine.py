"""Регрессионные тесты для Фазы 2 аудита (ENG-01..ENG-16, движок и верификация).

Каждый тест ломается на старом коде и проходит на исправленном. Где полный
поток гейта избыточен, состояние выставляется напрямую — тест проверяет именно
исправленную ветку кода, а не всю цепочку submit→verify→approve.
"""
from __future__ import annotations

import json
import os
import time

import pytest

from factory.config import load_pipeline
from factory.engine import (
    accept_risk,
    artifact_rerecord,
    gate_approve,
    import_plan,
    init_run,
    make_approval_token,
    next_action,
    stage_reset,
    submit_work,
    veto,
)
from factory.engine.core import _validate_plan_graph
from factory.engine.gates import _is_jti_spent, _verify_approval_token
from factory.engine.lifecycle import _archive_existing
from factory.engine.verification import verification_is_stale
from factory.errors import JournalError, RunError
from factory.invariants import ERROR, check_invariants
from factory.journal import read_events, sha256_file
from factory.pipeline import validate_pipeline
from factory.state import load_state, save_state
from factory.verify import (
    artifact_integrity_errors,
    check_state_consistency,
    verification_policy_errors,
    verify_run,
)
from factory.verify.roles import parse_role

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
    "`product/src/todo.py`, `product/src/other.py` | `true` |\n"
    "## 2. Покрытие REQ\n`REQ-001`\n"
)


def _write(run, relative, text):
    path = run / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _advance_to(run, target):
    pipeline = load_pipeline()
    order = {s["id"]: s["order"] for s in pipeline["stages"]}
    state = load_state(run)
    for s in pipeline["stages"]:
        if s["order"] < order[target]:
            state["stage_status"][s["id"]] = "accepted"
            state["gate_status"][s["gate"]["id"]]["status"] = "approved"
    if order["s_in"] < order[target]:
        state["restore_drill_passed"] = True
    if order["s1_spec"] < order[target]:
        state["human_spec_approved"] = True
    state["stage_status"][target] = "in_progress"
    state["current_stage"] = target
    save_state(run, state)


def _submit_intake(run):
    _write(run, "artifacts/interview-brief.md", BRIEF)
    _write(run, "artifacts/GLOSSARY.md", GLOSSARY)
    return submit_work(
        run.name,
        stage_id="s00_intake",
        role="01-smart-interviewer",
        artifacts=["artifacts/interview-brief.md", "artifacts/GLOSSARY.md"],
        root=run.parent,
    )


def _token(run, subject, approver, action):
    return make_approval_token(
        key=KEY, run_id=run.name, subject=subject, approver=approver, action=action
    )


def _set_human_key(monkeypatch=None):
    os.environ["FACTORY_APPROVAL_KEY"] = KEY.decode()


# ---------------------------------------------------------------------------
# ENG-01: veto() не работает на escalated/blocked и учитывает rework_to
# ---------------------------------------------------------------------------
def test_veto_refused_on_escalated_stage(nano_run):
    run, _, _ = nano_run
    _submit_intake(run)
    _set_human_key()
    state = load_state(run)
    state["stage_status"]["s00_intake"] = "escalated"
    state["veto_counters"]["s00_intake"] = 3
    save_state(run, state)
    before = json.loads((run / "state.json").read_text(encoding="utf-8"))
    with pytest.raises(RunError, match="expected one of"):
        veto(
            "run-01", stage_id="s00_intake", role="01-smart-interviewer",
            code="VETO-001", evidence=["x"], root=run.parent,
        )
    after = json.loads((run / "state.json").read_text(encoding="utf-8"))
    assert after["stage_status"] == before["stage_status"]
    assert after["veto_counters"] == before["veto_counters"]


# ---------------------------------------------------------------------------
# ENG-02: read-only `factory next` не импортирует план на s4_build
# ---------------------------------------------------------------------------
def test_next_on_s4_build_without_tasks_is_blocked_and_does_not_mutate(tmp_path):
    run, state, _ = init_run("run-01", "nano", root=tmp_path)
    _advance_to(run, "s4_build")
    state_before = json.loads((run / "state.json").read_text(encoding="utf-8"))
    journal_before = (run / "blackbox.jsonl").read_text(encoding="utf-8")
    order = next_action("run-01", root=tmp_path)
    assert order["action"] == "blocked"
    assert "factory task import" in order["next_command"]
    assert json.loads((run / "state.json").read_text(encoding="utf-8")) == state_before
    assert (run / "blackbox.jsonl").read_text(encoding="utf-8") == journal_before


# ---------------------------------------------------------------------------
# ENG-05: слот "human" в смешанном гейте занимается один раз
# ---------------------------------------------------------------------------
def test_mixed_gate_second_human_refused(nano_run):
    run, _, _ = nano_run
    _submit_intake(run)
    # Выставляем стадию в review и гейт в частичное одобрение одним человеком.
    state = load_state(run)
    state["stage_status"]["s00_intake"] = "review"
    gate = state["gate_status"]["gate_s00"]
    gate["status"] = "pending"
    gate["required_approvals"] = 2
    gate["approvals"] = [{"approver": "human:alice", "action": "approve", "at": "t", "jti": None}]
    save_state(run, state)
    _set_human_key()
    second = _token(run, "gate_s00", "human:bob", "approve")
    with pytest.raises(RunError, match="no free human approval slot"):
        gate_approve(
            run.name, gate_id="gate_s00", approver="human:bob",
            evidence=["bob"], root=run.parent, approval_token=second,
        )
    assert load_state(run)["gate_status"]["gate_s00"]["status"] == "pending"
    assert load_state(run)["stage_status"]["s00_intake"] != "accepted"


# ---------------------------------------------------------------------------
# ENG-06: artifact_rerecord — строгий владелец, human-токен на human-gated
# ---------------------------------------------------------------------------
def test_rerecord_refuses_empty_owner(nano_run):
    run, _, _ = nano_run
    _advance_to(run, "s1_spec")
    _write(run, "artifacts/spec.md", "## 1. Требования\n\nREQ-001.\n## 2. Приёмка\n\nA-1.\n")
    _write(
        run,
        "artifacts/spec-human.md",
        "## 1. Что делает система\n\nОК.\n## 2. Как проверяем\n\nТест.\n",
    )
    submit_work(
        run.name,
        stage_id="s1_spec",
        role="01-smart-interviewer",
        artifacts=["artifacts/spec.md", "artifacts/spec-human.md"],
        root=run.parent,
    )
    state = load_state(run)
    state["stage_status"]["s1_spec"] = "accepted"
    state["human_spec_approved"] = True
    save_state(run, state)
    with pytest.raises(JournalError, match="owned by .* not"):
        artifact_rerecord(
            "run-01", path="artifacts/spec.md", role="",
            reason="typo", evidence=["e"], root=run.parent,
        )


def test_rerecord_human_gated_requires_token(tmp_path):
    run, _, _ = init_run("run-01", "nano", root=tmp_path)
    _advance_to(run, "s1_spec")
    _write(run, "artifacts/spec.md", "## 1. Требования\n\nREQ-001.\n## 2. Приёмка\n\nA-1.\n")
    _write(
        run,
        "artifacts/spec-human.md",
        "## 1. Что делает система\n\nОК.\n## 2. Как проверяем\n\nТест.\n",
    )
    submit_work(
        run.name, stage_id="s1_spec", role="01-smart-interviewer",
        artifacts=["artifacts/spec.md", "artifacts/spec-human.md"], root=run.parent,
    )
    state = load_state(run)
    state["stage_status"]["s1_spec"] = "accepted"
    state["human_spec_approved"] = True
    save_state(run, state)
    _set_human_key()
    _write(run, "artifacts/spec.md", "## 1. Требования\n\nREQ-001 изменено.\n## 2. Приёмка\n\nA-1.\n")
    with pytest.raises(RunError, match="requires --approver human:<id>"):
        artifact_rerecord(
            "run-01", path="artifacts/spec.md", role="01-smart-interviewer",
            reason="typo", evidence=["e"], root=run.parent,
        )


# ---------------------------------------------------------------------------
# ENG-07: gate_approve валидирует план ДО VERIFY/спенда JTI
# ---------------------------------------------------------------------------
def test_approve_rejects_bad_plan_without_spending_jti(nano_run):
    run, _, _ = nano_run
    _advance_to(run, "s3_plan")
    _write(run, "artifacts/spec.md", "## Требования\n\n`REQ-001`.\n")
    _write(run, "artifacts/plan.md", "# Plan\nbad\n")
    state = load_state(run)
    state["stage_status"]["s3_plan"] = "review"
    save_state(run, state)
    _set_human_key()
    token = _token(run, "gate_s3", "human:alice", "approve")
    jti = token.split(".")[1]
    with pytest.raises(RunError):
        gate_approve(
            run.name, gate_id="gate_s3", approver="human:alice",
            evidence=["plan"], root=run.parent, approval_token=token,
        )
    assert not _is_jti_spent(jti)


# ---------------------------------------------------------------------------
# ENG-08: submitted очищается при rework / GATE_DECISION FAIL
# ---------------------------------------------------------------------------
def test_integrity_ok_after_rework_removes_file(tmp_path):
    run, _, _ = init_run("run-01", "nano", root=tmp_path)
    _advance_to(run, "s4_build")
    _write(run, "artifacts/plan.md", PLAN)
    import_plan("run-01", root=tmp_path)
    _write(run, "product/src/todo.py", "TASKS = []\n")
    deliverable = (
        "## 1. Что сделано\n\nГотово.\n## 2. REQ\n\nREQ-001.\n"
        "## 3. Проверка\n\nOK.\n## 4. Diff\n\nA.\n"
    )
    _write(run, "tasks/TASK-001/deliverable.md", deliverable)
    from factory.engine import task_claim, task_reject, task_submit
    task_claim("run-01", "TASK-001", "12-fullstack-developer", root=tmp_path)
    task_submit(
        "run-01", "TASK-001", "12-fullstack-developer",
        ["product/src/todo.py", "tasks/TASK-001/deliverable.md"], root=tmp_path,
    )
    # Первый сабмит записал файлы в task_submitted.
    assert any(
        e["event_type"] == "ARTIFACT_SUBMIT" for e in read_events(run / "blackbox.jsonl")
    )
    # REWORK: задача возвращена на доработку, файл удалён, сдан другой.
    task_reject("run-01", "TASK-001", "rework", root=tmp_path)
    os.remove(run / "product/src/todo.py")
    _write(run, "product/src/other.py", "x = 1\n")
    task_claim("run-01", "TASK-001", "12-fullstack-developer", root=tmp_path)
    task_submit(
        "run-01", "TASK-001", "12-fullstack-developer",
        ["product/src/other.py", "tasks/TASK-001/deliverable.md"], root=tmp_path,
    )
    errors = verify_run(run, "s4_build")
    assert not any("artifact is missing: product/src/todo.py" in e for e in errors), errors


# ---------------------------------------------------------------------------
# ENG-09: validate_plan_graph — дубликаты, пустые allowed_files, транзитивные deps
# ---------------------------------------------------------------------------
def _task(task_id, deps=None, files=None):
    return {
        "task_id": task_id, "stage": "s4_build", "owner": "12-fullstack-developer",
        "reqs": [], "deps": deps or [],
        "allowed_files": files if files is not None else ["product/src/a.py"],
        "status": "pending", "attempts": 0, "artifacts": [], "lease": None,
    }


def test_plan_graph_rejects_duplicate_and_empty_allowed_files():
    base = _task("TASK-001")
    with pytest.raises(RunError, match="unique task_id"):
        _validate_plan_graph([base, dict(base)], ["12-fullstack-developer"])
    with pytest.raises(RunError, match="no allowed_files"):
        _validate_plan_graph([_task("TASK-001", files=[])], ["12-fullstack-developer"])


def test_plan_graph_allows_transitive_shared_file():
    tasks = [
        _task("TASK-001", files=["product/src/shared.py"]),
        _task("TASK-002", deps=["TASK-001"], files=["product/src/shared.py"]),
        _task("TASK-003", deps=["TASK-002"], files=["product/src/shared.py"]),
    ]
    _validate_plan_graph(tasks, ["12-fullstack-developer"])


# ---------------------------------------------------------------------------
# ENG-10: validate_pipeline — порядок entry/rework_to, approvers, required_approvals
# ---------------------------------------------------------------------------
def test_validate_pipeline_rejects_bad_gate_and_order():
    pipeline = load_pipeline()
    bad = json.loads(json.dumps(pipeline))
    bad["stages"][0]["rework_to"] = bad["stages"][-1]["id"]
    assert any("later stage" in e for e in validate_pipeline(bad)), validate_pipeline(bad)
    bad2 = json.loads(json.dumps(pipeline))
    bad2["stages"][0]["gate"]["approvers"] = []
    assert any("no approvers" in e for e in validate_pipeline(bad2)), validate_pipeline(bad2)
    bad3 = json.loads(json.dumps(pipeline))
    bad3["stages"][0]["gate"]["required_approvals"] = 9
    assert any("between 1 and" in e for e in validate_pipeline(bad3)), validate_pipeline(bad3)


# ---------------------------------------------------------------------------
# ENG-13: check_state_consistency — флаги и монотонность accepted
# ---------------------------------------------------------------------------
def test_consistency_requires_human_flags_and_monotonic(tmp_path):
    run, _, _ = init_run("run-01", "nano", root=tmp_path)
    _advance_to(run, "s1_spec")
    state = load_state(run)
    state["stage_status"]["s1_spec"] = "accepted"
    state["human_spec_approved"] = False
    save_state(run, state)
    errors = check_state_consistency(run, state, load_pipeline())
    assert any("human_spec_approved is false" in e for e in errors), errors

    state2 = load_state(run)
    state2["stage_status"]["s1_spec"] = "accepted"
    state2["human_spec_approved"] = True
    state2["stage_status"]["s2_architecture"] = "accepted"
    state2["gate_status"]["gate_s2"]["status"] = "approved"
    state2["current_stage"] = "s1_spec"
    save_state(run, state2)
    errors2 = check_state_consistency(run, state2, load_pipeline())
    assert any("accepted stages after current stage" in e for e in errors2), errors2


# ---------------------------------------------------------------------------
# ENG-14: parse_role на CRLF и с `---` внутри тела frontmatter
# ---------------------------------------------------------------------------
def test_parse_role_crlf(tmp_path):
    path = tmp_path / "01-smart-interviewer.md"
    content = (
        "---\r\nrole_id: 01-smart-interviewer\r\ntitle: X\r\n---\r\n## 1. Назначение\n\nТекст.\r\n"
    )
    path.write_text(content, encoding="utf-8")
    fm, body = parse_role(path)
    assert fm["role_id"] == "01-smart-interviewer"
    assert "## 1. Назначение" in body


def test_parse_role_triple_dash_in_body(tmp_path):
    path = tmp_path / "01-smart-interviewer.md"
    content = (
        "---\nrole_id: 01-smart-interviewer\ntitle: X\n---\n"
        "## 1. Назначение\n\nСтрока с --- внутри.\n"
    )
    path.write_text(content, encoding="utf-8")
    fm, body = parse_role(path)
    assert fm["role_id"] == "01-smart-interviewer"
    assert "--- внутри" in body


# ---------------------------------------------------------------------------
# ENG-15: jti regex, exp <= now, | в subject/approver
# ---------------------------------------------------------------------------
def test_verify_token_rejects_exp_boundary_and_bad_jti():
    good = make_approval_token(
        key=KEY, run_id="run-01", subject="gate_s00", approver="human:a", action="approve"
    )
    exp, jti, _ = good.split(".", 2)
    # exp == now -> отказ.
    with pytest.raises(RunError, match="expired"):
        _verify_approval_token("run-01", "gate_s00", "human:a", f"{int(time.time())}.{jti}.x", "approve")
    # невалидный jti с неверным дайджестом -> ошибка jti раньше, чем HMAC.
    with pytest.raises(RunError, match="jti is invalid"):
        _verify_approval_token(
            "run-01", "gate_s00", "human:a",
            f"{int(time.time()) + 60}.short!bad.x", "approve",
        )
    # | в subject -> mint отказывает.
    with pytest.raises(RunError, match="must not contain '|'"):
        make_approval_token(
            key=KEY, run_id="run-01", subject="g|ate", approver="human:a", action="approve"
        )


# ---------------------------------------------------------------------------
# ENG-16: stage_reset обнуляет attempts
# ---------------------------------------------------------------------------
def test_stage_reset_nulls_attempts(nano_run):
    run, _, _ = nano_run
    _submit_intake(run)
    _set_human_key()
    state = load_state(run)
    state["stage_status"]["s00_intake"] = "escalated"
    state["gate_status"]["gate_s00"]["attempts"] = 3
    save_state(run, state)
    stage_reset(
        "run-01", stage_id="s00_intake", approver="human:alice",
        reason="reset", root=run.parent,
        approval_token=_token(run, "s00_intake", "human:alice", "reset"),
    )
    assert load_state(run)["gate_status"]["gate_s00"]["attempts"] == 0


# ---------------------------------------------------------------------------
# ENG-04 (ч.3): accept_risk требует вердикт на role-гейте
# ---------------------------------------------------------------------------
def test_accept_risk_refuses_role_gate_without_verdict(tmp_path):
    run, _, _ = init_run("run-01", "nano", root=tmp_path)
    _advance_to(run, "s2_architecture")
    state = load_state(run)
    state["stage_status"]["s2_architecture"] = "escalated"
    save_state(run, state)
    _set_human_key()
    token = _token(run, "gate_s2", "human:reviewer", "accept-risk")
    with pytest.raises(RunError, match="no recorded verdict"):
        accept_risk(
            "run-01", gate_id="gate_s2", approver="human:reviewer",
            risk="risk", mitigation="mitigation", root=tmp_path, approval_token=token,
        )


# ---------------------------------------------------------------------------
# ENG-04 (ч.1): RISK_ACCEPTANCE связывает артефакты, как GATE_DECISION PASS
# ---------------------------------------------------------------------------
def test_integrity_treats_risk_acceptance_as_approved_artifacts(nano_run):
    run, _, _ = nano_run
    path = _write(run, "artifacts/interview-brief.md", BRIEF)
    state = load_state(run)
    state["stage_status"]["s00_intake"] = "accepted"
    save_state(run, state)
    entry = {
        "path": "artifacts/interview-brief.md",
        "sha256": sha256_file(path),
        "bytes": path.stat().st_size,
    }
    events = [
        {
            "event_type": "RISK_ACCEPTANCE",
            "stage": "s00_intake",
            "task_id": None,
            "verdict": {"status": "ACCEPTED_RISK"},
            "artifacts": [entry],
        }
    ]
    assert artifact_integrity_errors(run, state, events) == []
    path.write_text(BRIEF + "\nподмена\n", encoding="utf-8")
    errors = artifact_integrity_errors(run, state, events)
    assert any("tampered after submission/approval" in error for error in errors), errors


# ---------------------------------------------------------------------------
# ENG-09 (ч.3): внешний импорт не пропускает пересечение с существующими
# ---------------------------------------------------------------------------
def test_import_plan_rejects_overlap_with_existing_task(tmp_path):
    run, _, _ = init_run("run-01", "nano", root=tmp_path)
    _advance_to(run, "s4_build")
    plan = (
        "# Plan\n## 1. Задачи\n"
        "| `task_id` | Роль | `REQ` | `depends_on` | `Allowed Files` | Проверка |\n"
        "| :--- | :--- | :--- | :--- | :--- | :--- |\n"
        "| `TASK-001` | `12-fullstack-developer` | `REQ-001` | `-` | "
        "`product/src/a.py` | `true` |\n"
    )
    _write(run, "artifacts/plan.md", plan)
    import_plan("run-01", root=tmp_path)
    plan2 = plan.replace("TASK-001", "TASK-002").replace("REQ-001", "REQ-002")
    _write(run, "artifacts/plan.md", plan2)
    with pytest.raises(RunError, match="write the same files"):
        import_plan("run-01", root=tmp_path)


# ---------------------------------------------------------------------------
# ENG-12: два архива в одну секунду не вкладываются друг в друга
# ---------------------------------------------------------------------------
def test_archive_existing_is_unique_within_one_second(tmp_path):
    run = tmp_path / "run-01"
    run.mkdir()
    (run / "marker").write_text("first", encoding="utf-8")
    first = _archive_existing(run)
    run.mkdir()
    (run / "marker").write_text("second", encoding="utf-8")
    second = _archive_existing(run)
    assert first != second
    assert first.parent == second.parent
    assert (first / "marker").read_text(encoding="utf-8") == "first"
    assert (second / "marker").read_text(encoding="utf-8") == "second"
    assert not (first / run.name).exists()


# ---------------------------------------------------------------------------
# ENG-16 (ч.1): INV-06 проверяет существование файла schema
# ---------------------------------------------------------------------------
def test_inv06_checks_schema_exists():
    from factory.config import PACKAGE_ROOT

    registry = {
        "artifacts": {
            "x": {
                "template": "templates/interview-brief.tmpl",
                "schema": "schemas/does-not-exist.schema.json",
            }
        }
    }
    findings = check_invariants(PACKAGE_ROOT, load_pipeline(), registry)
    assert any(
        f.id == "INV-06" and f.severity == ERROR and "schema" in f.message
        for f in findings
    ), [f.message for f in findings]


# ---------------------------------------------------------------------------
# ENG-03 (остаток): цепочка rework инвалидирует промежуточные и task-вердикты
# ---------------------------------------------------------------------------
def test_rework_chain_invalidates_intermediate_stage_verdict(tmp_path):
    events = [
        {
            "event_type": "VERIFY",
            "stage": "s5_acceptance",
            "task_id": None,
            "verdict": {"status": "PASS"},
        },
        {
            "event_type": "GATE_DECISION",
            "stage": "s6_security",
            "task_id": None,
            "verdict": {"status": "FAIL"},
        },
    ]
    assert verification_is_stale(tmp_path, stage_id="s5_acceptance", events=events)


def test_rework_chain_invalidates_reopened_task_verdict(tmp_path):
    events = [
        {
            "event_type": "VERIFY",
            "stage": "s4_build",
            "task_id": "TASK-001",
            "verdict": {"status": "PASS"},
        },
        {
            "event_type": "GATE_DECISION",
            "stage": "s5_acceptance",
            "task_id": None,
            "verdict": {"status": "FAIL"},
        },
    ]
    assert verification_is_stale(
        tmp_path, stage_id="s4_build", task_id="TASK-001", events=events
    )


def test_gate_reject_clears_task_verdicts_on_reopened_stage():
    events = [
        {
            "event_type": "VERIFY",
            "stage": "s4_build",
            "task_id": "TASK-001",
            "verdict": {"status": "PASS"},
            "artifacts": [],
        },
        {
            "event_type": "GATE_DECISION",
            "stage": "s5_acceptance",
            "task_id": None,
            "verdict": {"status": "FAIL"},
            "artifacts": [],
        },
        {
            "event_type": "TASK_DONE",
            "stage": "s4_build",
            "task_id": "TASK-001",
            "verdict": {"status": "PASS"},
            "artifacts": [],
        },
    ]
    errors = verification_policy_errors({"verification_policy": "role"}, events)
    assert any("TASK_DONE without a preceding VERIFY PASS" in e for e in errors), errors


# ---------------------------------------------------------------------------
# ENG-08 (остаток): VETO/GATE_DECISION FAIL очищают цепочку rework_to
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("event_type", "stage"),
    [("VETO", "s6_security"), ("GATE_DECISION", "s5_acceptance")],
)
def test_chain_rework_clears_task_submissions(tmp_path, event_type, stage):
    _write(tmp_path, "product/src/other.py", "x = 1\n")
    other_hash = sha256_file(tmp_path / "product/src/other.py")
    state = {
        "mode": "nano",
        "stage_status": {"s4_build": "review"},
        "tasks": {
            "TASK-001": {
                "task_id": "TASK-001",
                "stage": "s4_build",
                "status": "review",
                "artifacts": ["product/src/other.py"],
            }
        },
    }
    events = [
        {
            "event_type": "ARTIFACT_SUBMIT",
            "stage": "s4_build",
            "task_id": "TASK-001",
            "artifacts": [{"path": "product/src/todo.py", "sha256": "deadbeef"}],
        },
        {
            "event_type": event_type,
            "stage": stage,
            "task_id": None,
            "verdict": {"status": "FAIL"},
            "artifacts": [],
        },
        {
            "event_type": "ARTIFACT_SUBMIT",
            "stage": "s4_build",
            "task_id": "TASK-001",
            "artifacts": [{"path": "product/src/other.py", "sha256": other_hash}],
        },
    ]
    errors = artifact_integrity_errors(tmp_path, state, events)
    assert not any("artifact is missing: product/src/todo.py" in e for e in errors), errors
