"""End-to-end live local HTTP mock server sync tests.

Starts a real ``http.server.ThreadingHTTPServer`` bound to ``127.0.0.1:0`` that
verifies canonical Paymos HMAC-SHA256 ``Authorization`` and ``X-Request-Timestamp``
headers on EVERY incoming HTTP request over the wire, enforces Payment (``pk_``)
vs Payout (``rk_``) key separation, serves multi-page cursor & feed responses,
and exercises:
- retry/backoff on HTTP 429 and 503 with fresh HMAC re-signing,
- HTTP 302 redirect rejection,
- non-adjacent cursor cycle detection,
- incremental lookback windows on mutable streams (invoices, refunds, withdrawals),
- persistent monotonic feed cursors on payment_channel_deposits across syncs,
- out-of-order confirmed_at preservation on payment_channel_deposits,
- empty-page and non-empty-page blocked feed warning surfacing, and
- transparent single-retry recovery from 400 pagination_cursor_invalid.
"""

from __future__ import annotations

import hmac
import io
import json
import logging
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from singer_sdk.exceptions import FatalAPIError

from tap_paymos.auth import authorization_header
from tap_paymos.tap import TapPaymos

PAYMENT_KEY = "pk_test_mock_key"
PAYMENT_SECRET = "sk_test_payment_secret"
PAYOUT_KEY = "rk_test_mock_key"
PAYOUT_SECRET = "sk_test_payout_secret"

EVM_ADDR_1 = "0x1111111111111111111111111111111111111111"
EVM_ADDR_2 = "0x2222222222222222222222222222222222222222"
EVM_ADDR_3 = "0x3333333333333333333333333333333333333333"
TON_ADDR_FRIENDLY = "UQDKbjIcfM6ezt8KjKJJLshZJJSqX7XOA4ff-W72r5gqPuwA"

PAYMENT_ENDPOINTS = {
    "/v1/invoices",
    "/v1/refunds",
    "/v1/payment-channels",
    "/v1/payment-channel-deposits",
}
PAYOUT_ENDPOINTS = {
    "/v1/withdrawals",
    "/v1/balances",
}


