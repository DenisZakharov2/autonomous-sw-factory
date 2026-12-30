"""recovery_success_rate: rejected tasks that later reached accepted.

Rejects are `REWORK` journal events (reason_code TASK_REJECTED), accepts are
`TASK_DONE` — pinned here against the real engine flow, not hand-written
journal lines.
"""
from __future__ import annotations

from pathlib import Path

from conftest import write_task_verification

from factory.config import load_pipeline
from factory.engine import import_plan, task_accept, task_claim, task_reject, task_submit
from factory.metrics import compute_metrics
from factory.state import load_state, save_state

PLAN = (
    "# Plan\n## 1. Задачи\n"
    "| `task_id` | Роль | `REQ` | `depends_on` | `Allowed Files` | Проверка |\n"
    "| :--- | :--- | :--- | :--- | :--- | :--- |\n"
    "| `TASK-001` | `12-fullstack-developer` | `REQ-001` | `-` | "
    "`product/src/todo.py` | `true` |\n"
    "| `TASK-002` | `12-fullstack-developer` | `REQ-002` | `-` | "
    "`product/src/todo2.py` | `true` |\n"
    "## 2. Покрытие REQ\n`REQ-001` `REQ-002`\n"
)

FILES = {"TASK-001": "product/src/todo.py", "TASK-002": "product/src/todo2.py"}
DELIVERABLE = (
    "## 1. Что сделано\n\nСделано.\n## 2. REQ\n\nREQ-001.\n"
    "## 3. Проверка\n\npytest.\n## 4. Diff\n\nНовый файл.\n"
)


def _advance_to_build(run: Path) -> None:
    pipeline = load_pipeline()
    order = {s["id"]: s["order"] for s in pipeline["stages"]}
    state = load_state(run)
    for stage in pipeline["stages"]:
        if stage["order"] < order["s4_build"]:
            state["stage_status"][stage["id"]] = "accepted"
            state["gate_status"][stage["gate"]["id"]]["status"] = "approved"
    state["restore_drill_passed"] = True
    state["human_spec_approved"] = True
    state["stage_status"]["s4_build"] = "in_progress"
    state["current_stage"] = "s4_build"
    save_state(run, state)


def _file(run: Path, relative: str) -> None:
    path = run / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("x\n", encoding="utf-8")


def _plan_and_advance(run: Path) -> None:
    _advance_to_build(run)
    (run / "artifacts" / "plan.md").write_text(PLAN, encoding="utf-8")
    import_plan(run.name, root=run.parent)
    for relative in FILES.values():
        _file(run, relative)
    for task_id in FILES:
        (run / "tasks" / task_id).mkdir(parents=True, exist_ok=True)
        (run / "tasks" / task_id / "deliverable.md").write_text(
            DELIVERABLE, encoding="utf-8"
        )


def _submit(run: Path, task_id: str) -> None:
    task_claim("run-01", task_id, "12-fullstack-developer", root=run.parent)
    task_submit(
        "run-01", task_id, "12-fullstack-developer", [FILES[task_id]], root=run.parent
    )


def test_recovery_success_rate_is_null_without_rejects(nano_run):
    run, _state, _event = nano_run
    assert compute_metrics(run)["recovery_success_rate"] is None


def test_recovery_success_rate_counts_rejected_then_accepted(nano_run):
    run, _state, _event = nano_run
    _plan_and_advance(run)

    _submit(run, "TASK-001")
    task_reject("run-01", "TASK-001", "test missing", root=run.parent)
    _submit(run, "TASK-002")
    task_reject("run-01", "TASK-002", "test missing", root=run.parent)

    _submit(run, "TASK-001")
    write_task_verification(run, "TASK-001")
    task_accept("run-01", "TASK-001", root=run.parent)

    metrics = compute_metrics(run)
    # TASK-001 recovered after a reject; TASK-002 is still unaccepted.
    assert metrics["recovery_success_rate"] == 0.5


def test_recovery_success_rate_full_recovery(nano_run):
    run, _state, _event = nano_run
    _plan_and_advance(run)

    _submit(run, "TASK-001")
    task_reject("run-01", "TASK-001", "test missing", root=run.parent)
    _submit(run, "TASK-001")
    write_task_verification(run, "TASK-001")
    task_accept("run-01", "TASK-001", root=run.parent)

    assert compute_metrics(run)["recovery_success_rate"] == 1.0


def test_recovery_success_rate_discards_recovery_after_a_later_rework(nano_run):
    run, _state, _event = nano_run
    _plan_and_advance(run)

    _submit(run, "TASK-001")
    task_reject("run-01", "TASK-001", "test missing", root=run.parent)
    _submit(run, "TASK-001")
    write_task_verification(run, "TASK-001")
    task_accept("run-01", "TASK-001", root=run.parent)

    state = load_state(run)
    state["tasks"]["TASK-001"]["status"] = "review"
    save_state(run, state)
    task_reject("run-01", "TASK-001", "regression found", root=run.parent)

    assert compute_metrics(run)["recovery_success_rate"] == 0.0
