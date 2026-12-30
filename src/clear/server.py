"""Stdlib HTTP and MCP-compatible verification server.

POST /v1/verify/transfer, POST /v1/verify/sweep, GET /v1/health, and
POST /mcp (JSON-RPC 2.0). Amounts must be JSON strings or integers; floats
are rejected. Receipts are canonical SHA-256 digests.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Mapping
from datetime import UTC, datetime
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlparse

from clear import __version__
from clear.canonical import canonicalize
from clear.fixtures import (
    T0,
    default_beneficiaries,
    default_holdco_group,
    default_holdco_policy,
    default_ledger,
    default_policy,
    default_quotes,
)
from clear.holdco import (
    HoldcoGroup,
    HoldcoPolicy,
    IntercompanySweep,
    SweepPurpose,
    apply_sweep,
    verify_sweep,
)
from clear.money import MoneyError, require_decimal
from clear.schemas import (
    PaymentMethod,
    TransferProposal,
    TreasuryPolicy,
    VerificationReceipt,
    WalletLedger,
)
from clear.verifier import apply_receipt, verify_transfer

JSONRPC_PARSE_ERROR = -32700
JSONRPC_INVALID_REQUEST = -32600
JSONRPC_METHOD_NOT_FOUND = -32601
JSONRPC_INVALID_PARAMS = -32602
JSONRPC_INTERNAL_ERROR = -32603

MCP_PROTOCOL_VERSION = "2024-11-05"


class RequestError(ValueError):
    """Client payload cannot be decoded under clear's Decimal rules."""


def _reject_float(value: str) -> Decimal:
    raise RequestError(f"JSON floats are not permitted: {value}")


def parse_json_body(raw: bytes) -> Any:
    if not raw:
        raise RequestError("empty body")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise RequestError("body must be UTF-8") from exc
    try:
        return json.loads(text, parse_float=_reject_float)
    except RequestError:
        raise
    except json.JSONDecodeError as exc:
        raise RequestError(f"invalid JSON: {exc.msg}") from exc


