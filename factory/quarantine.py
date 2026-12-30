"""SkillSpector quarantine gate.

The gate is deliberately fail-closed:
- a crashed or incomplete scan never installs;
- only a complete SAFE/LOW scan with enough coverage auto-allows;
- CAUTION goes to a human;
- DO_NOT_INSTALL or HIGH/CRITICAL is purged;
- the lock records a directory hash, so replacing a file is detectable.
"""
from __future__ import annotations

import contextlib
import json
import math
import os
import re
import stat
import subprocess
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .config import load_json, validate_instance
from .errors import ConfigError, QuarantineError
from .journal import _locked, utc_now
from .paths import write_bytes_nofollow

AUTO_ALLOW = "AUTO_ALLOW"
ESCALATE_HUMAN = "ESCALATE_HUMAN"
BLOCK_INCOMPLETE = "BLOCK_INCOMPLETE"
BLOCK_RETRY = "BLOCK_RETRY"
REJECT_AND_PURGE = "REJECT_AND_PURGE"

# `approved_by` in the lock must name who allowed the skill in: a human
# approver (`human:<id>`) or the scanner's own auto-allow
# (`auto:skillspector`). Mirrored by the pattern in
# `schemas/skills-lock.schema.json`; enforced here too so a bad value fails
# before a scan is spent, with a message that says what to fix. Locks with
# any other historical format no longer validate — rewrite the approver to
# one of the two forms above.
APPROVED_BY_RE = re.compile(r"\A(human:[a-zA-Z0-9_-]+|auto:skillspector)\Z")
PASSING_ANALYZER_STATUSES = frozenset({"ok", "passed", "completed", "success"})


def _reject_json_constant(token: str) -> Any:
    raise QuarantineError(f"scanner report contains non-finite number: {token}")


def _mapping(data: dict[str, Any], key: str) -> dict[str, Any]:
    value = data.get(key)
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise QuarantineError(f"scanner report field {key!r} must be an object")
    return value


def validate_approved_by(approved_by: str) -> str:
    if not APPROVED_BY_RE.match(approved_by or ""):
        raise QuarantineError(
            f"approved_by must be 'human:<id>' or 'auto:skillspector', got {approved_by!r}"
        )
    return approved_by


@dataclass
class ScanResult:
    recommendation: str = "DO_NOT_INSTALL"
    severity: str = "CRITICAL"
    is_complete: bool = False
    coverage_percent: float = 0.0
    failed_analyzers: list[str] = field(default_factory=list)
    scanner_version: str = "unknown"
    skill_name: str = ""
    raw: dict[str, Any] = field(default_factory=dict)


def parse_report(data: dict[str, Any]) -> ScanResult:
    if not isinstance(data, dict):
        raise QuarantineError("scanner report must be a JSON object")
    risk = _mapping(data, "risk_assessment")
    completeness = _mapping(data, "analysis_completeness")
    statuses = completeness.get("analyzer_statuses")
    if statuses is None:
        statuses = []
    if not isinstance(statuses, list):
        raise QuarantineError("analysis_completeness.analyzer_statuses must be a list")
    failed: list[str] = []
    for item in statuses:
        if not isinstance(item, dict):
            raise QuarantineError("analyzer status entry must be an object")
        status = str(item.get("status", "")).lower()
        if status not in PASSING_ANALYZER_STATUSES:
            failed.append(str(item.get("analyzer_id", "unknown")))
    metadata = _mapping(data, "metadata")
    skill = _mapping(data, "skill")
    raw_coverage = completeness.get("coverage_percent", 0.0)
    try:
        coverage = float(raw_coverage if raw_coverage is not None else 0.0)
    except (TypeError, ValueError) as exc:
        raise QuarantineError(f"coverage_percent is not a number: {raw_coverage!r}") from exc
    if not math.isfinite(coverage):
        raise QuarantineError(f"coverage_percent must be finite: {raw_coverage!r}")
    return ScanResult(
        recommendation=str(risk.get("recommendation", "DO_NOT_INSTALL")).upper(),
        severity=str(risk.get("severity", "CRITICAL")).upper(),
        is_complete=completeness.get("is_complete") is True,
        coverage_percent=coverage,
        failed_analyzers=failed,
        scanner_version=str(metadata.get("skillspector_version", "unknown")),
        skill_name=str(skill.get("name", "")),
        raw=data,
    )


