"""Tripwires around an executor call.

The engine owns `state.json` and `blackbox.jsonl`; an agent that rewrites them
can forge its own progress.  The loop fingerprints the protected files and the
runs root before every step and refuses to continue if the executor touched
them.  This is a detector, not a sandbox: it proves tampering happened, it
does not prevent it.  Real isolation is `factory.runtime.sandbox`.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from ..journal import sha256_file

PROTECTED_FILES = (
    "state.json",
    "blackbox.jsonl",
    "blackbox.lock",
    "idea.md",
    "AUDIT_TRAIL.md",
    "checkpoint.json",
    "constraints.md",
    "runtime/usage.jsonl",
)

# The verifier's witness dirs, the eval checks tree and the backup bundles:
# a step that rewrites a file inside them is tampering just like a rewrite of
# a root control file.  `tasks/*/verification` is added per existing task
# directory.  `backups/` is writable only for `s_in`; the loop allows that
# drift explicitly.
PROTECTED_DIRS = ("checks", "artifacts/verification", "runtime/evidence", "backups")


def _protected_paths(run_dir: Path) -> list[str]:  # noqa: C901
    names: list[str] = list(PROTECTED_FILES)
    seen: set[str] = set(names)

    def add(path: Path) -> None:
        relative = path.relative_to(run_dir).as_posix()
        if relative not in seen:
            seen.add(relative)
            names.append(relative)

    def add_tree(root: Path) -> None:
        add(root)
        if root.is_symlink() or not root.is_dir():
            return
        for path in sorted(root.rglob("*")):
            if path.is_symlink() or path.is_file():
                add(path)

    for relative in PROTECTED_DIRS:
        add_tree(run_dir / relative)
    tasks = run_dir / "tasks"
    if tasks.exists() or tasks.is_symlink():
        add(tasks)
        if tasks.is_dir() and not tasks.is_symlink():
            for task in sorted(tasks.iterdir()):
                add(task)
                if not task.is_dir() or task.is_symlink():
                    continue
                verification = task / "verification"
                if verification.exists() or verification.is_symlink():
                    add_tree(verification)
    return names


@dataclass(frozen=True)
class Fingerprint:
    files: dict[str, str | None]
    entries: frozenset[str]
    run_dir: Path

    @classmethod
    def capture(cls, run_dir: Path) -> Fingerprint:
        run_dir = run_dir.resolve()
        files: dict[str, str | None] = {}
        for name in _protected_paths(run_dir):
            path = run_dir / name
            if path.is_symlink():
                # Подмена control-файла симлинком — неabsence и не
                # изменившийся хеш цели: фиксируем отдельным маркером, так
                # что любая подмена даёт drift (RUN-11).
                try:
                    files[name] = f"<symlink>{os.readlink(path)}"
                except OSError:
                    files[name] = "<symlink>"
            elif path.is_file():
                files[name] = sha256_file(path)
            elif path.is_dir():
                files[name] = "<dir>"
            else:
                files[name] = None
        entries: set[str] = set()
        parent = run_dir.parent
        if parent.is_dir():
            for entry in parent.iterdir():
                if entry.name == run_dir.name:
                    continue
                if entry.name == ".archive":
                    continue
                entries.add(entry.name)
        return cls(files=files, entries=frozenset(entries), run_dir=run_dir)

    def drift(
        self,
        later: Fingerprint,
        allowed_paths: frozenset[str] | set[str] = frozenset(),
        *,
        allowed_exact: frozenset[str] | set[str] = frozenset(),
    ) -> list[str]:
        problems: list[str] = []

        def allowed(name: str) -> bool:
            return name in allowed_exact or any(
                name == item or name.startswith(f"{item.rstrip('/')}/")
                for item in allowed_paths
            )

        for name, before in self.files.items():
            if allowed(name):
                continue
            after = later.files.get(name)
            if before == after:
                continue
            if before is None:
                problems.append(f"executor created protected file {name}")
            elif after is None:
                problems.append(f"executor deleted protected file {name}")
            else:
                problems.append(f"executor modified protected file {name}")
        for name in sorted(set(later.files) - set(self.files)):
            if allowed(name):
                continue
            problems.append(f"executor created protected file {name}")
        for name in sorted(later.entries - self.entries):
            problems.append(f"executor wrote outside the run directory: {name}")
        for name in sorted(self.entries - later.entries):
            problems.append(f"executor removed a path outside the run directory: {name}")
        return problems
