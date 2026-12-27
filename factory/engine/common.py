"""Constants and small lookups shared by the engine package."""
from __future__ import annotations

from typing import Any

from ..config import is_human_approver, resolve_model
from ..verify import parse_role

VERIFIER = "02-independent-verifier"
VERIFICATION_IDS = {"verification", "task_verification"}


def open_gate_slots(
    approvers: list[str], approvals: list[dict[str, Any]]
) -> list[str]:
    """Declared approver slots that no recorded approval has consumed yet.

    A `"human"` slot is a wildcard: any `human:*` signature consumes it.  A
    named `human:<id>` slot is literal and only that identity consumes it.
    """
    slots = [str(a) for a in approvers]
    for item in approvals:
        name = str(item.get("approver") or "")
        if name in slots:
            slots.remove(name)
        elif is_human_approver(name) and "human" in slots:
            slots.remove("human")
    return slots


def verification_policy(state: dict[str, Any]) -> str | None:
    """`role` for runs whose gates execute the verifier; `None` for history."""
    return str(state.get("verification_policy") or "") or None


def _model_for(role: str, fallback: str = "tier-2-balanced") -> dict[str, str]:
    """Resolve the model tier declared by the role card (builtin or plugin)."""
    from ..plugins import resolve_role_card

    path = resolve_role_card(role)
    if path is not None and path.exists():
        try:
            frontmatter, _ = parse_role(path)
            tier = str(frontmatter.get("default_model_tier", fallback))
            effort = str(frontmatter.get("reasoning_effort", "medium"))
            model = dict(resolve_model(tier))
            model["effort"] = effort
            return model
        except Exception:  # noqa: S110
            pass
    return resolve_model(fallback)

