"""Concrete Singer streams for the Paymos Merchant API.

Every stream maps 1:1 to a verified Paymos Merchant API read/list endpoint:
- Payment key (``pk_``):
  - ``invoices`` -> ``GET /v1/invoices``
  - ``refunds`` -> ``GET /v1/refunds``
  - ``payment_channels`` -> ``GET /v1/payment-channels``
  - ``payment_channel_deposits`` -> ``GET /v1/payment-channel-deposits``
- Payout key (``rk_``):
  - ``withdrawals`` -> ``GET /v1/withdrawals``
  - ``balances`` -> ``GET /v1/balances``
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

import requests
from singer_sdk.exceptions import FatalAPIError
from singer_sdk.helpers.types import Context
from singer_sdk.pagination import BaseAPIPaginator, SinglePagePaginator

from tap_paymos.client import PaymosDepositFeedPaginator, PaymosStream
from tap_paymos.config import format_rfc3339_utc, parse_start_date
from tap_paymos.schemas import (
    BALANCES_SCHEMA,
    INVOICES_SCHEMA,
    PAYMENT_CHANNEL_DEPOSITS_SCHEMA,
    PAYMENT_CHANNELS_SCHEMA,
    REFUNDS_SCHEMA,
    WITHDRAWALS_SCHEMA,
)


class _StaleFeedCursorError(FatalAPIError):
    """Raised when ``GET /v1/payment-channel-deposits`` rejects a persisted cursor."""


class InvoicesStream(PaymosStream):
    """Invoices visible to the Payment (``pk_``) API key (``GET /v1/invoices``)."""

    name = "invoices"
    path = "/v1/invoices"
    credential_kind = "payment"
    primary_keys = ("invoice_id",)
    replication_key = "created_at"
    is_sorted = False
    schema = INVOICES_SCHEMA

    def get_url_params(
        self,
        context: Context | None,
        next_page_token: str | None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"limit": self._configured_page_size()}
        if next_page_token:
            params["cursor"] = next_page_token
        created_from = self._get_starting_unix_timestamp(context)
        if created_from is not None:
            params["created_from"] = created_from
        return params


class RefundsStream(PaymosStream):
    """Invoice refunds visible to the Payment (``pk_``) API key (``GET /v1/refunds``).

    Paymos ``GET /v1/refunds`` requires ``created_from`` in RFC 3339 format with a
    timezone (e.g. ``2026-01-01T00:00:00Z``), whereas wire timestamps are Unix seconds.
    """

    name = "refunds"
    path = "/v1/refunds"
    credential_kind = "payment"
    primary_keys = ("withdrawal_id",)
    replication_key = "created_at"
    is_sorted = False
    schema = REFUNDS_SCHEMA

    def get_url_params(
        self,
        context: Context | None,
        next_page_token: str | None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"limit": self._configured_page_size()}
        if next_page_token:
            params["cursor"] = next_page_token
        created_from = self._get_starting_unix_timestamp(context)
        if created_from is not None:
            params["created_from"] = format_rfc3339_utc(created_from)
        return params


class PaymentChannelsStream(PaymosStream):
    """Reusable deposit channels visible to the Payment (``pk_``) API key."""

    name = "payment_channels"
    path = "/v1/payment-channels"
    credential_kind = "payment"
    primary_keys = ("id",)
    replication_key = None
    schema = PAYMENT_CHANNELS_SCHEMA

    def get_url_params(
        self,
        context: Context | None,
        next_page_token: str | None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"limit": self._configured_page_size()}
        if next_page_token:
            params["cursor"] = next_page_token
        return params


class PaymentChannelDepositsStream(PaymosStream):
    """Confirmed payment-channel deposits monotonic feed (``GET /v1/payment-channel-deposits``).

    Paymos serves this endpoint as a monotonic publication-position feed:
    - ``confirmed_from`` is ONLY an initial-sync lower bound (bound into the
      server's cursor fingerprint).
    - ``next_cursor`` is ALWAYS returned (even on empty pages) and is persisted
      in Singer stream state (``feed_cursor``, ``feed_confirmed_from``,
      ``last_confirmed_at``) so subsequent syncs resume by cursor without
      missing out-of-order ``confirmed_at`` arrivals.
    - If Paymos rejects a stale cursor with ``400 pagination_cursor_invalid``
      (for example after cursor expiry or API key scope widening), the stream
      clears ``feed_cursor``, logs a warning, and retries once bounded by
      ``max(0, last_confirmed_at - lookback_window_seconds)`` (or ``start_date``).
    - If Paymos reports a ``blocked`` publication position (even on an empty
      page), a warning with ``deposit_id`` and ``reason`` is always logged.
    """

    name = "payment_channel_deposits"
    path = "/v1/payment-channel-deposits"
    credential_kind = "payment"
    primary_keys = ("id",)
    replication_key = "confirmed_at"
    is_sorted = False
    schema = PAYMENT_CHANNEL_DEPOSITS_SCHEMA

    _active_context: Context | None = None
    _active_confirmed_from: int | None = None

    def get_new_paginator(self) -> BaseAPIPaginator[Any]:
        return PaymosDepositFeedPaginator()

    def _resolve_fallback_confirmed_from(
        self, context_state: Mapping[str, Any]
    ) -> int | None:
        last_confirmed = context_state.get("last_confirmed_at")
        if not (isinstance(last_confirmed, int) and not isinstance(last_confirmed, bool)):
            rk_val = context_state.get("replication_key_value")
            if isinstance(rk_val, int) and not isinstance(rk_val, bool):
                last_confirmed = rk_val
            else:
                last_confirmed = None

        if last_confirmed is not None:
            return max(0, last_confirmed - self._lookback_window_seconds())

        start_date = self.config.get("start_date")
        if isinstance(start_date, str) and start_date.strip():
            return int(parse_start_date(start_date).timestamp())
        return None

    def get_url_params(
        self,
        context: Context | None,
        next_page_token: str | None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"limit": self._configured_page_size()}
        if next_page_token:
            params["cursor"] = next_page_token
        if self._active_confirmed_from is not None:
            params["confirmed_from"] = self._active_confirmed_from
        return params

    def validate_response(self, response: requests.Response) -> None:
        if response.status_code == 400:
            try:
                payload = response.json()
            except ValueError:
                payload = None
            if isinstance(payload, dict) and payload.get("code") == "pagination_cursor_invalid":
                raise _StaleFeedCursorError(self.response_error_message(response))
        super().validate_response(response)

    def parse_response(self, response: requests.Response) -> Iterable[dict[str, Any]]:
        payload = response.json()
        if not isinstance(payload, dict):
            return

        blocked = payload.get("blocked")
        if isinstance(blocked, dict):
            self.logger.warning(
                "Paymos payment_channel_deposits feed reported a blocked position "
                "(deposit_id=%s, reason=%s). Stopping pagination for this sync.",
                blocked.get("deposit_id"),
                blocked.get("reason"),
            )

        context_state = self.get_context_state(self._active_context)
        items = payload.get("items")
        if isinstance(items, list):
            for item in items:
                if not isinstance(item, dict):
                    continue
                yield item
                confirmed_at = item.get("confirmed_at")
                if isinstance(confirmed_at, int) and not isinstance(confirmed_at, bool):
                    prev = context_state.get("last_confirmed_at")
                    if not isinstance(prev, int) or isinstance(prev, bool) or confirmed_at > prev:
                        context_state["last_confirmed_at"] = confirmed_at

        next_cursor = payload.get("next_cursor")
        if isinstance(next_cursor, str) and next_cursor:
            context_state["feed_cursor"] = next_cursor
            context_state["feed_confirmed_from"] = self._active_confirmed_from

    def request_records(self, context: Context | None) -> Iterable[dict[str, Any]]:
        context_state = self.get_context_state(context)
        saved_cursor = context_state.get("feed_cursor")
        if isinstance(saved_cursor, str) and saved_cursor.strip():
            active_cursor: str | None = saved_cursor.strip()
            raw_cf = context_state.get("feed_confirmed_from")
            active_confirmed_from: int | None = (
                raw_cf if isinstance(raw_cf, int) and not isinstance(raw_cf, bool) else None
            )
        else:
            active_cursor = None
            active_confirmed_from = self._resolve_fallback_confirmed_from(context_state)

        self._active_context = context
        self._active_confirmed_from = active_confirmed_from
        try:
            yield from self._drain_feed(
                context=context,
                start_cursor=active_cursor,
                allow_stale_cursor_recovery=active_cursor is not None,
            )
        finally:
            self._active_context = None
            self._active_confirmed_from = None

    def _drain_feed(
        self,
        *,
        context: Context | None,
        start_cursor: str | None,
        allow_stale_cursor_recovery: bool,
    ) -> Iterable[dict[str, Any]]:
        paginator = PaymosDepositFeedPaginator(start_value=start_cursor)
        decorated_request = self.request_decorator(self._request)
        pages = 0

        with self.get_http_request_counter() as request_counter:
            request_counter.with_context(context)

            while not paginator.finished:
                prepared_request = (
                    self._prepare_request(context=context, page=paginator)
                    if hasattr(self, "_prepare_request")
                    else self.prepare_request(context, paginator.current_value)
                )
                try:
                    resp = decorated_request(prepared_request, context)
                except _StaleFeedCursorError:
                    if not allow_stale_cursor_recovery or pages > 0:
                        raise
                    context_state = self.get_context_state(context)
                    context_state.pop("feed_cursor", None)
                    context_state.pop("feed_confirmed_from", None)
                    fallback_confirmed_from = self._resolve_fallback_confirmed_from(
                        context_state
                    )
                    self.logger.warning(
                        "Paymos payment_channel_deposits cursor was rejected "
                        "(pagination_cursor_invalid); clearing stale feed_cursor and "
                        "retrying once from confirmed_from=%s.",
                        fallback_confirmed_from,
                    )
                    self._active_confirmed_from = fallback_confirmed_from
                    paginator = PaymosDepositFeedPaginator(start_value=None)
                    allow_stale_cursor_recovery = False
                    continue

                request_counter.increment()
                self.update_sync_costs(prepared_request, resp, context)
                records = iter(self.parse_response(resp))
                try:
                    first_record = next(records)
                except StopIteration:
                    self.log(
                        "Pagination stopped after %d pages because no records were "
                        "found in the last response",
                        pages,
                    )
                    break
                yield first_record
                yield from records
                pages += 1

                paginator.advance(resp)


class WithdrawalsStream(PaymosStream):
    """Merchant payouts visible to the Payout (``rk_``) API key (``GET /v1/withdrawals``)."""

    name = "withdrawals"
    path = "/v1/withdrawals"
    credential_kind = "payout"
    primary_keys = ("withdrawal_id",)
    replication_key = "created_at"
    is_sorted = False
    schema = WITHDRAWALS_SCHEMA

    def get_url_params(
        self,
        context: Context | None,
        next_page_token: str | None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"limit": self._configured_page_size()}
        if next_page_token:
            params["cursor"] = next_page_token
        created_from = self._get_starting_unix_timestamp(context)
        if created_from is not None:
            params["created_from"] = created_from
        return params


class BalancesStream(PaymosStream):
    """Unified available balances per asset (``GET /v1/balances``, Payout ``rk_`` key)."""

    name = "balances"
    path = "/v1/balances"
    credential_kind = "payout"
    primary_keys = ("currency",)
    replication_key = None
    records_jsonpath = "$[*]"
    schema = BALANCES_SCHEMA

    def get_new_paginator(self) -> BaseAPIPaginator[Any]:
        return SinglePagePaginator()

    def get_url_params(
        self,
        context: Context | None,
        next_page_token: str | None,
    ) -> dict[str, Any]:
        return {}


PAYMENT_STREAM_TYPES: tuple[type[PaymosStream], ...] = (
    InvoicesStream,
    RefundsStream,
    PaymentChannelsStream,
    PaymentChannelDepositsStream,
)

PAYOUT_STREAM_TYPES: tuple[type[PaymosStream], ...] = (
    WithdrawalsStream,
    BalancesStream,
)
