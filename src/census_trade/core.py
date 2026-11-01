"""
Client and helpers for the U.S. Census Bureau international trade API.

The Census Bureau publishes monthly U.S. merchandise trade statistics -- imports
and exports by commodity, partner country, district and mode of transport --
behind its timeseries API rooted at
``https://api.census.gov/data/timeseries/intltrade/``. Each *endpoint* (for
example ``imports/hs`` or ``exports/naics``) is queried with a ``get`` list of
variables, optional predicates such as the commodity code and the classification
level, and a ``time`` range. Responses come back as a JSON array of arrays whose
first row is the header; every value is a string. An API key is required for
data queries, while the per-endpoint variable metadata is public.

This module hides that behind a small, typed client. Concretely,
:class:`CensusTrade`:

  * authenticates with an API key taken from the constructor or the
    ``CENSUS_API_KEY`` environment variable,
  * lists the supported endpoints (:meth:`endpoints`) and an endpoint's
    variables (:meth:`variables`),
  * fetches rows into a tidy ``pandas`` DataFrame (:meth:`get_data`), splitting
    long time ranges into yearly requests, turning value, quantity, weight and
    charge columns into numbers and adding a parsed ``date`` column,
  * drops regional aggregate rows on request (:func:`drop_aggregates`) and adds
    freight and unit-value measures to import data (:func:`add_freight_metrics`),
  * exports straight to CSV/Excel/Parquet/JSON (:meth:`to_csv` and friends),
  * keeps a CSV current with new and revised rows (:meth:`update_csv`),
  * reshapes rows into a long ``date`` / dimensions / ``value`` / ``unit``
    frame (``tidy=True``) or returns polars (``as_polars=True``),
  * caches raw responses on disk so repeat calls are cheap,
  * retries transient failures (HTTP 429/5xx, connection errors, timeouts)
    with exponential backoff (``max_retries``).

:class:`AsyncCensusTrade` is the async twin over ``httpx``; it fetches the
yearly requests of a query concurrently and shares the disk cache.

The API key is a secret. It is never logged, written to disk or used in a cache
filename, and it is removed from every error message this module raises, since
the Census API carries it in the request URL.

The module also defines a small :class:`_Cli` facade that `python-fire
<https://github.com/google/python-fire>`_ turns into a command-line interface.

Data source (free API key required for data queries):
    https://www.census.gov/data/developers/data-sets/international-trade.html

Example:
    >>> from census_trade import CensusTrade
    >>> ct = CensusTrade()  # reads CENSUS_API_KEY from the environment
    >>> ct.endpoints()
    >>> ct.variables("imports/hs")
    >>> coffee = ct.get_data(
    ...     "imports/hs",
    ...     commodity="090111",
    ...     level="HS6",
    ...     start="2024-01",
    ...     end="2024-12",
    ... )

Command line:
    census-trade endpoints
    census-trade variables imports/hs
    census-trade to-csv coffee.csv --endpoint imports/hs --commodity 090111 --level HS6 --start 2024-01 --end 2024-12
    census-trade update-csv coffee.csv --endpoint imports/hs --commodity 090111 --start 2024-01 --end 2024-12 --tidy
"""

from __future__ import annotations

import asyncio  # Runs the async client's yearly requests concurrently.
import enum  # Builds the DEFAULT_CACHE_DIR sentinel type.
import hashlib  # Derives the on-disk cache filename from the request signature.
import json  # Serialises the cache key and reads/writes cached JSON payloads.
import logging  # Reports requests, cache hits and progress; redacts the key.
import os  # Reads the CENSUS_API_KEY environment variable as a key fallback.
import random  # Jitters the retry backoff so clients do not retry in lockstep.
import re  # Validates YYYY-MM months; masks the key parameter in logged URLs.
import sys  # Writes clean CLI error messages to stderr.
import time  # Freshness checks for cached files and the request throttle.
from pathlib import Path  # Cross-platform filesystem paths for the cache/outputs.
from typing import TYPE_CHECKING, Any, ClassVar, Literal, NamedTuple, overload

import httpx  # Async HTTP client backing :class:`AsyncCensusTrade`.
import pandas as pd  # The core tabular data type used throughout the module.
import requests  # HTTP client for calling the Census API.

if TYPE_CHECKING:
    from collections.abc import Callable, Hashable, Mapping, Sequence

    import polars as pl

__all__ = ["AsyncCensusTrade", "CensusTrade", "add_freight_metrics", "drop_aggregates"]

# A decoded response: rows (header first) for data queries, a dict for metadata.
_Payload = list[list[str]] | dict[str, Any]

# Root of the international trade timeseries. An endpoint path such as
# "imports/hs" is appended to it; its variable list lives at "<endpoint>/variables.json".
_BASE_URL = "https://api.census.gov/data/timeseries/intltrade/"

# Environment variable consulted for the API key when none is passed explicitly.
_ENV_KEY = "CENSUS_API_KEY"

# Sent with every request from a session this package creates.
_USER_AGENT = "census-trade-api (+https://github.com/hmorao95/census-trade-api)"

# The supported endpoints: the predicate that holds the classification code, and
# a one-line description. The commodity convenience argument of get_data maps to
# that predicate.
_ENDPOINTS: dict[str, tuple[str, str]] = {
    "imports/hs": ("I_COMMODITY", "Imports by Harmonized System code"),
    "exports/hs": ("E_COMMODITY", "Exports by Harmonized System (Schedule B) code"),
    "imports/naics": ("NAICS", "Imports by NAICS code"),
    "exports/naics": ("NAICS", "Exports by NAICS code"),
    "imports/enduse": ("I_ENDUSE", "Imports by end-use code"),
    "exports/enduse": ("E_ENDUSE", "Exports by end-use code"),
}

# Variables requested when the caller names none: partner, values, quantities,
# weights and charges by mode of transport. Imports carry customs value (about
# free on board), import charges (freight and insurance) and CIF value; exports
# carry the value at the U.S. port and shipping weights.
_DEFAULT_IMPORT_VARIABLES = (
    "CTY_CODE",
    "CTY_NAME",
    "GEN_VAL_MO",
    "GEN_CHA_MO",
    "GEN_CIF_MO",
    "VES_VAL_MO",
    "VES_CHA_MO",
    "VES_WGT_MO",
    "CNT_VAL_MO",
    "CNT_CHA_MO",
    "CNT_WGT_MO",
    "AIR_VAL_MO",
    "AIR_CHA_MO",
    "AIR_WGT_MO",
)
_DEFAULT_EXPORT_VARIABLES = (
    "CTY_CODE",
    "CTY_NAME",
    "ALL_VAL_MO",
    "VES_VAL_MO",
    "VES_WGT_MO",
    "CNT_VAL_MO",
    "CNT_WGT_MO",
    "AIR_VAL_MO",
    "AIR_WGT_MO",
)
# Quantity fields exist on the HS endpoints only.
_HS_IMPORT_EXTRA = ("GEN_QY1_MO", "UNIT_QY1")
_HS_EXPORT_EXTRA = ("QTY_1_MO", "UNIT_QY1")

# Numeric fields end in one of these suffixes (monthly and year-to-date values).
_NUMERIC_SUFFIXES = ("_MO", "_YR")

# The standard dimension columns of the tidy (``tidy=True``) frame, after
# ``date``; columns a query adds (such as a DISTRICT predicate) follow them,
# then ``variable``, ``value`` and ``unit``.
_TIDY_DIMS = (
    "flow",
    "classification",
    "commodity_level",
    "commodity_code",
    "commodity_name",
    "country_code",
    "country_name",
)

# Distribution name, for the hint when the optional polars extra is missing.
_DIST_NAME = "census-trade-api"

# Concurrent requests an AsyncCensusTrade makes by default.
_MAX_CONCURRENCY = 4

# Retry policy shared by both clients. Rate limiting (429) and server-side
# hiccups (5xx gateway/availability errors) are retried; every other 4xx means
# the request itself is wrong and fails at once.
_MAX_RETRIES = 4  # retries after the first attempt, so five attempts in all
_RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
# Statuses whose numeric ``Retry-After`` header sets the wait.
_RETRY_AFTER_STATUSES = frozenset({429, 503})
_RETRY_BACKOFF = 1.0  # first wait in seconds; doubled for each further retry
_RETRY_MAX_WAIT = 30.0  # cap on any single wait, a server's Retry-After included
# Transport failures worth another try (a refused or dropped connection, a
# timeout, a truncated body); anything else, such as a malformed URL, is not.
_RETRY_ERRORS = (
    requests.ConnectionError,
    requests.Timeout,
    requests.exceptions.ChunkedEncodingError,
)
_ASYNC_RETRY_ERRORS = (
    httpx.TimeoutException,
    httpx.NetworkError,
    httpx.RemoteProtocolError,
)


# The package logger. As a library it only emits records; the NullHandler keeps
# them silent until an application (or the CLI, see ``_configure_logging``)
# attaches a handler, e.g. ``logging.getLogger("census_trade").setLevel("DEBUG")``.
_log = logging.getLogger("census_trade")
_log.addHandler(logging.NullHandler())

# Levels accepted by the CLI's ``--log-level`` flag.
_LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR")

# Marks the handlers the CLI installs, so reconfiguring replaces them instead of
# stacking duplicates.
_CLI_HANDLER_FLAG = "_census_trade_cli_handler"

# Matches the key's query parameter in a logged URL; group 1 keeps the name. The
# word boundary keeps it from matching inside longer names such as ``api_key``.
_KEY_PARAM = re.compile(r"(\bkey=)[^&\s\"']+")

# Keys shorter than this are not registered for plain-text masking: replacing a
# tiny string everywhere would mangle unrelated text. Real Census keys are 40
# characters, and the pattern above still masks short keys inside URLs.
_MIN_SECRET_LENGTH = 8


class _RedactKeyFilter(logging.Filter):
    """
    Remove registered API keys from log records.

    At DEBUG level ``urllib3`` logs every request line, and the Census API
    carries the key in the URL. This filter sits on the
    ``urllib3.connectionpool`` and ``urllib3.util.retry`` loggers (the latter
    logs the URL when a request is retried) and on the package logger, as a safety
    net) and rewrites any record that contains a key, replacing it with ``***``:
    any ``key=<value>`` query parameter is masked by pattern, and every
    registered key is masked wherever it appears. Records are never dropped, so
    applications keep their urllib3 debug output, minus the secret.
    """

    def __init__(self) -> None:
        """Start with no registered keys."""
        super().__init__()
        self.secrets: set[str] = set()

    def filter(self, record: logging.LogRecord) -> bool:
        """
        Redact registered keys from a record's message.

        Args:
            record (logging.LogRecord): The record about to be emitted.

        Returns:
            bool: Always ``True``: the record is kept, only its text changes.
        """
        message = record.getMessage()
        cleaned = _KEY_PARAM.sub(r"\1***", message)
        for secret in self.secrets:
            cleaned = cleaned.replace(secret, "***")
        if cleaned != message:
            # Freeze the cleaned text so later formatting cannot re-insert it.
            record.msg, record.args = cleaned, ()
        return True


# One filter instance for the process; every key a client uses is registered on
# it (see ``_register_secret``).
_REDACT_FILTER = _RedactKeyFilter()
# httpx logs every request URL (key included) at INFO, so its logger is covered too.
for _name in ("urllib3.connectionpool", "urllib3.util.retry", "httpx", "census_trade"):
    logging.getLogger(_name).addFilter(_REDACT_FILTER)


def _register_secret(api_key: str | None) -> None:
    """
    Register an API key with the redaction filter.

    Args:
        api_key (str | None): The key to scrub from logs; ``None`` or a key
            shorter than ``_MIN_SECRET_LENGTH`` is ignored.
    """
    if api_key and len(api_key) >= _MIN_SECRET_LENGTH:
        _REDACT_FILTER.secrets.add(api_key)


def _loggable(params: Sequence[tuple[str, str]]) -> str:
    """
    Render request parameters for a log line, without the API key.

    Args:
        params (Sequence[tuple[str, str]]): Request parameters as (name, value)
            pairs, possibly including ``key``.

    Returns:
        str: ``name=value`` pairs joined by ``&``, with ``key`` left out.
    """
    return "&".join(f"{k}={v}" for k, v in params if k != "key")


def _redact(text: str, secret: str | None) -> str:
    """
    Remove a secret from a piece of text.

    The Census API takes the key as a URL parameter, so exception messages from
    ``requests`` can contain it. Every message that leaves this module goes
    through here.

    Args:
        text (str): The message to clean.
        secret (str | None): The value to remove, or ``None`` for no secret.

    Returns:
        str: The text with every occurrence of the secret replaced by ``***``.
    """
    return text.replace(secret, "***") if secret else text


