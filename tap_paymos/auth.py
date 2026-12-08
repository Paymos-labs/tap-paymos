"""Canonical Paymos HMAC-SHA256 request signing and Singer SDK authenticator.

Matches ``plugins/python-sdk/src/paymos/signing.py`` and the Paymos SDK
conformance contract byte-for-byte:

- Headers:
    ``Authorization: HMAC-SHA256 {api_key}:{base64_signature}``
    ``X-Request-Timestamp: {unix_seconds}``
- Canonical payload:
    ``{timestamp}\\n{UPPERCASE_METHOD}\\n{path}\\n{query}\\n{body_hash}``
- ``body_hash`` is the lowercase hex SHA-256 of the raw request bytes, or the
  empty string ``""`` when the request has no body (never ``sha256("")``).
- ``query`` keeps its leading ``?`` when non-empty and is sorted/encoded per
  RFC 3986 (``safe="-._~"``).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import time
from collections.abc import Callable, Mapping, Sequence
from urllib.parse import quote, urlsplit

import requests
from singer_sdk.authenticators import APIAuthenticatorBase


def sha256_hex(body: str | bytes | bytearray | memoryview | None) -> str:
    """Return lowercase hex SHA-256 of raw body bytes, or ``""`` when empty."""
    if body is None:
        return ""
    if isinstance(body, str):
        raw = body.encode("utf-8")
    elif isinstance(body, (bytes, bytearray, memoryview)):
        raw = bytes(body)
    else:
        raise TypeError(f"Unsupported request body type for SHA-256 hashing: {type(body).__name__}")
    if not raw:
        return ""
    return hashlib.sha256(raw).hexdigest()


def string_to_sign(
    timestamp: str | int,
    method: str,
    path: str,
    query: str = "",
    body: str | bytes | bytearray | memoryview | None = "",
) -> str:
    """Build the canonical Paymos string to sign."""
    body_hash = sha256_hex(body)
    return f"{timestamp}\n{method.upper()}\n{path}\n{query}\n{body_hash}"


def sign(secret: str, value: str) -> str:
    """Compute the base64-encoded HMAC-SHA256 signature of ``value``."""
    digest = hmac.new(secret.encode("utf-8"), value.encode("utf-8"), hashlib.sha256).digest()
    return base64.b64encode(digest).decode("ascii")


def authorization_header(
    api_key: str,
    api_secret: str,
    timestamp: str | int,
    method: str,
    path: str,
    query: str = "",
    body: str | bytes | bytearray | memoryview | None = "",
) -> str:
    """Build the ``Authorization`` header value for a Paymos Merchant API request."""
    signature = sign(api_secret, string_to_sign(timestamp, method, path, query, body))
    return f"HMAC-SHA256 {api_key}:{signature}"


def encode_path_segment(value: str) -> str:
    """Percent-encode a single URL path segment per RFC 3986."""
    return quote(str(value), safe="-._~")


def build_query(filters: Mapping[str, object]) -> str:
    """Build a canonical RFC 3986 sorted query string (including leading ``?`` when non-empty)."""
    parts: list[str] = []
    for key in sorted(filters):
        raw = filters[key]
        if raw is None:
            continue
        if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes, bytearray)):
            values = sorted(raw, key=str)
            if not values:
                raise ValueError(f"Paymos list filter cannot be empty: {key}")
        else:
            values = [raw]
        for value in values:
            if isinstance(value, bool) or not isinstance(value, (str, int)) or str(value) == "":
                raise ValueError(f"Invalid Paymos list filter: {key}")
            parts.append(f"{quote(key, safe='-._~')}={quote(str(value), safe='-._~')}")
    return "?" + "&".join(parts) if parts else ""


def sign_headers(
    api_key: str,
    api_secret: str,
    timestamp: str | int,
    method: str,
    path: str,
    query: str = "",
    body: str | bytes | bytearray | memoryview | None = "",
) -> dict[str, str]:
    """Return both canonical Paymos authentication headers for a request."""
    ts = str(timestamp)
    return {
        "Authorization": authorization_header(api_key, api_secret, ts, method, path, query, body),
        "X-Request-Timestamp": ts,
    }


class PaymosHmacAuthenticator(APIAuthenticatorBase):
    """Singer SDK authenticator signing every outgoing request with Paymos HMAC-SHA256."""

    def __init__(
        self,
        *,
        api_key: str,
        api_secret: str,
        clock: Callable[[], float] = time.time,
    ) -> None:
        super().__init__()
        if not api_key or not api_key.strip():
            raise ValueError("api_key must be a non-empty string.")
        if not api_secret or not api_secret.strip():
            raise ValueError("api_secret must be a non-empty string.")
        self._api_key = api_key.strip()
        self._api_secret = api_secret.strip()
        self._clock = clock

    def authenticate_request(
        self,
        request: requests.PreparedRequest,
    ) -> requests.PreparedRequest:
        """Attach ``Authorization`` and ``X-Request-Timestamp`` headers to a prepared request."""
        if not request.url:
            raise ValueError("PreparedRequest.url must be set before HMAC signing.")

        parsed = urlsplit(request.url)
        method = (request.method or "GET").upper()
        path = parsed.path or "/"
        query = f"?{parsed.query}" if parsed.query else ""
        timestamp = str(int(self._clock()))

        headers = sign_headers(
            api_key=self._api_key,
            api_secret=self._api_secret,
            timestamp=timestamp,
            method=method,
            path=path,
            query=query,
            body=request.body,
        )
        request.headers.update(headers)
        return request
