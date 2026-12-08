"""Configuration validation and date/URL helpers for tap-paymos."""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit

DEFAULT_API_URL = "https://api.paymos.io"
DEFAULT_PAGE_SIZE = 50
MIN_PAGE_SIZE = 1
MAX_PAGE_SIZE = 100
DEFAULT_LOOKBACK_WINDOW_SECONDS = 86_400
MIN_LOOKBACK_WINDOW_SECONDS = 0
MAX_LOOKBACK_WINDOW_SECONDS = 2_592_000
DEFAULT_REQUEST_TIMEOUT = 30.0

MIN_UNIX_SECONDS = 0
MAX_UNIX_SECONDS = 253_402_300_799  # 9999-12-31T23:59:59Z (Paymos API upper bound)

LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})

_ISO_FRACTION_RE = re.compile(r"(\.\d+)(?=(?:[Zz]|[+-]\d{2}:?\d{2})?$)")
_ISO_DATE_TIME_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}[Tt ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:[Zz]|[+-]\d{2}:\d{2})?$"
)


def _has_whitespace_or_control(value: str) -> bool:
    return any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value)


def _has_trailing_empty_port(netloc: str) -> bool:
    """Detect trailing empty port syntax like ``example.com:`` or ``[::1]:``."""
    host_part = netloc
    if host_part.startswith("["):
        closing = host_part.find("]")
        if closing == -1:
            return True
        remainder = host_part[closing + 1 :]
        return remainder == ":"
    return host_part.endswith(":")


def validate_api_url(value: str, *, allow_insecure_http: bool = False) -> str:
    """Validate and normalize the Paymos API base URL.

    Security invariants:
    - Rejects any whitespace or ASCII control characters.
    - Requires ``https://`` by default; ``http://`` is permitted ONLY when
      ``allow_insecure_http=True`` AND the host is loopback
      (``localhost``, ``127.0.0.1``, or ``::1``).
    - Rejects embedded userinfo credentials, invalid/empty ports, non-root URL
      paths, query strings, and fragments.
    """
    if not isinstance(value, str) or not value:
        raise ValueError("api_url must be a non-empty URL string.")
    if _has_whitespace_or_control(value):
        raise ValueError("api_url must not contain whitespace or ASCII control characters.")

    parsed = urlsplit(value)
    scheme = parsed.scheme.lower()

    if scheme not in {"https", "http"}:
        raise ValueError("api_url must use the https:// scheme.")
    if not parsed.netloc or not parsed.hostname:
        raise ValueError("api_url must include a valid host.")
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise ValueError("api_url must not contain embedded credentials or userinfo.")
    if _has_trailing_empty_port(parsed.netloc):
        raise ValueError("api_url must not end with an empty port separator.")

    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("api_url port must be an integer between 1 and 65535.") from exc
    if port is not None and not (1 <= port <= 65535):
        raise ValueError("api_url port must be between 1 and 65535.")

    hostname = parsed.hostname.lower()
    if scheme == "http":
        if not allow_insecure_http:
            raise ValueError(
                "api_url must use HTTPS (set allow_insecure_http=true only for local "
                "loopback mock testing)."
            )
        if hostname not in LOOPBACK_HOSTS:
            raise ValueError(
                "allow_insecure_http only permits http:// for loopback hosts "
                "(localhost, 127.0.0.1, ::1)."
            )

    if parsed.path not in {"", "/"}:
        raise ValueError("api_url must point to the API root with no non-root path.")
    if parsed.query or parsed.fragment or "?" in value or "#" in value:
        raise ValueError("api_url must not include query parameters or a fragment.")

    return value.rstrip("/")


def validate_unix_seconds(unix_seconds: int, *, field: str = "timestamp") -> int:
    """Validate that a Unix timestamp in seconds falls within Paymos API bounds."""
    if isinstance(unix_seconds, bool) or not isinstance(unix_seconds, int):
        raise ValueError(f"{field} must be an integer Unix timestamp in seconds.")
    if not (MIN_UNIX_SECONDS <= unix_seconds <= MAX_UNIX_SECONDS):
        raise ValueError(
            f"{field} must be between {MIN_UNIX_SECONDS} and {MAX_UNIX_SECONDS} "
            f"(Unix seconds), got {unix_seconds}."
        )
    return unix_seconds


def parse_start_date(value: str) -> datetime:
    """Parse an ISO 8601 / RFC 3339 date-time string into a UTC datetime.

    Normalizes arbitrary fractional-second precision (1-9 digits) so parsing
    behaves consistently on Python 3.10 as well as Python 3.11+, and enforces
    Paymos's valid Unix seconds range (``0 .. 253_402_300_799``).
    """
    if not isinstance(value, str) or not value.strip():
        raise ValueError("start_date must be a non-empty ISO 8601 date-time string.")

    text = value.strip()
    if not _ISO_DATE_TIME_RE.match(text):
        raise ValueError(
            f"start_date must be a valid ISO 8601 / RFC 3339 timestamp: {value!r}"
        )

    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"

    # Python 3.10's datetime.fromisoformat only accepts 0, 3, or 6 fractional digits.
    def _normalize_fraction(match: re.Match[str]) -> str:
        digits = match.group(1)[1:]
        return "." + digits[:6].ljust(6, "0")

    text = _ISO_FRACTION_RE.sub(_normalize_fraction, text)

    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(
            f"start_date must be a valid ISO 8601 / RFC 3339 timestamp: {value!r}"
        ) from exc

    try:
        utc_dt = (
            parsed.replace(tzinfo=timezone.utc)
            if parsed.tzinfo is None
            else parsed.astimezone(timezone.utc)
        )
        unix_seconds = math.floor(utc_dt.timestamp())
    except (ValueError, OverflowError) as exc:
        raise ValueError(
            f"start_date is outside the supported UTC timestamp range: {value!r}"
        ) from exc

    validate_unix_seconds(unix_seconds, field="start_date")
    return utc_dt


