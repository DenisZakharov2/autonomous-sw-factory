"""Regression tests for Batch 4 (eval/CI hygiene, role cards, docs deduplication & cleanup)."""
from __future__ import annotations

import json
import sys
from pathlib import Path

from factory.config import load_artifacts
from factory.engine import init_run
from factory.eval import _artifact_errors, _parse_test_count, _product_tests
from factory.verify.core import ROLE_CARD_LIMIT
from factory.verify.roles import validate_roles

ROOT = Path(__file__).resolve().parent.parent


def test_ci_fake_eval_uses_fake_baseline_not_hermes() -> None:
    ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert "--baseline eval/baseline.json" in ci
    assert "--baseline eval/baseline-hermes.json" not in ci


def test_hermes_baseline_contains_no_fake_null_token_entries() -> None:
    data = json.loads((ROOT / "eval" / "baseline-hermes.json").read_text(encoding="utf-8"))
    assert data["cases"], "baseline-hermes.json should retain real measured cases"
    for case_id, record in data["cases"].items():
        assert record.get("tokens") is not None, f"{case_id} looks like a fake run (tokens=null)"


def test_eval_product_tests_do_not_leak_approval_key(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("FACTORY_APPROVAL_KEY", "s" * 32)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-secret-must-not-leak")
    probe = tmp_path / "probe.py"
    probe.write_text(
        "import os\n"
        "assert 'FACTORY_APPROVAL_KEY' not in os.environ\n"
        "assert 'OPENAI_API_KEY' not in os.environ\n"
        "print('1 passed in 0.01s')\n",
        encoding="utf-8",
    )
    result = _product_tests(
        tmp_path,
        {"command": [sys.executable, str(probe)], "min_tests": 1, "timeout_seconds": 30},
    )
    assert result["ok"] is True, result
    assert result["tests"] == 1


def test_eval_parse_test_count_supports_polyglot_outputs() -> None:
    assert _parse_test_count("3 passed in 0.12s") == 3
    assert _parse_test_count("Ran 5 tests in 0.002s") == 5
    assert _parse_test_count("--- PASS: TestA (0.00s)\n--- PASS: TestB (0.00s)\nPASS\n") == 2
    assert _parse_test_count("Test Files 1 passed\nTests 4 passed") == 4
    assert _parse_test_count("100% tests passed, 0 tests failed out of 7\n7 tests passed") == 7


def test_eval_artifact_errors_checks_arbitrary_per_task_artifact(tmp_path: Path) -> None:
    run_dir, state, _ = init_run("run-01", "nano", root=tmp_path)
    state["tasks"]["TASK-001"] = {
        "task_id": "TASK-001",
        "stage": "s4_build",
        "owner": "12-fullstack-developer",
        "reqs": ["REQ-001"],
        "allowed_files": [],
        "deps": [],
        "status": "accepted",
        "attempts": 0,
        "artifacts": [],
        "lease": None,
    }
    (run_dir / "tasks" / "TASK-001").mkdir(parents=True, exist_ok=True)
    (run_dir / "tasks" / "TASK-001" / "deliverable.md").write_text("ok", encoding="utf-8")
    errors = _artifact_errors(
        run_dir,
        state,
        {"artifacts": ["task_verification"]},
        load_artifacts("nano"),
    )
    assert any("task_verification" in err for err in errors)


def test_role_cards_are_valid_and_within_limit() -> None:
    assert validate_roles() == []
    for card in sorted((ROOT / "factory" / "roles").glob("*.md")):
        text = card.read_text(encoding="utf-8")
        assert len(text) <= ROLE_CARD_LIMIT, f"{card.name}: {len(text)} > {ROLE_CARD_LIMIT}"
    orch = (ROOT / "factory" / "roles" / "00-orchestrator.md").read_text(encoding="utf-8")
    assert "factory.cli" not in orch


def test_docs_clean_of_duplicates_typos_and_dead_links() -> None:
    assert not (ROOT / "TECHNICAL.md").exists(), "duplicate TECHNICAL.md should be removed"
    assert "TECHNICAL_README.md" in (ROOT / "README.en.md").read_text(encoding="utf-8")

    pipeline_md = (ROOT / "PIPELINE.md").read_text(encoding="utf-8")
    assert pipeline_md.count("## 5. ") == 1
    assert "human:denis" not in pipeline_md

    assert "ИНВ-09" not in (ROOT / "docs" / "pinning.md").read_text(encoding="utf-8")
    assert "файлом по содержимому" not in (ROOT / "docs" / "replay.md").read_text(encoding="utf-8")
    assert "вне reach" not in (ROOT / "docs" / "threat-model.md").read_text(encoding="utf-8")
    assert "human:denis" not in (ROOT / "docs" / "adapters" / "hermes.md").read_text(encoding="utf-8")
    assert "app/src-tauri" not in (ROOT / "docs" / "sbom.md").read_text(encoding="utf-8")

    for rel in ("TECHNICAL_README.md", "docs/runtime.md", "factory/trace.py"):
        assert "handoff-1.0.9.md" not in (ROOT / rel).read_text(encoding="utf-8"), rel

    for rel in ("tests/test_v1048_regressions.py", "tests/test_root_helper.py"):
        assert '"anony"' not in (ROOT / rel).read_text(encoding="utf-8"), rel
