"""Credential proxy for a live executor (PR-C2).

The executor must reach a model provider; the operator's key must not appear
in the sandbox.  The sandbox therefore talks to a local HTTP port that exists
only inside its network namespace, and the host does the provider call:

    hermes --(HTTP, throw-away token)--> bridge :PORT  (sandbox netns)
                                            |
                                      Unix socket
                                            |
    host credential proxy --(HTTPS, real key)--> allowlisted provider

The bridge is a byte pump: it holds no key and can only reach the socket that
`bwrap` mounted into the sandbox.  The host proxy checks the target host against
`credential_proxy.allowlist` and the path against the operator's configured
base path, replaces the sandbox token with the real credential (from the
operator's environment or `~/.hermes/.env`), opens its own TLS connection and
streams the response back -- SSE included.  A request to any other host is
refused before a byte leaves the machine.

The sandbox has `--unshare-net`, so the bridge is the only reachable address.
Its token is random per step, is compared in constant time, and is useless
once the proxy process exits.  The provider key is never written to the run
directory, the sandbox environment, or evidence.
"""
from __future__ import annotations

import contextlib
import http.client
import json
import os
import posixpath
import re
import secrets
import shutil
import socketserver
import ssl
import tempfile
import threading
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote, urlsplit

import yaml

from .config import CREDENTIAL_PROXY_DEFAULT_KEYS, LOOPBACK_HOSTS, load_budget
from .runtime.base import RuntimeFailure

BRIDGE_MOUNT = "/tmp/factory-proxy"  # noqa: S108
BRIDGE_SCRIPT = "bridge.py"
SOCKET_NAME = "proxy.sock"
CONFIG_NAME = "config.yaml"
OPENCODE_CONFIG_NAME = "opencode.json"
OPENCODE_API_MODES = frozenset({"chat_completions", "openai", "openai-compatible"})
TOKEN_PREFIX = "factory-proxy-key-"  # noqa: S105
MAX_BODY = 32 * 1024 * 1024
TIMEOUT_S = 600.0
# One sandbox step opens a handful of connections; the cap keeps a runaway
# executor from exhausting host threads and file descriptors.
MAX_CONNECTIONS = 64
HOP_BY_HOP = frozenset(
    {
        "connection",
        "proxy-connection",
        "keep-alive",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
        "proxy-authorization",
        "proxy-authenticate",
        "content-length",
    }
)
AUTH_HEADERS = ("authorization", "x-api-key", "api-key", "x-goog-api-key")
ALLOWED_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"})
ENV_NAME_RE = re.compile(r"^[A-Z_][A-Z0-9_]*$")


@dataclass(frozen=True)
class ProxySettings:
    """One upstream, one allowlist, one sandbox port."""

    port: int
    allowlist: tuple[str, ...]
    keys: dict[str, str]
    upstream_host: str
    upstream_port: int
    upstream_path: str
    model: str
    api_mode: str
    transport: str
    real_key: str = field(repr=False)
    token: str = field(repr=False)
    upstream_scheme: str = "https"
    auth_header: str = ""
    allow_http_loopback: bool = False

    @property
    def path_prefix(self) -> str:
        return self.upstream_path.rstrip("/")

    @property
    def sandbox_base_url(self) -> str:
        host = self.upstream_host
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        return f"http://{host}{self.path_prefix}"

    @property
    def real_key_env(self) -> str:
        return self.keys.get(self.upstream_host, "")


def operator_config_path() -> Path | None:
    """The operator's Hermes profile config, not a copy inside a run."""
    explicit = os.environ.get("HERMES_CONFIG_PATH", "").strip()
    candidates: list[Path] = []
    if explicit:
        candidates.append(Path(explicit).expanduser())
    home = os.environ.get("HERMES_HOME", "").strip()
    if home:
        candidates.append(Path(home).expanduser() / "config.yaml")
    candidates.append(Path.home() / ".hermes" / "config.yaml")
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def _dotenv_value(name: str) -> str:
    config = operator_config_path()
    path = (config.parent / ".env") if config is not None else (Path.home() / ".hermes" / ".env")
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return ""
    for line in lines:
        item = line.strip()
        if not item or item.startswith("#") or "=" not in item:
            continue
        if item.startswith("export "):
            item = item[len("export ") :].lstrip()
        key, _, value = item.partition("=")
        if key.strip() != name:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
            value = value[1:-1]
        return value
    return ""


