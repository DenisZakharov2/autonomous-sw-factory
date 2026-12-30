"""Run-id validation and path resolution.

Every path that contains a user-controlled run id goes through this module.
The rules are deliberately strict: lowercase ASCII letters, digits and
hyphens; 1-63 characters. This makes path traversal impossible and keeps run
directories portable across filesystems.
"""
from __future__ import annotations

import contextlib
import errno
import os
import re
import secrets
import stat
import tempfile
import threading
import time
from pathlib import Path
from typing import IO, Any

from .errors import JournalError, RunError

try:  # Windows
    import msvcrt
except ImportError:  # pragma: no cover - POSIX
    msvcrt = None  # type: ignore[assignment]

RUN_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
TASK_ID_RE = re.compile(r"^TASK-[A-Z0-9][A-Z0-9-]{0,62}$")


def _write_all(fd: int, payload: bytes) -> None:
    """Write every byte or fail.

    `write(2)` is allowed to write less than it was given. A short write
    would leave a half-written file, and on a power cut the temp file would
    be incomplete. The atomic rename protects the target, but the temp file
    must be fully written.
    """
    view = memoryview(payload)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise JournalError("write made no progress")
        view = view[written:]


def validate_run_id(run_id: str) -> str:
    if not isinstance(run_id, str) or not RUN_ID_RE.fullmatch(run_id):
        raise RunError(
            "run_id must match ^[a-z0-9][a-z0-9-]{0,62}$ "
            "(lowercase letters, digits, hyphen; cannot contain '/', '..' or spaces)"
        )
    return run_id


def validate_task_id(task_id: str) -> str:
    if not isinstance(task_id, str) or not TASK_ID_RE.fullmatch(task_id):
        raise RunError("task_id must match ^TASK-[A-Z0-9][A-Z0-9-]{0,62}$")
    return task_id


def runs_root(path: str | Path | None = None) -> Path:
    if path is not None:
        return Path(path).expanduser().resolve()
    env = os.environ.get("FACTORY_RUNS_ROOT")
    if env:
        return Path(env).expanduser().resolve()
    return (Path.cwd() / "runs").resolve()


def run_dir(run_id: str, root: str | Path | None = None) -> Path:
    validate_run_id(run_id)
    base = runs_root(root)
    raw = base / run_id
    if raw.is_symlink():
        raise RunError(f"refusing symlinked run directory: {raw}")
    candidate = raw.resolve()
    if candidate.parent != base:
        raise RunError(f"refusing path outside runs root: {candidate}")
    return candidate


def ensure_within(path: Path, parent: Path) -> Path:
    resolved = path.resolve()
    parent = parent.resolve()
    if resolved != parent and parent not in resolved.parents:
        raise RunError(f"refusing path outside {parent}: {resolved}")
    return resolved


def _split_anchor(
    abs_path: Path, anchor: Path | None
) -> tuple[Path, tuple[str, ...]]:
    """Directory to start the O_NOFOLLOW walk from, plus relative components.

    The anchor must be a directory the caller trusts (the run root, the store
    directory, a project root).  Without an explicit anchor the run root is
    found from outside in: the configured `FACTORY_RUNS_ROOT` / `./runs`
    first, then the outermost `runs/<run_id>/...` segmentation.  Anything
    else is walked from the filesystem root, except paths under the platform
    temp dir, where the real temp dir is the anchor because macOS `/var`
    (and `/tmp`) are symlinks by design.
    """
    if anchor is not None:
        base = Path(os.path.abspath(Path(anchor).expanduser()))
        try:
            relative = abs_path.relative_to(base)
        except ValueError as exc:
            raise JournalError(f"path escapes the write anchor: {abs_path}") from exc
        if not relative.parts:
            raise JournalError(f"path equals the write anchor: {abs_path}")
        return base, relative.parts

    candidates: list[Path] = []
    env_root = os.environ.get("FACTORY_RUNS_ROOT")
    if env_root:
        candidates.append(Path(os.path.abspath(Path(env_root).expanduser())))
    candidates.append(Path(os.path.abspath(Path.cwd() / "runs")))
    for root in candidates:
        if root in abs_path.parents:
            return root, abs_path.relative_to(root).parts

    temp_dir = Path(os.path.abspath(tempfile.gettempdir()))
    if temp_dir in abs_path.parents:
        relative = abs_path.relative_to(temp_dir)
        return Path(os.path.realpath(temp_dir)), relative.parts

    parts = abs_path.parts
    for index, part in enumerate(parts):
        if part != "runs" or len(parts) - index < 3:
            continue
        base = Path(*parts[:index]) if index else Path(abs_path.anchor or os.sep)
        return base, tuple(parts[index:])

    root = Path(abs_path.anchor or os.sep)
    return root, abs_path.relative_to(root).parts


