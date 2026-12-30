#!/usr/bin/env python3
"""Permanent post-audit safety invariants for the `factory/` package.

Rules:
1. A path that went through `.resolve()` must not be passed to
   `write_bytes_nofollow` in the same function scope.
2. `errors="replace"` / `errors='replace'` is forbidden in `factory/`.
3. Every `subprocess.run(...)` call in `factory/` passes a `timeout=` keyword.

Prints `path:line: message` for every violation and exits 1 if any are found.
Run from anywhere; the default root is the parent of this script's directory.
"""
from __future__ import annotations

import argparse
import ast
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REPLACE_RE = re.compile(r"errors\s*=\s*[\"']replace[\"']")


def _python_files(root: Path) -> list[Path]:
    base = root / "factory"
    if not base.is_dir():
        return []
    files = []
    for path in sorted(base.rglob("*.py")):
        rel = path.relative_to(root)
        if "fixtures" in rel.parts or "__pycache__" in rel.parts:
            continue
        files.append(path)
    return files


def _has_resolve(node: ast.AST) -> bool:
    for child in ast.walk(node):
        if (
            isinstance(child, ast.Call)
            and isinstance(child.func, ast.Attribute)
            and child.func.attr == "resolve"
        ):
            return True
    return False


def _resolved_names(func: ast.FunctionDef | ast.AsyncFunctionDef) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(func):
        if isinstance(node, ast.Assign) and _has_resolve(node.value):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    names.add(target.id)
        elif (
            isinstance(node, ast.AnnAssign)
            and node.value is not None
            and _has_resolve(node.value)
            and isinstance(node.target, ast.Name)
        ):
            names.add(node.target.id)
    return names


def _check_resolved_write(tree: ast.AST, rel: str) -> list[str]:
    errors: list[str] = []
    for func in ast.walk(tree):
        if not isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        resolved = _resolved_names(func)
        for node in ast.walk(func):
            if not isinstance(node, ast.Call) or not node.args:
                continue
            callee = node.func
            name = callee.id if isinstance(callee, ast.Name) else (
                callee.attr if isinstance(callee, ast.Attribute) else None
            )
            if name != "write_bytes_nofollow":
                continue
            path_arg = node.args[0]
            if _has_resolve(path_arg) or any(
                isinstance(child, ast.Name) and child.id in resolved
                for child in ast.walk(path_arg)
            ):
                errors.append(
                    f"{rel}:{node.lineno}: write_bytes_nofollow receives a resolved path"
                )
    return errors


def _check_subprocess_run(tree: ast.AST, rel: str) -> list[str]:
    errors: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        callee = node.func
        if not (
            isinstance(callee, ast.Attribute)
            and callee.attr == "run"
            and isinstance(callee.value, ast.Name)
            and callee.value.id == "subprocess"
        ):
            continue
        if not any(keyword.arg == "timeout" for keyword in node.keywords):
            errors.append(f"{rel}:{node.lineno}: subprocess.run without timeout=")
    return errors


def check(root: Path) -> list[str]:
    errors: list[str] = []
    for path in _python_files(root):
        rel = path.relative_to(root).as_posix()
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            errors.append(f"{rel}:1: cannot read: {exc}")
            continue
        for lineno, line in enumerate(text.splitlines(), 1):
            if REPLACE_RE.search(line):
                errors.append(f"{rel}:{lineno}: errors='replace' is forbidden in factory/")
        try:
            tree = ast.parse(text, filename=rel)
        except SyntaxError as exc:
            errors.append(f"{rel}:{exc.lineno}: syntax error: {exc.msg}")
            continue
        errors.extend(_check_resolved_write(tree, rel))
        errors.extend(_check_subprocess_run(tree, rel))
    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check post-audit safety invariants.")
    parser.add_argument(
        "root",
        nargs="?",
        default=str(ROOT),
        help="repository root (default: parent of scripts/)",
    )
    args = parser.parse_args(argv)
    root = Path(args.root).resolve()
    errors = check(root)
    if errors:
        for error in errors:
            print(error)
        print(f"safety invariants: {len(errors)} violation(s)", file=sys.stderr)
        return 1
    print("safety invariants OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
