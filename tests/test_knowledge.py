"""Knowledge base (task 2.4): lessons-learned index and BM25 search."""
from __future__ import annotations

import json
from pathlib import Path

from factory.knowledge import build_knowledge_index, search_lessons

ROOT = Path(__file__).resolve().parent.parent


def _lessons(root: Path, run_id: str, worked: list[str], improve: list[str]) -> Path:
    path = root / run_id / "artifacts" / "lessons-learned.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "# Уроки прогона\n\n## 1. Что сработало\n"
        + "".join(f"- {line}\n" for line in worked)
        + "\n## 2. Что улучшить\n"
        + "".join(f"- {line}\n" for line in improve),
        encoding="utf-8",
    )
    return path


def test_search_returns_relevant_lessons_from_previous_runs(tmp_path):
    root = tmp_path / "runs"
    _lessons(root, "run-a", ["кэширование индекса по mtime"], ["нет параллельной блокировки"])
    _lessons(root, "run-b", ["один JSON-файл"], ["блокировка файла при параллельном запуске"])
    index = tmp_path / "knowledge" / "index.jsonl"

    info = build_knowledge_index(root, index)
    assert info["runs"] == 2
    assert info["entries"] == 4
    lines = index.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 4
    assert json.loads(lines[0])["section"] == "worked"

    hits = search_lessons("кэширование mtime", root=root, index_path=index)
    assert hits and hits[0]["run_id"] == "run-a"
    assert hits[0]["section"] == "worked"
    assert hits[0]["score"] > 0

    hits = search_lessons("блокировка файла", root=root, index_path=index)
    assert hits and hits[0]["run_id"] == "run-b"
    assert hits[0]["section"] == "improve"


def test_search_auto_builds_missing_index(tmp_path):
    root = tmp_path / "runs"
    _lessons(root, "run-a", ["кэширование индекса по mtime"], [])
    index = tmp_path / "knowledge" / "index.jsonl"
    assert not index.exists()

    hits = search_lessons("mtime", root=root, index_path=index)
    assert index.is_file()
    assert hits and hits[0]["run_id"] == "run-a"


def test_empty_and_foreign_runs_are_tolerated(tmp_path):
    root = tmp_path / "runs"
    root.mkdir()
    (root / "no-lessons" / "artifacts").mkdir(parents=True)
    (root / "no-lessons" / "artifacts" / "other.md").write_text("# Прочее\n", encoding="utf-8")
    # A directory where the lessons file should be: unreadable, must be skipped.
    (root / "broken" / "artifacts" / "lessons-learned.md").mkdir(parents=True)
    index = tmp_path / "index.jsonl"

    info = build_knowledge_index(root, index)
    assert info["entries"] == 0
    assert search_lessons("что угодно", root=root, index_path=index) == []
    assert search_lessons("что угодно", root=tmp_path / "missing", index_path=index) == []


def test_torn_index_line_does_not_kill_search(tmp_path):
    root = tmp_path / "runs"
    _lessons(root, "run-a", ["кэширование индекса по mtime"], [])
    index = tmp_path / "index.jsonl"
    build_knowledge_index(root, index)
    with index.open("a", encoding="utf-8") as fh:
        fh.write("{broken json\n")

    hits = search_lessons("mtime", root=root, index_path=index)
    assert hits and hits[0]["run_id"] == "run-a"


def test_cli_build_and_search(tmp_path, capsys):
    from factory.cli import main

    root = tmp_path / "runs"
    _lessons(root, "run-a", ["кэширование индекса по mtime"], ["добавить --json вывод"])
    index = tmp_path / "knowledge" / "index.jsonl"

    assert main([
        "knowledge", "build", "--runs-root", str(root), "--index-path", str(index),
    ]) == 0
    info = json.loads(capsys.readouterr().out)
    assert info["entries"] == 2
    assert info["runs"] == 1

    assert main([
        "knowledge", "search", "--query", "mtime", "--runs-root", str(root),
        "--index-path", str(index), "--json",
    ]) == 0
    results = json.loads(capsys.readouterr().out)
    assert results[0]["run_id"] == "run-a"
    assert results[0]["section"] == "worked"


def test_fixture_lessons_are_searchable(tmp_path):
    index = tmp_path / "index.jsonl"
    hits = search_lessons(
        "блокировка файла", root=ROOT / "examples", index_path=index
    )
    assert hits
    assert hits[0]["run_id"] == "nano-todo"
    assert "блокировку" in hits[0]["text"]