def quote_yaml(value: str) -> str:
    """A JSON string is a valid YAML double-quoted scalar; use one."""
    return json.dumps(str(value), ensure_ascii=False)


def _strip_json_comments(text: str) -> str:
    """Drop `//` and `/* */` comments outside JSON strings (OpenCode .jsonc)."""
    out: list[str] = []
    index = 0
    in_string = False
    while index < len(text):
        char = text[index]
        if in_string:
            out.append(char)
            if char == "\\" and index + 1 < len(text):
                out.append(text[index + 1])
                index += 2
                continue
            if char == '"':
                in_string = False
            index += 1
            continue
        if char == '"':
            in_string = True
            out.append(char)
            index += 1
            continue
        if char == "/" and index + 1 < len(text) and text[index + 1] == "/":
            newline = text.find("\n", index)
            index = len(text) if newline == -1 else newline
            continue
        if char == "/" and index + 1 < len(text) and text[index + 1] == "*":
            end = text.find("*/", index + 2)
            index = len(text) if end == -1 else end + 2
            continue
        out.append(char)
        index += 1
    return "".join(out)


def _opencode_config_path() -> Path | None:
    """OpenCode's own config (never the Hermes profile config)."""
    explicit = os.environ.get("OPENCODE_CONFIG", "").strip()
    if explicit:
        return Path(explicit).expanduser()
    config_home = os.environ.get("XDG_CONFIG_HOME", "").strip()
    roots = [Path(config_home).expanduser()] if config_home else []
    roots.append(Path.home() / ".config")
    for root in roots:
        for name in ("opencode.json", "opencode.jsonc"):
            candidate = root / "opencode" / name
            if candidate.is_file():
                return candidate
    return None


def _opencode_document() -> dict[str, Any]:
    path = _opencode_config_path()
    if path is None:
        return {}
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise RuntimeFailure(
            f"credential proxy: cannot read OpenCode config {path}: {exc}"
        ) from exc
    try:
        data = json.loads(_strip_json_comments(text))
    except json.JSONDecodeError as exc:
        raise RuntimeFailure(
            f"credential proxy: invalid OpenCode config {path}: {exc}"
        ) from exc
    return data if isinstance(data, dict) else {}


def _opencode_selection(requested: str) -> tuple[str, str, str, str]:
    """(provider, model, base_url, api_key) from the OpenCode config.

    `requested` (`--executor-model`) wins over the config's `model`; both are
    `provider/model` or a bare model id that belongs to the configured
    provider.
    """
    document = _opencode_document()
    providers = document.get("provider") if isinstance(document.get("provider"), dict) else {}
    configured = str(document.get("model") or "").strip()
    wanted = requested.strip() or configured
    provider = ""
    if "/" in wanted:
        provider, model = wanted.split("/", 1)
    else:
        model = wanted
        if "/" in configured:
            provider = configured.split("/", 1)[0]
        elif len(providers) == 1:
            provider = str(next(iter(providers)))
    entry = providers.get(provider) if isinstance(providers.get(provider), dict) else {}
    options = entry.get("options") if isinstance(entry.get("options"), dict) else {}
    base = str(options.get("baseURL") or options.get("base_url") or "").strip()
    key = options.get("apiKey")
    if isinstance(key, str):
        key = key.strip()
        if key.startswith("{env:") and key.endswith("}"):
            key = os.environ.get(key[5:-1], "").strip()
    else:
        key = ""
    return provider, model, base, key


def _opencode_auth_key(provider: str) -> str:
    """The credential `opencode auth` stored for `provider`, if any."""
    if not provider:
        return ""
    data_home = os.environ.get("XDG_DATA_HOME", "").strip()
    roots = [Path(data_home).expanduser()] if data_home else []
    roots.append(Path.home() / ".local" / "share")
    for root in roots:
        path = root / "opencode" / "auth.json"
        if not path.is_file():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            continue
        entry = data.get(provider) if isinstance(data, dict) else None
        if isinstance(entry, dict):
            for field_name in ("key", "apiKey"):
                value = entry.get(field_name)
                if isinstance(value, str) and value.strip():
                    return value.strip()
    return ""


