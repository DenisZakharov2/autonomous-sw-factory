"""Regression tests for Wave 2/3 Batch 2 findings (ENG-2-01..ENG-2-10)."""
from __future__ import annotations

import copy
import json
import shutil
from pathlib import Path

import pytest
from conftest import (
    verification_report_text,
    write_stage_verification,
    write_task_verification,
)

from factory.artifacts import collect_artifact_entries
from factory.config import load_artifacts, load_pipeline, load_run_artifacts
from factory.engine import (
    artifact_rerecord,
    gate_approve,
    gate_reject,
    import_plan,
    init_run,
    make_approval_token,
    record_verification,
    stage_reset,
    submit_work,
    task_accept,
    task_claim,
    task_reject,
    task_reset,
    task_submit,
    veto,
)
from factory.engine import gates as gates_mod
from factory.engine.gates import _is_jti_spent, _verify_approval_token
from factory.engine.submit import _validate_rerecord_target
from factory.engine.work_order import _check_stage_artifact_owners, _stage_work_order
from factory.errors import ConfigError, RunError, VerificationError
from factory.journal import read_events, verify_chain
from factory.state import (
    _resolve_under,
    find_stage,
    load_state,
    save_state,
    submit_task,
    validate_artifact_paths,
)
from factory.verify import verify_run

# =============================================================================
# ENG-2-03 — run-level artifact_paths allowlist, collisions, unified validation
# =============================================================================


def test_load_artifacts_rejects_run_level_non_product_remap() -> None:
    with pytest.raises(ConfigError):
        load_artifacts(artifact_paths={"verification": "product/src/verification.md"})
    with pytest.raises(ConfigError):
        load_artifacts(artifact_paths={"skills_lock": "product/src/skills-lock.json"})