class _DefaultCacheDir(enum.Enum):
    """
    Type of :data:`DEFAULT_CACHE_DIR`, the "use the default cache" marker.

    A one-member enum rather than a ready-made path, so that the default
    directory (``~/.cache/census_trade``) is resolved when a client is constructed, not
    when the module is imported: a changed home directory (or a test patching
    :meth:`pathlib.Path.home`) is honoured. Being an enum member, it is a
    distinct value that type checkers can narrow on, and it can never be
    confused with ``None``, which means "no on-disk cache".
    """

    DEFAULT_CACHE_DIR = "DEFAULT_CACHE_DIR"

    def __repr__(self) -> str:
        """
        Return the public name, so signatures read ``cache_dir=DEFAULT_CACHE_DIR``.

        Returns:
            str: The literal ``"DEFAULT_CACHE_DIR"``.
        """
        return "DEFAULT_CACHE_DIR"


#: Default value of every ``cache_dir`` argument: cache responses in
#: ``~/.cache/census_trade`` (the home directory is looked up when the client is
#: built). Pass ``cache_dir=None`` (or ``""``) instead to disable the on-disk
#: cache, or any path to use that directory.
DEFAULT_CACHE_DIR = _DefaultCacheDir.DEFAULT_CACHE_DIR


def _resolve_cache_dir(cache_dir: str | Path | _DefaultCacheDir | None) -> Path | None:
    """
    Turn a ``cache_dir`` argument into the cache directory to use, if any.

    :data:`DEFAULT_CACHE_DIR` maps to ``~/.cache/census_trade`` under the *current*
    home directory; ``None`` and any other falsy value (such as ``""``) disable
    the on-disk cache; anything else is taken as the directory path. Nothing is
    created here; the clients create the directory themselves.

    Args:
        cache_dir (str | Path | _DefaultCacheDir | None): The value passed to a
            client constructor.

    Returns:
        Path | None: The cache directory, or ``None`` when caching is off.
    """
    if isinstance(cache_dir, _DefaultCacheDir):
        return Path.home() / ".cache" / "census_trade"
    return Path(cache_dir) if cache_dir else None


def _cache_path(
    cache_dir: Path | None, endpoint: str, params: Sequence[tuple[str, str]]
) -> Path | None:
    """
    Return the on-disk cache path for a request, or ``None`` when disabled.

    The name is a SHA-256 digest of the endpoint and the request parameters with
    the API key left out, so the secret never influences (or leaks into) the
    cache key and two callers with different keys share one cached payload.

    Args:
        cache_dir (Path | None): Cache directory, or ``None`` if caching is off.
        endpoint (str): The endpoint path below the base URL.
        params (Sequence[tuple[str, str]]): Request parameters as (name, value)
            pairs, possibly including the ``key`` pair.

    Returns:
        Path | None: The cache file path, or ``None`` if caching is disabled.
    """
    if not cache_dir:
        return None
    signature = sorted((k, v) for k, v in params if k != "key")
    blob = json.dumps([endpoint, signature], separators=(",", ":"))
    digest = hashlib.sha256(blob.encode("utf-8")).hexdigest()
    return cache_dir / f"{digest}.json"


def _month(value: str | int, *, end: bool = False) -> pd.Period:
    """
    Parse a month, quarter or year bound into a monthly period.

    A bound names a period and both ends of a range are inclusive. ``YYYY-MM``
    is that month. A coarser bound (``YYYY`` or ``YYYY-Qn``) stands for its
    first month as a start and for its last month as an end, so ``end="2024"``
    covers the whole of 2024 (through 2024-12) and ``end="2024-Q2"`` runs
    through 2024-06. An integer year (python-fire turns ``--end 2024`` into one)
    is read like the string.

    Args:
        value (str | int): A bound such as ``"2024-03"``, ``"2024-Q1"`` or
            ``"2024"``.
        end (bool): Whether the bound ends a range (last month of the period)
            rather than starts one (first month).

    Returns:
        pd.Period: The month as a monthly :class:`pandas.Period`.

    Raises:
        ValueError: If the value is not ``YYYY-MM``, ``YYYY-Qn`` or ``YYYY``.
    """
    # Only plain integers are years; bool is an int subclass but never a year.
    text = (
        str(value) if isinstance(value, int) and not isinstance(value, bool) else value
    )
    # pandas parses many free-form strings ("May 2024"); insist on our formats.
    if isinstance(text, str):
        if re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", text):
            return pd.Period(text, freq="M")
        if re.fullmatch(r"\d{4}(-Q[1-4])?", text, flags=re.IGNORECASE):
            # The period's first or last month, depending on which end it bounds.
            span = pd.Period(text.upper(), freq="Q" if "-" in text else "Y")
            return span.asfreq("M", how="end" if end else "start")
    msg = f"Expected a month as YYYY-MM (or YYYY-Qn, YYYY), got {value!r}."
    raise ValueError(msg)


def _time_chunks(start: str | int, end: str | int) -> list[str]:
    """
    Split a month range into calendar-year ``time`` predicates.

    Long ranges are requested one calendar year at a time, which keeps each
    response small and lets the cache reuse complete years.

    Args:
        start (str | int): First month, ``YYYY-MM``; a year or quarter starts
            at its first month (see :func:`_month`).
        end (str | int): Last month, ``YYYY-MM`` (inclusive); a year or
            quarter runs through its last month.

    Returns:
        list[str]: ``time`` predicate values of the form ``"from A to B"``.

    Raises:
        ValueError: If ``end`` is before ``start``.
    """
    first, last = _month(start), _month(end, end=True)
    if last < first:
        msg = f"end ({end}) is before start ({start})."
        raise ValueError(msg)
    chunks = []
    for year in range(first.year, last.year + 1):
        lo = max(first, pd.Period(year=year, month=1, freq="M"))
        hi = min(last, pd.Period(year=year, month=12, freq="M"))
        chunks.append(f"from {lo} to {hi}")
    return chunks


def _rows_to_frame(rows: list[list[str]]) -> pd.DataFrame:
    """
    Turn the API's array-of-arrays payload into a DataFrame.

    The first row is the header. A variable that is both requested and used as a
    predicate (for example ``I_COMMODITY``) appears twice; the duplicate column
    is dropped.

    Args:
        rows (list[list[str]]): The decoded payload, header first.

    Returns:
        pd.DataFrame: One row per record, columns named by the header.
    """
    if not rows:
        return pd.DataFrame()
    frame = pd.DataFrame(rows[1:], columns=rows[0])
    return frame.loc[:, ~frame.columns.duplicated()]


def _tidy(frame: pd.DataFrame) -> pd.DataFrame:
    """
    Convert numeric columns and add a parsed ``date`` column.

    Columns ending in ``_MO`` or ``_YR`` become numbers (non-numeric markers
    become ``NaN``); the ``time`` label (``YYYY-MM``) is parsed into a ``date``
    column at the start of the month. Rows are sorted by date and partner code.

    Args:
        frame (pd.DataFrame): The raw string frame from :func:`_rows_to_frame`.

    Returns:
        pd.DataFrame: The tidied frame.
    """
    if frame.empty:
        return frame
    out = frame.copy()
    for column in out.columns:
        if str(column).endswith(_NUMERIC_SUFFIXES):
            out[column] = pd.to_numeric(out[column], errors="coerce")
    if "time" in out.columns:
        out.insert(0, "date", pd.to_datetime(out["time"], format="%Y-%m"))
        keys = ["date", "CTY_CODE"] if "CTY_CODE" in out.columns else ["date"]
        out = out.sort_values(keys, kind="stable").reset_index(drop=True)
    return out


def drop_aggregates(frame: pd.DataFrame) -> pd.DataFrame:
    """
    Keep individual partner countries and drop group and total rows.

    The Census reports regional groupings (for example the European Union or
    "Pacific Rim Countries") and the all-country total alongside individual
    partners. Country codes are four digits not starting with ``0``; totals use
    ``-`` and groupings start with ``0`` or contain letters (such as ``1XXX``).

    Args:
        frame (pd.DataFrame): A frame with a ``CTY_CODE`` column.

    Returns:
        pd.DataFrame: The rows of individual countries only.

    Raises:
        KeyError: If the frame has no ``CTY_CODE`` column.
    """
    if "CTY_CODE" not in frame.columns:
        msg = "drop_aggregates needs a CTY_CODE column."
        raise KeyError(msg)
    code = frame["CTY_CODE"].astype(str)
    is_country = code.str.fullmatch(r"[1-9]\d{3}")
    return frame.loc[is_country].reset_index(drop=True)


def _ratio(numerator: pd.Series, denominator: pd.Series) -> pd.Series:
    """
    Divide two columns, returning ``NaN`` where the denominator is not positive.

    Args:
        numerator (pd.Series): The numerator.
        denominator (pd.Series): The denominator.

    Returns:
        pd.Series: The element-wise ratio.
    """
    return numerator / denominator.where(denominator > 0)


def add_freight_metrics(frame: pd.DataFrame) -> pd.DataFrame:
    """
    Add freight and unit-value measures to import data.

    Census import charges are the freight and insurance from the foreign port to
    the first U.S. port, and the customs value excludes them, so it is close to
    the free-on-board value. Each measure is added only when the columns it needs
    are present:

    * ``vessel_fob_per_kg``: vessel customs value per kilogram;
    * ``vessel_cif_per_kg``: vessel value plus charges per kilogram;
    * ``vessel_charge_share``: vessel charges as a share of vessel value;
    * ``container_charge_per_kg``: containerized-vessel charges per kilogram;
    * ``container_charge_share``: containerized charges as a share of value;
    * ``container_value_share``: containerized value as a share of all value.

    Ratios are ``NaN`` where the denominator is zero.

    Args:
        frame (pd.DataFrame): Import data from :meth:`CensusTrade.get_data`.

    Returns:
        pd.DataFrame: A copy with the measures appended.
    """
    out = frame.copy()
    cols = set(out.columns)
    if {"VES_VAL_MO", "VES_WGT_MO"} <= cols:
        out["vessel_fob_per_kg"] = _ratio(out["VES_VAL_MO"], out["VES_WGT_MO"])
    if {"VES_VAL_MO", "VES_CHA_MO", "VES_WGT_MO"} <= cols:
        cif = out["VES_VAL_MO"] + out["VES_CHA_MO"]
        out["vessel_cif_per_kg"] = _ratio(cif, out["VES_WGT_MO"])
        out["vessel_charge_share"] = _ratio(out["VES_CHA_MO"], out["VES_VAL_MO"])
    if {"CNT_CHA_MO", "CNT_WGT_MO"} <= cols:
        out["container_charge_per_kg"] = _ratio(out["CNT_CHA_MO"], out["CNT_WGT_MO"])
    if {"CNT_CHA_MO", "CNT_VAL_MO"} <= cols:
        out["container_charge_share"] = _ratio(out["CNT_CHA_MO"], out["CNT_VAL_MO"])
    if {"CNT_VAL_MO", "GEN_VAL_MO"} <= cols:
        out["container_value_share"] = _ratio(out["CNT_VAL_MO"], out["GEN_VAL_MO"])
    return out


def _jitter() -> float:
    """
    Return a random factor that spreads retry waits by plus or minus 20%.

    Clients that failed together would otherwise retry together; the jitter
    breaks that up. Tests patch this to 1.0 to get exact waits.

    Returns:
        float: A factor between 0.8 and 1.2.
    """
    return random.uniform(0.8, 1.2)  # ruff: ignore[suspicious-non-cryptographic-random-usage] - jitter, not crypto


def _retry_wait(attempt: int, status: int | None, retry_after: str | None) -> float:
    """
    Return how long to wait before retrying after failed attempt ``attempt``.

    A numeric ``Retry-After`` header on a 429 or 503 answer wins (HTTP-date
    values are not parsed and fall back to the backoff). Otherwise the wait is
    exponential: about 1s, 2s, 4s, 8s for attempts 1 to 4, jittered. Either way
    it is capped at ``_RETRY_MAX_WAIT`` seconds.

    Args:
        attempt (int): The attempt that just failed, starting at 1.
        status (int | None): Its HTTP status, or ``None`` for a transport error.
        retry_after (str | None): Its ``Retry-After`` header, if any.

    Returns:
        float: Seconds to wait.
    """
    if status in _RETRY_AFTER_STATUSES and retry_after:
        try:
            seconds = float(retry_after.strip())
        except ValueError:
            seconds = -1.0
        if seconds >= 0:  # also False for NaN
            return min(seconds, _RETRY_MAX_WAIT)
    return min(_RETRY_BACKOFF * 2.0 ** (attempt - 1) * _jitter(), _RETRY_MAX_WAIT)


