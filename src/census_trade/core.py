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
  * caches raw responses on disk so repeat calls are cheap.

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
"""

from __future__ import annotations

import hashlib  # Derives the on-disk cache filename from the request signature.
import json  # Serialises the cache key and reads/writes cached JSON payloads.
import logging  # Reports requests, cache hits and progress; redacts the key.
import os  # Reads the CENSUS_API_KEY environment variable as a key fallback.
import re  # Validates YYYY-MM months; masks the key parameter in logged URLs.
import sys  # Writes clean CLI error messages to stderr.
import time  # Freshness checks for cached files and the request throttle.
from pathlib import Path  # Cross-platform filesystem paths for the cache/outputs.
from typing import TYPE_CHECKING, Any

import pandas as pd  # The core tabular data type used throughout the module.
import requests  # HTTP client for calling the Census API.

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

__all__ = ["CensusTrade", "add_freight_metrics", "drop_aggregates"]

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
for _name in ("urllib3.connectionpool", "urllib3.util.retry", "census_trade"):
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


def _month(value: str) -> pd.Period:
    """
    Parse a ``YYYY-MM`` string into a monthly period.

    Args:
        value (str): A month such as ``"2024-03"``.

    Returns:
        pd.Period: The month as a monthly :class:`pandas.Period`.

    Raises:
        ValueError: If the string is not a valid ``YYYY-MM`` month.
    """
    # pandas parses many free-form strings ("May 2024"); insist on YYYY-MM.
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", value):
        msg = f"Expected a month as YYYY-MM, got {value!r}."
        raise ValueError(msg)
    return pd.Period(value, freq="M")


def _time_chunks(start: str, end: str) -> list[str]:
    """
    Split a month range into calendar-year ``time`` predicates.

    Long ranges are requested one calendar year at a time, which keeps each
    response small and lets the cache reuse complete years.

    Args:
        start (str): First month, ``YYYY-MM``.
        end (str): Last month, ``YYYY-MM`` (inclusive).

    Returns:
        list[str]: ``time`` predicate values of the form ``"from A to B"``.

    Raises:
        ValueError: If ``end`` is before ``start``.
    """
    first, last = _month(start), _month(end)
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


class CensusTrade:
    """
    Client for the U.S. Census Bureau international trade timeseries API.

    One instance authenticates, lists endpoints and their variables, and pulls
    monthly trade rows into tidy DataFrames. Network access, throttling and the
    on-disk response cache are handled internally.

    Args:
        api_key (str | None): Census API key. When omitted the
            ``CENSUS_API_KEY`` environment variable is used; if neither is set,
            data queries raise :class:`ValueError`. Register for a free key at
            https://api.census.gov/data/key_signup.html.
        cache_dir (str | Path | None): Directory for cached raw responses.
            Defaults to ``~/.cache/census_trade``; a falsy value disables the
            disk cache.
        cache_ttl_hours (float): How long a cached response stays fresh. Trade
            data are released monthly, so the 24-hour default is conservative.
        timeout (float): Per-request timeout in seconds.
        requests_per_second (float | None): Client-side throttle for network
            requests (cache hits are never throttled); ``None`` disables it.
        session (requests.Session | None): Optional pre-configured session, used
            as passed. When omitted a new one with the package User-Agent is made.
    """

    def __init__(
        self,
        api_key: str | None = None,
        cache_dir: str | Path | None = None,
        cache_ttl_hours: float = 24.0,
        timeout: float = 120.0,
        requests_per_second: float | None = 5.0,
        session: requests.Session | None = None,
    ) -> None:
        """
        Initialise the client; no network access happens here.

        Args:
            api_key (str | None): API key, or ``None`` to read ``CENSUS_API_KEY``.
            cache_dir (str | Path | None): Where to cache responses, or a falsy
                value to disable the disk cache.
            cache_ttl_hours (float): Freshness window for cached responses.
            timeout (float): Per-request timeout in seconds.
            requests_per_second (float | None): Network-request throttle, or
                ``None`` to disable it.
            session (requests.Session | None): Optional HTTP session, used as-is.
        """
        self.api_key = api_key or os.environ.get(_ENV_KEY)
        _register_secret(self.api_key)
        if cache_dir is None:
            cache_dir = Path.home() / ".cache" / "census_trade"
        self.cache_dir = Path(cache_dir) if cache_dir else None
        if self.cache_dir:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.cache_ttl_seconds = cache_ttl_hours * 3600.0
        self.timeout = timeout
        if session is None:
            session = requests.Session()
            session.headers["User-Agent"] = _USER_AGENT
        self.session = session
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
        return f"CensusTrade(api_key={key}, cache_dir={self.cache_dir!s})"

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

    def _request(self, path: str, params: Sequence[tuple[str, str]]) -> _Payload:
        """
        Perform one GET against the API and return the decoded JSON payload.

        Serves a fresh cached payload when one exists; otherwise calls the API
        and caches the result. The Census API answers "no rows" with HTTP 204 and
        an empty body, which is returned as an empty list. Errors come back as
        plain text with a 4xx status, or as an HTML page for a bad key; both are
        raised as :class:`RuntimeError` with the API key removed.

        Args:
            path (str): Path below the base URL (an endpoint, or its
                ``variables.json``).
            params (Sequence[tuple[str, str]]): Query parameters as (name, value)
                pairs, including ``key`` for data queries.

        Returns:
            _Payload: The decoded payload (a list of rows, or a metadata dict).

        Raises:
            RuntimeError: On a network failure, an error status or a non-JSON
                response.
        """
        cache_file = _cache_path(self.cache_dir, path, params)
        if cache_file and cache_file.exists():
            age = time.time() - cache_file.stat().st_mtime
            if age < self.cache_ttl_seconds:
                _log.debug("Cache hit: %s (age %.0fs)", path, age)
                cached: _Payload = json.loads(cache_file.read_text("utf-8"))
                return cached
            _log.debug("Cache expired: %s (age %.0fs)", path, age)

        self._throttle()
        _log.debug("GET %s %s", path, _loggable(params))
        started = time.monotonic()
        try:
            resp = self.session.get(
                _BASE_URL + path, params=list(params), timeout=self.timeout
            )
        except requests.RequestException as exc:
            # requests puts the full URL, key included, in its messages.
            msg = _redact(f"Request to the Census API failed: {exc}", self.api_key)
            raise RuntimeError(msg) from None
        _log.debug(
            "HTTP %s for %s in %.2fs",
            resp.status_code,
            path,
            time.monotonic() - started,
        )

        if resp.status_code == 204 or not resp.text.strip():  # ruff: ignore[magic-value-comparison] - HTTP 204 No Content
            payload: _Payload = []
        elif resp.status_code >= 400:  # ruff: ignore[magic-value-comparison] - HTTP error range
            body = resp.text.strip()[:300]
            msg = _redact(
                f"Census API error (HTTP {resp.status_code}): {body}", self.api_key
            )
            raise RuntimeError(msg)
        else:
            try:
                payload = resp.json()
            except ValueError:
                body = resp.text.strip()[:300]
                msg = _redact(
                    "Census API returned a non-JSON response (often an invalid "
                    f"API key): {body}",
                    self.api_key,
                )
                raise RuntimeError(msg) from None

        if cache_file:
            cache_file.write_text(json.dumps(payload), encoding="utf-8")
        return payload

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
        meta = self._request(f"{name}/variables.json", [])
        if not isinstance(meta, dict):
            meta = {}
        rows = [
            {
                "name": var,
                "label": info.get("label", ""),
                "type": info.get("predicateType", ""),
                "predicate_only": bool(info.get("predicateOnly", False)),
            }
            for var, info in meta.get("variables", {}).items()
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
    ) -> pd.DataFrame:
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
            start (str): First month, ``YYYY-MM``.
            end (str | None): Last month, ``YYYY-MM``; defaults to ``start``.
            predicates (Mapping[str, str] | None): Further predicates passed to
                the API as-is, for example ``{"DISTRICT": "13"}``.
            countries_only (bool): Drop regional groupings and totals
                (:func:`drop_aggregates`).

        Returns:
            pd.DataFrame: The rows, oldest first; empty when the API has none.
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

        frames = []
        spans = _time_chunks(start, end or start)
        for number, span in enumerate(spans, start=1):
            params = [
                ("get", ",".join(wanted)),
                *filters,
                ("time", span),
                *self._key_params(),
            ]
            rows = self._request(name, params)
            chunk = _rows_to_frame(rows if isinstance(rows, list) else [])
            _log.debug(
                "%s: request %d of %d (%s), %d rows",
                name,
                number,
                len(spans),
                span,
                len(chunk),
            )
            frames.append(chunk)
        frames = [f for f in frames if not f.empty]
        if not frames:
            frame = pd.DataFrame(columns=["date", *wanted])
        else:
            frame = _tidy(pd.concat(frames, ignore_index=True))
            if countries_only:
                frame = drop_aggregates(frame)
        _log.info(
            "Fetched %d rows from %s in %d request(s)", len(frame), name, len(spans)
        )
        return frame

    # ------------------------------------------------------------------ #
    # Writers
    # ------------------------------------------------------------------ #
    def to_csv(self, path: str | Path, endpoint: str, **kwargs: Any) -> Path:
        """
        Fetch data with :meth:`get_data` and write it to a CSV file.

        Args:
            path (str | Path): Destination file.
            endpoint (str): An endpoint such as ``"imports/hs"``.
            **kwargs (Any): Passed to :meth:`get_data`.

        Returns:
            Path: The path written.
        """
        out = Path(path)
        frame = self.get_data(endpoint, **kwargs)
        frame.to_csv(out, index=False)
        _log.info("Wrote %d rows to %s", len(frame), out)
        return out

    def to_excel(self, path: str | Path, endpoint: str, **kwargs: Any) -> Path:
        """
        Fetch data with :meth:`get_data` and write it to an Excel workbook.

        Args:
            path (str | Path): Destination ``.xlsx`` file.
            endpoint (str): An endpoint such as ``"imports/hs"``.
            **kwargs (Any): Passed to :meth:`get_data`.

        Returns:
            Path: The path written.
        """
        out = Path(path)
        frame = self.get_data(endpoint, **kwargs)
        frame.to_excel(out, index=False)
        _log.info("Wrote %d rows to %s", len(frame), out)
        return out

    def to_parquet(self, path: str | Path, endpoint: str, **kwargs: Any) -> Path:
        """
        Fetch data with :meth:`get_data` and write it to a Parquet file.

        Args:
            path (str | Path): Destination ``.parquet`` file.
            endpoint (str): An endpoint such as ``"imports/hs"``.
            **kwargs (Any): Passed to :meth:`get_data`.

        Returns:
            Path: The path written.
        """
        out = Path(path)
        frame = self.get_data(endpoint, **kwargs)
        frame.to_parquet(out, index=False)
        _log.info("Wrote %d rows to %s", len(frame), out)
        return out

    def to_json(self, path: str | Path, endpoint: str, **kwargs: Any) -> Path:
        """
        Fetch data with :meth:`get_data` and write it as JSON records.

        Args:
            path (str | Path): Destination ``.json`` file.
            endpoint (str): An endpoint such as ``"imports/hs"``.
            **kwargs (Any): Passed to :meth:`get_data`.

        Returns:
            Path: The path written.
        """
        out = Path(path)
        frame = self.get_data(endpoint, **kwargs)
        frame.to_json(out, orient="records", date_format="iso", indent=2)
        _log.info("Wrote %d rows to %s", len(frame), out)
        return out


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
    command: ``--log-level`` and ``--log-file``.
    """

    def __init__(self, log_level: str = "WARNING", log_file: str | None = None) -> None:
        """
        Set up CLI logging and the default client.

        Tests replace ``_ct`` with a mocked client.

        Args:
            log_level (str): Console log threshold: ``DEBUG``, ``INFO``,
                ``WARNING`` (default, quiet) or ``ERROR``. Log lines go to
                stderr, so command output on stdout stays clean.
            log_file (str | None): Append a full DEBUG log with timestamps to
                this file. A bare filename is written into ``outputs/``.
        """
        _configure_logging(log_level, self._resolve_out(log_file) if log_file else None)
        self._ct = CensusTrade()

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
    ) -> str:
        """
        Fetch rows and print them.

        Args:
            endpoint (str): An endpoint such as ``imports/hs``.
            variables (str | None): Comma-separated variables; omit for defaults.
            commodity (str | None): Classification code, e.g. ``090111``.
            level (str | None): Classification level, e.g. ``HS6``.
            country (str | None): Partner country code.
            start (str): First month, ``YYYY-MM``.
            end (str | None): Last month, ``YYYY-MM``.
            countries_only (bool): Drop regional groupings and totals.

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
            start (str): First month, ``YYYY-MM``.
            end (str | None): Last month, ``YYYY-MM``.
            countries_only (bool): Drop regional groupings and totals.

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
            start (str): First month, ``YYYY-MM``.
            end (str | None): Last month, ``YYYY-MM``.
            countries_only (bool): Drop regional groupings and totals.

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
        )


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

    try:
        fire.Fire(_Cli, name="census-trade")
    except (ValueError, RuntimeError, KeyError) as exc:
        # The traceback still goes to the log (shown with --log-level DEBUG and
        # always written to --log-file).
        _log.debug("Command failed", exc_info=True)
        print(f"Error: {exc}", file=sys.stderr)  # ruff: ignore[print] - CLI error output
        raise SystemExit(1) from exc


if __name__ == "__main__":
    main()