def test_load_run_artifacts_rejects_state_with_non_product_remap(tmp_path: Path) -> None:
    (tmp_path / "state.json").write_text(
        json.dumps(
            {
                "mode": "standard",
                "artifact_paths": {"verification": "product/src/v.md"},
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ConfigError):
        load_run_artifacts(tmp_path)


def test_load_artifacts_detects_collision_with_trailing_slash() -> None:
    with pytest.raises(ConfigError, match="collision"):
        load_artifacts(artifact_paths={"product_readme": "product/src"})


def test_validate_artifact_paths_uses_shared_rules() -> None:
    with pytest.raises(RunError):
        validate_artifact_paths({"product_src": None})
    with pytest.raises(RunError):
        validate_artifact_paths({"product_src": "product/\x00src"})
    with pytest.raises(RunError):
        validate_artifact_paths({"product_src": "product/{x}"})
    with pytest.raises(RunError):
        validate_artifact_paths({"product_readme": "product/src"})
    assert validate_artifact_paths({"product_src": "product/./src/"}) == {
        "product_src": "product/src"
    }


def test_load_artifacts_validates_before_cache_lookup() -> None:
    load_artifacts(artifact_paths={"product_src": "None"})
    with pytest.raises(ConfigError):
        load_artifacts(artifact_paths={"product_src": None})


# =============================================================================
# ENG-2-05 — load_state rejects a symlinked state.json
# =============================================================================


def test_load_state_rejects_symlink(tmp_path: Path) -> None:
    run, _state, _event = init_run("run-01", "nano", root=tmp_path)
    other = tmp_path / "other-state.json"
    other.write_text((run / "state.json").read_text(encoding="utf-8"), encoding="utf-8")
    (run / "state.json").unlink()
    try:
        (run / "state.json").symlink_to(other)
    except OSError:
        pytest.skip("symlinks unavailable")
    with pytest.raises(RunError, match="symlink"):
        load_state(run)


# =============================================================================
# ENG-2-07 — canonical submit_task paths and _resolve_under ordering
# =============================================================================


def _state_with_task(run: Path, allowed_files: list[str]) -> dict:
    state = load_state(run)
    state["tasks"]["TASK-001"] = {
        "task_id": "TASK-001",
        "stage": "s4_build",
        "owner": "12-fullstack-developer",
        "reqs": ["REQ-001"],
        "deps": [],
        "allowed_files": allowed_files,
        "status": "in_progress",
        "attempts": 0,
        "artifacts": [],
        "lease": "12-fullstack-developer",
    }
    save_state(run, state)
    return load_state(run)


def test_submit_task_saves_canonical_relative_paths(tmp_path: Path) -> None:
    run, _state, _event = init_run("run-01", "nano", root=tmp_path)
    state = _state_with_task(run, ["product/src/"])
    (run / "product" / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")
    task = submit_task(
        state,
        "TASK-001",
        "12-fullstack-developer",
        ["./product/src/app.py", str(run / "product" / "src" / "app.py")],
        run_dir=run,
    )
    assert task["artifacts"] == ["product/src/app.py"]


def test_submit_task_keeps_trailing_slash_for_directories(tmp_path: Path) -> None:
    run, _state, _event = init_run("run-01", "nano", root=tmp_path)
    state = _state_with_task(run, ["product/src/"])
    task = submit_task(
        state,
        "TASK-001",
        "12-fullstack-developer",
        ["./product/src/"],
        run_dir=run,
    )
    assert task["artifacts"] == ["product/src/"]


def test_resolve_under_rejects_dotdot_run_root_and_nul(tmp_path: Path) -> None:
    run, _state, _event = init_run("run-01", "nano", root=tmp_path)
    with pytest.raises(RunError):
        _resolve_under(run, "product/link/../src/app.py")
    with pytest.raises(RunError):
        _resolve_under(run, ".")
    with pytest.raises(RunError):
        _resolve_under(run, str(run))
    with pytest.raises(RunError):
        _resolve_under(run, "product/src/a\x00b")


# =============================================================================
# Shared fixtures/helpers for Wave 3 findings
# =============================================================================

VERIFIER = "02-independent-verifier"
ROLE = "12-fullstack-developer"
PLAN_HEADER = (
    "# Plan\n## 1. Задачи\n"
    "| `task_id` | Роль | `REQ` | `depends_on` | `Allowed Files` | Проверка |\n"
    "| :--- | :--- | :--- | :--- | :--- | :--- |\n"
)
PLAN_FOOTER = "## 2. Покрытие REQ\n`REQ-001`\n"
DELIVERABLE = (
    "## 1. Что сделано\n\nСделано.\n## 2. REQ\n\nREQ-001.\n"
    "## 3. Проверка\n\npytest.\n## 4. Diff\n\nНовый файл.\n"
)


def _row(
    task_id: str = "TASK-001",
    *,
    owner: str = ROLE,
    files: str = "product/src/todo.py",
    deps: str = "-",
    req: str = "REQ-001",
) -> str:
    return f"| `{task_id}` | `{owner}` | `{req}` | `{deps}` | `{files}` | `true` |\n"


def _plan(*rows: str) -> str:
    return PLAN_HEADER + "".join(rows) + PLAN_FOOTER


def _write(run: Path, relative: str, text: str) -> Path:
    path = run / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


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


def _task_run(
    tmp_path: Path,
    *,
    plan: str | None = None,
    mode: str = "nano",
    owner: str = ROLE,
    task_id: str = "TASK-001",
    files: tuple[str, ...] = ("product/src/todo.py",),
    artifact_paths: dict[str, str] | None = None,
    with_deliverable: bool = True,
    accept: bool = True,
    close_stage: bool = False,
) -> Path:
    kwargs = {"artifact_paths": artifact_paths} if artifact_paths else {}
    run, _state, _event = init_run("run-01", mode, root=tmp_path, **kwargs)
    _advance_to(run, "s4_build")
    _write(
        run,
        "artifacts/plan.md",
        plan or _plan(_row(task_id, owner=owner, files=", ".join(files))),
    )
    import_plan(run.name, root=tmp_path)
    for item in files:
        _write(run, item, "TASKS = []\n")
    _write(run, "product/tests/test_todo.py", "def test_ok():\n    assert True\n")
    if with_deliverable:
        _write(run, f"tasks/{task_id}/deliverable.md", DELIVERABLE)
    task_claim(run.name, task_id, owner, root=tmp_path)
    artifacts = list(files)
    if with_deliverable:
        artifacts.append(f"tasks/{task_id}/deliverable.md")
    task_submit(run.name, task_id, owner, artifacts, root=tmp_path)
    if accept:
        write_task_verification(run, task_id)
        task_accept(run.name, task_id, root=tmp_path)
    if close_stage:
        write_stage_verification(run, "s4_build")
        submit_work(
            run.name,
            stage_id="s4_build",
            role=VERIFIER,
            artifacts=["artifacts/verification/s4_build/verification.md"],
            root=tmp_path,
        )
        gate_approve(
            run.name,
            gate_id="gate_s4",
            approver=VERIFIER,
            evidence=["build ok"],
            root=tmp_path,
        )
    return run


# =============================================================================
# ENG-2-01 — stale report after a reset/veto/reject must not be fresh
# =============================================================================


@pytest.mark.parametrize("reset_kind", ["reject", "veto", "stage_reset"])
def test_task_accept_rejects_a_report_from_before_a_reset(
    tmp_path: Path, monkeypatch, reset_kind: str
) -> None:
    run = _task_run(tmp_path, accept=True)
    monkeypatch.setenv("FACTORY_APPROVAL_KEY", "a" * 32)
    monkeypatch.setenv("FACTORY_CHECKPOINT_DIR", str(tmp_path / "ckpt"))
    if reset_kind == "reject":
        gate_reject(
            run.name, gate_id="gate_s4", approver=VERIFIER,
            evidence=["rework"], root=tmp_path,
        )
    elif reset_kind == "veto":
        veto(
            run.name, stage_id="s4_build", role=VERIFIER,
            code="VETO-001", evidence=["rework"], root=tmp_path,
        )
    else:
        state = load_state(run)
        state["tasks"]["TASK-001"]["status"] = "review"
        save_state(run, state)
        token = make_approval_token(
            key=b"a" * 32, run_id=run.name, subject="s4_build",
            approver="human:alice", action="reset",
        )
        stage_reset(
            run.name, stage_id="s4_build", approver="human:alice",
            reason="reset", root=tmp_path, approval_token=token,
        )
    assert load_state(run)["tasks"]["TASK-001"]["status"] == "pending"

    _write(run, "product/src/todo.py", "TASKS = [1]\n")
    task_claim(run.name, "TASK-001", ROLE, root=tmp_path)
    task_submit(
        run.name,
        "TASK-001",
        ROLE,
        ["product/src/todo.py", "tasks/TASK-001/deliverable.md"],
        root=tmp_path,
    )
    with pytest.raises(VerificationError, match="predates"):
        task_accept(run.name, "TASK-001", root=tmp_path)
    assert load_state(run)["tasks"]["TASK-001"]["status"] == "review"

    write_task_verification(run, "TASK-001", reason="checked the new bytes")
    task_accept(run.name, "TASK-001", root=tmp_path)
    assert load_state(run)["tasks"]["TASK-001"]["status"] == "accepted"


def test_stage_gate_rejects_the_old_report_after_a_later_stage_rework(
    tmp_path: Path,
) -> None:
    run = _task_run(tmp_path, accept=True, close_stage=True)
    state = load_state(run)
    state["stage_status"]["s5_acceptance"] = "review"
    save_state(run, state)
    gate_reject(
        run.name, gate_id="gate_s5", approver=VERIFIER,
        evidence=["acceptance rejected"], root=tmp_path,
    )

    _write(run, "product/src/todo.py", "TASKS = []\n# changed after rework\n")
    task_claim(run.name, "TASK-001", ROLE, root=tmp_path)
    task_submit(
        run.name,
        "TASK-001",
        ROLE,
        ["product/src/todo.py", "tasks/TASK-001/deliverable.md"],
        root=tmp_path,
    )
    write_task_verification(run, "TASK-001", reason="reviewed the new code")
    task_accept(run.name, "TASK-001", root=tmp_path)

    submit_work(
        run.name,
        stage_id="s4_build",
        role=VERIFIER,
        artifacts=["artifacts/verification/s4_build/verification.md"],
        root=tmp_path,
    )
    with pytest.raises(VerificationError, match="predates"):
        gate_approve(
            run.name, gate_id="gate_s4", approver=VERIFIER,
            evidence=["build ok"], root=tmp_path,
        )


# =============================================================================
# ENG-2-02 — plan merge validation before journaling/spending the JTI
# =============================================================================


def _patch_gate_approvers(monkeypatch, gate_id: str, approvers: list[str]) -> None:
    patched = copy.deepcopy(load_pipeline())
    for stage in patched["stages"]:
        if stage["gate"]["id"] == gate_id:
            stage["gate"]["approvers"] = approvers
            stage["gate"].pop("approver", None)
    monkeypatch.setattr(gates_mod, "load_pipeline", lambda: copy.deepcopy(patched))


def test_gate_approve_validates_plan_merge_before_recording_or_spending(
    tmp_path: Path, monkeypatch
) -> None:
    run, _state, _event = init_run("run-01", "nano", root=tmp_path)
    _advance_to(run, "s3_plan")
    _write(
        run,
        "artifacts/spec.md",
        "## 1. Требования\n\nREQ-001 хранить задачи.\n## 2. Приёмка\n\nA-1.\n",
    )
    _write(run, "artifacts/plan.md", _plan(_row("TASK-NEW", files="product/src/a.py")))
    _write(
        run, "artifacts/technical-debt.md",
        "## 1. Долг\n\nНет.\n## 2. План\n\nНет.\n",
    )
    state = load_state(run)
    state["tasks"]["TASK-OLD"] = {
        "task_id": "TASK-OLD",
        "stage": "s4_build",
        "owner": ROLE,
        "reqs": ["REQ-001"],
        "deps": [],
        "allowed_files": ["product/src/a.py"],
        "status": "accepted",
        "attempts": 0,
        "artifacts": ["product/src/a.py"],
        "lease": None,
    }
    save_state(run, state)
    write_stage_verification(run, "s3_plan")
    submit_work(
        run.name,
        stage_id="s3_plan",
        role="01-smart-interviewer",
        artifacts=["artifacts/plan.md", "artifacts/technical-debt.md"],
        root=tmp_path,
    )
    submit_work(
        run.name,
        stage_id="s3_plan",
        role=VERIFIER,
        artifacts=["artifacts/verification/s3_plan/verification.md"],
        root=tmp_path,
    )
    record_verification(
        run.name, stage_id="s3_plan", evidence=["plan check"], root=tmp_path
    )
    _patch_gate_approvers(monkeypatch, "gate_s3", ["human"])
    monkeypatch.setenv("FACTORY_APPROVAL_KEY", "a" * 32)
    monkeypatch.setenv("FACTORY_CHECKPOINT_DIR", str(tmp_path / "ckpt"))
    token = make_approval_token(
        key=b"a" * 32, run_id=run.name, subject="gate_s3",
        approver="human:alice", action="approve",
    )
    with pytest.raises(RunError, match="same files"):
        gate_approve(
            run.name, gate_id="gate_s3", approver="human:alice",
            evidence=["plan ok"], root=tmp_path, approval_token=token,
        )
    assert not any(
        event.get("event_type") == "GATE_DECISION"
        for event in read_events(run / "blackbox.jsonl")
    )
    assert not _is_jti_spent(token.split(".")[1])
    assert verify_chain(run / "blackbox.jsonl", run / "state.json") == []


def test_import_plan_rejects_redefining_a_non_pending_task(
    tmp_path: Path,
) -> None:
    run, _state, _event = init_run("run-01", "nano", root=tmp_path)
    _advance_to(run, "s4_build")
    state = load_state(run)
    state["tasks"]["TASK-001"] = {
        "task_id": "TASK-001",
        "stage": "s4_build",
        "owner": ROLE,
        "reqs": ["REQ-001"],
        "deps": [],
        "allowed_files": ["product/src/a.py"],
        "status": "accepted",
        "attempts": 0,
        "artifacts": ["product/src/a.py"],
        "lease": None,
    }
    save_state(run, state)
    _write(
        run,
        "artifacts/plan.md",
        _plan(
            _row("TASK-001", files="product/src/b.py"),
            _row("TASK-002", files="product/src/a.py"),
        ),
    )
    with pytest.raises(RunError, match="same files"):
        import_plan(run.name, root=tmp_path)
    assert "TASK-002" not in load_state(run)["tasks"]


# =============================================================================
# ENG-2-04 — task mutations invalidate a partially approved review gate
# =============================================================================


def _start_partial_gate_s4(run: Path, monkeypatch) -> None:
    state = load_state(run)
    gate = state["gate_status"]["gate_s4"]
    gate["approvers"] = [VERIFIER, "human"]
    gate["required_approvals"] = 2
    save_state(run, state)
    _patch_gate_approvers(monkeypatch, "gate_s4", [VERIFIER, "human"])
    write_stage_verification(run, "s4_build")
    submit_work(
        run.name,
        stage_id="s4_build",
        role=VERIFIER,
        artifacts=["artifacts/verification/s4_build/verification.md"],
        root=run.parent,
    )
    event = gate_approve(
        run.name, gate_id="gate_s4", approver=VERIFIER,
        evidence=["verified"], root=run.parent,
    )
    assert event["verdict"]["status"] == "PARTIAL"
    assert load_state(run)["gate_status"]["gate_s4"]["approvals"]


def _add_task_in_state(run: Path, task_id: str, status: str, path: str) -> None:
    state = load_state(run)
    state["tasks"][task_id] = {
        "task_id": task_id,
        "stage": "s4_build",
        "owner": ROLE,
        "reqs": ["REQ-001"],
        "deps": [],
        "allowed_files": [path],
        "status": status,
        "attempts": 0,
        "artifacts": [],
        "lease": None,
    }
    save_state(run, state)


def test_import_plan_invalidates_the_review_gate_and_allows_reapproval(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("FACTORY_APPROVAL_KEY", "a" * 32)
    monkeypatch.setenv("FACTORY_CHECKPOINT_DIR", str(tmp_path / "ckpt"))
    run = _task_run(tmp_path, accept=True)
    _start_partial_gate_s4(run, monkeypatch)

    _write(
        run,
        "artifacts/plan.md",
        _plan(
            _row("TASK-001", files="product/src/todo.py"),
            _row("TASK-002", files="product/src/other.py"),
        ),
    )
    import_plan(run.name, root=tmp_path)
    state = load_state(run)
    assert state["gate_status"]["gate_s4"]["approvals"] == []
    assert state["stage_status"]["s4_build"] == "in_progress"

    _write(run, "product/src/other.py", "TASKS = []\n")
    _write(run, "tasks/TASK-002/deliverable.md", DELIVERABLE)
    task_claim(run.name, "TASK-002", ROLE, root=tmp_path)
    task_submit(
        run.name,
        "TASK-002",
        ROLE,
        ["product/src/other.py", "tasks/TASK-002/deliverable.md"],
        root=tmp_path,
    )
    write_task_verification(run, "TASK-002")
    task_accept(run.name, "TASK-002", root=tmp_path)

    write_stage_verification(run, "s4_build", reason="re-verified after TASK-002")
    submit_work(
        run.name,
        stage_id="s4_build",
        role=VERIFIER,
        artifacts=["artifacts/verification/s4_build/verification.md"],
        root=tmp_path,
    )
    partial = gate_approve(
        run.name, gate_id="gate_s4", approver=VERIFIER,
        evidence=["verified again"], root=tmp_path,
    )
    assert partial["verdict"]["status"] == "PARTIAL"

    token = make_approval_token(
        key=b"a" * 32, run_id=run.name, subject="gate_s4",
        approver="human:alice", action="approve",
    )
    final = gate_approve(
        run.name, gate_id="gate_s4", approver="human:alice",
        evidence=["accepted"], root=tmp_path, approval_token=token,
    )
    assert final["verdict"]["status"] == "PASS"
    state = load_state(run)
    assert state["gate_status"]["gate_s4"]["status"] == "approved"
    assert state["stage_status"]["s4_build"] == "accepted"


def test_task_submit_invalidates_the_review_gate(tmp_path: Path, monkeypatch) -> None:
    run = _task_run(tmp_path, accept=True)
    _start_partial_gate_s4(run, monkeypatch)
    _add_task_in_state(run, "TASK-002", "in_progress", "product/src/other.py")
    _write(run, "product/src/other.py", "TASKS = []\n")
    task_submit(
        run.name, "TASK-002", ROLE, ["product/src/other.py"], root=tmp_path
    )
    state = load_state(run)
    assert state["gate_status"]["gate_s4"]["approvals"] == []
    assert state["stage_status"]["s4_build"] == "in_progress"


def test_submit_work_task_branch_invalidates_the_review_gate(
    tmp_path: Path, monkeypatch
) -> None:
    run = _task_run(tmp_path, accept=True)
    _start_partial_gate_s4(run, monkeypatch)
    _add_task_in_state(run, "TASK-002", "in_progress", "product/src/other.py")
    _write(run, "product/src/other.py", "TASKS = []\n")
    submit_work(
        run.name,
        stage_id="s4_build",
        role=ROLE,
        artifacts=["product/src/other.py"],
        task_id="TASK-002",
        root=tmp_path,
    )
    state = load_state(run)
    assert state["gate_status"]["gate_s4"]["approvals"] == []
    assert state["stage_status"]["s4_build"] == "in_progress"


def test_task_reject_invalidates_the_review_gate(tmp_path: Path, monkeypatch) -> None:
    run = _task_run(tmp_path, accept=True)
    _start_partial_gate_s4(run, monkeypatch)
    state = load_state(run)
    state["tasks"]["TASK-001"]["status"] = "review"
    save_state(run, state)
    task_reject(run.name, "TASK-001", "rework needed", root=tmp_path)
    state = load_state(run)
    assert state["gate_status"]["gate_s4"]["approvals"] == []
    assert state["stage_status"]["s4_build"] == "in_progress"


def test_task_reset_invalidates_the_review_gate(tmp_path: Path, monkeypatch) -> None:
    run = _task_run(tmp_path, accept=True)
    _start_partial_gate_s4(run, monkeypatch)
    monkeypatch.setenv("FACTORY_APPROVAL_KEY", "a" * 32)
    monkeypatch.setenv("FACTORY_CHECKPOINT_DIR", str(tmp_path / "ckpt"))
    state = load_state(run)
    state["tasks"]["TASK-001"]["status"] = "escalated"
    save_state(run, state)
    token = make_approval_token(
        key=b"a" * 32, run_id=run.name, subject="TASK-001",
        approver="human:alice", action="task-reset",
    )
    task_reset(
        run.name, task_id="TASK-001", approver="human:alice",
        reason="retry", root=tmp_path, approval_token=token,
    )
    state = load_state(run)
    assert state["gate_status"]["gate_s4"]["approvals"] == []
    assert state["stage_status"]["s4_build"] == "in_progress"


# =============================================================================
# ENG-2-06 — strict human approvers and token field validation
# =============================================================================


@pytest.mark.parametrize("approver", ["human:", "human:alice\nbob"])
def test_risk_and_reset_actions_require_a_valid_human_approver(approver: str) -> None:
    with pytest.raises(RunError, match="valid human approver"):
        stage_reset(
            "run-01", stage_id="s1_spec", approver=approver, reason="reset"
        )
    with pytest.raises(RunError, match="valid human approver"):
        task_reset(
            "run-01", task_id="TASK-001", approver=approver, reason="reset"
        )
    from factory.engine import accept_risk

    with pytest.raises(RunError, match="valid human approver"):
        accept_risk(
            "run-01", gate_id="gate_s1", approver=approver,
            risk="risk", mitigation="mitigation",
        )


@pytest.mark.parametrize(
    "field,value",
    [
        ("subject", "gate_s1\nforged"),
        ("subject", "gate_s1\x00"),
        ("approver", "human:alice\nbob"),
        ("approver", "human:alice\x00"),
    ],
)
def test_make_approval_token_rejects_control_characters(
    field: str, value: str
) -> None:
    kwargs = {
        "key": b"a" * 32,
        "run_id": "run-01",
        "subject": "gate_s1",
        "approver": "human:alice",
        "action": "approve",
    }
    kwargs[field] = value
    with pytest.raises(RunError, match="must not contain '\\|'"):
        make_approval_token(**kwargs)


def test_verify_approval_token_rejects_control_characters(monkeypatch) -> None:
    monkeypatch.setenv("FACTORY_APPROVAL_KEY", "a" * 32)
    token = make_approval_token(
        key=b"a" * 32, run_id="run-01", subject="gate_s1",
        approver="human:alice", action="approve",
    )
    with pytest.raises(RunError, match="must not contain '\\|'"):
        _verify_approval_token(
            "run-01", "gate_s1\nforged", "human:alice", token, "approve"
        )
    with pytest.raises(RunError, match="must not contain '\\|'"):
        _verify_approval_token(
            "run-01", "gate_s1", "human:alice\x00", token, "approve"
        )


# =============================================================================
# ENG-2-08 — rerecord guards, delegated directory hash, strict UTF-8
# =============================================================================


@pytest.fixture()
def example_run(tmp_path: Path, monkeypatch) -> Path:
    source = Path(__file__).resolve().parent.parent / "examples" / "nano-todo"
    target = tmp_path / "nano-todo"
    shutil.copytree(source, target)
    monkeypatch.setenv("FACTORY_ROOT", str(target))
    monkeypatch.setenv("FACTORY_APPROVAL_KEY", "r" * 32)
    monkeypatch.setenv("FACTORY_CHECKPOINT_DIR", str(tmp_path / "ckpt"))
    assert verify_run(target) == []
    return target


def test_rerecord_rejects_an_escalated_stage(example_run: Path) -> None:
    run = example_run
    state = load_state(run)
    state["stage_status"]["s1_spec"] = "escalated"
    save_state(run, state)
    _write(
        run, "artifacts/spec.md",
        (run / "artifacts" / "spec.md").read_text(encoding="utf-8")
        + "\n<!-- changed -->\n",
    )
    with pytest.raises(RunError, match="escalated"):
        artifact_rerecord(
            run.name, path="artifacts/spec.md", role="01-smart-interviewer",
            reason="typo", evidence=["e"], root=run.parent,
        )


def test_rerecord_rejects_a_blocked_task(example_run: Path) -> None:
    run = example_run
    state = load_state(run)
    state["tasks"]["TASK-001"]["status"] = "blocked"
    save_state(run, state)
    _write(
        run, "product/src/todo.py",
        (run / "product" / "src" / "todo.py").read_text(encoding="utf-8")
        + "\n# changed\n",
    )
    with pytest.raises(RunError, match="blocked"):
        artifact_rerecord(
            run.name, path="product/src/todo.py", role=ROLE,
            reason="comment", evidence=["e"], root=run.parent,
        )


def test_rerecord_updates_the_parent_directory_for_a_delegated_task_file(
    tmp_path: Path,
) -> None:
    run = _task_run(
        tmp_path,
        mode="enterprise",
        owner="10-frontend-developer",
        files=("product/src/ui.js",),
        plan=_plan(_row(owner="10-frontend-developer", files="product/src/ui.js")),
        close_stage=True,
    )
    _write(
        run, "product/src/ui.js",
        (run / "product" / "src" / "ui.js").read_text(encoding="utf-8")
        + "\n// changed\n",
    )
    event = artifact_rerecord(
        run.name, path="product/src/ui.js", role="10-frontend-developer",
        reason="comment only", evidence=["e"], root=tmp_path,
    )
    paths = {item["path"] for item in event["artifacts"]}
    assert "product/src/ui.js" in paths
    assert "product/src/" in paths
    assert verify_run(run, "s4_build") == []


def test_validate_rerecord_target_reads_api_contract_as_strict_utf8(
    tmp_path: Path,
) -> None:
    target = tmp_path / "api-contract.md"
    target.write_bytes(b"\xff\xfe broken")
    errors = _validate_rerecord_target(
        tmp_path, target, {"id": "api_contract"}, "s2_architecture", {}
    )
    assert any("cannot read api_contract" in error for error in errors), errors


def test_rerecord_refuses_broken_utf8_api_contract(example_run: Path) -> None:
    run = example_run
    (run / "artifacts" / "api-contract.md").write_bytes(b"\xff\xfe broken")
    with pytest.raises(VerificationError):
        artifact_rerecord(
            run.name, path="artifacts/api-contract.md", role=ROLE,
            reason="fix", evidence=["e"], root=run.parent,
        )


# =============================================================================
# ENG-2-09 — most specific artifact owner and declares_witness alignment
# =============================================================================


def test_stage_artifact_owners_allow_shared_product_roots(tmp_path: Path) -> None:
    run, _, _ = init_run(
        "run-01", "enterprise", root=tmp_path,
        artifact_paths={"product_src": "src", "product_tests": "src"},
    )
    state = load_state(run)
    pipeline = load_pipeline()
    registry = load_run_artifacts(run, state)
    stage = find_stage(pipeline, "s4_build")
    _write(run, "src/app.py", "x = 1\n")
    entries = collect_artifact_entries(run, ["src/app.py"])
    _check_stage_artifact_owners(
        run, stage, "12-fullstack-developer", entries, pipeline, state, registry
    )
    _check_stage_artifact_owners(
        run, stage, "15-qa-automation-engineer", entries, pipeline, state, registry
    )
    with pytest.raises(RunError, match="owned by"):
        _check_stage_artifact_owners(
            run, stage, "16-security-engineer", entries, pipeline, state, registry
        )


def test_stage_artifact_owners_pick_the_nested_test_root(tmp_path: Path) -> None:
    run, _, _ = init_run(
        "run-01", "enterprise", root=tmp_path,
        artifact_paths={"product_src": "src", "product_tests": "src/tests"},
    )
    state = load_state(run)
    pipeline = load_pipeline()
    registry = load_run_artifacts(run, state)
    stage = find_stage(pipeline, "s4_build")
    _write(run, "src/tests/test_x.py", "def test_x():\n    assert True\n")
    entries = collect_artifact_entries(run, ["src/tests/test_x.py"])
    _check_stage_artifact_owners(
        run, stage, "15-qa-automation-engineer", entries, pipeline, state, registry
    )
    with pytest.raises(RunError, match="owned by"):
        _check_stage_artifact_owners(
            run, stage, "12-fullstack-developer", entries, pipeline, state, registry
        )


def test_human_stage_with_verification_offers_the_verify_step(tmp_path: Path) -> None:
    run, _, _ = init_run("run-01", "nano", root=tmp_path)
    state = load_state(run)
    state["stage_status"]["s_test"] = "review"
    save_state(run, state)
    pipeline = load_pipeline()
    registry = load_run_artifacts(run, state)
    stage = {
        "id": "s_test",
        "title": "Test",
        "roles": [VERIFIER],
        "artifacts": ["verification"],
        "gate": {"id": "gate_test", "approver": "human", "blocking": False},
    }
    _write(
        run,
        "artifacts/verification/s_test/verification.md",
        verification_report_text("stage s_test", verdict="PASS"),
    )
    order = _stage_work_order(run, "run-01", state, stage, pipeline, registry)
    assert order["action"] == "verify"


# =============================================================================
# ENG-2-10 — task_accept validates the deliverable
# =============================================================================


def test_task_accept_requires_a_valid_deliverable(tmp_path: Path) -> None:
    run = _task_run(tmp_path, with_deliverable=False, accept=False)
    write_task_verification(run, "TASK-001")
    with pytest.raises(VerificationError, match="deliverable"):
        task_accept(run.name, "TASK-001", root=tmp_path)
    assert load_state(run)["tasks"]["TASK-001"]["status"] == "review"
    events = read_events(run / "blackbox.jsonl")
    assert not any(
        event.get("event_type") == "VERIFY" and event.get("task_id") == "TASK-001"
        for event in events
    )
    assert not any(event.get("event_type") == "TASK_DONE" for event in events)

    _write(run, "tasks/TASK-001/deliverable.md", "## 1. Что сделано\n\nмало\n")
    with pytest.raises(VerificationError, match="deliverable"):
        task_accept(run.name, "TASK-001", root=tmp_path)

    _write(run, "tasks/TASK-001/deliverable.md", DELIVERABLE)
    task_accept(run.name, "TASK-001", root=tmp_path)
    assert load_state(run)["tasks"]["TASK-001"]["status"] == "accepted"
