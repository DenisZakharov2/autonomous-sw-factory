"""Plugin system (task 3.1): user plugins merge roles into the pipeline.

A plugin is a directory under the plugins root (`$FACTORY_PLUGINS_DIR` or
`~/.factory/plugins/`) containing `plugin.yaml` (validated against
`plugin.schema.json`) and the role cards it declares. Plugins are *data*:
role cards and pipeline fragments, never executable code loaded by the
engine — executable skills keep going through quarantine.

Merge happens in exactly one place, `load_pipeline`: plugin roles are added
to the declared modes (all modes by default; a `"*"` mode is expanded to the
builtin cards plus plugin roles), and `stages` assignments add the role to
the stage's role list — including per-mode `stage_roles` overrides when the
mode has one for that stage. Anything invalid (schema violation, card
missing or escaping the plugin directory, duplicate builtin role id,
unknown stage/mode) fails closed with `ConfigError`: a broken plugin must
never silently vanish or partially merge.

With no plugins directory the pipeline is byte-identical to the builtin
one. The fingerprint of the plugins tree is part of the `load_pipeline`
cache key, so edits take effect on the next process run without stale merges.
"""
from __future__ import annotations

import os
import stat
from pathlib import Path
from typing import Any

from .config import _read_yaml, validate_against_schema
from .errors import ConfigError, RunError
from .paths import ensure_within

PLUGINS_DIR_ENV = "FACTORY_PLUGINS_DIR"


def plugins_root() -> Path:
    override = os.environ.get(PLUGINS_DIR_ENV)
    if override:
        return Path(override).expanduser()
    return Path.home() / ".factory" / "plugins"


def plugins_fingerprint(root: Path | None = None) -> tuple[tuple[Any, ...], ...]:
    """Identity of every plugin file; cache-key material.

    Includes the root path and its symlink state, plus size, mtime, device
    and inode of every entry (symlinks included) so a swapped file or a
    re-pointed link changes the key.
    """
    base = root if root is not None else plugins_root()
    base_text = str(base)
    if base.is_symlink():
        return ((base_text, True),)
    if not base.is_dir():
        return ((base_text, False),)
    stamps: list[tuple[Any, ...]] = [(base_text, False)]
    for path in sorted(base.rglob("*")):
        rel = str(path.relative_to(base))
        try:
            info = path.lstat()
        except OSError:
            continue
        if stat.S_ISLNK(info.st_mode):
            stamps.append(
                (
                    rel,
                    True,
                    str(base),
                    info.st_size,
                    info.st_mtime_ns,
                    info.st_dev,
                    info.st_ino,
                )
            )
            continue
        if "__pycache__" in path.relative_to(base).parts:
            continue
        if stat.S_ISREG(info.st_mode):
            stamps.append(
                (
                    rel,
                    info.st_size,
                    info.st_mtime_ns,
                    info.st_dev,
                    info.st_ino,
                )
            )
    return tuple(stamps)


def discover_plugins(root: Path | None = None) -> list[dict[str, Any]]:  # noqa: C901
    """Validate every plugin under the root; fail closed on the first bad one."""
    env_set = bool(os.environ.get(PLUGINS_DIR_ENV, "").strip())
    if root is None:
        base = plugins_root()
        explicit = env_set
    else:
        base = root
        explicit = True
    if base.is_symlink():
        raise ConfigError(f"plugins root must not be a symlink: {base}")
    if explicit:
        if not base.exists():
            raise ConfigError(f"plugins root not found: {base}")
        if not base.is_dir():
            raise ConfigError(f"plugins root is not a directory: {base}")
    if not base.is_dir():
        return []
    plugins: list[dict[str, Any]] = []
    seen_names: set[str] = set()
    for entry in sorted(base.iterdir()):
        if entry.is_symlink():
            raise ConfigError(f"plugin entry must not be a symlink: {entry}")
        if not entry.is_dir():
            continue
        manifest = entry / "plugin.yaml"
        if manifest.is_symlink():
            raise ConfigError(f"plugin {entry.name}: plugin.yaml must not be a symlink")
        if manifest.exists() and not manifest.is_file():
            raise ConfigError(f"plugin {entry.name}: plugin.yaml must be a regular file")
        if not manifest.is_file():
            continue
        data = _read_yaml(manifest)
        if not isinstance(data, dict):
            raise ConfigError(f"plugin {entry.name}: plugin.yaml must be a mapping")
        if data.get("modes") == [] and data.get("stages"):
            raise ConfigError(
                f"plugin {entry.name}: modes must not be empty when stages are assigned"
            )
        validate_against_schema(data, "plugin.schema.json", f"plugin {entry.name}")
        if data["name"] in seen_names:
            raise ConfigError(f"duplicate plugin name: {data['name']!r}")
        seen_names.add(data["name"])
        roles: list[dict[str, Any]] = []
        for role in data["roles"]:
            raw_card = str(role["card"])
            card_rel = Path(raw_card)
            if card_rel.is_absolute() or ".." in card_rel.parts:
                raise ConfigError(
                    f"plugin {data['name']}: card {raw_card!r} escapes the plugin directory"
                )
            card_raw = entry
            for part in card_rel.parts:
                card_raw = card_raw / part
                if card_raw.is_symlink():
                    raise ConfigError(
                        f"plugin {data['name']}: card {raw_card!r} must not be a symlink"
                    )
            card = card_raw.resolve()
            if entry.resolve() not in card.parents:
                raise ConfigError(
                    f"plugin {data['name']}: card {role['card']!r} escapes the plugin directory"
                )
            if not card.is_file():
                raise ConfigError(
                    f"plugin {data['name']}: role card not found: {role['card']}"
                )
            roles.append({"id": role["id"], "card": card})
        plugins.append(
            {
                "name": data["name"],
                "version": data.get("version"),
                "dir": entry,
                "roles": roles,
                "stages": data.get("stages") or {},
                "modes": data.get("modes"),
            }
        )
    return plugins


