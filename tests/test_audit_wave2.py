"""Wave 2 code-review regressions: core engine, persistence and traceability."""
from __future__ import annotations

import io
import json

import pytest

from factory.artifacts import sha256_dir
from factory.checkpoint import checkpoint_state, verify_checkpoint
from factory.config import load_operator_config
from factory.engine import init_run
from factory.errors import ConfigError, RunError
from factory.mcp_server import MAX_MESSAGE_BYTES, _read_limited_line, serve
from factory.policies import load_policies
from factory.state import (
    claim_task,
    load_state,
    save_state,
    validate_artifact_paths,
)
from factory.trace import _symbol_declared, _test_problem


def test_claim_task_rejects_blocked(tmp_path):
    run, state, _ = init_run("run-01", "nano", root=tmp_path)
    state["tasks"]["TASK-001"] = {
        "task_id": "TASK-001",
        "stage": "s4_build",
        "owner": "12-fullstack-developer",
        "reqs": ["REQ-001"],
        "deps": [],
        "allowed_files": ["product/src/a.py"],
        "status": "blocked",
        "attempts": 3,
        "artifacts": [],
        "lease": None,
    }
    save_state(run, state)
    loaded = load_state(run)
    with pytest.raises(RunError, match="blocked"):
        claim_task(loaded, "TASK-001", "12-fullstack-developer")


def test_validate_artifact_paths_only_product_and_normalizes():
    assert validate_artifact_paths({"product_src": "product/./src/"}) == {
        "product_src": "product/src"
    }
    with pytest.raises(RunError, match="product artifacts"):
        validate_artifact_paths({"verification": "verification.md"})
    with pytest.raises(RunError, match="product artifacts"):
        validate_artifact_paths({"state.json": "state.json"})


def test_sha256_dir_fails_closed_on_symlink(tmp_path):
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / "a.txt").write_text("x\n", encoding="utf-8")
    (tree / "link").symlink_to(tree / "a.txt")
    with pytest.raises(ConfigError, match="symlink"):
        sha256_dir(tree)


def test_empty_checkpoint_store_is_an_error(tmp_path):
    run, _state, _ = init_run("run-01", "nano", root=tmp_path)
    store = tmp_path / "store"
    store.mkdir()
    (store / "run-01.json").write_text(
        json.dumps({"run_id": "run-01", "key_id": "x", "checkpoints": []}),
        encoding="utf-8",
    )
    assert checkpoint_state(run, store)["status"] == "empty_store"
    assert verify_checkpoint(run, store=store, key=b"k" * 32)


def test_explicit_missing_policies_and_operator_config_raise(tmp_path, monkeypatch):
    with pytest.raises(ConfigError, match="not found"):
        load_policies(tmp_path / "missing.yaml")
    with pytest.raises(ConfigError, match="not found"):
        load_operator_config(tmp_path / "missing.yaml")
    monkeypatch.setenv("FACTORY_POLICIES_FILE", str(tmp_path / "env-missing.yaml"))
    with pytest.raises(ConfigError, match="not found"):
        load_policies()


def test_trace_control_paths_empty_symbols_and_rust_lifetimes(tmp_path):
    run, _state, _ = init_run("run-01", "nano", root=tmp_path)
    (run / "artifacts" / "spec.md").write_text("REQ-001\n", encoding="utf-8")
    assert "control-plane" in (_test_problem(run, "artifacts/spec.md") or "")
    (run / "product" / "tests").mkdir(parents=True, exist_ok=True)
    (run / "product" / "tests" / "test_a.py").write_text(
        "def test_a():\n    assert True\n", encoding="utf-8"
    )
    assert "empty" in (_test_problem(run, "product/tests/test_a.py::") or "")
    source = "#[test]\nfn reads<'a>(x: &'a str) { let _ = x; }\n"
    assert _symbol_declared(source, "reads", ".rs")


def test_mcp_exact_framing_limit_and_strict_utf8():
    exact = "x" * MAX_MESSAGE_BYTES + "\n"
    raw, oversized = _read_limited_line(io.StringIO(exact))
    assert raw is not None and not oversized
    assert len(raw) - 1 == MAX_MESSAGE_BYTES

    out = io.StringIO()
    serve(io.BytesIO(b"\xff\n"), out)
    response = json.loads(out.getvalue().splitlines()[0])
    assert response["error"]["code"] == -32700
