"""Append-only, hash-chained flight recorder.

Design rules:
- one writer at a time via an advisory file lock;
- `seq` and `prev_hash` are read and written inside the lock;
- every event is validated against `schemas/event.schema.json`;
- `PASS` is only accepted from the independent verifier, except for human
  gate/risk decisions;
- `state.json` is updated atomically with the last hash and event count, which
  makes tail truncation detectable;
- `AUDIT_TRAIL.md` is a rendered mirror, never a second source of truth.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import is_human_approver, validate_against_schema
from .errors import ConfigError, JournalError
from .logging import get_logger
from .paths import (
    _read_utf8,
    acquire_windows_lock,
    ensure_within,
    release_windows_lock,
    write_bytes_nofollow,
)

try:  # Linux/macOS
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]
try:  # Windows
    import msvcrt
except ImportError:  # pragma: no cover - POSIX
    msvcrt = None  # type: ignore[assignment]

GENESIS_PREV_HASH = "0" * 64
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
VERIFIER_ROLE = "02-independent-verifier"
EVENT_TYPES = {
    "INIT", "STAGE_RESET", "TASK_ADD", "TASK_CLAIM", "TASK_DONE", "TASK_RESET",
    "ARTIFACT_SUBMIT", "ARTIFACT_RERECORD", "GATE_DECISION", "VERIFY", "VETO",
    "REWORK", "RISK_ACCEPTANCE", "SKILL_INSTALL",
}
VERDICTS = {"INIT_OK", "DRAFT", "PASS", "FAIL", "PARTIAL", "NEEDS_HUMAN", "ACCEPTED_RISK", "BLOCKED"}
HUMAN_EXEMPT = {"GATE_DECISION", "RISK_ACCEPTANCE"}
# Events that bind the hash of an artifact to the file on disk.  `verify`
# compares the newest of these per path with the file.
ARTIFACT_RECORDS = {"GATE_DECISION", "TASK_DONE", "VERIFY", "ARTIFACT_SUBMIT", "ARTIFACT_RERECORD"}


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _reject_json_constant(token: str) -> Any:
    """NaN/Infinity have no JSON spelling; a journal line with one is corrupt."""
    raise ValueError(f"non-finite JSON number {token!r} is not allowed")


def canonical_json(data: dict[str, Any]) -> str:
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def compute_event_hash(prev_hash: str, payload_without_hash: dict[str, Any]) -> str:
    raw = (prev_hash + canonical_json(payload_without_hash)).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


@contextmanager
def _locked(lock_path: Path) -> Iterator[None]:
    """Exclusive advisory lock around read-tail/write/update.

    POSIX uses `flock`; Windows has no `fcntl`, and silently dropping the lock
    would let two processes mint the same `seq`/`prev_hash`.  `msvcrt.locking`
    locks one byte at offset 0 of the same file, with the same exclusive
    semantics; a mixed POSIX/Windows share is not supported, which matches the
    rest of the toolchain.
    """
    if fcntl is None and msvcrt is None:  # pragma: no cover - no known platform
        raise JournalError("no file locking primitive is available on this platform")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    if lock_path.is_symlink():
        raise JournalError(f"refusing symlinked lock file: {lock_path}")
    if hasattr(os, "O_NOFOLLOW"):
        try:
            fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o644)
        except OSError as exc:
            raise JournalError(f"refusing to open lock file {lock_path}: {exc}") from exc
        handle = os.fdopen(fd, "a+b")
    else:
        handle = lock_path.open("a+b")
    with handle:
        if fcntl is not None:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        else:  # Windows
            try:
                acquire_windows_lock(handle)
            except TimeoutError as exc:
                raise JournalError(
                    f"timed out waiting for journal lock {lock_path}: {exc}"
                ) from exc
            except OSError as exc:
                raise JournalError(f"cannot lock journal {lock_path}: {exc}") from exc
        try:
            yield
        finally:
            if fcntl is not None:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            else:  # Windows
                release_windows_lock(handle)


@contextmanager
def run_lock(run_dir: Path) -> Iterator[None]:
    """The single transaction lock for one run.

    Every state mutation must run inside this lock.  `record_event` writes the
    journal line and updates the in-memory state anchor, but never saves the
    state itself; the caller saves after the journal write succeeded.  A crash
    therefore leaves a journal entry that the state has not acknowledged
    (`verify` reports it) instead of a state that claims an event which was
    never written.
    """
    with _locked(run_dir / "blackbox.lock"):
        yield


def read_events(log_path: Path) -> list[dict[str, Any]]:
    if log_path.is_symlink():
        raise JournalError(f"journal must not be a symlink: {log_path}")
    if not log_path.exists():
        return []
    text, error = _read_utf8(log_path)
    if text is None:
        if isinstance(error, UnicodeDecodeError):
            raise JournalError(f"{log_path}: journal is not valid UTF-8: {error}") from error
        raise JournalError(f"{log_path}: cannot read journal: {error}") from error
    events: list[dict[str, Any]] = []
    for number, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        try:
            event = json.loads(line, parse_constant=_reject_json_constant)
        except json.JSONDecodeError as exc:
            raise JournalError(f"{log_path}:{number}: invalid JSON: {exc}") from exc
        except ValueError as exc:
            raise JournalError(f"{log_path}:{number}: {exc}") from exc
        if not isinstance(event, dict):
            raise JournalError(f"{log_path}:{number}: event must be a JSON object")
        events.append(event)
    return events


def in_verdict_scope(
    event: dict[str, Any], *, stage_id: str, task_id: str | None
) -> bool:
    """Is this event the verdict of this subject?

    A stage verdict is the stage's own — a task's verdict is about that task
    alone.  The engine and the verifier must read the scope the same way, or
    one of them will call a verdict fresh while the other calls it stale.
    """
    if task_id is None:
        return str(event.get("stage") or "") == stage_id and not event.get("task_id")
    return str(event.get("task_id") or "") == task_id


def _write_all(fd: int, payload: bytes) -> None:
    """Write every byte or fail.

    `write(2)` is allowed to write less than it was given.  A short write
    would leave a half line in the middle of the journal, and every later
    read of it would stop on invalid JSON — the run would be unreadable
    because of a partial append.
    """
    view = memoryview(payload)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise JournalError("journal write made no progress")
        view = view[written:]


def _reject_symlink_components(run_dir: Path, candidate: Path) -> None:
    if ".." in candidate.parts:
        # `abspath` would normalise the traversal away before the containment
        # check, turning `run/../outside` into a path that is not under run.
        raise JournalError(f"artifact path must not contain '..': {candidate}")
    root = Path(os.path.abspath(run_dir))
    target = Path(os.path.abspath(candidate))
    try:
        parts = target.relative_to(root).parts
    except ValueError:
        return
    probe = root
    for part in parts:
        probe = probe / part
        if probe.is_symlink():
            raise JournalError(f"artifact path must not contain a symlink: {probe}")


def _normalise_artifacts(run_dir: Path, artifacts: Iterable[str | dict[str, Any]]) -> list[dict[str, Any]]:  # noqa: C901
    result: list[dict[str, Any]] = []
    for item in artifacts:
        if isinstance(item, dict):
            path = str(item.get("path", ""))
            if not path:
                raise JournalError("artifact object must contain path")
            if "sha256" in item and "bytes" in item:
                candidate = Path(path)
                # Pre-hashed entries are produced by the trusted collectors
                # (which already resolved root artifacts): validate the path
                # lexically instead of resolving it against run_dir, or a stray
                # symlink there would break a root artifact record.
                if "\\" in path:
                    raise JournalError(
                        f"artifact path must not contain a backslash: {path!r}"
                    )
                if candidate.is_absolute():
                    raise JournalError(f"artifact path must not be absolute: {path!r}")
                if ".." in candidate.parts:
                    raise JournalError(f"artifact path must not contain '..': {path!r}")
                digest = item["sha256"]
                if not isinstance(digest, str) or not SHA256_RE.fullmatch(digest):
                    raise JournalError(
                        f"artifact sha256 must be 64 lowercase hex characters: {digest!r}"
                    )
                raw_bytes = item["bytes"]
                if (
                    isinstance(raw_bytes, bool)
                    or not isinstance(raw_bytes, int)
                    or raw_bytes < 0
                ):
                    raise JournalError(
                        f"artifact bytes must be a non-negative integer: {raw_bytes!r}"
                    )
                entry = {"path": path, "sha256": digest, "bytes": raw_bytes}
                if "old_sha256" in item:
                    old_digest = item["old_sha256"]
                    if not isinstance(old_digest, str) or not SHA256_RE.fullmatch(old_digest):
                        raise JournalError(
                            "artifact old_sha256 must be 64 lowercase hex characters: "
                            f"{old_digest!r}"
                        )
                    entry["old_sha256"] = old_digest
                result.append(entry)
                continue
            candidate = Path(path)
            if not candidate.is_absolute():
                candidate = run_dir / candidate
        else:
            candidate = Path(item)
            if not candidate.is_absolute():
                candidate = run_dir / candidate
            path = str(item)
        _reject_symlink_components(run_dir, candidate)
        if not candidate.exists() or not candidate.is_file():
            raise JournalError(f"artifact does not exist: {candidate}")
        try:
            ensure_within(candidate, run_dir)
        except Exception as exc:
            raise JournalError(str(exc)) from exc
        result.append({"path": path, "sha256": sha256_file(candidate), "bytes": candidate.stat().st_size})
    return result


def _check_rerecord_artifacts(event_type: str, artifacts: list[dict[str, Any]]) -> None:
    """A re-record must name both hashes for every artifact it rebinds."""
    if event_type != "ARTIFACT_RERECORD":
        return
    if not artifacts:
        raise JournalError("ARTIFACT_RERECORD requires at least one artifact")
    for item in artifacts:
        if not item.get("old_sha256"):
            raise JournalError(
                f"ARTIFACT_RERECORD requires old_sha256 for {item.get('path')!r}"
            )
        if str(item.get("old_sha256")) == str(item.get("sha256")):
            raise JournalError(
                f"ARTIFACT_RERECORD of {item.get('path')!r} has an unchanged hash"
            )


def _check_verify_artifacts(event_type: str, artifacts: list[dict[str, Any]]) -> None:
    """A VERIFY event without the report it judged proves nothing."""
    if event_type != "VERIFY":
        return
    if not artifacts:
        raise JournalError("VERIFY requires the verification report artifact")
    if not any(str(item.get("path", "")).endswith("verification.md") for item in artifacts):
        raise JournalError("VERIFY must record the verification report path")


def _check_semantics(  # noqa: C901
    event_type: str,
    role: str,
    verdict: str,
    verified_by: str,
    evidence: list[str],
    reason: str = "",
) -> None:
    if event_type not in EVENT_TYPES:
        raise JournalError(f"unknown event_type: {event_type}")
    if verdict not in VERDICTS:
        raise JournalError(f"unknown verdict status: {verdict}")
    if role == "00-orchestrator" and event_type == "INIT" and verdict != "INIT_OK":
        raise JournalError("INIT must use INIT_OK")
    if event_type == "INIT" and role != "00-orchestrator":
        raise JournalError("INIT must be written by 00-orchestrator")
    if event_type == "ARTIFACT_RERECORD":
        # Re-record is an owner's explicit act, not a verification verdict: it
        # never carries PASS, and it is worthless without a stated reason.
        if verdict != "DRAFT":
            raise JournalError("ARTIFACT_RERECORD must use DRAFT, not a verdict")
        if not str(reason).strip():
            raise JournalError("ARTIFACT_RERECORD requires a non-empty reason")
        if not evidence:
            raise JournalError("ARTIFACT_RERECORD requires at least one evidence reference")
    if event_type == "VERIFY":
        # The independent verifier's verdict is a fact about a report, not a
        # producer's opinion.  Only role 02 writes it, and only PASS or FAIL.
        if role != VERIFIER_ROLE or verified_by != role:
            raise JournalError("VERIFY must be written by 02-independent-verifier")
        if verdict not in {"PASS", "FAIL"}:
            raise JournalError("VERIFY must use verdict PASS or FAIL")
        if not evidence:
            raise JournalError("VERIFY requires at least one evidence reference")
    if event_type == "RISK_ACCEPTANCE":
        if verdict != "ACCEPTED_RISK":
            raise JournalError("RISK_ACCEPTANCE must use ACCEPTED_RISK")
        if not str(verified_by).startswith("human:") or not is_human_approver(str(verified_by)):
            raise JournalError("RISK_ACCEPTANCE must be signed by a human:<id> approver")
        if not evidence:
            raise JournalError("RISK_ACCEPTANCE requires at least one evidence reference")
    if verdict == "PARTIAL":
        # A partial approval is a gate bookkeeping fact (one of N required
        # approvers said yes), never a verdict about artifacts: it may only
        # ride on a GATE_DECISION and must say what it rests on.
        if event_type != "GATE_DECISION":
            raise JournalError("PARTIAL is only allowed for GATE_DECISION")
        if not evidence:
            raise JournalError("PARTIAL requires at least one evidence reference")
    if verdict == "PASS" and event_type not in HUMAN_EXEMPT:
        if role != VERIFIER_ROLE or verified_by != role:
            raise JournalError(
                "Producer != Verifier: only 02-independent-verifier may record PASS "
                "for artifact events"
            )
        if not evidence:
            raise JournalError("PASS requires at least one evidence reference")
    if verdict in {"FAIL", "BLOCKED"} and not evidence:
        raise JournalError(f"{verdict} requires at least one evidence reference")


def _load_state_file(run_dir: Path) -> dict[str, Any] | None:
    path = run_dir / "state.json"
    if path.is_symlink():
        raise JournalError(f"state.json must not be a symlink: {path}")
    if not path.exists():
        return None
    text, error = _read_utf8(path)
    if text is None:
        if isinstance(error, UnicodeDecodeError):
            raise JournalError(f"state.json: invalid UTF-8: {error}") from error
        raise JournalError(f"state.json: cannot read: {error}") from error
    try:
        data = json.loads(text, parse_constant=_reject_json_constant)
    except ValueError as exc:
        raise JournalError(f"state.json: invalid JSON: {exc}") from exc
    return data if isinstance(data, dict) else None


def _save_state_file(run_dir: Path, state: dict[str, Any]) -> None:
    path = run_dir / "state.json"
    payload = (json.dumps(state, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    write_bytes_nofollow(path, payload, append=False)


def record_event(
    run_dir: Path,
    state: dict[str, Any] | None,
    *,
    stage: str,
    task_id: str | None,
    role: str,
    event_type: str,
    why: str,
    for_what: str,
    action: str,
    verdict_status: str,
    verified_by: str,
    artifacts: Iterable[str | dict[str, Any]] = (),
    model_tier: str = "tier-2-balanced",
    model_id: str = "runtime-default",
    reasoning_effort: str = "medium",
    reason_code: str = "",
    evidence: Iterable[str] = (),
    parent_event_id: str | None = None,
    reason: str = "",
) -> dict[str, Any]:
    """Append one event while the caller holds `run_lock`.

    The log line is written first; the in-memory state anchor is updated
    afterwards.  The caller must persist the state only after this returns.
    """
    run_dir = run_dir.resolve()
    log_path = run_dir / "blackbox.jsonl"
    if log_path.is_symlink():
        raise JournalError(f"refusing to append through a symlink: {log_path}")
    evidence_list = [str(x) for x in evidence]
    reason = str(reason)
    _check_semantics(event_type, role, verdict_status, verified_by, evidence_list, reason)
    prepared_artifacts = _normalise_artifacts(run_dir, artifacts)
    _check_rerecord_artifacts(event_type, prepared_artifacts)
    _check_verify_artifacts(event_type, prepared_artifacts)

    events = read_events(log_path)
    seq = len(events) + 1
    prev_hash = events[-1]["hash"] if events else GENESIS_PREV_HASH
    if state is not None and (
        state.get("event_count") != len(events) or state.get("last_event_hash") != prev_hash
    ):
        # A later CLI command that trusted its own stale state would otherwise
        # overwrite the anchor with a lower seq after a tail truncation and
        # launder the truncation.  The journal is the source of truth: a state
        # that disagrees with its head is a broken run, not a fresh start.
        raise JournalError(
            "state anchor does not match the journal head: "
            f"state event_count={state.get('event_count')!r}, journal has {len(events)} events; "
            f"state last_event_hash={state.get('last_event_hash')!r}, "
            f"journal head is {prev_hash!r}"
        )
    payload: dict[str, Any] = {
        "event_id": f"EVT-{seq:06d}",
        "run_id": run_dir.name,
        "seq": seq,
        "timestamp_utc": utc_now(),
        "stage": stage,
        "task_id": task_id,
        "role": role,
        "event_type": event_type,
        "model": {
            "tier": model_tier,
            "model_id": model_id,
            "effort": reasoning_effort,
        },
        "why": why,
        "for_what": for_what,
        "action": action,
        "artifacts": prepared_artifacts,
        "verdict": {
            "status": verdict_status,
            "verified_by": verified_by,
            **({"reason_code": reason_code} if reason_code else {}),
            **({"evidence": evidence_list} if evidence_list else {}),
        },
        "parent_event_id": parent_event_id,
        "prev_hash": prev_hash,
    }
    if reason:
        # Top-level `reason` is what makes a re-record auditable in isolation.
        # Other event types omit the key, so their hashes are unchanged.
        payload["reason"] = reason
    event_hash = compute_event_hash(prev_hash, payload)
    event = {**payload, "hash": event_hash}
    validate_against_schema(event, "event.schema.json", f"event {event['event_id']}")

    line = canonical_json(event) + "\n"
    flags = os.O_APPEND | os.O_CREAT | os.O_WRONLY
    if hasattr(os, "O_NOFOLLOW"):
        # O_NOFOLLOW закрывает гонку между проверкой выше и открытием: подмена
        # журнала ссылкой не проходит даже в этот миг.
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(log_path, flags, 0o644)
    except OSError as exc:
        raise JournalError(f"refusing to append journal {log_path}: {exc}") from exc
    try:
        _write_all(fd, line.encode("utf-8"))
        os.fsync(fd)
    finally:
        os.close(fd)
    if state is not None:
        state["last_event_hash"] = event_hash
        state["event_count"] = seq
        state["updated_at"] = event["timestamp_utc"]
    try:
        append_audit_row(run_dir, event)
    except (OSError, JournalError) as exc:
        # The mirror is a view of the journal, not a second source of truth.
        # Its failure must not undo a committed event: the event is in the
        # journal and the anchor has moved.  The mirror is rebuilt from the
        # journal (`factory log audit --rebuild`), and the operator is told
        # that it is stale.
        if state is not None:
            state["mirror_error"] = f"AUDIT_TRAIL.md: {exc}"
    return event


def append_event(
    run_dir: Path,
    *,
    stage: str,
    task_id: str | None,
    role: str,
    event_type: str,
    why: str,
    for_what: str,
    action: str,
    verdict_status: str,
    verified_by: str,
    artifacts: Iterable[str | dict[str, Any]] = (),
    model_tier: str = "tier-2-balanced",
    model_id: str = "runtime-default",
    reasoning_effort: str = "medium",
    reason_code: str = "",
    evidence: Iterable[str] = (),
    parent_event_id: str | None = None,
    reason: str = "",
) -> dict[str, Any]:
    """Standalone append for callers that do not own a transaction.

    Engine mutations must use `run_lock` + `record_event`; this wrapper exists
    for one-off writers (quarantine installs) and keeps the old behaviour.
    """
    run_dir = run_dir.resolve()
    run_dir.mkdir(parents=True, exist_ok=True)
    with run_lock(run_dir):
        state = _load_state_file(run_dir)
        event = record_event(
            run_dir,
            state,
            stage=stage,
            task_id=task_id,
            role=role,
            event_type=event_type,
            why=why,
            for_what=for_what,
            action=action,
            verdict_status=verdict_status,
            verified_by=verified_by,
            artifacts=artifacts,
            model_tier=model_tier,
            model_id=model_id,
            reasoning_effort=reasoning_effort,
            reason_code=reason_code,
            evidence=evidence,
            parent_event_id=parent_event_id,
            reason=reason,
        )
        if state is not None:
            _save_state_file(run_dir, state)
        log = get_logger("factory.journal")
        log.info(
            "event appended",
            extra={"run_id": run_dir.name, "seq": event["seq"], "stage": stage, "role": role},
        )
        return event


def verify_chain(log_path: Path, state_path: Path | None = None) -> list[str]:  # noqa: C901
    errors: list[str] = []
    if log_path.is_symlink():
        return [f"journal must not be a symlink: {log_path}"]
    if state_path is not None and state_path.is_symlink():
        return [f"state.json must not be a symlink: {state_path}"]
    if not log_path.exists():
        return [f"journal not found: {log_path}"]
    try:
        events = read_events(log_path)
    except JournalError as exc:
        return [str(exc)]
    if not events:
        return ["journal is empty: an empty journal cannot prove anything"]
    prev_hash = GENESIS_PREV_HASH
    run_id = events[0].get("run_id")
    directory_run_id = log_path.parent.name
    if run_id != directory_run_id:
        errors.append(
            f"journal run_id {run_id!r} does not match run directory {directory_run_id!r}"
        )
    if events[0].get("event_type") != "INIT":
        errors.append("journal must start with an INIT event")
    for index, event in enumerate(events, 1):
        label = f"line {index}"
        try:
            validate_against_schema(event, "event.schema.json", label)
        except ConfigError as exc:
            errors.append(f"{label}: schema error: {exc}")
        if event.get("seq") != index:
            errors.append(f"{label}: seq must be {index}, got {event.get('seq')}")
        if event.get("event_id") != f"EVT-{index:06d}":
            errors.append(f"{label}: event_id must be EVT-{index:06d}")
        if event.get("run_id") != run_id:
            errors.append(f"{label}: run_id changed inside one journal")
        if event.get("prev_hash") != prev_hash:
            errors.append(f"{label}: prev_hash mismatch")
        verdict = event.get("verdict")
        if verdict is None:
            verdict = {}
        if not isinstance(verdict, dict):
            errors.append(f"{label}: verdict must be an object")
            verdict = {}
        raw_evidence = verdict.get("evidence", [])
        if raw_evidence is None:
            raw_evidence = []
        if not isinstance(raw_evidence, list):
            errors.append(f"{label}: verdict.evidence must be a list")
            raw_evidence = []
        raw_artifacts = event.get("artifacts")
        if raw_artifacts is None:
            raw_artifacts = []
        if not isinstance(raw_artifacts, list):
            errors.append(f"{label}: artifacts must be a list")
            raw_artifacts = []
        artifact_dicts = [item for item in raw_artifacts if isinstance(item, dict)]
        try:
            _check_semantics(
                str(event.get("event_type", "")),
                str(event.get("role", "")),
                str(verdict.get("status", "")),
                str(verdict.get("verified_by", "")),
                [str(item) for item in raw_evidence],
                str(event.get("reason") or ""),
            )
            _check_rerecord_artifacts(
                str(event.get("event_type", "")),
                artifact_dicts,
            )
            _check_verify_artifacts(
                str(event.get("event_type", "")),
                artifact_dicts,
            )
        except JournalError as exc:
            errors.append(f"{label}: semantic error: {exc}")
        recorded = event.get("hash")
        payload = {k: v for k, v in event.items() if k != "hash"}
        expected = compute_event_hash(prev_hash, payload)
        if recorded != expected:
            errors.append(f"{label}: hash mismatch")
        prev_hash = str(recorded)
    if state_path is not None and not state_path.exists():
        errors.append(f"state.json not found: {state_path}")
    if state_path is not None and state_path.exists():
        state_loaded = False
        state: Any = None
        try:
            state = json.loads(
                state_path.read_text(encoding="utf-8"),
                parse_constant=_reject_json_constant,
            )
            state_loaded = True
        except (OSError, ValueError) as exc:
            errors.append(f"state.json: invalid JSON: {exc}")
        if state_loaded:
            if not isinstance(state, dict):
                errors.append("state.json: must be a JSON object")
            else:
                if state.get("run_id") != run_id:
                    errors.append(
                        f"state.json: run_id {state.get('run_id')!r} does not match journal {run_id!r}"
                    )
                if state.get("last_event_hash") != prev_hash:
                    errors.append("state.json: last_event_hash does not match the journal head")
                if state.get("event_count") != len(events):
                    errors.append("state.json: event_count does not match the journal length")
    return errors


def _cell(value: object) -> str:
    return str(value).replace("|", "\\|").replace("\r", " ").replace("\n", " ")


def _audit_row(event: dict[str, Any]) -> str:
    """One markdown row of the mirror."""
    verdict = event.get("verdict", {})
    return (
        "| `{id}` | `{ts}` | `{stage}` | `{task}` | `{role}` | `{type}` | {action} | "
        "`{status}` | `{prev}` | `{hash}` |".format(
            id=_cell(event.get("event_id", "")),
            ts=_cell(event.get("timestamp_utc", "")),
            stage=_cell(event.get("stage", "")),
            task=_cell(event.get("task_id") or "-"),
            role=_cell(event.get("role", "")),
            type=_cell(event.get("event_type", "")),
            action=_cell(event.get("action", "")),
            status=_cell(verdict.get("status", "")),
            prev=_cell(str(event.get("prev_hash", ""))[:8]),
            hash=_cell(str(event.get("hash", ""))[:8]),
        )
    )


def render_audit_trail(events: list[dict[str, Any]]) -> str:
    lines = [
        "# Бортовой журнал прогона (`AUDIT_TRAIL.md`)",
        "",
        "| Event ID | UTC | Stage | Task | Role | Type | Action | Verdict | Prev (8) | Hash (8) |",
        "| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |",
    ]
    for event in events:
        lines.append(_audit_row(event))
    return "\n".join(lines) + "\n"


def write_audit_trail(run_dir: Path) -> None:
    """Rebuild the mirror from the journal — the journal is the source of truth."""
    events = read_events(run_dir / "blackbox.jsonl")
    content = render_audit_trail(events)
    path = run_dir / "AUDIT_TRAIL.md"
    write_bytes_nofollow(path, content.encode("utf-8"), append=False)


def append_audit_row(run_dir: Path, event: dict[str, Any]) -> None:
    """Append one row to the mirror.

    The mirror is a view of the journal, not a second source of truth, so it
    is appended to rather than re-rendered: re-rendering the whole journal on
    every event is quadratic in the length of the run.  A mirror that fell
    behind is rebuilt with `write_audit_trail`.
    """
    path = run_dir / "AUDIT_TRAIL.md"
    if not path.exists():
        write_audit_trail(run_dir)
        return
    row = (_audit_row(event) + "\n").encode("utf-8")
    write_bytes_nofollow(path, row, append=True)
