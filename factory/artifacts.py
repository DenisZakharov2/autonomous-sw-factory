"""Artifact registry helpers and deterministic Markdown/JSON checks."""
from __future__ import annotations

import hashlib
import json
import os
import posixpath
import re
import shlex
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import load_artifacts, load_json, project_root, validate_instance
from .errors import ConfigError, FactoryError, RunError
from .paths import _read_utf8

REQ_RE = re.compile(r"\bREQ-[A-Z0-9][A-Z0-9-]*\b")
PLACEHOLDER_RE = re.compile(r"\{\{[a-zA-Z0-9_.-]+\}\}")
PLACEHOLDER_GUARD = re.compile(r"REQ-(?:###|NNN|\{)")
MIN_SECTION_WORDS = 1
REPORT_CHECKS_MIN = 3
CHECK_HEADING_RE = re.compile(r"^###\s+Проверка\s+\d+\b.*$", re.MULTILINE)
EXIT_CODE_RE = re.compile(r"^\d{1,3}$")
# A task check whose tool is not installed in the executor sandbox (the Unity
# editor, for example) may be recorded as deferred instead of run and reported
# as exit 127: a PASS report cannot carry a 127, so without this marker the
# verifier has no honest way to say "not runnable in the sandbox".  The host
# runs the deferred command before the release gate; the block never counts
# toward the three adversarial checks and a stage report cannot use it.
DEFERRED_EXIT = "DEFERRED_TO_HOST"
SBOM_SPEC_RE = re.compile(r"^1\.(4|5|6)$")
# The deterministic `factory verify` run is a promise the report made in prose
# and nothing checked.  A stage report is only a witness if one of its checks
# actually ran the stage's own deterministic verifier; a task report cannot,
# because `factory verify` has no `--task` scope and the task's own check
# command is the deterministic evidence there.
VERIFY_COMMAND_RE = re.compile(
    r"^\s*(?:(?:\S*/)?factory|(?:\S*/)?python3?(?:\.\d+)?\s+-m\s+factory\.cli)\s+verify\b"
)
FIELD_LINE_RE = re.compile(
    r"^[ \t]*[-*][ \t]*(?:Команда|Вывод|Код возврата)[ \t]*:", re.MULTILINE
)
VERDICT_CHOICE_RE = re.compile(r"PASS\s*\|\s*FAIL")
VERDICT_LINE_RE = re.compile(
    r"^\s*(?:[-*]\s*)?(?:`?\s*Вердикт\s*:\s*)?`?\s*(PASS|FAIL)\s*`?\s*$", re.MULTILINE
)
VERDICT_SECTION = "## 3. Вердикт"
CHECKS_SECTION = "## 2. Проверки"

# Run-root files the host alone may write (mirrors CONTROL_PLANE_FILES in
# runtime/sandbox.py; `runtime/usage.jsonl` is covered by the `runtime` rule
# below).  A producer that could name one of these in `allowed_files` would
# be writing the control plane, not the product.
CONTROL_PLANE_ROOT_FILES = frozenset(
    {
        "state.json",
        "blackbox.jsonl",
        "blackbox.lock",
        "idea.md",
        "AUDIT_TRAIL.md",
        "checkpoint.json",
        "constraints.md",
    }
)


def _runs_deterministic_verify(command: str) -> bool:
    if not VERIFY_COMMAND_RE.match(command):
        return False
    try:
        argv = shlex.split(command)
    except ValueError:
        return False
    if not argv:
        return False
    if Path(argv[0]).name == "factory" and argv[1:2] == ["verify"]:
        return True
    return (
        re.fullmatch(r"python3?(?:\.\d+)?", Path(argv[0]).name) is not None
        and argv[1:4] == ["-m", "factory.cli", "verify"]
    )


def unsafe_producer_path(  # noqa: C901
    path: str, *, allow_backups: bool = False
) -> str | None:
    """Why a producer must never be granted `path` writable, or None if safe.

    The verification reports are the witness: a producer that can write one
    is grading its own work.  The check is segment-exact (`verification` as a
    directory segment), so `product/src/verification.py` stays writable, and
    it also refuses a tree that merely *contains* a witness directory
    (`tasks/`, `tasks/TASK-1/`, `artifacts/`), because a writable mount of
    the parent is a writable mount of the report.
    """
    raw = str(path).strip()
    if not raw:
        return "empty path"
    if "\x00" in raw:
        return "NUL bytes are not allowed"
    if "\\" in raw:
        return "backslash separators are not allowed"
    if raw.startswith("/"):
        return "absolute paths are not allowed"
    if ".." in raw.split("/"):
        return "path escapes the run"
    normalized = posixpath.normpath(raw)
    if normalized in {"", "."}:
        return "path does not name anything inside the run"
    parts = normalized.split("/")
    if ".." in parts:
        return "path escapes the run"
    witness = "verification reports are written only by the verifier"
    if parts[:2] == ["artifacts", "verification"]:
        return witness
    if parts[0] == "tasks" and len(parts) >= 3 and parts[2] == "verification":
        return witness
    if parts == ["artifacts"] or (parts[0] == "tasks" and len(parts) <= 2):
        return "a writable tree here would expose the verifier's reports"
    if parts[0] == "backups" and not allow_backups:
        return "backups/ is host control plane, not producer-writable"
    if parts[0] in {"checks", "runtime"}:
        return f"{parts[0]}/ is host control plane, not producer-writable"
    if parts[0] == ".git":
        return ".git is repository control, not producer-writable"
    if parts[0] in CONTROL_PLANE_ROOT_FILES:
        return f"{parts[0]} is a control-plane file, not producer-writable"
    return None


def extract_req_ids(text: str) -> set[str]:
    return {match for match in REQ_RE.findall(text) if not PLACEHOLDER_GUARD.match(match)}


def policy_allows(spec: dict[str, Any], policy: str | None) -> bool:
    """An artifact with `requires_policy` exists only in runs that opted in.

    Historical runs predate the independent verifier, so their journals must
    keep validating: without the policy the report is not part of the stage.
    """
    required = str(spec.get("requires_policy") or "")
    return not required or required == str(policy or "")


