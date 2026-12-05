"""
Public package interface for :mod:`census_trade`.

This package wraps the U.S. Census Bureau international trade timeseries API.
The implementation lives in :mod:`census_trade.core`; the names most callers need
are re-exported here, so ``from census_trade import CensusTrade`` is enough.

Exports:
    CensusTrade: The client for listing endpoints and variables and downloading
        monthly trade data.
    AsyncCensusTrade: Its async twin over ``httpx``, with concurrent yearly
        requests and the same disk cache.
    DEFAULT_CACHE_DIR: Default ``cache_dir`` of the clients: cache in
        ``~/.cache/census_trade``. Pass ``cache_dir=None`` to disable the disk cache.
    RATE_LIMIT: The request limit the clients enforce (one request per
        second; the Census Bureau publishes none).
    RateLimitError: Raised when a client is asked to go faster than that.
    add_freight_metrics: Adds freight and unit-value measures to import data.
    drop_aggregates: Keeps individual partner countries, dropping groupings.
    main: Entry point for the ``python-fire`` command-line interface.
"""

from __future__ import annotations

from wrapkit.http import RateLimitError

from census_trade.core import (
    DEFAULT_CACHE_DIR,
    RATE_LIMIT,
    AsyncCensusTrade,
    CensusTrade,
    add_freight_metrics,
    drop_aggregates,
    main,
)

__all__ = [
    "DEFAULT_CACHE_DIR",
    "RATE_LIMIT",
    "AsyncCensusTrade",
    "CensusTrade",
    "RateLimitError",
    "add_freight_metrics",
    "drop_aggregates",
    "main",
]