def decide(exit_code: int, result: ScanResult, min_coverage: float = 95.0) -> str:
    if result.recommendation == "DO_NOT_INSTALL" or result.severity in {"HIGH", "CRITICAL"}:
        return REJECT_AND_PURGE
    if not result.is_complete or result.failed_analyzers:
        return BLOCK_INCOMPLETE
    if result.coverage_percent < min_coverage:
        return BLOCK_INCOMPLETE
    if exit_code != 0:
        # A scan that did not finish cleanly is not evidence of safety.
        return BLOCK_RETRY
    if (
        result.recommendation == "SAFE"
        and result.severity == "LOW"
        and result.coverage_percent >= min_coverage
    ):
        return AUTO_ALLOW
    if result.recommendation == "CAUTION" and result.severity in {"LOW", "MEDIUM"}:
        return ESCALATE_HUMAN
    return REJECT_AND_PURGE


def _reject_unsafe_skill_tree(path: Path) -> None:
    """Reject symlinks and special files in skill directory BEFORE scanning.

    This prevents secret exfiltration via symlinks and hangs on FIFOs
    before the external scanner is invoked.
    """
    if path.is_symlink():
        raise QuarantineError(f"symlink forbidden in skill directory: {path}")
    for item in path.rglob("*"):
        if item.is_symlink():
            raise QuarantineError(f"symlink forbidden in skill directory: {item}")
        if not item.is_dir() and not item.is_file():
            raise QuarantineError(f"special file forbidden in skill directory: {item}")
        if "__pycache__" in item.relative_to(path).parts:
            raise QuarantineError(f"__pycache__ is forbidden in skill directory: {item}")