def substitute_path(path: str, *, task_id: str | None = None, stage_id: str | None = None) -> str:
    if "{task_id}" in path:
        if not task_id:
            raise ConfigError(f"artifact path {path!r} needs a task_id")
        path = path.replace("{task_id}", task_id)
    if "{stage}" in path:
        if not stage_id:
            raise ConfigError(f"artifact path {path!r} needs a stage_id")
        path = path.replace("{stage}", stage_id)
    return path



def _within(path: Path, parent: Path) -> bool:
    resolved = path.resolve()
    root = parent.resolve()
    return resolved == root or root in resolved.parents


def _reject_symlink_chain(root: Path, candidate: Path) -> None:
    """Refuse any symlink component below the trusted anchor `root`."""
    anchor = Path(os.path.abspath(root))
    target = Path(os.path.abspath(candidate))
    try:
        relative = target.relative_to(anchor)
    except ValueError as exc:
        raise RunError(f"path escapes {anchor}: {candidate}") from exc
    probe = anchor
    for part in relative.parts:
        probe = probe / part
        if probe.is_symlink():
            raise RunError(f"symlink artifacts are forbidden: {probe}")


def _symlink_errors(anchor: Path, *paths: Path) -> list[str]:
    errors: list[str] = []
    for path in paths:
        try:
            _reject_symlink_chain(anchor, path)
        except RunError as exc:
            errors.append(str(exc))
    return errors


def artifact_path(
    run_dir: Path,
    spec: dict[str, Any],
    *,
    task_id: str | None = None,
    stage_id: str | None = None,
) -> Path:
    path = str(spec["path"])
    if spec.get("root"):
        anchor = project_root().resolve()
        candidate = anchor / path
        _reject_symlink_chain(anchor, candidate)
        resolved = candidate.resolve()
        if not _within(resolved, anchor):
            raise RunError(f"root artifact escapes project root: {resolved}")
        return resolved
    path = substitute_path(path, task_id=task_id, stage_id=stage_id)
    anchor = run_dir.resolve()
    candidate = anchor / path
    _reject_symlink_chain(anchor, candidate)
    resolved = candidate.resolve()
    if not _within(resolved, anchor):
        raise RunError(f"artifact escapes the run directory: {resolved}")
    return resolved


def resolve_recorded_path(
    run_dir: Path, recorded: str, root_paths: Iterable[str] = ()
) -> Path:
    """Resolve a path stored in the journal.

    A declared root artifact (`root: true`) always resolves against the project
    root, even if a stray copy exists inside the run: otherwise an agent could
    make the journal vouch for the wrong file.
    """
    raw = recorded[:-1] if recorded.endswith("/") else recorded
    normalised = raw.replace("\\", "/")
    if not normalised:
        raise RunError("recorded artifact path is empty")
    if Path(normalised).is_absolute():
        raise RunError(f"refusing absolute recorded artifact path: {recorded}")
    if ".." in Path(normalised).parts:
        raise RunError(f"refusing recorded artifact path outside the run: {recorded}")
    roots = {str(item).replace("\\", "/") for item in root_paths}
    if normalised in roots:
        anchor = project_root().resolve()
        project_candidate = anchor / normalised
        _reject_symlink_chain(anchor, project_candidate)
        resolved = project_candidate.resolve()
        if not _within(resolved, anchor):
            raise RunError(f"root artifact escapes project root: {recorded}")
        return resolved
    run_dir = run_dir.resolve()
    candidate = run_dir / Path(normalised)
    _reject_symlink_chain(run_dir, candidate)
    local = candidate.resolve()
    if not _within(local, run_dir):
        raise RunError(f"refusing recorded path outside {run_dir}: {recorded}")
    return local


def pattern_paths(run_dir: Path, spec: dict[str, Any]) -> list[Path]:
    pattern = str(spec["path"])
    if "{num}" in pattern:
        base = run_dir / pattern.replace("{num}", "*")
        anchor = run_dir.resolve()
        _reject_symlink_chain(anchor, base.parent)
        matches = sorted(base.parent.glob(base.name))
        for candidate in matches:
            _reject_symlink_chain(anchor, candidate)
        return matches
    return [artifact_path(run_dir, spec)]


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def sha256_dir(path: Path) -> str:
    """Deterministic directory hash: sorted relative paths plus file hashes."""
    if path.is_symlink():
        raise ConfigError(f"symlink artifacts are forbidden: {path}")
    digest = hashlib.sha256()
    files: list[Path] = []
    for item in path.rglob("*"):
        if item.is_symlink():
            raise ConfigError(f"symlink artifacts are forbidden: {item}")
        if item.is_file() and "__pycache__" not in item.relative_to(path).parts:
            files.append(item)
    files.sort()
    if not files:
        raise ConfigError(f"directory artifact is empty: {path}")
    for item in files:
        relative = item.relative_to(path).as_posix()
        digest.update(relative.encode("utf-8"))
        digest.update(b"\0")
        digest.update(_sha256_file(item).encode("ascii"))
        digest.update(b"\0")
    return digest.hexdigest()


