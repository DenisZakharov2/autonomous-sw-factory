"""Turn a work order into the exact paths the engine may accept.

A runtime must submit only artifacts the stage declared and that exist on
disk.  An executor's own report of "files created" is evidence for the
transcript, never a submission list: otherwise an agent could name a path it
never wrote, or a path outside the run.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from ..artifacts import pattern_paths
from ..config import project_root


def _is_populated(path: Path) -> bool:
    if path.is_symlink() or not path.exists():
        return False
    if path.is_dir():
        return any(
            item.is_file()
            and not item.is_symlink()
            and item.suffix not in {".pyc", ".pyo"}
            and "__pycache__" not in item.relative_to(path).parts
            for item in path.rglob("*")
        )
    return True


def _recorded_run_path(path: Path, run_dir: Path) -> str:
    try:
        return path.relative_to(run_dir.resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def _check_allowed_path(run_dir: Path, path: str) -> str:
    """Нормализует запись Allowed Files и отказывает в цепочке симлинков."""
    from .staging import reject_symlink_chain
    from .worktree import normalise_allowed

    normalised = normalise_allowed(path)
    reject_symlink_chain(run_dir, run_dir / normalised)
    return normalised


def work_order_submit_plan(  # noqa: C901
    order: dict[str, Any], run_dir: Path, task: dict[str, Any] | None = None
) -> list[dict[str, str]]:
    """`[{"owner": ..., "path": ...}]` for every declared artifact that exists.

    For a build task the only submittable paths are the task's `Allowed Files`
    and its deliverable: a task cannot claim a whole `product/src/` directory
    that other tasks also write into.
    """
    run_dir = run_dir.resolve()
    if task is not None and order.get("action") != "verify":
        owner = str(task["owner"])
        candidates = [f"tasks/{task['task_id']}/deliverable.md"]
        candidates.extend(str(item) for item in task.get("allowed_files") or [])
        plan: list[dict[str, str]] = []
        for path in dict.fromkeys(candidates):
            normalised = _check_allowed_path(run_dir, path)
            if _is_populated(run_dir / normalised):
                plan.append({"owner": owner, "path": normalised})
        return plan
    fallback_owner = str((order.get("roles") or [""])[0])
    plan = []
    seen: set[str] = set()
    for spec in order.get("artifacts") or []:
        raw = str(spec.get("resolved_path") or spec.get("path") or "")
        if not raw:
            continue
        owner = str(spec.get("owner") or "") or fallback_owner
        if owner.startswith("{"):
            owner = fallback_owner
        if spec.get("per_pattern"):
            for candidate in pattern_paths(run_dir, spec):
                if not _is_populated(candidate):
                    continue
                recorded = _recorded_run_path(candidate, run_dir)
                if recorded in seen:
                    continue
                seen.add(recorded)
                plan.append({"owner": owner, "path": recorded})
            continue
        if spec.get("root"):
            candidate = Path(raw) if Path(raw).is_absolute() else project_root() / raw
            recorded = str(spec.get("path") or raw)
        elif spec.get("per_task") or Path(raw).is_absolute():
            candidate = Path(raw)
            recorded = _recorded_run_path(candidate, run_dir)
        else:
            candidate = run_dir / raw
            recorded = raw
        if not _is_populated(candidate):
            continue
        if recorded in seen:
            continue
        seen.add(recorded)
        plan.append({"owner": owner, "path": recorded})
    return plan


def work_order_submit_paths(order: dict[str, Any], run_dir: Path) -> list[str]:
    """The declared, existing artifact paths of this order, in order."""
    return [entry["path"] for entry in work_order_submit_plan(order, run_dir)]
