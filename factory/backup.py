"""Signed backup bundles for a run.

A bundle is a directory with three files: ``manifest.json``, ``signature`` and
``payload.tar.gz``.  The payload is a deterministic tar of the parts of the run
that carry evidence and product work.  Secrets are never collected, and the
signature covers both the manifest and the payload hash: changing either one
makes a restore fail.

The journal is checked before a backup is written.  Backing up a broken chain
would be a way to launder it into a "recovered" run.
"""
from __future__ import annotations

import getpass
import hashlib
import hmac
import json
import os
import posixpath
import re
import shutil
import socket
import tarfile
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from . import __version__
from .checkpoint import _refuse_key_inside_run, key_id, load_key
from .errors import RunError
from .journal import _locked, canonical_json, run_lock, verify_chain
from .paths import ensure_within, run_dir, validate_run_id

FORMAT = "factory-backup-v1"
MANIFEST = "manifest.json"
SIGNATURE = "signature"
PAYLOAD = "payload.tar.gz"

INCLUDED_GLOBS = (
    "state.json",
    "blackbox.jsonl",
    "checkpoint.json",
    "idea.md",
    "constraints.md",
    "artifacts",
    "tasks",
    "product",
    "runtime/evidence",
    "runtime/usage.jsonl",
)
ROOT_MANIFESTS = (
    "pyproject.toml",
    "setup.py",
    "setup.cfg",
    "requirements.txt",
    "Cargo.toml",
    "Cargo.lock",
    "package.json",
    "package-lock.json",
    "pnpm-lock.yaml",
    "yarn.lock",
    "tsconfig.json",
    "go.mod",
    "go.sum",
    "Makefile",
    "CMakeLists.txt",
    "pom.xml",
    "build.gradle",
    "build.gradle.kts",
    "deno.json",
    "deno.jsonc",
    "Gemfile",
    "composer.json",
)
EXCLUDED_GLOBS = (
    "runtime/agent",
    "**/.env",
    "**/*.pem",
    "**/id_*",
    "**/*.key",
    "**/.git/**",
    "**/node_modules/**",
    "**/target/**",
    "**/.venv/**",
    "**/__pycache__/**",
)
_EXCLUDED_DIR_PARTS = frozenset({".git", "node_modules", "target", ".venv", "__pycache__"})
_HEX64 = re.compile(r"^[0-9a-f]{64}$")


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def load_backup_key(key_file: Path | None = None) -> bytes:
    """``--key-file`` → ``FACTORY_BACKUP_KEY`` → the journal key.

    Reusing the journal key is intentional: operators who already protect
    ``factory sign`` should not have to manage a second secret to protect a
    backup.  A dedicated env var takes precedence when present.
    """
    if key_file is not None:
        return load_key(key_file)
    if os.environ.get("FACTORY_BACKUP_KEY"):
        return load_key(env="FACTORY_BACKUP_KEY")
    return load_key()


def _included_roots(run_path: Path) -> tuple[str, ...]:
    """Base control/artifact roots plus any per-run brownfield artifact paths."""
    from .config import load_run_artifacts

    roots = list(INCLUDED_GLOBS)
    artifacts = load_run_artifacts(run_path).get("artifacts") or {}
    for key in ("product_src", "product_tests"):
        spec = artifacts.get(key) or {}
        if spec.get("root"):
            continue
        raw = str(spec.get("path") or "").strip().rstrip("/")
        if raw and "{" not in raw and raw not in roots:
            roots.append(raw)
    for name in ROOT_MANIFESTS:
        candidate = run_path / name
        if name in roots or candidate.is_symlink() or not candidate.is_file():
            continue
        roots.append(name)
    return tuple(roots)


def _included(rel: str, roots: tuple[str, ...] = INCLUDED_GLOBS) -> bool:
    return any(rel == root or rel.startswith(root + "/") for root in roots)


def _excluded(rel: str) -> bool:
    parts = rel.split("/")
    name = parts[-1]
    if rel.startswith("runtime/agent/") or rel == "runtime/agent":
        return True
    if any(part in _EXCLUDED_DIR_PARTS for part in parts[:-1]):
        return True
    return (
        name == ".env"
        or name.startswith(".env.")
        or name == "auth.json"
        or name.endswith((".pem", ".key", ".p12", ".pfx"))
        or name.startswith("id_")
    )