def collect_artifact_entries(  # noqa: C901
    run_dir: Path,
    items: Iterable[str],
    *,
    root_paths: Iterable[str] = (),
) -> list[dict[str, Any]]:
    """Resolve submitted paths, hash files and directories, and return event entries.

    Root artifacts (declared with `root: true`) resolve against the project
    root; everything else must stay inside the run directory.  Symlinks are
    refused so a submission cannot escape its sandbox.
    """
    run_dir = run_dir.resolve()
    project_anchor = project_root().resolve()
    roots = {str(item).replace("\\", "/") for item in root_paths}
    root_candidates = {Path(os.path.abspath(project_anchor / root)) for root in roots}
    entries: list[dict[str, Any]] = []
    for item in items:
        raw = str(item)
        if "\x00" in raw:
            raise RunError(f"refusing NUL in artifact path: {raw!r}")
        raw_path = Path(raw)
        if ".." in raw_path.parts:
            raise RunError(f"refusing artifact path with '..': {raw}")
        normalised = raw.replace("\\", "/")
        is_root = False
        if not raw_path.is_absolute():
            if normalised in roots:
                # The declaration wins over a run-local copy of a root artifact.
                is_root = True
                anchor = project_anchor
                raw_path = project_anchor / normalised
            else:
                anchor = run_dir
                raw_path = run_dir / raw
        else:
            lexical_abs = Path(os.path.abspath(raw_path))
            if lexical_abs == run_dir or run_dir in lexical_abs.parents:
                anchor = run_dir
            elif any(
                lexical_abs == root_path or root_path in lexical_abs.parents
                for root_path in root_candidates
            ):
                anchor = project_anchor
                is_root = True
            else:
                raise RunError(f"refusing path outside {run_dir}: {raw}")
        _reject_symlink_chain(anchor, raw_path)
        candidate = raw_path.resolve()
        if not is_root and not _within(candidate, run_dir):
            raise RunError(f"refusing path outside {run_dir}: {candidate}")
        if is_root and not _within(candidate, project_anchor):
            raise RunError(f"refusing path outside {project_anchor}: {candidate}")
        if not candidate.exists():
            raise RunError(f"artifact does not exist: {candidate}")
        if candidate.is_dir():
            for child in candidate.rglob("*"):
                if child.is_symlink():
                    raise RunError(f"symlink artifacts are forbidden: {child}")
            relative = (
                candidate.relative_to(run_dir).as_posix()
                if _within(candidate, run_dir)
                else candidate.name
            )
            entries.append(
                {
                    "path": relative + "/",
                    "sha256": sha256_dir(candidate),
                    "bytes": sum(
                        child.stat().st_size
                        for child in candidate.rglob("*")
                        if child.is_file() and not child.is_symlink()
                    ),
                }
            )
            continue
        relative = (
            candidate.relative_to(run_dir).as_posix()
            if _within(candidate, run_dir)
            else candidate.relative_to(project_anchor).as_posix()
        )
        entries.append(
            {"path": relative, "sha256": _sha256_file(candidate), "bytes": candidate.stat().st_size}
        )
    return entries


def check_sections(text: str, required: list[str]) -> list[str]:
    """A required section must be a whole heading line outside fenced code."""
    visible = _visible_text(text)
    missing = []
    for section in required:
        pattern = re.compile(rf"^{re.escape(section)}\s*$", re.MULTILINE)
        if not pattern.search(visible):
            missing.append(section)
    return missing


def _masked_lines(text: str) -> list[str]:
    """Lines with fenced code blocks replaced by empty lines (CommonMark-aware)."""
    lines: list[str] = []
    fence_char = ""
    fence_len = 0
    for line in text.splitlines():
        if fence_char:
            if re.match(rf"^\s*{re.escape(fence_char)}{{{fence_len},}}\s*$", line):
                fence_char = ""
                fence_len = 0
            lines.append("")
            continue
        match = re.match(r"^\s*(`{3,}|~{3,})(.*)$", line)
        if match and not (match.group(1).startswith("`") and "`" in match.group(2)):
            fence_group = match.group(1)
            fence_char = fence_group[0]
            fence_len = len(fence_group)
            lines.append("")
            continue
        lines.append(line)
    return lines


def _visible_text(text: str) -> str:
    return "\n".join(_masked_lines(text))


def _section_body(text: str, section: str) -> str:
    lines = text.splitlines()
    visible = _masked_lines(text)
    start = None
    for index, line in enumerate(visible):
        if start is None:
            if line.strip() == section:
                start = index + 1
            continue
        if line.startswith("## "):
            return "\n".join(lines[start:index])
    return "\n".join(lines[start:]) if start is not None else ""


def _check_heading_blocks(body: str) -> list[tuple[str, str]]:
    lines = body.splitlines()
    visible = _masked_lines(body)
    indices = [
        index for index, line in enumerate(visible) if CHECK_HEADING_RE.match(line)
    ]
    blocks: list[tuple[str, str]] = []
    for position, index in enumerate(indices):
        end = indices[position + 1] if position + 1 < len(indices) else len(lines)
        blocks.append((lines[index].strip(), "\n".join(lines[index + 1 : end])))
    return blocks


def validate_markdown(path: Path, required_sections: list[str]) -> list[str]:
    if not path.exists():
        return [f"missing artifact: {path}"]
    if not path.is_file():
        return [f"artifact is not a file: {path}"]
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return [f"{path}: cannot read artifact: {exc}"]
    errors = [f"{path}: missing section {section!r}" for section in check_sections(text, required_sections)]
    if not text.strip():
        errors.append(f"{path}: artifact is empty")
    placeholders = sorted(set(PLACEHOLDER_RE.findall(text)))
    if placeholders:
        errors.append(f"{path}: unresolved template placeholders {placeholders}")
    for section in required_sections:
        chunk = _section_body(text, section)
        words = [word for word in chunk.replace("`", " ").split() if any(ch.isalnum() for ch in word)]
        if len(words) < MIN_SECTION_WORDS:
            errors.append(f"{path}: section {section!r} has no content")
    return errors


def _check_blocks(text: str) -> list[str]:
    """Bodies of `### Проверка N` blocks inside `## 2. Проверки`."""
    body = _section_body(text, CHECKS_SECTION)
    return [block for _heading, block in _check_heading_blocks(body)]