class MockPaymosState:
    """Thread-safe fixture state and request recorder for the local mock server."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.requests: list[dict[str, Any]] = []
        self.inject_429_once_on: set[str] = set()
        self.inject_503_once_on: set[str] = set()
        self.inject_redirect_on: set[str] = set()
        self.inject_cursor_cycle_on: set[str] = set()
        self.inject_blocked_deposit: bool = False
        self.inject_blocked_empty_deposit: bool = False
        self.expired_feed_cursors: set[str] = set()
        self._injected_hits: dict[str, int] = {}

    def record(self, entry: dict[str, Any]) -> None:
        with self.lock:
            self.requests.append(entry)

    def should_inject_once(self, bucket: set[str], tag: str, path: str) -> bool:
        with self.lock:
            if path not in bucket:
                return False
            key = f"{tag}:{path}"
            if self._injected_hits.get(key, 0) > 0:
                return False
            self._injected_hits[key] = 1
            return True


def _make_handler(state: MockPaymosState) -> type[BaseHTTPRequestHandler]:
    class PaymosMockHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send_json(
            self,
            status: int,
            payload: Any,
            extra_headers: dict[str, str] | None = None,
        ) -> None:
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "private, no-store")
            for k, v in (extra_headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlsplit(self.path)
            path = parsed.path
            raw_query = f"?{parsed.query}" if parsed.query else ""
            qs = parse_qs(parsed.query, keep_blank_values=True)

            auth_header = self.headers.get("Authorization", "")
            ts_header = self.headers.get("X-Request-Timestamp", "")
            user_agent = self.headers.get("User-Agent", "")

            state.record(
                {
                    "method": "GET",
                    "path": path,
                    "raw_query": raw_query,
                    "params": qs,
                    "authorization": auth_header,
                    "timestamp": ts_header,
                    "user_agent": user_agent,
                }
            )

            # 1. Verify HMAC signature and key scope strictly on the wire
            if (
                not ts_header.isascii()
                or not ts_header.isdigit()
                or abs(int(time.time()) - int(ts_header)) > 300
            ):
                self._send_json(
                    401,
                    {
                        "type": "about:blank",
                        "title": "Unauthorized",
                        "status": 401,
                        "code": "timestamp_skew",
                        "detail": "Missing or skewed X-Request-Timestamp.",
                    },
                )
                return

            if path in PAYMENT_ENDPOINTS:
                expected_key, expected_secret = PAYMENT_KEY, PAYMENT_SECRET
                wrong_key = PAYOUT_KEY
                wrong_code = "payment_key_required"
            elif path in PAYOUT_ENDPOINTS:
                expected_key, expected_secret = PAYOUT_KEY, PAYOUT_SECRET
                wrong_key = PAYMENT_KEY
                wrong_code = "payout_key_required"
            else:
                self._send_json(404, {"code": "not_found", "detail": "Unknown route."})
                return

            if auth_header.startswith(f"HMAC-SHA256 {wrong_key}:"):
                self._send_json(
                    403,
                    {
                        "type": "about:blank",
                        "title": "Forbidden",
                        "status": 403,
                        "code": wrong_code,
                        "detail": "Wrong Paymos API key type for endpoint.",
                    },
                )
                return

            expected_auth = authorization_header(
                expected_key,
                expected_secret,
                ts_header,
                "GET",
                path,
                raw_query,
                "",
            )
            if not hmac.compare_digest(auth_header, expected_auth):
                self._send_json(
                    401,
                    {
                        "type": "about:blank",
                        "title": "Unauthorized",
                        "status": 401,
                        "code": "invalid_signature",
                        "detail": "HMAC-SHA256 signature mismatch.",
                    },
                )
                return

            # 2. Fault injection for resilience tests
            if path in state.inject_redirect_on:
                self.send_response(302)
                self.send_header("Location", "http://evil.example.invalid/steal-auth")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return

            if state.should_inject_once(state.inject_429_once_on, "429", path):
                self._send_json(
                    429,
                    {"code": "rate_limit_exceeded", "detail": "Slow down."},
                    extra_headers={"Retry-After": "0"},
                )
                return

            if state.should_inject_once(state.inject_503_once_on, "503", path):
                self._send_json(
                    503,
                    {"code": "temporarily_unavailable", "detail": "Try again."},
                    extra_headers={"Retry-After": "0"},
                )
                return

            cursor = qs.get("cursor", [None])[0]

            # 3. Cursor cycle injection test
            if path in state.inject_cursor_cycle_on:
                if cursor is None:
                    self._send_json(
                        200,
                        {
                            "items": [
                                {
                                    "invoice_id": "inv_cyc_1",
                                    "project_id": "prj_1",
                                    "external_order_id": "ord_cyc_1",
                                    "status": "paid",
                                    "is_final": True,
                                    "is_test": True,
                                    "amount": "10.00",
                                    "currency": "USDT",
                                    "created_at": 1700000100,
                                }
                            ],
                            "next_cursor": "cur_a",
                        },
                    )
                elif cursor == "cur_a":
                    self._send_json(
                        200,
                        {
                            "items": [
                                {
                                    "invoice_id": "inv_cyc_2",
                                    "project_id": "prj_1",
                                    "external_order_id": "ord_cyc_2",
                                    "status": "paid",
                                    "is_final": True,
                                    "is_test": True,
                                    "amount": "20.00",
                                    "currency": "USDT",
                                    "created_at": 1700000050,
                                }
                            ],
                            "next_cursor": "cur_b",
                        },
                    )
                else:
                    self._send_json(
                        200,
                        {
                            "items": [],
                            "next_cursor": "cur_a",
                        },
                    )
                return

            # 4. Normal multi-page fixtures for all 6 endpoints
            if path == "/v1/invoices":
                if cursor is None:
                    self._send_json(
                        200,
                        {
                            "items": [
                                {
                                    "invoice_id": "inv_2",
                                    "project_id": "prj_1",
                                    "external_order_id": "ord_2",
                                    "client_id": "cust_2",
                                    "status": "paid_over",
                                    "is_final": True,
                                    "is_test": True,
                                    "amount": "125.50",
                                    "currency": "USDC",
                                    "network": "ARBITRUM",
                                    "created_at": 1768480500,
                                    "completed_at": 1768480560,
                                },
                                {
                                    "invoice_id": "inv_1",
                                    "project_id": "prj_1",
                                    "external_order_id": "ord_1",
                                    "status": "paid",
                                    "is_final": True,
                                    "is_test": True,
                                    "amount": "47.00",
                                    "currency": "USDT",
                                    "network": "TRC20",
                                    "created_at": 1768480200,
                                    "completed_at": 1768480260,
                                },
                            ],
                            "next_cursor": "inv_page_2",
                        },
                    )
                else:
                    self._send_json(
                        200,
                        {
                            "items": [
                                {
                                    "invoice_id": "inv_0",
                                    "project_id": "prj_1",
                                    "external_order_id": "ord_0",
                                    "status": "expired",
                                    "is_final": True,
                                    "is_test": True,
                                    "amount": "19.99",
                                    "currency": "USD",
                                    "created_at": 1768480100,
                                    "expires_at": 1768483700,
                                    "paid_late_at": 1768484000,
                                }
                            ],
                            "next_cursor": None,
                        },
                    )
                return

            if path == "/v1/refunds":
                # Paymos /v1/refunds enforces RFC 3339 created_from if present
                created_from_vals = qs.get("created_from")
                if created_from_vals and not created_from_vals[0].endswith("Z"):
                    self._send_json(
                        400,
                        {
                            "code": "field_invalid_format",
                            "detail": "created_from must be an RFC 3339 timestamp with a timezone.",
                        },
                    )
                    return

                if cursor is None:
                    self._send_json(
                        200,
                        {
                            "items": [
                                {
                                    "withdrawal_id": "wdr_ref_2",
                                    "invoice_id": "inv_2",
                                    "mode": "overpayment",
                                    "external_order_id": "ref_ord_2",
                                    "status": "completed",
                                    "is_final": True,
                                    "is_test": True,
                                    "amount": "5.50",
                                    "fee": "0.10",
                                    "currency": "USDC",
                                    "network": "ARBITRUM",
                                    "destination_address": EVM_ADDR_1,
                                    "first_sender": EVM_ADDR_1,
                                    "tx_hash": "0xabc123",
                                    "explorer_url": "https://arbiscan.io/tx/0xabc123",
                                    "created_at": 1768480700,
                                    "completed_at": 1768480760,
                                    "type": "refund",
                                    "project_id": "prj_1",
                                }
                            ],
                            "next_cursor": "ref_page_2",
                        },
                    )
                else:
                    self._send_json(
                        200,
                        {
                            "items": [
                                {
                                    "withdrawal_id": "wdr_ref_1",
                                    "invoice_id": "inv_1",
                                    "mode": "full",
                                    "external_order_id": "ref_ord_1",
                                    "status": "created",
                                    "is_final": False,
                                    "is_test": True,
                                    "amount": "47.00",
                                    "currency": "USDT",
                                    "network": "TRC20",
                                    "destination_address": "TQn9Y2khEsLJW1ChVWFMSMeRDow5KcbLSE",
                                    "first_sender": "TQn9Y2khEsLJW1ChVWFMSMeRDow5KcbLSE",
                                    "created_at": 1768480600,
                                    "type": "refund",
                                    "project_id": "prj_1",
                                }
                            ],
                            "next_cursor": None,
                        },
                    )
                return

            if path == "/v1/payment-channels":
                # Paymos rejects unknown filters like created_from on /v1/payment-channels
                allowed_fields = {"limit", "cursor", "status", "external_id", "project_id"}
                unknown = set(qs.keys()) - allowed_fields
                if unknown:
                    self._send_json(
                        400,
                        {
                            "code": "query_parameter_unknown",
                            "detail": f"Unknown query parameters: {sorted(unknown)}",
                        },
                    )
                    return

                if cursor is None:
                    self._send_json(
                        200,
                        {
                            "items": [
                                {
                                    "id": "pch_2",
                                    "project_id": "prj_1",
                                    "external_id": "user-42",
                                    "status": "active",
                                    "is_accepting_payments": True,
                                    "is_fully_provisioned": True,
                                    "is_test": True,
                                    "applied_fee_percent": 1.0,
                                    "customer_fee_percent": 0,
                                    "networks": [
                                        {
                                            "network": "TRC20",
                                            "status": "active",
                                            "address": "TQn9Y2khEsLJW1ChVWFMSMeRDow5KcbLSE",
                                            "tokens": [
                                                {"symbol": "USDT", "minimum_deposit": "1.00"}
                                            ],
                                        }
                                    ],
                                    "created_at": 1768480000,
                                    "updated_at": 1768480050,
                                }
                            ],
                            "next_cursor": "pch_page_2",
                        },
                    )
                else:
                    self._send_json(
                        200,
                        {
                            "items": [
                                {
                                    "id": "pch_1",
                                    "project_id": "prj_1",
                                    "external_id": "user-41",
                                    "status": "blocked",
                                    "is_accepting_payments": False,
                                    "is_fully_provisioned": False,
                                    "is_test": True,
                                    "applied_fee_percent": 1.0,
                                    "customer_fee_percent": 50,
                                    "networks": [],
                                    "created_at": 1768479000,
                                    "updated_at": 1768479500,
                                }
                            ],
                            "next_cursor": None,
                        },
                    )
                return

            if path == "/v1/payment-channel-deposits":
                if cursor and cursor in state.expired_feed_cursors:
                    self._send_json(
                        400,
                        {
                            "type": "about:blank",
                            "title": "Bad Request",
                            "status": 400,
                            "code": "pagination_cursor_invalid",
                            "detail": "Cursor is invalid or expired.",
                        },
                    )
                    return

                if state.inject_blocked_empty_deposit:
                    self._send_json(
                        200,
                        {
                            "items": [],
                            "next_cursor": "feed_pinned_empty",
                            "blocked": {
                                "deposit_id": "pcd_stuck_empty",
                                "reason": "inconsistent",
                            },
                        },
                    )
                    return

                if state.inject_blocked_deposit:
                    self._send_json(
                        200,
                        {
                            "items": [
                                {
                                    "id": "pcd_before_block",
                                    "payment_channel_id": "pch_2",
                                    "project_id": "prj_1",
                                    "payment_channel_external_id": "user-42",
                                    "status": "confirmed",
                                    "is_final": True,
                                    "is_test": True,
                                    "currency": "USDT",
                                    "network": "TON",
                                    "chain_id": -239,
                                    "gross": "10.50",
                                    "fee": "0.10",
                                    "net": "10.40",
                                    "applied_fee_percent": 1.0,
                                    "customer_fee_percent": 0,
                                    "tx_hash": "ton_tx_1",
                                    "transfer_id": "trf_1",
                                    "destination_address": TON_ADDR_FRIENDLY,
                                    "block_height": 123456,
                                    "created_at": 1768480300,
                                    "updated_at": 1768480310,
                                    "confirmed_at": 1768480310,
                                }
                            ],
                            "next_cursor": "feed_pinned_cursor",
                            "blocked": {
                                "deposit_id": "pcd_stuck_99",
                                "reason": "booked_auth_missing",
                            },
                        },
                    )
                    return

                # Monotonic feed ALWAYS returns non-null next_cursor, even when empty.
                if cursor is None:
                    self._send_json(
                        200,
                        {
                            "items": [
                                {
                                    "id": "pcd_1",
                                    "payment_channel_id": "pch_2",
                                    "project_id": "prj_1",
                                    "payment_channel_external_id": "user-42",
                                    "status": "confirmed",
                                    "is_final": True,
                                    "is_test": True,
                                    "currency": "USDT",
                                    "network": "TRC20",
                                    "chain_id": 728126428,
                                    "contract_address": "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t",
                                    "gross": "100.00",
                                    "fee": "1.00",
                                    "net": "99.00",
                                    "applied_fee_percent": 1.0,
                                    "customer_fee_percent": 0,
                                    "tx_hash": "tron_tx_1",
                                    "transfer_id": "trf_10",
                                    "source_address": "TNPeeaaFB7K9cmo4uQpcU32zGK8G1NYqeL",
                                    "destination_address": "TQn9Y2khEsLJW1ChVWFMSMeRDow5KcbLSE",
                                    "block_height": 66000001,
                                    "first_included_block_timestamp": 1768480400,
                                    "explorer_url": "https://tronscan.org/#/transaction/tron_tx_1",
                                    "created_at": 1768480400,
                                    "updated_at": 1768480415,
                                    "confirmed_at": 1768480415,
                                }
                            ],
                            "next_cursor": "feed_cur_2",
                        },
                    )
                elif cursor == "feed_cur_2":
                    self._send_json(
                        200,
                        {
                            "items": [
                                {
                                    "id": "pcd_2",
                                    "payment_channel_id": "pch_2",
                                    "project_id": "prj_1",
                                    "payment_channel_external_id": "user-42",
                                    "status": "confirmed",
                                    "is_final": True,
                                    "is_test": True,
                                    "currency": "XAUT",
                                    "network": "ERC20",
                                    "chain_id": 1,
                                    "gross": "0.25",
                                    "fee": "0.0025",
                                    "net": "0.2475",
                                    "applied_fee_percent": 1.0,
                                    "customer_fee_percent": 0,
                                    "tx_hash": "0xeth_tx_2",
                                    "transfer_id": "trf_11",
                                    "destination_address": EVM_ADDR_2,
                                    "block_height": 21000002,
                                    "created_at": 1768480800,
                                    "updated_at": 1768480820,
                                    "confirmed_at": 1768480820,
                                }
                            ],
                            "next_cursor": "feed_cur_3",
                        },
                    )
                elif cursor == "feed_cur_3":
                    # Quiet tail on Sync 1 (or if resumed on Sync 2 with feed_cur_3, emits new
                    # deposit only once cursor advances to feed_cur_4 in the dedicated test).
                    self._send_json(
                        200,
                        {
                            "items": [],
                            "next_cursor": "feed_cur_4",
                        },
                    )
                elif cursor == "feed_cur_4":
                    # Out-of-order confirmed_at (1768480500 < prior max 1768480820) published
                    # after feed_cur_4 on another chain.
                    self._send_json(
                        200,
                        {
                            "items": [
                                {
                                    "id": "pcd_3_out_of_order",
                                    "payment_channel_id": "pch_2",
                                    "project_id": "prj_1",
                                    "payment_channel_external_id": "user-42",
                                    "status": "confirmed",
                                    "is_final": True,
                                    "is_test": True,
                                    "currency": "USDC",
                                    "network": "BASE",
                                    "chain_id": 8453,
                                    "gross": "50.00",
                                    "fee": "0.50",
                                    "net": "49.50",
                                    "applied_fee_percent": 1.0,
                                    "customer_fee_percent": 0,
                                    "tx_hash": "0xbase_tx_3",
                                    "transfer_id": "trf_12",
                                    "destination_address": EVM_ADDR_3,
                                    "block_height": 9000003,
                                    "created_at": 1768480490,
                                    "updated_at": 1768480500,
                                    "confirmed_at": 1768480500,
                                }
                            ],
                            "next_cursor": "feed_cur_5",
                        },
                    )
                else:
                    self._send_json(
                        200,
                        {
                            "items": [],
                            "next_cursor": "feed_cur_6",
                        },
                    )
                return

            if path == "/v1/withdrawals":
                if cursor is None:
                    self._send_json(
                        200,
                        {
                            "items": [
                                {
                                    "withdrawal_id": "wdr_2",
                                    "external_order_id": "payout_2",
                                    "status": "completed",
                                    "is_final": True,
                                    "is_test": True,
                                    "amount": "250.00",
                                    "fee": "0.50",
                                    "currency": "USDT",
                                    "network": "TRC20",
                                    "destination_address": "TQn9Y2khEsLJW1ChVWFMSMeRDow5KcbLSE",
                                    "created_at": 1768480900,
                                    "completed_at": 1768480960,
                                }
                            ],
                            "next_cursor": "wdr_page_2",
                        },
                    )
                else:
                    self._send_json(
                        200,
                        {
                            "items": [
                                {
                                    "withdrawal_id": "wdr_1",
                                    "external_order_id": "payout_1",
                                    "status": "failed",
                                    "is_final": True,
                                    "is_test": True,
                                    "amount": "50.00",
                                    "currency": "USDC",
                                    "network": "BASE",
                                    "destination_address": EVM_ADDR_3,
                                    "created_at": 1768480150,
                                    "failed_at": 1768480190,
                                }
                            ],
                            "next_cursor": None,
                        },
                    )
                return

            if path == "/v1/balances":
                assert raw_query == "", f"Unexpected query on /v1/balances: {raw_query!r}"
                self._send_json(
                    200,
                    [
                        {"currency": "USDT", "available": "1420.75"},
                        {"currency": "USDC", "available": "385.00"},
                        {"currency": "XAUT", "available": "0.2475"},
                    ],
                )
                return

    return PaymosMockHandler


@contextmanager
def mock_paymos_server() -> Iterator[tuple[str, MockPaymosState]]:
    state = MockPaymosState()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(state))
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}", state
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _sync_and_parse(tap: TapPaymos) -> tuple[dict[str, list[dict[str, Any]]], dict[str, Any]]:
    buf = io.StringIO()
    with redirect_stdout(buf):
        tap.sync_all()

    records_by_stream: dict[str, list[dict[str, Any]]] = {}
    last_state: dict[str, Any] = {}
    for line in buf.getvalue().splitlines():
        if not line.strip():
            continue
        msg = json.loads(line)
        msg_type = msg.get("type")
        if msg_type == "RECORD":
            records_by_stream.setdefault(msg["stream"], []).append(msg["record"])
        elif msg_type == "STATE":
            last_state = msg["value"]
    return records_by_stream, last_state


def test_full_multi_page_sync_all_streams_lookback_and_feed_cursor_resumption() -> None:
    with mock_paymos_server() as (base_url, state):
        # Inject transient 429 and 503 to verify real retry + fresh re-signing on wire
        state.inject_429_once_on.add("/v1/invoices")
        state.inject_503_once_on.add("/v1/withdrawals")

        config = {
            "api_url": base_url,
            "allow_insecure_http": True,
            "payment_api_key": PAYMENT_KEY,
            "payment_api_secret": PAYMENT_SECRET,
            "payout_api_key": PAYOUT_KEY,
            "payout_api_secret": PAYOUT_SECRET,
            "start_date": "2026-01-15T12:00:00Z",  # 1768478400
            "page_size": 25,
            "lookback_window_seconds": 86400,
        }
        tap = TapPaymos(config=config)
        records, singer_state = _sync_and_parse(tap)

        # Verify every stream synced every page cleanly
        assert [r["invoice_id"] for r in records["invoices"]] == ["inv_2", "inv_1", "inv_0"]
        assert [r["withdrawal_id"] for r in records["refunds"]] == ["wdr_ref_2", "wdr_ref_1"]
        assert [r["id"] for r in records["payment_channels"]] == ["pch_2", "pch_1"]
        assert [r["id"] for r in records["payment_channel_deposits"]] == ["pcd_1", "pcd_2"]
        assert [r["withdrawal_id"] for r in records["withdrawals"]] == ["wdr_2", "wdr_1"]
        assert [(r["currency"], r["available"]) for r in records["balances"]] == [
            ("USDT", "1420.75"),
            ("USDC", "385.00"),
            ("XAUT", "0.2475"),
        ]

        # Verify wire queries & headers on every request
        by_path: dict[str, list[dict[str, Any]]] = {}
        for req in state.requests:
            assert req["authorization"].startswith("HMAC-SHA256 ")
            assert req["timestamp"].isascii() and req["timestamp"].isdigit()
            assert req["user_agent"].startswith("tap-paymos/")
            by_path.setdefault(req["path"], []).append(req)

        # /v1/invoices had 1 injected 429 + 2 successful pages = 3 requests
        assert len(by_path["/v1/invoices"]) == 3
        assert by_path["/v1/invoices"][0]["params"]["created_from"] == ["1768478400"]
        assert by_path["/v1/invoices"][0]["params"]["limit"] == ["25"]
        assert by_path["/v1/invoices"][2]["params"]["cursor"] == ["inv_page_2"]
        assert by_path["/v1/invoices"][2]["params"]["created_from"] == ["1768478400"]

        # /v1/refunds received RFC 3339 created_from
        assert len(by_path["/v1/refunds"]) == 2
        assert by_path["/v1/refunds"][0]["params"]["created_from"] == ["2026-01-15T12:00:00Z"]
        assert by_path["/v1/refunds"][1]["params"]["cursor"] == ["ref_page_2"]

        # /v1/payment-channels received NO created_from
        assert len(by_path["/v1/payment-channels"]) == 2
        assert "created_from" not in by_path["/v1/payment-channels"][0]["params"]

        # /v1/payment-channel-deposits drained 2 non-empty pages + 3rd empty page
        assert len(by_path["/v1/payment-channel-deposits"]) == 3
        assert by_path["/v1/payment-channel-deposits"][0]["params"]["confirmed_from"] == [
            "1768478400"
        ]
        assert by_path["/v1/payment-channel-deposits"][1]["params"]["cursor"] == ["feed_cur_2"]
        assert by_path["/v1/payment-channel-deposits"][2]["params"]["cursor"] == ["feed_cur_3"]

        # /v1/withdrawals had 1 injected 503 + 2 successful pages = 3 requests, signed with rk_
        assert len(by_path["/v1/withdrawals"]) == 3
        assert all(
            r["authorization"].startswith(f"HMAC-SHA256 {PAYOUT_KEY}:")
            for r in by_path["/v1/withdrawals"]
        )

        # /v1/balances had 1 request with empty query, signed with rk_
        assert len(by_path["/v1/balances"]) == 1
        assert by_path["/v1/balances"][0]["raw_query"] == ""
        assert by_path["/v1/balances"][0]["authorization"].startswith(
            f"HMAC-SHA256 {PAYOUT_KEY}:"
        )

        # Verify Singer incremental bookmarks & monotonic feed state persisted cleanly
        bookmarks = singer_state["bookmarks"]
        assert bookmarks["invoices"]["replication_key_value"] == 1768480500
        assert bookmarks["refunds"]["replication_key_value"] == 1768480700
        assert bookmarks["withdrawals"]["replication_key_value"] == 1768480900

        dep_state = bookmarks["payment_channel_deposits"]
        assert dep_state["feed_cursor"] == "feed_cur_4"  # updated even on the empty 3rd page!
        assert dep_state["feed_confirmed_from"] == 1768478400
        assert dep_state["last_confirmed_at"] == 1768480820

        # Sync 2 with saved state:
        # - mutable streams subtract lookback_window_seconds (86400s) from saved created_at
        # - payment_channel_deposits resumes from feed_cursor=feed_cur_4 + original
        #   confirmed_from=1768478400 and preserves out-of-order confirmed_at (1768480500)
        state.requests.clear()
        tap_incremental = TapPaymos(config=config, state=singer_state)
        records_2, state_2 = _sync_and_parse(tap_incremental)

        inc_by_path: dict[str, list[dict[str, Any]]] = {}
        for req in state.requests:
            inc_by_path.setdefault(req["path"], []).append(req)

        # 1768480500 - 86400 = 1768394100
        assert inc_by_path["/v1/invoices"][0]["params"]["created_from"] == ["1768394100"]
        # 1768480700 - 86400 = 1768394300 -> 2026-01-14T12:38:20Z
        assert inc_by_path["/v1/refunds"][0]["params"]["created_from"] == [
            "2026-01-14T12:38:20Z"
        ]
        # 1768480900 - 86400 = 1768394500
        assert inc_by_path["/v1/withdrawals"][0]["params"]["created_from"] == ["1768394500"]

        # payment_channel_deposits resumed from persisted feed_cursor + original confirmed_from
        dep_reqs_2 = inc_by_path["/v1/payment-channel-deposits"]
        assert dep_reqs_2[0]["params"]["cursor"] == ["feed_cur_4"]
        assert dep_reqs_2[0]["params"]["confirmed_from"] == ["1768478400"]
        assert dep_reqs_2[1]["params"]["cursor"] == ["feed_cur_5"]

        # Out-of-order deposit (confirmed_at=1768480500 < prior max 1768480820) was preserved!
        assert [r["id"] for r in records_2["payment_channel_deposits"]] == ["pcd_3_out_of_order"]
        dep_state_2 = state_2["bookmarks"]["payment_channel_deposits"]
        assert dep_state_2["feed_cursor"] == "feed_cur_6"
        assert dep_state_2["feed_confirmed_from"] == 1768478400
        assert dep_state_2["last_confirmed_at"] == 1768480820


def test_lookback_window_zero_and_clamp_at_zero() -> None:
    with mock_paymos_server() as (base_url, state):
        # 1. lookback_window_seconds=0 sends exact saved bookmark
        tap_zero = TapPaymos(
            config={
                "api_url": base_url,
                "allow_insecure_http": True,
                "payment_api_key": PAYMENT_KEY,
                "payment_api_secret": PAYMENT_SECRET,
                "lookback_window_seconds": 0,
            },
            state={
                "bookmarks": {
                    "invoices": {
                        "replication_key": "created_at",
                        "replication_key_value": 1768480500,
                    }
                }
            },
        )
        list(tap_zero.streams["invoices"].get_records(context=None))
        assert state.requests[0]["params"]["created_from"] == ["1768480500"]

        # 2. Bookmark smaller than lookback_window_seconds clamps cleanly at 0 (never negative)
        state.requests.clear()
        tap_clamp = TapPaymos(
            config={
                "api_url": base_url,
                "allow_insecure_http": True,
                "payment_api_key": PAYMENT_KEY,
                "payment_api_secret": PAYMENT_SECRET,
                "lookback_window_seconds": 86400,
            },
            state={
                "bookmarks": {
                    "invoices": {
                        "replication_key": "created_at",
                        "replication_key_value": 100,
                    }
                }
            },
        )
        list(tap_clamp.streams["invoices"].get_records(context=None))
        assert state.requests[0]["params"]["created_from"] == ["0"]


def test_payment_channel_deposits_recovers_from_stale_cursor_400(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with mock_paymos_server() as (base_url, state):
        state.expired_feed_cursors.add("feed_cur_expired")
        initial_state = {
            "bookmarks": {
                "payment_channel_deposits": {
                    "replication_key": "confirmed_at",
                    "replication_key_value": 1768480820,
                    "feed_cursor": "feed_cur_expired",
                    "feed_confirmed_from": 1768478400,
                    "last_confirmed_at": 1768480820,
                }
            }
        }
        tap = TapPaymos(
            config={
                "api_url": base_url,
                "allow_insecure_http": True,
                "payment_api_key": PAYMENT_KEY,
                "payment_api_secret": PAYMENT_SECRET,
                "lookback_window_seconds": 3600,
            },
            state=initial_state,
        )
        with caplog.at_level(logging.WARNING):
            records, next_state = _sync_and_parse(tap)

        dep_reqs = [r for r in state.requests if r["path"] == "/v1/payment-channel-deposits"]
        # Request 1 tried saved cursor (400 pagination_cursor_invalid);
        # Request 2 retried once with NO cursor and confirmed_from = 1768480820 - 3600 = 1768477220;
        # Requests 3 & 4 drained page 2 and empty tail.
        assert dep_reqs[0]["params"]["cursor"] == ["feed_cur_expired"]
        assert "cursor" not in dep_reqs[1]["params"]
        assert dep_reqs[1]["params"]["confirmed_from"] == ["1768477220"]
        assert [r["id"] for r in records["payment_channel_deposits"]] == ["pcd_1", "pcd_2"]

        dep_state = next_state["bookmarks"]["payment_channel_deposits"]
        assert dep_state["feed_cursor"] == "feed_cur_4"
        assert dep_state["feed_confirmed_from"] == 1768477220
        assert "pagination_cursor_invalid" in caplog.text


def test_payment_channel_deposits_surfaces_blocked_position_on_non_empty_page(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with mock_paymos_server() as (base_url, state):
        state.inject_blocked_deposit = True
        tap = TapPaymos(
            config={
                "api_url": base_url,
                "allow_insecure_http": True,
                "payment_api_key": PAYMENT_KEY,
                "payment_api_secret": PAYMENT_SECRET,
            }
        )
        with caplog.at_level(logging.WARNING):
            records, next_state = _sync_and_parse(tap)

        assert [r["id"] for r in records["payment_channel_deposits"]] == ["pcd_before_block"]
        assert len([r for r in state.requests if r["path"] == "/v1/payment-channel-deposits"]) == 1
        assert "pcd_stuck_99" in caplog.text
        assert "booked_auth_missing" in caplog.text
        assert (
            next_state["bookmarks"]["payment_channel_deposits"]["feed_cursor"]
            == "feed_pinned_cursor"
        )


def test_payment_channel_deposits_surfaces_blocked_position_on_empty_page(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with mock_paymos_server() as (base_url, state):
        state.inject_blocked_empty_deposit = True
        tap = TapPaymos(
            config={
                "api_url": base_url,
                "allow_insecure_http": True,
                "payment_api_key": PAYMENT_KEY,
                "payment_api_secret": PAYMENT_SECRET,
            }
        )
        with caplog.at_level(logging.WARNING):
            records, next_state = _sync_and_parse(tap)

        assert records.get("payment_channel_deposits", []) == []
        assert len([r for r in state.requests if r["path"] == "/v1/payment-channel-deposits"]) == 1
        assert "pcd_stuck_empty" in caplog.text
        assert "inconsistent" in caplog.text
        assert (
            next_state["bookmarks"]["payment_channel_deposits"]["feed_cursor"]
            == "feed_pinned_empty"
        )


def test_payment_channel_deposits_advances_feed_cursor_only_after_yielding_page() -> None:
    """Mid-page crashes must NOT advance feed_cursor past unyielded records; empty pages MUST."""
    import requests as req_lib

    tap = TapPaymos(
        config={
            "api_url": "https://api.paymos.io",
            "payment_api_key": PAYMENT_KEY,
            "payment_api_secret": PAYMENT_SECRET,
        },
        state={
            "bookmarks": {
                "payment_channel_deposits": {
                    "feed_cursor": "cur_prev",
                    "feed_confirmed_from": 1768478400,
                    "last_confirmed_at": 1768480000,
                }
            }
        },
    )
    stream = tap.streams["payment_channel_deposits"]
    stream._active_context = None
    stream._active_confirmed_from = 1768478400

    # 1. Non-empty page: cursor MUST NOT advance until the generator finishes all items
    resp_full = req_lib.Response()
    resp_full.status_code = 200
    resp_full._content = json.dumps(
        {
            "items": [
                {"id": "pcd_a", "confirmed_at": 1768480100},
                {"id": "pcd_b", "confirmed_at": 1768480200},
            ],
            "next_cursor": "cur_next",
        }
    ).encode("utf-8")

    gen = iter(stream.parse_response(resp_full))
    first = next(gen)
    assert first["id"] == "pcd_a"
    ctx_state = stream.get_context_state(None)
    assert ctx_state["feed_cursor"] == "cur_prev"
    assert ctx_state["last_confirmed_at"] == 1768480000

    second = next(gen)
    assert second["id"] == "pcd_b"
    assert ctx_state["feed_cursor"] == "cur_prev"
    assert ctx_state["last_confirmed_at"] == 1768480100

    with pytest.raises(StopIteration):
        next(gen)
    assert ctx_state["feed_cursor"] == "cur_next"
    assert ctx_state["feed_confirmed_from"] == 1768478400
    assert ctx_state["last_confirmed_at"] == 1768480200

    # 2. Empty page: cursor MUST still advance before StopIteration
    resp_empty = req_lib.Response()
    resp_empty.status_code = 200
    resp_empty._content = json.dumps(
        {
            "items": [],
            "next_cursor": "cur_empty_next",
        }
    ).encode("utf-8")

    gen_empty = iter(stream.parse_response(resp_empty))
    with pytest.raises(StopIteration):
        next(gen_empty)
    assert ctx_state["feed_cursor"] == "cur_empty_next"
    assert ctx_state["feed_confirmed_from"] == 1768478400


def test_redirect_is_rejected_and_never_followed() -> None:
    with mock_paymos_server() as (base_url, state):
        state.inject_redirect_on.add("/v1/balances")
        tap = TapPaymos(
            config={
                "api_url": base_url,
                "allow_insecure_http": True,
                "payout_api_key": PAYOUT_KEY,
                "payout_api_secret": PAYOUT_SECRET,
            }
        )
        with pytest.raises(FatalAPIError, match="redirect"):
            list(tap.streams["balances"].get_records(context=None))


def test_non_adjacent_cursor_cycle_raises_runtime_error() -> None:
    with mock_paymos_server() as (base_url, state):
        state.inject_cursor_cycle_on.add("/v1/invoices")
        tap = TapPaymos(
            config={
                "api_url": base_url,
                "allow_insecure_http": True,
                "payment_api_key": PAYMENT_KEY,
                "payment_api_secret": PAYMENT_SECRET,
            }
        )
        with pytest.raises(RuntimeError, match="same pagination cursor twice"):
            list(tap.streams["invoices"].get_records(context=None))
