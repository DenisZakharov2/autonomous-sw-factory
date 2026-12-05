"""Shared type definitions for the factory."""
from __future__ import annotations

try:  # Python 3.11+
    from typing import NotRequired
except ImportError:  # pragma: no cover - Python 3.10 fallback
    from typing_extensions import NotRequired  # type: ignore[import]  # pragma: no cover

from typing import Literal, TypedDict

EventType = Literal[
    "INIT",
    "STAGE_RESET",
    "TASK_ADD",
    "TASK_CLAIM",
    "TASK_DONE",
    "TASK_RESET",
    "ARTIFACT_SUBMIT",
    "ARTIFACT_RERECORD",
    "GATE_DECISION",
    "VERIFY",
    "VETO",
    "REWORK",
    "RISK_ACCEPTANCE",
    "SKILL_INSTALL",
]

VerdictStatus = Literal[
    "INIT_OK",
    "DRAFT",
    "PASS",
    "FAIL",
    "NEEDS_HUMAN",
    "ACCEPTED_RISK",
    "BLOCKED",
]


class Event(TypedDict):
    seq: int
    prev_hash: str
    hash: str
    ts: str
    stage: str
    task_id: str | None
    role: str
    event_type: EventType
    why: str
    for_what: str
    action: str
    verdict_status: VerdictStatus
    verified_by: str
    artifacts: NotRequired[list[dict[str, str]]]