def _field_value(block: str, name: str) -> tuple[bool, str]:
    """`(found, value)` for a `- Команда:` / `- Вывод:` field.

    The value is the rest of the line, or — when the line is bare — the first
    fenced block that follows it, so a multi-line command output is accepted
    without forcing it onto one line.
    """
    lines = block.splitlines()
    masked = _masked_lines(block)
    pattern = re.compile(rf"^[ \t]*[-*][ \t]*{name}[ \t]*:[ \t]*(.*)$")
    field_index: int | None = None
    inline = ""
    for index, line in enumerate(masked):
        match = pattern.match(line)
        if match is not None:
            field_index = index
            inline = match.group(1).strip().strip("`").strip()
            break
    if field_index is None:
        return False, ""
    if inline:
        return True, inline
    end = len(lines)
    for index in range(field_index + 1, len(lines)):
        if FIELD_LINE_RE.match(masked[index]):
            end = index
            break
    fence_char = ""
    fence_len = 0
    body_start: int | None = None
    for index in range(field_index + 1, end):
        line = lines[index]
        if body_start is None:
            match = re.match(r"^\s*(`{3,}|~{3,})(.*)$", line)
            if match and not (match.group(1).startswith("`") and "`" in match.group(2)):
                fence_group = match.group(1)
                fence_char = fence_group[0]
                fence_len = len(fence_group)
                body_start = index + 1
            continue
        if re.match(rf"^\s*{re.escape(fence_char)}{{{fence_len},}}\s*$", line):
            return True, "\n".join(lines[body_start:index]).strip()
    return True, ""


@dataclass(frozen=True)
class VerificationCheck:
    """One `### Проверка N` block, as the report wrote it.

    The host cannot trust a report's prose, but it needs the prose in a form it
    can execute: the argv, the exit code the verifier says it saw, and the
    output it says was printed.  `None` means the field was missing or empty;
    the report validator treats that as an error, and the replay never fills a
    gap with a guess.
    """

    number: int
    heading: str
    command: str | None
    exit_code: int | None
    output: str | None


def _parse_exit_code(block: str) -> int | None:
    found, value = _field_value(block, "Код возврата")
    if not found or not EXIT_CODE_RE.match(value):
        return None
    code = int(value)
    return code if 0 <= code <= 255 else None


def verification_checks(path: Path) -> list[VerificationCheck]:
    """The report's checks, parsed for replay and for validation."""
    if not path.is_file():
        return []
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return []
    body = _section_body(text, CHECKS_SECTION)
    checks: list[VerificationCheck] = []
    for number, (heading, block) in enumerate(_check_heading_blocks(body), 1):
        command_found, command = _field_value(block, "Команда")
        output_found, output = _field_value(block, "Вывод")
        checks.append(
            VerificationCheck(
                number=number,
                heading=heading,
                command=command if command_found and command else None,
                exit_code=_parse_exit_code(block),
                output=output if output_found and output else None,
            )
        )
    return checks


def verification_verdict(text: str) -> tuple[str | None, list[str]]:
    """The single verdict of a report, or `(None, errors)`.

    A template still carrying the `PASS | FAIL` choice is not a decision: it
    is the place where one belongs.
    """
    visible = _visible_text(_section_body(text, VERDICT_SECTION))
    if not visible.strip():
        return None, [f"missing section {VERDICT_SECTION!r}"]
    if VERDICT_CHOICE_RE.search(visible):
        return None, ["verdict is unresolved: the report still contains the 'PASS | FAIL' choice"]
    found = {match.group(1) for match in VERDICT_LINE_RE.finditer(visible)}
    if not found:
        return None, ["verdict is missing: expected a line 'Вердикт: PASS' or 'Вердикт: FAIL'"]
    if len(found) > 1:
        return None, ["verdict is ambiguous: the report states both PASS and FAIL"]
    return found.pop(), []


REASON_LINE_RE = re.compile(r"^\s*[-*]\s*Причина\s*:\s*(.+)$", re.MULTILINE)


def verification_reason(text: str) -> str:
    """The verifier's stated reason, for the journal evidence of a FAIL."""
    visible = _visible_text(_section_body(text, VERDICT_SECTION))
    match = REASON_LINE_RE.search(visible)
    if match is None:
        return ""
    return match.group(1).strip().strip("`").strip()


def validate_verification_report(  # noqa: C901
    path: Path, *, require_deterministic_check: bool = True
) -> list[str]:
    """A verifier's report is only valid with three checks, outputs and a verdict.

    `require_deterministic_check` is set for a stage report: the prompt tells the
    verifier to run `factory verify --stage`, and until now only prose said so.
    A task report passes `False` — `factory verify` has no task scope.
    """
    if not path.exists():
        return [f"missing artifact: {path}"]
    if not path.is_file():
        return [f"artifact is not a file: {path}"]
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return [f"{path}: cannot read artifact: {exc}"]
    errors: list[str] = []
    blocks = _check_blocks(text)
    deferred: set[int] = set()
    for index, block in enumerate(blocks, 1):
        for field in ("Команда", "Вывод"):
            found, value = _field_value(block, field)
            if not found:
                errors.append(f"{path}: check {index} has no '{field}:' field")
            elif not value:
                errors.append(f"{path}: check {index} has an empty '{field}:' value")
        found, value = _field_value(block, "Код возврата")
        if not found:
            errors.append(f"{path}: check {index} has no 'Код возврата:' field")
        elif value == DEFERRED_EXIT:
            if require_deterministic_check:
                errors.append(
                    f"{path}: check {index} is '{DEFERRED_EXIT}'; a stage report runs its "
                    "checks in the sandbox and cannot defer one to the host"
                )
            deferred.add(index)
        elif not EXIT_CODE_RE.match(value) or int(value) > 255:
            errors.append(
                f"{path}: check {index} has an invalid 'Код возврата:' value "
                f"{value!r} (expected an integer 0..255 or '{DEFERRED_EXIT}')"
            )
    counted = len(blocks) - len(deferred)
    if counted < REPORT_CHECKS_MIN:
        errors.append(
            f"{path}: {counted} verification check(s); at least {REPORT_CHECKS_MIN} adversarial "
            "checks are required under '## 2. Проверки' (headings '### Проверка N')"
            + (f"; a check marked '{DEFERRED_EXIT}' does not count" if deferred else "")
        )
    if require_deterministic_check and not any(
        _runs_deterministic_verify(_field_value(block, "Команда")[1]) for block in blocks
    ):
        errors.append(
            f"{path}: none of the {len(blocks)} checks ran the deterministic "
            "`factory verify`; at least one '- Команда:' must carry it"
        )
    _verdict, verdict_errors = verification_verdict(text)
    errors.extend(f"{path}: {error}" for error in verdict_errors)
    if _verdict == "PASS":
        for index, block in enumerate(blocks, 1):
            if index in deferred:
                continue
            exit_found, exit_val = _field_value(block, "Код возврата")
            cmd_found, cmd_val = _field_value(block, "Команда")
            out_found, out_val = _field_value(block, "Вывод")
            exit_is_127 = (
                exit_found and EXIT_CODE_RE.match(exit_val) is not None and int(exit_val) == 127
            )
            out_lower = out_val.lower() if out_found else ""
            missing_marker = (
                "command not found" in out_lower or "no such file or directory" in out_lower
            )
            cmd_text = cmd_val.strip() if cmd_found else ""
            if exit_is_127:
                errors.append(
                    f"{path}: check {index} ({cmd_text or 'unknown'}) exited 127 "
                    "(command not found or unmounted symlink inside bwrap); "
                    "a PASS report cannot treat exit 127 as a passing check or "
                    "claim the tool is absent on the host"
                )
            elif missing_marker and _runs_deterministic_verify(cmd_text):
                errors.append(
                    f"{path}: check {index} ({cmd_text}) reported missing file or "
                    "command; cannot accept PASS"
                )
    return errors