def write_bytes_nofollow(  # noqa: C901
    path: Path,
    data: bytes,
    *,
    append: bool = False,
    mode: int = 0o644,
    anchor: Path | None = None,
) -> None:  # noqa: C901
    """Write bytes without following any symlink in the path.

    Opens the anchor directory with O_DIRECTORY|O_NOFOLLOW once, then walks
    each component using os.open with dir_fd, verifying every directory is a
    real directory.  Callers that own a trusted base directory pass it as
    `anchor`; without it the anchor is derived (see `_split_anchor`).

    For append: opens the leaf with O_NOFOLLOW|O_APPEND|O_CREAT and writes.
    For overwrite: creates a temp file in the same directory with O_NOFOLLOW|
    O_CREAT|O_EXCL, writes data, fsyncs, then atomically renames over the
    target using os.rename with dir_fd.

    On any symlink component, raises JournalError without unlinking the target.

    This is the single secure write primitive for all host-side writes.
    """
    if ".." in Path(path).parts:
        raise JournalError(f"refusing path with '..' components: {path}")
    # Apply expanduser() uniformly on both POSIX and Windows
    abs_path = Path(os.path.abspath(Path(path).expanduser()))
    if not hasattr(os, "O_NOFOLLOW") or not hasattr(os, "O_DIRECTORY"):
        # Windows: enforce anchor containment, reject symlinks, reject non-regular
        # files, and clean up .tmp on OSError.
        if anchor is not None:
            anchor_path = Path(os.path.abspath(Path(anchor).expanduser()))
            try:
                abs_path.relative_to(anchor_path)
            except ValueError as exc:
                raise JournalError(f"path escapes the write anchor: {abs_path}") from exc
            if abs_path == anchor_path:
                raise JournalError(f"path equals the write anchor: {abs_path}")

        # Check symlinks in all components (using lexical path, not resolved)
        current = abs_path
        while True:
            if current.is_symlink():
                raise JournalError(f"refusing to write through symlink: {abs_path}")
            parent = current.parent
            if parent == current:
                break
            current = parent

        path.parent.mkdir(parents=True, exist_ok=True)
        if append:
            with path.open("ab") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
        else:
            # Write to temp then replace
            tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.{secrets.token_hex(4)}.tmp")
            renamed = False
            try:
                with tmp.open("wb") as f:
                    f.write(data)
                    f.flush()
                    os.fsync(f.fileno())
                # Check if target exists and is not a regular file
                if path.exists() and not path.is_file():
                    raise JournalError(f"refusing to overwrite non-regular file: {path}")
                os.replace(tmp, path)
                renamed = True
            except OSError as exc:
                raise JournalError(f"refusing to write {path}: {exc}") from exc
            finally:
                if not renamed:
                    with contextlib.suppress(OSError):
                        os.unlink(tmp)
        return
    anchor_path, components = _split_anchor(abs_path, anchor)
    try:
        run_root_fd = os.open(anchor_path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as exc:
        raise JournalError(f"cannot open write anchor {anchor_path}: {exc}") from exc
    current_fd = run_root_fd
    try:
        for i, component in enumerate(components):
            is_last = (i == len(components) - 1)

            if is_last:
                if append:
                    flags = os.O_WRONLY | os.O_NOFOLLOW | os.O_APPEND | os.O_CREAT
                    try:
                        fd = os.open(component, flags, mode, dir_fd=current_fd)
                    except OSError as exc:
                        if exc.errno == errno.ELOOP:
                            raise JournalError(f"refusing to append through symlink: {path}") from exc
                        raise JournalError(f"refusing to append {path}: {exc}") from exc
                    try:
                        _write_all(fd, data)
                        os.fsync(fd)
                    finally:
                        os.close(fd)
                else:
                    # lstat, not an O_RDONLY probe: a directory or device is not
                    # a valid overwrite target, and a symlink must be refused
                    # before the atomic rename can replace it.
                    try:
                        info = os.lstat(component, dir_fd=current_fd)
                    except OSError as exc:
                        if exc.errno == errno.ENOENT:
                            info = None
                        else:
                            raise JournalError(f"refusing to write {path}: {exc}") from exc
                    if info is not None:
                        if stat.S_ISLNK(info.st_mode):
                            raise JournalError(f"refusing to overwrite symlink: {path}")
                        if not stat.S_ISREG(info.st_mode):
                            raise JournalError(f"refusing to overwrite non-regular file: {path}")

                    # Now create temp file with O_NOFOLLOW|O_CREAT|O_EXCL in same dir
                    tmp_name = f".{component}.{os.getpid()}.{threading.get_ident()}.{secrets.token_hex(4)}.tmp"
                    flags = os.O_WRONLY | os.O_NOFOLLOW | os.O_CREAT | os.O_EXCL
                    try:
                        tmp_fd = os.open(tmp_name, flags, mode, dir_fd=current_fd)
                    except OSError as exc:
                        if exc.errno == errno.ELOOP:
                            raise JournalError(f"refusing to write through symlink: {path}") from exc
                        if exc.errno == errno.EEXIST:
                            raise JournalError(f"temp file already exists (race?): {path}") from exc
                        raise JournalError(f"refusing to write {path}: {exc}") from exc
                    renamed = False
                    try:
                        try:
                            if hasattr(os, "fchmod"):
                                os.fchmod(tmp_fd, mode)
                            _write_all(tmp_fd, data)
                            os.fsync(tmp_fd)
                        finally:
                            os.close(tmp_fd)

                        # Atomic rename in the same directory
                        try:
                            os.rename(tmp_name, component, src_dir_fd=current_fd, dst_dir_fd=current_fd)
                            renamed = True
                            os.fsync(current_fd)
                        except OSError as exc:
                            raise JournalError(f"refusing to rename {path}: {exc}") from exc
                    finally:
                        if not renamed:
                            with contextlib.suppress(OSError):
                                os.unlink(tmp_name, dir_fd=current_fd)
            else:
                # Directory component: open with O_NOFOLLOW|O_DIRECTORY
                try:
                    next_fd = os.open(component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=current_fd)
                except OSError as exc:
                    if exc.errno == errno.ELOOP:
                        raise JournalError(f"refusing to traverse symlink: {path}") from exc
                    if exc.errno == errno.ENOTDIR:
                        raise JournalError(f"path component is not a directory: {path}") from exc
                    raise JournalError(f"refusing to traverse {path}: {exc}") from exc
                # Close previous fd (except run_root_fd)
                if current_fd != run_root_fd:
                    os.close(current_fd)
                current_fd = next_fd
    finally:
        if current_fd != run_root_fd:
            os.close(current_fd)
        os.close(run_root_fd)


def safe_write_text(path: Path, text: str) -> None:
    """Write a runtime-owned file without following a symlink.

    Uses write_bytes_nofollow for consistent symlink protection.
    """
    write_bytes_nofollow(path, text.encode("utf-8"), append=False)


def _read_utf8(path: Path) -> tuple[str | None, OSError | UnicodeDecodeError | None]:
    """Read a UTF-8 text file, returning ``(text, None)`` or ``(None, error)``.

    Callers decide whether a read failure is a hard error or a miss: the
    helper never raises for an unreadable path or invalid UTF-8.
    """
    try:
        return Path(path).read_text(encoding="utf-8"), None
    except (OSError, UnicodeDecodeError) as exc:
        return None, exc


WINDOWS_LOCK_TIMEOUT_S = 30.0
WINDOWS_LOCK_POLL_S = 0.05


def acquire_windows_lock(handle: IO[bytes], *, timeout_s: float | None = None) -> None:
    """Lock one byte at offset 0 with msvcrt.locking, bounded by a deadline.

    Only lock contention (EACCES / EDEADLK) is retried; any other OSError is
    fatal and re-raised.  Raises TimeoutError when the deadline expires.
    """
    if msvcrt is None:  # pragma: no cover - Windows only
        raise OSError(errno.ENOSYS, "msvcrt file locking is unavailable")
    module: Any = msvcrt
    if timeout_s is None:
        timeout_s = WINDOWS_LOCK_TIMEOUT_S
    deadline = time.monotonic() + timeout_s
    handle.seek(0)
    while True:
        try:
            module.locking(handle.fileno(), module.LK_NBLCK, 1)
            return
        except OSError as exc:
            if exc.errno not in (errno.EACCES, errno.EDEADLK):
                raise
            if time.monotonic() >= deadline:
                raise TimeoutError(
                    f"timed out after {timeout_s:g}s waiting for file lock"
                ) from exc
            time.sleep(WINDOWS_LOCK_POLL_S)


def release_windows_lock(handle: IO[bytes]) -> None:
    """Release the one-byte lock taken by `acquire_windows_lock`."""
    if msvcrt is None:  # pragma: no cover - Windows only
        return
    module: Any = msvcrt
    handle.seek(0)
    module.locking(handle.fileno(), module.LK_UNLCK, 1)