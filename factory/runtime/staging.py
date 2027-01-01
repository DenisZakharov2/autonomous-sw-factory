"""Staging between an executor and the run it is allowed to change.

The sandbox no longer mounts the run root writable.  A declared artifact is
replaced by a private copy under `runtime/agent/out`: the executor reads and
writes the familiar path inside the namespace, while the bytes land here.
When the process exits successfully the host checks the copy and only then
moves the declared files into the run.

Only declared destinations are promoted.  A directory artifact is a tree, an
ordinary artifact is one file, and a `per_pattern` artifact is a set of files
matched by its pattern.  `runtime/`, `checks/` and every `verification/` report
are never promoted as part of a tree.
"""
from __future__ import annotations

import contextlib
import fnmatch
import hashlib
import os
import shutil
import stat
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from ..errors import FactoryError
from ..paths import write_bytes_nofollow
from .base import RuntimeFailure

STAGING_REL = Path("runtime") / "agent" / "out"
ROOT_DIRNAME = "_root"
MAX_FILE_BYTES = 256 * 1024 * 1024
IGNORED_DIR_NAMES = frozenset(
    {"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".git",
     "node_modules", ".venv", "target"}
)
IGNORED_FILE_SUFFIXES = (".pyc", ".pyo")

# Предохранитель на размер партии продвижения: защита от OOM и от бесконтрольного
# раздувания run_dir Executor'ом.
MAX_PROMOTE_FILES = 4096
MAX_PROMOTE_BYTES = 64 * 1024 * 1024

SHRINKAGE_MIN_LINES = 50
SHRINKAGE_MAX_LOSS_RATIO = 0.40
ALLOW_SHRINKAGE_ENV = "FACTORY_ALLOW_SHRINKAGE"


def check_shrinkage(
    target: Path,
    previous: bytes | None,
    payload: bytes,
    *,
    min_lines: int = SHRINKAGE_MIN_LINES,
    max_loss_ratio: float = SHRINKAGE_MAX_LOSS_RATIO,
) -> None:
    """Refuse promoting a UTF-8 text file that shrinks drastically."""
    if previous is None:
        return
    if os.environ.get(ALLOW_SHRINKAGE_ENV, "").strip() == "1":
        return
    try:
        old_text = previous.decode("utf-8")
        new_text = payload.decode("utf-8")
    except UnicodeDecodeError:
        return
    old_lines = len(old_text.splitlines())
    if old_lines <= min_lines:
        return
    new_lines = len(new_text.splitlines())
    if new_lines < old_lines * (1.0 - max_loss_ratio):
        loss_pct = round((1.0 - new_lines / old_lines) * 100)
        raise RuntimeFailure(
            f"refusing destructive shrinkage of {target.name}: "
            f"{old_lines} -> {new_lines} lines ({loss_pct}% loss; limit "
            f"{round(max_loss_ratio * 100)}%). Apply additive edits instead, "
            f"or set {ALLOW_SHRINKAGE_ENV}=1 when removal is intentional."
        )


@dataclass(frozen=True, slots=True)
class WritableEntry:
    """One destination the executor may change, in the real run tree."""

    target: Path
    kind: str = "file"
    pattern: str = ""
    root: bool = False


@dataclass(slots=True)
class StagedPath:
    """A writable entry plus the staging copy that stands in for it."""

    target: Path
    staged: Path
    kind: str
    pattern: str = ""
    mount: Path | None = None
    root: bool = False
    # SHA-256 of every file prepare() copied into staging, keyed as promote()
    # addresses it ("" for a file entry, names for a pattern, relative paths
    # for a tree).  `None` means the entry was built by hand and is promoted
    # as-is.  promote() uses the snapshot to apply only real staging changes,
    # so a direct write into the run tree is neither overwritten with the
    # pre-step copy nor swept away.
    base: dict[str, str] | None = None


@dataclass(slots=True)
class PreparedStaging:
    """The bind destinations that were prepared for one sandbox call."""

    binds: list[tuple[Path, Path]] = field(default_factory=list)
    created: list[Path] = field(default_factory=list)
    plan: list[StagedPath] = field(default_factory=list)

    @property
    def mounts(self) -> list[Path]:
        return [destination for destination, _source in self.binds]