def _transport_for(api_mode: str, host: str) -> str:
    if api_mode == "anthropic_messages" or host == "api.anthropic.com":
        return "anthropic_messages"
    if api_mode == "codex_responses":
        return "codex_responses"
    return "openai_chat"


def _operator_document() -> dict[str, Any]:
    path = operator_config_path()
    if path is None:
        return {}
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        raise RuntimeFailure(f"credential proxy: cannot read operator config {path}: {exc}") from exc
    return data if isinstance(data, dict) else {}


_LOOPBACK_HOSTS = LOOPBACK_HOSTS


def _validate_endpoint(
    parts: Any,
    *,
    allow_custom_ports: bool = False,
    allow_http_loopback: bool = False,
) -> None:
    hostname = (parts.hostname or "").lower()
    if parts.scheme == "http":
        if not (allow_http_loopback and hostname in _LOOPBACK_HOSTS):
            raise RuntimeFailure("credential proxy: upstream base URL must use https")
    elif parts.scheme != "https":
        raise RuntimeFailure("credential proxy: upstream base URL must use https")
    if not hostname:
        raise RuntimeFailure("credential proxy: upstream base URL has no host")
    if parts.username or parts.password:
        raise RuntimeFailure("credential proxy: upstream base URL may not carry user info")
    if parts.query or parts.fragment:
        raise RuntimeFailure("credential proxy: upstream base URL may not carry query or fragment")
    default_port = 80 if parts.scheme == "http" else 443
    if not allow_custom_ports and parts.port not in (None, default_port):
        raise RuntimeFailure("credential proxy: upstream base URL must use the default HTTPS port")


def _infer_auth_header(host: str, transport: str, configured: str) -> str:
    if configured:
        return configured.lower()
    if transport == "anthropic_messages" or host == "api.anthropic.com":
        return "x-api-key"
    if host == "generativelanguage.googleapis.com":
        return "x-goog-api-key"
    return "authorization"


@dataclass(frozen=True)
class _UpstreamSource:
    """Upstream fields resolved from the adapter's own operator config."""

    provider: str
    model: str
    base: str
    api_mode: str
    fallback_env: str
    api_key: str


def _hermes_source(model: str | None, env_model: str, env_upstream: str) -> _UpstreamSource:
    document = _operator_document()
    model_cfg = document.get("model") if isinstance(document.get("model"), dict) else {}
    providers_cfg = document.get("providers") if isinstance(document.get("providers"), dict) else {}
    provider = str(model_cfg.get("provider") or "").strip()
    provider_key = provider.split(":", 1)[1] if provider.startswith("custom:") else provider
    entry = providers_cfg.get(provider_key) if isinstance(providers_cfg.get(provider_key), dict) else {}
    base = env_upstream or str(
        model_cfg.get("base_url") or entry.get("api") or entry.get("base_url") or entry.get("url") or ""
    ).strip()
    if not model:
        model = env_model or str(
            model_cfg.get("default") or model_cfg.get("model") or entry.get("default_model") or ""
        ).strip()
    return _UpstreamSource(
        provider=provider_key,
        model=str(model or "").strip(),
        base=base,
        api_mode=str(model_cfg.get("api_mode") or "").strip(),
        fallback_env="" if env_upstream else str(entry.get("key_env") or ""),
        api_key=("" if env_upstream else str(model_cfg.get("api_key") or entry.get("api_key") or "").strip()),
    )


def _opencode_source(model: str | None, env_model: str, env_upstream: str) -> _UpstreamSource:
    provider, chosen, base, api_key = _opencode_selection(model or env_model)
    return _UpstreamSource(
        provider=provider,
        model=str(chosen or "").strip(),
        base=env_upstream or base,
        api_mode="chat_completions",
        fallback_env="",
        api_key=api_key,
    )


