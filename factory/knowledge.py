"""Knowledge base: searchable lessons-learned from previous runs (task 2.4).

Each completed run records `artifacts/lessons-learned.md` (template sections
"Что сработало" / "Что улучшить"). This module indexes those bullets into a
JSONL index and searches them with the same BM25 machinery as the repository
RAG (`factory/retrieval.py`) — one ranking implementation, two corpora. The
repo index deliberately excludes `runs/`; the knowledge corpus is exactly
those run artifacts. Read-only over runs: scanning never writes into a run.

Index location mirrors the RAG cache (`~/.cache/factory/knowledge/`) so no
generated file lands in the repository. `search_lessons` builds the index on
first use when it is missing; `build_knowledge_index` rebuilds it explicitly.
"""
from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from pathlib import Path
from typing import Any

from .journal import _locked
from .paths import runs_root as default_runs_root
from .paths import write_bytes_nofollow
from .retrieval import _bm25_scores, _tokenize

DEFAULT_INDEX_PATH = Path.home() / ".cache" / "factory" / "knowledge" / "index.jsonl"
LESSONS_NAME = "lessons-learned.md"

# Template sections (`factory/templates/lessons-learned.tmpl`): the numbered
# prefix is the stable part, the wording may evolve.
_SECTIONS = (("## 1.", "worked"), ("## 2.", "improve"))


def parse_lessons(text: str, run_id: str, rel_path: str) -> list[dict[str, Any]]:
    """Bullet entries of one lessons-learned.md, section by section."""
    entries: list[dict[str, Any]] = []
    section = ""
    heading = ""
    in_fence = False
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("```") or line.startswith("~~~"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        if line.startswith("## "):
            heading = line
            section = next((name for prefix, name in _SECTIONS if line.startswith(prefix)), "")
            continue
        if section and line[:1] in {"-", "*"}:
            bullet = line.lstrip("-* \t").strip().strip("`").strip()
            if bullet:
                entries.append(
                    {
                        "run_id": run_id,
                        "section": section,
                        "heading": heading,
                        "text": bullet,
                        "path": rel_path,
                    }
                )
    return entries


def collect_entries(base: Path) -> tuple[list[dict[str, Any]], int]:
    """Scan `<base>/*/artifacts/lessons-learned.md`; return (entries, runs scanned)."""
    entries: list[dict[str, Any]] = []
    scanned = 0
    if not base.is_dir():
        return entries, scanned
    for run_dir in sorted(
        entry
        for entry in base.iterdir()
        if entry.is_dir() and not entry.is_symlink()
    ):
        artifacts_dir = run_dir / "artifacts"
        if artifacts_dir.is_symlink():
            continue
        lessons = artifacts_dir / LESSONS_NAME
        if lessons.is_symlink() or not lessons.is_file():
            continue
        scanned += 1
        try:
            text = lessons.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        rel = f"{run_dir.name}/artifacts/{LESSONS_NAME}"
        entries.extend(parse_lessons(text, run_dir.name, rel))
    return entries, scanned


def _meta_path(target: Path) -> Path:
    return target.with_name(target.name + ".meta.json")


def _read_meta(target: Path) -> dict[str, Any] | None:
    path = _meta_path(target)
    if path.is_symlink():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _lessons_stamp(base: Path) -> str:
    """Fingerprint of every lessons-learned.md under the runs root."""
    stamps: list[str] = []
    if base.is_dir():
        try:
            entries = sorted(base.iterdir(), key=lambda item: item.name)
        except OSError:
            entries = []
        for run_dir in entries:
            if run_dir.is_symlink() or not run_dir.is_dir():
                continue
            artifacts_dir = run_dir / "artifacts"
            if artifacts_dir.is_symlink():
                continue
            lessons = artifacts_dir / LESSONS_NAME
            if lessons.is_symlink() or not lessons.is_file():
                continue
            try:
                stamp = lessons.stat()
            except OSError:
                continue
            stamps.append(
                f"{run_dir.name}:{stamp.st_mtime_ns}:{stamp.st_size}:{stamp.st_ino}"
            )
    return hashlib.sha256("|".join(stamps).encode("utf-8")).hexdigest()


def _write_index(target: Path, payload: str, root: Path) -> None:
    meta_text = json.dumps(
        {"root": str(root.resolve()), "lessons": _lessons_stamp(root)}, sort_keys=True
    ) + "\n"
    lock_path = target.with_name(target.name + ".lock")
    with _locked(lock_path):
        write_bytes_nofollow(target, payload.encode("utf-8"), append=False)
        write_bytes_nofollow(_meta_path(target), meta_text.encode("utf-8"), append=False)


def build_knowledge_index(
    root: str | Path | None = None, index_path: str | Path | None = None
) -> dict[str, Any]:
    """(Re)build the JSONL index from all runs under the runs root."""
    base = default_runs_root(root)
    target = Path(index_path).expanduser() if index_path is not None else DEFAULT_INDEX_PATH
    entries, scanned = collect_entries(base)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = "".join(
        json.dumps(entry, ensure_ascii=False, sort_keys=True) + "\n" for entry in entries
    )
    _write_index(target, payload, base)
    return {"runs": scanned, "entries": len(entries), "index_path": str(target)}


def _load_entries(index_path: Path) -> list[dict[str, Any]]:
    if index_path.is_symlink():
        return []
    try:
        text = index_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return []
    entries: list[dict[str, Any]] = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue  # a torn last line must not kill search for the rest
        if isinstance(record, dict) and record.get("text"):
            entries.append(record)
    return entries


def search_lessons(
    query: str,
    *,
    root: str | Path | None = None,
    index_path: str | Path | None = None,
    k: int = 5,
) -> list[dict[str, Any]]:
    """Top-k lessons matching the query (BM25, same ranking as repo RAG)."""
    if k <= 0:
        return []
    target = Path(index_path).expanduser() if index_path is not None else DEFAULT_INDEX_PATH
    base = default_runs_root(root)
    meta = _read_meta(target)
    if (
        not target.is_file()
        or target.is_symlink()
        or meta is None
        or meta.get("root") != str(base.resolve())
        or meta.get("lessons") != _lessons_stamp(base)
    ):
        build_knowledge_index(base, target)
    entries = _load_entries(target)
    if not entries:
        return []
    chunks = [
        {"tokens": _tokenize(str(entry.get("text", "")))} for entry in entries
    ]
    df: dict[str, int] = defaultdict(int)
    for chunk in chunks:
        for token in set(chunk["tokens"]):
            df[token] += 1
    avgdl = sum(len(c["tokens"]) for c in chunks) / len(chunks) if chunks else 0.0
    doc_lens = [len(c["tokens"]) for c in chunks]
    scores = _bm25_scores(_tokenize(query), chunks, dict(df), avgdl, doc_lens)
    ranked = sorted(range(len(entries)), key=lambda i: scores[i], reverse=True)
    results: list[dict[str, Any]] = []
    for i in ranked[:k]:
        if scores[i] <= 0:
            continue
        entry = entries[i]
        results.append(
            {
                "run_id": entry.get("run_id"),
                "section": entry.get("section"),
                "heading": entry.get("heading"),
                "text": entry.get("text"),
                "path": entry.get("path"),
                "score": round(scores[i], 4),
            }
        )
    return results
