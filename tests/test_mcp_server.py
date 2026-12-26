"""Read-only MCP server over stdio (JSON-RPC 2.0)."""
from __future__ import annotations

import io
import json
import subprocess
import sys
from pathlib import Path

from factory.engine import init_run
from factory.mcp_server import TOOLS, serve

ROOT = Path(__file__).resolve().parent.parent
EXPECTED_TOOLS = [
    "factory_doctor",
    "factory_status",
    "factory_next",
    "factory_verify",
    "factory_reliability_check",
]
FORBIDDEN_TOOLS = [
    "gate_approve",
    "gate_reject",
    "accept_risk",
    "stage_reset",
    "task_reset",
    "quarantine_scan_approve",
]


def _serve_lines(lines, tmp_path):
    raw = "".join(
        (line if isinstance(line, str) else json.dumps(line)) + "\n" for line in lines
    )
    out = io.StringIO()
    serve(io.StringIO(raw), out, runs_root=str(tmp_path))
    return [json.loads(line) for line in out.getvalue().splitlines()]


def _call(msg_id, name, arguments=None):
    params = {"name": name}
    if arguments is not None:
        params["arguments"] = arguments
    return {"jsonrpc": "2.0", "id": msg_id, "method": "tools/call", "params": params}


def _payload(response):
    assert "result" in response, response
    return json.loads(response["result"]["content"][0]["text"])


def test_initialize_and_tools_list(tmp_path):
    responses = _serve_lines(
        [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "test", "version": "1.0"},
                },
            },
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        ],
        tmp_path,
    )
    assert len(responses) == 2  # the notification gets no response
    init = responses[0]["result"]
    assert init["protocolVersion"] == "2025-03-26"
    assert init["capabilities"] == {"tools": {}}
    assert init["serverInfo"]["name"] == "autonomous-sw-factory"
    assert init["serverInfo"]["version"]

    tools = responses[1]["result"]["tools"]
    assert [tool["name"] for tool in tools] == EXPECTED_TOOLS
    assert set(EXPECTED_TOOLS).isdisjoint(FORBIDDEN_TOOLS)
    for tool in tools:
        assert tool["description"]
        assert tool["inputSchema"]["type"] == "object"


def test_read_only_tools_return_envelopes(tmp_path):
    init_run("demo-01", "nano", root=tmp_path)
    responses = _serve_lines(
        [
            _call(1, "factory_status", {"run_id": "demo-01"}),
            _call(2, "factory_next", {"run_id": "demo-01"}),
            _call(3, "factory_reliability_check", {"run_id": "demo-01"}),
            _call(4, "factory_verify", {"run_id": "demo-01"}),
            _call(5, "factory_doctor"),
        ],
        tmp_path,
    )
    assert [r["id"] for r in responses] == [1, 2, 3, 4, 5]

    status = _payload(responses[0])
    assert status["ok"] is True
    assert status["details"]["run_id"] == "demo-01"
    assert status["details"]["current_stage"] == "s00_intake"

    order = _payload(responses[1])
    assert order["ok"] is True
    assert order["details"]["action"] == "produce"
    assert order["details"]["stage"] == "s00_intake"

    reliability = _payload(responses[2])
    assert reliability["ok"] is True
    assert reliability["details"]["overall_status"] == "PASS"

    verify = _payload(responses[3])
    assert verify["ok"] is False
    assert any("missing artifact" in error for error in verify["errors"])
    assert responses[3]["result"].get("isError") is True

    doctor = _payload(responses[4])
    assert set(doctor) == {"ok", "errors", "warnings", "details"}
    assert doctor["details"]["roles"] == 22


def test_mutating_tool_is_refused_and_run_is_untouched(tmp_path):
    init_run("demo-01", "nano", root=tmp_path)
    before = {
        path.relative_to(tmp_path).as_posix(): path.read_bytes()
        for path in tmp_path.rglob("*")
        if path.is_file()
    }
    responses = _serve_lines(
        [
            _call(
                1,
                "gate_approve",
                {
                    "run_id": "demo-01",
                    "gate": "gate_s00",
                    "approver": "human:mallory",
                },
            ),
            _call(2, "factory_status", {"run_id": "demo-01"}),
        ],
        tmp_path,
    )
    assert responses[0]["error"]["code"] == -32602
    assert "read-only" in responses[0]["error"]["message"]
    assert _payload(responses[1])["ok"] is True
    after = {
        path.relative_to(tmp_path).as_posix(): path.read_bytes()
        for path in tmp_path.rglob("*")
        if path.is_file()
    }
    assert after == before


def test_errors_do_not_stop_the_server(tmp_path):
    init_run("demo-01", "nano", root=tmp_path)
    responses = _serve_lines(
        [
            "not json at all",
            _call(1, "factory_status", {}),
            _call(2, "factory_status", {"run_id": "missing-run"}),
            _call(3, "factory_status", {"run_id": "demo-01"}),
            {"jsonrpc": "2.0", "id": 4, "method": "does/not/exist"},
        ],
        tmp_path,
    )
    assert responses[0]["error"]["code"] == -32700
    assert responses[0]["id"] is None
    assert responses[1]["result"]["isError"] is True
    assert _payload(responses[1])["ok"] is False
    assert responses[2]["result"]["isError"] is True
    assert _payload(responses[2])["ok"] is False
    assert _payload(responses[3])["ok"] is True
    assert responses[4]["error"]["code"] == -32601


def test_module_entrypoint_speaks_stdio():
    messages = [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2024-11-05", "capabilities": {}},
        },
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
    ]
    proc = subprocess.run(
        [sys.executable, "-m", "factory.mcp_server"],
        cwd=ROOT,
        input="".join(json.dumps(m) + "\n" for m in messages),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    lines = [json.loads(line) for line in proc.stdout.splitlines()]
    assert [line["id"] for line in lines] == [1, 2]
    assert len(lines[1]["result"]["tools"]) == len(TOOLS)
