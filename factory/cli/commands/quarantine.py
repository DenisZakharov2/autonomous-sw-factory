"""`factory quarantine` — SkillSpector gate."""
from __future__ import annotations

import argparse
from pathlib import Path

from ...config import resolve_model
from ...errors import FactoryError
from ...journal import append_event
from ...paths import run_dir as safe_run_dir
from ...quarantine import (
    AUTO_ALLOW,
    BLOCK_INCOMPLETE,
    BLOCK_RETRY,
    ESCALATE_HUMAN,
    REJECT_AND_PURGE,
    quarantine_skill,
    verify_lock,
)
from ..common import _runs_root


def cmd_quarantine(args: argparse.Namespace) -> int:
    if args.quarantine_command == "verify-lock":
        errors = verify_lock(
            Path(args.lock),
            Path(args.skills_root) if args.skills_root else None,
            min_coverage=args.min_coverage,
        )
        if errors:
            print("LOCK VERIFICATION FAILED:")
            for error in errors:
                print(f"- {error}")
            return 1
        print(f"LOCK OK: {args.lock}")
        return 0
    if not args.path:
        raise FactoryError("a skill path is required for quarantine scan")
    action, result, entry = quarantine_skill(
        Path(args.path), name=args.name, pack=args.pack, commit=args.commit,
        license=args.license, lock_path=Path(args.lock), approved_by=args.approved_by,
        approval_token=args.approval_token, run_id=args.run_id,
        scanner=args.scanner, min_coverage=args.min_coverage, no_llm=args.no_llm,
    )
    display = args.name or result.skill_name or Path(args.path).name
    print(f"{action}: {display} recommendation={result.recommendation} severity={result.severity} "
          f"complete={result.is_complete} coverage={result.coverage_percent}")
    if result.failed_analyzers:
        print("failed analyzers: " + ", ".join(result.failed_analyzers))
    if entry:
        print(f"lock entry written: {args.lock}")
        human_approved = action == ESCALATE_HUMAN
        if args.run_id:
            run_dir = safe_run_dir(args.run_id, _runs_root(args))
            model = resolve_model("tier-2-balanced")
            append_event(
                run_dir,
                stage="s15_quarantine",
                task_id=None,
                role="00-orchestrator",
                event_type="SKILL_INSTALL",
                why=(
                    f"Human ({args.approved_by}) approved CAUTION skill"
                    if human_approved
                    else "Quarantine scan auto-allowed the skill"
                ),
                for_what=f"Install {display}",
                action=f"Installed {display} sha256={entry['sha256'][:12]}",
                verdict_status="DRAFT",
                verified_by="00-orchestrator",
                evidence=[f"lock: {args.lock}", f"scan: {result.recommendation}/{result.severity}"],
                model_tier=model["tier"],
                model_id=model["model_id"],
                reasoning_effort=model["effort"],
            )
            print(f"SKILL_INSTALL logged: {args.run_id}")
        if human_approved:
            return 0
    return {
        AUTO_ALLOW: 0,
        ESCALATE_HUMAN: 2,
        BLOCK_INCOMPLETE: 3,
        BLOCK_RETRY: 4,
        REJECT_AND_PURGE: 5,
    }.get(action, 1)


def register(sub: argparse._SubParsersAction) -> None:
    parser = sub.add_parser("quarantine", help="SkillSpector gate")
    parser.add_argument("quarantine_command", choices=["scan", "verify-lock"])
    parser.add_argument("path", nargs="?")
    parser.add_argument("--name", default="")
    parser.add_argument("--pack", default="local")
    parser.add_argument("--commit", default="local")
    parser.add_argument("--license", default="unknown")
    parser.add_argument("--lock", default="skills-lock.json")
    parser.add_argument("--skills-root")
    parser.add_argument("--run-id", help="write a SKILL_INSTALL event to this run")
    parser.add_argument("--runs-root")
    parser.add_argument(
        "--approved-by",
        default="auto:skillspector",
        help="lock approver: 'human:<id>' or 'auto:skillspector' (enforced by the lock schema)",
    )
    parser.add_argument(
        "--approval-token",
        default=None,
        help="HMAC approval token (exp.jti.hmac) required when --approved-by human:<id> approves a CAUTION skill",
    )
    parser.add_argument("--scanner", default="skillspector")
    parser.add_argument("--min-coverage", type=float, default=95.0)
    parser.add_argument("--no-llm", action="store_true")
    parser.set_defaults(func=cmd_quarantine)
