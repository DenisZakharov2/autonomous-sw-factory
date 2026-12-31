"""Configuration loading and validation."""
from __future__ import annotations

import copy
import json
import os
import re
import threading
from collections import OrderedDict
from pathlib import Path
from typing import Any

import yaml
from jsonschema import exceptions as jsonschema_exceptions
from jsonschema.validators import validator_for

from .errors import ConfigError
from .paths import _read_utf8

PACKAGE_ROOT = Path(__file__).resolve().parent
SCHEMA_DIR = PACKAGE_ROOT / "schemas"

# Which operator environment variable holds the key for round two's
# credential proxy.  A host outside this map is still allowed, but the budget
# must say where its key lives (credential_proxy.keys); guessing an env name
# from a hostname ends in a 401 with no clue.
CREDENTIAL_PROXY_DEFAULT_KEYS = {
    "api.openai.com": "OPENAI_API_KEY",
    "api.anthropic.com": "ANTHROPIC_API_KEY",
    "api.mistral.ai": "MISTRAL_API_KEY",
    "generativelanguage.googleapis.com": "GEMINI_API_KEY",
}
CREDENTIAL_HOST_RE = re.compile(
    r"^(?!-)[a-z0-9-]{1,63}(?<!-)(\.(?!-)[a-z0-9-]{1,63}(?<!-))+$"
)
CREDENTIAL_ENV_RE = re.compile(r"^[A-Z_][A-Z0-9_]*$")
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

# `jsonschema.validate` re-validates the schema itself on every call, which
# costs ~60 ms per validation.  A gate runs dozens of validations against the
# same handful of package schemas, so the result is cached by content.  Only
# successful checks are cached; a broken schema still raises every time.
_CHECKED_SCHEMAS: OrderedDict[str, bool] = OrderedDict()
_CHECKED_SCHEMAS_LIMIT = 128
# All module-level caches are mutated from worker threads (worktree runs) and
# OrderedDict is not thread-safe: every read/popitem pair runs under one lock.
_CACHE_LOCK = threading.RLock()


def check_schema_cached(cls: Any, schema: dict[str, Any]) -> None:
    key = json.dumps(schema, sort_keys=True, ensure_ascii=False, default=str)
    with _CACHE_LOCK:
        if key in _CHECKED_SCHEMAS:
            return
    cls.check_schema(schema)
    with _CACHE_LOCK:
        _CHECKED_SCHEMAS[key] = True
        while len(_CHECKED_SCHEMAS) > _CHECKED_SCHEMAS_LIMIT:
            _CHECKED_SCHEMAS.popitem(last=False)


def project_root() -> Path:
    """Root for repository-level files such as skills-lock.json."""
    env = os.environ.get("FACTORY_ROOT")
    if env:
        return Path(env).expanduser().resolve()
    candidate = PACKAGE_ROOT.parent
    if (candidate / "pyproject.toml").exists():
        return candidate
    # Папка репозитория определяется расположением пакета factory, а не текущей
    # директорией: иначе тест, сменивший CWD через monkeypatch.chdir, подсунет
    # doctor'у чужой tmp_path с левым VERSION/LICENSE.
    return candidate


# Identity is (path, mtime_ns, size, st_dev, st_ino).  mtime+size alone misses
# an atomic rewrite that lands in the same clock tick with the same byte count;
# the inode changes on every rename, so it pins the content to this file.
_FILE_KEY = tuple[str, int, int, int, int]


def _file_key(path: Path) -> _FILE_KEY:
    """The identity of a file's content: path, mtime, size, device, inode."""
    try:
        stat = path.stat()
    except OSError as exc:
        raise ConfigError(f"cannot read config file {path}: {exc}") from exc
    return (str(path), stat.st_mtime_ns, stat.st_size, stat.st_dev, stat.st_ino)


# The router asks for the pipeline and the artifact registry on every order,
# and each call used to re-parse the YAML and re-validate it against the
# schema.  On a full run that was hundreds of parses — most of the suite's
# runtime, and the reason a loaded CI runner could cross the job timeout.
# The cache is keyed by the file's identity, so a changed file is read again;
# only successful loads are cached.
_YAML_CACHE: OrderedDict[_FILE_KEY, dict[str, Any]] = OrderedDict()
_JSON_CACHE: OrderedDict[_FILE_KEY, Any] = OrderedDict()
_CONFIG_CACHE_LIMIT = 32