def _require_mapping(value: object, field: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise RequestError(f"{field} must be an object")
    return value


def _require_str(payload: Mapping[str, Any], field: str) -> str:
    value = payload.get(field)
    if not isinstance(value, str):
        raise RequestError(f"{field} must be a string")
    return value


def _optional_str(payload: Mapping[str, Any], field: str) -> str | None:
    value = payload.get(field)
    if value is None:
        return None
    if not isinstance(value, str):
        raise RequestError(f"{field} must be a string")
    return value


def _parse_datetime(value: object, field: str) -> datetime:
    if not isinstance(value, str):
        raise RequestError(f"{field} must be an ISO-8601 string")
    text = value.replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise RequestError(f"{field} is not a valid datetime") from exc
    if parsed.tzinfo is None:
        raise RequestError(f"{field} must be timezone-aware")
    return parsed.astimezone(UTC)


def _parse_amount(value: object, field: str) -> Decimal:
    if isinstance(value, float):
        raise RequestError(f"{field} must be Decimal, not float")
    try:
        return require_decimal(value, field)
    except MoneyError as exc:
        raise RequestError(str(exc)) from exc


def parse_transfer_proposal(payload: Mapping[str, Any]) -> TransferProposal:
    method_raw = payload.get("transfer_method", "LOCAL")
    if not isinstance(method_raw, str):
        raise RequestError("transfer_method must be a string")
    try:
        method = PaymentMethod(method_raw)
    except ValueError as exc:
        raise RequestError(f"unknown transfer_method {method_raw!r}") from exc
    created = payload.get("created_at")
    created_at = T0 if created is None else _parse_datetime(created, "created_at")
    return TransferProposal(
        request_id=_require_str(payload, "request_id"),
        source_currency=_require_str(payload, "source_currency"),
        transfer_currency=_require_str(payload, "transfer_currency"),
        amount=_parse_amount(payload.get("amount"), "amount"),
        beneficiary_id=_require_str(payload, "beneficiary_id"),
        purpose=str(payload.get("purpose", "supplier")),
        actor_id=_require_str(payload, "actor_id")
        if "actor_id" in payload
        else "agent_treasury",
        created_at=created_at,
        transfer_method=method,
        quote_id=_optional_str(payload, "quote_id"),
        destination_iban=_optional_str(payload, "destination_iban"),
        destination_account_number=_optional_str(
            payload, "destination_account_number"
        ),
        destination_routing_value=_optional_str(
            payload, "destination_routing_value"
        ),
    )


def parse_sweep(payload: Mapping[str, Any]) -> IntercompanySweep:
    purpose_raw = payload.get("purpose", SweepPurpose.CASH_SWEEP.value)
    if not isinstance(purpose_raw, str):
        raise RequestError("purpose must be a string")
    try:
        purpose = SweepPurpose(purpose_raw)
    except ValueError as exc:
        raise RequestError(f"unknown purpose {purpose_raw!r}") from exc
    created = payload.get("created_at")
    created_at = T0 if created is None else _parse_datetime(created, "created_at")
    actor = payload.get("actor_id", "agent_treasury")
    if not isinstance(actor, str):
        raise RequestError("actor_id must be a string")
    return IntercompanySweep(
        request_id=_require_str(payload, "request_id"),
        source_entity_id=_require_str(payload, "source_entity_id"),
        dest_entity_id=_require_str(payload, "dest_entity_id"),
        source_currency=_require_str(payload, "source_currency"),
        dest_currency=_require_str(payload, "dest_currency"),
        amount=_parse_amount(payload.get("amount"), "amount"),
        purpose=purpose,
        actor_id=actor,
        created_at=created_at,
        quote_id=_optional_str(payload, "quote_id"),
    )


def receipt_payload(receipt: VerificationReceipt) -> dict[str, Any]:
    canonical = canonicalize(receipt.to_canonical())
    if not isinstance(canonical, dict):
        raise TypeError("receipt canonical form must be an object")
    canonical["receipt_hash"] = receipt.receipt_hash
    return canonical


class VerifierState:
    """In-memory fixtures used by the live server."""

    def __init__(self, now: datetime = T0) -> None:
        self.now = now
        self.lock = threading.Lock()
        self.ledger: WalletLedger = default_ledger()
        self.policy: TreasuryPolicy = default_policy()
        self.beneficiaries = default_beneficiaries()
        self.quotes = default_quotes(now)
        self.group: HoldcoGroup = default_holdco_group()
        self.holdco_policy: HoldcoPolicy = default_holdco_policy()

    def reset(self) -> None:
        with self.lock:
            self.ledger = default_ledger()
            self.group = default_holdco_group()
            self.quotes = default_quotes(self.now)


def _now_from(payload: Mapping[str, Any], default: datetime) -> datetime:
    if "now" not in payload or payload["now"] is None:
        return default
    return _parse_datetime(payload["now"], "now")


def _apply_flag(payload: Mapping[str, Any]) -> bool:
    value = payload.get("apply", False)
    if isinstance(value, bool):
        return value
    raise RequestError("apply must be a boolean")


def verify_transfer_request(
    state: VerifierState, payload: Mapping[str, Any]
) -> dict[str, Any]:
    body = payload.get("proposal", payload)
    proposal = parse_transfer_proposal(_require_mapping(body, "proposal"))
    now = _now_from(payload, state.now)
    apply = _apply_flag(payload)
    with state.lock:
        receipt = verify_transfer(
            proposal,
            state.ledger,
            state.policy,
            state.beneficiaries,
            state.quotes,
            now,
        )
        if apply:
            apply_receipt(state.ledger, proposal, receipt, state.policy, now)
    return receipt_payload(receipt)


def verify_sweep_request(
    state: VerifierState, payload: Mapping[str, Any]
) -> dict[str, Any]:
    body = payload.get("sweep", payload)
    sweep = parse_sweep(_require_mapping(body, "sweep"))
    now = _now_from(payload, state.now)
    apply = _apply_flag(payload)
    with state.lock:
        receipt = verify_sweep(
            sweep, state.group, state.holdco_policy, state.quotes, now
        )
        if apply:
            apply_sweep(state.group, sweep, receipt, state.holdco_policy, now)
    return receipt_payload(receipt)


def health_payload() -> dict[str, Any]:
    return {
        "service": "clear",
        "status": "ok",
        "version": __version__,
    }


def _tool_schema_transfer() -> dict[str, Any]:
    return {
        "name": "verify_transfer",
        "description": (
            "Verify an Airwallex-shaped payout proposal and return a "
            "deterministic SHA-256 receipt and LedgerDelta."
        ),
        "inputSchema": {
            "type": "object",
            "required": [
                "request_id",
                "source_currency",
                "transfer_currency",
                "amount",
                "beneficiary_id",
            ],
            "properties": {
                "request_id": {"type": "string"},
                "source_currency": {"type": "string"},
                "transfer_currency": {"type": "string"},
                "amount": {"type": "string"},
                "beneficiary_id": {"type": "string"},
                "purpose": {"type": "string"},
                "actor_id": {"type": "string"},
                "transfer_method": {"type": "string"},
                "quote_id": {"type": "string"},
                "apply": {"type": "boolean"},
            },
        },
    }


def _tool_schema_sweep() -> dict[str, Any]:
    return {
        "name": "verify_intercompany_sweep",
        "description": (
            "Verify a HoldCo / OpCo intercompany sweep and return a "
            "deterministic SHA-256 receipt and LedgerDelta."
        ),
        "inputSchema": {
            "type": "object",
            "required": [
                "request_id",
                "source_entity_id",
                "dest_entity_id",
                "source_currency",
                "dest_currency",
                "amount",
            ],
            "properties": {
                "request_id": {"type": "string"},
                "source_entity_id": {"type": "string"},
                "dest_entity_id": {"type": "string"},
                "source_currency": {"type": "string"},
                "dest_currency": {"type": "string"},
                "amount": {"type": "string"},
                "purpose": {"type": "string"},
                "actor_id": {"type": "string"},
                "quote_id": {"type": "string"},
                "apply": {"type": "boolean"},
            },
        },
    }


def _jsonrpc_error(
    rpc_id: object, code: int, message: str
) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": rpc_id,
        "error": {"code": code, "message": message},
    }


