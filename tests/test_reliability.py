"""Reliability check, work-order budget/recovery blocks, acceptance status."""
from __future__ import annotations

import json
from pathlib import Path

from factory.artifacts import acceptance_status
from factory.engine import next_action
from factory.quarantine import verify_lock
from factory.reliability import budget_block, reliability_check
from factory.runtime.usage import UsageLedger
from factory.state import load_state, save_state

ROOT = Path(__file__).resolve().parent.parent


def _check(result: dict, name: str) -> dict:
    return next(c for c in result["checks"] if c["name"] == name)


def _inject_review_task(run_dir: Path, *, with_deliverable: bool, status: str = "review") -> None:
    state = load_state(run_dir)
    state["tasks"]["TASK-001"] = {
        "task_id": "TASK-001",
        "stage": "s4_build",
        "owner": "12-fullstack-developer",
        "reqs": ["REQ-001"],
        "allowed_files": [],
        "deps": [],
        "status": status,
        "attempts": 0,
        "artifacts": [],
        "lease": None,
    }
    save_state(run_dir, state)
    if with_deliverable:
        target = run_dir / "tasks" / "TASK-001" / "deliverable.md"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("# Deliverable\n\nПроверка: `pytest -q`, exit_code: 0\n", encoding="utf-8")


def test_reliability_check_fresh_run_is_pass_with_warnings(nano_run):
    run_dir, _state, _event = nano_run
    result = reliability_check("run-01", root=run_dir.parent)
    assert result["overall_status"] == "PASS"
    assert _check(result, "hash_chain")["status"] == "PASS"
    assert _check(result, "state_anchor")["status"] == "PASS"
    # Nothing submitted yet: pending artifacts and unknown spend are WARN, not FAIL.
    assert _check(result, "artifacts_present")["status"] == "WARN"
    assert _check(result, "budget_ok")["status"] == "WARN"
    assert "budget_ok" in result["next_recommended_action"] or "continue" in result[
        "next_recommended_action"
    ]


def test_reliability_check_detects_broken_state_anchor(nano_run):
    run_dir, _state, _event = nano_run
    state_path = run_dir / "state.json"
    state = json.loads(state_path.read_text(encoding="utf-8"))
    state["last_event_hash"] = "0" * 64
    state_path.write_text(json.dumps(state), encoding="utf-8")

    result = reliability_check("run-01", root=run_dir.parent)
    assert _check(result, "hash_chain")["status"] == "FAIL"
    assert _check(result, "state_anchor")["status"] == "FAIL"
    assert result["overall_status"] == "FAIL"
    assert "escalate" in result["next_recommended_action"]


def test_reliability_check_deliverable_gates_review_tasks(nano_run):
    run_dir, _state, _event = nano_run
    _inject_review_task(run_dir, with_deliverable=False)
    result = reliability_check("run-01", root=run_dir.parent)
    assert _check(result, "deliverable_complete")["status"] == "FAIL"
    assert result["overall_status"] == "NEEDS_RECOVERY"

    _inject_review_task(run_dir, with_deliverable=True)
    result = reliability_check("run-01", root=run_dir.parent)
    assert _check(result, "deliverable_complete")["status"] == "PASS"


def test_budget_block_unknown_without_ledger_and_low_when_spent(nano_run):
    run_dir, _state, _event = nano_run
    block = budget_block("run-01", root=run_dir.parent)
    assert block["remaining_pct"] is None
    assert block["tokens_spent"] is None
    assert block["alert"] is None

    ledger = UsageLedger(run_dir / "runtime" / "usage.jsonl")
    ledger.append({"tokens_total": 7_000_000, "usd": 5.9, "seconds": 60.0, "stage": "s4_build"})
    block = budget_block("run-01", root=run_dir.parent)
    assert block["tokens_spent"] == 7_000_000
    assert block["usd_cap"] == 6
    assert block["remaining_pct"] is not None and block["remaining_pct"] < 15
    assert block["alert"] == "budget_low"


def test_work_order_carries_budget_and_reliability_blocks(nano_run):
    run_dir, _state, _event = nano_run
    order = next_action("run-01", root=run_dir.parent)
    assert order["budget"]["remaining_pct"] is None
    assert "hash_chain" in order["reliability"]["recommended_checks"]
    assert order["reliability"]["customer_criteria_ref"] == "artifacts/acceptance.md"
    assert "recovery" not in order