def _builtin_role_ids(pipeline: dict[str, Any]) -> set[str]:
    declared: set[str] = set()
    for cfg in pipeline["modes"].values():
        for role in cfg.get("roles") or []:
            if role != "*":
                declared.add(str(role))
        for selected in (cfg.get("stage_roles") or {}).values():
            declared.update(str(role) for role in selected)
    for stage in pipeline["stages"]:
        declared.update(str(role) for role in stage.get("roles") or [])
    return declared


def _declared_plugin_roles(
    plugins: list[dict[str, Any]], builtin: set[str]
) -> dict[str, str]:
    """Role id -> owning plugin name; builtin and cross-plugin duplicates fail."""
    declared: dict[str, str] = {}
    for plugin in plugins:
        for role in plugin["roles"]:
            role_id = role["id"]
            if role_id in builtin:
                raise ConfigError(
                    f"plugin {plugin['name']}: role {role_id} already exists in the builtin pipeline"
                )
            if role_id in declared:
                raise ConfigError(
                    f"plugin {plugin['name']}: role {role_id} also declared by plugin {declared[role_id]}"
                )
            declared[role_id] = plugin["name"]
    return declared


def _validate_plugin_refs(
    pipeline: dict[str, Any],
    plugins: list[dict[str, Any]],
    builtin: set[str],
    plugin_roles: dict[str, str],
) -> None:
    stage_ids = {stage["id"] for stage in pipeline["stages"]}
    for plugin in plugins:
        own_roles = {role["id"] for role in plugin["roles"]}
        for mode in plugin["modes"] or []:
            if mode not in pipeline["modes"]:
                raise ConfigError(f"plugin {plugin['name']}: unknown mode {mode!r}")
        _validate_stage_assignments(plugin, stage_ids, own_roles, builtin, plugin_roles)
        _validate_assignment_availability(pipeline, plugin, builtin, own_roles)


def _validate_stage_assignments(
    plugin: dict[str, Any],
    stage_ids: set[str],
    own_roles: set[str],
    builtin: set[str],
    plugin_roles: dict[str, str],
) -> None:
    for stage_id, role_ids in (plugin["stages"] or {}).items():
        if stage_id not in stage_ids:
            raise ConfigError(f"plugin {plugin['name']}: unknown stage {stage_id!r}")
        for role_id in role_ids:
            if role_id in own_roles or role_id in builtin:
                continue
            if role_id in plugin_roles:
                raise ConfigError(
                    f"plugin {plugin['name']}: stage {stage_id} assigns role {role_id} "
                    f"declared by plugin {plugin_roles[role_id]}; a plugin may only "
                    "assign its own roles (or builtin ones)"
                )
            raise ConfigError(
                f"plugin {plugin['name']}: stage {stage_id} references undeclared role {role_id}"
            )


