"""Base REST stream client and Paymos cursor/feed paginators."""

from __future__ import annotations

import random
from collections.abc import Generator, Mapping
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from functools import cached_property
from typing import Any, ClassVar, Literal

import requests
from singer_sdk.exceptions import FatalAPIError
from singer_sdk.helpers.types import Context
from singer_sdk.pagination import BaseAPIPaginator, SinglePagePaginator
from singer_sdk.streams import RESTStream

from tap_paymos import __version__
from tap_paymos.auth import PaymosHmacAuthenticator, build_query
from tap_paymos.config import (
    DEFAULT_API_URL,
    DEFAULT_LOOKBACK_WINDOW_SECONDS,
    DEFAULT_PAGE_SIZE,
    DEFAULT_REQUEST_TIMEOUT,
    parse_start_date,
    validate_api_url,
)


class PaymosCursorPaginator(BaseAPIPaginator[str | None]):
    """Forward-only cursor paginator with full cycle detection.

    Matches Paymos list endpoints (``/v1/invoices``, ``/v1/refunds``,
    ``/v1/payment-channels``, ``/v1/withdrawals``) where ``next_cursor`` is
    ``null`` on the final page. Rejects both adjacent and non-adjacent cursor
    repetition.
    """

    def __init__(self) -> None:
        super().__init__(start_value=None)
        self._seen_cursors: set[str] = set()

    def continue_if_empty(self, response: requests.Response) -> bool:
        """Advance even if an intermediate cursor slice has zero rendered items."""
        return True

    def get_next(self, response: requests.Response) -> str | None:
        payload = response.json()
        if not isinstance(payload, dict):
            return None

        next_cursor = payload.get("next_cursor")
        if next_cursor is None or next_cursor == "":
            return None
        if not isinstance(next_cursor, str):
            raise RuntimeError("Paymos API returned a non-string next_cursor.")
        if next_cursor in self._seen_cursors:
            raise RuntimeError("Paymos API returned the same pagination cursor twice.")

        self._seen_cursors.add(next_cursor)
        return next_cursor


class PaymosDepositFeedPaginator(BaseAPIPaginator[str | None]):
    """Paginator for ``GET /v1/payment-channel-deposits`` confirmed-only feed.

    On this endpoint ``next_cursor`` is ALWAYS non-null — even on an empty page
    — so looping blindly while ``next_cursor`` is truthy would spin forever.
    Pagination stops cleanly once an empty page is reached, the cursor stops
    advancing, or Paymos reports a ``blocked`` publication position (warnings
    for ``blocked`` are emitted in ``PaymentChannelDepositsStream.parse_response``
    before Singer's empty-page stop check).
    """

    def __init__(self, start_value: str | None = None) -> None:
        super().__init__(start_value=start_value)
        self._seen_cursors: set[str] = {start_value} if start_value else set()

    def get_next(self, response: requests.Response) -> str | None:
        payload = response.json()
        if not isinstance(payload, dict):
            return None

        if isinstance(payload.get("blocked"), dict):
            return None

        items = payload.get("items")
        if not isinstance(items, list) or len(items) == 0:
            return None

        next_cursor = payload.get("next_cursor")
        if not isinstance(next_cursor, str) or not next_cursor:
            return None
        if next_cursor in self._seen_cursors:
            return None

        self._seen_cursors.add(next_cursor)
        return next_cursor