def scan_skill(
    path: Path,
    *,
    scanner: str = "skillspector",
    min_coverage: float = 95.0,
    no_llm: bool = False,
    timeout: int = 600,
    runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> tuple[int, ScanResult, str]:
    # Check for unsafe files BEFORE resolving and BEFORE running scanner
    _reject_unsafe_skill_tree(path)
    path = path.resolve()
    if not path.exists():
        raise QuarantineError(f"skill path does not exist: {path}")
    with tempfile.TemporaryDirectory(prefix="factory-scan-") as tmp:
        report_path = Path(tmp) / "report.json"
        command = [
            scanner, "scan", str(path),
            "--format", "json",
            "--output", str(report_path),
            "--fail-on-incomplete",
            "--min-coverage", str(min_coverage),
        ]
        if no_llm:
            command.append("--no-llm")
        run = runner or subprocess.run
        try:
            if runner is not None:
                completed = run(
                    command,
                    capture_output=True,
                    text=True,
                    timeout=timeout,
                    check=False,
                    report_path=report_path,
                )
            else:
                completed = run(
                    command,
                    capture_output=True,
                    text=True,
                    timeout=timeout,
                    check=False,
                )
        except FileNotFoundError as exc:
            raise QuarantineError(f"scanner not found: {scanner}") from exc
        except subprocess.TimeoutExpired as exc:
            raise QuarantineError(f"scanner timed out after {timeout}s") from exc
        output = (completed.stdout or "") + (completed.stderr or "")
        if not report_path.exists():
            raise QuarantineError(f"scanner produced no JSON report; output:\n{output[-2000:]}")
        try:
            data = json.loads(
                report_path.read_text(encoding="utf-8"),
                parse_constant=_reject_json_constant,
            )
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise QuarantineError(f"scanner report is not valid JSON: {exc}") from exc
        return int(completed.returncode), parse_report(data), output


def hash_skill_dir(path: Path) -> str:
    """Hash relative paths plus file bytes; order is deterministic.

    Symlinks are refused: a skill must be a self-contained directory, and a
    link could point at ~/.ssh or any file outside the quarantine.
    """
    import hashlib

    if path.is_symlink():
        raise QuarantineError(f"symlink forbidden in skill directory: {path}")
    digest = hashlib.sha256()
    files = []
    for item in path.rglob("*"):
        if item.is_symlink():
            raise QuarantineError(f"symlink forbidden in skill directory: {item}")
        if item.is_dir():
            continue
        if not item.is_file():
            raise QuarantineError(f"special file forbidden in skill directory: {item}")
        if "__pycache__" in item.relative_to(path).parts:
            raise QuarantineError(f"__pycache__ is forbidden in skill directory: {item}")
        files.append(item)
    files.sort(key=lambda item: item.relative_to(path).as_posix())
    if not files:
        raise QuarantineError(f"skill directory is empty: {path}")
    for file in files:
        digest.update(str(file.relative_to(path)).replace(os.sep, "/").encode("utf-8"))
        digest.update(b"\0")
        # CRLF -> LF: a lock written on one platform must verify on another,
        # where git autocrlf may check the same skill out with CRLF endings.
        digest.update(file.read_bytes().replace(b"\r\n", b"\n"))
        digest.update(b"\0")
    return digest.hexdigest()


def make_lock_entry(
    *,
    name: str,
    pack: str,
    commit: str,
    path: str,
    skill_dir: Path,
    license: str,
    model_invocable: bool,
    result: ScanResult,
    approved_by: str,
    scanner_name: str = "skillspector",
) -> dict[str, Any]:
    validate_approved_by(approved_by)
    return {
        "name": name,
        "pack": pack,
        "commit": commit or "local",
        "path": path.replace(os.sep, "/"),
        "sha256": hash_skill_dir(skill_dir),
        "license": license,
        "model_invocable": bool(model_invocable),
        "scanner": {
            "name": scanner_name,
            "version": result.scanner_version,
            "severity": result.severity,
            "recommendation": result.recommendation,
            "is_complete": result.is_complete,
            "coverage_percent": result.coverage_percent,
            "scanned_at": utc_now(),
        },
        "approved_by": approved_by,
    }


def load_lock(path: Path) -> dict[str, Any]:
    if path.is_symlink():
        raise ConfigError(f"skills lock must not be a symlink: {path}")
    if not path.exists():
        return {"schema_version": "1.0.0", "skills": []}
    data = load_json(path)
    schema = load_json(Path(__file__).resolve().parent / "schemas" / "skills-lock.schema.json")
    validate_instance(data, schema, str(path))
    if not isinstance(data, dict):
        raise ConfigError(f"skills lock must be a JSON object: {path}")
    return data


def _lock_content(path: Path, data: dict[str, Any]) -> bytes:
    schema = load_json(Path(__file__).resolve().parent / "schemas" / "skills-lock.schema.json")
    validate_instance(data, schema, str(path))
    return (json.dumps(data, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


def write_lock(path: Path, data: dict[str, Any]) -> None:
    content = _lock_content(path, data)
    path.parent.mkdir(parents=True, exist_ok=True)
    write_bytes_nofollow(path, content, append=False)


def _has_symlink_component(root: Path, rel: Path) -> bool:
    if rel.is_absolute() or ".." in rel.parts:
        return False
    probe = root
    for part in rel.parts:
        probe = probe / part
        if probe.is_symlink():
            return True
    return False


def _lock_duplicate_errors(entries: list[dict[str, Any]]) -> list[str]:
    """Duplicate names or paths in one lock are corruption, not two skills."""
    errors: list[str] = []
    seen_names: set[str] = set()
    seen_paths: set[str] = set()
    for entry in entries:
        name = str(entry.get("name", ""))
        entry_path = Path(str(entry.get("path", ""))).as_posix()
        if name in seen_names:
            errors.append(f"{name}: duplicate skill name in lock")
        elif entry_path in seen_paths:
            errors.append(f"{name}: duplicate skill path in lock: {entry_path}")
        seen_names.add(name)
        seen_paths.add(entry_path)
    return errors


def add_lock_entry(
    path: Path,
    entry: dict[str, Any],
    *,
    before_write: Callable[[], None] | None = None,
) -> dict[str, Any]:
    with _locked(path.with_name(path.name + ".lock")):
        data = load_lock(path)
        data["skills"] = [item for item in data["skills"] if item.get("name") != entry["name"]]
        data["skills"].append(entry)
        # Check for duplicate paths BEFORE writing
        dup_errors = _lock_duplicate_errors(data["skills"])
        if dup_errors:
            raise QuarantineError("; ".join(dup_errors))
        content = _lock_content(path, data)
        if before_write is not None:
            before_write()
        path.parent.mkdir(parents=True, exist_ok=True)
        write_bytes_nofollow(path, content, append=False)
        return data


def verify_lock(
    path: Path, skills_root: Path | None = None, *, min_coverage: float = 95.0
) -> list[str]:
    try:
        data = load_lock(path)
    except ConfigError as exc:
        return [str(exc)]
    root = (skills_root or path.parent).resolve()
    errors = _lock_duplicate_errors(data.get("skills", []))
    for entry in data.get("skills", []):
        rel = Path(str(entry.get("path", "")))
        if rel.is_absolute() or ".." in rel.parts:
            errors.append(
                f"{entry.get('name')}: path must stay inside the skills root: {rel}"
            )
            continue
        if _has_symlink_component(root, rel):
            errors.append(f"{entry.get('name')}: symlink forbidden in skill path: {rel}")
            continue
        candidate = (root / rel).resolve()
        if candidate == root:
            errors.append(f"{entry.get('name')}: path must name a skill directory, not the skills root")
            continue
        if root not in candidate.parents:
            errors.append(f"{entry.get('name')}: path escapes skills root")
            continue
        if not candidate.exists():
            errors.append(f"{entry.get('name')}: locked path does not exist: {candidate}")
            continue
        try:
            actual = hash_skill_dir(candidate)
        except (QuarantineError, OSError) as exc:
            errors.append(str(exc))
            continue
        if actual != entry.get("sha256"):
            errors.append(f"{entry.get('name')}: sha256 mismatch (file substituted or changed)")
        scanner = entry.get("scanner") or {}
        if not entry.get("commit") or entry.get("commit") == "":
            errors.append(f"{entry.get('name')}: missing commit")
        rec = scanner.get("recommendation")
        human_ok = (
            rec == "CAUTION"
            and str(entry.get("approved_by", "")).startswith("human:")
            and scanner.get("severity", "CRITICAL") in {"LOW", "MEDIUM"}
            and float(scanner.get("coverage_percent", 0.0)) >= min_coverage
        )
        safe_ok = (
            rec == "SAFE"
            and scanner.get("severity", "CRITICAL") == "LOW"
            and float(scanner.get("coverage_percent", 0.0)) >= min_coverage
        )
        if not scanner.get("is_complete") or not (safe_ok or human_ok):
            errors.append(f"{entry.get('name')}: not approved by a complete SAFE scan")
    return errors


def remove_lock_entry(path: Path, name: str) -> None:
    if not path.exists():
        return
    with _locked(path.with_name(path.name + ".lock")):
        data = load_lock(path)
        remaining = [item for item in data.get("skills", []) if item.get("name") != name]
        if len(remaining) == len(data.get("skills", [])):
            return
        data["skills"] = remaining
        write_lock(path, data)


def purge_quarantined_skill(skill_dir: Path) -> bool:
    """Delete a rejected skill only when it is a strict child of a .quarantine dir.

    Checks that no intermediate component is a symlink to prevent
    deletion of files outside the quarantine directory.
    """
    # Check that skill_dir itself is not a symlink
    if skill_dir.is_symlink():
        return False

    # Check intermediate symlinks from .quarantine to skill_dir
    try:
        quarantine_parent = None
        for parent in skill_dir.parents:
            if parent.name == ".quarantine":
                quarantine_parent = parent
                break
        if quarantine_parent is None:
            return False

        # Check each component from .quarantine to skill_dir for symlinks
        relative = skill_dir.relative_to(quarantine_parent)
        probe = quarantine_parent
        for part in relative.parts:
            probe = probe / part
            if probe.is_symlink():
                return False
    except ValueError:
        return False

    import shutil

    # The scanner may leave files read-only; chmod the tree first so rmtree can
    # actually delete it, then report whether the directory is gone.
    def grant(target: Path) -> None:
        try:
            mode = target.lstat().st_mode
        except OSError:
            return
        if stat.S_ISLNK(mode):
            return
        with contextlib.suppress(OSError):
            os.chmod(target, stat.S_IRWXU)
        if not stat.S_ISDIR(mode):
            return
        try:
            children = list(target.iterdir())
        except OSError:
            return
        for child in children:
            grant(child)

    grant(skill_dir)
    shutil.rmtree(skill_dir, ignore_errors=True)
    return not skill_dir.exists()


def quarantine_skill(
    skill_dir: Path,
    *,
    name: str,
    pack: str,
    commit: str,
    license: str,
    lock_path: Path,
    approved_by: str = "auto:skillspector",
    approval_token: str | None = None,
    run_id: str | None = None,
    scanner: str = "skillspector",
    min_coverage: float = 95.0,
    no_llm: bool = False,
    runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> tuple[str, ScanResult, dict[str, Any] | None]:
    skill_dir = Path(skill_dir)
    lock_path = Path(lock_path)
    if ".." in skill_dir.parts or ".." in lock_path.parts:
        raise QuarantineError("skill and lock paths must not contain '..'")
    lock_base = Path(os.path.abspath(lock_path.parent))
    lexical_skill = Path(os.path.abspath(skill_dir))
    try:
        lexical_relative = lexical_skill.relative_to(lock_base)
    except ValueError as exc:
        raise QuarantineError(
            f"skill directory must be a subdirectory of the lock root {lock_base}: {skill_dir}"
        ) from exc
    if skill_dir.is_symlink() or _has_symlink_component(lock_base, lexical_relative):
        raise QuarantineError(f"symlink forbidden in skill directory: {skill_dir}")
    lock_root = lock_path.parent.resolve()
    resolved_skill = skill_dir.resolve()
    if resolved_skill == lock_root or not resolved_skill.is_relative_to(lock_root):
        raise QuarantineError(
            f"skill directory must be a subdirectory of the lock root {lock_root}: {skill_dir}"
        )
    if _has_symlink_component(lock_root, resolved_skill.relative_to(lock_root)):
        raise QuarantineError(f"symlink forbidden in skill directory: {skill_dir}")
    validate_approved_by(approved_by)

    # Capture pre-hash BEFORE scan to detect TOCTOU
    pre_hash = hash_skill_dir(skill_dir)

    exit_code, result, _ = scan_skill(
        skill_dir, scanner=scanner, min_coverage=min_coverage, no_llm=no_llm, runner=runner
    )
    action = decide(exit_code, result, min_coverage)
    effective_name = name or result.skill_name or skill_dir.name
    entry = None
    human_approved_caution = (
        action == ESCALATE_HUMAN
        and approved_by.startswith("human:")
        and result.severity in {"LOW", "MEDIUM"}
    )
    human_auto_allow = action == AUTO_ALLOW and approved_by.startswith("human:")
    pending_jti: str | None = None
    if human_approved_caution or human_auto_allow:
        from .engine.gates import _verify_approval_token

        pending_jti = _verify_approval_token(
            run_id or "quarantine",
            effective_name,
            approved_by,
            approval_token,
            "quarantine-approve",
        )
    if action == AUTO_ALLOW or human_approved_caution:
        # Verify directory hasn't changed during scan (TOCTOU protection)
        post_hash = hash_skill_dir(skill_dir)
        if post_hash != pre_hash:
            raise QuarantineError("skill directory changed during scan")
        relative = resolved_skill.relative_to(lock_root).as_posix()
        entry = make_lock_entry(
            name=effective_name, pack=pack, commit=commit, path=relative, skill_dir=skill_dir,
            license=license, model_invocable=True, result=result, approved_by=approved_by,
            scanner_name=scanner,
        )
        # The human token is spent only after the entry hashes and the merged
        # lock document validates: a failed install must not burn the JTI.
        spend = None
        if pending_jti is not None:
            from .engine.gates import _spend_jti

            spend = lambda: _spend_jti(pending_jti)  # noqa: E731
        add_lock_entry(lock_path, entry, before_write=spend)
    elif action == REJECT_AND_PURGE:
        remove_lock_entry(lock_path, effective_name)
        purge_quarantined_skill(skill_dir)
    return action, result, entry