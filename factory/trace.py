"""Requirement traceability matrix.

A reference in `traceability.json` is `path` or `path::symbol`.  The file part
must exist inside the run; the symbol part must be declared in that file.  The
rule exists because the matrix used to accept `test_x.py::test_that_was_renamed`
as long as `test_x.py` existed, so a run could report coverage 1.0 while every
named test was a fiction (BUG-001 regression caught during real-product eval).
"""
from __future__ import annotations

import ast
import json
import os
import re
from pathlib import Path, PureWindowsPath
from typing import Any

from .artifacts import _acceptance_rows, _row_has_req, artifact_path, extract_req_ids, plan_rows
from .config import load_json, load_run_artifacts, validate_instance
from .errors import ConfigError, RunError
from .paths import _read_utf8

RS_FN_RE = re.compile(
    r"^[ \t]*(?:pub(?:\([^)]*\))?[ \t]+)?(?:async[ \t]+)?fn[ \t]+([A-Za-z_]\w*)[ \t]*[<(]",
    re.MULTILINE,
)
# Accept standard Rust test macros: #[test], #[tokio::test], #[rstest],
# #[async_std::test], #[sqlx::test], #[actix_rt::test], #[wasm_bindgen_test], etc.
RS_TEST_ATTR_RE = re.compile(
    r"^#\[[ \t]*(?:[A-Za-z_][A-Za-z0-9_]*::)*(?:test|rstest|wasm_bindgen_test)(?:[ \t]*\(|[ \t]*\])"
)
RS_ATTR_RE = re.compile(r"^#\[.*\]$")
RS_COMMENT_RE = re.compile(r"^(?://|/\*|\*|\*/)")
GO_FUNC_RE = re.compile(r"^[ \t]*func[ \t]+(?:\([^)]*\)[ \t]+)?([A-Za-z_]\w*)[ \t]*\(", re.MULTILINE)
JS_TS_DECL_RE = re.compile(
    r"(?:^[ \t]*(?:export[ \t]+)?(?:default[ \t]+)?(?:async[ \t]+)?function[ \t]+([A-Za-z_$][\w$]*)[ \t]*\("
    r"|^[ \t]*(?:export[ \t]+)?(?:const|let|var|class)[ \t]+([A-Za-z_$][\w$]*)\b"
    r"|\b(?:test|it|describe)(?:\.only|\.skip)?[ \t]*\([ \t]*['\"`]([^'\"`]+)['\"`])",
    re.MULTILINE,
)
_CODE_TOKEN_RE = re.compile(
    r'"(?:\\.|[^"\\\n])*"'
    r"|'(?:\\.|[^'\\\n])*'"
    r"|`(?:\\.|[^`\\])*`"
    r"|//[^\n]*"
    r"|/\*.*?\*/",
    re.DOTALL,
)
_RUST_CODE_TOKEN_RE = re.compile(
    r'"(?:\\.|[^"\\\n])*"'
    r"|'(?:\\.|[^'\\\n])'"
    r"|//[^\n]*"
    r"|/\*.*?\*/",
    re.DOTALL,
)


def _python_symbols(text: str) -> set[str]:
    """Extract function and class names from Python source using AST."""
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return set()
    symbols: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            symbols.add(node.name)
    return symbols


# Regex fallbacks (kept for SyntaxError fallback and non-Python)
PY_DEF_RE = re.compile(r"^[ \t]*(?:async[ \t]+)?def[ \t]+([A-Za-z_]\w*)[ \t]*\(", re.MULTILINE)
PY_CLASS_RE = re.compile(r"^[ \t]*class[ \t]+([A-Za-z_]\w*)\b", re.MULTILINE)


def load_traceability(run_dir: Path) -> dict[str, Any]:
    path = run_dir / "artifacts" / "traceability.json"
    if path.is_symlink():
        raise RunError(f"traceability must not be a symlink: {path}")
    if not path.exists():
        raise RunError(f"traceability not found: {path}")
    data = load_json(path)
    schema = load_json(Path(__file__).resolve().parent / "schemas" / "traceability.schema.json")
    validate_instance(data, schema, str(path))
    return data


def _task_exists(run_dir: Path, task_id: str) -> bool:
    if any(cells[0] == task_id for cells in plan_rows(run_dir)):
        return True
    state = run_dir / "state.json"
    if state.is_symlink() or not state.exists():
        return False
    text, _error = _read_utf8(state)
    if text is None:
        return False
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return False
    if not isinstance(data, dict):
        return False
    tasks = data.get("tasks")
    return isinstance(tasks, dict) and task_id in tasks


def _reference_path(run_dir: Path, file_part: str) -> Path | None:
    """Lexical containment: the referenced file must live inside the run.

    `resolve()` is deliberately not used: a symlink inside the run must not be
    followed out of it, so containment is decided on the written path only.
    """
    if not file_part or "\x00" in file_part or "\\" in file_part:
        return None
    relative = Path(file_part)
    if (
        relative.is_absolute()
        or ".." in relative.parts
        or PureWindowsPath(file_part).drive
    ):
        return None
    root = Path(os.path.normpath(str(run_dir)))
    candidate = Path(os.path.normpath(str(run_dir / file_part)))
    if candidate != root and root not in candidate.parents:
        return None
    return candidate


