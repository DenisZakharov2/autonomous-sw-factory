"""Regression tests for v1.1.1 code review reliability fixes (Batch B)."""
from __future__ import annotations

from pathlib import Path

import pytest

from factory.checkpoint import read_store, sign_run
from factory.credential_proxy import load_settings
from factory.engine import init_run
from factory.engine.gates import _validate_gate_external_webhook
from factory.errors import RunError
from factory.policies import evaluate_policies
from factory.runtime.base import RuntimeFailure


def test_credential_proxy_empty_base_url_message(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HERMES_CONFIG_PATH", str(tmp_path / "missing-config.yaml"))
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "missing-hermes"))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.delenv("FACTORY_PROXY_UPSTREAM", raising=False)
    monkeypatch.delenv("FACTORY_OPERATOR_CONFIG", raising=False)
    with pytest.raises(RuntimeFailure, match="not configured"):
        load_settings(kind="hermes")


def test_checkpoint_store_lock_and_append(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    key = b"c" * 32
    monkeypatch.setenv("FACTORY_JOURNAL_KEY", key.hex())
    store = tmp_path / "checkpoints"
    runs = tmp_path / "runs"
    init_run("run-cp-1", mode="nano", idea="Lock test", root=runs)
    sign_run(runs / "run-cp-1", store=store)
    sign_run(runs / "run-cp-1", store=store)
    doc = read_store("run-cp-1", store=store)
    assert doc is not None
    assert len(doc["checkpoints"]) == 2
    assert (store / "run-cp-1.json.lock").exists()


def test_external_webhook_requires_https() -> None:
    _validate_gate_external_webhook({"external_webhook": "https://example.invalid/hook"})
    with pytest.raises(RunError, match="https"):
        _validate_gate_external_webhook({"external_webhook": "http://169.254.169.254/latest/meta-data/"})


def test_policy_templated_artifact_path_is_reported(tmp_path: Path) -> None:
    policy = tmp_path / "policies.yaml"
    policy.write_text(
        'schema_version: "1.0"\npolicies:\n  gate_s0:\n'
        "    - id: templated\n      type: required_sections\n"
        "      artifact: per_task\n      sections: ['## Verdict']\n",
        encoding="utf-8",
    )
    registry = {"artifacts": {"per_task": {"path": "tasks/{task_id}/deliverable.md"}}}

    result = evaluate_policies(tmp_path, "gate_s0", path=policy, registry=registry)

    assert not result.ok
    assert any("templated path" in failure for failure in result.failures)