def _collect(run_path: Path, roots: tuple[str, ...] | None = None) -> list[Path]:
    """Regular files worth preserving, in a stable order.

    Symlinks are skipped: a link inside a run may point at a secret outside it,
    and a tar that stores a link is a traversal risk at restore time.
    """
    effective_roots = roots if roots is not None else _included_roots(run_path)
    found: list[Path] = []
    for path in sorted(run_path.rglob("*")):
        if path.is_symlink() or not path.is_file():
            continue
        rel = path.relative_to(run_path).as_posix()
        if _included(rel, effective_roots) and not _excluded(rel):
            found.append(path)
    return found


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _signature(key: bytes, manifest: dict[str, Any]) -> str:
    message = f"{canonical_json(manifest)}|{manifest['payload_sha256']}".encode()
    return hmac.new(key, message, hashlib.sha256).hexdigest()


def _write_payload(path: Path, run_path: Path, files: list[Path]) -> None:
    with tarfile.open(path, "w:gz", format=tarfile.PAX_FORMAT) as tar:
        for file in files:
            rel = file.relative_to(run_path).as_posix()
            info = tar.gettarinfo(str(file), arcname=rel)
            info.uid = info.gid = 0
            info.uname = info.gname = ""
            info.mtime = 0
            info.mode = 0o644 if not (file.stat().st_mode & 0o111) else 0o755
            with file.open("rb") as stream:
                tar.addfile(info, stream)


def create_backup(
    run_id: str,
    output: str | Path,
    *,
    root: str | Path | None = None,
    key: bytes | None = None,
    key_file: Path | None = None,
) -> dict[str, Any]:
    """Write a signed bundle at ``output`` and describe what it contains."""
    run_path = run_dir(run_id, root)
    if not run_path.is_dir():
        raise RunError(f"run not found: {run_id} ({run_path})")
    _refuse_key_inside_run(run_path, key_file)
    secret = key if key is not None else load_backup_key(key_file)
    raw_output = Path(output).expanduser()
    if raw_output.is_symlink():
        raise RunError(f"backup output must not be a symlink: {raw_output}")
    target = raw_output.resolve()
    if target.exists():
        raise RunError(f"backup output already exists: {target}")
    target.parent.mkdir(parents=True, exist_ok=True)

    # Hold the run lock from verifying the chain through writing the payload:
    # state.json and blackbox.jsonl must come from one transaction snapshot.
    with run_lock(run_path):
        errors = verify_chain(run_path / "blackbox.jsonl", run_path / "state.json")
        if errors:
            raise RunError("refusing to back up a broken journal: " + "; ".join(errors[:3]))
        roots = _included_roots(run_path)
        files = _collect(run_path, roots)
        if not files:
            raise RunError(f"run {run_id} has no files to back up")
        manifest = {
            "format": FORMAT,
            "run_id": validate_run_id(run_id),
            "factory_version": __version__,
            "created_at": utc_now(),
            "creator": f"{getpass.getuser()}@{socket.gethostname()}",
            "included_globs": list(roots),
            "excluded_globs": list(EXCLUDED_GLOBS),
            "file_count": len(files),
            "payload_sha256": "",
        }
        staging = Path(tempfile.mkdtemp(prefix=f".{run_id}-backup-", dir=target.parent))
        try:
            payload = staging / PAYLOAD
            _write_payload(payload, run_path, files)
            manifest["payload_sha256"] = _sha256(payload)
            (staging / MANIFEST).write_text(
                json.dumps(manifest, indent=2, ensure_ascii=False, sort_keys=True) + "\n",
                encoding="utf-8",
            )
            (staging / SIGNATURE).write_text(_signature(secret, manifest) + "\n", encoding="utf-8")
            os.chmod(staging / SIGNATURE, 0o600)
            staging.rename(target)
        except BaseException:
            shutil.rmtree(staging, ignore_errors=True)
            raise
    return {
        "bundle": str(target),
        "run_id": run_id,
        "files": len(files),
        "sha256": manifest["payload_sha256"],
        "key_id": key_id(secret),
    }