def validate_json_artifact(path: Path, schema_name: str) -> list[str]:
    if not path.exists():
        return [f"missing artifact: {path}"]
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return [f"{path}: invalid JSON: {exc}"]
    try:
        schema = load_json(Path(__file__).resolve().parent / "schemas" / schema_name)
        validate_instance(data, schema, str(path))
    except ConfigError as exc:
        return [str(exc)]
    return []


def validate_sbom(path: Path) -> list[str]:
    """The deterministic structure check for a CycloneDX SBOM artifact.

    The JSON schema checks the format; this check names the contract in the
    verifier's language: the file must claim CycloneDX, declare a supported
    spec version, and list components with a type and a name.  An empty
    component list is legal — a product with no declared dependencies is still
    a truthful inventory.
    """
    if not path.exists():
        return [f"missing artifact: {path}"]
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return [f"{path}: invalid JSON: {exc}"]
    if not isinstance(data, dict):
        return [f"{path}: SBOM must be a JSON object"]
    errors: list[str] = []
    if data.get("bomFormat") != "CycloneDX":
        errors.append(f"{path}: bomFormat must be 'CycloneDX'")
    spec_version = str(data.get("specVersion") or "")
    if not SBOM_SPEC_RE.match(spec_version):
        errors.append(
            f"{path}: specVersion {spec_version!r} is unsupported; expected 1.4, 1.5 or 1.6"
        )
    components = data.get("components")
    if not isinstance(components, list):
        errors.append(f"{path}: components must be an array")
    else:
        for index, component in enumerate(components):
            if not isinstance(component, dict):
                errors.append(f"{path}: components[{index}] must be an object")
                continue
            for field in ("type", "name"):
                if not str(component.get(field) or "").strip():
                    errors.append(f"{path}: components[{index}] has no {field!r}")
    return errors


def _row_has_req(row: list[str], req: str) -> bool:
    token = re.compile(rf"(?<![A-Z0-9-]){re.escape(req)}(?![A-Z0-9-])")
    return any(token.search(cell) for cell in row)


def _table_rows(text: str, section: str) -> list[list[str]]:
    """Parse pipe-table rows of one section, skipping header and separator."""
    rows: list[list[str]] = []
    for line in _section_body(text, section).splitlines():
        stripped = line.strip()
        if not stripped.startswith("|"):
            continue
        cells = [cell.strip().strip("`").strip() for cell in stripped.strip("|").split("|")]
        if not cells:
            continue
        if all(set(cell) <= set("-: ") for cell in cells):
            continue
        rows.append(cells)
    return rows


def _acceptance_rows(text: str) -> list[list[str]]:
    rows = _table_rows(text, "## 1. Матрица приёмки")
    return [
        row
        for row in rows
        if not (row and row[0].strip().lower() == "req" and row[-1].strip().lower() == "статус")
    ]


def _status_is_pass(cell: str) -> bool:
    return cell.strip().strip("`").strip().lower() == "pass"


def validate_traceability(run_dir: Path) -> list[str]:  # noqa: C901
    errors: list[str] = []
    spec = run_dir / "artifacts" / "spec.md"
    human = run_dir / "artifacts" / "spec-human.md"
    trace = run_dir / "artifacts" / "traceability.json"
    symlink_errors = _symlink_errors(run_dir.resolve(), spec, human, trace)
    if symlink_errors:
        return symlink_errors
    if not spec.exists() or not human.exists():
        return ["spec.md and spec-human.md are required for traceability"]
    spec_text, spec_error = _read_utf8(spec)
    human_text, human_error = _read_utf8(human)
    if spec_text is None:
        errors.append(f"cannot read spec.md: {spec_error}")
    if human_text is None:
        errors.append(f"cannot read spec-human.md: {human_error}")
    if spec_text is None or human_text is None:
        return errors
    spec_reqs = extract_req_ids(spec_text)
    human_reqs = extract_req_ids(human_text)
    if not spec_reqs:
        errors.append("spec.md contains no REQ-* identifiers")
    if spec_reqs != human_reqs:
        errors.append(f"REQ parity failed: spec={sorted(spec_reqs)} human={sorted(human_reqs)}")
    if not trace.exists():
        errors.append("traceability.json is missing")
        return errors
    text, trace_error = _read_utf8(trace)
    if text is None:
        errors.append(f"cannot read traceability.json: {trace_error}")
        return errors
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        errors.append(f"traceability.json is not valid JSON: {exc}")
        return errors
    try:
        schema = load_json(Path(__file__).resolve().parent / "schemas" / "traceability.schema.json")
        validate_instance(data, schema, str(trace))
    except ConfigError as exc:
        errors.append(str(exc))
        return errors
    keys = set(data.get("requirements", {}))
    if keys != spec_reqs:
        errors.append(f"traceability keys do not match spec REQ set: {sorted(keys ^ spec_reqs)}")
    errors.extend(_trace_link_errors(run_dir, data.get("requirements", {})))
    return errors