def staging_root(run_dir: Path) -> Path:
    # Deliberately not `resolve()`: `out` is written by the host and must not
    # be allowed to become a symlink that redirects the promotion.
    return Path(run_dir).resolve() / STAGING_REL


def _relative(path: Path, parent: Path) -> str:
    try:
        return path.relative_to(parent).as_posix()
    except ValueError as exc:
        raise RuntimeFailure(f"staged path escapes {parent}: {path}") from exc


def _force_rmtree(path: Path) -> None:
    """Remove a staging tree even when the executor made entries read-only."""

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

    grant(path)
    shutil.rmtree(path)


def reject_symlink_chain(root: Path, candidate: Path) -> None:
    """Refuse a symlink anywhere between root and candidate."""
    try:
        parts = candidate.relative_to(root).parts
    except ValueError as exc:
        raise RuntimeFailure(f"path escapes {root}: {candidate}") from exc
    probe = root
    for part in parts:
        probe = probe / part
        try:
            mode = probe.lstat().st_mode
        except FileNotFoundError:
            return
        if stat.S_ISLNK(mode):
            raise RuntimeFailure(f"refusing a symlink in the staging path: {probe}")


def build_plan(  # noqa: C901
    entries: Iterable[WritableEntry],
    *,
    run_dir: Path,
    project: Path,
    staging: Path,
    allow_project_root: bool = False,
) -> list[StagedPath]:
    """Map every writable destination to its staging copy."""
    run = Path(run_dir).resolve()
    project = Path(project).resolve()
    staging = Path(staging)
    if staging != run and run not in staging.parents:
        raise RuntimeFailure(f"staging directory escapes the run: {staging}")
    plan: list[StagedPath] = []
    seen: set[Path] = set()

    def covers(cover: StagedPath, item: StagedPath) -> bool:
        if cover.root != item.root:
            return False
        if cover.kind == "tree":
            return cover.target in item.target.parents
        if cover.kind == "pattern" and item.kind == "file":
            return item.target.parent == cover.target and fnmatch.fnmatch(
                item.target.name, cover.pattern or "*"
            )
        return False

    def add_plan(item: StagedPath) -> None:
        if any(covers(existing, item) for existing in plan):
            return
        if item.kind in {"tree", "pattern"}:
            kept: list[StagedPath] = []
            for existing in plan:
                if covers(item, existing):
                    seen.discard(existing.target)
                    continue
                kept.append(existing)
            plan[:] = kept
        plan.append(item)
        seen.add(item.target)

    for entry in entries:
        raw = Path(entry.target)
        if entry.root:
            if not allow_project_root:
                raise RuntimeFailure(
                    f"a project-root artifact cannot be staged in a worktree: {raw}"
                )
            reject_symlink_chain(project, raw)
        else:
            reject_symlink_chain(run, raw)
        target = raw.resolve()
        if target in seen:
            continue
        if entry.root:
            if target == project or project not in target.parents:
                raise RuntimeFailure(f"root artifact escapes the project: {target}")
            rel = target.relative_to(project)
            if not rel.parts:
                raise RuntimeFailure("refusing to stage the project root itself")
            add_plan(
                StagedPath(
                    target=target,
                    staged=staging / ROOT_DIRNAME / rel,
                    kind=entry.kind,
                    pattern=entry.pattern,
                    mount=None,
                    root=True,
                )
            )
            continue

        if target == run or run not in target.parents:
            raise RuntimeFailure(f"writable path escapes the run: {target}")
        if target == staging or staging in target.parents:
            raise RuntimeFailure(f"refusing to stage the staging directory: {target}")

        if entry.kind in {"tree", "pattern"}:
            mount = target
            staged = staging / _relative(target, run)
        else:
            mount = target.parent
            if mount == run:
                raise RuntimeFailure(
                    f"refusing to expose the run root writable for {target.name}"
                )
            staged = staging / _relative(mount, run) / target.name

        add_plan(
            StagedPath(
                target=target,
                staged=staged,
                kind=entry.kind,
                pattern=entry.pattern,
                mount=mount,
                root=False,
            )
        )
    return plan


