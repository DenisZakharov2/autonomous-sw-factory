#!/usr/bin/env python3
"""Text and version hygiene check for the repository's Markdown and source files.

Checks:
- stray CJK / Devanagari / Arabic characters in Markdown and source code;
- mixed Cyrillic-Latin tokens (homoglyphs such as `Сnapshot`) in Markdown;
- broken relative Markdown links outside fenced code blocks;
- the version in VERSION matches README.md, README.en.md, DESIGN.md, docs/quickstart.md,
  docs/runtime.md, PROJECT_STATUS.md and HANDOFF.md.

Prints `path:line: message` for every violation and exits 1 if any are found.
Run from anywhere; the default root is the parent of this script's directory.
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

SKIP_DIRS = {
    ".git",
    ".venv",
    "venv",
    "build",
    "dist",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "node_modules",
    "runs",
}

# CJK (Han, kana, Hangul), Devanagari and Arabic blocks.
_STRAY_RANGES = (
    ("CJK", "\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af"),
    ("Devanagari", "\u0900-\u097f"),
    ("Arabic", "\u0600-\u06ff\u0750-\u077f\u08a0-\u08ff"),
)
STRAY_RE = re.compile("[" + "".join(ranges for _, ranges in _STRAY_RANGES) + "]")
LATIN_RE = re.compile(r"[A-Za-z]")
CYRILLIC_RE = re.compile(r"[\u0400-\u04ff]")
TOKEN_RE = re.compile(r"[A-Za-z\u0400-\u04ff]+")
LINK_RE = re.compile(r"\[[^\]]+\]\(([^)#\s]+)(?:#[^)]*)?\)")
EXTERNAL_SCHEMES = ("http://", "https://", "mailto:", "data:")

VERSION_DECLARATIONS: dict[str, tuple[re.Pattern[str], ...]] = {
    "README.md": (
        re.compile(r"version-(\d+\.\d+\.\d+)-"),
        re.compile(r"Версия\s+(\d+\.\d+\.\d+)"),
    ),
    "README.en.md": (
        re.compile(r"version-(\d+\.\d+\.\d+)-"),
        re.compile(r"Version\s+(\d+\.\d+\.\d+)"),
    ),
    "DESIGN.md": (re.compile(r"v(\d+\.\d+\.\d+)"),),
    "docs/quickstart.md": (re.compile(r"factory\s+(\d+\.\d+\.\d+)"),),
    "docs/runtime.md": (re.compile(r"версии\s+`(\d+\.\d+\.\d+)`"),),
    "PROJECT_STATUS.md": (re.compile(r"Версия:\*\*\s*(\d+\.\d+\.\d+)"),),
    "HANDOFF.md": (re.compile(r"Версия репозитория:\*\*\s*(\d+\.\d+\.\d+)"),),
}


def markdown_files(root: Path) -> list[Path]:
    files = []
    for path in root.rglob("*.md"):
        rel = path.relative_to(root)
        if SKIP_DIRS & set(rel.parts):
            continue
        files.append(path)
    return sorted(files)


SOURCE_SUFFIXES = {".py", ".js", ".html", ".yaml", ".yml"}


def source_files(root: Path) -> list[Path]:
    files = []
    for base in (root / "factory", root / "scripts"):
        if not base.is_dir():
            continue
        for path in base.rglob("*"):
            if path.suffix not in SOURCE_SUFFIXES or not path.is_file():
                continue
            rel = path.relative_to(root)
            if SKIP_DIRS & set(rel.parts):
                continue
            files.append(path)
    return sorted(files)


def check_source(path: Path, root: Path) -> list[str]:
    rel = path.relative_to(root).as_posix()
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return [f"{rel}:1: cannot read as UTF-8: {exc}"]
    errors: list[str] = []
    for lineno, line in enumerate(text.splitlines(), 1):
        for match in STRAY_RE.finditer(line):
            char = match.group()
            errors.append(
                f"{rel}:{lineno}: stray {_stray_name(char)} character "
                f"{char!r} (U+{ord(char):04X})"
            )
    return errors


def _stray_name(char: str) -> str:
    for name, ranges in _STRAY_RANGES:
        if re.fullmatch(f"[{ranges}]", char):
            return name
    return "stray script"


def check_markdown(path: Path, root: Path) -> list[str]:
    rel = path.relative_to(root).as_posix()
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return [f"{rel}:1: cannot read as UTF-8: {exc}"]
    errors: list[str] = []
    for lineno, line in enumerate(text.splitlines(), 1):
        for match in STRAY_RE.finditer(line):
            char = match.group()
            errors.append(
                f"{rel}:{lineno}: stray {_stray_name(char)} character "
                f"{char!r} (U+{ord(char):04X})"
            )
        seen: set[str] = set()
        for match in TOKEN_RE.finditer(line):
            token = match.group()
            if not (LATIN_RE.search(token) and CYRILLIC_RE.search(token)):
                continue
            if token in seen:
                continue
            seen.add(token)
            errors.append(
                f"{rel}:{lineno}: mixed Cyrillic/Latin token {token!r} "
                "(possible homoglyph)"
            )
    errors.extend(_link_errors(path, root, text, rel))
    return errors


def _link_errors(path: Path, root: Path, text: str, rel: str) -> list[str]:
    errors: list[str] = []
    in_fence = False
    for lineno, line in enumerate(text.splitlines(), 1):
        stripped = line.lstrip()
        if stripped.startswith(("```", "~~~")):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        # A link-shaped example in inline code is prose, not a link.
        cleaned = re.sub(r"`[^`\n]*`", "", line)
        for match in LINK_RE.finditer(cleaned):
            target = match.group(1)
            if target.startswith(EXTERNAL_SCHEMES):
                continue
            if target.startswith("/"):
                resolved = (root / target.lstrip("/")).resolve()
            else:
                resolved = (path.parent / target).resolve()
            if not resolved.is_relative_to(root.resolve()):
                errors.append(
                    f"{rel}:{lineno}: markdown link escapes the repository: {target!r}"
                )
            elif not resolved.exists():
                errors.append(
                    f"{rel}:{lineno}: broken relative markdown link {target!r}"
                )
    return errors


def check_versions(root: Path) -> list[str]:
    version_file = root / "VERSION"
    try:
        expected = version_file.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError) as exc:
        return [f"VERSION:1: {exc}"]
    if not re.fullmatch(r"\d+\.\d+\.\d+", expected):
        return [f"VERSION:1: invalid version {expected!r}"]
    errors: list[str] = []
    for name, patterns in VERSION_DECLARATIONS.items():
        path = root / name
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            errors.append(f"{name}:1: {exc}")
            continue
        found = False
        for lineno, line in enumerate(text.splitlines(), 1):
            for pattern in patterns:
                for match in pattern.finditer(line):
                    found = True
                    declared = match.group(1)
                    if declared != expected:
                        errors.append(
                            f"{name}:{lineno}: declared version {declared} "
                            f"does not match VERSION {expected}"
                        )
        if not found:
            errors.append(
                f"{name}:1: version declaration not found (expected {expected})"
            )
    return errors


def main(argv: list[str] | None = None) -> int:
    # Windows consoles default to a legacy code page; violations may contain
    # CJK, Arabic or Cyrillic characters, so pin UTF-8 on both streams.
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:  # noqa: SIM105
                reconfigure(encoding="utf-8")
            except (OSError, ValueError):  # pragma: no cover - exotic stream
                pass
    parser = argparse.ArgumentParser(description="Check Markdown text and version hygiene.")
    parser.add_argument(
        "root",
        nargs="?",
        default=str(ROOT),
        help="repository root (default: parent of scripts/)",
    )
    args = parser.parse_args(argv)
    root = Path(args.root).resolve()
    files = markdown_files(root)
    sources = source_files(root)
    errors: list[str] = []
    for path in files:
        errors.extend(check_markdown(path, root))
    for path in sources:
        errors.extend(check_source(path, root))
    errors.extend(check_versions(root))
    if errors:
        for error in errors:
            print(error)
        print(f"text hygiene: {len(errors)} issue(s) found", file=sys.stderr)
        return 1
    try:
        version = (root / "VERSION").read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        version = "unknown"
    print(
        f"text hygiene OK: {len(files)} markdown and {len(sources)} source file(s), "
        f"version {version} consistent"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())