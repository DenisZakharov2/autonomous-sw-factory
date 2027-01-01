"""`factory init` — create a new isolated run."""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from ...config import project_root
from ...engine import init_run
from ..common import _print_json, _runs_root

_SKIP_SCAN_DIRS = frozenset({".git", "node_modules", ".venv", "venv", "runs", "__pycache__"})


def _discover_test_dirs(root: Path, *, max_depth: int = 4, limit: int = 5) -> list[str]:
    """Find directories whose name contains 'test' under `root`."""
    if not root.is_dir():
        return []
    found: list[str] = []
    root_depth = len(root.parts)
    for current, dirs, _files in os.walk(root, followlinks=False):
        current_path = Path(current)
        depth = len(current_path.parts) - root_depth
        if depth >= max_depth:
            dirs[:] = []
            continue
        dirs[:] = sorted(d for d in dirs if d not in _SKIP_SCAN_DIRS)
        for name in dirs:
            if "test" in name.lower():
                candidate = (current_path / name).relative_to(root).as_posix()
                found.append(candidate)
                if len(found) >= limit:
                    return found
    return found


def _warn_missing_tests_dir(
    mode: str,
    src_dir: str | None,
    tests_dir: str | None,
    *,
    base: Path | None = None,
) -> list[str]:
    """Warn in brownfield mode when `--tests-dir` does not exist on disk."""
    if mode != "brownfield" or not tests_dir:
        return []
    root = Path.cwd() if base is None else base
    target = root / tests_dir
    if target.exists():
        return []
    scan_root = (root / src_dir) if src_dir and (root / src_dir).is_dir() else root
    suggestions = _discover_test_dirs(scan_root)
    prefix = scan_root.relative_to(root).as_posix() if scan_root != root else ""
    formatted = [f"{prefix}/{s}" if prefix else s for s in suggestions]
    msg = f"WARNING: --tests-dir {tests_dir!r} does not exist."
    if formatted:
        msg += " Discovered candidates: " + ", ".join(formatted)
    print(msg, file=sys.stderr)
    return formatted


def _artifact_paths_from_args(args: argparse.Namespace) -> dict[str, str] | None:
    overrides: dict[str, str] = {}
    if getattr(args, "src_dir", None):
        overrides["product_src"] = str(args.src_dir)
    if getattr(args, "tests_dir", None):
        overrides["product_tests"] = str(args.tests_dir)
    return overrides or None


def _warn_default_project_root(mode: str, *, base: Path | None = None) -> None:
    """Warn when project-root artifacts would resolve to the factory repo."""
    if mode != "brownfield" or os.environ.get("FACTORY_ROOT", "").strip():
        return
    cwd = (Path.cwd() if base is None else base).resolve()
    default = project_root().resolve()
    if cwd == default:
        return
    print(
        f"WARNING: FACTORY_ROOT is not set; project-level artifacts (skills-lock.json) "
        f"resolve to {default}, not {cwd}. Export FACTORY_ROOT={cwd} for this repository.",
        file=sys.stderr,
    )


def cmd_init(args: argparse.Namespace) -> int:
    _warn_missing_tests_dir(
        args.mode,
        getattr(args, "src_dir", None),
        getattr(args, "tests_dir", None),
    )
    _warn_default_project_root(args.mode)
    run_dir, state, event = init_run(
        args.run_id,
        args.mode,
        root=_runs_root(args),
        force=args.force,
        idea=args.idea,
        autonomy_level=getattr(args, "autonomy_level", "strict"),
        artifact_paths=_artifact_paths_from_args(args),
    )
    if args.json:
        _print_json({"run_dir": str(run_dir), "state": state, "event": event})
    else:
        print(f"INIT_OK: {run_dir} mode={state['mode']} stage={state['current_stage']} event={event['event_id']}")
    return 0


def register(sub: argparse._SubParsersAction) -> None:
    parser = sub.add_parser("init", help="create a new isolated run")
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--mode", default="nano", choices=["nano", "standard", "enterprise", "brownfield"])
    parser.add_argument("--runs-root")
    parser.add_argument("--force", action="store_true", help="archive an existing run and start over")
    parser.add_argument("--idea", help="one-paragraph product idea handed to the intake stage")
    parser.add_argument(
        "--src-dir",
        help="run-relative path for product_src (useful in brownfield mode, e.g. src)",
    )
    parser.add_argument(
        "--tests-dir",
        help="run-relative path for product_tests (useful in brownfield mode, e.g. tests)",
    )
    parser.add_argument(
        "--autonomy-level",
        default="strict",
        choices=["strict", "balanced", "aggressive"],
        help="attempt-limit multiplier frozen in state.json: strict x1 (default), "
        "balanced x2, aggressive x3 (nano only); human gates unchanged",
    )
    parser.add_argument("--json", action="store_true")
    parser.set_defaults(func=cmd_init)