def load_settings(model: str | None = None, kind: str = "hermes") -> ProxySettings:  # noqa: C901
    """Resolve the budget policy and the operator's upstream credential.

    `kind` names the adapter whose own configuration supplies the upstream:
    `hermes` reads `~/.hermes/config.yaml`, `opencode` reads OpenCode's
    `opencode.json(c)` and `auth.json`.  Neither reads the other adapter's
    files.  The credential is read here, in the host process, and kept in
    memory.  It is never put into the generated config: that file carries only
    the throw-away token the sandbox is allowed to see.
    """
    if kind not in {"hermes", "opencode"}:
        raise RuntimeFailure(f"credential proxy: unknown config kind {kind!r}")
    budget = load_budget()
    section = budget.get("credential_proxy")
    if not isinstance(section, dict):
        raise RuntimeFailure(
            "credential proxy is not configured: add `credential_proxy` to "
            "factory/budget.yaml or ~/.config/factory/operator.yaml"
        )
    port = int(section["port"])
    allowlist = tuple(str(host).lower() for host in section["allowlist"])
    keys = {str(host).lower(): str(name) for host, name in (section.get("keys") or {}).items()}
    auth_headers = {
        str(host).lower(): str(name).strip().lower()
        for host, name in (section.get("auth_headers") or {}).items()
    }
    allow_custom_ports = bool(section.get("allow_custom_ports", False))
    allow_http_loopback = bool(section.get("allow_http_loopback", False))

    env_upstream = os.environ.get("FACTORY_PROXY_UPSTREAM", "").strip()
    env_model = os.environ.get("FACTORY_PROXY_MODEL", "").strip()
    env_api_mode = os.environ.get("FACTORY_PROXY_API_MODE", "").strip()
    source = (
        _opencode_source(model, env_model, env_upstream)
        if kind == "opencode"
        else _hermes_source(model, env_model, env_upstream)
    )

    if not source.base:
        raise RuntimeFailure(
            "credential proxy: upstream base URL is not configured "
            "(set FACTORY_PROXY_UPSTREAM or configure a provider in the operator config)"
        )
    parts = urlsplit(source.base)
    _validate_endpoint(
        parts,
        allow_custom_ports=allow_custom_ports,
        allow_http_loopback=allow_http_loopback,
    )
    host = str(parts.hostname).lower()
    if env_api_mode:
        api_mode = env_api_mode
    elif env_upstream:
        # When FACTORY_PROXY_UPSTREAM overrides the host, do not leak an
        # unrelated api_mode from the adapter config onto the new provider.
        api_mode = "anthropic_messages" if host == "api.anthropic.com" else "chat_completions"
    else:
        api_mode = source.api_mode or "chat_completions"

    if host not in allowlist:
        raise RuntimeFailure(
            f"credential proxy: {host} is not in credential_proxy.allowlist "
            "(factory/budget.yaml or ~/.config/factory/operator.yaml); add it or switch the operator model"
        )
    loopback_without_key = allow_http_loopback and host in _LOOPBACK_HOSTS
    env_name = keys.get(host) or source.fallback_env or CREDENTIAL_PROXY_DEFAULT_KEYS.get(host, "")
    if not env_name and not loopback_without_key:
        raise RuntimeFailure(
            f"credential proxy: no key_env for {host}; add "
            f"credential_proxy.keys.{host} to ~/.config/factory/operator.yaml"
        )

    key = os.environ.get("FACTORY_PROXY_API_KEY", "").strip()
    if not key and not env_upstream:
        key = source.api_key
    if env_name:
        key = key or os.environ.get(env_name, "").strip()
    if not key and not env_upstream:
        if kind == "opencode":
            key = key or _opencode_auth_key(source.provider)
        elif env_name:
            key = key or _dotenv_value(env_name)
    if not key and not loopback_without_key:
        hint = "OpenCode config has no apiKey" if kind == "opencode" else "operator config has no model.api_key"
        raise RuntimeFailure(f"credential proxy: {env_name or 'provider key'} is empty and the {hint}")
    if not source.model:
        raise RuntimeFailure(
            "credential proxy: no model; pass --executor-model or set it in the operator config"
        )

    transport = _transport_for(api_mode, host)
    default_port = 80 if parts.scheme == "http" else 443
    return ProxySettings(
        port=port,
        allowlist=allowlist,
        keys=keys,
        upstream_host=host,
        upstream_port=parts.port or default_port,
        upstream_path=parts.path.rstrip("/") or "/",
        model=str(source.model),
        api_mode=api_mode,
        transport=transport,
        real_key=key,
        token=TOKEN_PREFIX + secrets.token_urlsafe(32),
        upstream_scheme=parts.scheme,
        auth_header=_infer_auth_header(host, transport, auth_headers.get(host, "")),
        allow_http_loopback=allow_http_loopback,
    )


