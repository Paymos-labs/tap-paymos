"""Configuration validation, schema contract, and dynamic stream discovery tests."""

from __future__ import annotations

import pytest
from singer_sdk.exceptions import ConfigValidationError

from tap_paymos.config import (
    MAX_UNIX_SECONDS,
    format_rfc3339_utc,
    parse_start_date,
    validate_api_url,
)
from tap_paymos.schemas import REFUNDS_SCHEMA, WITHDRAWALS_SCHEMA
from tap_paymos.tap import TapPaymos


def test_missing_all_credentials_fails_closed() -> None:
    with pytest.raises(ConfigValidationError, match="Config validation failed"):
        TapPaymos(config={"api_url": "https://api.paymos.io"})


@pytest.mark.parametrize(
    "config",
    [
        {"payment_api_key": "pk_test_only"},
        {"payment_api_secret": "sk_test_only"},
        {"payout_api_key": "rk_test_only"},
        {"payout_api_secret": "sk_test_only"},
        {
            "payment_api_key": "pk_test_key",
            "payment_api_secret": "sk_test_secret",
            "payout_api_key": "rk_test_missing_secret",
        },
        {
            "payout_api_key": "rk_test_key",
            "payout_api_secret": "sk_test_secret",
            "payment_api_secret": "sk_test_missing_key",
        },
        {
            "payment_api_key": "rk_test_wrong_slot",
            "payment_api_secret": "sk_test_secret",
        },
        {
            "payout_api_key": "pk_test_wrong_slot",
            "payout_api_secret": "sk_test_secret",
        },
    ],
)
def test_mismatched_or_swapped_credentials_fail_closed(config: dict) -> None:
    with pytest.raises(ConfigValidationError):
        TapPaymos(config=config)


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://api.paymos.io",
        "http://127.0.0.1:8000",
        "ftp://api.paymos.io",
        "https://user:pass@api.paymos.io",
        "https://user@api.paymos.io",
        "https://api.paymos.io/v1",
        "https://api.paymos.io/prefix/",
        "https://api.paymos.io:",
        "https://[::1]:",
        "https://api.paymos.io:0",
        "https://api.paymos.io:65536",
        "https://api.paymos.io:abc",
        "https://api.paymos.io?foo=bar",
        "https://api.paymos.io?",
        "https://api.paymos.io#frag",
        "https://api.paymos.io#",
        " https://api.paymos.io",
        "https://api.paymos.io ",
        "https://api.paymos.io\r\nX-Inject: 1",
        "https://api.paymos.io\x00",
        "https://api.paymos.io\x7f",
        "not-a-url",
        "",
    ],
)
def test_invalid_or_insecure_api_url_rejected_by_default(bad_url: str) -> None:
    with pytest.raises(ValueError):
        validate_api_url(bad_url)

    with pytest.raises(ConfigValidationError):
        TapPaymos(
            config={
                "api_url": bad_url,
                "payment_api_key": "pk_test_key",
                "payment_api_secret": "sk_test_secret",
            }
        )


@pytest.mark.parametrize(
    "non_loopback_http",
    [
        "http://api.paymos.io",
        "http://example.com:8080",
        "http://192.168.1.50:8080",
        "http://10.0.0.1",
        "http://127.0.0.1:8080/v1",
        "http://user:pass@127.0.0.1:9999",
        "http://127.0.0.1:",
        "http://[::1]:",
        "http://127.0.0.1:0",
        "http://127.0.0.1:70000",
        "http://127.0.0.1:8080?",
        "http://127.0.0.1:8080#",
    ],
)
def test_allow_insecure_http_still_rejects_non_loopback_and_malformed_urls(
    non_loopback_http: str,
) -> None:
    with pytest.raises(ValueError):
        validate_api_url(non_loopback_http, allow_insecure_http=True)


def test_api_url_accepts_valid_https_and_loopback_http_and_strips_slash() -> None:
    assert validate_api_url("https://api.paymos.io/") == "https://api.paymos.io"
    assert validate_api_url("https://api.paymos.io:443/") == "https://api.paymos.io:443"
    assert (
        validate_api_url("http://127.0.0.1:9999/", allow_insecure_http=True)
        == "http://127.0.0.1:9999"
    )
    assert (
        validate_api_url("http://localhost:8080/", allow_insecure_http=True)
        == "http://localhost:8080"
    )
    assert (
        validate_api_url("http://[::1]:8080/", allow_insecure_http=True)
        == "http://[::1]:8080"
    )


