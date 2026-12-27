"""Regression tests for the v1.0.48 security and core audit patches."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from factory.errors import JournalError, QuarantineError
from factory.journal import _normalise_artifacts, verify_chain
from factory.quarantine import hash_skill_dir
from factory.verify import verification_policy_errors


def test_install_policy_refuses_overwrite_via_pkexec(tmp_path, monkeypatch):
    from factory.runtime import root_helper

    rule = tmp_path / "49-factory-root-helper.rules"
    rule.write_text("original", encoding="utf-8")
    monkeypatch.setattr(root_helper, "POLKIT_RULE_PATH", rule)
    monkeypatch.setenv("PKEXEC_UID", "1000")

    with pytest.raises(root_helper.HelperError, match="refusing to overwrite"):
        root_helper._install_policy("operator")
    assert rule.read_text(encoding="utf-8") == "original"


def test_install_policy_refuses_dangling_symlink_via_pkexec(tmp_path, monkeypatch):
    from factory.runtime import root_helper

    rule = tmp_path / "49-factory-root-helper.rules"
    try:
        rule.symlink_to(tmp_path / "missing")
    except OSError:
        pytest.skip("symlinks unavailable")

    monkeypatch.setattr(root_helper, "POLKIT_RULE_PATH", rule)
    monkeypatch.setenv("PKEXEC_UID", "1000")

    with pytest.raises(root_helper.HelperError, match="refusing to overwrite"):
        root_helper._install_policy("operator")


def test_install_policy_is_idempotent_over_identical_rule_via_pkexec(tmp_path, monkeypatch):
    from factory.runtime import root_helper

    rule = tmp_path / "49-factory-root-helper.rules"
    expected = root_helper.POLKIT_RULE_TEMPLATE % "operator"
    # Write exact bytes: on Windows text mode would turn \n into \r\n, while
    # the helper compares the installed policy byte-for-byte.
    rule.write_bytes(expected.encode("utf-8"))
    monkeypatch.setattr(root_helper, "POLKIT_RULE_PATH", rule)
    monkeypatch.setenv("PKEXEC_UID", "1000")

    root_helper._install_policy("operator")
    assert rule.read_bytes() == expected.encode("utf-8")


def test_quarantine_hash_rejects_pycache(tmp_path):
    skill = tmp_path / "skill"
    skill.mkdir()
    (skill / "SKILL.md").write_text("# skill\n", encoding="utf-8")
    cache = skill / "__pycache__"
    cache.mkdir()
    (cache / "x.pyc").write_bytes(b"x")

    with pytest.raises(QuarantineError, match="__pycache__"):
        hash_skill_dir(skill)


def test_normalise_artifacts_rejects_parent_traversal(tmp_path):
    with pytest.raises(JournalError, match="must not contain"):
        _normalise_artifacts(
            tmp_path / "run",
            [{"path": "artifacts/../state.json", "sha256": "0" * 64, "bytes": 1}],
        )


def test_normalise_artifacts_rejects_absolute_outside_path(tmp_path):
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("x", encoding="utf-8")

    with pytest.raises(JournalError):
        _normalise_artifacts(
            run_dir,
            [{"path": str(outside), "sha256": "0" * 64, "bytes": 1}],
        )


def test_verify_chain_rejects_non_object_and_empty_state(nano_run):
    run_dir, _, _ = nano_run
    state_path = run_dir / "state.json"
    state_path.write_text("[]\n", encoding="utf-8")
    errors = verify_chain(run_dir / "blackbox.jsonl", state_path)
    assert any("must be a JSON object" in error for error in errors), errors

    state_path.write_text("{}\n", encoding="utf-8")
    errors = verify_chain(run_dir / "blackbox.jsonl", state_path)
    assert any("last_event_hash" in error for error in errors), errors
    assert any("event_count" in error for error in errors), errors


def test_policy_requires_every_decided_artifact_in_the_verdict():
    verdict = {
        "event_type": "VERIFY",
        "stage": "s4_build",
        "task_id": None,
        "verdict": {"status": "PASS"},
        "artifacts": [{"path": "product/src/todo.py", "sha256": "a" * 64, "bytes": 1}],
    }
    decision = {
        "event_type": "GATE_DECISION",
        "stage": "s4_build",
        "task_id": None,
        "verdict": {"status": "PASS"},
        "artifacts": [
            {"path": "product/src/todo.py", "sha256": "a" * 64, "bytes": 1},
            {"path": "product/tests/test_todo.py", "sha256": "b" * 64, "bytes": 1},
        ],
    }
    errors = verification_policy_errors(
        {"verification_policy": "role"}, [verdict, decision]
    )
    assert any("without being covered by the verdict" in error for error in errors), errors


def test_policy_drops_pass_after_rejecting_decision():
    verdict = {
        "event_type": "VERIFY",
        "stage": "s4_build",
        "task_id": None,
        "verdict": {"status": "PASS"},
        "artifacts": [{"path": "product/src/todo.py", "sha256": "a" * 64, "bytes": 1}],
    }
    reject = {
        "event_type": "GATE_DECISION",
        "stage": "s4_build",
        "task_id": None,
        "verdict": {"status": "FAIL"},
        "artifacts": [],
    }
    decision = {
        "event_type": "GATE_DECISION",
        "stage": "s4_build",
        "task_id": None,
        "verdict": {"status": "PASS"},
        "artifacts": [{"path": "product/src/todo.py", "sha256": "a" * 64, "bytes": 1}],
    }
    errors = verification_policy_errors(
        {"verification_policy": "role"}, [verdict, reject, decision]
    )
    assert any("without a preceding VERIFY PASS" in error for error in errors), errors


def test_home_mask_args_refuses_symlinked_read_only_dir(tmp_path):
    from factory.runtime.base import RuntimeFailure
    from factory.runtime.sandbox import home_mask_args

    hermes = tmp_path / ".hermes"
    hermes.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    try:
        (hermes / "tools").symlink_to(outside)
    except OSError:
        pytest.skip("symlinks unavailable")

    with pytest.raises(RuntimeFailure, match="symlinked Hermes read-only"):
        home_mask_args(tmp_path, include_hermes=True)


def test_system_roots_cover_nix_var_and_srv():
    from factory.runtime.sandbox import SYSTEM_ROOTS

    assert {"/nix", "/var", "/srv"} <= set(SYSTEM_ROOTS)


def test_socket_masks_dedupe_symlinked_aliases(tmp_path):
    import os

    from factory.runtime.sandbox import _mask_paths

    real = tmp_path / "run"
    real.mkdir()
    sock = real / "docker.sock"
    sock.write_text("x", encoding="utf-8")
    alias = tmp_path / "var-run"
    try:
        alias.symlink_to(real, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks unavailable")

    assert _mask_paths([alias / "docker.sock", sock]) == [os.path.realpath(sock)]


def test_retrieval_reloads_index_after_rebuild(tmp_path, monkeypatch):
    import factory.retrieval as retrieval

    index_dir = tmp_path / "index"
    index_dir.mkdir()
    stale = {
        "root": str(tmp_path / "old-root"),
        "chunks": [],
        "df": {},
        "avgdl": 0.0,
        "doc_lens": [],
    }
    (index_dir / "index.json").write_text(json.dumps(stale), encoding="utf-8")

    def fake_build(root, index_dir=None):  # noqa: ARG001
        target = Path(index_dir)
        data = {
            "root": str(root),
            "chunks": [
                {
                    "path": "doc.md",
                    "start_line": 1,
                    "end_line": 1,
                    "text": "factory token",
                    "tokens": ["factory", "token"],
                }
            ],
            "df": {"factory": 1, "token": 1},
            "avgdl": 2.0,
            "doc_lens": [2],
        }
        (target / "index.json").write_text(json.dumps(data), encoding="utf-8")
        return {"files": 1, "chunks": 1, "index_dir": str(target)}

    monkeypatch.setattr(retrieval, "build_index", fake_build)
    results = retrieval.retrieve(
        "factory", index_dir=index_dir, root=retrieval.PACKAGE_ROOT.parent
    )
    assert results and results[0]["path"] == "doc.md"


def test_reliability_accepts_russian_return_code(nano_run):
    from factory.reliability import reliability_check
    from factory.state import load_state, save_state

    run_dir, _, _ = nano_run
    state = load_state(run_dir)
    state["tasks"]["TASK-001"] = {
        "task_id": "TASK-001",
        "stage": "s4_build",
        "owner": "12-fullstack-developer",
        "reqs": ["REQ-001"],
        "allowed_files": [],
        "deps": [],
        "status": "review",
        "attempts": 0,
        "artifacts": [],
        "lease": None,
    }
    save_state(run_dir, state)
    deliverable = run_dir / "tasks" / "TASK-001" / "deliverable.md"
    deliverable.parent.mkdir(parents=True, exist_ok=True)
    deliverable.write_text("# Отчёт\n\nКод возврата: 0\n", encoding="utf-8")

    result = reliability_check("run-01", root=run_dir.parent)
    check = next(item for item in result["checks"] if item["name"] == "deliverable_complete")
    assert check["status"] == "PASS", check


def test_validate_pipeline_ignores_unknown_artifact_spec():
    from copy import deepcopy

    from factory.config import load_artifacts, load_pipeline
    from factory.pipeline import validate_pipeline

    pipeline = deepcopy(load_pipeline())
    pipeline["stages"][0]["artifacts"].append("missing_artifact")
    errors = validate_pipeline(pipeline, load_artifacts())
    assert isinstance(errors, list)
