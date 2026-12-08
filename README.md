# tap-paymos

Official [Meltano](https://meltano.com) / [Singer](https://hub.meltano.com/singer/spec) extractor for the **[Paymos Merchant API](https://paymos.io)**, built with the [Meltano Singer SDK](https://sdk.meltano.com).

[![Meltano Singer SDK](https://img.shields.io/badge/Singer%20SDK-Meltano-blueviolet)](https://sdk.meltano.com)
[![Python 3.10+](https://img.shields.io/badge/python-3.10%20%7C%203.11%20%7C%203.12%20%7C%203.13-blue)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](https://github.com/Paymos-labs/tap-paymos/blob/v1.0.0/LICENSE)

![Paymos — From invoice to settled balance](https://raw.githubusercontent.com/Paymos-labs/tap-paymos/v1.0.0/docs/images/paymos-overview.webp)

---

## About Paymos

[Paymos](https://paymos.io) is a custodial crypto payment processor accepting **4 stablecoins** (`USDT`, `USDC`, `USD1`, `DAI`) and **1 gold-backed asset** (`XAUT`) across **13 mainnet deposit networks** (`TRC20`, `ERC20`, `BEP20`, `POLYGON`, `ARBITRUM`, `OPTIMISM`, `BASE`, `TON`, `AVAX`, `SOL`, `NEAR`, `PLASMA`, `SUI`) and **11 withdrawal networks** (`NEAR` and `SUI` are deposit-only) into a unified merchant balance per asset kept separately in the Paymos double-entry ledger.

- **Pricing:** Standard **1.0%** per settled incoming transfer (high-volume merchants may qualify for a reduced **0.3%** rate on request), **0%** Paymos withdrawal commission (only the disclosed, subsidised network fee applies), no monthly fees, and no rolling reserves.
- **Least-Privilege Credentials:** Separate **Payment (`pk_`)** and **Payout (`rk_`)** HMAC-SHA256 API keys on a single base URL (`https://api.paymos.io`) for both Sandbox (`pk_test_*` / `rk_test_*`) and Production (`pk_live_*` / `rk_live_*`).
- **Resources:** [Website](https://paymos.io) · [Documentation](https://paymos.io/docs/overview) · [Server SDKs](https://paymos.io/docs/server-sdks) · [Webhooks](https://paymos.io/docs/webhooks) · [YouTube (`@paymos_io`)](https://www.youtube.com/@paymos_io)

---

## Capabilities

`tap-paymos` declares and supports the following Singer / Meltano capabilities (matching `tap-paymos --about --format=json` and `meltano.yml` verbatim):

- `catalog`
- `state`
- `discover`
- `start-date`
- `about`
- `stream-maps`
- `schema-flattening`
- `batch`
- `structured-logging`

---

## Streams

`tap-paymos` dynamically discovers **only** the streams authorized by the credentials you configure. Configure a Payment (`pk_`) key pair for payment/checkout analytics, a Payout (`rk_`) key pair for treasury and withdrawal reconciliation, or both for complete ledger visibility.

| Stream | Endpoint | API Key Required | Primary Key | Replication Method | Replication Key | Incremental Filter Format |
|---|---|---|---|---|---|---|
| `invoices` | `GET /v1/invoices` | Payment (`pk_`) | `invoice_id` | `INCREMENTAL` | `created_at` | `created_from` (Unix seconds, with lookback) |
| `refunds` | `GET /v1/refunds` | Payment (`pk_`) | `withdrawal_id` | `INCREMENTAL` | `created_at` | `created_from` (RFC 3339 UTC, with lookback) |
| `payment_channels` | `GET /v1/payment-channels` | Payment (`pk_`) | `id` | `FULL_TABLE` | — | — |
| `payment_channel_deposits` | `GET /v1/payment-channel-deposits` | Payment (`pk_`) | `id` | `INCREMENTAL` | `confirmed_at` | Persisted `cursor` feed (+ initial `confirmed_from` Unix seconds) |
| `withdrawals` | `GET /v1/withdrawals` | Payout (`rk_`) | `withdrawal_id` | `INCREMENTAL` | `created_at` | `created_from` (Unix seconds, with lookback) |
| `balances` | `GET /v1/balances` | Payout (`rk_`) | `currency` | `FULL_TABLE` | — | — |

### Pagination, Lookback & Incremental Semantics

- **Mutable-record catch-up (`invoices`, `refunds`, `withdrawals`):** Paymos list endpoints filter by `created_from` (not `updated_from`) and return newest records first (`is_sorted = False`). On incremental runs resuming from a saved `created_at` bookmark, `tap-paymos` subtracts `lookback_window_seconds` (default `86400` / 24 hours, clamped to `>= 0`) so records created before the previous watermark that later transition to `paid`, `paid_over`, `completed`, `failed`, `cancelled`, or record `paid_late_at` are re-fetched and upserted cleanly on their primary keys (`invoice_id` / `withdrawal_id`). Set `lookback_window_seconds` higher (up to `2592000` / 30 days) for longer late-payment catch-up windows, or `0` to disable overlap.
- **Forward-only keyset cursors (`invoices`, `refunds`, `payment_channels`, `withdrawals`):** Paginates using `cursor` and `limit` (`1..100`) until `next_cursor` is `null`, with full repeated-cursor cycle detection.
- **Confirmed-only monotonic feed (`payment_channel_deposits`):** `GET /v1/payment-channel-deposits` is a monotonic publication-position feed where `confirmed_from` is only an initial-sync lower bound (bound into the server's cursor fingerprint) and `next_cursor` is always non-null even on empty pages. `tap-paymos` persists `feed_cursor`, `feed_confirmed_from`, and `last_confirmed_at` in Singer stream state on every page (including empty pages), resumes subsequent syncs directly from the saved cursor so deposits with out-of-order `confirmed_at` timestamps are never skipped, logs a warning with `deposit_id` and `reason` whenever Paymos surfaces a `blocked` feed position (even when `items` is empty), and automatically recovers once from `400 pagination_cursor_invalid` (e.g. after 24h cursor expiry or API key scope changes) by falling back to `max(0, last_confirmed_at - lookback_window_seconds)` (or `start_date`) with downstream deduplication on `id`.
- **Balances snapshot (`balances`):** `GET /v1/balances` returns a top-level JSON array of `{currency, available}` entries with no pagination parameters.
- **Precision-safe amounts:** All monetary amounts (`amount`, `fee`, `gross`, `net`, `available`, `minimum_deposit`) remain decimal strings matching the Paymos API wire contract so downstream warehouses avoid IEEE-754 precision loss.

---

## Installation

### With Meltano

Add `tap-paymos` from Meltano Hub or directly from GitHub:

```bash
# Once listed on Meltano Hub:
meltano add extractor tap-paymos

# Or install directly from the v1.0.0 release tag:
pip install "git+https://github.com/Paymos-labs/tap-paymos.git@v1.0.0"
```

### Standalone CLI

```bash
pip install "git+https://github.com/Paymos-labs/tap-paymos.git@v1.0.0"
tap-paymos --version
tap-paymos --about --format=json
```

---

## Configuration

Create your Payment (`pk_`) and/or Payout (`rk_`) API keys in the Paymos Dashboard under **Developer -> API Keys**.

![Paymos Dashboard — Payment and Payout API keys](https://raw.githubusercontent.com/Paymos-labs/tap-paymos/v1.0.0/docs/images/api-keys.webp)

### Settings

| Setting | Type | Required | Default | Description |
|---|---|---|---|---|
| `api_url` | `string` | No | `https://api.paymos.io` | Paymos Merchant API root URL. Same host for Sandbox (`pk_test_*`/`rk_test_*`) and Production (`pk_live_*`/`rk_live_*`). HTTPS required (loopback `http://` only when `allow_insecure_http=true`). Rejects embedded credentials, non-root paths, invalid ports, and control characters. |
| `allow_insecure_http` | `boolean` | No | `false` | Permit plain `http://` `api_url` strictly for loopback hosts (`localhost`, `127.0.0.1`, `::1`) during local mock testing only. Never enable in production. |
| `payment_api_key` | `string` | Conditional* | — | Payment API key (`pk_test_*` or `pk_live_*`). Enables `invoices`, `refunds`, `payment_channels`, and `payment_channel_deposits`. Must be paired with `payment_api_secret`. |
| `payment_api_secret` | `string` (secret) | Conditional* | — | Payment API HMAC-SHA256 signing secret paired with `payment_api_key`. |
| `payout_api_key` | `string` | Conditional* | — | Payout API key (`rk_test_*` or `rk_live_*`). Enables `withdrawals` and `balances`. Must be paired with `payout_api_secret`. |
| `payout_api_secret` | `string` (secret) | Conditional* | — | Payout API HMAC-SHA256 signing secret paired with `payout_api_key`. |
| `start_date` | `date-time` | No | — | Optional ISO 8601 / RFC 3339 UTC timestamp bounding initial incremental syncs (e.g. `2026-01-01T00:00:00Z`). |
| `page_size` | `integer` | No | `50` | Number of records requested per page (`1` to `100`). |
| `lookback_window_seconds` | `integer` | No | `86400` | Overlap window in seconds (`0` to `2592000`, default 24h) subtracted from saved `created_at` bookmarks on `invoices`, `refunds`, and `withdrawals` (and stale `payment_channel_deposits` cursor fallback) to capture post-creation status changes. |

\* At least one complete credential pair (`payment_api_key` + `payment_api_secret` and/or `payout_api_key` + `payout_api_secret`) is required to discover or sync streams. Metadata commands (`--about`, `--version`, `--help`) run without credentials.

### Meltano Configuration Example

```bash
# Payment-key streams (invoices, refunds, payment_channels, payment_channel_deposits)
meltano config tap-paymos set payment_api_key "pk_live_..."
meltano config tap-paymos set payment_api_secret "sk_live_..."

# Optional Payout-key streams (withdrawals, balances)
meltano config tap-paymos set payout_api_key "rk_live_..."
meltano config tap-paymos set payout_api_secret "sk_live_..."

# Optional incremental start date, page size, and lookback window
meltano config tap-paymos set start_date "2026-01-01T00:00:00Z"
meltano config tap-paymos set page_size 50
meltano config tap-paymos set lookback_window_seconds 86400

# Test discovery and run an ELT pipeline
meltano invoke tap-paymos --discover
meltano run tap-paymos target-jsonl
```

### Standalone `config.json` Example

```json
{
  "api_url": "https://api.paymos.io",
  "payment_api_key": "pk_live_...",
  "payment_api_secret": "sk_live_...",
  "payout_api_key": "rk_live_...",
  "payout_api_secret": "sk_live_...",
  "start_date": "2026-01-01T00:00:00Z",
  "page_size": 50,
  "lookback_window_seconds": 86400
}
```

```bash
tap-paymos --config config.json --discover > catalog.json
tap-paymos --config config.json --catalog catalog.json
```

---

## Authentication & Security

Every API request is signed with the canonical Paymos HMAC-SHA256 request-signing scheme (verified against the official Paymos SDK conformance vectors):

- Headers sent on the wire:
  - `Authorization: HMAC-SHA256 {api_key}:{base64_signature}`
  - `X-Request-Timestamp: {unix_seconds}`
- Canonical payload:
  ```text
  {timestamp}\n{UPPERCASE_METHOD}\n{path}\n{canonical_query}\n{body_sha256_hex_or_empty}
  ```
- Query parameters are sorted lexicographically by key and value and percent-encoded per RFC 3986 (`safe="-._~"`), keeping the leading `?` when non-empty.
- Requests without a body sign an empty string as the final line (never `sha256("")`).
- HTTP redirects are explicitly rejected (`allow_redirects=False`) so signed `Authorization` headers are never forwarded to another origin or downgraded to plain HTTP.
- Explicit request timeouts (30s) and exponential backoff retries handle transient HTTP `429` (respecting `Retry-After`) and `5xx` responses cleanly.

![Paymos Merchant API Playground — HMAC-SHA256 request signing](https://raw.githubusercontent.com/Paymos-labs/tap-paymos/v1.0.0/docs/images/endpoint-playground.webp)

![Paymos Dashboard — Settled invoice and on-chain confirmation details](https://raw.githubusercontent.com/Paymos-labs/tap-paymos/v1.0.0/docs/images/order-paid-dashboard.webp)

---

## Video Walkthroughs (`@paymos_io`)

| Walkthrough | Video |
|---|---|
| Paymos Overview (1% standard fee, custodial crypto gateway) | [Watch on YouTube](https://www.youtube.com/watch?v=SU3B0VGn7ng) |
| Merchant API Quickstart (HMAC signing & webhooks) | [Watch on YouTube](https://www.youtube.com/watch?v=aHQfHszuRBo) |
| Invoices vs Client Wallets (Payment Channels) | [Watch on YouTube](https://www.youtube.com/watch?v=surOI3UMCUg) |
| Refunds, Overpaid & Underpaid Handling | [Watch on YouTube](https://www.youtube.com/watch?v=_zjv4i6DSo8) |
| Team Roles, Whitelists & Mass Payouts | [Watch on YouTube](https://www.youtube.com/watch?v=WoKXBUZLeFI) |

---

## Development & Testing

```bash
python -m venv .venv
source .venv/bin/activate  # On Windows: .venv\Scripts\activate
pip install -e ".[dev]"

# Lint and run unit, signing conformance, config validation, CLI, and live mock HTTP tests
ruff check .
pytest -v

# Verify Singer CLI discovery metadata (no credentials required)
tap-paymos --version
tap-paymos --about --format=json

# Build and validate sdist and wheel
python -m build
twine check dist/*
```

---

## License

MIT — Copyright (c) 2026 Paymos Labs. See [LICENSE](https://github.com/Paymos-labs/tap-paymos/blob/v1.0.0/LICENSE).
