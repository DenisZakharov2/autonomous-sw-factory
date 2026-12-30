"""Pipeline pinning (task 3.2): `factory.lock` with a tree sha256.

The lock pins the pipeline *definition* files — `pipeline.yaml`,
`artifacts.yaml`, `budget.yaml`, `models.yaml` and the `roles/`,
`templates/` and `schemas/` trees — by content hash. Python code is not
pinned (it is tracked by the package version / VCS); budgets and models are
included because they change gate and runtime behaviour, not just prose.

The lock is an operator artifact next to the pipeline
(`factory/factory.lock` by default): a clean tree without one is perfectly
fine — `factory doctor` stays green — but when a lock exists, drift between
it and the files on disk is surfaced by doctor as INV-09 (warning, or error
under `factory doctor --strict-lock`). Regenerate deliberately with
`factory lock generate` after an intentional pipeline change; never
auto-regenerate, or the pin would move with the thing it pins.

Hashes normalise CRLF -> LF (same rule as the skills-lock directory hash),
so a lock written on Linux verifies on a Windows checkout with autocrlf.
Symlinks inside the pinned tree are refused, as in quarantine.
"""
from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import __version__
from .config import PACKAGE_ROOT, load_json, validate_instance
from .errors import ConfigError
from .paths import write_bytes_nofollow

LOCK_NAME = "factory.lock"
LOCK_SCHEMA = "factory-lock.schema.json"

PINNED_ROOT_FILES = ("pipeline.yaml", "artifacts.yaml", "budget.yaml", "models.yaml")
PINNED_DIRS = ("roles", "templates", "schemas")


def default_lock_path(package_root: Path | None = None) -> Path:
    return (package_root or PACKAGE_ROOT) / LOCK_NAME


def pinned_files(package_root: Path) -> list[Path]:  # noqa: C901
    """Every pinned file under `package_root`, sorted by relative posix path."""
    root = Path(package_root)
    found: list[Path] = []
    for name in PINNED_ROOT_FILES:
        path = root / name
        if path.is_symlink():
            raise ConfigError(f"pinned pipeline file is a symlink: {path}")
        if not path.is_file():
            raise ConfigError(f"missing pinned pipeline file: {path}")
        found.append(path)
    for dirname in PINNED_DIRS:
        base = root / dirname
        if base.is_symlink():
            raise ConfigError(f"pinned pipeline directory is a symlink: {base}")
        if base.exists() and not base.is_dir():
            raise ConfigError(f"missing pinned pipeline directory: {base}")
        if not base.is_dir():
            raise ConfigError(f"missing pinned pipeline directory: {base}")
        for path in sorted(base.rglob("*")):
            # Check symlinks and special files BEFORE skipping __pycache__
            if path.is_symlink():
                raise ConfigError(f"pinned pipeline file is a symlink: {path}")
            if not path.is_dir() and not path.is_file():
                raise ConfigError(f"pinned pipeline file is a special file: {path}")
            if "__pycache__" in path.relative_to(root).parts:
                continue
            if path.is_file():
                found.append(path)
    found.sort(key=lambda p: p.relative_to(root).as_posix())
    return found


def _hash_file(path: Path) -> str:
    digest = hashlib.sha256()
    digest.update(path.read_bytes().replace(b"\r\n", b"\n"))
    return digest.hexdigest()


def _tree_hash(files: dict[str, str]) -> str:
    digest = hashlib.sha256()
    for relpath in sorted(files):
        digest.update(relpath.encode("utf-8"))
        digest.update(b"\0")
        digest.update(files[relpath].encode("ascii"))
        digest.update(b"\0")
    return digest.hexdigest()


def build_lock(package_root: Path | None = None) -> dict[str, Any]:
    """Snapshot the pinned files under `package_root` (default: this package)."""
    root = Path(package_root) if package_root is not None else PACKAGE_ROOT
    files = {
        path.relative_to(root).as_posix(): _hash_file(path) for path in pinned_files(root)
    }
    return {
        "schema_version": "1.0.0",
        "factory_version": __version__,
        "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "tree_sha256": _tree_hash(files),
        "files": files,
    }


def write_lock(path: Path, data: dict[str, Any]) -> Path:
    """Validate `data` against the lock schema and write it to `path`."""
    schema = load_json(PACKAGE_ROOT / "schemas" / LOCK_SCHEMA)
    validate_instance(data, schema, str(path))
    raw_path = Path(path).expanduser()
    if ".." in raw_path.parts:
        raise ConfigError(f"lock file path must not contain '..': {raw_path}")
    if raw_path.is_symlink():
        raise ConfigError(f"lock file must not be a symlink: {raw_path}")
    # Build absolute path without resolving symlinks
    abs_path = Path(os.path.abspath(raw_path))
    abs_path.parent.mkdir(parents=True, exist_ok=True)
    content = (json.dumps(data, indent=2, ensure_ascii=False, sort_keys=True) + "\n").encode(
        "utf-8"
    )
    write_bytes_nofollow(abs_path, content, append=False)
    return abs_path


def load_lock(path: Path) -> dict[str, Any]:
    schema = load_json(PACKAGE_ROOT / "schemas" / LOCK_SCHEMA)
    raw_path = Path(path).expanduser()
    if ".." in raw_path.parts:
        raise ConfigError(f"lock file path must not contain '..': {raw_path}")
    if raw_path.is_symlink():
        raise ConfigError(f"lock file must not be a symlink: {raw_path}")
    data = load_json(raw_path)
    validate_instance(data, schema, str(raw_path))
    if not isinstance(data, dict):
        raise ConfigError(f"{raw_path} must contain a mapping")
    return data


def check_lock(
    package_root: Path | None = None, lock_path: Path | None = None
) -> dict[str, Any]:
    """Compare the lock on disk with the pinned files as they are now.

    Returns `{status, problems, lock_path, tree_sha256}` where status is one
    of `absent` (no lock file — nothing to pin against), `ok`, `mismatch`
    (per-file problems listed as `changed:`/`added:`/`removed:`), or
    `invalid` (unreadable or schema-breaking lock).
    """
    root = Path(package_root) if package_root is not None else PACKAGE_ROOT
    raw_path = Path(lock_path).expanduser() if lock_path is not None else default_lock_path(root)
    result: dict[str, Any] = {
        "status": "absent",
        "problems": [],
        "lock_path": str(raw_path),
        "tree_sha256": None,
    }
    if raw_path.is_symlink():
        result["status"] = "invalid"
        result["problems"] = [f"invalid lock: {raw_path} must not be a symlink"]
        return result
    path = raw_path
    if not path.exists():
        return result
    try:
        locked = load_lock(path)
        current = build_lock(root)
    except (ConfigError, OSError) as exc:
        result["status"] = "invalid"
        result["problems"] = [f"invalid lock: {exc}"]
        return result
    result["tree_sha256"] = locked.get("tree_sha256")
    locked_files: dict[str, str] = locked.get("files") or {}
    current_files: dict[str, str] = current["files"]
    problems: list[str] = []
    for relpath in sorted(set(locked_files) | set(current_files)):
        if relpath not in current_files:
            problems.append(f"removed: {relpath}")
        elif relpath not in locked_files:
            problems.append(f"added: {relpath}")
        elif locked_files[relpath] != current_files[relpath]:
            problems.append(f"changed: {relpath}")
    if locked.get("tree_sha256") != current["tree_sha256"] and not problems:
        problems.append("tree_sha256 mismatch (lock contents are inconsistent)")
    result["status"] = "mismatch" if problems else "ok"
    result["problems"] = problems
    return result