def _unique_mounts(plan: Sequence[StagedPath]) -> list[tuple[Path, Path]]:
    """Return (destination, source) binds, outer directories first."""
    mapping: dict[Path, Path] = {}
    for entry in plan:
        if entry.mount is None:
            continue
        source = entry.staged.parent if entry.kind == "file" else entry.staged
        current = mapping.get(entry.mount)
        if current is not None and current != source:
            raise RuntimeFailure(f"conflicting staging sources for {entry.mount}")
        mapping[entry.mount] = source

    kept: list[Path] = []
    for destination in sorted(mapping, key=lambda item: len(item.parts)):
        if any(parent == destination or parent in destination.parents for parent in kept):
            continue
        kept.append(destination)
    return [(destination, mapping[destination]) for destination in kept]


def _copy_tree(source: Path, destination: Path) -> None:
    """Copy a tree without following or keeping a symlink."""
    root = Path(source)
    if root.is_symlink():
        raise RuntimeFailure(f"refusing to stage a symlinked directory: {root}")
    for current, dirs, files in os.walk(root, followlinks=False):
        current_path = Path(current)
        rel = current_path.relative_to(root)
        if current_path.is_symlink():
            raise RuntimeFailure(f"refusing to stage a symlinked directory: {current_path}")
        keep_dirs: list[str] = []
        for name in dirs:
            child = current_path / name
            if name in IGNORED_DIR_NAMES:
                continue
            if child.is_symlink():
                raise RuntimeFailure(f"refusing to stage a symlinked directory: {child}")
            keep_dirs.append(name)
        dirs[:] = keep_dirs
        target_dir = Path(destination) / rel
        target_dir.mkdir(parents=True, exist_ok=True)
        for name in files:
            if Path(name).suffix in IGNORED_FILE_SUFFIXES:
                continue
            source_file = current_path / name
            info = source_file.lstat()
            if stat.S_ISLNK(info.st_mode):
                raise RuntimeFailure(f"refusing to stage a symlinked file: {source_file}")
            if not stat.S_ISREG(info.st_mode):
                raise RuntimeFailure(f"refusing to stage a special file: {source_file}")
            shutil.copyfile(source_file, target_dir / name, follow_symlinks=False)


def prepare(  # noqa: C901
    plan: Sequence[StagedPath], *, run_dir: Path
) -> PreparedStaging:
    """Copy the writable trees into staging and create their bind points."""
    run = Path(run_dir).resolve()
    prepared = PreparedStaging(plan=list(plan))
    staging = staging_root(run)
    reject_symlink_chain(run, staging)
    if staging.exists():
        _force_rmtree(staging)
    staging.mkdir(parents=True, exist_ok=True)
    for entry in plan:
        entry.staged.parent.mkdir(parents=True, exist_ok=True)

    for destination, source in _unique_mounts(plan):
        if run != destination and run not in destination.parents:
            raise RuntimeFailure(f"staging destination escapes the run: {destination}")
        reject_symlink_chain(run, destination)
        if destination.is_symlink():
            raise RuntimeFailure(f"refusing to stage a symlink: {destination}")
        if destination.exists() and not destination.is_dir():
            raise RuntimeFailure(f"expected a directory to stage: {destination}")
        if not destination.exists():
            destination.mkdir(parents=True, exist_ok=True)
            prepared.created.append(destination)
        source.mkdir(parents=True, exist_ok=True)
        if destination.exists():
            _copy_tree(destination, source)
        prepared.binds.append((destination, source))

    for entry in plan:
        if entry.root:
            entry.staged.parent.mkdir(parents=True, exist_ok=True)
            # Корневой артефакт может уже существовать в проекте (например
            # skills-lock.json): берём его в staging, иначе promote сравнит
            # пустоту с пустотой и файл не перенесётся при первой записи.
            # Только обычный файл с nlink == 1: симлинк или жёсткая ссылка
            # из project_root — это уже подмена, её не копируем (RUN-08).
            try:
                info = entry.target.lstat()
            except FileNotFoundError:
                info = None
            if info is not None:
                if stat.S_ISLNK(info.st_mode):
                    raise RuntimeFailure(
                        f"refusing a symlinked root artifact: {entry.target}"
                    )
                if not stat.S_ISREG(info.st_mode):
                    raise RuntimeFailure(
                        f"refusing a non-regular root artifact: {entry.target}"
                    )
                if info.st_nlink != 1:
                    raise RuntimeFailure(
                        f"refusing a hard-linked root artifact: {entry.target}"
                    )
                shutil.copyfile(entry.target, entry.staged, follow_symlinks=False)
    for entry in plan:
        entry.base = _snapshot(entry, run)
    return prepared


