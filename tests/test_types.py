"""Tests for factory.types shared type definitions."""
from __future__ import annotations

from factory.types import Event, EventType, VerdictStatus


def test_event_type_values() -> None:
    assert "INIT" in EventType.__args__  # type: ignore[attr-defined]
    assert "GATE_DECISION" in EventType.__args__  # type: ignore[attr-defined]
    assert "SKILL_INSTALL" in EventType.__args__  # type: ignore[attr-defined]


def test_verdict_status_values() -> None:
    assert "PASS" in VerdictStatus.__args__  # type: ignore[attr-defined]
    assert "FAIL" in VerdictStatus.__args__  # type: ignore[attr-defined]
    assert "PARTIAL" in VerdictStatus.__args__  # type: ignore[attr-defined]
    assert "NEEDS_HUMAN" in VerdictStatus.__args__  # type: ignore[attr-defined]


def test_event_typed_dict() -> None:
    """The TypedDict mirrors the event `journal.record_event` actually writes."""
    event: Event = {
        "event_id": "EVT-000001",
        "run_id": "run-01",
        "seq": 1,
        "timestamp_utc": "2026-01-01T00:00:00Z",
        "stage": "s00_intake",
        "task_id": None,
        "role": "00-orchestrator",
        "event_type": "GATE_DECISION",
        "model": {"tier": "tier-2-balanced", "model_id": "runtime-default", "effort": "medium"},
        "why": "gate decision",
        "for_what": "close s00_intake",
        "action": "Gate gate_s00 partial approval by human:alice (1/2)",
        "artifacts": [{"path": "artifacts/plan.md", "sha256": "a" * 64, "bytes": 7}],
        "verdict": {"status": "PARTIAL", "verified_by": "human:alice", "evidence": ["brief ok"]},
        "parent_event_id": None,
        "prev_hash": "0" * 64,
        "hash": "b" * 64,
    }
    assert event["seq"] == 1
    assert event["timestamp_utc"] == "2026-01-01T00:00:00Z"
    assert event["verdict"]["status"] == "PARTIAL"
    assert event["verdict"]["verified_by"] == "human:alice"
    assert event["artifacts"][0]["path"] == "artifacts/plan.md"
    assert "reason" not in event
