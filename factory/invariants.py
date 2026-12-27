"""Doctor invariants INV-01..09 and the docs ↔ code consistency checks.

The deep validators (`validate_pipeline`, `validate_roles`, `validate_templates`)
answer "is this file well-formed?".  The invariants answer a different
question: "does the package still have the shape the documentation promises?".

Each finding carries its invariant id, so `factory doctor` and its `--strict`
mode can name the contract that broke instead of printing a bare sentence.
Counts (INV-01..04) are warnings: a missing card or template is already an
error through INV-05/INV-06, and a warning keeps a deliberate change visible
without turning every renumbering into a failure.  `--strict` promotes them.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import __version__
from .config import PACKAGE_ROOT, ConfigError, load_artifacts, load_pipeline

EXPECTED_STAGES = 13
EXPECTED_ROLES = 22
EXPECTED_SCHEMAS = 19
EXPECTED_TEMPLATES = 39

ERROR = "error"
WARNING = "warning"


@dataclass(frozen=True)
class Finding:
    """One invariant result: which contract, how bad, what happened."""

    id: str
    severity: str
    message: str

    def as_dict(self) -> dict[str, str]:
        return {"id": self.id, "severity": self.severity, "message": self.message}


def _card_ids(package_root: Path) -> set[str]:
    return {path.stem for path in (package_root / "roles").glob("*.md")}


def _declared_roles(pipeline: dict[str, Any]) -> dict[str, str]:
    """Roles the pipeline names, mapped to where they were declared first.

    `modes[*].roles` may be `["*"]`; it then means "every card on disk", which
    can never be missing, so it is skipped.
    """
    declared: dict[str, str] = {}
    for mode, cfg in pipeline["modes"].items():
        roles = cfg.get("roles") or []
        if roles != ["*"]:
            for role in roles:
                declared.setdefault(str(role), f"mode {mode}")
        for stage_id, selected in (cfg.get("stage_roles") or {}).items():
            for role in selected:
                declared.setdefault(str(role), f"mode {mode} stage {stage_id}")
    return declared


def check_invariants(  # noqa: C901
    package_root: Path | None = None,
    pipeline: dict[str, Any] | None = None,
    registry: dict[str, Any] | None = None,
) -> list[Finding]:
    """INV-01..09: the package shape the documentation promises."""
    root = Path(package_root) if package_root is not None else PACKAGE_ROOT
    pipeline = pipeline if pipeline is not None else load_pipeline()
    registry = registry if registry is not None else load_artifacts()
    findings: list[Finding] = []

    stages = len(pipeline["stages"])
    if stages != EXPECTED_STAGES:
        findings.append(
            Finding(
                "INV-01",
                WARNING,
                f"pipeline declares {stages} stages, the documented contract is {EXPECTED_STAGES}",
            )
        )

    cards = _card_ids(root)
    if len(cards) != EXPECTED_ROLES:
        findings.append(
            Finding(
                "INV-02",
                WARNING,
                f"found {len(cards)} role cards, the documented roster is {EXPECTED_ROLES}",
            )
        )

    schemas = len(list((root / "schemas").glob("*.json")))
    if schemas != EXPECTED_SCHEMAS:
        findings.append(
            Finding(
                "INV-03",
                WARNING,
                f"found {schemas} schemas, the documented contract is {EXPECTED_SCHEMAS}",
            )
        )

    templates = len(list((root / "templates").rglob("*.tmpl")))
    if templates != EXPECTED_TEMPLATES:
        findings.append(
            Finding(
                "INV-04",
                WARNING,
                f"found {templates} templates, the documented contract is {EXPECTED_TEMPLATES}",
            )
        )

    plugin_roles: set[str] = set()
    try:
        from .plugins import discover_plugins

        plugin_roles = {
            role["id"] for plugin in discover_plugins() for role in plugin["roles"]
        }
    except (ImportError, ConfigError):
        # A broken plugin already fails `load_pipeline` above; when a caller
        # passes a pipeline explicitly, a plugin that cannot be imported simply
        # contributes no roles (ENG-16).
        plugin_roles = set()

    for role, where in sorted(_declared_roles(pipeline).items()):
        if role not in cards and role not in plugin_roles:
            findings.append(
                Finding(
                    "INV-05",
                    ERROR,
                    f"role {role} is declared in {where} but its card "
                    f"factory/roles/{role}.md is missing",
                )
            )

    for artifact_id, spec in sorted(registry["artifacts"].items()):
        template = spec.get("template")
        if template and not (root / str(template)).is_file():
            findings.append(
                Finding(
                    "INV-06",
                    ERROR,
                    f"artifact {artifact_id} points at template {template}, which does not exist",
                )
            )
        schema = spec.get("schema")
        if schema and not (root / str(schema)).is_file():
            findings.append(
                Finding(
                    "INV-06",
                    ERROR,
                    f"artifact {artifact_id} points at schema {schema}, which does not exist",
                )
            )

    version_file = root.parent / "VERSION"
    if version_file.is_file():
        recorded = version_file.read_text(encoding="utf-8").strip()
        if recorded != __version__:
            findings.append(
                Finding(
                    "INV-07",
                    ERROR,
                    f"VERSION says {recorded!r} but factory.__version__ is {__version__!r}",
                )
            )

    for path in sorted((root / "roles").glob("*.md")):
        if not _active_stages(path):
            findings.append(
                Finding(
                    "INV-08",
                    WARNING,
                    f"role card {path.name} declares no active_stages; "
                    "it can never be scheduled",
                )
            )

    # INV-09 (pipeline pinning, task 3.2): `factory.lock` is an operator
    # artifact — absent means "not pinned", never a finding; present but
    # drifted is a warning (`factory doctor --strict-lock` promotes it),
    # present but unreadable/invalid is an error.
    from .pinning import check_lock

    lock_status = check_lock(root)
    if lock_status["status"] == "invalid":
        findings.append(
            Finding(
                "INV-09",
                ERROR,
                f"{lock_status['problems'][0]}; regenerate with `factory lock generate`",
            )
        )
    elif lock_status["status"] == "mismatch":
        problems = lock_status["problems"]
        shown = "; ".join(problems[:5])
        if len(problems) > 5:
            shown += f"; ... (+{len(problems) - 5} more)"
        findings.append(
            Finding(
                "INV-09",
                WARNING,
                f"factory.lock does not match the pipeline files on disk "
                f"({len(problems)} problem(s): {shown}); regenerate with "
                "`factory lock generate` if the change is intentional",
            )
        )

    return findings


def _active_stages(path: Path) -> list[str] | None:
    """`active_stages` from a card's frontmatter, or None when it is unusable."""
    try:
        from .verify import parse_role

        frontmatter, _body = parse_role(path)
    except Exception:  # noqa: BLE001 - a broken card is reported by validate_role_card
        return None
    active = frontmatter.get("active_stages")
    if not isinstance(active, list) or not active:
        return None
    return [str(stage) for stage in active]