def _trace_link_errors(run_dir: Path, requirements: dict[str, Any]) -> list[str]:  # noqa: C901
    """Check that traceability links point at things that actually exist.

    Links are enforced only once the referenced sources exist: on s1_spec the
    plan and product tests do not exist yet, and that is legitimate.
    """
    errors: list[str] = []
    plan_ids = {cells[0] for cells in plan_rows(run_dir)}
    state_path = run_dir / "state.json"
    state_tasks: set[str] = set()
    state_data: dict[str, Any] = {}
    if state_path.exists():
        try:
            parsed_state = json.loads(state_path.read_text(encoding="utf-8"))
            if isinstance(parsed_state, dict):
                state_data = parsed_state
            state_tasks = set(state_data.get("tasks") or {})
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            state_tasks = set()
    from .config import load_run_artifacts

    acceptance = run_dir / "artifacts" / "acceptance.md"
    acceptance_text = ""
    if acceptance.exists():
        try:
            acceptance_text = acceptance.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            acceptance_text = ""
    stage_status = state_data.get("stage_status")
    if not isinstance(stage_status, dict):
        stage_status = {}
    build_started = (
        str(state_data.get("mode") or "") != "brownfield"
        or bool(acceptance_text)
        or str(stage_status.get("s4_build") or "") not in {"", "pending"}
    )
    run_artifacts = load_run_artifacts(run_dir).get("artifacts") or {}
    code_roots: list[Path] = []
    for key in ("product_tests", "product_src"):
        raw = str((run_artifacts.get(key) or {}).get("path") or "").rstrip("/")
        if raw and "{" not in raw:
            code_roots.append(run_dir / raw)
    if not code_roots:
        code_roots = [run_dir / "product" / "tests"]
    tests_exist = build_started and any(
        root.is_dir()
        and any(
            item.is_file()
            and "__pycache__" not in item.relative_to(root).parts
            and item.suffix not in {".pyc", ".pyo"}
            for item in root.rglob("*")
        )
        for root in code_roots
    )
    acceptance_rows = _acceptance_rows(acceptance_text) if acceptance_text else []
    for req, item in requirements.items():
        for task in item.get("tasks", []):
            if (plan_ids or state_tasks) and task not in state_tasks and task not in plan_ids:
                errors.append(f"traceability {req}: task {task} does not exist")
        if tests_exist:
            from .trace import _test_problem

            read_cache: dict[Path, str | None] = {}
            for reference in item.get("tests", []):
                problem = _test_problem(run_dir, str(reference), read_cache)
                if problem:
                    errors.append(f"traceability {req}: {problem}")
        if acceptance_rows:
            covered = any(
                _row_has_req(row, req)
                and bool(row)
                and _status_is_pass(row[-1])
                for row in acceptance_rows
            )
            if not covered:
                errors.append(f"traceability {req}: acceptance has no PASS row")
    return errors


def plan_rows(run_dir: Path) -> list[list[str]]:
    """The task table of `plan.md` as cell lists, one row per `TASK-*`."""
    plan = run_dir / "artifacts" / "plan.md"
    if not plan.exists():
        return []
    try:
        plan_text = plan.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return []
    rows: list[list[str]] = []
    for line in plan_text.splitlines():
        if not line.strip().startswith("|") or "TASK-" not in line:
            continue
        cells = [cell.strip().strip("`") for cell in line.strip().strip("|").split("|")]
        if len(cells) < 5:
            continue
        if re.fullmatch(r"TASK-[A-Z0-9][A-Z0-9-]*", cells[0]):
            rows.append(cells)
    return rows


def _declared_test_writable_errors(
    run_dir: Path, requirements: dict[str, Any]
) -> list[str]:
    """Every test `traceability.json` names must be writable by a task owning its REQ.

    The matrix is frozen at `s1_spec`, before any task exists.  A test name
    whose file no task may write can never be honoured: the build writes its
    own names, every check stays green, and only the coverage matrix reports
    the REQ as uncovered — after the whole run was paid for.
    """
    rows = plan_rows(run_dir)
    if not rows:
        return []
    allowed: dict[str, list[str]] = {
        cells[0]: [
            item.strip().strip("`")
            for item in re.split(r",|<br\s*/?>", cells[4], flags=re.IGNORECASE)
            if item.strip()
        ]
        for cells in rows
    }
    errors: list[str] = []
    for req, item in requirements.items():
        files = [str(ref).split("::", 1)[0] for ref in item.get("tests") or [] if ref]
        if not files:
            continue
        writable = [entry for task in item.get("tasks") or [] for entry in allowed.get(str(task), [])]
        for file_part in dict.fromkeys(files):
            if any(
                file_part == entry.rstrip("/") or file_part.startswith(entry.rstrip("/") + "/")
                for entry in writable
            ):
                continue
            errors.append(
                f"traceability {req}: test {file_part} is outside the Allowed Files of "
                f"{item.get('tasks') or 'any task'}"
            )
    return errors


def validate_plan(run_dir: Path) -> list[str]:  # noqa: C901
    plan = run_dir / "artifacts" / "plan.md"
    spec = run_dir / "artifacts" / "spec.md"
    trace = run_dir / "artifacts" / "traceability.json"
    symlink_errors = _symlink_errors(run_dir.resolve(), plan, spec, trace)
    if symlink_errors:
        return symlink_errors
    if not plan.exists():
        return ["plan.md is missing"]
    if not spec.exists():
        return ["spec.md is missing"]
    try:
        spec_text = spec.read_text(encoding="utf-8")
        plan_text = plan.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return [f"cannot read plan or spec: {exc}"]
    reqs = extract_req_ids(spec_text)
    rows = plan_rows(run_dir)
    covered = (
        set().union(*(extract_req_ids(cells[2]) for cells in rows))
        if rows
        else extract_req_ids(plan_text)
    )
    errors = [f"plan.md does not cover {req}" for req in sorted(reqs - covered)]
    for cells in rows:
        for entry in re.split(r",|<br\s*/?>", cells[4], flags=re.IGNORECASE):
            entry = entry.strip().strip("`")
            if not entry:
                continue
            reason = unsafe_producer_path(entry)
            if reason is not None:
                errors.append(
                    f"plan task {cells[0]} allowed_files entry {entry!r} is not "
                    f"producer-writable: {reason}"
                )
    if trace.exists():
        # The traceability matrix is written before the plan exists, so its
        # task ids are a guess.  Once the plan names the real tasks, a link to
        # a task that the plan never defines is a defect the last gate would
        # otherwise discover only after the whole build was paid for.
        trace_text, trace_error = _read_utf8(trace)
        if trace_text is None:
            errors.append(f"cannot read traceability.json: {trace_error}")
        else:
            try:
                data = json.loads(trace_text)
            except json.JSONDecodeError as exc:
                errors.append(f"traceability.json is not valid JSON: {exc}")
            else:
                if not isinstance(data, dict):
                    errors.append("traceability.json must contain a JSON object")
                else:
                    requirements = data.get("requirements", {})
                    errors.extend(_trace_link_errors(run_dir, requirements))
                    errors.extend(_declared_test_writable_errors(run_dir, requirements))
    return errors