def _read_regular(path: Path, *, max_bytes: int = MAX_FILE_BYTES) -> bytes:
    """Read one staged file through a single fd, checked as it is read.

    `lstat` then `read_bytes()` by path leaves a window in which the staged
    tree — written by the executor — can swap the file for a symlink or a
    hard link after the check.  `O_NOFOLLOW` plus `fstat` on the open fd
    makes the checked inode the read inode.
    """
    try:
        if hasattr(os, "O_NOFOLLOW"):
            flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0)
            fd = os.open(path, flags)
        else:
            # Windows lacks O_NOFOLLOW: symlinks require admin/developer mode,
            # so the race is not practically exploitable here.  Guard with
            # is_symlink instead.  O_BINARY prevents CRLF->LF translation and
            # Ctrl-Z truncation during raw byte / git-show comparisons.
            if path.is_symlink():
                raise OSError("refusing to follow symlink on Windows")
            fd = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0))
    except OSError as exc:
        raise RuntimeFailure(f"refusing to promote {path}: {exc}") from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise RuntimeFailure(f"refusing to promote a special file: {path}")
        if info.st_nlink != 1:
            # A hard link is a hole: `link(state.json, staged/ok.md)` would
            # turn the witness into artifact bytes.  Nothing legitimate
            # needs one.
            raise RuntimeFailure(f"refusing to promote a hard-linked file: {path}")
        if info.st_size > max_bytes:
            raise RuntimeFailure(
                f"refusing to promote a file larger than {max_bytes} bytes: {path}"
            )
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 1024 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise RuntimeFailure(
                    f"refusing to promote a file larger than {max_bytes} bytes: {path}"
                )
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def _protected_parts(base: Sequence[str], parts: Sequence[str]) -> bool:
    """Whether `parts`, under `base`, is a tree a promotion must never carry.

    Judged on the full run-relative path, not on the base alone: with base
    `("tasks",)` the old `len(base) >= 2` guard let
    `TASK-1/verification/TASK-1.json` through, and a producer's forged PASS
    report was promoted as if the verifier had written it.  A tree whose
    declared target already *is* the witness directory is the verifier's
    own destination (a producer can never be granted one — see
    `unsafe_producer_path`), so only a witness segment the tree walk
    introduces below the target is refused.
    """
    if not parts:
        return True
    full = tuple(base) + tuple(parts)
    if full[:2] == ("artifacts", "verification") and len(base) < 2:
        return True
    if (
        full[0] == "tasks"
        and len(full) >= 3
        and full[2] == "verification"
        and len(base) < 3
    ):
        return True
    return full[:1] in {("checks",), ("runtime",), (".git",)}


def _tree_files(  # noqa: C901
    root: Path, target_rel: tuple[str, ...]
) -> list[tuple[Path, bytes]]:
    """Validated (relative, bytes) for every file under root."""
    if root.is_symlink():
        raise RuntimeFailure(f"refusing to promote a symlinked tree: {root}")
    if not root.is_dir():
        raise RuntimeFailure(f"expected a directory in staging: {root}")
    collected: list[tuple[Path, bytes]] = []
    byte_total = 0
    for current, dirs, files in os.walk(root, followlinks=False):
        current_path = Path(current)
        rel_dir = current_path.relative_to(root)
        if current_path.is_symlink():
            raise RuntimeFailure(f"refusing to promote a symlinked directory: {current_path}")
        keep_dirs: list[str] = []
        for name in dirs:
            child = current_path / name
            if name in IGNORED_DIR_NAMES:
                continue
            if child.is_symlink():
                raise RuntimeFailure(f"refusing to promote a symlinked directory: {child}")
            keep_dirs.append(name)
        dirs[:] = keep_dirs
        for name in files:
            if Path(name).suffix in IGNORED_FILE_SUFFIXES:
                continue
            source = current_path / name
            rel = rel_dir / name
            if _protected_parts(target_rel, rel.parts):
                continue
            if len(collected) >= MAX_PROMOTE_FILES:
                raise RuntimeFailure(
                    "партия promote слишком велика: "
                    f"больше {MAX_PROMOTE_FILES} файлов "
                    f"(лимит {MAX_PROMOTE_FILES} / {MAX_PROMOTE_BYTES})"
                )
            remaining = MAX_PROMOTE_BYTES - byte_total
            if remaining < 0:
                raise RuntimeFailure(
                    "партия promote слишком велика: "
                    f"{byte_total} байт (лимит {MAX_PROMOTE_BYTES})"
                )
            payload = _read_regular(source, max_bytes=remaining)
            byte_total += len(payload)
            collected.append((rel, payload))
    return collected


