"""RAG index of the factory repository for role context.

Indexes tracked repository files (.py, .md, .yaml, .toml) and returns
relevant chunks for a text query. BM25 on the standard library — no
external dependencies and no network access.

The index lives outside the repository (~/.cache/factory/index) so it does
not pollute git or collide with runs/ and examples/.
"""

from __future__ import annotations

import json
import math
import re
import subprocess
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .config import PACKAGE_ROOT
from .journal import _locked
from .paths import _read_utf8, write_bytes_nofollow

INDEX_DIR = Path.home() / ".cache" / "factory" / "index"
INDEX_VERSION = 1

EXCLUDED_DIRS = {
    ".git",
    "__pycache__",
    ".venv",
    "node_modules",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    "runs",
    "examples",
    ".archive",
}
INDEXED_EXTENSIONS = {".py", ".md", ".yaml", ".yml", ".toml"}

CHUNK_CHARS = 1200
CHUNK_OVERLAP = 200
TOP_K_DEFAULT = 5


@dataclass
class Chunk:
    path: str
    start_line: int
    end_line: int
    text: str
    tokens: list[str] = field(default_factory=list)
    score: float = 0.0


def _tokenize(text: str) -> list[str]:
    """Split text into tokens: letters (including Cyrillic), digits, underscore."""
    return re.findall(r"[a-zа-яё0-9_]+", text.lower())


def _tracked_files(root: Path) -> list[Path]:
    """Tracked files from `git ls-files` (the repository is local)."""
    try:
        out = subprocess.run(
            ["git", "ls-files"],  # noqa: S607
            cwd=root,
            capture_output=True,
            text=True,
            check=True,
            timeout=60,
        )
    except (subprocess.CalledProcessError, FileNotFoundError, OSError, subprocess.TimeoutExpired):
        return []
    files: list[Path] = []
    root_resolved = root.resolve()
    for line in out.stdout.splitlines():
        if not line.strip():
            continue
        p = root / line
        if p.is_symlink() or not p.is_file():
            continue
        try:
            resolved = p.resolve()
        except OSError:
            continue
        if not resolved.is_relative_to(root_resolved):
            continue
        if p.suffix.lower() not in INDEXED_EXTENSIONS:
            continue
        parts = set(p.relative_to(root).parts)
        if parts & EXCLUDED_DIRS:
            continue
        files.append(p)
    return files


def _chunk_windows(
    text: str, size: int = CHUNK_CHARS, overlap: int = CHUNK_OVERLAP
) -> list[tuple[int, int, str]]:
    """Chunk text by size with overlap; each window carries exact 1-based lines."""
    lines = text.splitlines(keepends=True)
    windows: list[tuple[int, int, str]] = []
    current: list[tuple[int, str]] = []
    current_len = 0
    for number, line in enumerate(lines, start=1):
        line_len = len(line)
        if current_len + line_len > size and current:
            windows.append(_window(current))
            keep: list[tuple[int, str]] = []
            keep_len = 0
            for prev_number, prev in reversed(current):
                if keep_len + len(prev) > overlap:
                    break
                keep.insert(0, (prev_number, prev))
                keep_len += len(prev)
            current = keep
            current_len = keep_len
        current.append((number, line))
        current_len += line_len
    if current:
        windows.append(_window(current))
    return windows


def _window(items: list[tuple[int, str]]) -> tuple[int, int, str]:
    text = "".join(line for _, line in items)
    start = items[0][0]
    body = text[:-1] if text.endswith("\n") else text
    return start, start + body.count("\n"), text


def _chunk_text(text: str, size: int = CHUNK_CHARS, overlap: int = CHUNK_OVERLAP) -> list[str]:
    """Split text into overlapping size-bounded chunks without breaking lines."""
    return [piece for _, _, piece in _chunk_windows(text, size=size, overlap=overlap)]