def _log_retry(
    path: str, wait: float, attempt: int, attempts: int, reason: str
) -> None:
    """
    Log at WARNING that a request is about to be retried.

    Only the endpoint path and a short reason (``HTTP 503`` or the exception
    class name) are logged, never the URL or an exception message, so the key
    (which travels in the URL) cannot leak through this line.

    Args:
        path (str): The request path below the base URL.
        wait (float): Seconds until the retry.
        attempt (int): The attempt about to be made, starting at 2.
        attempts (int): Total attempts allowed.
        reason (str): Why the previous attempt failed.
    """
    _log.warning(
        "Retrying GET %s in %.1fs (attempt %d/%d): %s",
        path,
        wait,
        attempt,
        attempts,
        reason,
    )


async def _asleep(seconds: float) -> None:
    """
    Wait without blocking the event loop (throttle and retry waits).

    Args:
        seconds (float): How long to wait.
    """
    await asyncio.sleep(seconds)


def _read_cache(
    cache_file: Path | None, ttl_seconds: float, path: str
) -> _Payload | None:
    """
    Return a fresh cached payload, or ``None`` on a miss or an expired file.

    Args:
        cache_file (Path | None): The cache file, or ``None`` if caching is off.
        ttl_seconds (float): How long a cached payload stays fresh.
        path (str): The request path, for the log line.

    Returns:
        _Payload | None: The cached payload, or ``None``.
    """
    if not cache_file or not cache_file.exists():
        return None
    age = time.time() - cache_file.stat().st_mtime
    if age < ttl_seconds:
        _log.debug("Cache hit: %s (age %.0fs)", path, age)
        cached: _Payload = json.loads(cache_file.read_text("utf-8"))
        return cached
    _log.debug("Cache expired: %s (age %.0fs)", path, age)
    return None


def _decode(
    status: int, text: str, decode_json: Callable[[], Any], api_key: str | None
) -> _Payload:
    """
    Turn an answer into a payload, or raise the module's error for it.

    The Census API answers "no rows" with HTTP 204 and an empty body, which
    becomes an empty list. Errors come back as plain text with a 4xx status, or
    as an HTML page for a bad key; both are raised with the key removed. Shared
    by the sync (``requests``) and async (``httpx``) clients.

    Args:
        status (int): The HTTP status.
        text (str): The body.
        decode_json (Callable[[], Any]): Decodes the body as JSON (the
            response's ``json`` method).
        api_key (str | None): The key to scrub from messages.

    Returns:
        _Payload: The decoded payload (a list of rows, or a metadata dict).

    Raises:
        RuntimeError: On an error status or a non-JSON body.
    """
    if status == 204 or not text.strip():  # ruff: ignore[magic-value-comparison] - HTTP 204 No Content
        return []
    if status >= 400:  # ruff: ignore[magic-value-comparison] - HTTP error range
        body = text.strip()[:300]
        msg = _redact(f"Census API error (HTTP {status}): {body}", api_key)
        raise RuntimeError(msg)
    try:
        payload: _Payload = decode_json()
    except ValueError:
        body = text.strip()[:300]
        msg = _redact(
            f"Census API returned a non-JSON response (often an invalid API key): {body}",
            api_key,
        )
        raise RuntimeError(msg) from None
    return payload


def _as_polars(frame: pd.DataFrame) -> pl.DataFrame:
    """
    Convert a result to a polars DataFrame (``as_polars=True``).

    polars is an optional extra, imported only here.

    Args:
        frame (pd.DataFrame): The pandas result.

    Returns:
        pl.DataFrame: The same rows and columns in polars.

    Raises:
        ImportError: If polars is not installed.
    """
    try:
        import polars as pl  # Imported lazily: polars is an optional extra.
    except ImportError as exc:
        msg = f'polars is not installed; install it with pip install "{_DIST_NAME}[polars]"'
        raise ImportError(msg) from exc
    return pl.from_pandas(frame)


# --------------------------------------------------------------------------- #
# Tidy output
# --------------------------------------------------------------------------- #
def _is_measure(column: object) -> bool:
    """
    Tell whether a column holds a measure (a monthly or year-to-date number).

    Args:
        column (object): A column name.

    Returns:
        bool: ``True`` for names ending in ``_MO`` or ``_YR``.
    """
    return str(column).endswith(_NUMERIC_SUFFIXES)


def _is_unit(column: object) -> bool:
    """
    Tell whether a column names a quantity unit (``UNIT_QY1``, ``UNIT_QY2``).

    Args:
        column (object): A column name.

    Returns:
        bool: ``True`` for the unit columns.
    """
    return str(column).startswith("UNIT_QY")


def _is_label(column: object) -> bool:
    """
    Tell whether a column is a label rather than a code.

    Args:
        column (object): A column name.

    Returns:
        bool: ``True`` for names ending in ``_NAME`` or ``DESC`` (``CTY_NAME``,
        ``I_COMMODITY_SDESC``...).
    """
    name = str(column)
    return name.endswith(("_NAME", "DESC"))


def _measure_unit(measure: str) -> str | None:
    """
    Return the unit of a measure, or the unit column that holds it.

    Values, charges, CIF values and duties are in US dollars, shipping weights
    in kilograms; the first and second quantities are in the row's
    ``UNIT_QY1`` / ``UNIT_QY2``.

    Args:
        measure (str): A measure id such as ``GEN_VAL_MO``.

    Returns:
        str | None: ``"USD"``, ``"kg"``, ``"UNIT_QY1"`` / ``"UNIT_QY2"`` (a
        column to read the unit from), or ``None`` when unknown.
    """
    parts = set(measure.split("_"))
    if parts & {"VAL", "CHA", "CIF", "DUT"}:
        return "USD"
    if "WGT" in parts:
        return "kg"
    for number in ("1", "2"):
        if {f"QY{number}", f"QTY{number}"} & parts or f"QTY_{number}_" in measure:
            return f"UNIT_QY{number}"
    return None


def _extra_dims(frame: pd.DataFrame, code_var: str) -> list[str]:
    """
    List the identifying columns beyond the standard tidy dimensions.

    These are the code columns a query adds, such as a ``DISTRICT``
    predicate: every column that is not the date, a measure, a unit, a label
    or one of the columns the standard dimensions come from.

    Args:
        frame (pd.DataFrame): Rows from :meth:`CensusTrade.get_data`.
        code_var (str): The endpoint's classification column.

    Returns:
        list[str]: The source column names, in the frame's order.
    """
    standard = {"date", "time", "YEAR", "MONTH", "CTY_CODE", "COMM_LVL", code_var}
    return [
        str(c)
        for c in frame.columns
        if str(c) not in standard
        and not _is_measure(c)
        and not _is_unit(c)
        and not _is_label(c)
    ]


def _text_column(frame: pd.DataFrame, column: str) -> pd.Series:
    """
    Return a column as text, or an all-missing one if it is absent.

    Args:
        frame (pd.DataFrame): The rows (index reset).
        column (str): The source column.

    Returns:
        pd.Series: Strings with ``<NA>`` for missing values.
    """
    if column in frame.columns:
        return frame[column].astype("string")
    return pd.Series([pd.NA] * len(frame), dtype="string")


def _tidy_dimensions(
    frame: pd.DataFrame, endpoint: str
) -> tuple[pd.DataFrame, list[str]]:
    """
    Build the ``date`` and dimension columns of the tidy frame.

    Args:
        frame (pd.DataFrame): The rows, in the default shape (index reset).
        endpoint (str): The validated endpoint.

    Returns:
        tuple[pd.DataFrame, list[str]]: One row per input row with ``date`` and
        the dimensions, and the dimension names (``variable`` last).
    """
    flow, classification = endpoint.split("/")
    code_var = _ENDPOINTS[endpoint][0]
    rows = len(frame)

    desc = next(
        (f"{code_var}_{s}" for s in ("SDESC", "LDESC") if f"{code_var}_{s}" in frame),
        "",
    )
    base = pd.DataFrame(
        {"date": pd.to_datetime(frame["date"]).astype("datetime64[ns]")}
    )
    base["flow"] = pd.Series([flow] * rows, dtype="string")
    base["classification"] = pd.Series([classification] * rows, dtype="string")
    base["commodity_level"] = _text_column(frame, "COMM_LVL")
    base["commodity_code"] = _text_column(frame, code_var)
    base["commodity_name"] = _text_column(frame, desc)
    base["country_code"] = _text_column(frame, "CTY_CODE")
    base["country_name"] = _text_column(frame, "CTY_NAME")
    extras = _extra_dims(frame, code_var)
    for column in extras:
        base[column.lower()] = _text_column(frame, column)
    return base, [*_TIDY_DIMS, *(c.lower() for c in extras), "variable"]


def _to_tidy(frame: pd.DataFrame, endpoint: str) -> pd.DataFrame:
    """
    Reshape :meth:`CensusTrade.get_data` rows into the long ``tidy=True`` frame.

    The columns are ``date`` (first day of the month), the dimensions
    ``flow`` (``imports`` / ``exports``), ``classification`` (``hs``,
    ``naics``, ``enduse``), ``commodity_level`` (``COMM_LVL``),
    ``commodity_code`` (the endpoint's code variable), ``commodity_name``,
    ``country_code`` (``CTY_CODE``) and ``country_name``, then any further
    code columns the query added (lower-cased, e.g. ``district``),
    ``variable`` (the measure id, e.g. ``GEN_VAL_MO``), ``value``
    (``float64``) and ``unit`` (``USD`` for values, charges and duties, ``kg``
    for weights, the row's ``UNIT_QY1`` / ``UNIT_QY2`` for quantities, missing
    otherwise). A dimension the query did not return is all missing. Rows are
    sorted by the dimensions, then the date.

    Args:
        frame (pd.DataFrame): The rows, in the default shape.
        endpoint (str): The validated endpoint, e.g. ``"imports/hs"``.

    Returns:
        pd.DataFrame: The long frame, index reset.
    """
    frame = frame.reset_index(drop=True)
    rows = len(frame)
    base, dims = _tidy_dimensions(frame, endpoint)
    columns = ["date", *dims, "value", "unit"]
    parts = []
    for measure in (str(c) for c in frame.columns if _is_measure(c)):
        part = base.copy()
        part["variable"] = measure
        part["value"] = pd.to_numeric(frame[measure], errors="coerce")
        unit = _measure_unit(measure)
        units = (
            _text_column(frame, unit)
            if unit is not None and unit.startswith("UNIT_")
            else pd.Series([unit] * rows, dtype="string")
        )
        # A blank unit (the API sends "" where none applies) is missing.
        part["unit"] = units.mask(units.str.strip().str.len() == 0)
        parts.append(part)
    tidy = pd.concat(parts, ignore_index=True) if parts else base.iloc[0:0]
    tidy = tidy.reindex(columns=columns)
    dtypes: dict[Hashable, Any] = dict.fromkeys(columns, pd.StringDtype())
    dtypes |= {"date": "datetime64[ns]", "value": "float64"}
    tidy = tidy.astype(dtypes)
    order = [*(d for d in dims if not d.endswith("_name")), "date"]
    return tidy.sort_values(order, kind="stable").reset_index(drop=True)


# --------------------------------------------------------------------------- #
# Incremental updates
# --------------------------------------------------------------------------- #
def _is_tidy(frame: pd.DataFrame) -> bool:
    """
    Tell whether a frame has the ``tidy=True`` shape.

    Args:
        frame (pd.DataFrame): A result.

    Returns:
        bool: ``True`` when it starts with ``date`` and ends with ``variable``,
        ``value`` and ``unit``.
    """
    columns = [str(c) for c in frame.columns]
    return columns[:1] == ["date"] and columns[-3:] == ["variable", "value", "unit"]


def _row_key_columns(frame: pd.DataFrame) -> list[str]:
    """
    Return the columns that identify a row for an upsert.

    Every column that is not a value, a unit or a label: in the default shape
    that is ``time`` and the code columns (``CTY_CODE``, the commodity code,
    ``COMM_LVL``, predicates), the parsed ``date`` being derived from ``time``;
    in the tidy shape the dimension codes, ``variable`` and ``date``. Labels
    (``CTY_NAME``, descriptions) are left out, so a renamed country does not
    duplicate its rows.

    Args:
        frame (pd.DataFrame): A result.

    Returns:
        list[str]: The key columns.
    """
    if _is_tidy(frame):
        return [
            str(c)
            for c in frame.columns
            if str(c) not in {"value", "unit"} and not str(c).endswith("_name")
        ]
    return [
        str(c)
        for c in frame.columns
        if str(c) != "date"
        and not _is_measure(c)
        and not _is_unit(c)
        and not _is_label(c)
    ]


