"""The engine package keeps the names its callers import.

The split moves code, not the public surface: `factory.engine` re-exports
everything that `factory/cli.py`, `factory/eval.py`, `factory/runtime/loop.py`,
`factory/runtime/worktree.py` and the tests import from it.  These tests pin
the first slice — the verification cluster — and would fail if a later move
dropped a re-export.
"""
from __future__ import annotations

import factory.engine as engine


def test_the_verification_cluster_is_its_own_module():
    from factory.engine import verification

    for name in (
        "verification_report",
        "verification_is_stale",
        "record_verification",
        "stage_declares_verification",
    ):
        assert getattr(engine, name) is getattr(verification, name), name


def test_the_submit_cluster_is_its_own_module():
    from factory.engine import submit

    for name in ("submit_work", "artifact_rerecord"):
        assert getattr(engine, name) is getattr(submit, name), name


def test_the_tasks_cluster_is_its_own_module():
    from factory.engine import tasks

    for name in (
        "import_plan",
        "task_claim",
        "task_submit",
        "task_accept",
        "task_reject",
    ):
        assert getattr(engine, name) is getattr(tasks, name), name


def test_the_status_cluster_is_its_own_module():
    from factory.engine import status

    for name in ("status_summary", "model_for"):
        assert getattr(engine, name) is getattr(status, name), name


def test_public_api_imports():
    from factory.engine import (
        artifact_rerecord,
        gate_approve,
        import_plan,
        init_run,
        model_for,
        next_action,
        status_summary,
        submit_work,
        task_accept,
        task_claim,
        task_reject,
        task_submit,
    )

    for func in (
        init_run,
        next_action,
        submit_work,
        artifact_rerecord,
        import_plan,
        task_claim,
        task_submit,
        task_accept,
        task_reject,
        status_summary,
        model_for,
        gate_approve,
    ):
        assert callable(func)


def test_the_names_the_runtime_imports_from_the_package_are_present():
    for name in (
        "VERIFIER",
        "_model_for",
        "_task_deliverable_errors",
        "gate_approve",
        "gate_reject",
        "next_action",
        "submit_work",
        "task_accept",
        "task_claim",
        "task_reject",
        "verification_policy",
        "verification_report",
    ):
        assert hasattr(engine, name), name