def test_blocked_work_order_adds_recovery_hints_but_stays_blocked(nano_run):
    run_dir, _state, _event = nano_run
    state = load_state(run_dir)
    state["stage_status"]["s00_intake"] = "blocked"
    state["gate_status"]["gate_s00"]["attempts"] = 2
    save_state(run_dir, state)

    order = next_action("run-01", root=run_dir.parent)
    assert order["action"] == "blocked"  # never rewritten to an auto-recover
    recovery = order["recovery"]
    assert recovery["current_attempt"] == 2
    assert recovery["max_attempts"] >= 2
    assert recovery["human_action_required"] is True
    assert "regenerate_artifact" in recovery["allowed_actions"]


def _write_acceptance(run_dir: Path, rows: str) -> None:
    artifacts = run_dir / "artifacts"
    artifacts.mkdir(parents=True, exist_ok=True)
    (artifacts / "spec.md").write_text("# Spec\nREQ-001 REQ-002\n", encoding="utf-8")
    (artifacts / "acceptance.md").write_text(
        "# Acceptance\n\n## 1. Матрица приёмки\n"
        "| REQ | Критерий | Доказательство | Статус |\n"
        "| :--- | :--- | :--- | :--- |\n" + rows,
        encoding="utf-8",
    )


def test_acceptance_status_derives_blockers(tmp_path):
    _write_acceptance(
        tmp_path,
        "| `REQ-001` | add | `test_add` | `PENDING` |\n| `REQ-002` | list | `test_list` | `PASS` |\n",
    )
    status = acceptance_status(tmp_path, "run-x")
    by_id = {c["id"]: c for c in status["criteria"]}
    assert by_id["REQ-001"]["status"] == "NOT_MET"
    assert by_id["REQ-002"]["status"] == "MET"
    assert by_id["REQ-002"]["evidence"] == "test_list"
    assert status["all_met"] is False
    assert any("REQ-001" in b for b in status["remaining_blockers"])


def test_acceptance_status_missing_file_and_fixture():
    assert acceptance_status(ROOT / "examples" / "nano-todo", "nano-todo")["all_met"] is True
    missing = acceptance_status(ROOT / "examples", "nano-todo")
    assert missing["all_met"] is False
    assert missing["remaining_blockers"] == ["acceptance.md is missing"]


def test_shipped_reliability_skill_is_locked_and_intact():
    lock_path = ROOT / "skills-lock.json"
    data = json.loads(lock_path.read_text(encoding="utf-8"))
    names = [item["name"] for item in data["skills"]]
    assert "reliability-autonomy" in names
    assert verify_lock(lock_path, ROOT) == []
    skill_dir = ROOT / "skills" / "verified" / "reliability-autonomy"
    assert (skill_dir / "SKILL.md").is_file()
    for schema in (skill_dir / "schemas").glob("*.json"):
        json.loads(schema.read_text(encoding="utf-8"))


def test_reliability_check_complete_fixture_run(monkeypatch):
    # The reference run is its own project root (root artifacts such as
    # skills-lock.json live in it); without FACTORY_ROOT they resolve to the
    # repository copy and artifact_integrity reports a false tamper.
    monkeypatch.setenv("FACTORY_ROOT", str(ROOT / "examples" / "nano-todo"))
    result = reliability_check("nano-todo", root=ROOT / "examples")
    assert result["stage"] == "complete"
    assert result["overall_status"] == "PASS"
    assert "complete" in _check(result, "artifacts_present")["details"]


def test_reliability_check_schema_failure_needs_recovery(nano_run):
    run_dir, _state, _event = nano_run
    brief = run_dir / "artifacts" / "interview-brief.md"
    brief.parent.mkdir(parents=True, exist_ok=True)
    brief.write_text("# Brief\n", encoding="utf-8")
    result = reliability_check("run-01", root=run_dir.parent)
    assert _check(result, "schema_valid")["status"] == "FAIL"
    assert result["overall_status"] == "NEEDS_RECOVERY"


def test_reliability_check_in_progress_task_warns(nano_run):
    run_dir, _state, _event = nano_run
    _inject_review_task(run_dir, with_deliverable=False, status="in_progress")
    result = reliability_check("run-01", root=run_dir.parent)
    assert _check(result, "deliverable_complete")["status"] == "WARN"