def _config_read_error(
    path: Path, error: OSError | UnicodeDecodeError | None, *, missing: str
) -> ConfigError:
    if isinstance(error, FileNotFoundError):
        return ConfigError(f"{missing}{path}")
    if isinstance(error, UnicodeDecodeError):
        return ConfigError(f"invalid UTF-8 in {path}: {error}")
    return ConfigError(f"cannot read config file {path}: {error}")


def _read_yaml(path: Path) -> dict[str, Any]:
    if not path.exists():
        raise ConfigError(f"missing config file: {path}")
    key = _file_key(path)
    with _CACHE_LOCK:
        cached = _YAML_CACHE.get(key)
        if cached is not None:
            return copy.deepcopy(cached)
    text, error = _read_utf8(path)
    if text is None:
        raise _config_read_error(path, error, missing="missing config file: ") from error
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ConfigError(f"invalid YAML in {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"{path} must contain a mapping")
    with _CACHE_LOCK:
        _YAML_CACHE[key] = copy.deepcopy(data)
        while len(_YAML_CACHE) > _CONFIG_CACHE_LIMIT:
            _YAML_CACHE.popitem(last=False)
    return data


def _load_json_text(path: Path) -> Any:
    text, error = _read_utf8(path)
    if text is None:
        raise _config_read_error(path, error, missing="missing file: ") from error
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise ConfigError(f"invalid JSON in {path}: {exc}") from exc


def load_json(path: Path, *, use_cache: bool = True) -> Any:
    if not use_cache:
        return _load_json_text(path)
    key = _file_key(path)
    with _CACHE_LOCK:
        cached = _JSON_CACHE.get(key)
        if cached is not None:
            return copy.deepcopy(cached)
    data = _load_json_text(path)
    with _CACHE_LOCK:
        _JSON_CACHE[key] = copy.deepcopy(data)
        while len(_JSON_CACHE) > _CONFIG_CACHE_LIMIT:
            _JSON_CACHE.popitem(last=False)
    return data


def validate_instance(instance: Any, schema: dict[str, Any], label: str) -> None:
    cls = validator_for(schema)
    check_schema_cached(cls, schema)
    validator = cls(schema)
    error = jsonschema_exceptions.best_match(validator.iter_errors(instance))
    if error is not None:
        where = ".".join(str(p) for p in error.absolute_path) or "<root>"
        raise ConfigError(f"{label} is invalid at {where}: {error.message}") from error


def validate_against_schema(instance: Any, schema_name: str, label: str) -> None:
    schema = load_json(SCHEMA_DIR / schema_name)
    validate_instance(instance, schema, label)


# The validated pipeline and the validated artifact registry, keyed by the
# file's identity, the plugins fingerprint and the mode.
_PIPELINE_CACHE: OrderedDict[Any, dict[str, Any]] = OrderedDict()
_ARTIFACTS_CACHE: OrderedDict[Any, dict[str, Any]] = OrderedDict()


def _normalize_gate(gate: dict[str, Any]) -> dict[str, Any]:
    """Normalize gate configuration to support both old and new formats.

    Old format: {"id": "...", "approver": "human", "blocking": true, "evidence": [...]}
    New format: {"id": "...", "approvers": [...], "required_approvals": 2, "blocking": true, "evidence": [...]}
    """
    gate_id = gate["id"]
    if "approvers" in gate:
        approvers = gate["approvers"]
        required = gate.get("required_approvals", len(approvers))
    else:
        approvers = [gate["approver"]]
        required = 1
    normalized: dict[str, Any] = {
        "id": gate_id,
        "approvers": approvers,
        "required_approvals": required,
        "blocking": gate["blocking"],
        "evidence": gate["evidence"],
    }
    for optional in ("external_webhook", "approval_ttl_seconds"):
        if optional in gate:
            normalized[optional] = gate[optional]
    return normalized


def load_pipeline() -> dict[str, Any]:
    from .plugins import apply_plugins, plugins_fingerprint

    path = PACKAGE_ROOT / "pipeline.yaml"
    key = (_file_key(path), plugins_fingerprint())
    with _CACHE_LOCK:
        cached = _PIPELINE_CACHE.get(key)
        if cached is not None:
            return copy.deepcopy(cached)
    data = _read_yaml(path)
    validate_against_schema(data, "pipeline.schema.json", "factory/pipeline.yaml")
    # Normalize gates to support both old and new formats
    for stage in data.get("stages", []):
        if "gate" in stage:
            stage["gate"] = _normalize_gate(stage["gate"])
    apply_plugins(data)
    with _CACHE_LOCK:
        _PIPELINE_CACHE[key] = copy.deepcopy(data)
        while len(_PIPELINE_CACHE) > _CONFIG_CACHE_LIMIT:
            _PIPELINE_CACHE.popitem(last=False)
    return data


REMAPPABLE_PRODUCT_ARTIFACTS = frozenset(
    {"product_src", "product_tests", "product_docs", "product_readme"}
)


def _validate_artifact_path_override(label: str, raw: Any) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise ConfigError(f"{label} has an empty path")
    cleaned = raw.strip()
    if "\x00" in cleaned:
        raise ConfigError(f"{label} path must not contain NUL bytes: {raw!r}")
    if "{" in cleaned or "}" in cleaned:
        raise ConfigError(f"{label} path must not contain template braces: {raw!r}")
    if "\\" in cleaned:
        raise ConfigError(f"{label} path must use POSIX '/' separators: {raw!r}")
    if cleaned.startswith("/"):
        raise ConfigError(f"{label} path must be relative to the run directory: {raw!r}")
    parts = [part for part in cleaned.split("/") if part not in {"", "."}]
    if not parts or ".." in parts:
        raise ConfigError(f"{label} path escapes the run directory: {raw!r}")
    from .artifacts import unsafe_producer_path

    canonical = "/".join(parts)
    reason = unsafe_producer_path(canonical)
    if reason is not None:
        raise ConfigError(f"{label} path is not producer-safe: {reason}")
    return canonical


def load_artifacts(  # noqa: C901
    mode: str | None = None,
    *,
    artifact_paths: dict[str, str] | None = None,
) -> dict[str, Any]:  # noqa: C901
    path = PACKAGE_ROOT / "artifacts.yaml"
    validated_overrides: dict[str, str] = {}
    if artifact_paths:
        if not isinstance(artifact_paths, dict):
            raise ConfigError("run artifact_paths must be a mapping")
        for artifact_id, override_path in artifact_paths.items():
            if artifact_id not in REMAPPABLE_PRODUCT_ARTIFACTS:
                raise ConfigError(
                    "run artifact_paths may only remap product artifacts "
                    f"{sorted(REMAPPABLE_PRODUCT_ARTIFACTS)}; got {artifact_id!r}"
                )
            validated_overrides[str(artifact_id)] = _validate_artifact_path_override(
                f"run artifact_paths {artifact_id!r}", override_path
            )
    run_overrides_key = tuple(sorted(validated_overrides.items()))
    if mode is not None:
        from .plugins import plugins_fingerprint

        cache_key: Any = (
            _file_key(path),
            mode,
            _file_key(PACKAGE_ROOT / "pipeline.yaml"),
            plugins_fingerprint(),
            run_overrides_key,
        )
    else:
        cache_key = (_file_key(path), None, run_overrides_key)
    with _CACHE_LOCK:
        cached = _ARTIFACTS_CACHE.get(cache_key)
        if cached is not None:
            return copy.deepcopy(cached)
    data = _read_yaml(path)
    artifacts = data.get("artifacts")
    if not isinstance(artifacts, dict) or not artifacts:
        raise ConfigError("factory/artifacts.yaml must define a non-empty artifacts map")
    if mode is not None:
        modes = load_pipeline().get("modes", {})
        if mode not in modes:
            raise ConfigError(f"unknown mode: {mode!r}")
        overrides = modes[mode].get("artifact_paths") or {}
        for artifact_id, override_path in overrides.items():
            if artifact_id not in artifacts:
                raise ConfigError(
                    f"mode {mode!r} remaps unknown artifact {artifact_id!r}"
                )
            cleaned = _validate_artifact_path_override(
                f"mode {mode!r} artifact {artifact_id!r}", override_path
            )
            artifacts[artifact_id] = {**artifacts[artifact_id], "path": cleaned}
    for artifact_id, cleaned in validated_overrides.items():
        if artifact_id not in artifacts:
            raise ConfigError(
                f"run artifact_paths remaps unknown artifact {artifact_id!r}"
            )
        artifacts[artifact_id] = {**artifacts[artifact_id], "path": cleaned}
    seen_paths: dict[str, str] = {}
    for artifact_id, spec in artifacts.items():
        if not isinstance(spec, dict) or "path" not in spec or "owner" not in spec:
            raise ConfigError(f"artifact {artifact_id!r} must define path and owner")
        artifact_path = str(spec["path"])
        normalized = (
            artifact_path.rstrip("/").replace("{task_id}", "*").replace("{num}", "*")
        )
        if (
            normalized in seen_paths
            and {artifact_id, seen_paths[normalized]} != {"product_src", "product_tests"}
        ):
            raise ConfigError(
                f"artifact path collision: {artifact_id} and "
                f"{seen_paths[normalized]} both use {artifact_path}"
            )
        seen_paths[normalized] = artifact_id
        if spec.get("template"):
            template = PACKAGE_ROOT / str(spec["template"])
            if not template.exists():
                raise ConfigError(f"artifact {artifact_id}: missing template {template}")
        if spec.get("schema"):
            schema = PACKAGE_ROOT / str(spec["schema"])
            if not schema.exists():
                raise ConfigError(f"artifact {artifact_id}: missing schema {schema}")
        if not spec.get("directory") and not spec.get("schema") and not spec.get("required_sections"):
            raise ConfigError(f"artifact {artifact_id}: needs schema, required_sections or directory=true")
    with _CACHE_LOCK:
        _ARTIFACTS_CACHE[cache_key] = copy.deepcopy(data)
        while len(_ARTIFACTS_CACHE) > _CONFIG_CACHE_LIMIT:
            _ARTIFACTS_CACHE.popitem(last=False)
    return data


def load_models() -> dict[str, Any]:
    data = _read_yaml(PACKAGE_ROOT / "models.yaml")
    tiers = data.get("tiers")
    if not isinstance(tiers, dict) or not tiers:
        raise ConfigError("factory/models.yaml must define tiers")
    default_tier = data.get("default_tier")
    if default_tier not in tiers:
        raise ConfigError(f"factory/models.yaml: default_tier {default_tier!r} not in tiers")
    fallback = data.get("fallback")
    if not isinstance(fallback, list) or not fallback or any(t not in tiers for t in fallback):
        raise ConfigError("factory/models.yaml: fallback must be a non-empty list of known tiers")
    valid_efforts = {"low", "medium", "high", "max"}
    for name, spec in tiers.items():
        if not isinstance(spec, dict):
            raise ConfigError(f"factory/models.yaml: tier {name!r} must be a mapping")
        effort = spec.get("effort")
        if effort not in valid_efforts:
            raise ConfigError(f"factory/models.yaml: tier {name!r} effort must be one of {sorted(valid_efforts)}")
    return data


OPERATOR_CONFIG_ENV = "FACTORY_OPERATOR_CONFIG"
_OPERATOR_KEYS = frozenset({"schema_version", "verify_commands", "credential_proxy"})
_OPERATOR_PROXY_KEYS = frozenset(
    {"port", "allowlist", "keys", "auth_headers", "allow_custom_ports", "allow_http_loopback"}
)
_ALLOWED_AUTH_HEADERS = frozenset({"authorization", "x-api-key", "api-key", "x-goog-api-key"})


def operator_config_path(path: str | Path | None = None) -> Path:
    """External operator machine config (outside the package and factory.lock)."""
    if path is not None:
        return Path(path).expanduser()
    env = os.environ.get(OPERATOR_CONFIG_ENV, "").strip()
    if env:
        return Path(env).expanduser()
    return Path.home() / ".config" / "factory" / "operator.yaml"


def load_operator_config(path: str | Path | None = None) -> dict[str, Any]:
    """Load optional machine-local overrides (extra verify_commands / credential_proxy)."""
    explicit = path is not None
    env_set = bool(os.environ.get(OPERATOR_CONFIG_ENV, "").strip())
    target = operator_config_path(path)
    if target.is_symlink():
        raise ConfigError(f"operator config must not be a symlink: {target}")
    if not target.exists():
        if explicit or env_set:
            raise ConfigError(f"operator config not found: {target}")
        return {}
    if not target.is_file():
        raise ConfigError(f"operator config is not a regular file: {target}")
    data = _read_yaml(target)
    unknown = sorted(set(data) - _OPERATOR_KEYS)
    if unknown:
        raise ConfigError(
            f"operator config {target}: unsupported top-level key(s) {unknown}"
        )
    return data


def _merge_operator_budget(base: dict[str, Any], operator: dict[str, Any]) -> dict[str, Any]:  # noqa: C901
    if not operator:
        return base
    merged = copy.deepcopy(base)
    if "verify_commands" in operator:
        extra = operator["verify_commands"]
        if extra is None:
            extra = []
        if not isinstance(extra, list):
            raise ConfigError("operator config: verify_commands must be a list of argv lists")
        existing = list(merged.get("verify_commands") or [])
        for entry in extra:
            if entry not in existing:
                existing.append(entry)
        merged["verify_commands"] = existing
    if "credential_proxy" in operator:
        op_proxy = operator["credential_proxy"]
        if not isinstance(op_proxy, dict):
            raise ConfigError("operator config: credential_proxy must be a mapping")
        unknown = sorted(set(op_proxy) - _OPERATOR_PROXY_KEYS)
        if unknown:
            raise ConfigError(
                f"operator config: unsupported credential_proxy key(s) {unknown}"
            )
        base_proxy = copy.deepcopy(merged.get("credential_proxy") or {})
        if not isinstance(base_proxy, dict):
            base_proxy = {}
        if "port" in op_proxy:
            base_proxy["port"] = op_proxy["port"]
        if "allowlist" in op_proxy:
            op_allow = op_proxy["allowlist"]
            if not isinstance(op_allow, list):
                raise ConfigError("operator config: credential_proxy.allowlist must be a list")
            combined = list(base_proxy.get("allowlist") or [])
            for host in op_allow:
                if host not in combined:
                    combined.append(host)
            base_proxy["allowlist"] = combined
        if "keys" in op_proxy:
            op_keys = op_proxy["keys"]
            if not isinstance(op_keys, dict):
                raise ConfigError("operator config: credential_proxy.keys must be a mapping")
            combined_keys = dict(base_proxy.get("keys") or {})
            combined_keys.update(op_keys)
            base_proxy["keys"] = combined_keys
        if "auth_headers" in op_proxy:
            op_headers = op_proxy["auth_headers"]
            if not isinstance(op_headers, dict):
                raise ConfigError(
                    "operator config: credential_proxy.auth_headers must be a mapping"
                )
            combined_headers = dict(base_proxy.get("auth_headers") or {})
            combined_headers.update(op_headers)
            base_proxy["auth_headers"] = combined_headers
        for flag in ("allow_custom_ports", "allow_http_loopback"):
            if flag in op_proxy:
                if not isinstance(op_proxy[flag], bool):
                    raise ConfigError(
                        f"operator config: credential_proxy.{flag} must be true or false"
                    )
                base_proxy[flag] = op_proxy[flag]
        merged["credential_proxy"] = base_proxy
    return merged


def load_budget() -> dict[str, Any]:
    """Attempt limits are enforced by the engine; token/minute/usd budgets by the runtime."""
    data = _read_yaml(PACKAGE_ROOT / "budget.yaml")
    data = _merge_operator_budget(data, load_operator_config())
    attempts = data.get("default_max_attempts")
    if not isinstance(attempts, int) or isinstance(attempts, bool) or attempts < 1:
        raise ConfigError("budget.yaml: default_max_attempts must be a positive integer")
    veto = data.get("max_veto_retries")
    if not isinstance(veto, int) or isinstance(veto, bool) or veto < 1:
        raise ConfigError("budget.yaml: max_veto_retries must be a positive integer")
    if data.get("on_attempts_exhausted", "escalate") not in {"escalate", "pause"}:
        raise ConfigError("budget.yaml: on_attempts_exhausted must be escalate or pause")
    if data.get("on_budget_exhausted", "pause") not in {"pause", "escalate"}:
        raise ConfigError("budget.yaml: on_budget_exhausted must be pause or escalate")
    if data.get("on_model_unavailable", "fallback_then_escalate") not in {
        "fallback_then_escalate",
        "escalate",
        "pause",
    }:
        raise ConfigError(
            "budget.yaml: on_model_unavailable must be fallback_then_escalate, escalate, or pause"
        )
    enforce = data.get("enforce", {})
    if not isinstance(enforce, dict) or not all(isinstance(v, bool) for v in enforce.values()):
        raise ConfigError("budget.yaml: enforce must be a mapping of booleans")
    _validate_verify_config(data)
    _validate_credential_proxy(data)
    return data


# A shell in the verification allowlist would take the argv the host built and
# hand its meaning to the command line inside it: the host stops parsing, the
# shell starts.  The same for `env`, which runs its arguments.
VERIFY_DENIED_PROGRAMS = frozenset(
    {"sh", "bash", "zsh", "dash", "ksh", "csh", "tcsh", "fish", "env", "xargs", "su", "sudo", "doas"}
)
VERIFY_OUTPUT_MODES = frozenset({"strict", "ignore"})


def _validate_verify_config(data: dict[str, Any]) -> None:
    """The operator's allowlist is configuration, so it gets the same strictness.

    A malformed entry is not "just ignored": it would silently widen or narrow
    the boundary the gate depends on.  `None` and an absent key mean the same
    thing here — host replay is not configured.
    """
    commands = data.get("verify_commands", [])
    if commands is None:
        commands = []
    if not isinstance(commands, list):
        raise ConfigError("budget.yaml: verify_commands must be a list of argv lists")
    for entry in commands:
        if not isinstance(entry, list) or not entry:
            raise ConfigError(
                "budget.yaml: every verify_commands entry must be a non-empty argv list"
            )
        if not all(isinstance(token, str) and token and "\x00" not in token for token in entry):
            raise ConfigError(
                "budget.yaml: verify_commands entries must be non-empty strings without NULs"
            )
        program = Path(entry[0]).name
        if program in VERIFY_DENIED_PROGRAMS:
            raise ConfigError(
                f"budget.yaml: verify_commands may not run {program!r}; "
                "a shell inside the allowlist would interpret the argv the host built"
            )
    timeout = data.get("verify_timeout_s", 600)
    if (
        not isinstance(timeout, (int, float))
        or isinstance(timeout, bool)
        or not 0 < timeout <= 7200
    ):
        raise ConfigError("budget.yaml: verify_timeout_s must be a number in (0, 7200]")
    limit = data.get("verify_max_commands", 10)
    if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 64:
        raise ConfigError("budget.yaml: verify_max_commands must be an integer in 1..64")
    require = data.get("verify_require_for_pass", True)
    if not isinstance(require, bool):
        raise ConfigError("budget.yaml: verify_require_for_pass must be true or false")
    mode = data.get("verify_output", "strict")
    if mode not in VERIFY_OUTPUT_MODES:
        raise ConfigError("budget.yaml: verify_output must be strict or ignore")


def _validate_credential_proxy(data: dict[str, Any]) -> None:  # noqa: C901
    """The allowlist is the only way out of the sandbox, so it is validated here.

    A missing section disables the proxy (a live executor then fails with a
    clear message); a malformed one must never be silently ignored, because
    the fallback would be a direct network call with a leaked key.
    """
    section = data.get("credential_proxy")
    if section is None:
        return
    if not isinstance(section, dict):
        raise ConfigError("budget.yaml: credential_proxy must be a mapping")
    port = section.get("port")
    if (
        not isinstance(port, int)
        or isinstance(port, bool)
        or not 1024 <= port <= 65535
    ):
        raise ConfigError("budget.yaml: credential_proxy.port must be an integer in 1024..65535")
    allowlist = section.get("allowlist")
    if not isinstance(allowlist, list) or not allowlist:
        raise ConfigError("budget.yaml: credential_proxy.allowlist must be a non-empty list of hosts")
    allow_http_loopback = section.get("allow_http_loopback") is True
    normalized: list[str] = []
    for item in allowlist:
        if not isinstance(item, str) or item != item.strip() or item != item.lower():
            raise ConfigError(
                "budget.yaml: credential_proxy.allowlist entries must be lowercase host names"
            )

        if not (
            CREDENTIAL_HOST_RE.fullmatch(item)
            or (allow_http_loopback and item in LOOPBACK_HOSTS)
        ):
            raise ConfigError(
                f"budget.yaml: credential_proxy.allowlist entry {item!r} is not a host name"
                " (scheme, port, path, wildcard and user info are refused)"
            )
        if item in normalized:
            raise ConfigError(f"budget.yaml: credential_proxy.allowlist has a duplicate {item!r}")
        normalized.append(item)
    keys = section.get("keys", {})
    if keys is None:
        keys = {}
    if not isinstance(keys, dict):
        raise ConfigError("budget.yaml: credential_proxy.keys must be a host -> environment name mapping")
    for host, variable in keys.items():
        if (
            not isinstance(host, str)
            or host != host.lower()
            or host not in normalized
        ):
            raise ConfigError(
                f"budget.yaml: credential_proxy.keys.{host} must be a lowercase host "
                "from credential_proxy.allowlist"
            )
        if not isinstance(variable, str) or not CREDENTIAL_ENV_RE.fullmatch(variable):
            raise ConfigError(
                f"budget.yaml: credential_proxy.keys.{host} must be an uppercase environment variable name"
            )
    auth_headers = section.get("auth_headers", {})
    if auth_headers is None:
        auth_headers = {}
    if not isinstance(auth_headers, dict):
        raise ConfigError(
            "budget.yaml: credential_proxy.auth_headers must be a host -> header name mapping"
        )
    for host, header in auth_headers.items():
        if (
            not isinstance(host, str)
            or host != host.lower()
            or host not in normalized
        ):
            raise ConfigError(
                f"budget.yaml: credential_proxy.auth_headers.{host} must be a lowercase host "
                "from credential_proxy.allowlist"
            )
        if not isinstance(header, str) or header.strip().lower() not in _ALLOWED_AUTH_HEADERS:
            raise ConfigError(
                f"budget.yaml: credential_proxy.auth_headers.{host} must be one of {sorted(_ALLOWED_AUTH_HEADERS)}"
            )
    for flag in ("allow_custom_ports", "allow_http_loopback"):
        if flag in section and not isinstance(section[flag], bool):
            raise ConfigError(f"budget.yaml: credential_proxy.{flag} must be true or false")


def resolve_model(tier: str) -> dict[str, str]:
    models = load_models()
    tiers = models["tiers"]
    if tier not in tiers:
        raise ConfigError(f"unknown model tier: {tier}")
    spec = tiers[tier]
    model_id = os.environ.get(str(spec.get("model_env", "")), spec.get("model", "runtime-default"))
    return {"tier": tier, "model_id": str(model_id), "effort": str(spec.get("effort", "medium"))}


def stage_map(pipeline: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {stage["id"]: stage for stage in pipeline["stages"]}


HUMAN_APPROVER_RE = re.compile(r"^human(?::[A-Za-z0-9_-]+)?$")


def mode_roles(pipeline: dict[str, Any], mode: str) -> list[str]:
    modes = pipeline["modes"]
    if mode not in modes:
        raise ConfigError(f"unknown mode: {mode}")
    roles = modes[mode]["roles"]
    if roles == ["*"]:
        role_dir = PACKAGE_ROOT / "roles"
        builtin = {p.stem for p in role_dir.glob("*.md")}
        from .plugins import plugin_role_cards

        return sorted(builtin | set(plugin_role_cards()))
    return list(roles)


def is_human_approver(approver: str) -> bool:
    """True for the legacy `human` marker and a named `human:<id>` approver."""
    return bool(HUMAN_APPROVER_RE.fullmatch(str(approver)))


def load_run_artifacts(
    run_dir: Path, state: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Load the artifact registry resolved for a specific run (mode + per-run overrides)."""
    resolved_state = state
    if resolved_state is None:
        state_file = Path(run_dir) / "state.json"
        if state_file.is_symlink():
            raise ConfigError(f"run state must not be a symlink: {state_file}")
        if state_file.is_file():
            text, error = _read_utf8(state_file)
            if text is None:
                raise ConfigError(f"cannot read run state {state_file}: {error}") from error
            try:
                raw = json.loads(text)
            except json.JSONDecodeError as exc:
                raise ConfigError(f"invalid JSON in {state_file}: {exc}") from exc
            if not isinstance(raw, dict):
                raise ConfigError(
                    f"run state {state_file} must contain a JSON object"
                )
            resolved_state = raw
    if not isinstance(resolved_state, dict):
        return load_artifacts()
    mode = str(resolved_state.get("mode") or "") or None
    raw_paths = resolved_state.get("artifact_paths")
    overrides = raw_paths if isinstance(raw_paths, dict) and raw_paths else None
    return load_artifacts(mode, artifact_paths=overrides)