ROSTER_ROW_RE = re.compile(r"^\|\s*`([0-9]{2}-[a-z0-9-]+)`\s*\|", re.MULTILINE)


def docs_consistency_errors(
    package_root: Path | None = None,
    repo_root: Path | None = None,
) -> list[Finding]:
    """ROSTER.md and the role cards must name the same roster.

    The roster is the human-readable half of the contract; the cards are the
    machine-readable half.  A role added to one and not the other is drift,
    and drift is what `--strict` is for.
    """
    root = Path(package_root) if package_root is not None else PACKAGE_ROOT
    repo = Path(repo_root) if repo_root is not None else root.parent
    roster = repo / "ROSTER.md"
    if not roster.is_file():
        return []
    documented = set(ROSTER_ROW_RE.findall(roster.read_text(encoding="utf-8")))
    on_disk = _card_ids(root)
    findings: list[Finding] = []
    for role in sorted(documented - on_disk):
        findings.append(
            Finding(
                "DOC-01",
                ERROR,
                f"ROSTER.md lists {role}, but factory/roles/{role}.md does not exist",
            )
        )
    for role in sorted(on_disk - documented):
        findings.append(
            Finding(
                "DOC-02",
                WARNING,
                f"factory/roles/{role}.md exists, but ROSTER.md does not list it",
            )
        )
    return findings
