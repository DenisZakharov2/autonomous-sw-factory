#!/usr/bin/env python3
"""Sync check/fix between examples/nano-todo and factory/runtime/fixtures/nano.

Usage:
  python scripts/sync_nano_fixture.py --check    # exit 1 if differences found
  python scripts/sync_nano_fixture.py --fix      # copy missing files from examples to fixture
"""
from __future__ import annotations

import argparse
import contextlib
import filecmp
import json
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EXAMPLES = ROOT / "examples" / "nano-todo"
FIXTURE = ROOT / "factory" / "runtime" / "fixtures" / "nano"

# Files/dirs that are intentionally different and should be ignored
IGNORE_PATTERNS = {
    "blackbox.jsonl",
    "blackbox.lock",
    "state.json",
    "AUDIT_TRAIL.md",
    "runtime",
    "backups",
    "__pycache__",
    "*.pyc",
}

# Artifacts that are generated during a run and should NOT be synced from examples
# These are directory prefixes or exact paths relative to the run root
GENERATED_ARTIFACTS = {
    "artifacts/verification",  # verification reports
    "blackbox.jsonl",
    "blackbox.lock",
    "state.json",
    "AUDIT_TRAIL.md",
    "runtime",
    "backups",
}

# Exact file names that are generated and should not be synced
GENERATED_FILES = {
    "metrics.json",
}


def is_generated_artifact(rel: str) -> bool:
    """True for run-generated files (verification reports, control plane, metrics)."""
    parts = Path(rel).parts
    if len(parts) >= 3 and parts[0] == "tasks" and parts[2] == "verification":
        return True
    if Path(rel).name in GENERATED_FILES:
        return True
    return any(rel == gen or rel.startswith(gen + "/") for gen in GENERATED_ARTIFACTS)


def should_ignore(rel_path: str) -> bool:
    """Check if a relative path should be ignored."""
    import fnmatch
    if "__pycache__" in Path(rel_path).parts:
        return True
    for pattern in IGNORE_PATTERNS:
        if fnmatch.fnmatch(rel_path, pattern):
            return True
        # Also match directory prefixes
        if pattern.endswith("*"):
            prefix = pattern[:-1]
            if rel_path == prefix or rel_path.startswith(prefix):
                return True
        else:
            if rel_path == pattern or rel_path.startswith(pattern + "/"):
                return True
    return False


def collect_files(root: Path) -> dict[str, Path]:
    """Collect regular files under root, skipping symlinks."""
    files = {}
    for p in root.rglob("*"):
        if p.is_symlink() or not p.is_file():
            continue
        rel = p.relative_to(root).as_posix()
        if not should_ignore(rel):
            files[rel] = p
    return files


def _contained_path(root: Path, rel: str) -> Path | None:
    """A path under root that crosses no symlink; None otherwise."""
    candidate = root / rel
    current = root
    for part in Path(rel).parts:
        current = current / part
        if current.is_symlink():
            return None
    try:
        resolved = candidate.resolve()
    except OSError:
        return None
    if not resolved.is_relative_to(root.resolve()):
        return None
    return resolved


def _files_differ(e_path: Path, f_path: Path) -> tuple[bool, str]:
    """(differs, label): parsed JSON equality when possible, bytes otherwise."""
    if e_path.suffix == ".json":
        try:
            e_data = json.loads(e_path.read_text(encoding="utf-8"))
            f_data = json.loads(f_path.read_text(encoding="utf-8"))
            return e_data != f_data, "JSON content differs"
        except (json.JSONDecodeError, UnicodeDecodeError, OSError):
            pass
        try:
            return not filecmp.cmp(e_path, f_path, shallow=False), "Binary content differs"
        except OSError:
            return True, "Binary content differs"
    try:
        return not filecmp.cmp(e_path, f_path, shallow=False), "Content differs"
    except OSError:
        return True, "Content differs"