def _compared_columns(frame: pd.DataFrame) -> list[str]:
    """
    Return the columns whose change marks a row as revised.

    Args:
        frame (pd.DataFrame): A result.

    Returns:
        list[str]: ``value`` and ``unit`` in the tidy shape; the measures and
        unit columns in the default one.
    """
    if _is_tidy(frame):
        return ["value", "unit"]
    return [str(c) for c in frame.columns if _is_measure(c) or _is_unit(c)]


def _row_keys(frame: pd.DataFrame, columns: Sequence[str]) -> pd.Series:
    """
    Render each row's key as one comparable string.

    Codes are compared as text and dates as ISO timestamps, so a fresh pull
    and a CSV round trip produce the same keys.

    Args:
        frame (pd.DataFrame): The rows.
        columns (Sequence[str]): The key columns.

    Returns:
        pd.Series: One string per row, on ``frame``'s index.
    """
    key = pd.Series("", index=frame.index, dtype="string")
    for column in columns:
        if column not in frame.columns:
            part = pd.Series("", index=frame.index, dtype="string")
        elif column == "date":
            when = pd.to_datetime(frame[column])
            part = when.dt.strftime("%Y-%m-%dT%H:%M:%S").astype("string")
        else:
            part = frame[column].astype("string").str.strip()
        # The unit separator cannot occur in a code, so keys cannot collide.
        key = key + "\x1f" + part.fillna("")
    return key


def _differs(fresh: pd.Series, prior: pd.Series) -> pd.Series:
    """
    Compare two aligned columns, counting two missing values as equal.

    Args:
        fresh (pd.Series): The freshly fetched values.
        prior (pd.Series): The stored values, on the same index.

    Returns:
        pd.Series: ``True`` where they differ.
    """
    numeric = pd.api.types.is_numeric_dtype
    if numeric(fresh) or numeric(prior):
        a = pd.to_numeric(fresh, errors="coerce").astype("float64")
        b = pd.to_numeric(prior, errors="coerce").astype("float64")
        return ~((a == b) | (a.isna() & b.isna()))
    a_text, b_text = fresh.astype("string"), prior.astype("string")
    same = (a_text == b_text).fillna(value=False) | (a_text.isna() & b_text.isna())
    return ~same.astype(bool)


def _select_new(
    fresh: pd.DataFrame, existing: pd.DataFrame, *, include_revisions: bool = True
) -> pd.DataFrame:
    """
    Return the rows of ``fresh`` that are new, or revised, versus ``existing``.

    Args:
        fresh (pd.DataFrame): The rows just fetched.
        existing (pd.DataFrame): The rows already held.
        include_revisions (bool): Also return rows whose key is held but whose
            values changed.

    Returns:
        pd.DataFrame: The selected rows of ``fresh``, index reset.
    """
    if existing.empty:
        return fresh.reset_index(drop=True)
    keys = _row_key_columns(fresh)
    fresh_keys = _row_keys(fresh, keys).to_numpy()
    prior = existing.assign(_key=_row_keys(existing, keys).to_numpy())
    prior = prior.drop_duplicates("_key", keep="last").set_index("_key")
    held = pd.Series(fresh_keys).isin(prior.index).to_numpy()
    selected = ~held
    if include_revisions and held.any():
        # Line the held rows up with the fresh ones (unmatched rows read NaN).
        matched = prior.reindex(fresh_keys).reset_index(drop=True)
        for column in _compared_columns(fresh):
            if column in matched.columns:
                change = _differs(fresh[column].reset_index(drop=True), matched[column])
                selected |= held & change.to_numpy()
    return fresh.loc[selected].reset_index(drop=True)


def _read_existing(path: Path, fresh: pd.DataFrame) -> pd.DataFrame:
    """
    Read a CSV written by :meth:`CensusTrade.update_csv` with the right types.

    Every column is read as text, so codes keep their leading zeros
    (``CTY_CODE`` ``"0003"``, commodity ``"090111"``); then the measures (or
    ``value``) become numbers and ``date`` is parsed.

    Args:
        path (Path): The CSV.
        fresh (pd.DataFrame): The rows just fetched, for the shape.

    Returns:
        pd.DataFrame: The rows held; empty (with ``fresh``'s columns) if the
        file is missing or empty.
    """
    if not path.exists() or path.stat().st_size == 0:
        return fresh.iloc[0:0]
    frame = pd.read_csv(path, dtype=str)
    for column in frame.columns:
        if _is_measure(column) or column == "value":
            frame[column] = pd.to_numeric(frame[column], errors="coerce")
    if "date" in frame.columns:
        frame["date"] = pd.to_datetime(frame["date"]).astype("datetime64[ns]")
    return frame


def _coerce_existing(
    existing: pd.DataFrame | str | Path, fresh: pd.DataFrame
) -> pd.DataFrame:
    """
    Normalise what is already held (a frame or a CSV path) into a frame.

    Args:
        existing (pd.DataFrame | str | Path): The prior rows or a CSV path.
        fresh (pd.DataFrame): The rows just fetched, for the shape.

    Returns:
        pd.DataFrame: A copy of the prior rows.
    """
    if isinstance(existing, (str, Path)):
        return _read_existing(Path(existing), fresh)
    return existing.copy()


def _upsert(existing: pd.DataFrame, fresh: pd.DataFrame) -> pd.DataFrame:
    """
    Merge fresh rows over held ones: a revised key takes the fresh row.

    Rows held but absent from ``fresh`` are kept, so history survives a
    narrower pull. The result is sorted like :meth:`CensusTrade.get_data`'s
    (by date and partner) or, in the tidy shape, by the dimensions and date.

    Args:
        existing (pd.DataFrame): The rows held.
        fresh (pd.DataFrame): The rows just fetched.

    Returns:
        pd.DataFrame: The combined rows, index reset.
    """
    keys = _row_key_columns(fresh)
    frames = [frame for frame in (existing, fresh) if not frame.empty]
    combined = pd.concat(frames, ignore_index=True)
    combined = combined.loc[~_row_keys(combined, keys).duplicated(keep="last")]
    order = ["date", *keys] if "date" in combined.columns else keys
    if _is_tidy(fresh):
        order = [*(k for k in keys if k != "date"), "date"]
    return combined.sort_values(order, kind="stable").reset_index(drop=True)


class _Plan(NamedTuple):
    """
    The requests one :meth:`CensusTrade.get_data` call makes.

    Attributes:
        name (str): The validated endpoint.
        wanted (list[str]): The requested variables.
        spans (list[str]): The ``time`` predicate of each yearly request.
        requests (list[list[tuple[str, str]]]): Each request's parameters.
    """

    name: str
    wanted: list[str]
    spans: list[str]
    requests: list[list[tuple[str, str]]]


class _CensusBase:
    """
    What the sync and async clients share: settings, queries and results.

    Everything here is free of I/O: the key, the cache directory and freshness
    window, endpoint validation, the ``get`` list and predicates of a query,
    and turning the decoded payloads into a DataFrame. :class:`CensusTrade` and
    :class:`AsyncCensusTrade` add the transport.

    Args:
        api_key (str | None): Census API key, or ``None`` to read
            ``CENSUS_API_KEY``.
        cache_dir (str | Path | _DefaultCacheDir | None): Directory used to
            cache raw API responses. The default, :data:`~census_trade.DEFAULT_CACHE_DIR`,
            means ``~/.cache/census_trade`` (resolved when the client is built).
            ``None`` (or ``""``) disables the on-disk cache.
        cache_ttl_hours (float): How long a cached response stays fresh.
        timeout (float): Per-request timeout in seconds.
        requests_per_second (float | None): Network-request throttle, or
            ``None`` to disable it.
        max_retries (int): Retries of a transient failure; 0 disables them.
    """

    def __init__(
        self,
        api_key: str | None = None,
        cache_dir: str | Path | _DefaultCacheDir | None = DEFAULT_CACHE_DIR,
        cache_ttl_hours: float = 24.0,
        timeout: float = 120.0,
        requests_per_second: float | None = 5.0,
        max_retries: int = _MAX_RETRIES,
    ) -> None:
        """
        Set up the shared settings; see the class docstring for the arguments.

        Args:
            api_key (str | None): API key, or ``None`` to read ``CENSUS_API_KEY``.
            cache_dir (str | Path | _DefaultCacheDir | None): Cache directory;
                :data:`~census_trade.DEFAULT_CACHE_DIR` for ``~/.cache/census_trade``, ``None``
                (or ``""``) to disable disk caching.
            cache_ttl_hours (float): Freshness window for cached responses.
            timeout (float): Per-request timeout in seconds.
            requests_per_second (float | None): Network-request throttle, or
                ``None`` to disable it.
            max_retries (int): Retries of a transient failure; 0 disables them.

        Raises:
            ValueError: If ``max_retries`` is negative.
        """
        if max_retries < 0:
            msg = f"max_retries must be 0 or more, not {max_retries}"
            raise ValueError(msg)
        self.max_retries = max_retries
        self.api_key = api_key or os.environ.get(_ENV_KEY)
        _register_secret(self.api_key)
        self.cache_dir = _resolve_cache_dir(cache_dir)
        if self.cache_dir:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.cache_ttl_seconds = cache_ttl_hours * 3600.0
        self.timeout = timeout
        self._min_request_interval = (
            1.0 / requests_per_second if requests_per_second else 0.0
        )
        self._last_request_monotonic = 0.0

    def __repr__(self) -> str:
        """
        Describe the client without revealing the API key.

        Returns:
            str: A short representation saying whether a key is configured.
        """
        key = "set" if self.api_key else "missing"
        return f"{type(self).__name__}(api_key={key}, cache_dir={self.cache_dir!s})"

    def _key_params(self) -> list[tuple[str, str]]:
        """
        Return the ``key`` parameter, checking that a key is configured.

        Returns:
            list[tuple[str, str]]: A one-element list with the ``key`` pair.

        Raises:
            ValueError: If no API key was configured.
        """
        if not self.api_key:
            msg = (
                "No Census API key configured. Pass api_key=... or set the "
                f"{_ENV_KEY} environment variable. Register for a free key at "
                "https://api.census.gov/data/key_signup.html."
            )
            raise ValueError(msg)
        # Registered here rather than in __init__ so a key assigned after
        # construction is covered too.
        _register_secret(self.api_key)
        return [("key", self.api_key)]

    @staticmethod
    def _check_endpoint(endpoint: str) -> str:
        """
        Normalise and validate an endpoint name.

        Args:
            endpoint (str): An endpoint such as ``"imports/hs"``.

        Returns:
            str: The endpoint without surrounding slashes or whitespace.

        Raises:
            ValueError: If the endpoint is not supported.
        """
        name = endpoint.strip().strip("/")
        if name not in _ENDPOINTS:
            msg = f"Unknown endpoint {endpoint!r}. Choose one of: {', '.join(_ENDPOINTS)}."
            raise ValueError(msg)
        return name

    # ------------------------------------------------------------------ #
    # Metadata
    # ------------------------------------------------------------------ #
    @staticmethod
    def endpoints() -> pd.DataFrame:
        """
        List the supported endpoints.

        Returns:
            pd.DataFrame: One row per endpoint, with the predicate that holds its
            classification code and a description.
        """
        return pd.DataFrame(
            [
                {"endpoint": name, "code_variable": code, "description": text}
                for name, (code, text) in _ENDPOINTS.items()
            ]
        )

    @staticmethod
    def _variables_frame(meta: _Payload) -> pd.DataFrame:
        """
        Turn an endpoint's ``variables.json`` into a table.

        Args:
            meta (_Payload): The decoded metadata.

        Returns:
            pd.DataFrame: One row per variable, sorted by name.
        """
        info_map = meta.get("variables", {}) if isinstance(meta, dict) else {}
        rows = [
            {
                "name": var,
                "label": info.get("label", ""),
                "type": info.get("predicateType", ""),
                "predicate_only": bool(info.get("predicateOnly", False)),
            }
            for var, info in info_map.items()
            if var not in {"for", "in", "ucgid"}
        ]
        return pd.DataFrame(rows).sort_values("name").reset_index(drop=True)

    # ------------------------------------------------------------------ #
    # Data
    # ------------------------------------------------------------------ #
    @staticmethod
    def _default_variables(name: str) -> list[str]:
        """
        Return the default ``get`` list for an endpoint.

        Args:
            name (str): A validated endpoint name.

        Returns:
            list[str]: Partner, value, charge and weight variables, plus the
            quantity fields on the HS endpoints.
        """
        imports = name.startswith("imports/")
        base = list(_DEFAULT_IMPORT_VARIABLES if imports else _DEFAULT_EXPORT_VARIABLES)
        if name.endswith("/hs"):
            base += list(_HS_IMPORT_EXTRA if imports else _HS_EXPORT_EXTRA)
        return base

    def _plan(
        self,
        endpoint: str,
        variables: str | Sequence[str] | None,
        commodity: str | None,
        level: str | None,
        country: str | None,
        start: str,
        end: str | None,
        predicates: Mapping[str, str] | None,
    ) -> _Plan:
        """
        Turn :meth:`CensusTrade.get_data`'s arguments into the yearly requests.

        Args:
            endpoint (str): As for :meth:`CensusTrade.get_data`.
            variables (str | Sequence[str] | None): As for
                :meth:`CensusTrade.get_data`.
            commodity (str | None): As for :meth:`CensusTrade.get_data`.
            level (str | None): As for :meth:`CensusTrade.get_data`.
            country (str | None): As for :meth:`CensusTrade.get_data`.
            start (str): As for :meth:`CensusTrade.get_data`.
            end (str | None): As for :meth:`CensusTrade.get_data`.
            predicates (Mapping[str, str] | None): As for
                :meth:`CensusTrade.get_data`.

        Returns:
            _Plan: The endpoint, the requested variables, the time spans and
            each span's parameters.
        """
        name = self._check_endpoint(endpoint)
        if variables is None:
            wanted = self._default_variables(name)
        elif isinstance(variables, str):
            wanted = [v.strip() for v in variables.split(",") if v.strip()]
        else:
            wanted = list(variables)
        filters: list[tuple[str, str]] = []
        if commodity is not None:
            filters.append((_ENDPOINTS[name][0], str(commodity)))
        if level is not None:
            filters.append(("COMM_LVL", level))
        if country is not None:
            filters.append(("CTY_CODE", str(country)))
        filters += [(k, str(v)) for k, v in (predicates or {}).items()]
        spans = _time_chunks(start, end or start)
        requests_ = [
            [("get", ",".join(wanted)), *filters, ("time", span), *self._key_params()]
            for span in spans
        ]
        return _Plan(name, wanted, spans, requests_)

    @staticmethod
    def _assemble(
        plan: _Plan,
        payloads: Sequence[_Payload],
        *,
        countries_only: bool,
        tidy: bool,
    ) -> pd.DataFrame:
        """
        Stack the yearly payloads into the result DataFrame.

        Args:
            plan (_Plan): The query.
            payloads (Sequence[_Payload]): One decoded payload per span, in order.
            countries_only (bool): Drop regional groupings and totals.
            tidy (bool): Return the long ``tidy=True`` frame.

        Returns:
            pd.DataFrame: The rows, oldest first.
        """
        frames = []
        for number, (span, rows) in enumerate(
            zip(plan.spans, payloads, strict=True), start=1
        ):
            chunk = _rows_to_frame(rows if isinstance(rows, list) else [])
            _log.debug(
                "%s: request %d of %d (%s), %d rows",
                plan.name,
                number,
                len(plan.spans),
                span,
                len(chunk),
            )
            frames.append(chunk)
        frames = [f for f in frames if not f.empty]
        if not frames:
            frame = pd.DataFrame(columns=["date", *plan.wanted])
        else:
            frame = _tidy(pd.concat(frames, ignore_index=True))
            if countries_only:
                frame = drop_aggregates(frame)
        _log.info(
            "Fetched %d rows from %s in %d request(s)",
            len(frame),
            plan.name,
            len(plan.spans),
        )
        return _to_tidy(frame, plan.name) if tidy else frame


