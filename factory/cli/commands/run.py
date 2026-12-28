"""`factory run` — execute work orders with a runtime executor."""
from __future__ import annotations

import argparse

from ...config import load_pipeline
from ...engine import init_run
from ...errors import FactoryError
from ...paths import run_dir as safe_run_dir
from ...state import load_state
from ..common import _build_executor, _print_json, _runs_root, add_executor_arguments


def cmd_run(args: argparse.Namespace) -> int:  # noqa: C901
    from ...observability import SpanRecorder
    from ...runtime.loop import run_loop

    if args.max_steps <= 0:
        raise FactoryError("--max-steps must be greater than 0")
    if getattr(args, "timeout", 1.0) is not None and args.timeout <= 0:
        raise FactoryError("--timeout must be greater than 0")
    if args.parallel_tasks < 0:
        raise FactoryError("--parallel-tasks must be 0 or greater")
    for flag, value in (
        ("--budget-tokens", args.budget_tokens),
        ("--budget-minutes", args.budget_minutes),
        ("--budget-usd", args.budget_usd),
    ):
        if value is not None and value <= 0:
            raise FactoryError(f"{flag} must be greater than 0")

    span_recorder = (
        SpanRecorder(args.spans_path) if getattr(args, "spans_path", None) else None
    )

    root = _runs_root(args)
    run_dir = safe_run_dir(args.run_id, root)
    if not run_dir.is_dir():
        if args.no_init:
            raise FactoryError(f"run {args.run_id!r} does not exist; run `factory init` first")
        overrides: dict[str, str] = {}
        if getattr(args, "src_dir", None):
            overrides["product_src"] = str(args.src_dir)
        if getattr(args, "tests_dir", None):
            overrides["product_tests"] = str(args.tests_dir)
        init_run(
            args.run_id,
            args.mode or "nano",
            root=root,
            idea=args.idea,
            autonomy_level=getattr(args, "autonomy_level", None) or "strict",
            artifact_paths=overrides or None,
        )
    else:
        # Creation-only flags on an existing run are silently dropped today;
        # reject them so the operator knows the run keeps its original mode
        # and product paths.
        conflicts = [
            flag
            for flag, value in (
                ("--mode", args.mode),
                ("--idea", args.idea),
                ("--src-dir", getattr(args, "src_dir", None)),
                ("--tests-dir", getattr(args, "tests_dir", None)),
                ("--autonomy-level", getattr(args, "autonomy_level", None)),
            )
            if value
        ]
        if conflicts:
            raise FactoryError(
                f"run {args.run_id!r} already exists; "
                f"{', '.join(conflicts)} only apply when creating a new run"
            )
    executor = _build_executor(args)
    if not args.json:
        print(f"RUN {args.run_id} executor={args.executor} max_steps={args.max_steps}")

    def progress(step: int, order: dict) -> None:
        if args.json:
            return
        print(
            f"[{step:02d}] {order['action']:<8} {str(order.get('stage') or '-'):<15} "
            f"{str(order.get('next_role') or '-'):<24} pending={len(order.get('pending_artifacts') or [])}"
        )

    budget = None
    if any(value is not None for value in (args.budget_tokens, args.budget_minutes, args.budget_usd)):
        state = load_state(run_dir)
        mode_budget = dict(load_pipeline()["modes"][state["mode"]].get("budget") or {})
        for key, value in (
            ("tokens", args.budget_tokens),
            ("minutes", args.budget_minutes),
            ("usd", args.budget_usd),
        ):
            if value is not None:
                mode_budget[key] = value
        budget = mode_budget
    executor_user = getattr(args, "executor_user", None)
    if executor_user:
        from ...runtime.isolation import executor_user_scope
        from ...runtime.sandbox import sandbox_env

        with executor_user_scope(executor_user, args.run_id, run_dir, sandbox_env()):
            result = run_loop(
                args.run_id,
                executor,
                max_steps=args.max_steps,
                root=root,
                budget=budget,
                parallel_tasks=args.parallel_tasks,
                progress=progress,
                span_recorder=span_recorder,
            )
    else:
        result = run_loop(
            args.run_id,
            executor,
            max_steps=args.max_steps,
            root=root,
            budget=budget,
            parallel_tasks=args.parallel_tasks,
            progress=progress,
            span_recorder=span_recorder,
        )
    if args.json:
        _print_json(
            {
                "run_id": result.run_id,
                "status": result.status,
                "code": result.code,
                "steps": result.steps,
                "stage": result.stage,
                "message": result.message,
                "usage": result.usage,
                "evidence": result.evidence_path,
            }
        )
        return result.code
    print()
    print(f"RESULT: {result.status} after {result.steps} step(s) (exit {result.code})")
    if result.code == 2:
        print(f"NEXT: {result.message}")
        print("A human gate is never closed by the runtime, with or without --yes.")
    elif result.message:
        print(f"DETAIL: {result.message}")
    if result.evidence_path:
        print(f"EVIDENCE: {result.evidence_path}")
    print(f"USAGE: {result.usage}")
    return result.code


def register(sub: argparse._SubParsersAction) -> None:
    parser = sub.add_parser("run", help="execute work orders with a runtime executor")
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--mode", choices=["nano", "standard", "enterprise", "brownfield"], help="mode for a new run (default: nano)")
    add_executor_arguments(parser)
    parser.add_argument("--max-steps", type=int, default=60)
    parser.add_argument(
        "--parallel-tasks",
        type=int,
        default=0,
        help="run up to N independent s4_build tasks in separate git worktrees (0 = sequential)",
    )
    parser.add_argument("--runs-root")
    parser.add_argument("--no-init", action="store_true", help="refuse to create a missing run")
    parser.add_argument("--idea", help="product idea written to runs/<id>/idea.md when the run is created")
    parser.add_argument(
        "--src-dir",
        help="run-relative path for product_src when creating a new run",
    )
    parser.add_argument(
        "--tests-dir",
        help="run-relative path for product_tests when creating a new run",
    )
    parser.add_argument(
        "--autonomy-level",
        default=None,
        choices=["strict", "balanced", "aggressive"],
        help="attempt-limit multiplier when creating a new run (default: strict)",
    )
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--budget-tokens", type=int, help="override the mode token budget for this run")
    parser.add_argument("--budget-minutes", type=float, help="override the mode minute budget")
    parser.add_argument("--budget-usd", type=float, help="override the mode usd budget")
    parser.set_defaults(func=cmd_run)