def compare_files(examples_root: Path, fixture_root: Path, rel: str) -> list[str]:
    """Compare a single file, return list of difference descriptions."""
    diffs = []
    e_path = examples_root / rel
    f_path = fixture_root / rel

    if not e_path.exists():
        diffs.append(f"Only in fixture: {rel}")
        return diffs

    if not f_path.exists():
        diffs.append(f"Only in examples: {rel}")
        return diffs

    differs, label = _files_differ(e_path, f_path)
    if differs:
        diffs.append(f"{label}: {rel}")

    return diffs


def main() -> int:  # noqa: C901
    parser = argparse.ArgumentParser(description="Sync nano fixtures")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--check", action="store_true", help="Check for differences, exit 1 if found")
    group.add_argument("--fix", action="store_true", help="Copy missing files from examples to fixture")
    parser.add_argument("--verbose", "-v", action="store_true", help="Verbose output")
    args = parser.parse_args()

    if not EXAMPLES.exists():
        print(f"ERROR: Examples directory not found: {EXAMPLES}", file=sys.stderr)
        return 2
    if not FIXTURE.exists():
        print(f"ERROR: Fixture directory not found: {FIXTURE}", file=sys.stderr)
        return 2

    example_files = collect_files(EXAMPLES)
    fixture_files = collect_files(FIXTURE)

    all_rels = set(example_files.keys()) | set(fixture_files.keys())
    diffs = []

    for rel in sorted(all_rels):
        if rel in example_files and rel in fixture_files:
            # --fix never updates generated artifacts, so --check must not
            # report their drift either (B8-M-04).
            if is_generated_artifact(rel):
                continue
            diffs.extend(compare_files(EXAMPLES, FIXTURE, rel))
        elif rel in example_files:
            if not is_generated_artifact(rel):
                diffs.append(f"Missing in fixture: {rel}")
        else:
            diffs.append(f"Extra in fixture (not in examples): {rel}")

    if args.verbose or diffs:
        for d in diffs:
            print(d)

    if args.check:
        if diffs:
            print(f"\nFAIL: {len(diffs)} difference(s) found", file=sys.stderr)
            return 1
        print("OK: fixtures are in sync")
        return 0

    if args.fix:
        copied = 0
        updated = 0
        removed = 0
        for rel in sorted(all_rels):
            if rel in example_files and rel not in fixture_files:
                if is_generated_artifact(rel):
                    if args.verbose:
                        print(f"Skipping generated artifact: {rel}")
                    continue
                src = _contained_path(EXAMPLES, rel)
                dst = _contained_path(FIXTURE, rel)
                if src is None or dst is None or not src.is_file():
                    continue
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
                print(f"Copied: {rel}")
                copied += 1
            elif rel in example_files and rel in fixture_files:
                # Update files that differ (but skip generated artifacts)
                if is_generated_artifact(rel):
                    continue
                e_path = _contained_path(EXAMPLES, rel)
                f_path = _contained_path(FIXTURE, rel)
                if e_path is None or f_path is None or not f_path.is_file():
                    continue
                differ, _label = _files_differ(e_path, f_path)
                if differ:
                    shutil.copy2(e_path, f_path)
                    print(f"Updated: {rel}")
                    updated += 1
            else:
                # Extra file in the fixture (not in examples): delete it so
                # --fix converges instead of leaving the drift in place.
                target = _contained_path(FIXTURE, rel)
                if target is None:
                    continue
                target.unlink(missing_ok=True)
                print(f"Removed: {rel}")
                removed += 1
        for directory in sorted(
            (path for path in FIXTURE.rglob("*") if path.is_dir()),
            key=lambda path: len(path.parts),
            reverse=True,
        ):
            with contextlib.suppress(OSError):
                directory.rmdir()
        print(f"Fixed: {copied} file(s) copied, {updated} file(s) updated, {removed} file(s) removed")
        return 0

    return 0


if __name__ == "__main__":
    sys.exit(main())