class CensusTrade(_CensusBase):
    """
    Client for the U.S. Census Bureau international trade timeseries API.

    One instance authenticates, lists endpoints and their variables, and pulls
    monthly trade rows into tidy DataFrames. Network access, throttling and the
    on-disk response cache are handled internally. The async twin is
    :class:`AsyncCensusTrade`, also reachable as ``CensusTrade.AsyncAPI``.

    Args:
        api_key (str | None): Census API key. When omitted the
            ``CENSUS_API_KEY`` environment variable is used; if neither is set,
            data queries raise :class:`ValueError`. Register for a free key at
            https://api.census.gov/data/key_signup.html.
        cache_dir (str | Path | _DefaultCacheDir | None): Directory used to
            cache raw API responses. The default, :data:`~census_trade.DEFAULT_CACHE_DIR`,
            means ``~/.cache/census_trade`` (resolved when the client is built).
            ``None`` (or ``""``) disables the on-disk cache.
        cache_ttl_hours (float): How long a cached response stays fresh. Trade
            data are released monthly, so the 24-hour default is conservative.
        timeout (float): Per-request timeout in seconds.
        requests_per_second (float | None): Client-side throttle for network
            requests (cache hits are never throttled); ``None`` disables it.
        session (requests.Session | None): Optional pre-configured session, used
            as passed. When omitted a new one with the package User-Agent is made.
        max_retries (int): How often a transient failure (HTTP 429, 500, 502,
            503, 504, a connection error or a timeout) is retried, with
            exponential backoff (about 1s, 2s, 4s, 8s, jittered, capped at 30s;
            a numeric ``Retry-After`` wins on 429/503). Other 4xx answers are
            never retried. The retries are done by this client, so they also
            apply to a supplied ``session``; pass 0 if that session already
            retries on its own.
    """

    # The async client, set below once AsyncCensusTrade is defined.
    AsyncAPI: ClassVar[type[AsyncCensusTrade]]

    def __init__(
        self,
        api_key: str | None = None,
        cache_dir: str | Path | _DefaultCacheDir | None = DEFAULT_CACHE_DIR,
        cache_ttl_hours: float = 24.0,
        timeout: float = 120.0,
        requests_per_second: float | None = 5.0,
        session: requests.Session | None = None,
        max_retries: int = _MAX_RETRIES,
    ) -> None:
        """
        Initialise the client; no network access happens here.

        Args:
            api_key (str | None): API key, or ``None`` to read ``CENSUS_API_KEY``.
            cache_dir (str | Path | _DefaultCacheDir | None): Cache directory;
                :data:`~census_trade.DEFAULT_CACHE_DIR` for ``~/.cache/census_trade``, ``None``
                (or ``""``) to disable disk caching.
            cache_ttl_hours (float): Freshness window for cached responses.
            timeout (float): Per-request timeout in seconds.
            requests_per_second (float | None): Network-request throttle, or
                ``None`` to disable it.
            session (requests.Session | None): Optional HTTP session, used as-is.
            max_retries (int): Retries of a transient failure; 0 disables them.
        """
        super().__init__(
            api_key,
            cache_dir,
            cache_ttl_hours,
            timeout,
            requests_per_second,
            max_retries,
        )
        if session is None:
            session = requests.Session()
            session.headers["User-Agent"] = _USER_AGENT
        self.session = session

    # ------------------------------------------------------------------ #
    # HTTP + cache
    # ------------------------------------------------------------------ #
    def _throttle(self) -> None:
        """Sleep just enough to respect the configured requests-per-second cap."""
        if not self._min_request_interval:
            return
        wait = self._min_request_interval - (
            time.monotonic() - self._last_request_monotonic
        )
        if wait > 0:
            _log.debug("Throttling: sleeping %.3fs", wait)
            time.sleep(wait)
        self._last_request_monotonic = time.monotonic()

    def _get(self, path: str, params: Sequence[tuple[str, str]]) -> requests.Response:
        """
        GET a path, retrying transient failures, and return the last response.

        Every attempt goes through the throttle. HTTP 429/500/502/503/504 and
        connection errors or timeouts are retried up to ``max_retries`` times
        (see :func:`_retry_wait` for the waits), each retry logged at WARNING.
        Once the retries are used up the last response is returned (and turned
        into the usual error by ``_decode``) or the last transport error raised.

        Args:
            path (str): Path below the base URL.
            params (Sequence[tuple[str, str]]): Query parameters, key included.

        Returns:
            requests.Response: The final response, whatever its status.

        Raises:
            RuntimeError: On a network failure that is not retried, or persists.
        """
        attempts = self.max_retries + 1
        attempt = 1
        while True:
            self._throttle()
            _log.debug("GET %s %s", path, _loggable(params))
            started = time.monotonic()
            try:
                resp = self.session.get(
                    _BASE_URL + path, params=list(params), timeout=self.timeout
                )
            except requests.RequestException as exc:
                if attempt >= attempts or not isinstance(exc, _RETRY_ERRORS):
                    # requests puts the full URL, key included, in its messages.
                    msg = _redact(
                        f"Request to the Census API failed: {exc}", self.api_key
                    )
                    raise RuntimeError(msg) from None
                reason = type(exc).__name__
                wait = _retry_wait(attempt, None, None)
            else:
                _log.debug(
                    "HTTP %s for %s in %.2fs",
                    resp.status_code,
                    path,
                    time.monotonic() - started,
                )
                if attempt >= attempts or resp.status_code not in _RETRY_STATUSES:
                    return resp
                reason = f"HTTP {resp.status_code}"
                wait = _retry_wait(
                    attempt, resp.status_code, resp.headers.get("Retry-After")
                )
            attempt += 1
            _log_retry(path, wait, attempt, attempts, reason)
            time.sleep(wait)

    def _request(self, path: str, params: Sequence[tuple[str, str]]) -> _Payload:
        """
        Perform one GET against the API and return the decoded JSON payload.

        Serves a fresh cached payload when one exists; otherwise calls the API
        (see :meth:`_get` for the retries) and caches the result; only a
        successful answer is ever cached. The Census API answers "no rows" with
        HTTP 204 and an empty body, which is returned as an empty list. Errors
        come back as plain text with a 4xx status, or as an HTML page for a bad
        key; both are raised as :class:`RuntimeError` with the API key removed
        (by ``_decode``; network failures by :meth:`_get`).

        Args:
            path (str): Path below the base URL (an endpoint, or its
                ``variables.json``).
            params (Sequence[tuple[str, str]]): Query parameters as (name, value)
                pairs, including ``key`` for data queries.

        Returns:
            _Payload: The decoded payload (a list of rows, or a metadata dict).
        """
        cache_file = _cache_path(self.cache_dir, path, params)
        cached = _read_cache(cache_file, self.cache_ttl_seconds, path)
        if cached is not None:
            return cached

        resp = self._get(path, params)
        payload = _decode(resp.status_code, resp.text, resp.json, self.api_key)
        if cache_file:
            cache_file.write_text(json.dumps(payload), encoding="utf-8")
        return payload

    # ------------------------------------------------------------------ #
    # Metadata
    # ------------------------------------------------------------------ #
    def variables(self, endpoint: str) -> pd.DataFrame:
        """
        List an endpoint's variables (public metadata; no key needed).

        Args:
            endpoint (str): An endpoint such as ``"imports/hs"``.

        Returns:
            pd.DataFrame: One row per variable with its label, type and whether
            it can be used as a predicate, sorted by name.
        """
        name = self._check_endpoint(endpoint)
        return self._variables_frame(self._request(f"{name}/variables.json", []))

    # ------------------------------------------------------------------ #
    # Data
    # ------------------------------------------------------------------ #
    def _get_frame(
        self,
        endpoint: str,
        variables: str | Sequence[str] | None = None,
        commodity: str | None = None,
        level: str | None = None,
        country: str | None = None,
        start: str = "2014-01",
        end: str | None = None,
        predicates: Mapping[str, str] | None = None,
        countries_only: bool = False,
        *,
        tidy: bool = False,
    ) -> pd.DataFrame:
        """
        Do the work of :meth:`get_data`, always returning pandas.

        Args:
            endpoint (str): As for :meth:`get_data`.
            variables (str | Sequence[str] | None): As for :meth:`get_data`.
            commodity (str | None): As for :meth:`get_data`.
            level (str | None): As for :meth:`get_data`.
            country (str | None): As for :meth:`get_data`.
            start (str): As for :meth:`get_data`.
            end (str | None): As for :meth:`get_data`.
            predicates (Mapping[str, str] | None): As for :meth:`get_data`.
            countries_only (bool): As for :meth:`get_data`.
            tidy (bool): As for :meth:`get_data`.

        Returns:
            pd.DataFrame: The rows.
        """
        plan = self._plan(
            endpoint, variables, commodity, level, country, start, end, predicates
        )
        payloads = [self._request(plan.name, params) for params in plan.requests]
        return self._assemble(plan, payloads, countries_only=countries_only, tidy=tidy)

    @overload
    def get_data(
        self,
        endpoint: str,
        variables: str | Sequence[str] | None = ...,
        commodity: str | None = ...,
        level: str | None = ...,
        country: str | None = ...,
        start: str = ...,
        end: str | None = ...,
        predicates: Mapping[str, str] | None = ...,
        countries_only: bool = ...,
        *,
        tidy: bool = ...,
        as_polars: Literal[False] = ...,
    ) -> pd.DataFrame: ...

    @overload
    def get_data(
        self,
        endpoint: str,
        variables: str | Sequence[str] | None = ...,
        commodity: str | None = ...,
        level: str | None = ...,
        country: str | None = ...,
        start: str = ...,
        end: str | None = ...,
        predicates: Mapping[str, str] | None = ...,
        countries_only: bool = ...,
        *,
        tidy: bool = ...,
        as_polars: Literal[True],
    ) -> pl.DataFrame: ...

    def get_data(
        self,
        endpoint: str,
        variables: str | Sequence[str] | None = None,
        commodity: str | None = None,
        level: str | None = None,
        country: str | None = None,
        start: str = "2014-01",
        end: str | None = None,
        predicates: Mapping[str, str] | None = None,
        countries_only: bool = False,
        *,
        tidy: bool = False,
        as_polars: bool = False,
    ) -> pd.DataFrame | pl.DataFrame:
        """
        Fetch monthly trade rows into a tidy DataFrame.

        The month range is requested one calendar year at a time; the results
        are stacked, numeric fields are converted and a ``date`` column is added.

        Args:
            endpoint (str): An endpoint such as ``"imports/hs"``.
            variables (str | Sequence[str] | None): Variables to request (a list
                or a comma-separated string); ``None`` uses a default set of
                partner, value, charge and weight fields.
            commodity (str | None): Classification code (HS, NAICS or end-use,
                depending on the endpoint), for example ``"090111"``.
            level (str | None): Classification level (``COMM_LVL``), for example
                ``"HS6"``.
            country (str | None): A partner country code (``CTY_CODE``), for
                example ``"5520"`` for Vietnam.
            start (str): First month, ``YYYY-MM``; a year (``YYYY``) or quarter
                (``YYYY-Qn``) starts at its first month.
            end (str | None): Last month, ``YYYY-MM``, inclusive; a year or
                quarter runs through its last month (``"2024"`` means through
                2024-12). Defaults to ``start``, so ``start="2024"`` alone is the
                whole year.
            predicates (Mapping[str, str] | None): Further predicates passed to
                the API as-is, for example ``{"DISTRICT": "13"}``.
            countries_only (bool): Drop regional groupings and totals
                (:func:`drop_aggregates`).
            tidy (bool): Return the long frame instead: ``date``, the
                dimensions (``flow``, ``classification``, ``commodity_level``,
                ``commodity_code``, ``commodity_name``, ``country_code``,
                ``country_name``, plus any other code column such as
                ``district``), ``variable`` (the measure id, e.g.
                ``GEN_VAL_MO``), ``value`` and ``unit`` (``USD``, ``kg`` or
                the quantity unit).
            as_polars (bool): Return a polars DataFrame (needs the ``polars``
                extra).

        Returns:
            pd.DataFrame | pl.DataFrame: The rows, oldest first; empty when the
            API has none.
        """
        frame = self._get_frame(
            endpoint,
            variables,
            commodity,
            level,
            country,
            start,
            end,
            predicates,
            countries_only,
            tidy=tidy,
        )
        return _as_polars(frame) if as_polars else frame

    # ------------------------------------------------------------------ #
    # Writers
    # ------------------------------------------------------------------ #
    def to_csv(self, path: str | Path, endpoint: str, **kwargs: Any) -> Path:
        """
        Fetch data with :meth:`get_data` and write it to a CSV file.

        Args:
            path (str | Path): Destination file.
            endpoint (str): An endpoint such as ``"imports/hs"``.
            **kwargs (Any): Passed to :meth:`get_data` (``tidy`` included).

        Returns:
            Path: The path written.
        """
        out = Path(path)
        frame = self._get_frame(endpoint, **kwargs)
        frame.to_csv(out, index=False)
        _log.info("Wrote %d rows to %s", len(frame), out)
        return out

    def to_excel(self, path: str | Path, endpoint: str, **kwargs: Any) -> Path:
        """
        Fetch data with :meth:`get_data` and write it to an Excel workbook.

        Args:
            path (str | Path): Destination ``.xlsx`` file.
            endpoint (str): An endpoint such as ``"imports/hs"``.
            **kwargs (Any): Passed to :meth:`get_data` (``tidy`` included).

        Returns:
            Path: The path written.
        """
        out = Path(path)
        frame = self._get_frame(endpoint, **kwargs)
        frame.to_excel(out, index=False)
        _log.info("Wrote %d rows to %s", len(frame), out)
        return out

    def to_parquet(self, path: str | Path, endpoint: str, **kwargs: Any) -> Path:
        """
        Fetch data with :meth:`get_data` and write it to a Parquet file.

        Args:
            path (str | Path): Destination ``.parquet`` file.
            endpoint (str): An endpoint such as ``"imports/hs"``.
            **kwargs (Any): Passed to :meth:`get_data` (``tidy`` included).

        Returns:
            Path: The path written.
        """
        out = Path(path)
        frame = self._get_frame(endpoint, **kwargs)
        frame.to_parquet(out, index=False)
        _log.info("Wrote %d rows to %s", len(frame), out)
        return out

    def to_json(self, path: str | Path, endpoint: str, **kwargs: Any) -> Path:
        """
        Fetch data with :meth:`get_data` and write it as JSON records.

        Args:
            path (str | Path): Destination ``.json`` file.
            endpoint (str): An endpoint such as ``"imports/hs"``.
            **kwargs (Any): Passed to :meth:`get_data` (``tidy`` included).

        Returns:
            Path: The path written.
        """
        out = Path(path)
        frame = self._get_frame(endpoint, **kwargs)
        frame.to_json(out, orient="records", date_format="iso", indent=2)
        _log.info("Wrote %d rows to %s", len(frame), out)
        return out

    # ------------------------------------------------------------------ #
    # Incremental update
    # ------------------------------------------------------------------ #
    def new_observations(
        self,
        existing: pd.DataFrame | str | Path,
        endpoint: str,
        *,
        include_revisions: bool = True,
        **kwargs: Any,
    ) -> pd.DataFrame:
        """
        Fetch only the rows missing from what is already held.

        The file-free building block of :meth:`update_csv`: it fetches the
        query and returns the rows whose key (``time`` and the code columns;
        in the tidy shape the dimension codes, ``variable`` and ``date``) is
        not in ``existing``, plus, with ``include_revisions``, rows whose
        values changed.

        Args:
            existing (pd.DataFrame | str | Path): The rows held, or a CSV of
                them (a missing file counts as empty).
            endpoint (str): An endpoint such as ``"imports/hs"``.
            include_revisions (bool): Also return revised rows.
            **kwargs (Any): Passed to :meth:`get_data` (``commodity``,
                ``start``, ``tidy``...), matching how ``existing`` was fetched.

        Returns:
            pd.DataFrame: The new (and revised) rows; empty when up to date.
        """
        fresh = self._get_frame(endpoint, **kwargs)
        held = _coerce_existing(existing, fresh)
        new = _select_new(fresh, held, include_revisions=include_revisions)
        _log.info(
            "%s: %d new/revised rows versus the existing extract", endpoint, len(new)
        )
        return new

    def update_csv(
        self, path: str | Path, endpoint: str, **kwargs: Any
    ) -> pd.DataFrame:
        """
        Create or update a CSV with new and revised rows.

        The first run (no file yet) writes the whole extract. Later runs fetch
        the query again and upsert on the row key (see
        :meth:`new_observations`): revised values overwrite the stored ones,
        new rows are added and rows the fresh pull does not cover are kept. If
        nothing changed the file is left untouched. Works in the default and
        the ``tidy=True`` shape (use the same one on every run).

        Args:
            path (str | Path): The CSV.
            endpoint (str): An endpoint such as ``"imports/hs"``.
            **kwargs (Any): Passed to :meth:`get_data`.

        Returns:
            pd.DataFrame: The rows added or revised (everything on the first
            run); empty when the file was already up to date.
        """
        target = Path(path)
        fresh = self._get_frame(endpoint, **kwargs)
        if not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            fresh.to_csv(target, index=False)
            _log.info("Created %s with %d rows", target, len(fresh))
            return fresh
        held = _read_existing(target, fresh)
        changed = _select_new(fresh, held)
        if changed.empty:
            _log.info("%s is already up to date", target)
            return changed
        combined = _upsert(held, fresh)
        combined.to_csv(target, index=False)
        _log.info(
            "Upserted %d new/revised rows into %s (%d rows total)",
            len(changed),
            target,
            len(combined),
        )
        return changed