def build_index(root: Path | None = None, index_dir: Path | None = None) -> dict[str, Any]:
    """Build the BM25 index of the repository's tracked files."""
    root = root or PACKAGE_ROOT.parent
    index_dir = index_dir or INDEX_DIR
    index_dir.mkdir(parents=True, exist_ok=True)

    files = _tracked_files(root)
    chunks: list[Chunk] = []
    for path in files:
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        rel = str(path.relative_to(root))
        for start_line, end_line, piece in _chunk_windows(text):
            tokens = _tokenize(piece)
            chunks.append(
                Chunk(
                    path=rel,
                    start_line=start_line,
                    end_line=end_line,
                    text=piece,
                    tokens=tokens,
                )
            )

    N = len(chunks)
    df: dict[str, int] = defaultdict(int)
    for ch in chunks:
        seen = set(ch.tokens)
        for t in seen:
            df[t] += 1
    avgdl = sum(len(ch.tokens) for ch in chunks) / N if N else 0.0
    doc_lens = [len(ch.tokens) for ch in chunks]

    payload: dict[str, Any] = {
        "version": INDEX_VERSION,
        "root": str(root),
        "chunks": [
            {
                "path": ch.path,
                "start_line": ch.start_line,
                "end_line": ch.end_line,
                "text": ch.text,
                "tokens": ch.tokens,
            }
            for ch in chunks
        ],
        "df": dict(df),
        "avgdl": avgdl,
        "doc_lens": doc_lens,
    }
    payload_text = json.dumps(payload, ensure_ascii=False)
    target = index_dir / "index.json"
    with _locked(target.with_name(target.name + ".lock")):
        write_bytes_nofollow(target, payload_text.encode("utf-8"), append=False)
    return {
        "files": len(files),
        "chunks": N,
        "index_dir": str(index_dir),
    }


def _load(index_dir: Path | None = None) -> dict[str, Any]:
    index_dir = index_dir or INDEX_DIR
    path = index_dir / "index.json"
    if path.is_symlink():
        raise ValueError(f"index file must not be a symlink: {path}")
    text, error = _read_utf8(path)
    if text is None:
        raise ValueError(f"cannot read index {path}: {error}")
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"invalid JSON in index {path}: {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("chunks"), list):
        raise ValueError(f"index {path} has an unexpected shape")
    return data


def _bm25_scores(
    query_tokens: list[str],
    chunks: list[dict[str, Any]],
    df: dict[str, int],
    avgdl: float,
    doc_lens: list[int],
    k1: float = 1.5,
    b: float = 0.75,
) -> list[float]:
    N = len(chunks)
    scores = [0.0] * N
    # Per-chunk term frequencies for O(1) lookup instead of O(T) .count() calls
    chunk_tfs = [Counter(ch["tokens"]) for ch in chunks]
    for qt in query_tokens:
        nqi = df.get(qt, 0)
        if nqi == 0:
            continue
        idf = math.log((N - nqi + 0.5) / (nqi + 0.5) + 1.0)
        for i in range(N):
            tf = chunk_tfs[i].get(qt, 0)
            if tf == 0:
                continue
            dl = doc_lens[i] if i < len(doc_lens) else len(chunks[i]["tokens"])
            denom = tf + k1 * (1 - b + b * dl / avgdl) if avgdl else tf
            scores[i] += idf * (tf * (k1 + 1)) / denom
    return scores


def retrieve(
    query: str,
    *,
    index_dir: Path | None = None,
    k: int = TOP_K_DEFAULT,
    root: Path | None = None,
) -> list[dict[str, Any]]:
    """Return up to k relevant chunks with paths, line ranges and score."""
    if k <= 0:
        return []
    target_dir = Path(index_dir) if index_dir is not None else INDEX_DIR
    if not (target_dir / "index.json").is_file():
        # No index yet is a normal state: retrieval is optional context, so
        # callers get an empty result instead of a FileNotFoundError.
        return []
    try:
        data = _load(target_dir)
    except (OSError, ValueError):
        # A corrupt or symlinked cache is treated like a missing one:
        # retrieval is optional context and must not crash a run;
        # `factory index --rebuild` is the explicit repair.
        return []
    expected_root = (Path(root) if root is not None else PACKAGE_ROOT.parent).resolve()
    recorded = data.get("root")
    try:
        recorded_root = Path(recorded).resolve() if recorded else None
    except OSError:
        recorded_root = None
    if recorded_root != expected_root and (index_dir is None or root is not None):
        build_index(expected_root, index_dir=index_dir)
        try:
            data = _load(index_dir)
        except (OSError, ValueError):
            return []
    chunks = data["chunks"]
    df = data.get("df", {})
    avgdl = data.get("avgdl", 0.0)
    doc_lens = data.get("doc_lens", [])
    query_tokens = _tokenize(query)
    if not query_tokens or not chunks:
        return []
    scores = _bm25_scores(query_tokens, chunks, df, avgdl, doc_lens)
    ranked = sorted(range(len(chunks)), key=lambda i: scores[i], reverse=True)
    results: list[dict[str, Any]] = []
    for i in ranked[:k]:
        if scores[i] <= 0:
            continue
        ch = chunks[i]
        results.append(
            {
                "path": ch["path"],
                "start_line": ch["start_line"],
                "end_line": ch["end_line"],
                "score": round(scores[i], 4),
                "text": ch["text"],
            }
        )
    return results