@pytest.mark.parametrize("bad_page_size", [0, -1, 101, 500, True, "50"])
def test_page_size_bounds_enforced(bad_page_size: object) -> None:
    with pytest.raises(ConfigValidationError):
        TapPaymos(
            config={
                "payment_api_key": "pk_test_key",
                "payment_api_secret": "sk_test_secret",
                "page_size": bad_page_size,
            }
        )


@pytest.mark.parametrize("bad_lookback", [-1, 2_592_001, True, "86400"])
def test_lookback_window_seconds_bounds_enforced(bad_lookback: object) -> None:
    with pytest.raises(ConfigValidationError):
        TapPaymos(
            config={
                "payment_api_key": "pk_test_key",
                "payment_api_secret": "sk_test_secret",
                "lookback_window_seconds": bad_lookback,
            }
        )


def test_start_date_parsing_fractional_seconds_and_unix_bounds() -> None:
    dt = parse_start_date("2026-01-15T12:30:00Z")
    assert int(dt.timestamp()) == 1768480200
    assert format_rfc3339_utc(1768480200) == "2026-01-15T12:30:00Z"

    # Arbitrary fractional second lengths (Python 3.10-safe normalization)
    for iso in (
        "2026-01-15T12:30:00.5Z",
        "2026-01-15T12:30:00.12Z",
        "2026-01-15T12:30:00.12345Z",
        "2026-01-15T12:30:00.123456789Z",
    ):
        assert int(parse_start_date(iso).timestamp()) == 1768480200

    dt_offset = parse_start_date("2026-01-15T15:30:00+03:00")
    assert int(dt_offset.timestamp()) == 1768480200

    # Valid Paymos Unix bounds (0 .. 253_402_300_799)
    assert int(parse_start_date("1970-01-01T00:00:00Z").timestamp()) == 0
    assert int(parse_start_date("9999-12-31T23:59:59Z").timestamp()) == MAX_UNIX_SECONDS

    with pytest.raises(ValueError):
        parse_start_date("1969-12-31T23:59:59Z")
    with pytest.raises(ValueError):
        parse_start_date("1969-12-31T23:59:59.5Z")
    with pytest.raises(ValueError):
        parse_start_date("9999-12-31T23:59:59-01:00")
    with pytest.raises(ValueError):
        parse_start_date("0001-01-01T00:00:00+01:00")
    with pytest.raises(ValueError):
        format_rfc3339_utc(-1)
    with pytest.raises(ValueError):
        format_rfc3339_utc(MAX_UNIX_SECONDS + 1)

    with pytest.raises(ConfigValidationError):
        TapPaymos(
            config={
                "payment_api_key": "pk_test_key",
                "payment_api_secret": "sk_test_secret",
                "start_date": "not-a-timestamp",
            }
        )


def test_withdrawals_schema_matches_list_wire_contract_and_refunds_keeps_tx_fields() -> None:
    withdrawal_props = WITHDRAWALS_SCHEMA["properties"]
    assert "tx_hash" not in withdrawal_props
    assert "explorer_url" not in withdrawal_props
    assert {"withdrawal_id", "external_order_id", "amount", "currency", "network"}.issubset(
        withdrawal_props.keys()
    )

    refund_props = REFUNDS_SCHEMA["properties"]
    assert "tx_hash" in refund_props
    assert "explorer_url" in refund_props


def test_discover_streams_payment_only() -> None:
    tap = TapPaymos(
        config={
            "payment_api_key": "pk_test_key",
            "payment_api_secret": "sk_test_secret",
        }
    )
    stream_names = [s.name for s in tap.discover_streams()]
    assert stream_names == [
        "invoices",
        "refunds",
        "payment_channels",
        "payment_channel_deposits",
    ]


def test_discover_streams_payout_only() -> None:
    tap = TapPaymos(
        config={
            "payout_api_key": "rk_test_key",
            "payout_api_secret": "sk_test_secret",
        }
    )
    stream_names = [s.name for s in tap.discover_streams()]
    assert stream_names == ["withdrawals", "balances"]


def test_discover_streams_both_credential_pairs() -> None:
    tap = TapPaymos(
        config={
            "payment_api_key": "pk_test_key",
            "payment_api_secret": "sk_test_secret",
            "payout_api_key": "rk_test_key",
            "payout_api_secret": "sk_test_secret",
            "page_size": 100,
            "lookback_window_seconds": 3600,
            "start_date": "2026-01-01T00:00:00Z",
        }
    )
    stream_names = [s.name for s in tap.discover_streams()]
    assert stream_names == [
        "invoices",
        "refunds",
        "payment_channels",
        "payment_channel_deposits",
        "withdrawals",
        "balances",
    ]