class AsyncCensusTrade(_CensusBase):
    """
    Async counterpart of :class:`CensusTrade`, backed by ``httpx.AsyncClient``.

    Mirrors the read surface of :class:`CensusTrade`: :meth:`endpoints`,
    :meth:`variables` and :meth:`get_data`, with the same arguments (``tidy``
    and ``as_polars`` included) and the same rows. The yearly requests of one
    query run concurrently, at most ``max_concurrency`` at a time, while the
    throttle still spaces network requests. The disk cache (directory, file
    format, key-free file names) is shared with the sync client, as are the
    User-Agent, the error handling and the log lines.

    Use it as an async context manager so the HTTP client is closed (or call
    :meth:`aclose`)::

        async with AsyncCensusTrade() as ct:
            coffee, cocoa = await asyncio.gather(
                ct.get_data(
                    "imports/hs", commodity="090111", start="2015-01", end="2024-12"
                ),
                ct.get_data(
                    "imports/hs", commodity="180100", start="2015-01", end="2024-12"
                ),
            )

    It is also reachable as ``CensusTrade.AsyncAPI``.

    Args:
        api_key (str | None): Census API key, or ``None`` to read
            ``CENSUS_API_KEY``.
        cache_dir (str | Path | _DefaultCacheDir | None): Directory used to
            cache raw API responses. The default, :data:`~census_trade.DEFAULT_CACHE_DIR`,
            means ``~/.cache/census_trade`` (resolved when the client is built).
            ``None`` (or ``""``) disables the on-disk cache.
        cache_ttl_hours (float): How long a cached response stays fresh.
        timeout (float): Per-request timeout in seconds.
        requests_per_second (float | None): Network-request throttle, or
            ``None`` to disable it.
        client (httpx.AsyncClient | None): HTTP client to reuse; it is never
            closed by this object. By default one is created on first use and
            closed by :meth:`aclose`.
        max_concurrency (int): Most requests in flight at once.
        max_retries (int): Retries of a transient failure, as for
            :class:`CensusTrade` (waits use ``asyncio.sleep``); 0 disables them.
    """

    def __init__(
        self,
        api_key: str | None = None,
        cache_dir: str | Path | _DefaultCacheDir | None = DEFAULT_CACHE_DIR,
        cache_ttl_hours: float = 24.0,
        timeout: float = 120.0,
        requests_per_second: float | None = 5.0,
        client: httpx.AsyncClient | None = None,
        max_concurrency: int = _MAX_CONCURRENCY,
        max_retries: int = _MAX_RETRIES,
    ) -> None:
        """
        Initialise the async client; no network access happens here.

        Args:
            api_key (str | None): API key, or ``None`` to read ``CENSUS_API_KEY``.
            cache_dir (str | Path | _DefaultCacheDir | None): Cache directory;
                :data:`~census_trade.DEFAULT_CACHE_DIR` for ``~/.cache/census_trade``, ``None``
                (or ``""``) to disable disk caching.
            cache_ttl_hours (float): Freshness window for cached responses.
            timeout (float): Per-request timeout in seconds.
            requests_per_second (float | None): Network-request throttle, or
                ``None`` to disable it.
            client (httpx.AsyncClient | None): Optional HTTP client, used as-is.
            max_concurrency (int): Most requests in flight at once.
            max_retries (int): Retries of a transient failure; 0 disables them.

        Raises:
            ValueError: If ``max_concurrency`` is below 1.
        """
        super().__init__(
            api_key,
            cache_dir,
            cache_ttl_hours,
            timeout,
            requests_per_second,
            max_retries,
        )
        if max_concurrency < 1:
            msg = f"max_concurrency must be at least 1, not {max_concurrency}"
            raise ValueError(msg)
        self.max_concurrency = max_concurrency
        # A caller-supplied client is never closed here; a lazily created one is.
        self._client = client
        self._owns_client = client is None
        # Monotonic time of the next free request slot (see _throttle).
        self._next_slot: float | None = None

    async def __aenter__(self) -> AsyncCensusTrade:  # ruff: ignore[non-self-return-type] - concrete class is fine
        """
        Enter the async context.

        Returns:
            AsyncCensusTrade: This client.
        """
        return self

    async def __aexit__(self, *_exc: object) -> None:
        """Close the HTTP client this object created, on leaving the context."""
        await self.aclose()

    async def aclose(self) -> None:
        """Close the HTTP client if this object created it."""
        if self._owns_client and self._client is not None:
            await self._client.aclose()
            self._client = None

    def _http(self) -> httpx.AsyncClient:
        """
        Return the HTTP client, creating it on first use.

        Returns:
            httpx.AsyncClient: The client.
        """
        if self._client is None:
            self._client = httpx.AsyncClient(headers={"User-Agent": _USER_AGENT})
            self._owns_client = True
        return self._client

    # ------------------------------------------------------------------ #
    # HTTP + cache
    # ------------------------------------------------------------------ #
    async def _throttle(self) -> None:
        """
        Wait (without blocking the loop) to respect the requests-per-second cap.

        Each request books the next free slot before it waits, so concurrent
        requests queue up behind each other rather than all waiting the same
        amount; the first request never waits.
        """
        if not self._min_request_interval:
            return
        now = time.monotonic()
        slot = now if self._next_slot is None else max(now, self._next_slot)
        self._next_slot = slot + self._min_request_interval
        wait = slot - now
        if wait > 0:
            _log.debug("Throttling: sleeping %.3fs", wait)
            await _asleep(wait)

    async def _get(
        self, path: str, params: Sequence[tuple[str, str]]
    ) -> httpx.Response:
        """
        GET a path, retrying transient failures, and return the last response.

        The async twin of :meth:`CensusTrade._get`: the same retry policy and
        log lines, waiting with ``asyncio.sleep``; every attempt goes through
        the throttle.

        Args:
            path (str): Path below the base URL.
            params (Sequence[tuple[str, str]]): Query parameters, key included.

        Returns:
            httpx.Response: The final response, whatever its status.

        Raises:
            RuntimeError: On a network failure that is not retried, or persists.
        """
        attempts = self.max_retries + 1
        attempt = 1
        while True:
            await self._throttle()
            _log.debug("GET %s %s", path, _loggable(params))
            started = time.monotonic()
            try:
                resp = await self._http().get(
                    _BASE_URL + path, params=list(params), timeout=self.timeout
                )
            except httpx.HTTPError as exc:
                if attempt >= attempts or not isinstance(exc, _ASYNC_RETRY_ERRORS):
                    # httpx may put the full URL, key included, in its messages.
                    msg = _redact(
                        f"Request to the Census API failed: {exc}", self.api_key
                    )
                    raise RuntimeError(msg) from None
                reason = type(exc).__name__
                wait = _retry_wait(attempt, None, None)
            else:
                _log.debug(
                    "HTTP %s for %s in %.2fs",
                    resp.status_code,
                    path,
                    time.monotonic() - started,
                )
                if attempt >= attempts or resp.status_code not in _RETRY_STATUSES:
                    return resp
                reason = f"HTTP {resp.status_code}"
                wait = _retry_wait(
                    attempt, resp.status_code, resp.headers.get("Retry-After")
                )
            attempt += 1
            _log_retry(path, wait, attempt, attempts, reason)
            await _asleep(wait)

    async def _request(self, path: str, params: Sequence[tuple[str, str]]) -> _Payload:
        """
        Perform one async GET and return the decoded JSON payload.

        The async twin of :meth:`CensusTrade._request`: the same cache, throttle,
        retries, HTTP 204 handling and errors, with the key removed from every
        message.

        Args:
            path (str): Path below the base URL.
            params (Sequence[tuple[str, str]]): Query parameters, including
                ``key`` for data queries.

        Returns:
            _Payload: The decoded payload (a list of rows, or a metadata dict).
        """
        cache_file = _cache_path(self.cache_dir, path, params)
        cached = _read_cache(cache_file, self.cache_ttl_seconds, path)
        if cached is not None:
            return cached

        resp = await self._get(path, params)
        payload = _decode(resp.status_code, resp.text, resp.json, self.api_key)
        if cache_file:
            cache_file.write_text(json.dumps(payload), encoding="utf-8")
        return payload

    # ------------------------------------------------------------------ #
    # Metadata
    # ------------------------------------------------------------------ #
    async def variables(self, endpoint: str) -> pd.DataFrame:
        """
        List an endpoint's variables (async :meth:`CensusTrade.variables`).

        Args:
            endpoint (str): An endpoint such as ``"imports/hs"``.

        Returns:
            pd.DataFrame: One row per variable, sorted by name.
        """
        name = self._check_endpoint(endpoint)
        return self._variables_frame(await self._request(f"{name}/variables.json", []))

    # ------------------------------------------------------------------ #
    # Data
    # ------------------------------------------------------------------ #
    async def _get_frame(
        self,
        endpoint: str,
        variables: str | Sequence[str] | None = None,
        commodity: str | None = None,
        level: str | None = None,
        country: str | None = None,
        start: str = "2014-01",
        end: str | None = None,
        predicates: Mapping[str, str] | None = None,
        countries_only: bool = False,
        *,
        tidy: bool = False,
    ) -> pd.DataFrame:
        """
        Do the work of :meth:`get_data`, always returning pandas.

        Args:
            endpoint (str): As for :meth:`CensusTrade.get_data`.
            variables (str | Sequence[str] | None): As for
                :meth:`CensusTrade.get_data`.
            commodity (str | None): As for :meth:`CensusTrade.get_data`.
            level (str | None): As for :meth:`CensusTrade.get_data`.
            country (str | None): As for :meth:`CensusTrade.get_data`.
            start (str): As for :meth:`CensusTrade.get_data`.
            end (str | None): As for :meth:`CensusTrade.get_data`.
            predicates (Mapping[str, str] | None): As for
                :meth:`CensusTrade.get_data`.
            countries_only (bool): As for :meth:`CensusTrade.get_data`.
            tidy (bool): As for :meth:`CensusTrade.get_data`.

        Returns:
            pd.DataFrame: The rows.
        """
        plan = self._plan(
            endpoint, variables, commodity, level, country, start, end, predicates
        )
        gate = asyncio.Semaphore(self.max_concurrency)

        async def one(params: list[tuple[str, str]]) -> _Payload:
            """
            Fetch one yearly request once a slot is free.

            Args:
                params (list[tuple[str, str]]): The request's parameters.

            Returns:
                _Payload: The decoded payload.
            """
            async with gate:
                return await self._request(plan.name, params)

        # gather keeps the payloads in request (year) order.
        payloads = await asyncio.gather(*(one(params) for params in plan.requests))
        return self._assemble(plan, payloads, countries_only=countries_only, tidy=tidy)

    @overload
    async def get_data(
        self,
        endpoint: str,
        variables: str | Sequence[str] | None = ...,
        commodity: str | None = ...,
        level: str | None = ...,
        country: str | None = ...,
        start: str = ...,
        end: str | None = ...,
        predicates: Mapping[str, str] | None = ...,
        countries_only: bool = ...,
        *,
        tidy: bool = ...,
        as_polars: Literal[False] = ...,
    ) -> pd.DataFrame: ...

    @overload
    async def get_data(
        self,
        endpoint: str,
        variables: str | Sequence[str] | None = ...,
        commodity: str | None = ...,
        level: str | None = ...,
        country: str | None = ...,
        start: str = ...,
        end: str | None = ...,
        predicates: Mapping[str, str] | None = ...,
        countries_only: bool = ...,
        *,
        tidy: bool = ...,
        as_polars: Literal[True],
    ) -> pl.DataFrame: ...

    async def get_data(
        self,
        endpoint: str,
        variables: str | Sequence[str] | None = None,
        commodity: str | None = None,
        level: str | None = None,
        country: str | None = None,
        start: str = "2014-01",
        end: str | None = None,
        predicates: Mapping[str, str] | None = None,
        countries_only: bool = False,
        *,
        tidy: bool = False,
        as_polars: bool = False,
    ) -> pd.DataFrame | pl.DataFrame:
        """
        Fetch monthly trade rows (async :meth:`CensusTrade.get_data`).

        The yearly requests run concurrently (at most ``max_concurrency`` at a
        time); the rows equal the sync client's.

        Args:
            endpoint (str): As for :meth:`CensusTrade.get_data`.
            variables (str | Sequence[str] | None): As for
                :meth:`CensusTrade.get_data`.
            commodity (str | None): As for :meth:`CensusTrade.get_data`.
            level (str | None): As for :meth:`CensusTrade.get_data`.
            country (str | None): As for :meth:`CensusTrade.get_data`.
            start (str): As for :meth:`CensusTrade.get_data`.
            end (str | None): As for :meth:`CensusTrade.get_data`.
            predicates (Mapping[str, str] | None): As for
                :meth:`CensusTrade.get_data`.
            countries_only (bool): As for :meth:`CensusTrade.get_data`.
            tidy (bool): As for :meth:`CensusTrade.get_data`.
            as_polars (bool): As for :meth:`CensusTrade.get_data`.

        Returns:
            pd.DataFrame | pl.DataFrame: The rows, as from
            :meth:`CensusTrade.get_data`.
        """
        frame = await self._get_frame(
            endpoint,
            variables,
            commodity,
            level,
            country,
            start,
            end,
            predicates,
            countries_only,
            tidy=tidy,
        )
        return _as_polars(frame) if as_polars else frame


