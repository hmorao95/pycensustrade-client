"""
This module defines the public package interface for :mod:`census_trade`.

This package wraps the U.S. Census Bureau international trade timeseries API.
The client lives in :mod:`census_trade.client` and the command line in
:mod:`census_trade.cli`; the names most callers need are re-exported here, so ``from census_trade import CensusTrade`` is enough.

Exports:
    CensusTrade: The client for listing endpoints and variables and downloading
        monthly trade data.
    AsyncCensusTrade: Its async twin over ``httpx``, with concurrent yearly
        requests.
    RATE_LIMIT: The request limit the clients enforce (one request per
        second; the Census Bureau publishes none).
    RateLimitError: Raised when a client is asked to go faster than that.
    add_freight_metrics: Adds freight and unit-value measures to import data.
    drop_aggregates: Keeps individual partner countries, dropping groupings.
    main: Entry point for the ``python-fire`` command-line interface (the same
        function as :func:`census_trade.cli.cli`).
"""

from __future__ import annotations  # For postponed evaluation of annotations

from wrapkit.http import RateLimitError  # For re-exporting the rate-limit error

from census_trade.cli import main  # For re-exporting the CLI entry point
from census_trade.client import (
    RATE_LIMIT,  # For re-exporting the request limit
    AsyncCensusTrade,  # For re-exporting the async client
    CensusTrade,  # For re-exporting the sync client
)
from census_trade.transforms import (
    add_freight_metrics,  # For re-exporting the freight measures
    drop_aggregates,  # For re-exporting the aggregate filter
)

# Keep in sync with [project.version] in pyproject.toml and CITATION.cff.
__version__ = "0.5.0"

__all__ = [
    "RATE_LIMIT",
    "AsyncCensusTrade",
    "CensusTrade",
    "RateLimitError",
    "add_freight_metrics",
    "drop_aggregates",
    "main",
]
