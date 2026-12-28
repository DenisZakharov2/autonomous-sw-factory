"""Autonomy level (audit proposal 01 / HANDOFF 2.7): an attempt multiplier.

`strict` x1 is the historical behaviour; `balanced` x2 and `aggressive` x3
(nano only) widen only the rework loop before escalation. Human gates,
approvers and the `blocked` action are untouched — `next` never rewrites
`blocked` into an auto-recover, at any level.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

import pytest

from factory.cli import build_parser
from factory.cli.commands.budget import cmd_budget
from factory.cli.commands.init import cmd_init
from factory.cli.commands.reliability import cmd_reliability
from factory.engine import gate_reject, import_plan, init_run, make_approval_token, next_action
from factory.errors import RunError
from factory.state import (
    autonomy_multiplier,
    effective_max_attempts,
    get_task,
    load_state,
    reject_task,
    save_state,
)

PLAN = (
    "# Plan\n## 1. Задачи\n"
    "| `task_id` | Роль | `REQ` | `depends_on` | `Allowed Files` | Проверка |\n"
    "| :--- | :--- | :--- | :--- | :--- | :--- |\n"
    "| `TASK-001` | `12-fullstack-developer` | `REQ-001` | `-` | "
    "`product/src/todo.py` | `true` |\n"
    "## 2. Покрытие REQ\n`REQ-001`\n"
)


def _plan_run(run: Path) -> None:
    from factory.config import load_pipeline
    from factory.state import load_state, save_state

    pipeline = load_pipeline()
    order = {stage["id"]: stage["order"] for stage in pipeline["stages"]}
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
    (run / "artifacts" / "plan.md").write_text(PLAN, encoding="utf-8")
    import_plan(run.name, root=run.parent)


def test_default_level_is_strict_and_frozen_in_state(tmp_path):
    run_dir, state, event = init_run("run-01", "nano", root=tmp_path)
    assert state["autonomy_level"] == "strict"
    assert autonomy_multiplier(state) == 1
    assert "autonomy_level=strict" in event["action"]
    assert load_state(run_dir)["autonomy_level"] == "strict"


def test_balanced_doubles_the_task_attempt_limit(tmp_path):
    run_dir, state, _ = init_run("run-01", "nano", root=tmp_path, autonomy_level="balanced")
    assert state["autonomy_level"] == "balanced"
    assert autonomy_multiplier(state) == 2
    _plan_run(run_dir)
    state = load_state(run_dir)
    # default_max_attempts is 3; balanced escalates on the 6th reject, not the 3rd.
    for attempt in range(5):
        state["tasks"]["TASK-001"]["status"] = "in_progress"
        reject_task(state, "TASK-001", f"attempt {attempt}")
    assert get_task(state, "TASK-001")["status"] == "pending"
    state["tasks"]["TASK-001"]["status"] = "in_progress"
    reject_task(state, "TASK-001", "last")
    assert get_task(state, "TASK-001")["status"] == "escalated"


def test_aggressive_is_triple_and_nano_only(tmp_path):
    _run, state, _ = init_run("run-01", "nano", root=tmp_path, autonomy_level="aggressive")
    assert autonomy_multiplier(state) == 3
    assert effective_max_attempts(state, 3) == 9
    assert effective_max_attempts(state, 0) == 0  # an explicit no-retry limit stays 0

    with pytest.raises(RunError, match="nano"):
        init_run("run-02", "standard", root=tmp_path, autonomy_level="aggressive")
    # Rejected before any side effect: no half-created run directory.
    assert not (tmp_path / "run-02").exists()


def test_unknown_level_is_rejected_before_any_side_effect(tmp_path):
    with pytest.raises(RunError, match="autonomy level"):
        init_run("run-01", "nano", root=tmp_path, autonomy_level="yolo")
    assert not (tmp_path / "run-01").exists()


def test_run_without_the_field_reads_as_strict(nano_run):
    """Historical runs (examples/nano-todo) have no autonomy_level: x1, schema-valid."""
    run_dir, _state, _event = nano_run
    state = load_state(run_dir)
    del state["autonomy_level"]
    save_state(run_dir, state)  # optional in the schema: must still validate
    reloaded = load_state(run_dir)
    assert autonomy_multiplier(reloaded) == 1
    assert effective_max_attempts(reloaded, 3) == 3


def test_gate_attempt_limit_uses_the_multiplier(tmp_path, monkeypatch):
    """s00_intake declares max_attempts=3 (veto cap 3): balanced escalates on the 6th reject."""
    monkeypatch.setenv("FACTORY_APPROVAL_KEY", "a" * 32)
    run_dir, state, _ = init_run("run-01", "nano", root=tmp_path, autonomy_level="balanced")
    state["stage_status"]["s00_intake"] = "review"
    save_state(run_dir, state)
    for attempt in range(5):
        token = make_approval_token(
            key=b"a" * 32, run_id="run-01", subject="gate_s00",
            approver="human:auditor", action="reject",
        )
        gate_reject(
            "run-01", gate_id="gate_s00", approver="human:auditor",
            evidence=[f"rejected {attempt}"], root=run_dir.parent, approval_token=token,
        )
        state = load_state(run_dir)
        assert state["stage_status"]["s00_intake"] == "in_progress", attempt
    token = make_approval_token(
        key=b"a" * 32, run_id="run-01", subject="gate_s00",
        approver="human:auditor", action="reject",
    )
    gate_reject(
        "run-01", gate_id="gate_s00", approver="human:auditor",
        evidence=["rejected last"], root=run_dir.parent, approval_token=token,
    )
    state = load_state(run_dir)
    assert state["stage_status"]["s00_intake"] == "escalated"
    assert state["gate_status"]["gate_s00"]["attempts"] == 6


def test_blocked_work_order_quotes_the_effective_limit_and_stays_blocked(tmp_path):
    run_dir, _state, _ = init_run("run-01", "nano", root=tmp_path, autonomy_level="balanced")
    state = load_state(run_dir)
    state["stage_status"]["s00_intake"] = "blocked"
    state["gate_status"]["gate_s00"]["attempts"] = 6
    save_state(run_dir, state)

    order = next_action("run-01", root=run_dir.parent)
    assert order["action"] == "blocked"  # the level never auto-recovers
    recovery = order["recovery"]
    assert recovery["autonomy_level"] == "balanced"
    assert recovery["max_attempts"] == 6  # stage base 3 (veto cap 3) x2
    assert recovery["current_attempt"] == 6
    assert recovery["human_action_required"] is True


def test_cli_init_accepts_autonomy_level(tmp_path, capsys):
    args = build_parser().parse_args([
        "init", "--run-id", "cli-run", "--mode", "nano",
        "--autonomy-level", "balanced", "--runs-root", str(tmp_path),
    ])
    assert args.autonomy_level == "balanced"
    assert cmd_init(args) == 0
    assert load_state(tmp_path / "cli-run")["autonomy_level"] == "balanced"

    default = build_parser().parse_args(["init", "--run-id", "x"])
    assert default.autonomy_level == "strict"
    with pytest.raises(SystemExit):
        build_parser().parse_args(["init", "--run-id", "x", "--autonomy-level", "yolo"])


def test_budget_command_reports_the_level(tmp_path, capsys):
    run_dir, _state, _ = init_run("run-01", "nano", root=tmp_path, autonomy_level="balanced")
    args = argparse.Namespace(run_id="run-01", runs_root=str(run_dir.parent))
    assert cmd_budget(args) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["autonomy_level"] == "balanced"
    assert payload["autonomy_multiplier"] == 2


def test_reliability_pretty_flag_matches_plain_output(nano_run, capsys):
    run_dir, _state, _ = nano_run
    plain = build_parser().parse_args([
        "reliability", "check", "--run-id", "run-01", "--runs-root", str(run_dir.parent),
    ])
    pretty = build_parser().parse_args([
        "reliability", "check", "--run-id", "run-01",
        "--runs-root", str(run_dir.parent), "--pretty",
    ])
    assert pretty.pretty is True
    assert cmd_reliability(plain) == 0
    plain_out = capsys.readouterr().out
    assert cmd_reliability(pretty) == 0
    pretty_out = capsys.readouterr().out
    # indent=2 either way; the flag is explicitness. Compare parsed payloads:
    # each call stamps its own timestamp, and line endings differ per OS.
    plain_payload = json.loads(plain_out)
    pretty_payload = json.loads(pretty_out)
    plain_payload.pop("timestamp", None)
    pretty_payload.pop("timestamp", None)
    assert pretty_payload == plain_payload
    assert pretty_payload["overall_status"] == "PASS"
    assert '\n  "run_id"' in pretty_out
