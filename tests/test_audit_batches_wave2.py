"""Audit batches 1-8, wave 2 regressions: validation, bounds, error handling."""
from __future__ import annotations

from pathlib import Path

from conftest import verification_report_text

from factory.config import load_artifacts
from factory.engine.verification import verification_report


def _stage_report(run_dir: Path, stage_id: str = "s4_build", *, verdict: str = "PASS") -> Path:
    path = run_dir / "artifacts" / "verification" / stage_id / "verification.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(verification_report_text(f"stage {stage_id}", verdict=verdict), encoding="utf-8")
    return path


# -- ENG-2B-11: verdict_errors from verification_reported --------------------


def test_verification_report_keeps_verdict_errors_when_report_checks_are_silent(
    nano_run, monkeypatch
):
    run_dir, _state, _event = nano_run
    path = _stage_report(run_dir)
    path.write_text(
        verification_report_text("stage s4_build").replace(
            "- Вердикт: PASS", "- Вердикт: PASS | FAIL"
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "factory.engine.verification.validate_verification_report", lambda *_a, **_k: []
    )
    _path, errors, verdict, _reason = verification_report(
        run_dir, load_artifacts(), stage_id="s4_build"
    )
    assert verdict is None
    assert any("verdict" in error for error in errors)


def test_verification_report_does_not_duplicate_verdict_errors(nano_run):
    run_dir, _state, _event = nano_run
    path = _stage_report(run_dir)
    path.write_text(
        verification_report_text("stage s4_build").replace(
            "- Вердикт: PASS", "- Вердикт: PASS | FAIL"
        ),
        encoding="utf-8",
    )
    _path, errors, verdict, _reason = verification_report(
        run_dir, load_artifacts(), stage_id="s4_build"
    )
    assert verdict is None
    verdict_errors = [error for error in errors if "verdict" in error]
    assert len(verdict_errors) == 1
    assert len(errors) == len(set(errors))

    _stage_report(run_dir)
    _path, errors, verdict, _reason = verification_report(
        run_dir, load_artifacts(), stage_id="s4_build"
    )
    assert verdict == "PASS"
    assert errors == []
