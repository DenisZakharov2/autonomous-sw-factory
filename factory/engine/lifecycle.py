"""Run lifecycle: creation and archiving."""
from __future__ import annotations

import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from ..config import load_pipeline
from ..errors import RunError
from ..journal import _locked, record_event, run_lock
from ..paths import run_dir as safe_run_dir
from ..paths import runs_root, safe_write_text, validate_run_id
from ..state import (
    AUTONOMY_MULTIPLIERS,
    load_state,
    new_state,
    save_state,
    validate_artifact_paths,
    validate_autonomy_level,
)
from .common import _model_for


def _archive_existing(run_dir: Path) -> Path:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    # Микросекунды разрешают метку до секунды, а короткий uuid разрешает два
    # архива в одну и ту же секунду — иначе второй `init --force` вложит
    # архив внутрь первого (ENG-12).
    archive = run_dir.parent / ".archive" / f"{run_dir.name}-{stamp}-{uuid4().hex[:6]}"
    if archive.parent.is_symlink():
        raise RunError(f"archive directory must not be a symlink: {archive.parent}")
    archive.parent.mkdir(parents=True, exist_ok=True)
    if archive.is_symlink():
        raise RunError(f"archive target must not be a symlink: {archive}")
    shutil.move(str(run_dir), str(archive))
    return archive


def init_run(
    run_id: str,
    mode: str,
    *,
    root: str | Path | None = None,
    force: bool = False,
    idea: str | None = None,
    autonomy_level: str = "strict",
    artifact_paths: dict[str, str] | None = None,
) -> tuple[Path, dict[str, Any], dict[str, Any]]:
    validate_run_id(run_id)
    pipeline = load_pipeline()
    if mode not in pipeline["modes"]:
        raise RunError(f"unknown mode {mode!r}; choose from {sorted(pipeline['modes'])}")
    # Validate before any directory is created or archived: an illegal
    # combination (aggressive outside nano) or bad path override must leave no
    # half-run behind.
    validate_autonomy_level(mode, autonomy_level)
    validated_paths = validate_artifact_paths(artifact_paths)
    base = runs_root(root)
    # Проверка существования, архивация и вся инициализация идут под одной
    # блокировкой runs_root: два параллельных `init --force` в одну секунду
    # не наложат архивы и не заархивируют полуинициализированный каталог
    # (ENG-12, ENG-2A-13).
    with _locked(base / ".init-lock"):
        if (base / run_id).is_symlink():
            raise RunError(f"refusing symlinked run directory: {base / run_id}")
        if (base / ".archive").is_symlink():
            raise RunError(f"archive directory must not be a symlink: {base / '.archive'}")
        target = safe_run_dir(run_id, base)
        if target.exists() and any(target.iterdir()):
            if not force:
                raise RunError(f"run {run_id!r} already exists; use --force to archive it")
            _archive_existing(target)
        target.mkdir(parents=True, exist_ok=True)
        subdirs = [
            "backups", "artifacts", "artifacts/adr", "artifacts/screens", "artifacts/patches",
            "artifacts/verification", "tasks", "runtime", "runtime/agent", "runtime/evidence",
        ]
        # Brownfield runs operate on an existing repository tree; never pollute it
        # with empty greenfield `product/` scaffolding.
        if mode != "brownfield":
            subdirs.extend(["product/src", "product/docs", "product/tests", "product/migrations"])
        for sub in subdirs:
            (target / sub).mkdir(parents=True, exist_ok=True)
        # Create usage.jsonl as a regular file so ro-bind works from the first step.
        # Symlink-safe writes: a symlinked `usage.jsonl` must not be followed
        # (ENG-12).
        safe_write_text(target / "runtime" / "usage.jsonl", "")
        if idea:
            safe_write_text(target / "idea.md", idea.strip() + "\n")
        model = _model_for("00-orchestrator", "tier-3-frontier")
        with run_lock(target):
            state = new_state(
                run_id,
                mode,
                pipeline,
                autonomy_level=autonomy_level,
                artifact_paths=validated_paths or None,
            )
            event = record_event(
                target,
                state,
                stage="init",
                task_id=None,
                role="00-orchestrator",
                event_type="INIT",
                why="Explicit human init command",
                for_what=f"Create isolated run {run_id} in mode {mode}",
                action=(
                    f"Initialised runs/{run_id}, state.json and blackbox.jsonl "
                    f"(autonomy_level={autonomy_level}, attempts x{AUTONOMY_MULTIPLIERS[autonomy_level]})"
                ),
                verdict_status="INIT_OK",
                verified_by="00-orchestrator",
                model_tier=model["tier"],
                model_id=model["model_id"],
                reasoning_effort=model["effort"],
                evidence=["factory init"],
            )
            save_state(target, state)
        return target, load_state(target), event
