"""TapPaymos entrypoint and Singer configuration schema."""

from __future__ import annotations

from typing import ClassVar

from singer_sdk import Stream, Tap
from singer_sdk import typing as th
from singer_sdk.exceptions import ConfigValidationError
from singer_sdk.helpers.capabilities import (
    CapabilitiesEnum,
    PluginCapabilities,
    TapCapabilities,
)

from tap_paymos.config import (
    DEFAULT_API_URL,
    DEFAULT_LOOKBACK_WINDOW_SECONDS,
    DEFAULT_PAGE_SIZE,
    MAX_LOOKBACK_WINDOW_SECONDS,
    MAX_PAGE_SIZE,
    MIN_LOOKBACK_WINDOW_SECONDS,
    MIN_PAGE_SIZE,
    has_payment_credentials,
    has_payout_credentials,
    validate_tap_config,
)
from tap_paymos.streams import PAYMENT_STREAM_TYPES, PAYOUT_STREAM_TYPES


class PaymosTapCapabilities(CapabilitiesEnum):
    """Additional Paymos tap capabilities advertised in Singer `--about` output."""

    START_DATE = "start-date"


class TapPaymos(Tap):
    """Meltano / Singer tap for the Paymos Merchant API."""

    name = "tap-paymos"
    package_name = "tap-paymos"
    dynamic_catalog: bool = True

    capabilities: ClassVar[list[CapabilitiesEnum]] = [
        TapCapabilities.CATALOG,
        TapCapabilities.STATE,
        TapCapabilities.DISCOVER,
        PaymosTapCapabilities.START_DATE,
        PluginCapabilities.ABOUT,
        PluginCapabilities.STREAM_MAPS,
        PluginCapabilities.FLATTENING,
        PluginCapabilities.BATCH,
        PluginCapabilities.STRUCTURED_LOGGING,
    ]

    config_jsonschema = th.PropertiesList(
        th.Property(
            "api_url",
            th.StringType,
            default=DEFAULT_API_URL,
            title="API URL",
            description=(
                "Base URL for the Paymos Merchant API (default https://api.paymos.io). "
                "The same host serves both Sandbox (pk_test_/rk_test_) and Production "
                "(pk_live_/rk_live_) credentials. Must point to the API root with HTTPS "
                "(http:// is allowed only for loopback hosts when allow_insecure_http=true)."
            ),
        ),
        th.Property(
            "allow_insecure_http",
            th.BooleanType,
            default=False,
            title="Allow Insecure HTTP",
            description=(
                "Allow plain http:// api_url strictly for loopback hosts (localhost, "
                "127.0.0.1, ::1) during local mock testing only. Never enable in production."
            ),
        ),
        th.Property(
            "payment_api_key",
            th.StringType,
            title="Payment API Key",
            description=(
                "Paymos Payment API key (pk_test_... or pk_live_...) authorizing "
                "invoices, refunds, payment_channels, and payment_channel_deposits."
            ),
        ),
        th.Property(
            "payment_api_secret",
            th.StringType,
            secret=True,
            title="Payment API Secret",
            description=(
                "Paymos Payment API HMAC-SHA256 signing secret paired with payment_api_key."
            ),
        ),
        th.Property(
            "payout_api_key",
            th.StringType,
            title="Payout API Key",
            description=(
                "Paymos Payout API key (rk_test_... or rk_live_...) authorizing "
                "withdrawals and balances."
            ),
        ),
        th.Property(
            "payout_api_secret",
            th.StringType,
            secret=True,
            title="Payout API Secret",
            description=(
                "Paymos Payout API HMAC-SHA256 signing secret paired with payout_api_key."
            ),
        ),
        th.Property(
            "start_date",
            th.DateTimeType,
            title="Start Date",
            description=(
                "Optional ISO 8601 / RFC 3339 UTC timestamp bounding initial incremental "
                "syncs (e.g. 2026-01-01T00:00:00Z)."
            ),
        ),
        th.Property(
            "page_size",
            th.IntegerType(minimum=MIN_PAGE_SIZE, maximum=MAX_PAGE_SIZE),
            default=DEFAULT_PAGE_SIZE,
            title="Page Size",
            description=(
                "Number of records requested per page for paginated endpoints (1 to 100)."
            ),
        ),
        th.Property(
            "lookback_window_seconds",
            th.IntegerType(
                minimum=MIN_LOOKBACK_WINDOW_SECONDS,
                maximum=MAX_LOOKBACK_WINDOW_SECONDS,
            ),
            default=DEFAULT_LOOKBACK_WINDOW_SECONDS,
            title="Lookback Window (Seconds)",
            description=(
                "Overlap window (seconds, default 86400 / 24h, max 2592000 / 30d) "
                "subtracted from saved created_at bookmarks on invoices, refunds, and "
                "withdrawals (and stale payment_channel_deposits cursor fallback) so "
                "post-creation status updates are captured and upserted on primary keys."
            ),
        ),
    ).to_dict()

    def _validate_config(self, *, raise_errors: bool = True) -> list[str]:
        """Run JSON Schema checks plus Paymos fail-closed security and credential rules."""
        errors = super()._validate_config(raise_errors=False)
        try:
            validate_tap_config(self._config)
        except ValueError as exc:
            errors.append(str(exc))

        if errors:
            summary = "Config validation failed"
            if raise_errors:
                raise ConfigValidationError(
                    summary,
                    errors=errors,
                    schema=self.config_jsonschema,
                )
            self.logger.warning(summary)

        return errors

    def discover_streams(self) -> list[Stream]:
        """Register only streams supported by the configured Paymos credential pairs."""
        self._validate_config(raise_errors=True)
        streams: list[Stream] = []
        if has_payment_credentials(self.config):
            streams.extend(stream_cls(self) for stream_cls in PAYMENT_STREAM_TYPES)
        if has_payout_credentials(self.config):
            streams.extend(stream_cls(self) for stream_cls in PAYOUT_STREAM_TYPES)
        return streams


if __name__ == "__main__":
    TapPaymos.cli()
