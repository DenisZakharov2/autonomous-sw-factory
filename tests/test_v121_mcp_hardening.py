"""Regression tests for v1.2.1 MCP server hardening."""
from __future__ import annotations

import io
import json
from pathlib import Path

import pytest

from factory import mcp_server
from factory.mcp_server import MAX_MESSAGE_BYTES, TOOLS, handle_message, serve


def test_mcp_rejects_escaping_and_symlink_runs_root(tmp_path: Path) -> None:
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    resp = handle_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "factory_status",
                "arguments": {"run_id": "demo", "runs_root": str(outside)},
            },
        },
        runs_root=str(allowed),
    )
    assert resp is not None
    payload = json.loads(resp["result"]["content"][0]["text"])
    assert payload["ok"] is False
    assert resp["result"]["isError"] is True
    assert "configured --runs-root" in payload["errors"][0]

    link = allowed / "linked"
    try:
        link.symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks unavailable")
    resp_link = handle_message(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "factory_status",
                "arguments": {"run_id": "demo", "runs_root": str(link)},
            },
        },
        runs_root=str(allowed),
    )
    assert resp_link is not None
    payload_link = json.loads(resp_link["result"]["content"][0]["text"])
    assert payload_link["ok"] is False
    assert "symlink" in payload_link["errors"][0]


@pytest.mark.parametrize("bad_args", [[], False, 0, ""])
def test_mcp_rejects_non_object_arguments(bad_args: object) -> None:
    resp = handle_message(
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "factory_doctor", "arguments": bad_args},
        }
    )
    assert resp is not None
    assert "error" in resp
    assert resp["error"]["code"] == -32602


def test_mcp_sanitizes_unexpected_exception(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(_arguments: dict, _runs_root: str | None) -> dict:
        raise RuntimeError("/secret/internal/path/token.pem")

    monkeypatch.setitem(mcp_server._HANDLERS, "factory_doctor", boom)
    resp = handle_message(
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "factory_doctor", "arguments": {}},
        }
    )
    assert resp is not None
    payload = json.loads(resp["result"]["content"][0]["text"])
    assert payload["ok"] is False
    assert "/secret/internal/path" not in payload["errors"][0]
    assert "RuntimeError" in payload["errors"][0]


def test_mcp_rejects_oversized_line_and_recovers() -> None:
    oversized = "x" * (MAX_MESSAGE_BYTES + 100) + "\n"
    ping = json.dumps({"jsonrpc": "2.0", "id": 5, "method": "ping"}) + "\n"
    out = io.StringIO()
    serve(io.StringIO(oversized + ping), out)
    responses = [json.loads(line) for line in out.getvalue().splitlines()]
    assert len(responses) == 2
    assert responses[0]["error"]["code"] == -32700
    assert "exceeds" in responses[0]["error"]["message"]
    assert responses[1] == {"jsonrpc": "2.0", "id": 5, "result": {}}


def test_mcp_schemas_disallow_additional_properties() -> None:
    for tool in TOOLS:
        assert tool["inputSchema"].get("additionalProperties") is False