def _has_symlink(candidate: Path, run_dir: Path) -> bool:
    current = Path(os.path.normpath(str(run_dir)))
    for part in candidate.relative_to(current).parts:
        current = current / part
        if current.is_symlink():
            return True
    return False


def _read_test_file(path: Path, cache: dict[Path, str | None] | None) -> str | None:
    key = path
    if cache is not None and key in cache:
        return cache[key]
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        text = None
    if cache is not None:
        cache[key] = text
    return text


def _rust_test_attribute(text: str, offset: int) -> bool:
    """True when `#[test]` / `#[tokio::test]` sits directly above this `fn`.

    Blank lines and comments are allowed between the attribute and the `fn`;
    any other line ends the search, so a `fn` inside `#[cfg(test)] mod tests`
    without its own `#[test]` does not count.  Multi-line attributes such as
    ``#[should_panic(\\n    expected = "...",\\n)]`` may sit in between.
    """
    lines = text[:offset].splitlines()
    index = len(lines) - 1
    while index >= 0:
        stripped = lines[index].strip()
        if not stripped or RS_COMMENT_RE.match(stripped):
            index -= 1
            continue
        if stripped.startswith("#["):
            if RS_TEST_ATTR_RE.match(stripped):
                return True
            if not RS_ATTR_RE.match(stripped):
                return False
            index -= 1
            continue
        if stripped.endswith("]"):
            probe = index - 1
            while probe >= 0:
                candidate = lines[probe].strip()
                if candidate.startswith("#["):
                    if not _balanced_attribute(lines, probe, index):
                        return False
                    if RS_TEST_ATTR_RE.match(candidate):
                        return True
                    index = probe - 1
                    break
                if candidate.startswith(("fn ", "pub fn ", "let ", "const ", "static ")):
                    return False
                probe -= 1
            else:
                return False
            continue
        return False
    return False


def _balanced_attribute(lines: list[str], start: int, end: int) -> bool:
    """The `#[...]` spanning lines[start..end] closes at end."""
    depth = 0
    in_string = False
    escaped = False
    for line in lines[start : end + 1]:
        for char in line:
            if in_string:
                if escaped:
                    escaped = False
                elif char == "\\":
                    escaped = True
                elif char == '"':
                    in_string = False
                continue
            if char == '"':
                in_string = True
            elif char == "[":
                depth += 1
            elif char == "]":
                depth -= 1
                if depth < 0:
                    return False
    return depth == 0


def _strip_c_comments(text: str, *, rust: bool = False) -> str:
    def replace(match: re.Match[str]) -> str:
        token = match.group(0)
        if token.startswith(("//", "/*")):
            return "\n" * token.count("\n")
        return token

    pattern = _RUST_CODE_TOKEN_RE if rust else _CODE_TOKEN_RE
    return pattern.sub(replace, text)


def _symbol_declared(text: str, symbol: str, suffix: str) -> bool:
    if suffix in {".py", ".pyi"}:
        return symbol in _python_symbols(text)
    if suffix == ".rs":
        cleaned = _strip_c_comments(text, rust=True)
        for match in RS_FN_RE.finditer(cleaned):
            if match.group(1) == symbol and _rust_test_attribute(cleaned, match.start()):
                return True
        return False
    if suffix == ".go":
        return symbol in set(GO_FUNC_RE.findall(_strip_c_comments(text)))
    if suffix in {".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs"}:
        cleaned = _strip_c_comments(text)
        found = {
            group
            for groups in JS_TS_DECL_RE.findall(cleaned)
            for group in groups
            if group
        }
        return symbol in found
    return re.search(rf"\b{re.escape(symbol)}\b", _strip_c_comments(text)) is not None


def _test_problem(  # noqa: C901
    run_dir: Path, reference: str, cache: dict[Path, str | None] | None = None
) -> str | None:
    """Why this reference does not resolve, or None when it does.

    `path` (no `::`) only has to exist — the historical contract.  `path::name`
    additionally requires `name` to be declared in that file: a `def`/`async
    def`/`class` for Python, a `fn` carrying `#[test]`/`#[tokio::test]` for
    Rust, a whole word for anything else.  Segments before the last one
    (`Class::method`, `tests::name`) are not matched: for Rust it is enough
    that the module exists, and Python nesting is not required.
    """
    file_part, separator, rest = reference.partition("::")
    candidate = _reference_path(run_dir, file_part)
    if candidate is None:
        return f"test path escapes the run: {file_part or reference}"
    if _has_symlink(candidate, run_dir):
        return f"test path is a symlink: {file_part}"
    if not candidate.is_file():
        return f"test file does not exist: {file_part}"
    run_root = Path(os.path.normpath(str(run_dir)))
    try:
        relative = candidate.relative_to(run_root)
    except ValueError:
        return f"test path escapes the run: {file_part or reference}"
    if relative.parts == ("state.json",) or relative.parts == ("blackbox.jsonl",) or (
        relative.parts and relative.parts[0] == "artifacts"
    ):
        return f"test path is control-plane, not product code: {file_part}"
    try:
        roots = _code_roots(run_dir)
    except (RunError, ConfigError) as exc:
        return f"cannot resolve product code roots: {exc}"
    candidate_real = Path(os.path.realpath(candidate))
    root_real = [Path(os.path.realpath(root)) for root in roots]
    if not any(
        candidate_real == root or root in candidate_real.parents for root in root_real
    ):
        return f"test path is outside the product code roots: {file_part}"
    if separator:
        raw_segments = [segment.strip() for segment in rest.split("::")]
        if not raw_segments or any(not segment for segment in raw_segments):
            return f"test name is empty: {reference}"
        segments = raw_segments
    else:
        segments = []
    if not segments:
        return None
    symbol = re.split(r"[\[(]", segments[-1], maxsplit=1)[0].strip()
    if not symbol:
        return f"test name is empty: {reference}"
    text = _read_test_file(candidate, cache)
    if text is None:
        return f"test file is not readable as UTF-8: {file_part}"
    if not _symbol_declared(text, symbol, candidate.suffix.lower()):
        return f"test file exists but does not declare {symbol}: {file_part}"
    return None