class PaymosStream(RESTStream[str | None]):
    """Base Singer REST stream for the Paymos Merchant API."""

    credential_kind: ClassVar[Literal["payment", "payout"]] = "payment"
    records_jsonpath: str = "$.items[*]"
    allow_redirects: bool = False
    extra_retry_statuses: ClassVar[list[int]] = [429]
    backoff_max_tries: int = 5

    @property
    def url_base(self) -> str:
        """Validated Paymos Merchant API base URL (without trailing slash)."""
        return validate_api_url(
            str(self.config.get("api_url", DEFAULT_API_URL)),
            allow_insecure_http=bool(self.config.get("allow_insecure_http", False)),
        )

    @property
    def timeout(self) -> int:
        """Explicit per-request socket timeout in seconds."""
        return int(DEFAULT_REQUEST_TIMEOUT)

    @property
    def http_headers(self) -> dict[str, str]:
        """Default headers attached to every Paymos Merchant API request."""
        return {
            "Accept": "application/json",
            "User-Agent": f"tap-paymos/{__version__}",
        }

    @cached_property
    def authenticator(self) -> PaymosHmacAuthenticator:
        """Select the Payment (pk_) or Payout (rk_) HMAC authenticator for this stream."""
        if self.credential_kind == "payment":
            api_key = str(self.config["payment_api_key"])
            api_secret = str(self.config["payment_api_secret"])
        else:
            api_key = str(self.config["payout_api_key"])
            api_secret = str(self.config["payout_api_secret"])

        return PaymosHmacAuthenticator(api_key=api_key, api_secret=api_secret)

    def get_new_paginator(self) -> BaseAPIPaginator[Any]:
        """Use Paymos cursor pagination by default."""
        return PaymosCursorPaginator()

    def _configured_page_size(self) -> int:
        return int(self.config.get("page_size", DEFAULT_PAGE_SIZE))

    def _lookback_window_seconds(self) -> int:
        return int(
            self.config.get("lookback_window_seconds", DEFAULT_LOOKBACK_WINDOW_SECONDS)
        )

    @staticmethod
    def _coerce_unix_seconds(value: Any) -> int | None:
        if isinstance(value, int) and not isinstance(value, bool):
            return value
        if isinstance(value, str) and value.strip():
            stripped = value.strip()
            if stripped.isascii() and stripped.isdigit():
                return int(stripped)
            return int(parse_start_date(stripped).timestamp())
        return None

    def _get_starting_unix_timestamp(self, context: Context | None) -> int | None:
        """Resolve the fixed lower-bound Unix timestamp for this sync run.

        Uses the persisted incremental bookmark (``replication_key_value`` in
        stream state, which stays constant across all pages of an unsorted sync
        so Paymos cursor fingerprints remain valid) minus
        ``lookback_window_seconds`` (clamped to ``>= 0``) to catch post-creation
        status mutations (e.g. ``paid``, ``completed``, ``failed``,
        ``paid_late_at``). On initial runs with no saved bookmark, falls back to
        ``config["start_date"]`` verbatim.
        """
        if self.replication_key:
            context_state = self.get_context_state(context)
            saved_bookmark = context_state.get("replication_key_value")
            if saved_bookmark is not None:
                bookmark_unix = self._coerce_unix_seconds(saved_bookmark)
                if bookmark_unix is not None:
                    return max(0, bookmark_unix - self._lookback_window_seconds())

        start_date = self.config.get("start_date")
        if isinstance(start_date, str) and start_date.strip():
            return int(parse_start_date(start_date).timestamp())
        return None

    def get_http_request(self, *, page: Any) -> Any:
        """Build an SDK HTTPRequest with strict RFC 3986 canonical query encoding (SDK >= 0.54)."""
        from singer_sdk.streams.rest import HTTPRequest

        url = self.get_url(page.stream_context)
        params = self.get_url_params(page.stream_context, page.next_page_token)
        if isinstance(params, Mapping) and params:
            url = url + build_query(params)
        elif isinstance(params, str) and params:
            url = url + (params if params.startswith("?") else f"?{params}")

        return HTTPRequest(
            url=url,
            method=self.http_method,
            headers=self.http_headers,
            params={},
            data=self.prepare_request_payload(page.stream_context, page.next_page_token),
        )

    def build_prepared_request(
        self,
        *args: Any,
        **kwargs: Any,
    ) -> requests.PreparedRequest:
        """Apply strict RFC 3986 canonical query encoding on SDK 0.52-0.53 as well."""
        params = kwargs.get("params")
        url = kwargs.get("url")
        if isinstance(url, str) and isinstance(params, Mapping) and params:
            kwargs["url"] = url + build_query(params)
            kwargs["params"] = None
        return super().build_prepared_request(*args, **kwargs)

    def validate_response(self, response: requests.Response) -> None:
        """Reject redirects explicitly and classify 429/5xx as retriable, 4xx as fatal."""
        if 300 <= response.status_code < 400:
            raise FatalAPIError(
                f"Paymos API returned unexpected redirect HTTP {response.status_code}; "
                "redirects are disabled to protect signed credentials."
            )
        super().validate_response(response)

    def response_error_message(self, response: requests.Response) -> str:
        """Surface RFC 9457 Paymos problem-details code and detail when available."""
        detail = ""
        try:
            payload = response.json()
            if isinstance(payload, dict):
                code = payload.get("code")
                problem_detail = payload.get("detail") or payload.get("title")
                parts = [str(p) for p in (code, problem_detail) if p]
                if parts:
                    detail = " — " + ": ".join(parts)
        except ValueError:
            pass
        return f"{response.status_code} {response.reason} for path {self.path}{detail}"

    @staticmethod
    def _extract_retry_after(exc: Any) -> float | None:
        """Extract numeric or HTTP-date ``Retry-After`` seconds from a retriable error."""
        response = getattr(exc, "response", None)
        if response is None:
            return None
        header = response.headers.get("Retry-After") or response.headers.get("retry-after")
        if not header:
            return None
        text = str(header).strip()
        if text.isascii() and text.isdigit():
            return float(int(text))
        try:
            retry_dt = parsedate_to_datetime(text)
            if retry_dt.tzinfo is None:
                retry_dt = retry_dt.replace(tzinfo=timezone.utc)
            delta = (retry_dt - datetime.now(timezone.utc)).total_seconds()
            return max(0.0, delta)
        except (TypeError, ValueError, OverflowError):
            return None

    def backoff_wait_generator(self) -> Generator[float, Any, None]:
        """Honor ``Retry-After`` headers on 429/5xx and fall back to exponential backoff."""
        attempt = 0

        def _delay(exc: Any) -> float:
            nonlocal attempt
            base_delay = min(60.0, 0.5 * (2**attempt))
            attempt += 1
            retry_after = self._extract_retry_after(exc)
            if retry_after is not None:
                return min(120.0, max(0.0, retry_after))
            return base_delay

        return self.backoff_runtime(value=_delay)

    def backoff_jitter(self, value: float) -> float:
        """Preserve server-requested minimum delay while adding small jitter when > 0."""
        if value <= 0:
            return 0.0
        return value + random.uniform(0.0, min(0.25, value * 0.1))


__all__ = [
    "PaymosCursorPaginator",
    "PaymosDepositFeedPaginator",
    "PaymosStream",
    "SinglePagePaginator",
]