def validate_acceptance(run_dir: Path) -> list[str]:
    acceptance = run_dir / "artifacts" / "acceptance.md"
    spec = run_dir / "artifacts" / "spec.md"
    symlink_errors = _symlink_errors(run_dir.resolve(), acceptance, spec)
    if symlink_errors:
        return symlink_errors
    if not acceptance.exists():
        return ["acceptance.md is missing"]
    try:
        reqs = (
            extract_req_ids(spec.read_text(encoding="utf-8")) if spec.exists() else set()
        )
        text = acceptance.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return [f"cannot read acceptance or spec: {exc}"]
    errors: list[str] = []
    if re.search(r"\[ТРЕБУЕТ ПРОВЕРКИ\]", text):
        errors.append("acceptance.md contains a [ТРЕБУЕТ ПРОВЕРКИ] marker")
    rows = _acceptance_rows(text)
    for row in rows:
        status = row[-1] if row else ""
        if re.search(r"\b(FAIL|PENDING|BLOCKED)\b", status, re.IGNORECASE):
            errors.append(
                f"acceptance.md row {row[0]!r} has status {status!r}; only PASS is accepted"
            )
    for req in sorted(reqs):
        covered = any(
            _row_has_req(row, req) and bool(row) and _status_is_pass(row[-1])
            for row in rows
        )
        if not covered:
            errors.append(f"acceptance.md lacks an explicit PASS row for {req}")
    for row in _table_rows(text, "## 2. Дефекты"):
        severity = next(
            (cell for cell in row if cell.lower() in {"critical", "high", "medium", "low"}), ""
        )
        status = row[-1] if row else ""
        if severity.lower() in {"critical", "high"} and status.lower() not in {
            "closed", "resolved", "fixed",
        }:
            errors.append(
                f"acceptance.md has an open {severity} defect {row[0]!r} (status={status!r})"
            )
    return errors


def acceptance_status(run_dir: Path, run_id: str) -> dict[str, Any]:  # noqa: C901
    """Derived customer-acceptance progress from `acceptance.md` (read-only).

    `acceptance.md` stays the single source of truth — the JSON shape mirrors
    the customer-acceptance schema but is computed, never authored by hand,
    so it cannot drift from the PASS matrix that `validate_acceptance`
    enforces at `s5_acceptance`.
    """
    acceptance = run_dir / "artifacts" / "acceptance.md"
    spec = run_dir / "artifacts" / "spec.md"
    symlink_errors = _symlink_errors(run_dir.resolve(), acceptance, spec)
    if symlink_errors:
        return {
            "run_id": run_id,
            "criteria": [],
            "all_met": False,
            "remaining_blockers": symlink_errors,
        }
    if not acceptance.exists():
        return {
            "run_id": run_id,
            "criteria": [],
            "all_met": False,
            "remaining_blockers": ["acceptance.md is missing"],
        }
    text, error = _read_utf8(acceptance)
    if text is None:
        return {
            "run_id": run_id,
            "criteria": [],
            "all_met": False,
            "remaining_blockers": [f"acceptance.md cannot be read: {error}"],
        }
    reqs: set[str] = set()
    if spec.exists():
        spec_text, spec_error = _read_utf8(spec)
        if spec_text is None:
            return {
                "run_id": run_id,
                "criteria": [],
                "all_met": False,
                "remaining_blockers": [f"spec.md cannot be read: {spec_error}"],
            }
        reqs = extract_req_ids(spec_text)
    criteria: list[dict[str, str]] = []
    blockers: list[str] = []
    if re.search(r"\[ТРЕБУЕТ ПРОВЕРКИ\]", text):
        blockers.append("acceptance.md contains a [ТРЕБУЕТ ПРОВЕРКИ] marker")
    rows = _table_rows(text, "## 1. Матрица приёмки")
    for row in rows:
        if row and row[0].lower() == "req" and row[-1].lower() == "статус":
            continue  # table header, not a criterion
        status_text = row[-1] if row else ""
        if re.search(r"\b(PENDING|BLOCKED|FAIL)\b", status_text, re.IGNORECASE):
            mapped = "NOT_MET"
        elif _status_is_pass(status_text):
            mapped = "MET"
        else:
            mapped = "PARTIAL"
        criteria.append(
            {
                "id": row[0] if row else "",
                "description": row[1] if len(row) > 1 else "",
                "status": mapped,
                "evidence": row[2] if len(row) > 2 else "",
            }
        )
    for req in sorted(reqs):
        if not any(
            _row_has_req(row, req) and bool(row) and _status_is_pass(row[-1])
            for row in rows
        ):
            blockers.append(f"{req}: no PASS row in the acceptance matrix")
    for row in _table_rows(text, "## 2. Дефекты"):
        severity = next(
            (cell for cell in row if cell.lower() in {"critical", "high", "medium", "low"}), ""
        )
        status = row[-1] if row else ""
        if severity.lower() in {"critical", "high"} and status.lower() not in {
            "closed",
            "resolved",
            "fixed",
        }:
            blockers.append(f"{row[0] if row else '?'}: open {severity} defect ({status})")
    return {
        "run_id": run_id,
        "criteria": criteria,
        "all_met": bool(criteria) and not blockers,
        "remaining_blockers": blockers,
    }