def render_hermes_config(settings: ProxySettings) -> str:
    """A minimal Hermes config the sandbox can read; the key is the token."""
    config_version = ""
    path = operator_config_path()
    if path is not None:
        try:
            document = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except (OSError, UnicodeDecodeError, yaml.YAMLError):
            document = {}
        if isinstance(document, dict):
            config_version = str(document.get("_config_version") or "")
    lines = [
        "# Generated by the factory for one executor step.",
        "# The api_key is a throw-away proxy token, not a provider credential.",
        "model:",
        '  provider: "custom:factory-proxy"',
        f"  default: {quote_yaml(settings.model)}",
        f"  base_url: {quote_yaml(settings.sandbox_base_url)}",
        f"  api_mode: {quote_yaml(settings.api_mode)}",
        f"  api_key: {quote_yaml(settings.token)}",
        "providers:",
        "  factory-proxy:",
        f"    api: {quote_yaml(settings.sandbox_base_url)}",
        f"    api_key: {quote_yaml(settings.token)}",
        f"    transport: {quote_yaml(settings.transport)}",
        f"    default_model: {quote_yaml(settings.model)}",
    ]
    if config_version:
        lines.insert(0, f"_config_version: {quote_yaml(config_version)}")
        lines.insert(1, "")
    return "\n".join(lines) + "\n"


def render_opencode_config(settings: ProxySettings) -> str:
    """An OpenCode config the sandbox can read; the key is the token.

    OpenCode talks to the bridge on 127.0.0.1 inside its network namespace,
    so the base URL is the bridge address, not the provider host.  Only
    OpenAI-compatible upstreams are supported: OpenCode's custom provider
    speaks that dialect, while Anthropic/Google upstreams need Hermes.
    """
    if settings.api_mode not in OPENCODE_API_MODES:
        raise RuntimeFailure(
            f"credential proxy: opencode proxy supports only openai-compatible "
            f"upstreams, not api_mode {settings.api_mode!r}; use the hermes "
            "executor for anthropic/google upstreams"
        )
    config = {
        "$schema": "https://opencode.ai/config.json",
        "provider": {
            "factory-proxy": {
                "npm": "@ai-sdk/openai-compatible",
                "name": "Factory credential proxy",
                "options": {
                    "baseURL": (
                        f"http://127.0.0.1:{settings.port}"
                        f"{settings.path_prefix}"
                    ),
                    "apiKey": settings.token,
                },
                "models": {settings.model: {"name": settings.model}},
            }
        },
        "model": f"factory-proxy/{settings.model}",
    }
    return json.dumps(config, indent=2) + "\n"


def _normalize_path(raw: str) -> str | None:
    """Canonical request path, or None when the target is not acceptable.

    The prefix check must run on the path the upstream will actually serve,
    so dot segments and percent-encoding are resolved here, once.  Double
    encoding, backslashes, matrix parameters and control characters are
    refused outright instead of being guessed at.
    """
    if not raw:
        return "/"
    if "\\" in raw or any(ord(char) < 0x20 or ord(char) == 0x7F for char in raw):
        return None
    decoded = unquote(raw)
    if unquote(decoded) != decoded:
        return None
    if "\\" in decoded or ";" in decoded:
        return None
    if any(ord(char) < 0x20 or ord(char) == 0x7F for char in decoded):
        return None
    normalized = posixpath.normpath(decoded)
    while normalized.startswith("//"):
        normalized = normalized[1:]
    if not normalized.startswith("/"):
        return None
    return normalized


def _allowed_path(normalized: str, prefix: str) -> bool:
    prefix = prefix.rstrip("/")
    if not prefix:
        return True
    return normalized == prefix or normalized.startswith(prefix + "/")