def verify_bundle(  # noqa: C901
    bundle: str | Path,
    *,
    key: bytes | None = None,
    key_file: Path | None = None,
) -> dict[str, Any]:
    """Validate a bundle and return its manifest, or raise ``RunError``."""
    raw_bundle = Path(bundle).expanduser()
    if raw_bundle.is_symlink():
        raise RunError(f"backup bundle must not be a symlink: {raw_bundle}")
    base = raw_bundle.resolve()
    if not base.is_dir():
        raise RunError(f"backup bundle not found: {base}")
    for name in (MANIFEST, SIGNATURE, PAYLOAD):
        artifact = base / name
        if artifact.is_symlink():
            raise RunError(f"backup bundle file must not be a symlink: {name}")
        if not artifact.is_file():
            raise RunError(f"backup bundle is missing {name}: {base}")
    try:
        manifest = json.loads((base / MANIFEST).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RunError(f"backup manifest is not valid JSON: {exc}") from exc
    if not isinstance(manifest, dict) or manifest.get("format") != FORMAT:
        raise RunError(f"unsupported backup format: {manifest.get('format')!r}")
    try:
        validate_run_id(str(manifest.get("run_id", "")))
    except RunError as exc:
        raise RunError(f"invalid run_id in backup manifest: {exc}") from exc
    digest = str(manifest.get("payload_sha256", ""))
    if not _HEX64.fullmatch(digest):
        raise RunError("backup manifest has no valid payload_sha256")
    actual = _sha256(base / PAYLOAD)
    if not hmac.compare_digest(digest, actual):
        raise RunError("backup payload hash does not match its manifest")
    secret = key if key is not None else load_backup_key(key_file)
    expected = _signature(secret, manifest)
    supplied = (base / SIGNATURE).read_text(encoding="utf-8").strip()
    if not hmac.compare_digest(expected, supplied):
        raise RunError("backup signature does not match its manifest and payload")
    max_files = 20_000
    max_member_bytes = 256 * 1024 * 1024
    max_total_bytes = 2 * 1024 * 1024 * 1024
    total_bytes = 0
    file_count = 0
    with tarfile.open(base / PAYLOAD, "r:gz") as tar:
        names: set[str] = set()
        for member in tar.getmembers():
            name = member.name
            normalised = posixpath.normpath(name)
            if (
                not name
                or name.startswith("/")
                or "\\" in name
                or ".." in name.split("/")
                or normalised in {"", ".", ".."}
                or normalised.startswith("../")
            ):
                raise RunError(f"unsafe path in backup payload: {name!r}")
            if not (member.isfile() or member.isdir()):
                raise RunError(f"unsafe member type in backup payload: {name!r}")
            if normalised in names:
                raise RunError(f"duplicate member in backup payload: {name!r}")
            if member.size < 0 or member.size > max_member_bytes:
                raise RunError(f"backup member exceeds size limit ({max_member_bytes} bytes): {name!r}")
            total_bytes += member.size
            if total_bytes > max_total_bytes:
                raise RunError(f"backup payload exceeds total extracted size limit ({max_total_bytes} bytes)")
            names.add(normalised)
            if member.isfile():
                file_count += 1
            if len(names) > max_files:
                raise RunError(f"backup payload exceeds member count limit ({max_files})")
    declared = manifest.get("file_count")
    if isinstance(declared, bool) or not isinstance(declared, int) or declared != file_count:
        raise RunError(
            f"backup manifest file_count {declared!r} does not match payload ({file_count})"
        )
    return manifest


def _copy_payload_verified(source: Path, destination: Path, expected_sha256: str) -> None:
    """Copy the payload through one no-follow descriptor, hashing the same bytes."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(source, flags)
    except OSError as exc:
        raise RunError(f"cannot open backup payload: {exc}") from exc
    digest = hashlib.sha256()
    try:
        with os.fdopen(descriptor, "rb") as stream, destination.open("wb") as out:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
                out.write(chunk)
    except OSError as exc:
        raise RunError(f"cannot read backup payload: {exc}") from exc
    if not hmac.compare_digest(digest.hexdigest(), expected_sha256):
        raise RunError("backup payload hash does not match its manifest")


def _extract_payload(payload: Path, staging: Path, manifest: dict[str, Any]) -> None:  # noqa: C901
    """Extract a private, hash-checked payload copy into staging with 0644/0755 modes."""
    max_files = 20_000
    max_member_bytes = 256 * 1024 * 1024
    max_total_bytes = 2 * 1024 * 1024 * 1024
    total_bytes = 0
    file_count = 0
    names: set[str] = set()
    with tarfile.open(payload, "r:gz") as tar:
        for member in tar.getmembers():
            name = member.name
            normalised = posixpath.normpath(name)
            if (
                not name
                or name.startswith("/")
                or "\\" in name
                or ".." in name.split("/")
                or normalised in {"", ".", ".."}
                or normalised.startswith("../")
            ):
                raise RunError(f"unsafe path in backup payload: {name!r}")
            if not (member.isfile() or member.isdir()):
                raise RunError(f"unsafe member type in backup payload: {name!r}")
            if normalised in names:
                raise RunError(f"duplicate member in backup payload: {name!r}")
            if member.size < 0 or member.size > max_member_bytes:
                raise RunError(f"backup member exceeds size limit ({max_member_bytes} bytes): {name!r}")
            total_bytes += member.size
            if total_bytes > max_total_bytes:
                raise RunError(f"backup payload exceeds total extracted size limit ({max_total_bytes} bytes)")
            names.add(normalised)
            if len(names) > max_files:
                raise RunError(f"backup payload exceeds member count limit ({max_files})")
            path = ensure_within(staging / normalised, staging)
            if member.isdir():
                path.mkdir(parents=True, exist_ok=True)
                continue
            file_count += 1
            path.parent.mkdir(parents=True, exist_ok=True)
            source = tar.extractfile(member)
            if source is None:
                raise RunError(f"cannot read backup member: {member.name}")
            mode = 0o755 if member.mode & 0o111 else 0o644
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
            try:
                descriptor = os.open(path, flags, mode)
            except OSError as exc:
                raise RunError(f"cannot create restored file {name!r}: {exc}") from exc
            try:
                if hasattr(os, "fchmod"):
                    os.fchmod(descriptor, mode)
                else:  # Windows has no fchmod; chmod the path we just created
                    os.chmod(path, mode)
                with os.fdopen(descriptor, "wb") as out, source:
                    descriptor = -1
                    member_bytes = 0
                    while True:
                        chunk = source.read(65536)
                        if not chunk:
                            break
                        member_bytes += len(chunk)
                        if member_bytes > max_member_bytes:
                            raise RunError(f"backup member exceeds size limit at {name!r}")
                        out.write(chunk)
            except OSError as exc:
                if descriptor >= 0:
                    os.close(descriptor)
                raise RunError(f"cannot restore backup member {name!r}: {exc}") from exc
    declared = manifest.get("file_count")
    if isinstance(declared, bool) or not isinstance(declared, int) or declared != file_count:
        raise RunError(
            f"backup manifest file_count {declared!r} does not match extracted files ({file_count})"
        )


def restore_bundle(  # noqa: C901
    bundle: str | Path,
    *,
    root: str | Path | None = None,
    run_id: str | None = None,
    force: bool = False,
    key: bytes | None = None,
    key_file: Path | None = None,
) -> dict[str, Any]:
    """Verify a bundle, then install it under ``runs/<run_id>``."""
    manifest = verify_bundle(bundle, key=key, key_file=key_file)
    source_id = str(manifest["run_id"])
    target_id = validate_run_id(run_id or source_id)
    if target_id != source_id:
        raise RunError(
            f"backup is for run {source_id!r}, not {target_id!r}; "
            "restore under the original run id"
        )
    raw_source = Path(bundle).expanduser()
    if raw_source.is_symlink():
        raise RunError(f"backup bundle must not be a symlink: {raw_source}")
    base = run_dir(target_id, root).parent
    target = base / target_id
    _refuse_key_inside_run(target, key_file)
    base.mkdir(parents=True, exist_ok=True)
    archived: str | None = None
    with _locked(base / ".init-lock"):
        if target.exists() and not force:
            raise RunError(
                f"run {target_id} already exists; pass --force to archive it before restoring"
            )
        staging = Path(tempfile.mkdtemp(prefix=f".{target_id}-restore-", dir=base))
        try:
            staged_payload = staging / ".payload.tar.gz"
            _copy_payload_verified(
                raw_source.resolve() / PAYLOAD, staged_payload, str(manifest["payload_sha256"])
            )
            run_staging = staging / "run"
            run_staging.mkdir()
            _extract_payload(staged_payload, run_staging, manifest)
            staged_payload.unlink()
            errors = verify_chain(run_staging / "blackbox.jsonl", run_staging / "state.json")
            if errors:
                raise RunError("restored journal does not verify: " + "; ".join(errors[:3]))
            if target.exists():
                stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
                archive = (
                    base / ".archive" / f"{target_id}-{stamp}-{uuid4().hex[:6]}"
                )
                archive.parent.mkdir(parents=True, exist_ok=True)
                if archive.exists():
                    raise RunError(f"archive target already exists: {archive}")
                shutil.move(str(target), str(archive))
                archived = str(archive)
            try:
                os.rename(run_staging, target)
            except OSError as exc:
                if archived:
                    shutil.move(archived, str(target))
                    archived = None
                raise RunError(f"cannot install restored run: {exc}") from exc
        except BaseException:
            if archived and not target.exists():
                shutil.move(archived, str(target))
            raise
        finally:
            shutil.rmtree(staging, ignore_errors=True)
    return {
        "run_id": target_id,
        "restored_to": str(target),
        "files": int(manifest.get("file_count") or 0),
        "archived": archived,
    }
