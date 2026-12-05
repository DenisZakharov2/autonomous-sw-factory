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
    assert "NEEDS_HUMAN" in VerdictStatus.__args__  # type: ignore[attr-defined]


def test_event_typed_dict() -> None:
    event: Event = {
        "seq": 1,
        "prev_hash": "00",
        "hash": "ab",
        "ts": "2024-01-01T00:00:00Z",
        "stage": "s_in",
        "task_id": None,
        "role": "pm",
        "event_type": "INIT",
        "why": "bootstrap",
        "for_what": "run",
        "action": "init",
        "verdict_status": "PASS",
        "verified_by": "verifier",
        "artifacts": [{"path": "x.md", "sha256": "deadbeef"}],
    }
    assert event["seq"] == 1
    assert event["verified_by"] == "verifier"
    assert event["artifacts"][0]["path"] == "x.md"