def _jsonrpc_result(rpc_id: object, result: object) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": rpc_id, "result": result}


def _mcp_tool_result(payload: dict[str, Any]) -> dict[str, Any]:
    text = json.dumps(payload, ensure_ascii=True, separators=(",", ":"), sort_keys=True)
    return {
        "content": [{"type": "text", "text": text}],
        "structuredContent": payload,
        "isError": False,
    }


def handle_mcp(state: VerifierState, message: object) -> dict[str, Any] | None:
    if not isinstance(message, dict):
        return _jsonrpc_error(
            None, JSONRPC_INVALID_REQUEST, "request must be an object"
        )
    rpc_id = message.get("id")
    if message.get("jsonrpc") != "2.0":
        return _jsonrpc_error(rpc_id, JSONRPC_INVALID_REQUEST, "jsonrpc must be 2.0")
    method = message.get("method")
    if not isinstance(method, str):
        return _jsonrpc_error(rpc_id, JSONRPC_INVALID_REQUEST, "method is required")
    params = message.get("params", {})
    if params is None:
        params = {}
    if not isinstance(params, dict):
        return _jsonrpc_error(
            rpc_id, JSONRPC_INVALID_PARAMS, "params must be an object"
        )

    if method == "initialize":
        return _jsonrpc_result(
            rpc_id,
            {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "clear", "version": __version__},
            },
        )
    if method == "notifications/initialized":
        return None
    if method == "ping":
        return _jsonrpc_result(rpc_id, {})
    if method == "tools/list":
        return _jsonrpc_result(
            rpc_id,
            {"tools": [_tool_schema_transfer(), _tool_schema_sweep()]},
        )
    if method == "tools/call":
        name = params.get("name")
        arguments = params.get("arguments", {})
        if not isinstance(name, str):
            return _jsonrpc_error(
                rpc_id, JSONRPC_INVALID_PARAMS, "tools/call requires name"
            )
        if not isinstance(arguments, dict):
            return _jsonrpc_error(
                rpc_id, JSONRPC_INVALID_PARAMS, "arguments must be an object"
            )
        try:
            if name == "verify_transfer":
                result = verify_transfer_request(state, arguments)
            elif name == "verify_intercompany_sweep":
                result = verify_sweep_request(state, arguments)
            else:
                return _jsonrpc_error(
                    rpc_id, JSONRPC_METHOD_NOT_FOUND, f"unknown tool {name!r}"
                )
        except RequestError as exc:
            return _jsonrpc_error(rpc_id, JSONRPC_INVALID_PARAMS, str(exc))
        return _jsonrpc_result(rpc_id, _mcp_tool_result(result))
    if method in {"verify_transfer", "verify_intercompany_sweep"}:
        try:
            if method == "verify_transfer":
                result = verify_transfer_request(state, params)
            else:
                result = verify_sweep_request(state, params)
        except RequestError as exc:
            return _jsonrpc_error(rpc_id, JSONRPC_INVALID_PARAMS, str(exc))
        return _jsonrpc_result(rpc_id, result)
    return _jsonrpc_error(
        rpc_id, JSONRPC_METHOD_NOT_FOUND, f"unknown method {method!r}"
    )