def _digest_eq(candidate: str, expected: str) -> bool:
    return secrets.compare_digest(
        candidate.encode("utf-8", "surrogateescape"),
        expected.encode("utf-8", "surrogateescape"),
    )


def _token_in_headers(headers: Any, token: str) -> bool:
    """Exact token match in an auth header; a substring is not a credential."""
    for value in headers.get_all("Authorization") or []:
        parts = value.split(None, 1)
        if (
            len(parts) == 2
            and parts[0].lower() == "bearer"
            and _digest_eq(parts[1].strip(), token)
        ):
            return True
    for name in ("x-api-key", "api-key", "x-goog-api-key"):
        for value in headers.get_all(name) or []:
            if _digest_eq(value.strip(), token):
                return True
    return False


# Windows has no Unix domain sockets in socketserver.  The proxy itself is
# POSIX/Linux-only, but `factory doctor` must still import this module there, so the
# class is defined only where its base exists and fails when actually started.
_UNIX_STREAM_SERVER = getattr(socketserver, "ThreadingUnixStreamServer", None)

if _UNIX_STREAM_SERVER is not None:

    class _Server(_UNIX_STREAM_SERVER):  # type: ignore[misc, valid-type]
        daemon_threads = True
        block_on_close = False

        def __init__(self, path: str, settings: ProxySettings) -> None:
            self.settings = settings
            self.request_queue_size = 64
            self._slots = threading.BoundedSemaphore(MAX_CONNECTIONS)
            super().__init__(path, _Handler)

        def server_bind(self) -> None:
            super().server_bind()
            # The socket is chmod'ed before listen/exposure; the directory is
            # 0700, so no global umask race is needed.
            with contextlib.suppress(OSError):
                os.chmod(self.server_address, 0o600)

        def process_request(self, request: Any, client_address: Any) -> None:
            if not self._slots.acquire(blocking=False):
                with contextlib.suppress(OSError):
                    request.close()
                return
            try:
                super().process_request(request, client_address)
            except Exception:
                self._slots.release()
                raise

        def process_request_thread(self, request: Any, client_address: Any) -> None:
            try:
                super().process_request_thread(request, client_address)
            finally:
                self._slots.release()