def test_reliability_check_s4_stage_branches(nano_run):
    from factory.config import load_pipeline

    run_dir, _state, _event = nano_run
    pipeline = load_pipeline()
    order = {s["id"]: s["order"] for s in pipeline["stages"]}
    state = load_state(run_dir)
    for stage in pipeline["stages"]:
        if stage["order"] < order["s4_build"]:
            state["stage_status"][stage["id"]] = "accepted"
            state["gate_status"][stage["gate"]["id"]]["status"] = "approved"
    state["stage_status"]["s4_build"] = "in_progress"
    state["current_stage"] = "s4_build"
    save_state(run_dir, state)
    _inject_review_task(run_dir, with_deliverable=True)

    result = reliability_check("run-01", root=run_dir.parent)
    assert result["stage"] == "s4_build"
    # product sources are not written yet: pending is WARN, not FAIL.
    assert _check(result, "artifacts_present")["status"] == "WARN"
    assert _check(result, "deliverable_complete")["status"] == "PASS"


def test_reliability_check_unreadable_journal_fails_anchor(nano_run):
    run_dir, _state, _event = nano_run
    with (run_dir / "blackbox.jsonl").open("a", encoding="utf-8") as fh:
        fh.write("not json\n")
    result = reliability_check("run-01", root=run_dir.parent)
    assert _check(result, "state_anchor")["status"] == "FAIL"
    assert "unreadable" in _check(result, "state_anchor")["details"]
    assert result["overall_status"] == "FAIL"


def test_budget_check_failure_degrades_to_warn(nano_run, monkeypatch):
    import factory.reliability as reliability

    def boom(*args, **kwargs):
        raise RuntimeError("ledger gone")

    monkeypatch.setattr(reliability, "budget_block", boom)
    run_dir, _state, _event = nano_run
    result = reliability_check("run-01", root=run_dir.parent)
    assert _check(result, "budget_ok")["status"] == "WARN"

    order = next_action("run-01", root=run_dir.parent)
    assert order["budget"]["alert"] == "budget_unknown"
    assert order["budget"]["remaining_pct"] is None


def test_cli_reliability_acceptance_and_budget_spend(nano_run, capsys):
    from factory.cli import main

    run_dir, _state, _event = nano_run
    root = str(run_dir.parent)

    assert main(["reliability", "check", "--run-id", "run-01", "--runs-root", root]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["overall_status"] == "PASS"

    assert main(["acceptance", "status", "--run-id", "run-01", "--runs-root", root]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["all_met"] is False
    assert data["remaining_blockers"] == ["acceptance.md is missing"]

    assert main(["budget", "--run-id", "run-01", "--runs-root", root]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["spend"]["remaining_pct"] is None
    assert data["spend"]["tokens_cap"] == 7_800_000


def test_skill_dir_hash_ignores_crlf_checkout(tmp_path):
    from factory.quarantine import hash_skill_dir

    lf_dir = tmp_path / "lf"
    crlf_dir = tmp_path / "crlf"
    for directory, payload in ((lf_dir, b"# Skill\nline\n"), (crlf_dir, b"# Skill\r\nline\r\n")):
        directory.mkdir()
        (directory / "SKILL.md").write_bytes(payload)
    assert hash_skill_dir(lf_dir) == hash_skill_dir(crlf_dir)


def test_skill_dir_hash_orders_files_by_posix_path(tmp_path):
    """Windows Path sorting is case-insensitive; the digest order must not be."""
    import hashlib

    from factory.quarantine import hash_skill_dir

    skill = tmp_path / "skill"
    (skill / "examples").mkdir(parents=True)
    (skill / "SKILL.md").write_bytes(b"root\n")
    (skill / "examples" / "a.json").write_bytes(b"{}\n")
    digest = hashlib.sha256()
    for rel, payload in (("SKILL.md", b"root\n"), ("examples/a.json", b"{}\n")):
        digest.update(rel.encode("utf-8"))
        digest.update(b"\0")
        digest.update(payload)
        digest.update(b"\0")
    assert hash_skill_dir(skill) == digest.hexdigest()


def test_acceptance_status_open_critical_defect_blocks(tmp_path):
    _write_acceptance(
        tmp_path,
        "| `REQ-001` | add | `test_add` | `PASS` |\n| `REQ-002` | list | `test_list` | `PASS` |\n",
    )
    path = tmp_path / "artifacts" / "acceptance.md"
    path.write_text(
        path.read_text(encoding="utf-8")
        + "\n## 2. Дефекты\n| ID | Severity | Описание | Статус |\n"
        "| :--- | :--- | :--- | :--- |\n| `BUG-001` | `Critical` | crash | `Open` |\n",
        encoding="utf-8",
    )
    status = acceptance_status(tmp_path, "run-x")
    assert status["all_met"] is False
    assert any("BUG-001" in b and "critical" in b.lower() for b in status["remaining_blockers"])