def validate_artifact(  # noqa: C901
    run_dir: Path,
    spec: dict[str, Any],
    tasks: dict[str, Any] | None = None,
    *,
    stage_id: str | None = None,
) -> list[str]:
    """Validate one declared artifact spec, independently of its stage.

    This is what lets a work order say *which* artifact is still missing on a
    multi-role stage, instead of only "the stage is not valid yet".
    """
    errors: list[str] = []
    tasks = tasks or {}
    if spec.get("directory"):
        path = artifact_path(run_dir, spec, stage_id=stage_id)
        relative = path.relative_to(run_dir).as_posix() if _within(path, run_dir) else path.name
        if not path.exists() or not path.is_dir():
            errors.append(f"missing directory: {relative}")
        elif not any(
            item.is_file()
            and not item.is_symlink()
            and "__pycache__" not in item.relative_to(path).parts
            and item.suffix not in {".pyc", ".pyo"}
            for item in path.rglob("*")
        ):
            errors.append(f"directory is empty: {relative}")
        return errors
    if spec.get("per_task"):
        owners = [task for task in tasks.values() if task.get("stage") == spec.get("stage")]
        if not owners:
            owners = [task for task in tasks.values() if task.get("task_id") == spec.get("task_id")]
        if not owners:
            errors.append(f"no task to validate {spec.get('id', spec.get('path'))} against")
        for task in owners:
            path = artifact_path(
                run_dir, spec, task_id=task["task_id"], stage_id=stage_id
            )
            errors.extend(validate_markdown(path, list(spec.get("required_sections", []))))
            if spec.get("report") == "verification" and path.is_file():
                # A task report carries the task's own check command; `factory
                # verify` cannot be scoped to a task.
                errors.extend(validate_verification_report(path, require_deterministic_check=False))
        return errors
    if spec.get("per_pattern"):
        paths = pattern_paths(run_dir, spec)
        if not paths:
            errors.append(f"missing artifact pattern: {spec['path']}")
        for path in paths:
            errors.extend(validate_markdown(path, list(spec.get("required_sections", []))))
        return errors
    path = artifact_path(run_dir, spec, stage_id=stage_id)
    if spec.get("schema"):
        errors.extend(validate_json_artifact(path, Path(str(spec["schema"])).name))
    if spec.get("required_sections"):
        errors.extend(validate_markdown(path, list(spec["required_sections"])))
        if spec.get("report") == "verification" and path.is_file():
            errors.extend(validate_verification_report(path))
    elif not spec.get("schema") and not spec.get("directory") and not path.exists():
        errors.append(f"missing artifact: {path}")
    return errors


def validate_stage(  # noqa: C901
    run_dir: Path,
    stage: dict[str, Any],
    registry: dict[str, Any],
    tasks: dict[str, Any] | None = None,
    *,
    verification_policy: str | None = None,
) -> list[str]:
    errors: list[str] = []
    tasks = tasks or {}
    for artifact_id in stage["artifacts"]:
        spec = dict(registry["artifacts"][artifact_id])
        spec["id"] = artifact_id
        if not policy_allows(spec, verification_policy):
            continue
        if spec.get("per_task"):
            spec["stage"] = stage["id"]
        errors.extend(validate_artifact(run_dir, spec, tasks, stage_id=stage["id"]))
    if stage["id"] == "s1_spec":
        errors.extend(validate_traceability(run_dir))
    if stage["id"] == "s3_plan":
        errors.extend(validate_plan(run_dir))
    if stage["id"] == "s5_acceptance":
        errors.extend(validate_acceptance(run_dir))
    if stage["id"] == "s6_security":
        sbom_spec = registry["artifacts"].get("sbom")
        if sbom_spec:
            sbom_path = artifact_path(run_dir, sbom_spec, stage_id=stage["id"])
            if sbom_path.is_file():
                errors.extend(validate_sbom(sbom_path))
    if stage["id"] == "s2_architecture":
        contract_spec = registry["artifacts"].get("api_contract")
        if contract_spec:
            spec = dict(contract_spec)
            spec["id"] = "api_contract"
            contract = artifact_path(run_dir, spec, stage_id=stage["id"])
            if contract.exists():
                try:
                    contract_text = contract.read_text(encoding="utf-8")
                except (OSError, UnicodeDecodeError) as exc:
                    errors.append(f"{contract}: cannot read api contract: {exc}")
                else:
                    if re.search(r"\b(TODO|FIXME)\b", contract_text):
                        errors.append(f"{contract}: api contract still has TODO/FIXME markers")
    if stage["id"] == "s15_quarantine":
        from .quarantine import verify_lock

        lock_spec = dict(registry["artifacts"]["skills_lock"])
        lock_spec["id"] = "skills_lock"
        try:
            errors.extend(verify_lock(artifact_path(run_dir, lock_spec)))
        except FactoryError as exc:
            errors.append(str(exc))
    if stage["id"] == "s4_build":
        for task in tasks.values():
            if task.get("stage") == "s4_build" and task.get("status") != "accepted":
                errors.append(
                    f"task {task['task_id']} is not accepted (status={task.get('status')})"
                )
    return errors


def validate_templates() -> list[str]:
    errors: list[str] = []
    registry = load_artifacts()["artifacts"]
    for artifact_id, spec in registry.items():
        if not spec.get("template"):
            continue
        template = Path(__file__).resolve().parent / str(spec["template"])
        if not template.exists():
            errors.append(f"{artifact_id}: missing template {template}")
            continue
        if spec.get("required_sections") and template.suffix == ".tmpl":
            text, error = _read_utf8(template)
            if text is None:
                errors.append(f"{artifact_id}: cannot read template {template}: {error}")
                continue
            missing = check_sections(text, list(spec["required_sections"]))
            if missing:
                errors.append(f"{artifact_id}: template misses sections {missing}")
    return errors
