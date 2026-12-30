"""Signed journal checkpoints.

The hash chain proves internal consistency, not authorship: any writer who can
open `runs/<id>/blackbox.jsonl` can recompute every `hash` and `prev_hash`.
A checkpoint is an HMAC-SHA256 over the chain head, keyed by a secret that
lives **outside** the run.  Verification compares the live head with the
signed one, so a rewritten chain no longer matches.

Why HMAC and not Ed25519: no new dependency, and the factory owner and the
auditor are the same party today.  HMAC requires the verifier to hold the key;
an asymmetric signature would let a third party verify with a public key.  That
upgrade is a separate change, not a silent one.

What a checkpoint does *not* do: it cannot stop a writer who can also rewrite
the store (the key would still be needed), and an unsigned run is unanchored,
not "verified".  `verify` reports the difference instead of hiding it.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:  # Linux/macOS
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]
try:  # Windows
    import msvcrt
except ImportError:  # pragma: no cover - POSIX
    msvcrt = None  # type: ignore[assignment]

from .errors import ConfigError, JournalError, RunError
from .journal import canonical_json, read_events, run_lock, verify_chain
from .paths import (
    acquire_windows_lock,
    ensure_within,
    release_windows_lock,
    validate_run_id,
    write_bytes_nofollow,
)

KEY_ENV = "FACTORY_JOURNAL_KEY"
STORE_ENV = "FACTORY_CHECKPOINT_DIR"
MIN_KEY_BYTES = 32
RUN_COPY = "checkpoint.json"


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def key_id(key: bytes) -> str:
    """A public label for a secret key, so mismatches can be explained."""
    return hashlib.sha256(key).hexdigest()[:16]


def load_key(key_file: Path | None = None, *, env: str = KEY_ENV) -> bytes:
    """Read the HMAC key from a file or an environment variable.

    Hex-encoded keys are decoded; anything else is used as raw bytes.  A short
    key is refused: an 8-character secret would make the signature decorative.
    ``env`` lets a caller use a dedicated secret (backups use
    ``FACTORY_BACKUP_KEY``) without duplicating this validation.
    """
    if key_file is not None:
        path = Path(key_file).expanduser()
        if not path.is_file():
            raise ConfigError(f"journal key file not found: {path}")
        try:
            raw = path.read_bytes().strip()
        except OSError as exc:
            raise ConfigError(f"cannot read journal key file {path}: {exc}") from exc
        source = str(path)
    else:
        value = os.environ.get(env, "")
        if not value:
            raise ConfigError(
                f"no key: pass --key-file or set {env} "
                f"(at least {MIN_KEY_BYTES} bytes, hex or raw)"
            )
        raw = value.strip().encode("utf-8")
        source = env
    try:
        decoded = bytes.fromhex(raw.decode("ascii"))
    except (UnicodeDecodeError, ValueError):
        decoded = raw
    if len(decoded) < MIN_KEY_BYTES:
        raise ConfigError(
            f"journal key from {source} is {len(decoded)} bytes; "
            f"need at least {MIN_KEY_BYTES}"
        )
    return decoded


def store_dir(explicit: str | Path | None = None) -> Path:
    if explicit is not None:
        return Path(explicit).expanduser().resolve()
    env = os.environ.get(STORE_ENV)
    if env:
        return Path(env).expanduser().resolve()
    return (Path.home() / ".local" / "state" / "factory" / "checkpoints").resolve()


def store_path(run_id: str, store: Path | None = None) -> Path:
    return (store or store_dir()) / f"{validate_run_id(run_id)}.json"


def _signature(key: bytes, body: dict[str, Any]) -> str:
    payload = canonical_json(
        {
            "run_id": body["run_id"],
            "key_id": body["key_id"],
            "event_count": body["event_count"],
            "head_hash": body["head_hash"],
            "created_at": body["created_at"],
        }
    )
    return hmac.new(key, payload.encode("utf-8"), hashlib.sha256).hexdigest()


def _write_atomic(path: Path, data: dict[str, Any], mode: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    content = (json.dumps(data, indent=2, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
    write_bytes_nofollow(path, content, append=False, mode=mode, anchor=path.parent)


def _valid_event_count(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _refuse_key_inside_run(run_dir: Path, key_file: Path | None) -> None:
    if key_file is None:
        return
    try:
        ensure_within(Path(key_file).expanduser(), run_dir)
    except RunError:
        return
    raise ConfigError(
        "journal key must live outside the run directory: "
        "a key the run can read is a key the executor can use to re-sign"
    )




@contextmanager
def _store_lock(target: Path) -> Iterator[None]:
    """Exclusive lock around read-append-write of a checkpoint store file."""
    lock_path = target.with_name(target.name + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    if lock_path.is_symlink():
        raise ConfigError(f"checkpoint store lock must not be a symlink: {lock_path}")
    if fcntl is not None:
        flags = os.O_RDWR | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
        try:
            descriptor = os.open(lock_path, flags, 0o600)
        except OSError as exc:
            raise ConfigError(f"cannot open checkpoint store lock {lock_path}: {exc}") from exc
        handle = os.fdopen(descriptor, "a+b")
    else:  # Windows
        handle = lock_path.open("a+b")
    with handle:
        if fcntl is not None:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        elif msvcrt is not None:
            try:
                acquire_windows_lock(handle)
            except TimeoutError as exc:
                raise ConfigError(
                    f"timed out waiting for checkpoint store lock {lock_path}: {exc}"
                ) from exc
            except OSError as exc:
                raise ConfigError(
                    f"cannot lock checkpoint store {lock_path}: {exc}"
                ) from exc
        try:
            yield
        finally:
            if fcntl is not None:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            elif msvcrt is not None:
                release_windows_lock(handle)


def _refuse_store_inside_run(run_dir: Path, store: Path) -> None:
    try:
        ensure_within(store, run_dir)
    except RunError:
        return
    raise ConfigError("checkpoint store must live outside the run directory")


def sign_run(
    run_dir: Path,
    *,
    key_file: Path | None = None,
    store: Path | None = None,
) -> dict[str, Any]:
    """Sign the current journal head and append it to the checkpoint store.

    The run cannot be signed while its chain is broken: a signature over a
    chain that already fails verification would launder the damage.
    """
    run_dir = run_dir.resolve()
    _refuse_key_inside_run(run_dir, key_file)
    key = load_key(key_file)
    target = store_path(run_dir.name, store)
    _refuse_store_inside_run(run_dir, store if store is not None else store_dir())
    if target.is_symlink():
        raise ConfigError(f"checkpoint store must not be a symlink: {target}")

    with run_lock(run_dir):
        chain_errors = verify_chain(run_dir / "blackbox.jsonl", run_dir / "state.json")
        if chain_errors:
            raise RunError(
                "refusing to sign a journal that does not verify: " + "; ".join(chain_errors[:3])
            )
        events = read_events(run_dir / "blackbox.jsonl")
    head = events[-1]
    entry = {
        "run_id": run_dir.name,
        "key_id": key_id(key),
        "event_count": len(events),
        "head_hash": str(head["hash"]),
        "created_at": utc_now(),
    }
    entry["hmac"] = _signature(key, entry)

    document: dict[str, Any] = {"run_id": run_dir.name, "key_id": entry["key_id"], "checkpoints": []}
    run_copy = run_dir / RUN_COPY
    if run_copy.is_symlink():
        raise ConfigError(f"checkpoint copy must not be a symlink: {run_copy}")
    with _store_lock(target):
        if target.is_symlink():
            raise ConfigError(f"checkpoint store must not be a symlink: {target}")
        if target.is_file():
            try:
                previous = json.loads(target.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ConfigError(f"checkpoint store is not valid JSON: {target}: {exc}") from exc
            if not isinstance(previous, dict):
                raise ConfigError(f"checkpoint store must contain a JSON object: {target}")
            if previous.get("run_id") != run_dir.name:
                raise ConfigError(f"checkpoint store belongs to another run: {target}")
            previous_checkpoints = previous.get("checkpoints")
            if previous_checkpoints is None:
                previous_checkpoints = []
            if not isinstance(previous_checkpoints, list):
                raise ConfigError(
                    f"checkpoint store checkpoints must be a list: {target}"
                )
            document["checkpoints"] = list(previous_checkpoints)
        document["checkpoints"].append(entry)
        _write_atomic(target, document, 0o600)
        # The run copy is part of the same checkpoint document: writing it
        # outside the lock lets two concurrent signs interleave the store and
        # the copy and fake a `run_copy_edited` tamper (B3-35).
        _write_atomic(run_copy, document, 0o644)

    return {"store": str(target), "run_copy": str(run_copy), **entry}


def read_store(run_id: str, store: Path | None = None) -> dict[str, Any] | None:
    path = store_path(run_id, store)
    if path.is_symlink():
        raise ConfigError(f"checkpoint store must not be a symlink: {path}")
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ConfigError(f"checkpoint store is not valid JSON: {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"checkpoint store must contain a JSON object: {path}")
    return data


def checkpoint_state(run_dir: Path, store: Path | None = None) -> dict[str, Any]:  # noqa: C901
    """Describe how the journal relates to its signed checkpoints.

    `signed` — the head is exactly the newest signature;
    `stale` — the journal advanced past the newest signature (normal between
    gates; re-sign to move the anchor);
    `rolled_back` — the head is an *older* signed checkpoint, which is what a
    truncation looks like;
    `diverged` — the head matches no signature at all;
    `unsigned` — no checkpoint store exists for this run.
    """
    run_dir = run_dir.resolve()
    store_label = str(store_path(run_dir.name, store))

    def diverged(error: str) -> dict[str, Any]:
        return {
            "status": "diverged",
            "checkpoints": 0,
            "signed_event_count": 0,
            "signed_head": "",
            "event_count": 0,
            "head_hash": "",
            "store": store_label,
            "error": error,
        }

    document = read_store(run_dir.name, store)
    if document is None:
        run_copy = run_dir / RUN_COPY
        if run_copy.is_file() or run_copy.is_symlink():
            result = {
                "status": "missing_store",
                "checkpoints": 0,
                "store": store_label,
            }
            if run_copy.is_symlink():
                result["run_copy_edited"] = True
            return result
        return {"status": "unsigned", "checkpoints": 0}
    if document.get("run_id") != run_dir.name:
        raw_checkpoints = document.get("checkpoints")
        return {
            "status": "foreign",
            "checkpoints": len(raw_checkpoints) if isinstance(raw_checkpoints, list) else 0,
            "run_id": document.get("run_id"),
            "store": store_label,
        }
    raw_checkpoints = document.get("checkpoints")
    if raw_checkpoints is None or raw_checkpoints == []:
        return {
            "status": "empty_store",
            "checkpoints": 0,
            "store": store_label,
        }
    if not isinstance(raw_checkpoints, list) or not all(
        isinstance(entry, dict) for entry in raw_checkpoints
    ):
        return diverged("checkpoint store checkpoints must be a list of objects")
    if not all(_valid_event_count(entry.get("event_count")) for entry in raw_checkpoints):
        return diverged("checkpoint event_count must be a positive integer")
    checkpoints = list(raw_checkpoints)
    # Read-only: no run_lock here, so `factory verify` and MCP work on a
    # read-only filesystem and do not create blackbox.lock.
    events = read_events(run_dir / "blackbox.jsonl")
    head = str(events[-1]["hash"]) if events else ""
    count = len(events)
    newest = checkpoints[-1]
    result = {
        "status": "diverged",
        "checkpoints": len(checkpoints),
        "key_id": newest.get("key_id"),
        "signed_event_count": newest.get("event_count"),
        "signed_head": newest.get("head_hash"),
        "event_count": count,
        "head_hash": head,
        "store": store_label,
    }
    for index in range(len(checkpoints), 0, -1):
        entry = checkpoints[index - 1]
        if entry.get("head_hash") == head and entry.get("event_count") == count:
            result["status"] = "signed" if index == len(checkpoints) else "rolled_back"
            result["matched_checkpoint"] = index
            break
    else:
        signed_count = int(newest["event_count"])
        if newest.get("head_hash") and count > signed_count and signed_count > 0:
            if signed_count <= len(events):
                anchor_ev = events[signed_count - 1]
                anchor_hash = anchor_ev.get("hash")
                if anchor_hash == newest.get("head_hash"):
                    result["status"] = "stale"
                else:
                    result["status"] = "diverged"
            else:
                result["status"] = "diverged"
    run_copy = run_dir / RUN_COPY
    if run_copy.is_symlink():
        result["run_copy_edited"] = True
    elif not run_copy.is_file():
        result["run_copy_missing"] = True
    else:
        try:
            current = run_copy.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            result["run_copy_edited"] = True
        else:
            if current != json.dumps(document, indent=2, ensure_ascii=False, sort_keys=True) + "\n":
                result["run_copy_edited"] = True
    return result


def verify_checkpoint(  # noqa: C901
    run_dir: Path,
    *,
    key_file: Path | None = None,
    store: Path | None = None,
    key: bytes | None = None,
) -> list[str]:
    """Return errors for a checkpoint that does not protect the journal.

    An unsigned run returns no errors: the absence of an anchor is reported by
    `checkpoint_state`, not turned into a failure of a journal that is still
    internally consistent.
    """
    try:
        state = checkpoint_state(run_dir, store)
    except (ConfigError, JournalError) as exc:
        return [f"checkpoint state cannot be read: {exc}"]
    if state["status"] == "unsigned":
        return []
    if state["status"] == "missing_store":
        return [
            f"{RUN_COPY} exists inside the run, but the external checkpoint store "
            f"is missing ({state.get('store')}): the store was deleted or --store points elsewhere"
        ]
    if state["status"] == "empty_store":
        return [
            "checkpoint store exists but contains no checkpoints; "
            "the run cannot be treated as unsigned"
        ]
    if state["status"] == "foreign":
        return [
            "checkpoint store belongs to "
            f"{state.get('run_id')!r}, not {Path(run_dir).resolve().name!r}"
        ]
    errors: list[str] = []
    try:
        document = read_store(Path(run_dir).resolve().name, store) or {}
    except (ConfigError, JournalError) as exc:
        return [f"checkpoint store cannot be read: {exc}"]
    raw_checkpoints = document.get("checkpoints")
    if not isinstance(raw_checkpoints, list):
        return ["checkpoint store checkpoints must be a list"]
    checkpoints = raw_checkpoints
    secret = key if key is not None else None
    if secret is None:
        try:
            secret = load_key(key_file)
        except ConfigError as exc:
            return [f"checkpoint exists but cannot be verified: {exc}"]
    expected_id = key_id(secret)
    run_name = Path(run_dir).resolve().name
    for index, entry in enumerate(checkpoints, 1):
        if not isinstance(entry, dict):
            errors.append(f"checkpoint #{index} must be a JSON object")
            continue
        entry_run = entry.get("run_id", document.get("run_id"))
        if entry_run != run_name:
            errors.append(
                f"checkpoint #{index} is for run {entry_run!r}, not {run_name!r}"
            )
            continue
        if entry.get("key_id") != expected_id:
            errors.append(
                f"checkpoint #{index} was signed with key {entry.get('key_id')}, "
                f"the supplied key is {expected_id}"
            )
            continue
        body = {
            "run_id": entry_run,
            "key_id": entry.get("key_id"),
            "event_count": entry.get("event_count"),
            "head_hash": entry.get("head_hash"),
            "created_at": entry.get("created_at"),
        }
        if not hmac.compare_digest(str(entry.get("hmac")), _signature(secret, body)):
            errors.append(f"checkpoint #{index} signature does not match its own contents")
    status = state["status"]
    if status == "rolled_back":
        errors.append(
            f"journal head matches checkpoint #{state['matched_checkpoint']} of "
            f"{state['checkpoints']}: the journal was truncated after signing"
        )
    elif status == "diverged":
        errors.append(
            "journal head matches no signed checkpoint "
            f"(signed {state['signed_event_count']} events, journal has {state['event_count']}): "
            "the chain was rewritten after signing"
        )
    if state.get("run_copy_edited"):
        errors.append(
            f"{RUN_COPY} inside the run differs from the checkpoint store copy"
        )
    if state.get("run_copy_missing"):
        errors.append(
            f"{RUN_COPY} inside the run is missing while the external checkpoint store exists"
        )
    return errors
