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
    "PARTIAL",
    "NEEDS_HUMAN",
    "ACCEPTED_RISK",
    "BLOCKED",
]


class EventModel(TypedDict):
    tier: str
    model_id: str
    effort: str


class EventArtifact(TypedDict):
    path: str
    sha256: str
    bytes: int
    old_sha256: NotRequired[str]


class EventVerdict(TypedDict):
    status: VerdictStatus
    verified_by: str
    reason_code: NotRequired[str]
    evidence: NotRequired[list[str]]


class Event(TypedDict):
    """One journal event, field for field as `journal.record_event` writes it.

    `reason` is present only on events that carry one (re-records, verifier
    FAILs); every other key is always written.
    """

    event_id: str
    run_id: str
    seq: int
    timestamp_utc: str
    stage: str
    task_id: str | None
    role: str
    event_type: EventType
    model: EventModel
    why: str
    for_what: str
    action: str
    artifacts: list[EventArtifact]
    verdict: EventVerdict
    parent_event_id: str | None
    prev_hash: str
    hash: str
    reason: NotRequired[str]
