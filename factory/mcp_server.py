"""Read-only MCP server (stdio) for autonomous software factory.

The server speaks newline-delimited JSON-RPC 2.0 on stdin/stdout and exposes
only five read-only tools: `factory_doctor`, `factory_status`, `factory_next`,
`factory_verify` and `factory_reliability_check`.  Mutating operations (gate
approval, risk acceptance, resets, quarantine approvals) are deliberately not
exposed: the trust boundary of the factory stays in the CLI where HMAC tokens
and human approvers are checked.

Run without a daemon::

    python -m factory.mcp_server [--runs-root PATH]

Every tool result is JSON text with the diagnostics envelope
``{"ok": bool, "errors": list[str], "warnings": list[str], "details": dict}``.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any, TextIO

from . import __version__
from .checkpoint import checkpoint_state, verify_checkpoint
from .cli.commands.doctor import collect_doctor_report
from .engine import next_action, status_summary
from .errors import FactoryError
from .paths import run_dir as safe_run_dir
from .reliability import reliability_check
from .verify import rerecord_summary, verify_run

PROTOCOL_VERSION = "2024-11-05"
SERVER_NAME = "autonomous-sw-factory"
MAX_MESSAGE_BYTES = 1024 * 1024  # 1 MiB per JSON-RPC message line


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"non-finite JSON number {token!r} is not allowed")

_RUN_ID_SCHEMA = {
    "type": "string",
    "description": "Run id (lowercase letters, digits, hyphens)",
}
_RUNS_ROOT_SCHEMA = {
    "type": "string",
    "description": "Runs root directory (default: FACTORY_RUNS_ROOT or ./runs)",
}


def _envelope(
    ok: bool,
    *,
    errors: list[str] | None = None,
    warnings: list[str] | None = None,
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "ok": bool(ok),
        "errors": list(errors or []),
        "warnings": list(warnings or []),
        "details": dict(details or {}),
    }


def _require_run_id(arguments: dict[str, Any]) -> str:
    value = arguments.get("run_id")
    if not isinstance(value, str) or not value:
        raise ValueError("run_id is required and must be a string")
    return value


def _allowed_runs_root(default: str | None) -> Path:
    """The server's trust anchor: --runs-root, FACTORY_RUNS_ROOT or ./runs.

    It is computed even when --runs-root was not given, so a client-supplied
    `runs_root` can never escape the directory the server was started for.
    """
    raw = default or os.environ.get("FACTORY_RUNS_ROOT") or "./runs"
    return Path(raw).expanduser().resolve()


def _reject_symlinks_between(allowed_root: Path, candidate: Path) -> None:
    """Refuse any symlink component below the server's anchor.

    The anchor itself may live under an OS symlink (macOS `/tmp` ->
    `/private/tmp`): compare both the lexical and the resolved form, and
    inspect components only after the point where the path reaches the
    configured anchor.
    """
    absolute = Path(os.path.abspath(candidate))
    parts = absolute.parts
    anchor_index = 0
    found = False
    for index in range(1, len(parts) + 1):
        prefix = Path(*parts[:index])
        try:
            if prefix.resolve() == allowed_root:
                anchor_index = index
                found = True
                break
        except OSError:
            continue
    if not found:
        raise ValueError("runs_root must stay within the server's configured --runs-root")
    current = Path(*parts[:anchor_index]) if anchor_index else Path(absolute.anchor)
    for part in parts[anchor_index:]:
        current = current / part
        if current.is_symlink():
            raise ValueError(f"runs_root must not contain a symlink: {current}")
    resolved = absolute.resolve()
    if resolved != allowed_root and allowed_root not in resolved.parents:
        raise ValueError("runs_root must stay within the server's configured --runs-root")


def _runs_root(arguments: dict[str, Any], default: str | None) -> str:
    allowed_root = _allowed_runs_root(default)
    value = arguments.get("runs_root")
    if value is None:
        return str(allowed_root)
    if not isinstance(value, str) or not value.strip():
        raise ValueError("runs_root must be a non-empty string")
    candidate = Path(value).expanduser()
    if ".." in candidate.parts:
        raise ValueError("runs_root must not contain '..'")
    if candidate.is_symlink():
        raise ValueError("runs_root must not be a symlink")
    _reject_symlinks_between(allowed_root, candidate)
    resolved = candidate.resolve()
    if not resolved.is_relative_to(allowed_root):
        raise ValueError("runs_root must stay within the server's configured --runs-root")
    return str(resolved)


def _tool_doctor(arguments: dict[str, Any], runs_root: str | None) -> dict[str, Any]:
    del arguments, runs_root  # doctor has no per-run arguments
    return collect_doctor_report()


def _tool_status(arguments: dict[str, Any], runs_root: str | None) -> dict[str, Any]:
    summary = status_summary(
        _require_run_id(arguments), root=_runs_root(arguments, runs_root)
    )
    return _envelope(True, details=summary)


def _tool_next(arguments: dict[str, Any], runs_root: str | None) -> dict[str, Any]:
    order = next_action(_require_run_id(arguments), root=_runs_root(arguments, runs_root))
    blocked = order.get("action") == "blocked"
    errors = [str(order.get("instructions", "next work order is blocked"))] if blocked else []
    return _envelope(not blocked, errors=errors, details=order)


def _tool_verify(arguments: dict[str, Any], runs_root: str | None) -> dict[str, Any]:
    run_id = _require_run_id(arguments)
    stage = arguments.get("stage")
    if stage is not None and not isinstance(stage, str):
        raise ValueError("stage must be a string")
    require_gate = arguments.get("require_gate", False)
    run_dir = safe_run_dir(run_id, _runs_root(arguments, runs_root))
    errors = verify_run(run_dir, stage, require_gate=require_gate)
    errors.extend(verify_checkpoint(run_dir))
    try:
        status = checkpoint_state(run_dir)
    except (FactoryError, OSError) as exc:
        status = {"status": "error", "error": str(exc)}
    rerecords = rerecord_summary(run_dir)
    details = {
        "run_id": run_id,
        "stage": stage,
        "checkpoint": status,
        "re_records": rerecords,
    }
    return _envelope(not errors, errors=errors, details=details)


def _tool_reliability(arguments: dict[str, Any], runs_root: str | None) -> dict[str, Any]:
    result = reliability_check(
        _require_run_id(arguments), root=_runs_root(arguments, runs_root)
    )
    errors: list[str] = []
    warnings: list[str] = []
    for check in result.get("checks", []):
        if check.get("status") == "FAIL":
            errors.append(f"{check.get('name')}: {check.get('details')}")
        elif check.get("status") == "WARN":
            warnings.append(f"{check.get('name')}: {check.get('details')}")
    return _envelope(result.get("overall_status") == "PASS", errors=errors, warnings=warnings, details=result)


def _schema(
    properties: dict[str, Any], required: list[str] | None = None
) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": list(required or []),
        "additionalProperties": False,
    }


TOOLS: list[dict[str, Any]] = [
    {
        "name": "factory_doctor",
        "description": "Validate configuration, roles, schemas, templates and pipeline (read-only).",
        "inputSchema": _schema({}),
    },
    {
        "name": "factory_status",
        "description": "Show run state: stage, gates, tasks, journal stats (read-only).",
        "inputSchema": _schema(
            {"run_id": _RUN_ID_SCHEMA, "runs_root": _RUNS_ROOT_SCHEMA},
            ["run_id"],
        ),
    },
    {
        "name": "factory_next",
        "description": "Return the next work order for a run as JSON (read-only).",
        "inputSchema": _schema(
            {"run_id": _RUN_ID_SCHEMA, "runs_root": _RUNS_ROOT_SCHEMA},
            ["run_id"],
        ),
    },
    {
        "name": "factory_verify",
        "description": "Run deterministic verification and checkpoint checks for a run (read-only).",
        "inputSchema": _schema(
            {
                "run_id": _RUN_ID_SCHEMA,
                "stage": {"type": "string", "description": "Stage id to verify (default: current)"},
                "require_gate": {"type": "boolean", "description": "Require an approved gate"},
                "runs_root": _RUNS_ROOT_SCHEMA,
            },
            ["run_id"],
        ),
    },
    {
        "name": "factory_reliability_check",
        "description": "Check journal hash chain, state anchor, artifacts and budget (read-only).",
        "inputSchema": _schema(
            {"run_id": _RUN_ID_SCHEMA, "runs_root": _RUNS_ROOT_SCHEMA},
            ["run_id"],
        ),
    },
]

# Only these names are callable; anything else — including every mutating CLI
# command — is rejected with JSON-RPC Invalid params.
_HANDLERS = {
    "factory_doctor": _tool_doctor,
    "factory_status": _tool_status,
    "factory_next": _tool_next,
    "factory_verify": _tool_verify,
    "factory_reliability_check": _tool_reliability,
}
_TOOL_SCHEMAS = {tool["name"]: tool["inputSchema"] for tool in TOOLS}


def _validate_tool_arguments(name: str, arguments: dict[str, Any]) -> None:
    """Enforce the advertised schema: no extra keys, exact JSON types."""
    schema = _TOOL_SCHEMAS[name]
    properties = schema.get("properties") or {}
    unknown = sorted(set(arguments) - set(properties))
    if unknown:
        raise ValueError(
            f"unknown argument(s) for {name}: {', '.join(unknown)}"
        )
    for required in schema.get("required") or []:
        if required not in arguments:
            raise ValueError(f"missing required argument for {name}: {required}")
    for key, value in arguments.items():
        expected = (properties.get(key) or {}).get("type")
        if expected == "boolean" and not isinstance(value, bool):
            raise ValueError(f"argument {key!r} must be a boolean")
        if expected == "string" and not isinstance(value, str):
            raise ValueError(f"argument {key!r} must be a string")


class _ProtocolError(Exception):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _error_response(msg_id: Any, code: int, message: str) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": msg_id,
        "error": {"code": code, "message": message},
    }


def _call_tool(name: str, arguments: dict[str, Any], runs_root: str | None) -> dict[str, Any]:
    handler = _HANDLERS.get(name)
    if handler is None:
        raise _ProtocolError(-32602, f"unknown tool: {name} (this server is read-only)")
    try:
        _validate_tool_arguments(name, arguments)
        return handler(arguments, runs_root)
    except (FactoryError, ValueError) as exc:
        return _envelope(False, errors=[str(exc)])
    except Exception as exc:
        # Do not leak raw internal paths or trace details from unexpected errors.
        return _envelope(False, errors=[f"internal error ({type(exc).__name__})"])


def handle_message(message: Any, runs_root: str | None = None) -> dict[str, Any] | None:  # noqa: C901
    """Handle one JSON-RPC message; returns the response or None for notifications."""
    if not isinstance(message, dict):
        return _error_response(None, -32600, "Invalid Request")
    msg_id = message.get("id")
    method = message.get("method")
    if "id" not in message:
        # Notifications (`notifications/initialized`, `notifications/cancelled`)
        # never get a response, and this read-only server has nothing to run.
        return None
    if not isinstance(method, str) or not method:
        return _error_response(msg_id, -32600, "Invalid Request")
    if method == "initialize":
        params = message.get("params")
        version = params.get("protocolVersion") if isinstance(params, dict) else None
        if not isinstance(version, str) or not version:
            version = PROTOCOL_VERSION
        result: dict[str, Any] = {
            "protocolVersion": version,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": SERVER_NAME, "version": __version__},
        }
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        params = message.get("params")
        if not isinstance(params, dict):
            return _error_response(msg_id, -32602, "params must be an object")
        name = params.get("name")
        raw_args = params.get("arguments")
        arguments = {} if raw_args is None else raw_args
        if not isinstance(name, str) or not name:
            return _error_response(msg_id, -32602, "tool name is required")
        if not isinstance(arguments, dict):
            return _error_response(msg_id, -32602, "arguments must be an object")
        try:
            payload = _call_tool(name, arguments, runs_root)
        except _ProtocolError as exc:
            return _error_response(msg_id, exc.code, exc.message)
        result = {
            "content": [
                {
                    "type": "text",
                    "text": json.dumps(payload, ensure_ascii=False, allow_nan=False),
                }
            ]
        }
        if payload.get("ok") is False:
            result["isError"] = True
    else:
        return _error_response(msg_id, -32601, f"Method not found: {method}")
    return {"jsonrpc": "2.0", "id": msg_id, "result": result}


def _read_limited_line(stream_in: TextIO) -> tuple[str | None, bool]:  # noqa: C901
    """Read one newline-delimited frame bounded by bytes, not characters.

    A `TextIOWrapper.readline(n)` limits characters, so four-byte UTF-8
    input can buffer 4x the limit.  Prefer the underlying binary buffer;
    pure `StringIO`/`BytesIO` test streams fall back to a byte-counted loop.
    """
    buffer = getattr(stream_in, "buffer", None)
    if buffer is not None and hasattr(buffer, "readline"):
        raw_bytes = buffer.readline(MAX_MESSAGE_BYTES + 1)
        if not raw_bytes:
            return None, False
        if raw_bytes.endswith(b"\n"):
            return raw_bytes.decode("utf-8"), False
        if len(raw_bytes) <= MAX_MESSAGE_BYTES:
            return raw_bytes.decode("utf-8"), False
        while True:
            chunk = buffer.readline(MAX_MESSAGE_BYTES + 1)
            if not chunk or chunk.endswith(b"\n"):
                break
        return "", True
    chunks: list[Any] = []
    total = 0
    while True:
        chunk = stream_in.readline(65536)
        if not chunk:
            break
        chunks.append(chunk)
        if isinstance(chunk, bytes):
            total += len(chunk)
            terminator = b"\n"
        else:
            total += len(chunk.encode("utf-8"))
            terminator = "\n"
        if chunk.endswith(terminator):
            break
        if total > MAX_MESSAGE_BYTES + 1:
            while True:
                rest = stream_in.readline(65536)
                if not rest:
                    break
                terminator_rest = b"\n" if isinstance(rest, bytes) else "\n"
                if rest.endswith(terminator_rest):
                    break
            return "", True
    if not chunks:
        return None, False
    if isinstance(chunks[0], bytes):
        data = b"".join(chunks)
        content = data[:-1] if data.endswith(b"\n") else data
        if len(content) > MAX_MESSAGE_BYTES:
            return "", True
        return data.decode("utf-8"), False
    text = "".join(chunks)
    content_text = text[:-1] if text.endswith("\n") else text
    if len(content_text.encode("utf-8")) > MAX_MESSAGE_BYTES:
        return "", True
    return text, False


def serve(stream_in: TextIO, stream_out: TextIO, *, runs_root: str | None = None) -> None:
    """Read newline-delimited JSON-RPC messages until EOF; never die on bad input."""
    while True:
        response: dict[str, Any] | None
        try:
            raw, oversized = _read_limited_line(stream_in)
        except UnicodeDecodeError as exc:
            response = _error_response(
                None, -32700, f"Parse error: invalid UTF-8: {exc.reason}"
            )
            stream_out.write(
                json.dumps(response, ensure_ascii=False, allow_nan=False) + "\n"
            )
            stream_out.flush()
            continue
        if raw is None:
            break
        if not oversized and len(raw.encode("utf-8")) > MAX_MESSAGE_BYTES:
            oversized = True
        if oversized:
            response = _error_response(
                None, -32700, f"Parse error: message exceeds {MAX_MESSAGE_BYTES} bytes"
            )
            stream_out.write(
                json.dumps(response, ensure_ascii=False, allow_nan=False) + "\n"
            )
            stream_out.flush()
            continue
        line = raw.strip()
        if not line:
            continue
        try:
            message = json.loads(line, parse_constant=_reject_json_constant)
        except json.JSONDecodeError as exc:
            response = _error_response(None, -32700, f"Parse error: {exc.msg}")
        except ValueError as exc:
            response = _error_response(None, -32700, f"Parse error: {exc}")
        else:
            try:
                response = handle_message(message, runs_root)
            except Exception as exc:  # pragma: no cover - defensive net
                msg_id = message.get("id") if isinstance(message, dict) else None
                response = _error_response(
                    msg_id, -32603, f"Internal error ({type(exc).__name__})"
                )
        if response is not None:
            stream_out.write(
                json.dumps(response, ensure_ascii=False, allow_nan=False) + "\n"
            )
            stream_out.flush()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m factory.mcp_server",
        description="Read-only MCP server (stdio) for autonomous software factory.",
    )
    parser.add_argument(
        "--runs-root",
        default=None,
        help="default runs root for tools that do not pass runs_root",
    )
    args = parser.parse_args(argv)
    for stream in (sys.stdin, sys.stdout):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:  # noqa: SIM105
                reconfigure(encoding="utf-8")
            except (OSError, ValueError):  # pragma: no cover - exotic stream
                pass
    try:
        serve(sys.stdin, sys.stdout, runs_root=args.runs_root)
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":  # pragma: no cover - exercised via subprocess
    raise SystemExit(main())
