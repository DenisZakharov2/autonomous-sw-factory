"""Tests for scripts/check_text_hygiene.py."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "check_text_hygiene.py"


def _run(root: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(SCRIPT), str(root)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )


def _make_repo(root: Path, version: str = "1.2.3") -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / "VERSION").write_text(f"{version}\n", encoding="utf-8")
    (root / "README.md").write_text(
        f"![Version](https://img.shields.io/badge/version-{version}-blue.svg)\n\n"
        f"**Версия {version}.**\n",
        encoding="utf-8",
    )
    (root / "README.en.md").write_text(
        f"![Version](https://img.shields.io/badge/version-{version}-blue.svg)\n\n"
        f"**Version {version}.**\n",
        encoding="utf-8",
    )
    (root / "DESIGN.md").write_text(
        f"# DESIGN.md — концепция v{version}\n",
        encoding="utf-8",
    )
    (root / "docs").mkdir()
    (root / "docs" / "quickstart.md").write_text(
        f"Ожидаемо: `factory {version}`.\n",
        encoding="utf-8",
    )
    (root / "docs" / "runtime.md").write_text(
        f"версии `{version}`\n",
        encoding="utf-8",
    )
    (root / "PROJECT_STATUS.md").write_text(
        f"**Версия:** {version} (main)\n", encoding="utf-8"
    )
    (root / "HANDOFF.md").write_text(
        f"**Версия репозитория:** {version}\n", encoding="utf-8"
    )


def test_current_repository_passes():
    result = _run(ROOT)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "text hygiene OK" in result.stdout


def test_clean_fixture_passes(tmp_path):
    _make_repo(tmp_path)
    (tmp_path / "docs").mkdir(exist_ok=True)
    (tmp_path / "docs" / "note.md").write_text("# Заметка\n\nОбычный текст.\n", encoding="utf-8")
    result = _run(tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr


def test_stray_scripts_are_reported_with_file_and_line(tmp_path):
    _make_repo(tmp_path)
    (tmp_path / "bad.md").write_text(
        "# Проверка\n\nすべて инварианты\neval-हारнес\nуже ثبت в\n",
        encoding="utf-8",
    )
    result = _run(tmp_path)
    assert result.returncode == 1
    assert "bad.md:3:" in result.stdout
    assert "CJK" in result.stdout
    assert "bad.md:4:" in result.stdout
    assert "Devanagari" in result.stdout
    assert "bad.md:5:" in result.stdout
    assert "Arabic" in result.stdout


def test_mixed_cyrillic_latin_homoglyph_is_reported(tmp_path):
    _make_repo(tmp_path)
    (tmp_path / "bad.md").write_text("Сnapshot готов к проверке\n", encoding="utf-8")
    result = _run(tmp_path)
    assert result.returncode == 1
    assert "bad.md:1:" in result.stdout
    assert "mixed Cyrillic/Latin" in result.stdout
    assert "Сnapshot" in result.stdout


def test_broken_relative_markdown_link_is_reported(tmp_path):
    _make_repo(tmp_path)
    (tmp_path / "docs").mkdir(exist_ok=True)
    (tmp_path / "docs" / "note.md").write_text(
        "[Верх](../README.md)\n\n[Битая](missing.md)\n\n"
        "```\n[в коде](nope.md)\n```\n",
        encoding="utf-8",
    )
    result = _run(tmp_path)
    assert result.returncode == 1
    assert "docs/note.md:3:" in result.stdout
    assert "broken relative markdown link 'missing.md'" in result.stdout
    assert "nope.md" not in result.stdout


def test_version_mismatch_is_reported(tmp_path):
    _make_repo(tmp_path, "1.2.3")
    (tmp_path / "HANDOFF.md").write_text(
        "**Версия репозитория:** 1.2.2\n", encoding="utf-8"
    )
    result = _run(tmp_path)
    assert result.returncode == 1
    assert "HANDOFF.md:1:" in result.stdout
    assert "1.2.2" in result.stdout
    assert "1.2.3" in result.stdout


def test_missing_version_declaration_is_reported(tmp_path):
    _make_repo(tmp_path)
    (tmp_path / "PROJECT_STATUS.md").write_text("# Статус без версии\n", encoding="utf-8")
    result = _run(tmp_path)
    assert result.returncode == 1
    assert "PROJECT_STATUS.md:1:" in result.stdout
    assert "version declaration not found" in result.stdout


def test_relative_link_escaping_the_repository_is_reported(tmp_path):
    repo = tmp_path / "repo"
    _make_repo(repo)
    (tmp_path / "outside.md").write_text("outside\n", encoding="utf-8")
    (repo / "docs").mkdir(exist_ok=True)
    (repo / "docs" / "note.md").write_text(
        "[Outside](../../outside.md)\n\n[Верх](../README.md)\n", encoding="utf-8"
    )
    result = _run(repo)
    assert result.returncode == 1
    assert "markdown link escapes the repository" in result.stdout
    assert "outside.md" in result.stdout
    assert "../README.md" not in result.stdout


def test_non_utf8_version_file_is_reported_without_traceback(tmp_path):
    _make_repo(tmp_path)
    (tmp_path / "VERSION").write_bytes(b"\xff\xfe")
    result = _run(tmp_path)
    assert result.returncode == 1
    assert "Traceback" not in result.stderr + result.stdout
