"""Audit batches 1-8, wave 3 regressions: locking, atomicity, timeouts, parity."""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from factory.engine import gate_approve, make_approval_token, submit_work
from factory.engine import gates as gates_mod
from factory.errors import RunError
from factory.journal import read_events
from factory.state import load_state

BRIEF = (
    "## 1. Цель (JTBD)\n\nХранить задачи.\n"
    "## 2. Out-of-Scope\n\nНет синхронизации.\n"
    "## 3. Требования\n\nОдна задача — одна строка.\n"
    "## 4. Профиль\n\nОдин пользователь.\n"
)
GLOSSARY = "## Термины\n\nЗадача — единица работы.\n"


def _write(run: Path, relative: str, text: str) -> Path:
    path = run / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _submit_intake(run: Path) -> dict:
    _write(run, "artifacts/interview-brief.md", BRIEF)
    _write(run, "artifacts/GLOSSARY.md", GLOSSARY)
    return submit_work(
        run.name,
        stage_id="s00_intake",
        role="01-smart-interviewer",
        artifacts=["artifacts/interview-brief.md", "artifacts/GLOSSARY.md"],
        root=run.parent,
    )


# -- ENG-2A-07: JTI store decode errors and bounded legacy expiry ------------


def _jti_store(tmp_path: Path, monkeypatch) -> Path:
    monkeypatch.setenv("FACTORY_CHECKPOINT_DIR", str(tmp_path / "ckpt"))
    store = gates_mod._jti_store_path()
    store.parent.mkdir(parents=True, exist_ok=True)
    return store


def test_non_utf8_jti_store_fails_closed(approval_dir):
    store = gates_mod._jti_store_path()
    store.write_bytes(b"\xff\xfe not utf-8")
    with pytest.raises(RunError, match="approval token store is unavailable"):
        gates_mod._is_jti_spent("any-jti")
    with pytest.raises(RunError, match="approval token store is unavailable"):
        gates_mod._spend_jti("any-jti")


def test_non_utf8_jti_store_leaves_the_gate_decision_untouched(
    nano_run, monkeypatch
):
    run, _, _ = nano_run
    monkeypatch.setenv("FACTORY_APPROVAL_KEY", "a" * 32)
    store = _jti_store(run.parent, monkeypatch)
    _submit_intake(run)
    store.write_bytes(b"\xff\xfe not utf-8")

    token = make_approval_token(
        key=b"a" * 32,
        run_id="run-01",
        subject="gate_s00",
        approver="human:alice",
        action="approve",
    )
    with pytest.raises(RunError, match="approval token store is unavailable"):
        gate_approve(
            "run-01",
            gate_id="gate_s00",
            approver="human:alice",
            evidence=["ok"],
            root=run.parent,
            approval_token=token,
        )
    state = load_state(run)
    assert state["gate_status"]["gate_s00"]["status"] == "pending"
    assert state["stage_status"]["s00_intake"] == "review"
    assert not any(
        event["event_type"] == "GATE_DECISION"
        for event in read_events(run / "blackbox.jsonl")
    )


def test_legacy_jti_entries_expire_on_a_bounded_window(approval_dir):
    store = gates_mod._jti_store_path()
    store.write_text(
        json.dumps({"spent_jtis": ["legacy-jti"]}),
        encoding="utf-8",
    )
    assert gates_mod._is_jti_spent("legacy-jti")
    old = time.time() - gates_mod.MAX_APPROVAL_TTL_S - 60
    os.utime(store, (old, old))
    assert not gates_mod._is_jti_spent("legacy-jti")


def test_malformed_jti_expiry_is_bounded_not_renewed(approval_dir):
    store = gates_mod._jti_store_path()
    store.write_text(
        json.dumps(
            {
                "spent_jtis": ["bad-expiry", "bool-expiry"],
                "expires_at": {"bad-expiry": "soon", "bool-expiry": True},
            }
        ),
        encoding="utf-8",
    )
    old = time.time() - gates_mod.MAX_APPROVAL_TTL_S - 60
    os.utime(store, (old, old))
    assert not gates_mod._is_jti_spent("bad-expiry")
    assert not gates_mod._is_jti_spent("bool-expiry")


def test_empty_jti_store_without_expires_at_stays_valid(approval_dir):
    store = gates_mod._jti_store_path()
    store.write_text(json.dumps({"spent_jtis": []}), encoding="utf-8")
    assert gates_mod._load_jti_store() == set()


@pytest.fixture()
def approval_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_APPROVAL_KEY", "a" * 32)
    return _jti_store(tmp_path, monkeypatch)
