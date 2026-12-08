"""CLI entry point for `python -m tap_paymos`."""

from __future__ import annotations

from tap_paymos.tap import TapPaymos

if __name__ == "__main__":
    TapPaymos.cli()