def _digest(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def _snapshot(entry: StagedPath, run: Path) -> dict[str, str]:
    """Hashes of the files prepare() copied, keyed as promote() sees them."""
    staged = Path(entry.staged)
    if entry.kind == "file":
        if not staged.is_file() or staged.is_symlink():
            return {}
        return {"": _digest(_read_regular(staged))}
    if not staged.is_dir():
        return {}
    if entry.kind == "pattern":
        return {
            source.name: _digest(_read_regular(source))
            for source in sorted(staged.iterdir())
            if source.is_file()
            and not source.is_symlink()
            and fnmatch.fnmatch(source.name, entry.pattern or "*")
        }
    target = Path(entry.target)
    target_rel = (
        ()
        if entry.root
        else (tuple(target.relative_to(run).parts) if target.is_relative_to(run) else ())
    )
    return {
        relative.as_posix(): _digest(payload)
        for relative, payload in _tree_files(staged, target_rel)
    }


def _ensure_parents(anchor: Path, parent: Path) -> None:
    """Create `parent` below `anchor`, refusing a symlink as it goes."""
    rel = parent.relative_to(anchor)
    probe = anchor
    for part in rel.parts:
        probe = probe / part
        if probe.is_symlink():
            raise RuntimeFailure(f"refusing to write through a symlink: {probe}")
        if probe.exists():
            if not probe.is_dir():
                raise RuntimeFailure(f"not a directory: {probe}")
            continue
        probe.mkdir()


def _write(target: Path, payload: bytes, anchor: Path) -> None:
    _ensure_parents(anchor, target.parent)
    write_bytes_nofollow(target, payload, anchor=anchor)


def promote(  # noqa: C901
    plan: Sequence[StagedPath],
    *,
    run_dir: Path,
    project: Path,
    guard_shrinkage: bool = False,
) -> list[Path]:
    """Check every staged destination, then copy it into the real tree."""
    run = Path(run_dir).resolve()
    project = Path(project).resolve()
    writes: list[tuple[Path, bytes, Path]] = []
    deletions: list[tuple[Path, Path]] = []
    file_count = 0
    byte_total = 0

    def consider(target: Path, payload: bytes, anchor: Path) -> None:
        nonlocal file_count, byte_total
        file_count += 1
        byte_total += len(payload)
        if file_count > MAX_PROMOTE_FILES or byte_total > MAX_PROMOTE_BYTES:
            raise RuntimeFailure(
                "партия promote слишком велика: "
                f"{file_count} файлов / {byte_total} байт "
                f"(лимит {MAX_PROMOTE_FILES} / {MAX_PROMOTE_BYTES})"
            )
        writes.append((target, payload, anchor))

    for entry in plan:
        staged = Path(entry.staged)
        target = Path(entry.target)
        anchor = project if entry.root else run
        base = entry.base
        reject_symlink_chain(run, staged)
        if entry.kind == "file":
            if not staged.exists():
                if base is not None and "" in base:
                    deletions.append((target, anchor))
                continue
            payload = _read_regular(
                staged, max_bytes=max(0, MAX_PROMOTE_BYTES - byte_total)
            )
            if base is not None and base.get("") == _digest(payload):
                continue
            consider(target, payload, anchor)
        elif entry.kind == "pattern":
            if staged.exists() and not staged.is_dir():
                raise RuntimeFailure(f"expected a directory in staging: {staged}")
            if not staged.is_dir():
                if base is not None and not staged.exists():
                    for name in base:
                        if fnmatch.fnmatch(name, entry.pattern or "*"):
                            deletions.append((target / name, anchor))
                continue
            seen: set[str] = set()
            for source in sorted(staged.iterdir()):
                if not fnmatch.fnmatch(source.name, entry.pattern or "*"):
                    continue
                if source.is_dir() and not source.is_symlink():
                    continue
                # Всё остальное (файл, симлинк, FIFO, сокет) проверяет
                # _read_regular: спецфайл под маской шаблона — fail-closed.
                seen.add(source.name)
                payload = _read_regular(
                    source, max_bytes=max(0, MAX_PROMOTE_BYTES - byte_total)
                )
                if base is not None and base.get(source.name) == _digest(payload):
                    continue
                consider(target / source.name, payload, anchor)
            if base is not None:
                for name in base:
                    if name not in seen:
                        deletions.append((target / name, anchor))
        else:
            if not staged.exists():
                if base is not None:
                    deletions.extend((target / name, anchor) for name in base)
                continue
            target_rel = tuple(target.relative_to(run).parts) if anchor == run else ()
            staged_files = _tree_files(staged, target_rel)
            current: set[str] = set()
            for relative, payload in staged_files:
                key = relative.as_posix()
                current.add(key)
                if base is not None and base.get(key) == _digest(payload):
                    continue
                consider(target / relative, payload, anchor)
            if base is not None:
                deletions.extend(
                    (target / name, anchor) for name in base if name not in current
                )
                continue
            # Legacy entry built without a snapshot: sweep target files that
            # are no longer in staging, keeping the empty-staging shortcut.
            kept = {relative for relative, _ in staged_files}
            if not kept or not target.is_dir():
                continue
            for walk_root, dirs, files in os.walk(target, followlinks=False):
                current_path = Path(walk_root)
                dirs[:] = [
                    name
                    for name in dirs
                    if name not in IGNORED_DIR_NAMES
                    and not (current_path / name).is_symlink()
                ]
                rel_dir = current_path.relative_to(target)
                for name in files:
                    source_file = current_path / name
                    if source_file.is_symlink() or Path(name).suffix in IGNORED_FILE_SUFFIXES:
                        continue
                    rel = rel_dir / name
                    if rel in kept or _protected_parts(target_rel, rel.parts):
                        continue
                    deletions.append((source_file, anchor))

    backups: list[tuple[Path, bytes | None, Path]] = []
    promoted: list[Path] = []
    try:
        for target, payload, anchor in writes:
            # Цепочка симлинков к цели проверяется до чтения старого содержимого,
            # иначе подставной симлинк в родительской директории прочитается
            # «по прямому назначению».
            reject_symlink_chain(anchor, target)
            if target.is_symlink():
                raise RuntimeFailure(f"refusing to overwrite a symlink: {target}")
            previous = _read_regular(target) if target.is_file() else None
            if previous == payload:
                continue
            if guard_shrinkage:
                check_shrinkage(target, previous, payload)
            backups.append((target, previous, anchor))
            _write(target, payload, anchor)
            promoted.append(target)

        # Удаление живёт в том же rollback-блоке, что и запись: сбой посреди
        # партии возвращает уже удалённые файлы.
        for target, anchor in deletions:
            reject_symlink_chain(anchor, target)
            if target.is_symlink():
                raise RuntimeFailure(f"refusing to delete a symlink: {target}")
            if not target.is_file():
                continue
            backups.append((target, _read_regular(target), anchor))
            target.unlink()
    except Exception:
        # Откат уже записанных файлов и удаление созданных — партия не
        # оставляет после себя битого цикла записи.
        for target, previous, anchor in reversed(backups):
            try:
                if previous is None:
                    if target.exists() and not target.is_symlink():
                        target.unlink()
                else:
                    _ensure_parents(anchor, target.parent)
                    write_bytes_nofollow(target, previous, anchor=anchor)
            except (OSError, FactoryError):
                continue
        raise
    return promoted


def cleanup(prepared: PreparedStaging, *, run_dir: Path) -> None:
    """Remove staging and every empty artifact directory the step created."""
    staging = staging_root(run_dir)
    reject_symlink_chain(Path(run_dir).resolve(), staging)
    if staging.exists():
        _force_rmtree(staging)
    for directory in sorted(prepared.created, key=lambda item: len(item.parts), reverse=True):
        try:
            directory.rmdir()
        except OSError:
            continue
