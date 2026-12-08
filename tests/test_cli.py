"""Real CLI invocation and Meltano Hub metadata alignment tests."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import yaml

from tap_paymos import __version__

EXPECTED_CAPABILITIES = [
    "catalog",
    "state",
    "discover",
    "start-date",
    "about",
    "stream-maps",
    "schema-flattening",
    "batch",
    "structured-logging",
]


def _tap_command(*args: str) -> list[str]:
    """Resolve the installed `tap-paymos` console script, falling back to `python -m tap_paymos`."""
    exe = shutil.which("tap-paymos")
    if exe:
        return [exe, *args]
    return [sys.executable, "-m", "tap_paymos", *args]


def test_cli_about_json_without_credentials_and_meltano_alignment() -> None:
    proc = subprocess.run(
        _tap_command("--about", "--format=json"),
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr!r}"
    payload = json.loads(proc.stdout)

    assert payload["name"] == "tap-paymos"
    assert payload["version"] == __version__
    assert payload["capabilities"] == EXPECTED_CAPABILITIES
    assert "activate-version" not in payload["capabilities"]

    props = payload["settings"]["properties"]
    expected_keys = {
        "api_url",
        "allow_insecure_http",
        "payment_api_key",
        "payment_api_secret",
        "payout_api_key",
        "payout_api_secret",
        "start_date",
        "page_size",
        "lookback_window_seconds",
    }
    assert expected_keys.issubset(props.keys())
    assert props["payment_api_secret"].get("writeOnly") is True
    assert props["payout_api_secret"].get("writeOnly") is True
    assert props["api_url"].get("default") == "https://api.paymos.io"
    assert props["page_size"].get("default") == 50
    assert props["lookback_window_seconds"].get("default") == 86400

    # Verify meltano.yml stays strictly synchronized with --about capabilities & settings
    meltano_path = Path(__file__).resolve().parents[1] / "meltano.yml"
    meltano = yaml.safe_load(meltano_path.read_text(encoding="utf-8"))
    extractor = meltano["plugins"]["extractors"][0]
    assert extractor["capabilities"] == EXPECTED_CAPABILITIES
    assert extractor["settings_group_validation"] == [
        ["payment_api_key", "payment_api_secret"],
        ["payout_api_key", "payout_api_secret"],
    ]
    meltano_setting_names = {item["name"] for item in extractor["settings"]}
    assert expected_keys == meltano_setting_names


def test_cli_version_and_help_without_credentials() -> None:
    ver = subprocess.run(
        _tap_command("--version"),
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert ver.returncode == 0, f"stderr={ver.stderr!r}"
    assert __version__ in ver.stdout

    help_proc = subprocess.run(
        _tap_command("--help"),
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert help_proc.returncode == 0, f"stderr={help_proc.stderr!r}"
    assert "--discover" in help_proc.stdout
    assert "--about" in help_proc.stdout


def test_cli_discover_fails_cleanly_without_credentials_or_traceback() -> None:
    proc = subprocess.run(
        _tap_command("--discover"),
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert proc.returncode == 1
    assert "Traceback (most recent call last)" not in proc.stderr
    assert "Config validation error" in proc.stderr


def test_cli_discover_outputs_valid_singer_catalog(tmp_path: Path) -> None:
    config_file = tmp_path / "config.json"
    config_file.write_text(
        json.dumps(
            {
                "payment_api_key": "pk_test_cli",
                "payment_api_secret": "sk_test_cli",
                "payout_api_key": "rk_test_cli",
                "payout_api_secret": "sk_test_cli",
            }
        ),
        encoding="utf-8",
    )
    proc = subprocess.run(
        _tap_command("--config", str(config_file), "--discover"),
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr!r}"
    catalog = json.loads(proc.stdout)
    streams = {entry["stream"]: entry for entry in catalog["streams"]}
    assert set(streams.keys()) == {
        "invoices",
        "refunds",
        "payment_channels",
        "payment_channel_deposits",
        "withdrawals",
        "balances",
    }
    assert streams["invoices"]["key_properties"] == ["invoice_id"]
    assert streams["invoices"]["replication_key"] == "created_at"
    assert streams["refunds"]["key_properties"] == ["withdrawal_id"]
    assert streams["refunds"]["replication_key"] == "created_at"
    assert streams["payment_channels"]["key_properties"] == ["id"]
    assert streams["payment_channel_deposits"]["key_properties"] == ["id"]
    assert streams["payment_channel_deposits"]["replication_key"] == "confirmed_at"
    assert streams["withdrawals"]["key_properties"] == ["withdrawal_id"]
    assert streams["withdrawals"]["replication_key"] == "created_at"
    assert streams["balances"]["key_properties"] == ["currency"]
