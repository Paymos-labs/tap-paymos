# Changelog

All notable changes to `tap-paymos` are documented in this file.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [1.0.0] - 2026-12-08

### Added

- Initial production release of `tap-paymos` built on the Meltano Singer SDK (`singer-sdk>=0.52.0,<1.0.0`).
- Canonical Paymos HMAC-SHA256 request signing (`Authorization: HMAC-SHA256 {api_key}:{base64_signature}` + `X-Request-Timestamp`), matching the official Paymos SDK conformance vectors including empty-body signing and RFC 3986 sorted query canonicalization.
- Separate support for Payment (`pk_`) and Payout (`rk_`) API credentials with dynamic stream discovery (`dynamic_catalog = True`) based on configured key pairs:
  - Payment key streams: `invoices` (`GET /v1/invoices`), `refunds` (`GET /v1/refunds`), `payment_channels` (`GET /v1/payment-channels`), `payment_channel_deposits` (`GET /v1/payment-channel-deposits`).
  - Payout key streams: `withdrawals` (`GET /v1/withdrawals`), `balances` (`GET /v1/balances`).
- Configurable `lookback_window_seconds` (default `86400` / 24h, range `0..2592000`) for `invoices`, `refunds`, and `withdrawals` so post-creation status transitions (`paid`, `completed`, `failed`, `paid_late_at`) are captured and upserted on primary keys.
- Persistent monotonic feed cursor state (`feed_cursor`, `feed_confirmed_from`, `last_confirmed_at`) for `payment_channel_deposits` with out-of-order `confirmed_at` preservation, empty-page `blocked` warning surfacing, and automatic single-retry recovery on `400 pagination_cursor_invalid`.
- Forward-only cursor pagination with full repeated-cursor cycle detection, explicit 30s timeouts, redirect rejection (`allow_redirects=False`), and retry/backoff on HTTP `429` (honoring `Retry-After`) and `5xx`.
- Strict fail-closed configuration validation (HTTPS required by default, loopback-only `http://` opt-in via `allow_insecure_http`, non-root path / embedded credential / invalid port / control-character rejection, paired key/secret checks, bounded `page_size` `1..100`, Python 3.10-safe ISO 8601 `start_date` parsing) while preserving credential-free `--about`, `--version`, and `--help` execution for Meltano Hub discovery.
- Complete test suite covering Paymos SDK signing conformance vectors, config validation, Singer CLI metadata and capabilities alignment, and end-to-end multi-page sync against a live local HTTP mock server.
