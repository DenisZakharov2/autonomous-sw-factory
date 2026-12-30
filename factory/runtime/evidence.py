"""Machine-readable evidence for gates and for the human who takes over.

A gate approver needs facts, not a summary: the deterministic verdict, the
hashes that were recorded, and the journal position.  Evidence is written
under `runtime/evidence/`, outside the artifact namespace, so it never
pollutes the hashes the journal covers.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from ..errors import JournalError
from ..journal import read_events, sha256_file, utc_now
from ..paths import write_bytes_nofollow
from ..state import load_state
from ..verify import verify_run
from .base import RuntimeFailure
from .staging import reject_symlink_chain

STAGE_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
EVIDENCE_SEQUENCE_RE = re.compile(r"^(?:step|human)-(\d+)-")


class EvidenceStore:
    def __init__(self, run_dir: Path) -> None:
        self.run_dir = run_dir
        self.directory = run_dir / "runtime" / "evidence"

    def _sequence(self) -> int:
        """Use the journal position so evidence files never overwrite each other.

        The state is the fast answer; the journal is the fallback when the
        state is unreadable.  Returning a constant would collapse every
        evidence file onto one name, and the audit trail would lose its own
        entries quietly.
        """
        try:
            return int(load_state(self.run_dir)["event_count"])
        except Exception:  # noqa: BLE001 - the state may be damaged mid-run
            try:
                return len(read_events(self.run_dir / "blackbox.jsonl"))
            except (JournalError, OSError):
                # State и журнал нечитаемы — нумеруем после уже написанных
                # файлов доказательств, чтобы не стереть существующее.
                if self.directory.exists():
                    highest = -1
                    for entry in self.directory.iterdir():
                        if not entry.is_file():
                            continue
                        match = EVIDENCE_SEQUENCE_RE.match(entry.name)
                        if match:
                            highest = max(highest, int(match.group(1)))
                    return highest + 1
                return 0

    def _stage_name(self, order: dict[str, Any]) -> str:
        stage = str(order.get("stage") or "stage")
        if ".." in stage or not STAGE_NAME_RE.fullmatch(stage):
            raise JournalError(f"unsafe stage name for evidence file: {stage!r}")
        return stage

    def _write(self, name: str, payload: dict[str, Any]) -> Path:
        run_root = self.run_dir.resolve()
        directory = run_root / self.directory.relative_to(self.run_dir)
        try:
            reject_symlink_chain(run_root, directory)
        except RuntimeFailure as exc:
            raise JournalError(str(exc)) from exc
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / name
        if path.resolve().parent != directory.resolve():
            raise JournalError(f"evidence path escapes {directory}: {name!r}")
        content = (json.dumps({"timestamp_utc": utc_now(), **payload}, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        write_bytes_nofollow(path, content, append=False, anchor=run_root)
        return path

    def write_step(self, step: int, order: dict[str, Any], payload: dict[str, Any]) -> Path:
        stage = self._stage_name(order)
        name = f"step-{self._sequence():04d}-{stage}-{step:02d}.json"
        return self._write(name, {"step": step, "order": order, **payload})

    def write_human_stop(self, order: dict[str, Any], payload: dict[str, Any]) -> Path:
        stage = self._stage_name(order)
        name = f"human-{self._sequence():04d}-{stage}.json"
        return self._write(name, {"order": order, **payload})

    def gate_evidence(
        self, order: dict[str, Any], extra: list[str] | None = None
    ) -> list[str]:
        stage = str(order.get("stage") or "")
        evidence: list[str] = []
        errors = verify_run(self.run_dir, stage, require_gate=False) if stage else []
        evidence.append(
            f"factory verify --stage {stage}: {len(errors)} error(s)"
            + (f" ({errors[0]})" if errors else "")
        )
        state_path = self.run_dir / "state.json"
        if state_path.is_file():
            evidence.append(f"state.json sha256 {sha256_file(state_path)[:16]}")
        try:
            events = read_events(self.run_dir / "blackbox.jsonl")
        except Exception:  # noqa: BLE001 - evidence must never mask the gate
            events = []
        if events:
            evidence.append(
                f"journal: {len(events)} events, head {str(events[-1].get('hash'))[:16]}"
            )
        for event in events:
            if event.get("event_type") != "ARTIFACT_SUBMIT":
                continue
            if str(event.get("stage")) != stage:
                continue
            for item in event.get("artifacts") or []:
                evidence.append(
                    f"artifact {item.get('path')} sha256 {str(item.get('sha256'))[:16]}"
                )
        # Дедуп одинаковых путей (повторная сдача отчёта) оставляет последний
        # хеш; строки verify/state/journal не трогаем (RUN-15).
        deduped: dict[str, str] = {}
        for line in evidence:
            if line.startswith("artifact "):
                path, sep, digest = line[len("artifact ") :].partition(" sha256 ")
                if sep:
                    deduped[path] = digest
        evidence = [line for line in evidence if not line.startswith("artifact ")]
        evidence.extend(f"artifact {path} sha256 {digest}" for path, digest in deduped.items())
        if extra:
            extra_lines = [str(line) for line in extra]
            # `extra` — обязательная часть доказательств: резервируем под неё
            # место, иначе срез [:16] выкинул бы её целиком.
            room = max(0, 16 - len(extra_lines))
            evidence = evidence[:room] + extra_lines
        return evidence[:16]
