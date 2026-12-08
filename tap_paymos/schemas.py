"""Typed Singer JSON schemas for all Paymos Merchant API streams.

Every field name, nullability rule, and wire type mirrors the canonical Paymos
Merchant API contracts and ``paymos-sdk`` models:
- Monetary amounts are decimal strings (never floats) to preserve token precision.
- Timestamps in JSON responses are integer Unix seconds.
"""

from __future__ import annotations

from singer_sdk import typing as th

INVOICES_SCHEMA = th.PropertiesList(
    th.Property("invoice_id", th.StringType, required=True),
    th.Property("project_id", th.StringType, required=True),
    th.Property("external_order_id", th.StringType, required=True),
    th.Property("client_id", th.StringType),
    th.Property("status", th.StringType, required=True),
    th.Property("is_final", th.BooleanType, required=True),
    th.Property("is_test", th.BooleanType, required=True),
    th.Property("amount", th.StringType, required=True),
    th.Property("currency", th.StringType, required=True),
    th.Property("network", th.StringType),
    th.Property("created_at", th.IntegerType, required=True),
    th.Property("expires_at", th.IntegerType),
    th.Property("completed_at", th.IntegerType),
    th.Property("paid_late_at", th.IntegerType),
).to_dict()

REFUNDS_SCHEMA = th.PropertiesList(
    th.Property("withdrawal_id", th.StringType, required=True),
    th.Property("invoice_id", th.StringType, required=True),
    th.Property("mode", th.StringType, required=True),
    th.Property("external_order_id", th.StringType, required=True),
    th.Property("status", th.StringType, required=True),
    th.Property("is_final", th.BooleanType, required=True),
    th.Property("is_test", th.BooleanType, required=True),
    th.Property("amount", th.StringType, required=True),
    th.Property("fee", th.StringType),
    th.Property("currency", th.StringType, required=True),
    th.Property("network", th.StringType, required=True),
    th.Property("destination_address", th.StringType, required=True),
    th.Property("first_sender", th.StringType, required=True),
    th.Property("tx_hash", th.StringType),
    th.Property("explorer_url", th.StringType),
    th.Property("created_at", th.IntegerType, required=True),
    th.Property("completed_at", th.IntegerType),
    th.Property("failed_at", th.IntegerType),
    th.Property("cancelled_at", th.IntegerType),
    th.Property("type", th.StringType),
    th.Property("project_id", th.StringType),
).to_dict()

PAYMENT_CHANNELS_SCHEMA = th.PropertiesList(
    th.Property("id", th.StringType, required=True),
    th.Property("project_id", th.StringType, required=True),
    th.Property("external_id", th.StringType, required=True),
    th.Property("status", th.StringType, required=True),
    th.Property("is_accepting_payments", th.BooleanType, required=True),
    th.Property("is_fully_provisioned", th.BooleanType, required=True),
    th.Property("is_test", th.BooleanType, required=True),
    th.Property("applied_fee_percent", th.NumberType, required=True),
    th.Property("customer_fee_percent", th.IntegerType, required=True),
    th.Property(
        "networks",
        th.ArrayType(
            th.ObjectType(
                th.Property("network", th.StringType, required=True),
                th.Property("status", th.StringType, required=True),
                th.Property("address", th.StringType),
                th.Property(
                    "tokens",
                    th.ArrayType(
                        th.ObjectType(
                            th.Property("symbol", th.StringType, required=True),
                            th.Property("minimum_deposit", th.StringType),
                        )
                    ),
                    required=True,
                ),
            )
        ),
        required=True,
    ),
    th.Property("created_at", th.IntegerType, required=True),
    th.Property("updated_at", th.IntegerType, required=True),
).to_dict()

PAYMENT_CHANNEL_DEPOSITS_SCHEMA = th.PropertiesList(
    th.Property("id", th.StringType, required=True),
    th.Property("payment_channel_id", th.StringType, required=True),
    th.Property("project_id", th.StringType, required=True),
    th.Property("payment_channel_external_id", th.StringType, required=True),
    th.Property("status", th.StringType, required=True),
    th.Property("is_final", th.BooleanType, required=True),
    th.Property("is_test", th.BooleanType, required=True),
    th.Property("currency", th.StringType, required=True),
    th.Property("network", th.StringType, required=True),
    th.Property("chain_id", th.IntegerType, required=True),
    th.Property("contract_address", th.StringType),
    th.Property("gross", th.StringType, required=True),
    th.Property("fee", th.StringType, required=True),
    th.Property("net", th.StringType, required=True),
    th.Property("applied_fee_percent", th.NumberType, required=True),
    th.Property("customer_fee_percent", th.IntegerType, required=True),
    th.Property("tx_hash", th.StringType, required=True),
    th.Property("transfer_id", th.StringType, required=True),
    th.Property("source_address", th.StringType),
    th.Property("destination_address", th.StringType, required=True),
    th.Property("block_height", th.IntegerType, required=True),
    th.Property("first_included_block_timestamp", th.IntegerType),
    th.Property("explorer_url", th.StringType),
    th.Property("created_at", th.IntegerType, required=True),
    th.Property("updated_at", th.IntegerType, required=True),
    th.Property("confirmed_at", th.IntegerType),
).to_dict()

WITHDRAWALS_SCHEMA = th.PropertiesList(
    th.Property("withdrawal_id", th.StringType, required=True),
    th.Property("external_order_id", th.StringType, required=True),
    th.Property("status", th.StringType, required=True),
    th.Property("is_final", th.BooleanType, required=True),
    th.Property("is_test", th.BooleanType, required=True),
    th.Property("amount", th.StringType, required=True),
    th.Property("fee", th.StringType),
    th.Property("currency", th.StringType, required=True),
    th.Property("network", th.StringType, required=True),
    th.Property("destination_address", th.StringType, required=True),
    th.Property("created_at", th.IntegerType, required=True),
    th.Property("completed_at", th.IntegerType),
    th.Property("failed_at", th.IntegerType),
    th.Property("cancelled_at", th.IntegerType),
).to_dict()

BALANCES_SCHEMA = th.PropertiesList(
    th.Property("currency", th.StringType, required=True),
    th.Property("available", th.StringType, required=True),
).to_dict()
