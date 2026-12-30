from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from http.client import HTTPConnection
from typing import Any

import pytest

from clear.server import VerifierState, make_server


@pytest.fixture
def server() -> Iterator[tuple[str, int, VerifierState]]:
    state = VerifierState()
    httpd = make_server("127.0.0.1", 0, state)
    host, port = httpd.server_address[:2]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield str(host), int(port), state
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=2)


def _request(
    host: str,
    port: int,
    method: str,
    path: str,
    payload: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any] | None]:
    conn = HTTPConnection(host, port, timeout=5)
    body = None if payload is None else json.dumps(payload)
    headers = {"Content-Type": "application/json"} if body is not None else {}
    conn.request(method, path, body=body, headers=headers)
    response = conn.getresponse()
    raw = response.read()
    conn.close()
    parsed: dict[str, Any] | None
    if raw:
        loaded = json.loads(raw.decode("utf-8"))
        parsed = loaded if isinstance(loaded, dict) else {"value": loaded}
    else:
        parsed = None
    return response.status, parsed


def test_health(server: tuple[str, int, VerifierState]) -> None:
    host, port, _state = server
    status, payload = _request(host, port, "GET", "/v1/health")
    assert status == 200
    assert payload is not None
    assert payload["status"] == "ok"
    assert payload["service"] == "clear"


def test_verify_transfer_http(server: tuple[str, int, VerifierState]) -> None:
    host, port, _state = server
    status, payload = _request(
        host,
        port,
        "POST",
        "/v1/verify/transfer",
        {
            "proposal": {
                "request_id": "http_t1",
                "source_currency": "AUD",
                "transfer_currency": "AUD",
                "amount": "1250.00",
                "beneficiary_id": "ben_au_ops",
                "purpose": "supplier",
                "actor_id": "agent_treasury",
                "transfer_method": "LOCAL",
                "destination_account_number": "12750852",
                "destination_routing_value": "083064",
            }
        },
    )
    assert status == 200
    assert payload is not None
    assert payload["verdict"] == "ALLOW"
    assert len(payload["receipt_hash"]) == 64
    assert payload["ledger_delta"]["conserved"] is True


def test_verify_sweep_http(server: tuple[str, int, VerifierState]) -> None:
    host, port, _state = server
    status, payload = _request(
        host,
        port,
        "POST",
        "/v1/verify/sweep",
        {
            "sweep": {
                "request_id": "http_s1",
                "source_entity_id": "opco_au",
                "dest_entity_id": "holdco",
                "source_currency": "AUD",
                "dest_currency": "AUD",
                "amount": "2500.00",
                "purpose": "CASH_SWEEP",
                "actor_id": "agent_treasury",
            }
        },
    )
    assert status == 200
    assert payload is not None
    assert payload["verdict"] == "ALLOW"
    assert payload["ledger_delta"]["conserved"] is True


def test_http_rejects_float_amount(server: tuple[str, int, VerifierState]) -> None:
    host, port, _state = server
    conn = HTTPConnection(host, port, timeout=5)
    body = (
        '{"proposal":{"request_id":"http_float","source_currency":"AUD",'
        '"transfer_currency":"AUD","amount":12.5,"beneficiary_id":"ben_au_ops",'
        '"actor_id":"agent_treasury","transfer_method":"LOCAL"}}'
    )
    conn.request(
        "POST",
        "/v1/verify/transfer",
        body=body,
        headers={"Content-Type": "application/json"},
    )
    response = conn.getresponse()
    raw = json.loads(response.read().decode("utf-8"))
    conn.close()
    assert response.status == 400
    assert "float" in raw["error"]


def test_mcp_tools_and_calls(server: tuple[str, int, VerifierState]) -> None:
    host, port, _state = server
    status, listed = _request(
        host,
        port,
        "POST",
        "/mcp",
        {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
    )
    assert status == 200
    assert listed is not None
    names = {tool["name"] for tool in listed["result"]["tools"]}
    assert names == {"verify_transfer", "verify_intercompany_sweep"}

    status, transfer = _request(
        host,
        port,
        "POST",
        "/mcp",
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "verify_transfer",
                "arguments": {
                    "request_id": "mcp_t1",
                    "source_currency": "AUD",
                    "transfer_currency": "AUD",
                    "amount": "80.00",
                    "beneficiary_id": "ben_au_ops",
                    "actor_id": "agent_treasury",
                    "transfer_method": "LOCAL",
                },
            },
        },
    )
    assert status == 200
    assert transfer is not None
    structured = transfer["result"]["structuredContent"]
    assert structured["verdict"] == "ALLOW"
    assert len(structured["receipt_hash"]) == 64

    status, sweep = _request(
        host,
        port,
        "POST",
        "/mcp",
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "verify_intercompany_sweep",
                "arguments": {
                    "request_id": "mcp_s1",
                    "source_entity_id": "opco_au",
                    "dest_entity_id": "holdco",
                    "source_currency": "AUD",
                    "dest_currency": "AUD",
                    "amount": "46000.00",
                    "purpose": "CASH_SWEEP",
                    "actor_id": "agent_treasury",
                },
            },
        },
    )
    assert status == 200
    assert sweep is not None
    assert sweep["result"]["structuredContent"]["verdict"] == "DENY"


def test_mcp_initialize(server: tuple[str, int, VerifierState]) -> None:
    host, port, _state = server
    status, payload = _request(
        host,
        port,
        "POST",
        "/mcp",
        {
            "jsonrpc": "2.0",
            "id": 9,
            "method": "initialize",
            "params": {"protocolVersion": "2024-11-05", "capabilities": {}},
        },
    )
    assert status == 200
    assert payload is not None
    assert payload["result"]["serverInfo"]["name"] == "clear"