# The async client is also reachable as ``CensusTrade.AsyncAPI``.
CensusTrade.AsyncAPI = AsyncCensusTrade


class _PlainFormatter(logging.Formatter):
    """
    A file formatter that always renders tracebacks without color.

    ``logging`` caches a record's formatted traceback in ``exc_text`` for the
    next handler. The colored console formatter (on Python 3.13+) renders it
    with ANSI color codes, which would then leak into the log file; this
    formatter ignores the cache and formats the traceback itself.
    """

    def format(self, record: logging.LogRecord) -> str:
        """
        Format a record, re-rendering any traceback as plain text.

        Args:
            record (logging.LogRecord): The record to format.

        Returns:
            str: The formatted line(s).
        """
        cached, record.exc_text = record.exc_text, None
        try:
            return super().format(record)
        finally:
            record.exc_text = cached


def _configure_logging(level: str = "WARNING", log_file: str | None = None) -> None:
    """
    Attach the CLI's console (and optional file) handlers to the package logger.

    Only the command line calls this; the library itself never configures
    logging. The console handler writes colored records to stderr, so stdout
    keeps only the command's output and can still be piped. The file handler,
    when requested, appends every record down to DEBUG with full timestamps,
    whatever the console level. Calling it again replaces the handlers it added
    earlier rather than stacking duplicates.

    Args:
        level (str): Console threshold, one of ``DEBUG``, ``INFO``, ``WARNING``
            or ``ERROR`` (case-insensitive).
        log_file (str | None): Path of a log file to append to, or ``None`` for
            console logging only.

    Raises:
        ValueError: If ``level`` is not one of the accepted names.
    """
    # Imported lazily, like fire: only the CLI needs colored output.
    import colorlog

    name = level.upper()
    if name not in _LOG_LEVELS:
        msg = f"log_level must be one of {', '.join(_LOG_LEVELS)}, got {level!r}."
        raise ValueError(msg)
    console_level = getattr(logging, name)

    # Drop the handlers a previous call installed, keep anything else.
    for handler in list(_log.handlers):
        if getattr(handler, _CLI_HANDLER_FLAG, False):
            _log.removeHandler(handler)
            handler.close()

    console = colorlog.StreamHandler(sys.stderr)
    console.setLevel(console_level)
    console.setFormatter(
        colorlog.ColoredFormatter(
            "%(log_color)s%(asctime)s - %(levelname)s%(reset)s %(message)s",
            datefmt="%H:%M:%S",
            log_colors={
                "DEBUG": "cyan",
                "INFO": "green",
                "WARNING": "yellow",
                "ERROR": "red",
                "CRITICAL": "red,bg_white",
            },
        )
    )
    handlers: list[logging.Handler] = [console]

    if log_file:
        file_handler = logging.FileHandler(log_file, mode="a", encoding="utf-8")
        file_handler.setLevel(logging.DEBUG)
        file_handler.setFormatter(
            _PlainFormatter("%(asctime)s - %(name)s - %(levelname)s - %(message)s")
        )
        handlers.append(file_handler)

    for handler in handlers:
        setattr(handler, _CLI_HANDLER_FLAG, True)
        _log.addHandler(handler)
    # The logger must pass the most verbose level any handler wants.
    _log.setLevel(logging.DEBUG if log_file else console_level)