else:

    class _Server:
        def __init__(self, _path: str, _settings: ProxySettings) -> None:
            raise RuntimeFailure(
                "credential proxy requires Unix domain sockets (Linux/POSIX)"
            )


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"
    server_version = "factory-credential-proxy"
    sys_version = ""

    def setup(self) -> None:
        self.request.settimeout(TIMEOUT_S)
        super().setup()

    def log_message(self, format: str, *args: Any) -> None:  # noqa: ARG002
        return

    def _fail(self, code: int, message: str) -> None:
        self.send_error(code, message)
        self.close_connection = True

    def _handle(self) -> None:  # noqa: C901
        settings = self.server.settings
        self._headers_sent = False
        method = self.command.upper()
        if method == "CONNECT":
            self._fail(405, "CONNECT is disabled: the proxy has no tunnel mode")
            return
        if method not in ALLOWED_METHODS:
            self._fail(405, f"method {method} is not allowed")
            return

        parts = urlsplit(self.path)
        if parts.scheme in {"http", "https"}:
            if not parts.hostname:
                self._fail(400, "an absolute-form http:// URL is required")
                return
            host = parts.hostname.lower().rstrip(".")
        elif not parts.scheme and not parts.netloc and self.path.startswith("/"):
            # Origin-form: the proxy serves exactly one upstream, so the
            # host is that upstream; the same allowlist check applies.
            host = settings.upstream_host
        else:
            self._fail(
                400, "an absolute-form http:// URL or an origin-form path is required"
            )
            return
        if host not in settings.allowlist:
            self._fail(403, f"host {host!r} is not in the credential proxy allowlist")
            return
        if host != settings.upstream_host:
            self._fail(
                403,
                f"host {host!r} does not match configured upstream {settings.upstream_host!r}",
            )
            return
        path = _normalize_path(parts.path or "/")
        if path is None:
            self._fail(400, "request path is not acceptable")
            return
        if not _allowed_path(path, settings.path_prefix):
            self._fail(403, f"path {path!r} is outside the configured upstream prefix")
            return
        if parts.fragment:
            self._fail(400, "fragment is not allowed in a request target")
            return

        if self.headers.get_all("Expect"):
            self._fail(417, "Expect header is not supported")
            return

        lengths = self.headers.get_all("Content-Length") or []
        if len(lengths) > 1:
            self._fail(400, "multiple Content-Length headers")
            return
        if self.headers.get_all("Transfer-Encoding"):
            self._fail(411, "chunked request bodies are not accepted")
            return
        length = 0
        if lengths:
            try:
                length = int(lengths[0])
            except ValueError:
                self._fail(400, "invalid Content-Length")
                return
            if length < 0 or length > MAX_BODY:
                self._fail(413, "request body is too large")
                return

        query = parts.query
        token = settings.token
        if (
            token in query
            or quote(token, safe="") in query
            or token in unquote(query)
            or token in unquote(unquote(query))
        ):
            self._fail(
                401,
                "the factory proxy token must be sent in a header, "
                "not in the query string",
            )
            return
        if not _token_in_headers(self.headers, token):
            self._fail(401, "missing the factory proxy token")
            return

        body = self.rfile.read(length) if length else b""
        if len(body) != length:
            self._fail(400, "request body ended early")
            return

        connection_tokens = {
            token.strip().lower()
            for value in self.headers.get_all("Connection", [])
            for token in value.split(",")
            if token.strip()
        }
        forwarded: list[tuple[str, str]] = []
        custom_auth = settings.auth_header.lower()
        for name, value in self.headers.items():
            lower = name.lower()
            if lower in HOP_BY_HOP or lower in AUTH_HEADERS or lower == "host":
                continue
            if custom_auth and lower == custom_auth:
                continue
            if lower in connection_tokens:
                continue
            # SEC-1A-10: reject invalid header names and control characters.
            if not re.fullmatch(r"[!#$%&'*+\-.^_`|~0-9A-Za-z]+", name):
                self._fail(400, f"invalid header name: {name!r}")
                return
            if any(ord(c) < 0x20 or ord(c) == 0x7F for c in value):
                self._fail(400, f"header value carries control characters: {name!r}")
                return
            if "\r" in value or "\n" in value:
                self._fail(400, "header value carries a newline")
                return
            forwarded.append((name, value))
        forwarded.append(("Connection", "close"))

        if settings.real_key:
            header_kind = settings.auth_header or _infer_auth_header(
                settings.upstream_host, settings.transport, ""
            )
            if header_kind == "authorization":
                forwarded.append(("Authorization", f"Bearer {settings.real_key}"))
            else:
                forwarded.append((header_kind, settings.real_key))

        target = quote(path, safe="/:@&+$,") + (f"?{query}" if query else "")
        connection: http.client.HTTPConnection
        if settings.upstream_scheme == "http":
            connection = http.client.HTTPConnection(
                settings.upstream_host,
                settings.upstream_port,
                timeout=TIMEOUT_S,
            )
        else:
            connection = http.client.HTTPSConnection(
                settings.upstream_host,
                settings.upstream_port,
                timeout=TIMEOUT_S,
                context=ssl.create_default_context(),
            )
        try:
            connection.putrequest(method, target, skip_host=True, skip_accept_encoding=True)
            host_header = settings.upstream_host
            if ":" in host_header and not host_header.startswith("["):
                host_header = f"[{host_header}]"
            default_port = 80 if settings.upstream_scheme == "http" else 443
            if settings.upstream_port != default_port:
                host_header = f"{host_header}:{settings.upstream_port}"
            connection.putheader("Host", host_header)
            for name, value in forwarded:
                connection.putheader(name, value)
            if body or method not in {"GET", "HEAD", "OPTIONS"}:
                connection.putheader("Content-Length", str(len(body)))
            connection.endheaders()
            if body:
                connection.send(body)

            response = connection.getresponse()
            self.send_response_only(response.status, response.reason)
            for name, value in response.getheaders():
                lower = name.lower()
                if lower != "content-length" and lower in HOP_BY_HOP:
                    continue
                self.send_header(name, value)
            self.send_header("Connection", "close")
            self.end_headers()
            self._headers_sent = True
            while True:
                chunk = response.read1(65536)
                if not chunk:
                    break
                self.wfile.write(chunk)
                self.wfile.flush()
        except (OSError, http.client.HTTPException, ValueError, UnicodeEncodeError) as exc:
            if not self._headers_sent:
                self._fail(400, f"upstream request failed: {type(exc).__name__}")
        finally:
            connection.close()
            self.close_connection = True

    do_GET = _handle
    do_POST = _handle
    do_PUT = _handle
    do_PATCH = _handle
    do_DELETE = _handle
    do_HEAD = _handle
    do_OPTIONS = _handle


