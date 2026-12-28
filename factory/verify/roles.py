"""Role card validation (extracted from factory/verify.py)."""
from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any

import yaml

from ..config import PACKAGE_ROOT, load_models, load_pipeline
from ..errors import ConfigError
from ..pipeline import effective_roles

ROLE_SECTIONS = [
    "## 1. Назначение",
    "## 2. Входы",
    "## 3. Процедура",
    "## 4. Выходы",
    "## 5. Критерии готовности",
    "## 6. Право вето",
    "## 7. Запреты",
    "## 8. Эскалация",
]
FRONTMATTER_KEYS = {"role_id", "title", "default_model_tier", "reasoning_effort", "active_stages", "write_scopes", "veto_type", "veto_scope", "blackbox_logging"}
SCOPES = {"code", "own_artifacts", "factory_state"}
EFFORTS = {"low", "medium", "high", "max"}
VETO_TYPES = {"blocking", "advisory"}
MIN_SECTION_WORDS = 3


def parse_role(path: Path) -> tuple[dict[str, Any], str]:
    text = path.read_text(encoding="utf-8").replace("\r\n", "\n")
    if not text.startswith("---\n"):
        raise ConfigError(f"{path}: missing YAML frontmatter")
    # Закрывающий разделитель ищем построчно: вхождение `---` внутри тела
    # frontmatter не должно ломать разбор (ENG-14).
    tail = text[4:]
    match = re.search(r"^---\s*$", tail, re.MULTILINE)
    if match is None:
        raise ConfigError(f"{path}: frontmatter must be delimited by ---")
    try:
        frontmatter = yaml.safe_load(tail[: match.start()]) or {}
    except yaml.YAMLError as exc:
        raise ConfigError(f"{path}: invalid frontmatter YAML: {exc}") from exc
    if not isinstance(frontmatter, dict):
        raise ConfigError(f"{path}: frontmatter must be a mapping")
    return frontmatter, tail[match.end() :]


def validate_role_card(path: Path, pipeline: dict[str, Any] | None = None, models: dict[str, Any] | None = None) -> list[str]:  # noqa: C901
    errors: list[str] = []
    pipeline = pipeline or load_pipeline()
    models = models or load_models()
    stages = {stage["id"] for stage in pipeline["stages"]}
    tiers = set(models["tiers"])
    try:
        fm, body = parse_role(path)
    except (ConfigError, OSError, UnicodeDecodeError) as exc:
        return [str(exc)]
    from ..artifacts import _visible_text

    visible_body = _visible_text(body)
    missing = FRONTMATTER_KEYS - set(fm)
    if missing:
        errors.append(f"{path.name}: missing frontmatter keys {sorted(missing)}")
    if fm.get("role_id") != path.stem:
        errors.append(f"{path.name}: role_id {fm.get('role_id')!r} does not match filename")
    if fm.get("default_model_tier") not in tiers:
        errors.append(f"{path.name}: unknown tier {fm.get('default_model_tier')!r}")
    if fm.get("reasoning_effort") not in EFFORTS:
        errors.append(f"{path.name}: invalid reasoning_effort {fm.get('reasoning_effort')!r}")
    scopes = fm.get("write_scopes")
    if not isinstance(scopes, list) or not scopes:
        errors.append(f"{path.name}: write_scopes must be a non-empty list")
    else:
        unknown = sorted(set(scopes) - SCOPES)
        if unknown:
            errors.append(f"{path.name}: unknown write_scopes {unknown}")
    if fm.get("veto_type") not in VETO_TYPES:
        errors.append(f"{path.name}: veto_type must be blocking or advisory")
    if fm.get("blackbox_logging") != "required":
        errors.append(f"{path.name}: blackbox_logging must be 'required'")
    active = fm.get("active_stages")
    if not isinstance(active, list):
        errors.append(f"{path.name}: active_stages must be a list")
    else:
        unknown_stages = sorted(set(active) - stages)
        if unknown_stages:
            errors.append(f"{path.name}: unknown active_stages {unknown_stages}")
    headings = [line for line in visible_body.splitlines() if line.startswith("## ")]
    actual = headings[: len(ROLE_SECTIONS)]
    if len(actual) != len(ROLE_SECTIONS) or any(
        not heading.startswith(expected) for heading, expected in zip(actual, ROLE_SECTIONS, strict=False)
    ):
        errors.append(f"{path.name}: the eight required sections are missing or out of order")
    for section in ROLE_SECTIONS:
        start = visible_body.find(section)
        if start < 0:
            continue
        end = visible_body.find("\n## ", start + len(section))
        chunk = visible_body[start : end if end >= 0 else len(visible_body)]
        words = len([w for w in chunk.replace("`", " ").split() if any(ch.isalpha() for ch in w)])
        if words < MIN_SECTION_WORDS:
            errors.append(f"{path.name}: section {section!r} is too short ({words} words)")
    if "can_edit_project_files" in body or "can_edit_project_files" in fm:
        errors.append(f"{path.name}: deprecated can_edit_project_files is forbidden")
    return errors


def validate_roles() -> list[str]:  # noqa: C901
    pipeline = load_pipeline()
    models = load_models()
    errors: list[str] = []
    try:
        from ..plugins import plugin_role_cards

        extra_cards = list(plugin_role_cards().values())
    except ConfigError as exc:
        errors.append(str(exc))
        extra_cards = []
    paths = sorted(set((PACKAGE_ROOT / "roles").glob("*.md")) | set(extra_cards))
    hashes: dict[str, str] = {}
    cards: dict[str, set[str]] = {}
    for path in paths:
        errors.extend(validate_role_card(path, pipeline, models))
        try:
            frontmatter, body = parse_role(path)
        except (ConfigError, OSError, UnicodeDecodeError):
            continue
        cards[str(frontmatter.get("role_id"))] = set(frontmatter.get("active_stages", []))
        digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
        if digest in hashes:
            errors.append(f"{path.name}: body duplicates {hashes[digest]}")
        hashes[digest] = path.name
    # Bidirectional sync: pipeline and role cards must agree, per mode.
    used: dict[str, set[str]] = {stage["id"]: set() for stage in pipeline["stages"]}
    for mode in pipeline["modes"]:
        for stage in pipeline["stages"]:
            try:
                stage_roles = effective_roles(pipeline, mode, stage)
            except ConfigError as exc:
                errors.append(str(exc))
                continue
            for role in stage_roles:
                used[stage["id"]].add(role)
                active = cards.get(role)
                if active is not None and stage["id"] not in active:
                    errors.append(
                        f"{role}: assigned to {stage['id']} in mode {mode} "
                        "but missing from active_stages"
                    )
    for role, active in cards.items():
        if role == "00-orchestrator":
            continue
        for stage_id in sorted(active):
            if role not in used.get(stage_id, set()):
                errors.append(
                    f"{role}: declares {stage_id} in active_stages but no mode uses the role there"
                )
    return errors