def _validate_assignment_availability(
    pipeline: dict[str, Any],
    plugin: dict[str, Any],
    builtin: set[str],
    own_roles: set[str],
) -> None:
    modes = plugin["modes"] if plugin["modes"] is not None else list(pipeline["modes"])
    for mode in modes:
        cfg = pipeline["modes"][mode]
        available = builtin if (cfg.get("roles") or []) == ["*"] else {str(r) for r in cfg.get("roles") or []}
        available |= own_roles
        for stage_id, role_ids in (plugin["stages"] or {}).items():
            for role_id in role_ids:
                if role_id not in available:
                    raise ConfigError(
                        f"plugin {plugin['name']}: role {role_id} is not available in mode "
                        f"{mode!r} (stage {stage_id} assignment)"
                    )


def _merge_mode(
    cfg: dict[str, Any],
    plugin: dict[str, Any],
    new_role_ids: list[str],
    stages_by_id: dict[str, dict[str, Any]],
) -> None:
    roles = cfg.get("roles") or []
    if roles == ["*"]:
        from .config import PACKAGE_ROOT

        expanded = sorted(path.stem for path in (PACKAGE_ROOT / "roles").glob("*.md"))
        for role_id in new_role_ids:
            if role_id not in expanded:
                expanded.append(role_id)
        cfg["roles"] = expanded
    else:
        for role_id in new_role_ids:
            if role_id not in roles:
                roles.append(role_id)
        cfg["roles"] = roles
    if not plugin["stages"]:
        return
    overrides = cfg.get("stage_roles")
    if not isinstance(overrides, dict):
        overrides = {}
        cfg["stage_roles"] = overrides
    allowed = set(str(role) for role in cfg["roles"])
    for stage_id, role_ids in (plugin["stages"] or {}).items():
        if stage_id not in overrides:
            overrides[stage_id] = [
                role
                for role in stages_by_id[stage_id].get("roles") or []
                if role in allowed
            ]
        for role_id in role_ids:
            if role_id not in overrides[stage_id]:
                overrides[stage_id].append(role_id)


def _merge_plugin(pipeline: dict[str, Any], plugin: dict[str, Any]) -> None:
    modes = plugin["modes"] if plugin["modes"] is not None else list(pipeline["modes"])
    new_role_ids = [role["id"] for role in plugin["roles"]]
    stages_by_id = {stage["id"]: stage for stage in pipeline["stages"]}
    for mode in modes:
        _merge_mode(pipeline["modes"][mode], plugin, new_role_ids, stages_by_id)


def plugin_role_cards(root: Path | None = None) -> dict[str, Path]:
    """Map plugin role_id -> card Path for all valid discovered plugins."""
    cards: dict[str, Path] = {}
    for plugin in discover_plugins(root):
        for role in plugin["roles"]:
            cards[str(role["id"])] = Path(role["card"])
    return cards


def resolve_role_card(role_id: str, *, root: Path | None = None) -> Path | None:
    """Resolve a role card path across builtin roles and installed plugins."""
    from .config import PACKAGE_ROOT

    if not role_id or "/" in role_id or "\\" in role_id or ".." in role_id:
        return None
    roles_dir = (PACKAGE_ROOT / "roles").resolve()
    builtin = PACKAGE_ROOT / "roles" / f"{role_id}.md"
    try:
        ensure_within(builtin, roles_dir)
    except RunError:
        return None
    if builtin.is_file():
        return builtin
    # A broken plugin is a configuration error, not "role not found": letting
    # ConfigError through keeps a malformed plugin from silently vanishing.
    return plugin_role_cards(root).get(role_id)


def apply_plugins(pipeline: dict[str, Any], root: Path | None = None) -> dict[str, Any]:
    """Merge every discovered plugin into the pipeline dict (in place)."""
    plugins = discover_plugins(root)
    if not plugins:
        return pipeline
    builtin = _builtin_role_ids(pipeline)
    plugin_roles = _declared_plugin_roles(plugins, builtin)
    _validate_plugin_refs(pipeline, plugins, builtin, plugin_roles)
    from .verify.roles import parse_role, validate_role_card

    for plugin in plugins:
        for role in plugin["roles"]:
            card = Path(role["card"])
            card_errors = validate_role_card(card, pipeline)
            if card_errors:
                raise ConfigError(
                    f"plugin {plugin['name']}: invalid role card: " + "; ".join(card_errors)
                )
            frontmatter, _body = parse_role(card)
            if str(frontmatter.get("role_id")) != str(role["id"]):
                raise ConfigError(
                    f"plugin {plugin['name']}: role {role['id']} card declares "
                    f"role_id {frontmatter.get('role_id')!r}"
                )
    for plugin in plugins:
        _merge_plugin(pipeline, plugin)
    return pipeline