class CredentialProxy:
    """Run the host-side proxy for one step and describe the sandbox side."""

    def __init__(self, settings: ProxySettings, config_kind: str = "hermes") -> None:
        if config_kind not in {"hermes", "opencode"}:
            raise RuntimeFailure(f"credential proxy: unknown config kind {config_kind!r}")
        self.settings = settings
        self.config_kind = config_kind
        self.directory: Path | None = None
        self.config_path: Path | None = None
        self._server: _Server | None = None
        self._thread: threading.Thread | None = None

    def __enter__(self) -> CredentialProxy:
        self.start()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.stop()

    def start(self, kind: str | None = None) -> None:
        if self._server is not None or self.directory is not None:
            raise RuntimeFailure("credential proxy is already started")
        if kind is not None:
            if kind not in {"hermes", "opencode"}:
                raise RuntimeFailure(f"credential proxy: unknown config kind {kind!r}")
            self.config_kind = kind
        # Render before creating anything: an unsupported opencode upstream
        # must fail without leaving a half-started proxy directory behind.
        if self.config_kind == "opencode":
            config_name = OPENCODE_CONFIG_NAME
            config_text = render_opencode_config(self.settings)
        else:
            config_name = CONFIG_NAME
            config_text = render_hermes_config(self.settings)
        directory = Path(tempfile.mkdtemp(prefix="factory-credential-proxy-"))
        os.chmod(directory, 0o700)
        self.directory = directory
        self.config_path = directory / config_name
        self.config_path.write_text(config_text, encoding="utf-8")
        os.chmod(self.config_path, 0o600)
        bridge = directory / BRIDGE_SCRIPT
        source = Path(__file__).with_name("runtime") / "proxy_bridge.py"
        shutil.copyfile(source, bridge)
        os.chmod(bridge, 0o644)
        socket_path = directory / SOCKET_NAME
        try:
            self._server = _Server(str(socket_path), self.settings)
        except BaseException:
            shutil.rmtree(directory, ignore_errors=True)
            self.directory = None
            self.config_path = None
            raise
        os.chmod(socket_path, 0o600)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None
        if self.directory is not None:
            shutil.rmtree(self.directory, ignore_errors=True)
            self.directory = None
        self.config_path = None

    def environment(self) -> dict[str, str]:
        """The env the sandboxed executor sees: a proxy, not a key."""
        if self.config_kind == "opencode":
            return {"OPENCODE_CONFIG": f"{BRIDGE_MOUNT}/{OPENCODE_CONFIG_NAME}"}
        address = f"http://127.0.0.1:{self.settings.port}"
        return {
            "HTTP_PROXY": address,
            "http_proxy": address,
            "NO_PROXY": "",
            "no_proxy": "",
        }

    def wrapper(self, command: list[str]) -> list[str]:
        return [
            "python3",
            f"{BRIDGE_MOUNT}/{BRIDGE_SCRIPT}",
            "--unix",
            f"{BRIDGE_MOUNT}/{SOCKET_NAME}",
            "--port",
            str(self.settings.port),
            "--",
            *command,
        ]

    def config_and_socket(self) -> tuple[Path, Path]:
        if self.directory is None or self.config_path is None:
            raise RuntimeFailure("credential proxy has not been started")
        return self.config_path, self.directory / SOCKET_NAME


def start_credential_proxy(
    model: str | None = None, kind: str = "hermes"
) -> CredentialProxy:
    """Resolve the operator credential for the one-step proxy.

    The returned proxy is not started yet; the caller calls ``start()``
    (the kind is remembered, so ``start()`` renders the right config).
    """
    return CredentialProxy(load_settings(model, kind=kind), config_kind=kind)

