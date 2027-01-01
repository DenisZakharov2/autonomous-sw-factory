"""Regression tests for the v2 live brownfield rerun findings.

The run against an external repository (FACTORY_ROOT != factory source tree)
must not resolve project-root artifacts against the factory's own checkout,
and the target repository has to stay readable inside the executor sandbox.
"""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from factory.cli.commands.init import _warn_default_project_root
from factory.runtime.sandbox import sandbox_command, sandbox_usable

SANDBOX = pytest.mark.skipif(
    not sandbox_usable(network=True),
    reason="bubblewrap sandbox is not usable in this environment",
)
POSIX_ONLY = pytest.mark.skipif(
    not hasattr(os, "symlink") or os.name == "nt",
    reason="POSIX symlinks only",
)


def _has_ro_bind(cmd: list[str], path: Path) -> bool:
    bind = ["--ro-bind", str(path), str(path)]
    return any(cmd[i : i + 3] == bind for i in range(len(cmd) - 2))


def test_init_warns_when_factory_root_is_not_set(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("FACTORY_ROOT", raising=False)
    _warn_default_project_root("brownfield", base=tmp_path)
    err = capsys.readouterr().err
    assert "FACTORY_ROOT" in err
    assert str(tmp_path.resolve()) in err


def test_init_project_root_warning_only_for_brownfield(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("FACTORY_ROOT", str(tmp_path))
    _warn_default_project_root("brownfield", base=tmp_path)
    assert capsys.readouterr().err == ""
    monkeypatch.delenv("FACTORY_ROOT", raising=False)
    _warn_default_project_root("nano", base=tmp_path)
    assert capsys.readouterr().err == ""


@SANDBOX
def test_sandbox_mounts_external_project_root_readonly(tmp_path, monkeypatch):
    project = tmp_path / "repo"
    run = project / "runs" / "run-01"
    run.mkdir(parents=True)
    monkeypatch.setenv("FACTORY_ROOT", str(project))
    cmd = sandbox_command(["true"], run)
    assert _has_ro_bind(cmd, project.resolve()), cmd


@SANDBOX
@POSIX_ONLY
def test_sandbox_mounts_realpath_when_factory_root_is_a_symlink(tmp_path, monkeypatch):
    project = tmp_path / "real-repo"
    run = project / "runs" / "run-01"
    run.mkdir(parents=True)
    link = tmp_path / "repo-link"
    link.symlink_to(project, target_is_directory=True)
    monkeypatch.setenv("FACTORY_ROOT", str(link))
    cmd = sandbox_command(["true"], run)
    assert _has_ro_bind(cmd, project.resolve()), cmd


def test_rejected_gate_routes_rework_to_the_producer(tmp_path, monkeypatch):
    import factory.engine.work_order as wo

    stage = {
        "id": "s3_plan",
        "title": "Plan",
        "roles": ["04-team-lead", "02-independent-verifier"],
        "artifacts": ["plan", "technical_debt", "verification"],
        "gate": {"id": "gate_s3", "approvers": ["02-independent-verifier"]},
    }
    specs = [
        {"id": "plan", "path": "artifacts/plan.md", "owner": "04-team-lead", "resolved_path": "artifacts/plan.md"},
        {"id": "technical_debt", "path": "artifacts/technical-debt.md", "owner": "04-team-lead", "resolved_path": "artifacts/technical-debt.md"},
        {"id": "verification", "path": "artifacts/verification/s3_plan/verification.md", "owner": "02-independent-verifier", "report": "verification", "resolved_path": "artifacts/verification/s3_plan/verification.md"},
    ]
    state = {
        "mode": "brownfield",
        "verification_policy": "role",
        "stage_status": {"s3_plan": "in_progress"},
        "gate_status": {"gate_s3": {"status": "rejected", "approvals": [], "rejections": []}},
        "tasks": {},
    }
    registry = {"artifacts": {"verification": {"id": "verification"}}}
    from factory.config import load_pipeline

    pipeline = load_pipeline()
    monkeypatch.setattr(wo, "stage_artifacts", lambda *a, **k: list(specs))  # noqa: ARG005
    monkeypatch.setattr(wo, "validate_stage", lambda *a, **k: [])  # noqa: ARG005
    monkeypatch.setattr(wo, "_pending_artifacts", lambda *a, **k: [])  # noqa: ARG005
    monkeypatch.setattr(
        wo, "verification_report",
        lambda *a, **k: (tmp_path / "verification.md", [], "FAIL", "reason"),  # noqa: ARG005
    )
    monkeypatch.setattr(wo, "_report_is_current", lambda *a, **k: False)  # noqa: ARG005
    monkeypatch.setattr(
        wo, "_feedback",
        lambda *a, **k: ["стадия s3_plan: plan task TASK-006 cannot be owned by the verifier"],  # noqa: ARG005
    )

    order = wo._stage_work_order(tmp_path, "run-01", state, stage, pipeline, registry)
    assert order["action"] == "produce"
    assert order["next_role"] == "04-team-lead"
    assert order["feedback"]

    # Before a rejection the verifier still goes first once the report is stale.
    state["gate_status"]["gate_s3"]["status"] = "pending"
    order = wo._stage_work_order(tmp_path, "run-01", state, stage, pipeline, registry)
    assert order["action"] == "verify"


def test_feedback_hands_gate_rejection_evidence_to_the_producer(tmp_path):
    import json

    from factory.engine.verification import _feedback

    event = {
        "event_id": "EVT-000036",
        "event_type": "GATE_DECISION",
        "stage": "s3_plan",
        "task_id": None,
        "verdict": {
            "status": "FAIL",
            "evidence": ["plan task TASK-006 cannot be owned by the verifier"],
        },
    }
    (tmp_path / "blackbox.jsonl").write_text(json.dumps(event) + "\n", encoding="utf-8")
    notes = _feedback(tmp_path, stage_id="s3_plan")
    assert notes and "plan task TASK-006 cannot be owned by the verifier" in notes[0]


def test_review_routes_invalid_report_to_verifier_not_producer(tmp_path, monkeypatch):
    import factory.engine.work_order as wo
    from factory.config import load_pipeline

    stage = {
        "id": "s3_plan",
        "title": "Plan",
        "roles": ["04-team-lead", "02-independent-verifier"],
        "artifacts": ["plan", "verification"],
        "gate": {"id": "gate_s3", "approvers": ["02-independent-verifier"]},
    }
    specs = [
        {"id": "plan", "path": "artifacts/plan.md", "owner": "04-team-lead", "resolved_path": "artifacts/plan.md"},
        {"id": "verification", "path": "artifacts/verification/s3_plan/verification.md", "owner": "02-independent-verifier", "report": "verification", "resolved_path": "artifacts/verification/s3_plan/verification.md"},
    ]
    state = {
        "mode": "brownfield",
        "verification_policy": "role",
        "stage_status": {"s3_plan": "review"},
        "gate_status": {"gate_s3": {"status": "pending", "approvals": [], "rejections": []}},
        "tasks": {},
    }
    registry = {"artifacts": {"verification": {"id": "verification"}}}
    monkeypatch.setattr(wo, "stage_artifacts", lambda *a, **k: list(specs))  # noqa: ARG005
    monkeypatch.setattr(wo, "_pending_artifacts", lambda *a, **k: [])  # noqa: ARG005
    monkeypatch.setattr(wo, "_report_is_current", lambda *a, **k: True)  # noqa: ARG005
    monkeypatch.setattr(
        wo, "verification_report",
        lambda *a, **k: (tmp_path / "verification.md", ["verification.md: check 1 has no 'Вывод:' field"], "PASS", "x"),  # noqa: ARG005
    )
    errors_seen: list[str] = []

    def fake_validate(*args, **kwargs):
        errors_seen.append(kwargs.get("verification_policy"))
        return ["plan.md does not cover REQ-002"] if kwargs.get("verification_policy") is None else ["bad report"]

    monkeypatch.setattr(wo, "validate_stage", fake_validate)

    order = wo._stage_work_order(tmp_path, "run-01", state, stage, load_pipeline(), registry)
    assert order["action"] == "produce"
    assert order["next_role"] == "04-team-lead"

    # Producer artifacts pass; only the verification report is invalid.
    monkeypatch.setattr(wo, "validate_stage", lambda *a, **k: [])  # noqa: ARG005
    order = wo._stage_work_order(tmp_path, "run-01", state, stage, load_pipeline(), registry)
    assert order["action"] == "verify"


def test_producer_submission_after_rejection_marks_rework_landed(tmp_path):
    import json

    from factory.engine.work_order import _producer_submitted_since_rejection

    events = [
        {"seq": 1, "event_type": "GATE_DECISION", "stage": "s3_plan", "task_id": None, "verdict": {"status": "FAIL"}},
        {"seq": 2, "event_type": "ARTIFACT_SUBMIT", "stage": "s3_plan", "role": "02-independent-verifier"},
    ]
    log = tmp_path / "blackbox.jsonl"
    log.write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")
    assert _producer_submitted_since_rejection(tmp_path, "s3_plan") is False
    events.append({"seq": 3, "event_type": "ARTIFACT_SUBMIT", "stage": "s3_plan", "role": "04-team-lead"})
    log.write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")
    assert _producer_submitted_since_rejection(tmp_path, "s3_plan") is True
