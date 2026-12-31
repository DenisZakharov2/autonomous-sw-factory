"""Schema validation and parity checks (extracted from factory/verify.py)."""
from __future__ import annotations

from typing import Any

import jsonschema

from ..config import SCHEMA_DIR, check_schema_cached, load_json
from ..errors import ConfigError

PARITY_KEYS = ("type", "additionalProperties", "required", "properties")


def schema_parity_errors(
    state_schema: dict[str, Any], name: str, other: dict[str, Any], key: str
) -> list[str]:
    """A standalone schema must describe exactly the record the state stores."""
    expected = (state_schema.get("$defs") or {}).get(key)
    if expected is None:
        return [f"state.schema.json is missing $defs.{key}"]
    if {field: expected.get(field) for field in PARITY_KEYS} != {
        field: other.get(field) for field in PARITY_KEYS
    }:
        return [f"{name} has drifted from state.schema.json $defs.{key}"]
    return []


def validate_schemas() -> list[str]:
    errors: list[str] = []
    for path in sorted((SCHEMA_DIR).glob("*.json")):
        try:
            schema = load_json(path)
            check_schema_cached(jsonschema.Draft202012Validator, schema)
        except (ConfigError, jsonschema.SchemaError) as exc:
            errors.append(f"{path.name}: invalid JSON Schema: {exc}")
    try:
        state_schema = load_json(SCHEMA_DIR / "state.schema.json")
        for name, key in (("task.schema.json", "task"), ("gate.schema.json", "gate")):
            errors.extend(
                schema_parity_errors(state_schema, name, load_json(SCHEMA_DIR / name), key)
            )
        skill_rc = (
            SCHEMA_DIR.parents[1]
            / "skills"
            / "verified"
            / "reliability-autonomy"
            / "schemas"
            / "reliability-check.schema.json"
        )
        if skill_rc.is_file():
            factory_rc = load_json(SCHEMA_DIR / "reliability-check.schema.json")
            if load_json(skill_rc) != factory_rc:
                errors.append(
                    "skills/verified/reliability-autonomy/schemas/reliability-check.schema.json "
                    "has drifted from factory/schemas/reliability-check.schema.json"
                )
    except ConfigError as exc:
        errors.append(str(exc))
    return errors
