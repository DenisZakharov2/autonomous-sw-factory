"""The run lifecycle: init, next, submit, gates, tasks, status and escalation."""
from __future__ import annotations

from .common import VERIFICATION_IDS, VERIFIER, _model_for, verification_policy  # noqa: F401
from .core import (  # noqa: F401
    _collect_paths,
    _declared_artifact_base,
    _import_plan_state,
    _invalidate_review_gate,
    _prepare_plan,
    _reopen_stage_tasks,
    _require_current,
    _require_stage_status,
    _reset_rework_chain,
    _root_paths,
    _stage_entries,
    _validate_plan_graph,
    _validate_plan_merge,
)
from .gates import (
    APPROVAL_ACTIONS,
    DEFAULT_APPROVAL_TTL_S,
    MAX_APPROVAL_TTL_S,
    MIN_APPROVAL_KEY_BYTES,
    accept_risk,
    approval_key_bytes,
    gate_approve,
    gate_reject,
    make_approval_token,
    stage_reset,
    task_reset,
    veto,
)
from .lifecycle import _archive_existing, init_run  # noqa: F401
from .next import (  # noqa: F401
    _blocked_reason,
    _blocked_work_order,
    _next_action,
    next_action,
)
from .status import model_for, status_summary  # noqa: F401
from .submit import artifact_rerecord, submit_work  # noqa: F401
from .tasks import (  # noqa: F401
    import_plan,
    task_accept,
    task_claim,
    task_reject,
    task_submit,
)
from .verification import (  # noqa: F401
    _declared_tests,
    _feedback,
    _judged_entries,
    _latest_judgement,
    _record_verification_locked,
    _relative,
    _report_is_current,
    _verdict_is_fresh,
    _write_verification,
    stage_declares_verification,
    verification_report,
)
from .verification import (
    _task_deliverable_errors as _task_deliverable_errors,
)
from .verification import (
    record_verification as record_verification,
)
from .verification import (
    verification_is_stale as verification_is_stale,
)
from .work_order import (  # noqa: F401
    _check_stage_artifact_owners,
    _next_role,
    _pending_artifacts,
    _stage_work_order,
    _task_entries,
    _task_work_order,
)

__all__ = [
    # Run lifecycle
    "init_run",
    "next_action",
    "submit_work",
    "artifact_rerecord",
    "import_plan",
    "task_claim",
    "task_submit",
    "task_accept",
    "task_reject",
    "status_summary",
    "model_for",
    # Gates
    "APPROVAL_ACTIONS",
    "DEFAULT_APPROVAL_TTL_S",
    "MAX_APPROVAL_TTL_S",
    "MIN_APPROVAL_KEY_BYTES",
    "accept_risk",
    "approval_key_bytes",
    "gate_approve",
    "gate_reject",
    "make_approval_token",
    "stage_reset",
    "task_reset",
    "veto",
    # Shared constants and helpers
    "VERIFIER",
    "VERIFICATION_IDS",
    "_model_for",
    "verification_policy",
    "_import_plan_state",
    "_invalidate_review_gate",
    "_prepare_plan",
    "_reopen_stage_tasks",
    "_require_current",
    "_require_stage_status",
    "_reset_rework_chain",
    "_stage_entries",
    "_validate_plan_graph",
    "_validate_plan_merge",
    # Verification
    "_declared_tests",
    "_feedback",
    "_judged_entries",
    "_latest_judgement",
    "_record_verification_locked",
    "_relative",
    "_report_is_current",
    "_task_deliverable_errors",
    "_verdict_is_fresh",
    "_write_verification",
    "record_verification",
    "stage_declares_verification",
    "verification_is_stale",
    "verification_report",
]