class _Cli:
    """
    Command-line facade over :class:`CensusTrade`.

    python-fire turns each method into a subcommand and each parameter into a
    flag. Methods return display-ready text, because Fire would otherwise print a
    returned DataFrame's attributes instead of its rows.

    The constructor's parameters become global flags, accepted with any
    command: ``--no-cache``, ``--log-level`` and ``--log-file``.
    """

    def __init__(
        self,
        log_level: str = "WARNING",
        log_file: str | None = None,
        no_cache: bool = False,
    ) -> None:
        """
        Set up CLI logging and the default client.

        Tests replace ``_ct`` with a mocked client.

        Args:
            log_level (str): Console log threshold: ``DEBUG``, ``INFO``,
                ``WARNING`` (default, quiet) or ``ERROR``. Log lines go to
                stderr, so command output on stdout stays clean.
            log_file (str | None): Append a full DEBUG log with timestamps to
                this file. A bare filename is written into ``outputs/``.
            no_cache (bool): Disable the on-disk response cache (``--no-cache``);
                by default responses are cached in the default directory.
        """
        _configure_logging(log_level, self._resolve_out(log_file) if log_file else None)
        self._ct = CensusTrade(cache_dir=None) if no_cache else CensusTrade()

    def endpoints(self) -> str:
        """
        Print the supported endpoints.

        Returns:
            str: The endpoints rendered as text.
        """
        return self._ct.endpoints().to_string(index=False)

    def variables(self, endpoint: str) -> str:
        """
        Print an endpoint's variables.

        Args:
            endpoint (str): An endpoint such as ``imports/hs``.

        Returns:
            str: The variables rendered as text.
        """
        return self._ct.variables(endpoint).to_string(index=False)

    @staticmethod
    def _resolve_out(path: str) -> str:
        """
        Route a bare filename into the ``outputs/`` folder.

        Args:
            path (str): The destination path given on the command line.

        Returns:
            str: ``outputs/<name>`` for a bare filename, else the path unchanged.
        """
        candidate = Path(path)
        if candidate.parent == Path():
            outputs = Path("outputs")
            outputs.mkdir(exist_ok=True)
            return str(outputs / candidate.name)
        return path

    def get_data(
        self,
        endpoint: str,
        variables: str | None = None,
        commodity: str | None = None,
        level: str | None = None,
        country: str | None = None,
        start: str = "2014-01",
        end: str | None = None,
        countries_only: bool = False,
        tidy: bool = False,
    ) -> str:
        """
        Fetch rows and print them.

        Args:
            endpoint (str): An endpoint such as ``imports/hs``.
            variables (str | None): Comma-separated variables; omit for defaults.
            commodity (str | None): Classification code, e.g. ``090111``.
            level (str | None): Classification level, e.g. ``HS6``.
            country (str | None): Partner country code.
            start (str): First month, ``YYYY-MM`` (or ``YYYY``, ``YYYY-Qn``:
                its first month).
            end (str | None): Last month, ``YYYY-MM``, inclusive (or ``YYYY``,
                ``YYYY-Qn``: through its last month).
            countries_only (bool): Drop regional groupings and totals.
            tidy (bool): Long ``date`` / dimensions / ``value`` / ``unit`` rows.

        Returns:
            str: The rows rendered as text.
        """
        frame = self._ct.get_data(
            endpoint,
            variables=variables,
            commodity=None if commodity is None else str(commodity),
            level=level,
            country=None if country is None else str(country),
            start=str(start),
            end=None if end is None else str(end),
            countries_only=countries_only,
            tidy=tidy,
        )
        return frame.to_string(index=False)

    def _write(self, writer: str, path: str, endpoint: str, **kwargs: Any) -> str:
        """
        Call one of the client's writers and report what was written.

        Args:
            writer (str): Name of the writer method, e.g. ``to_csv``.
            path (str): Destination path (bare names go to ``outputs/``).
            endpoint (str): An endpoint such as ``imports/hs``.
            **kwargs (Any): Passed to :meth:`CensusTrade.get_data`.

        Returns:
            str: A status line naming the file.
        """
        target = self._resolve_out(path)
        for key in ("commodity", "country", "start", "end"):
            if kwargs.get(key) is not None:
                kwargs[key] = str(kwargs[key])
        written = getattr(self._ct, writer)(target, endpoint, **kwargs)
        return f"Wrote {written}"

    def to_csv(
        self,
        path: str,
        endpoint: str,
        variables: str | None = None,
        commodity: str | None = None,
        level: str | None = None,
        country: str | None = None,
        start: str = "2014-01",
        end: str | None = None,
        countries_only: bool = False,
        tidy: bool = False,
    ) -> str:
        """
        Fetch rows and write them to CSV.

        Args:
            path (str): Destination file (a bare name goes to ``outputs/``).
            endpoint (str): An endpoint such as ``imports/hs``.
            variables (str | None): Comma-separated variables; omit for defaults.
            commodity (str | None): Classification code.
            level (str | None): Classification level.
            country (str | None): Partner country code.
            start (str): First month, ``YYYY-MM`` (or ``YYYY``, ``YYYY-Qn``:
                its first month).
            end (str | None): Last month, ``YYYY-MM``, inclusive (or ``YYYY``,
                ``YYYY-Qn``: through its last month).
            countries_only (bool): Drop regional groupings and totals.
            tidy (bool): Long ``date`` / dimensions / ``value`` / ``unit`` rows.

        Returns:
            str: A status line naming the file.
        """
        return self._write(
            "to_csv",
            path,
            endpoint,
            variables=variables,
            commodity=commodity,
            level=level,
            country=country,
            start=start,
            end=end,
            countries_only=countries_only,
            tidy=tidy,
        )

    def to_parquet(
        self,
        path: str,
        endpoint: str,
        variables: str | None = None,
        commodity: str | None = None,
        level: str | None = None,
        country: str | None = None,
        start: str = "2014-01",
        end: str | None = None,
        countries_only: bool = False,
        tidy: bool = False,
    ) -> str:
        """
        Fetch rows and write them to Parquet.

        Args:
            path (str): Destination file (a bare name goes to ``outputs/``).
            endpoint (str): An endpoint such as ``imports/hs``.
            variables (str | None): Comma-separated variables; omit for defaults.
            commodity (str | None): Classification code.
            level (str | None): Classification level.
            country (str | None): Partner country code.
            start (str): First month, ``YYYY-MM`` (or ``YYYY``, ``YYYY-Qn``:
                its first month).
            end (str | None): Last month, ``YYYY-MM``, inclusive (or ``YYYY``,
                ``YYYY-Qn``: through its last month).
            countries_only (bool): Drop regional groupings and totals.
            tidy (bool): Long ``date`` / dimensions / ``value`` / ``unit`` rows.

        Returns:
            str: A status line naming the file.
        """
        return self._write(
            "to_parquet",
            path,
            endpoint,
            variables=variables,
            commodity=commodity,
            level=level,
            country=country,
            start=start,
            end=end,
            countries_only=countries_only,
            tidy=tidy,
        )

    def update_csv(
        self,
        path: str,
        endpoint: str,
        variables: str | None = None,
        commodity: str | None = None,
        level: str | None = None,
        country: str | None = None,
        start: str = "2014-01",
        end: str | None = None,
        countries_only: bool = False,
        tidy: bool = False,
    ) -> str:
        """
        Create or update a CSV with new and revised rows (upsert on the row key).

        Args:
            path (str): The CSV (a bare name goes to ``outputs/``).
            endpoint (str): An endpoint such as ``imports/hs``.
            variables (str | None): Comma-separated variables; omit for defaults.
            commodity (str | None): Classification code.
            level (str | None): Classification level.
            country (str | None): Partner country code.
            start (str): First month, ``YYYY-MM`` (or ``YYYY``, ``YYYY-Qn``:
                its first month).
            end (str | None): Last month, ``YYYY-MM``, inclusive (or ``YYYY``,
                ``YYYY-Qn``: through its last month).
            countries_only (bool): Drop regional groupings and totals.
            tidy (bool): Long ``date`` / dimensions / ``value`` / ``unit`` rows.

        Returns:
            str: How many rows were added or revised, and where.
        """
        target = self._resolve_out(path)
        changed = self._ct.update_csv(
            target,
            endpoint,
            variables=variables,
            commodity=None if commodity is None else str(commodity),
            level=level,
            country=None if country is None else str(country),
            start=str(start),
            end=None if end is None else str(end),
            countries_only=countries_only,
            tidy=tidy,
        )
        return f"Wrote {len(changed):,} new/revised rows -> {target}"


#: CLI parameters that carry codes. python-fire parses each argument as a
#: Python literal when it can, so the end-use code ``00000`` (green coffee) would
#: arrive as the int ``0`` and ``2709,2710`` as the tuple ``(2709, 2710)``. Codes
#: such as ``090111`` only survived because Python rejects them as int literals.
_CODE_PARAMS = ("commodity", "country")


def _code_text(value: str) -> str:
    """
    Return a code argument as typed, minus one pair of enclosing quotes.

    This is the python-fire parse function for code parameters. Fire's own
    parser would turn the text into a Python literal; this keeps it as text. The
    usual Fire workaround of quoting a value (``--commodity '"00000"'``) keeps
    working: one pair of matching quotes around the whole value is dropped.

    Args:
        value (str): The argument's raw command-line text.

    Returns:
        str: The code text.
    """
    if len(value) > 1 and value[0] == value[-1] and value[0] in "\"'":
        return value[1:-1]
    return value


def _keep_codes_as_text() -> None:
    """
    Make the CLI pass code arguments on exactly as typed.

    Registers :func:`_code_text` as python-fire's parse function for each
    parameter in :data:`_CODE_PARAMS`, on every command that takes one, so Fire
    hands over the raw command-line text instead of a parsed literal and leading
    zeros survive. Fire applies it however the value is given: ``--commodity
    00000``, ``--commodity=00000`` or positionally, before or after other flags.
    Fire stores the setting on the method itself, so calling this again is
    harmless. :func:`main` calls it; tests that drive Fire directly call it too.
    """
    import inspect  # Finds the commands that take a code parameter.

    import fire  # Imported lazily so the library does not load Fire.

    for name in dir(_Cli):
        command = getattr(_Cli, name)
        if name.startswith("_") or not inspect.isfunction(command):
            continue
        params = inspect.signature(command).parameters
        if codes := [code for code in _CODE_PARAMS if code in params]:
            fire.decorators.SetParseFns(**dict.fromkeys(codes, _code_text))(command)


def _bind_no_cache_flag(argv: list[str]) -> list[str]:
    """
    Pin a bare ``--no-cache`` to ``True`` wherever it appears on the command line.

    Fire lets a bare ``--flag`` take the next word as its value, so in
    ``census-trade --no-cache endpoints`` the subcommand name would be swallowed as the
    value of ``--no-cache``. Rewriting ``--no-cache`` (or ``--no_cache``) to
    ``--no_cache=True`` makes the flag work before or after the subcommand.
    Arguments after a standalone ``--`` (Fire's own flags such as ``--help``)
    are left untouched.

    Args:
        argv (list[str]): The command-line arguments, without the program name.

    Returns:
        list[str]: A new argument list with ``--no-cache`` bound explicitly.
    """
    out: list[str] = []
    for i, arg in enumerate(argv):
        if arg == "--":
            return out + argv[i:]
        out.append("--no_cache=True" if arg in {"--no-cache", "--no_cache"} else arg)
    return out


def main() -> None:
    """
    Run the Fire-generated command-line interface.

    For example::

        census-trade endpoints
        census-trade variables imports/hs
        census-trade to-csv coffee.csv --endpoint imports/hs --commodity 090111 --level HS6

    Raises:
        SystemExit: With code 1 after printing a concise message for an expected
            error (missing key, unknown endpoint, API failure).
    """
    import fire  # Imported lazily so the library does not load Fire.

    _keep_codes_as_text()
    try:
        fire.Fire(_Cli, name="census-trade", command=_bind_no_cache_flag(sys.argv[1:]))
    except (ValueError, RuntimeError, KeyError) as exc:
        # The traceback still goes to the log (shown with --log-level DEBUG and
        # always written to --log-file).
        _log.debug("Command failed", exc_info=True)
        print(f"Error: {exc}", file=sys.stderr)  # ruff: ignore[print] - CLI error output
        raise SystemExit(1) from exc


if __name__ == "__main__":
    main()
