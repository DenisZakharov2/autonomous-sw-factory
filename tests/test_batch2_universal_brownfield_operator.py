"""Regression tests for Batch 2 (universal brownfield, operator.yaml, multi-stack trace/backup)."""
from __future__ import annotations

import json
import tarfile
from pathlib import Path

import pytest
import yaml

from factory.artifacts import validate_traceability
from factory.backup import create_backup, restore_bundle
from factory.config import (
    PACKAGE_ROOT,
    load_budget,
    load_pipeline,
    load_run_artifacts,
)
from factory.credential_proxy import load_settings
from factory.engine import init_run
from factory.errors import ConfigError, RunError
from factory.host_verify import _product_has_files
from factory.runtime.base import RuntimeFailure
from factory.trace import build_matrix

BACKUP_KEY = b"k" * 32


def _write(root: Path, rel: str, text: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


# --- 1. Universal brownfield & per-run artifact_paths ----------------------


def test_pipeline_brownfield_has_no_tauri_hardcode() -> None:
    pipeline = load_pipeline()
    brownfield = pipeline["modes"]["brownfield"]
    assert "artifact_paths" not in brownfield
    assert brownfield["budget"]["minutes"] >= 120


def test_brownfield_init_does_not_create_greenfield_product_dirs(tmp_path: Path) -> None:
    run_dir, state, _ = init_run(
        "bf-go",
        "brownfield",
        root=tmp_path,
        artifact_paths={"product_src": "cmd/app", "product_tests": "cmd/app"},
    )
    assert not (run_dir / "product").exists()
    assert state["artifact_paths"] == {"product_src": "cmd/app", "product_tests": "cmd/app"}
    reg = load_run_artifacts(run_dir)
    assert reg["artifacts"]["product_src"]["path"] == "cmd/app"
    assert reg["artifacts"]["product_tests"]["path"] == "cmd/app"


def test_init_rejects_unsafe_artifact_paths(tmp_path: Path) -> None:
    with pytest.raises(RunError):
        init_run(
            "bad-bf",
            "brownfield",
            root=tmp_path,
            artifact_paths={"product_src": "../outside"},
        )
    assert not (tmp_path / "bad-bf").exists()


# --- 2. Backup & restore includes brownfield artifact roots ----------------


def test_backup_preserves_custom_brownfield_code_and_excludes_caches(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    run_dir, _, _ = init_run(
        "bf-rust",
        "brownfield",
        root=runs,
        artifact_paths={"product_src": "crates/core/src", "product_tests": "crates/core/tests"},
    )
    _write(run_dir, "crates/core/src/lib.rs", "pub fn ok() -> bool { true }\n")
    _write(run_dir, "crates/core/tests/it.rs", "#[test] fn works() {}\n")
    _write(run_dir, "crates/core/src/target/debug.bin", "cache")
    _write(run_dir, "crates/core/src/.env", "SECRET=1")

    bundle = tmp_path / "bf.backup"
    create_backup("bf-rust", bundle, root=runs, key=BACKUP_KEY)

    with tarfile.open(bundle / "payload.tar.gz", "r:gz") as tar:
        names = set(tar.getnames())
    assert "crates/core/src/lib.rs" in names
    assert "crates/core/tests/it.rs" in names
    assert "crates/core/src/target/debug.bin" not in names
    assert "crates/core/src/.env" not in names

    restored_root = tmp_path / "restored"
    restore_bundle(bundle, root=restored_root, key=BACKUP_KEY)
    assert (restored_root / "bf-rust" / "crates/core/src/lib.rs").is_file()
    assert (restored_root / "bf-rust" / "crates/core/tests/it.rs").is_file()


# --- 3. Multi-stack traceability & host_verify product detection -----------


def test_traceability_supports_rust_inline_rstest_go_and_ts(tmp_path: Path) -> None:
    run_dir, _, _ = init_run(
        "polyglot",
        "brownfield",
        root=tmp_path,
        artifact_paths={"product_src": "src", "product_tests": "tests"},
    )
    _write(run_dir, "artifacts/spec.md", "## 1. Требования\nREQ-001 REQ-002 REQ-003\n## 2. Приёмка\nA\n")
    _write(run_dir, "artifacts/spec-human.md", "## 1. Что делает система\nREQ-001 REQ-002 REQ-003\n## 2. Как проверяем\nA\n")
    _write(run_dir, "artifacts/plan.md", "| `TASK-001` | `12-fullstack-developer` | `REQ-001, REQ-002, REQ-003` | `-` | `src/` | `true` |\n")
    # Note: tests/ directory intentionally does NOT exist (inline tests in src/)
    _write(
        run_dir,
        "src/lib.rs",
        "#[cfg(test)]\nmod tests {\n    #[rstest]\n    fn checks_rust_case() {}\n}\n",
    )
    _write(run_dir, "src/router_test.go", "package app\nfunc TestRouterMatch(t *testing.T) {}\n")
    _write(run_dir, "src/app.test.ts", '// function fakeComment() {}\ntest("rendersList", () => {});\n')
    _write(
        run_dir,
        "artifacts/traceability.json",
        json.dumps(
            {
                "schema_version": "1.0.0",
                "requirements": {
                    "REQ-001": {
                        "spec": "artifacts/spec.md#REQ-001",
                        "tasks": ["TASK-001"],
                        "tests": ["src/lib.rs::tests::checks_rust_case"],
                        "acceptance": "A-1",
                    },
                    "REQ-002": {
                        "spec": "artifacts/spec.md#REQ-002",
                        "tasks": ["TASK-001"],
                        "tests": ["src/router_test.go::TestRouterMatch"],
                        "acceptance": "A-2",
                    },
                    "REQ-003": {
                        "spec": "artifacts/spec.md#REQ-003",
                        "tasks": ["TASK-001"],
                        "tests": ["src/app.test.ts::rendersList"],
                        "acceptance": "A-3",
                    },
                },
            }
        ),
    )
    assert validate_traceability(run_dir) == []
    matrix = build_matrix(run_dir)
    assert matrix["coverage"] == 1.0, matrix["requirements"]
    assert _product_has_files(run_dir) is True


def test_traceability_rejects_commented_out_ts_symbol(tmp_path: Path) -> None:
    run_dir, _, _ = init_run(
        "ts-comment",
        "brownfield",
        root=tmp_path,
        artifact_paths={"product_src": "src", "product_tests": "src"},
    )
    _write(run_dir, "artifacts/spec.md", "## 1. Требования\nREQ-001\n## 2. Приёмка\nA\n")
    _write(run_dir, "artifacts/plan.md", "| `TASK-001` | `12-fullstack-developer` | `REQ-001` | `-` | `src/` | `true` |\n")
    _write(run_dir, "src/app.test.ts", "// test('ghostTest', () => {});\n")
    _write(
        run_dir,
        "artifacts/traceability.json",
        json.dumps(
            {
                "schema_version": "1.0.0",
                "requirements": {
                    "REQ-001": {
                        "spec": "artifacts/spec.md#REQ-001",
                        "tasks": ["TASK-001"],
                        "tests": ["src/app.test.ts::ghostTest"],
                        "acceptance": "A-1",
                    }
                },
            }
        ),
    )
    row = build_matrix(run_dir)["requirements"][0]
    assert row["tests_ok"] is False


# --- 4. Budget cleanup & external operator.yaml merge ----------------------


def test_shipped_budget_has_no_personal_gateway_hosts() -> None:
    raw = (PACKAGE_ROOT / "budget.yaml").read_text(encoding="utf-8")
    assert "tokenlab.amd.com" not in raw
    assert "AMD_API_KEY" not in raw


def test_operator_config_merges_gateway_and_verify_commands(tmp_path: Path, monkeypatch) -> None:
    op_file = tmp_path / "operator.yaml"
    op_file.write_text(
        yaml.safe_dump(
            {
                "verify_commands": [["gradle", "test"]],
                "credential_proxy": {
                    "allowlist": ["llm.internal.example"],
                    "keys": {"llm.internal.example": "INTERNAL_LLM_KEY"},
                    "auth_headers": {"llm.internal.example": "x-api-key"},
                    "allow_custom_ports": True,
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("FACTORY_OPERATOR_CONFIG", str(op_file))
    budget = load_budget()
    assert ["gradle", "test"] in budget["verify_commands"]
    assert "llm.internal.example" in budget["credential_proxy"]["allowlist"]
    assert budget["credential_proxy"]["keys"]["llm.internal.example"] == "INTERNAL_LLM_KEY"
    assert budget["credential_proxy"]["auth_headers"]["llm.internal.example"] == "x-api-key"

    monkeypatch.setenv("FACTORY_PROXY_UPSTREAM", "https://llm.internal.example:8443/v1")
    monkeypatch.setenv("FACTORY_PROXY_MODEL", "custom-model")
    monkeypatch.setenv("INTERNAL_LLM_KEY", "sk-internal-123")
    settings = load_settings()
    assert settings.upstream_host == "llm.internal.example"
    assert settings.upstream_port == 8443
    assert settings.auth_header == "x-api-key"
    assert settings.api_mode == "chat_completions"


def test_operator_config_rejects_shell_in_verify_commands(tmp_path: Path, monkeypatch) -> None:
    op_file = tmp_path / "operator.yaml"
    op_file.write_text(
        yaml.safe_dump({"verify_commands": [["bash", "-c", "pytest"]]}),
        encoding="utf-8",
    )
    monkeypatch.setenv("FACTORY_OPERATOR_CONFIG", str(op_file))
    with pytest.raises(ConfigError, match="may not run"):
        load_budget()


def test_credential_proxy_refuses_custom_port_by_default(tmp_path: Path, monkeypatch) -> None:
    operator_file = tmp_path / "operator.yaml"
    operator_file.write_text("{}\n", encoding="utf-8")
    monkeypatch.setenv("FACTORY_OPERATOR_CONFIG", str(operator_file))
    monkeypatch.setenv("FACTORY_PROXY_UPSTREAM", "https://api.openai.com:8443/v1")
    monkeypatch.setenv("FACTORY_PROXY_MODEL", "gpt-4o")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    with pytest.raises(RuntimeFailure, match="default HTTPS port"):
        load_settings()
