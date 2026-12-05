"""Public API for verification. Re-exports from submodules."""
from __future__ import annotations

import shutil

from ..artifacts import validate_templates
from ..config import PACKAGE_ROOT
from .artifacts import artifact_integrity_errors, rerecord_summary
from .core import (
    ROLE_CARD_LIMIT,
    TEMPLATE_LIMIT,
    _has_passwordless_sudo,
    _transient_units_allowed,
)
from .roles import parse_role, validate_role_card, validate_roles
from .schemas import schema_parity_errors, validate_schemas
from .state import check_state_consistency

__all__ = [
    "validate_roles",
    "validate_role_card",
    "validate_schemas",
    "schema_parity_errors",
    "validate_templates",
    "check_state_consistency",
    "artifact_integrity_errors",
    "rerecord_summary",
    "parse_role",
    "PACKAGE_ROOT",
    "ROLE_CARD_LIMIT",
    "TEMPLATE_LIMIT",
    "_transient_units_allowed",
    "_has_passwordless_sudo",
    "shutil",
    "verify_run",
    "verification_policy_errors",
    "doctor_report",
]


def __getattr__(name: str):
    if name in ("verify_run", "verification_policy_errors", "doctor_report"):
        from .core import doctor_report, verification_policy_errors, verify_run

        if name == "verify_run":
            return verify_run
        if name == "verification_policy_errors":
            return verification_policy_errors
        return doctor_report
    # Делегирование остальных атрибутов модуля (shutil, subprocess и т.д.) в core
    try:
        from . import core as _core

        if hasattr(_core, name):
            return getattr(_core, name)
    except ImportError:
        pass
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