def _test_exists(run_dir: Path, reference: str) -> bool:
    return _test_problem(run_dir, reference) is None


def _code_roots(run_dir: Path) -> list[Path]:
    """Where this run's product tests (and inline-test sources) live.

    Greenfield uses `product/tests` and `product/src`; brownfield remaps them
    per run via `state.json` `artifact_paths`. Supporting both roots keeps
    inline tests (Rust `#[cfg(test)] mod tests`, Go `*_test.go`) working even
    when no separate `tests/` directory exists.
    """
    artifacts = load_run_artifacts(run_dir)["artifacts"]
    roots: list[Path] = []
    for key in ("product_tests", "product_src"):
        spec = artifacts.get(key)
        if spec:
            roots.append(artifact_path(run_dir, spec))
    return roots


def _tests_root(run_dir: Path) -> Path:
    """Primary product test directory for this run."""
    spec = load_run_artifacts(run_dir)["artifacts"]["product_tests"]
    return artifact_path(run_dir, spec)


def build_matrix(run_dir: Path) -> dict[str, Any]:
    spec = run_dir / "artifacts" / "spec.md"
    if spec.is_symlink():
        raise RunError(f"spec must not be a symlink: {spec}")
    if not spec.exists():
        raise RunError(f"spec not found: {spec}")
    spec_text, spec_error = _read_utf8(spec)
    if spec_text is None:
        raise RunError(f"cannot read spec {spec}: {spec_error}")
    reqs = sorted(extract_req_ids(spec_text))
    trace = load_traceability(run_dir)["requirements"]
    tests_present = any(
        root.exists()
        and not root.is_symlink()
        and any(
            item.is_file()
            and not item.is_symlink()
            and item.suffix not in {".pyc", ".pyo"}
            and "__pycache__" not in item.relative_to(root).parts
            for item in root.rglob("*")
        )
        for root in _code_roots(run_dir)
    )
    acceptance = run_dir / "artifacts" / "acceptance.md"
    if acceptance.is_symlink():
        raise RunError(f"acceptance must not be a symlink: {acceptance}")
    acceptance_exists = acceptance.exists()
    acceptance_text = ""
    if acceptance_exists:
        try:
            acceptance_text = acceptance.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            acceptance_text = ""
    acceptance_rows = _acceptance_rows(acceptance_text) if acceptance_exists else []
    read_cache: dict[Path, str | None] = {}
    rows = []
    for req in reqs:
        item = trace.get(req, {})
        tasks = list(item.get("tasks", []))
        tests = list(item.get("tests", []))
        tasks_ok = all(_task_exists(run_dir, task) for task in tasks) if tasks else False
        test_problems = [
            problem
            for problem in (_test_problem(run_dir, str(ref), read_cache) for ref in tests)
            if problem
        ]
        tests_ok = bool(tests) and tests_present and not test_problems
        acceptance_ok = bool(item.get("acceptance"))
        if acceptance_exists:
            acceptance_ok = acceptance_ok and any(
                _row_has_req(row, req)
                and bool(row)
                and row[-1].strip().strip("`").strip().lower() == "pass"
                for row in acceptance_rows
            )
        covered = bool(item.get("spec") and tasks and tests and item.get("acceptance")) and tasks_ok and tests_ok and acceptance_ok
        rows.append(
            {
                "req": req,
                "spec": bool(item.get("spec")),
                "tasks": tasks,
                "tests": tests,
                "acceptance": item.get("acceptance", ""),
                "tasks_ok": tasks_ok,
                "tests_ok": tests_ok,
                "test_problems": test_problems,
                "acceptance_ok": acceptance_ok,
                "covered": covered,
            }
        )
    covered = sum(1 for row in rows if row["covered"])
    return {
        "run_id": run_dir.name,
        "requirements": rows,
        "total": len(rows),
        "covered": covered,
        "coverage": (covered / len(rows)) if rows else 0.0,
    }