def make_handler(state: VerifierState) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: object) -> None:
            return

        def _send(self, status: int, payload: object) -> None:
            body = json.dumps(
                payload, ensure_ascii=True, separators=(",", ":"), sort_keys=True
            ).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _read_body(self) -> bytes:
            length_raw = self.headers.get("Content-Length", "0")
            try:
                length = int(length_raw)
            except ValueError as exc:
                raise RequestError("invalid Content-Length") from exc
            if length < 0 or length > 1_000_000:
                raise RequestError("body too large")
            return self.rfile.read(length) if length else b""

        def do_GET(self) -> None:
            path = urlparse(self.path).path
            if path == "/v1/health":
                self._send(200, health_payload())
                return
            self._send(404, {"error": "not found"})

        def do_POST(self) -> None:
            path = urlparse(self.path).path
            try:
                raw = self._read_body()
                parsed = parse_json_body(raw)
            except RequestError as exc:
                self._send(400, {"error": str(exc)})
                return
            try:
                if path == "/v1/verify/transfer":
                    payload = _require_mapping(parsed, "body")
                    self._send(200, verify_transfer_request(state, payload))
                    return
                if path == "/v1/verify/sweep":
                    payload = _require_mapping(parsed, "body")
                    self._send(200, verify_sweep_request(state, payload))
                    return
                if path == "/mcp":
                    response = handle_mcp(state, parsed)
                    if response is None:
                        self.send_response(204)
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    self._send(200, response)
                    return
            except RequestError as exc:
                self._send(400, {"error": str(exc)})
                return
            self._send(404, {"error": "not found"})

    return Handler


def make_server(
    host: str = "127.0.0.1",
    port: int = 8080,
    state: VerifierState | None = None,
) -> ThreadingHTTPServer:
    runtime = state if state is not None else VerifierState()
    return ThreadingHTTPServer((host, port), make_handler(runtime))


def serve(host: str = "127.0.0.1", port: int = 8080) -> None:
    httpd = make_server(host, port)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