def format_rfc3339_utc(unix_seconds: int) -> str:
    """Format Unix seconds as a UTC RFC 3339 timestamp (e.g. ``2026-01-01T00:00:00Z``)."""
    validated = validate_unix_seconds(unix_seconds, field="unix_seconds")
    dt = datetime.fromtimestamp(validated, tz=timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _normalized_optional_str(config: Mapping[str, Any], key: str) -> str | None:
    raw = config.get(key)
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise ValueError(f"{key} must be a string.")
    stripped = raw.strip()
    if not stripped:
        return None
    return stripped


def has_payment_credentials(config: Mapping[str, Any]) -> bool:
    """Return True when both payment_api_key and payment_api_secret are configured."""
    return bool(
        _normalized_optional_str(config, "payment_api_key")
        and _normalized_optional_str(config, "payment_api_secret")
    )


def has_payout_credentials(config: Mapping[str, Any]) -> bool:
    """Return True when both payout_api_key and payout_api_secret are configured."""
    return bool(
        _normalized_optional_str(config, "payout_api_key")
        and _normalized_optional_str(config, "payout_api_secret")
    )


def validate_tap_config(config: Mapping[str, Any]) -> dict[str, Any]:
    """Validate tap-paymos runtime configuration and fail closed on invalid inputs."""
    allow_insecure_http = config.get("allow_insecure_http", False)
    if not isinstance(allow_insecure_http, bool):
        raise ValueError("allow_insecure_http must be a boolean.")

    api_url = validate_api_url(
        config.get("api_url", DEFAULT_API_URL),
        allow_insecure_http=allow_insecure_http,
    )

    page_size = config.get("page_size", DEFAULT_PAGE_SIZE)
    if isinstance(page_size, bool) or not isinstance(page_size, int):
        raise ValueError("page_size must be an integer between 1 and 100.")
    if page_size < MIN_PAGE_SIZE or page_size > MAX_PAGE_SIZE:
        raise ValueError(
            f"page_size must be between {MIN_PAGE_SIZE} and {MAX_PAGE_SIZE}, got {page_size}."
        )

    lookback_window_seconds = config.get(
        "lookback_window_seconds", DEFAULT_LOOKBACK_WINDOW_SECONDS
    )
    if isinstance(lookback_window_seconds, bool) or not isinstance(
        lookback_window_seconds, int
    ):
        raise ValueError(
            "lookback_window_seconds must be an integer between "
            f"{MIN_LOOKBACK_WINDOW_SECONDS} and {MAX_LOOKBACK_WINDOW_SECONDS}."
        )
    if (
        lookback_window_seconds < MIN_LOOKBACK_WINDOW_SECONDS
        or lookback_window_seconds > MAX_LOOKBACK_WINDOW_SECONDS
    ):
        raise ValueError(
            f"lookback_window_seconds must be between {MIN_LOOKBACK_WINDOW_SECONDS} "
            f"and {MAX_LOOKBACK_WINDOW_SECONDS}, got {lookback_window_seconds}."
        )

    payment_key = _normalized_optional_str(config, "payment_api_key")
    payment_secret = _normalized_optional_str(config, "payment_api_secret")
    payout_key = _normalized_optional_str(config, "payout_api_key")
    payout_secret = _normalized_optional_str(config, "payout_api_secret")

    if bool(payment_key) != bool(payment_secret):
        raise ValueError(
            "payment_api_key and payment_api_secret must both be provided together."
        )
    if bool(payout_key) != bool(payout_secret):
        raise ValueError(
            "payout_api_key and payout_api_secret must both be provided together."
        )
    if not payment_key and not payout_key:
        raise ValueError(
            "At least one Paymos API credential pair is required: provide "
            "(payment_api_key and payment_api_secret) and/or "
            "(payout_api_key and payout_api_secret)."
        )

    if payment_key and payment_key.startswith("rk_"):
        raise ValueError(
            "payment_api_key appears to be a Payout (rk_) key; configure it under payout_api_key."
        )
    if payout_key and payout_key.startswith("pk_"):
        raise ValueError(
            "payout_api_key appears to be a Payment (pk_) key; configure it under payment_api_key."
        )

    start_date_raw = _normalized_optional_str(config, "start_date")
    start_date_dt = parse_start_date(start_date_raw) if start_date_raw else None

    return {
        "api_url": api_url,
        "allow_insecure_http": allow_insecure_http,
        "page_size": page_size,
        "lookback_window_seconds": lookback_window_seconds,
        "payment_api_key": payment_key,
        "payment_api_secret": payment_secret,
        "payout_api_key": payout_key,
        "payout_api_secret": payout_secret,
        "start_date": start_date_dt,
    }
