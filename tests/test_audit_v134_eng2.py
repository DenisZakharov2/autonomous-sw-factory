"""Regression tests for Wave 2 Batch 2 findings (ENG-2-03, ENG-2-05, ENG-2-07)."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from factory.config import load_artifacts, load_run_artifacts
from factory.engine import init_run
from factory.errors import ConfigError, RunError
from factory.state import (
    _resolve_under,
    load_state,
    save_state,
    submit_task,
    validate_artifact_paths,
)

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
