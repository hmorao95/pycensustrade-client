"""
This module provides the client and helpers for the U.S. Census Bureau international trade API.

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
  * spaces network requests to at most one per second (:data:`RATE_LIMIT`),
    one budget shared by every client in the process,
  * retries transient failures (HTTP 429/5xx, connection errors, timeouts)
    with exponential backoff (``max_retries``).

:class:`AsyncCensusTrade` is the async twin over ``httpx``; it fetches the
yearly requests of a query concurrently.

The API key is a secret. It is never logged or written to disk, and it is
removed from every error message this module raises, since the Census API
carries it in the request URL.

The command-line interface lives in :mod:`census_trade.cli`; this is the only
module that makes HTTP requests.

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
    pycensustrade-client endpoints
    pycensustrade-client variables imports/hs
    pycensustrade-client to-csv coffee.csv --endpoint imports/hs --commodity 090111 --level HS6 --start 2024-01 --end 2024-12
    pycensustrade-client update-csv coffee.csv --endpoint imports/hs --commodity 090111 --start 2024-01 --end 2024-12 --tidy
"""

from __future__ import annotations  # For postponed evaluation of annotations

import asyncio  # For running the yearly requests concurrently
import os  # For the CENSUS_API_KEY fallback and the operating system
import secrets  # For the name of a workbook's temporary folder
import shutil  # For removing that folder
from pathlib import Path  # For the output file paths
from typing import (
    TYPE_CHECKING,  # For imports needed only by the type checker
    Any,  # For loosely typed payloads and keyword arguments
    ClassVar,  # For the class-level settings
    Literal,  # For the as_polars overloads
    NamedTuple,  # For the request plan
    overload,  # For the get_data return types
)
from urllib.parse import quote, quote_plus  # For a key as a URL writes it

import httpx  # For the async client and its errors
import pandas as pd  # For the result frames and the Excel writer
import requests  # For the sync session and its errors
from wrapkit.client import (  # Session, throttle, retries and key masking.
    REPLAY_KEY,  # For the placeholder key of a replayed query
    AsyncBaseClient,  # For the async client base
    BaseClient,  # For the sync client base
)
from wrapkit.http import RateLimit, RetryPolicy  # For the request limit and retry rules
from wrapkit.io import write_frame  # For the CSV, Parquet and JSON writers
from wrapkit.log import package_logger  # For the package logger

from census_trade.endpoints import _ENDPOINTS  # For the endpoint table
from census_trade.incremental import (
    _check_levels,  # For refusing rows of a series held with another level
    _check_shape,  # For refusing a stored CSV in the other shape
    _check_stored,  # For refusing a file these rows cannot update
    _check_unique_keys,  # For refusing rows that share a key
    _coerce_existing,  # For reading what is already held
    _compared_columns,  # For the columns whose change is a revision
    _holds_rows,  # For telling a stored extract from a bare header
    _number_columns,  # For the columns read back as numbers
    _row_key_columns,  # For the row key
    _select_new,  # For picking new and revised rows
    _sort_columns,  # For the order of the stored rows
)
from census_trade.parsing import (
    _as_polars,  # For the polars conversion
    _blank_missing_quantities,  # For quantities the API marks as missing
    _quantity_flags,  # For the flags that mark them
    _rows_split_by_flags,  # For rows that only an unreturned flag tells apart
    _rows_to_frame,  # For turning payloads into frames
    _tidy,  # For converting numbers and parsing dates
)
from census_trade.periods import _time_chunks  # For the yearly split of the time range
from census_trade.tidy import _to_tidy  # For the tidy reshape
from census_trade.transforms import drop_aggregates  # For dropping aggregate rows

if TYPE_CHECKING:
    import logging  # For the logger type
    from collections.abc import Mapping, Sequence  # For predicate and variable types

    import polars as pl  # For the polars return type
    from wrapkit.log import RedactFilter  # For the redaction filter type
    from wrapkit.snapshot import Snapshot  # For the snapshot's type


# A decoded response: rows (header first) for data queries, a dict for metadata.
_Payload = list[list[str]] | dict[str, Any]

# Root of the international trade timeseries. An endpoint path such as
# "imports/hs" is appended to it; its variable list lives at "<endpoint>/variables.json".
_BASE_URL = "https://api.census.gov/data/timeseries/intltrade/"

# Environment variable consulted for the API key when none is passed explicitly.
_ENV_KEY = "CENSUS_API_KEY"

# Default per-request timeout in seconds.
_TIMEOUT = 120.0

# The User-Agent of every request, unless a caller's session sets its own.
_USER_AGENT = "pycensustrade-client (+https://github.com/hmorao95/pycensustrade-client)"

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

# The most variables one query may name (the API's query limits page).
_MAX_VARIABLES = 50

# The file suffixes CensusTrade.to_excel writes (with openpyxl); pandas has no
# writer for the others, so they raise as they did before.
_EXCEL_SUFFIXES = frozenset({"xlsx", "xlsm"})
# Rows of an Excel sheet, header included.
_EXCEL_ROWS = 1_048_576

# Concurrent requests an AsyncCensusTrade makes by default.
_MAX_CONCURRENCY = 4

# The Census Bureau publishes no request rate for its data API: the query
# limits page names only the 50 variables per query and the key requirement.
# This client chooses one request per second, a hard ceiling for every client
# in the process (sync and async share the budget through the throttle key).
RATE_LIMIT = RateLimit(
    requests_per_second=1.0,
    source=(
        "no published limit; client default "
        "(https://www.census.gov/data/developers/guidance/api-user-guide.Query_Limits.html, "
        "read 2026-12-05)"
    ),
)

# Throttle key: every client of this host draws on one request budget.
_HOST = "api.census.gov"

# Retries shared by both clients. Rate limiting (429) and server-side hiccups
# (5xx gateway/availability errors) are retried; every other 4xx means the
# request itself is wrong and fails at once.
_MAX_RETRIES = 4  # retries after the first attempt, so five attempts in all


# The package logger. As a library it only emits records; nothing is printed
# until an application (or the CLI, see ``_configure_logging``) attaches a
# handler, e.g. ``logging.getLogger("census_trade").setLevel("DEBUG")``.
_log = package_logger("census_trade")


def _redact(text: str, secret: str | None) -> str:
    """
    This function removes a secret from a piece of text.

    The Census API takes the key as a URL parameter, so an error answer or a
    transport error can quote it, also as a URL writes it. Of a key pasted with
    a line break each line is removed. Every message that leaves this module
    goes through here, on top of the masking wrapkit applies.

    Args:
        text (str): The message to clean.
        secret (str | None): The value to remove, or ``None`` for no secret.

    Returns:
        str: The text with every occurrence of the secret replaced by ``***``.
    """
    for part in _key_parts(secret):
        for spelling in (part, quote(part, safe=""), quote_plus(part)):
            text = text.replace(spelling, "***")
    return text


def _key_parts(key: str | None) -> list[str]:
    """
    This function lists what to mask of a key: the whole, then the pieces white space cuts it into.

    Args:
        key (str | None): The key, or ``None`` for none.

    Returns:
        list[str]: The parts, longest first; one for a key without white space.
    """
    return sorted({key, *key.split()}, key=len, reverse=True) if key else []


def _retry_policy(max_retries: int) -> RetryPolicy:
    """
    This function returns the retry rules for a client with ``max_retries`` retries.

    HTTP 429, 500, 502, 503 and 504 and transport failures are retried with a
    jittered backoff of about 1s, 2s, 4s and 8s (at most 30s each). A numeric
    ``Retry-After`` on a 429 or 503 is waited out in full up to 120s; a longer
    one is not retried and its answer becomes the usual error.

    Args:
        max_retries (int): Retries after the first attempt; 0 disables them.

    Returns:
        RetryPolicy: The rules passed to the wrapkit retry helpers.
    """
    return RetryPolicy(max_retries=max_retries)


def _check_retries(max_retries: int) -> None:
    """
    This function refuses a negative ``max_retries``.

    Args:
        max_retries (int): Retries of a transient failure.

    Raises:
        ValueError: If ``max_retries`` is negative.
    """
    if max_retries < 0:
        msg = f"max_retries must be 0 or more, not {max_retries}"
        raise ValueError(msg)


def _no_rows(resp: requests.Response | httpx.Response) -> bool:
    """
    This function tells whether an answer means "no rows": HTTP 204 or an empty body.

    The Census API answers a query without rows with HTTP 204 and an empty
    body; any other answer with an empty body is read the same way.

    Args:
        resp (requests.Response | httpx.Response): The answer.

    Returns:
        bool: ``True`` when the answer carries no rows.
    """
    return resp.status_code == 204 or not resp.text.strip()  # ruff: ignore[magic-value-comparison] - HTTP 204 No Content


def _write_excel(frame: pd.DataFrame, path: Path) -> None:
    """
    This function writes ``frame`` to an Excel workbook, keeping formula-like text as text.

    The data comes from a third-party API, and openpyxl stores any string that
    starts with ``=`` as a live formula, so a value such as ``=HYPERLINK(...)``
    would run when the file is opened. The engine is fixed to openpyxl and
    every cell it marked as a formula, header included, is turned back into
    the text it came from. The sheet keeps pandas' default name (``Sheet1``)
    and no index, as before.

    The workbook is written in a temporary folder beside ``path`` and moved
    over it when complete, so a write that fails leaves an earlier file as it
    was. On Windows the folder takes the access rights of the one it is in, and
    so does the workbook; :mod:`tempfile` would make it private to this user.

    Args:
        frame (pd.DataFrame): The data.
        path (Path): The destination ``.xlsx`` (or ``.xlsm``) file.

    Raises:
        ValueError: If the file name does not end in ``.xlsx`` or ``.xlsm``,
            the message pandas gives when it has no Excel engine for a suffix,
            or if ``frame`` has more rows than a sheet holds.
        OSError: If the folder of ``path`` does not exist or no folder may be
            created in it.
    """
    # pandas picks an engine from the suffix and refuses others (".xls",
    # ".csv"); a fixed engine would write those as xlsx, so refuse them here.
    ext = path.suffix[1:]
    if ext not in _EXCEL_SUFFIXES:
        msg = f"No engine for filetype: '{ext}'"
        raise ValueError(msg)
    if len(frame) >= _EXCEL_ROWS:
        msg = (
            f"An Excel sheet holds {_EXCEL_ROWS - 1:,} rows below its header, not "
            f"{len(frame):,}; use to_csv or to_parquet"
        )
        raise ValueError(msg)
    if not path.parent.is_dir():
        msg = f"Cannot save file into a non-existent directory: '{path.parent}'"
        raise OSError(msg)
    folder = path.with_name(f".census_trade-{secrets.token_hex(8)}")
    folder.mkdir(mode=0o777 if os.name == "nt" else 0o700)
    try:
        whole = folder / path.name
        with pd.ExcelWriter(whole, engine="openpyxl") as writer:
            frame.to_excel(writer, index=False, sheet_name="Sheet1")
            for row in writer.sheets["Sheet1"].iter_rows():
                for cell in row:
                    if cell.data_type == "f":
                        cell.data_type = "s"
        whole.replace(path)
    finally:
        shutil.rmtree(folder, ignore_errors=True)


class _Plan(NamedTuple):
    """
    This class holds the requests one :meth:`CensusTrade.get_data` call makes.

    Attributes:
        name (str): The validated endpoint.
        wanted (list[str]): The variables the caller asked for (or the
            defaults), the columns of the result.
        flags (list[str]): The missing-value flags requested besides them,
            read and then dropped.
        spans (list[str]): The ``time`` predicate of each yearly request.
        requests (list[list[tuple[str, str]]]): Each request's parameters.
    """

    name: str
    wanted: list[str]
    flags: list[str]
    spans: list[str]
    requests: list[list[tuple[str, str]]]


class _CensusBase:
    """
    This class holds what the sync and async clients share: settings, hooks, queries and results.

    The class attributes are the settings wrapkit's
    :class:`~wrapkit.client.BaseClient` and
    :class:`~wrapkit.client.AsyncBaseClient` read: the base URL, the timeout,
    :data:`RATE_LIMIT` shared under the ``api.census.gov`` throttle key, the
    retries, and the ``key`` query parameter (masked in logs and errors).
    Each client sends ``_USER_AGENT`` unless a caller's session (or
    ``httpx`` client) sets a User-Agent of its own. The hooks
    keep the Census API's behaviour: the key is read from ``CENSUS_API_KEY``
    as before (``_resolve_key``), ``repr`` says only whether a key is set
    (``_repr_fields``), HTTP 204 or an empty body means "no rows" and other
    errors raise :class:`RuntimeError` with the key removed (``_check`` and
    ``_decode_json``). The rest is free of I/O: endpoint validation, the
    ``get`` list and predicates of a query, and turning the decoded payloads
    into a DataFrame. :class:`CensusTrade` and :class:`AsyncCensusTrade` add
    the transport.
    """

    distribution: ClassVar[str] = "pycensustrade-client"
    project_url: ClassVar[str] = "https://github.com/hmorao95/pycensustrade-client"
    default_base_url: ClassVar[str] = _BASE_URL
    default_timeout: ClassVar[float] = _TIMEOUT
    rate_limit: ClassVar[RateLimit | None] = RATE_LIMIT
    throttle_key: ClassVar[str | None] = _HOST
    retry_policy: ClassVar[RetryPolicy] = _retry_policy(_MAX_RETRIES)
    logger: ClassVar[logging.Logger] = _log
    error_class: ClassVar[type[Exception]] = RuntimeError
    key_env: ClassVar[str | tuple[str, ...]] = _ENV_KEY
    # The key travels as the ``key`` query parameter: masked in every log
    # record (urllib3 and httpx log full URLs) and in transport errors.
    key_params: ClassVar[tuple[str, ...]] = ("key",)
    # Answers are read with the encoding requests or httpx choose, as before.
    response_encoding: ClassVar[str | None] = None
    # A caller's session that sets its own User-Agent keeps it, as before.
    force_user_agent: ClassVar[bool] = False

    # Set by wrapkit's base classes.
    _api_key: str | None
    _snapshot: Snapshot | None
    _redact: ClassVar[RedactFilter]

    @property
    def api_key(self) -> str | None:
        """
        This method returns the Census API key, or ``None`` when there is none.

        Assigning a key registers it with the redaction filter, so a key set
        after construction is masked too.

        Returns:
            str | None: The key.
        """
        return self._api_key

    @api_key.setter
    def api_key(self, value: str | None) -> None:
        """
        This method sets the key and registers it with the redaction filter.

        Args:
            value (str | None): The new key, or ``None`` for none.
        """
        self._api_key = value
        self._mask_key(value)

    def _mask_key(self, key: str | None) -> None:
        """
        This method registers a key, and each line of one with a line break, with the redaction filter.

        Args:
            key (str | None): The key, or ``None`` for none.
        """
        for part in _key_parts(key):
            self._redact.register(part)

    def _resolve_key(self, api_key: str | None) -> str | None:
        """
        This method returns the key to use: the one given, else ``CENSUS_API_KEY``.

        Unlike wrapkit's default, an empty ``api_key`` also falls back to the
        environment, and the key is used as given (not stripped), as before.

        Args:
            api_key (str | None): The ``api_key`` argument.

        Returns:
            str | None: The key, or ``None`` (or ``""``) for none.
        """
        key = api_key or os.environ.get(_ENV_KEY)
        self._mask_key(key)
        return key

    def _repr_fields(self) -> dict[str, object]:
        """
        This method returns what ``repr`` shows: only whether a key is configured.

        Returns:
            dict[str, object]: ``api_key``, ``"set"`` or ``"missing"``.
        """
        return {"api_key": "set" if self._api_key else "missing"}

    def _check(self, resp: requests.Response | httpx.Response, label: str) -> None:
        """
        This method raises :class:`RuntimeError` for an error answer, with the key removed.

        Errors come back as plain text with a 4xx status. HTTP 204 and an
        empty body pass whatever the status: they mean "no rows". With a
        status of 300 or more a warning says so, as it can be an outage.

        Args:
            resp (requests.Response | httpx.Response): The answer.
            label (str): The request's path.

        Raises:
            RuntimeError: On an error status with a body.
        """
        status = resp.status_code
        if _no_rows(resp):
            if status >= 300:  # ruff: ignore[magic-value-comparison] - neither an answer nor "no rows" (204)
                _log.warning(
                    "%s: HTTP %d without a body is read as no rows; it can also be "
                    "an outage or a refused key, so check a period that has some",
                    label,
                    status,
                )
            return
        if status >= 400:  # ruff: ignore[magic-value-comparison] - HTTP error range
            # Masked before it is cut, as a part of the key would not be found.
            body = _redact(resp.text.strip(), self._api_key)[:300]
            msg = f"Census API error (HTTP {status}): {body}"
            raise RuntimeError(msg)

    def _decode_json(
        self, resp: requests.Response | httpx.Response, label: str
    ) -> _Payload:
        """
        This method decodes an answer that passed :meth:`_check` into a payload.

        Args:
            resp (requests.Response | httpx.Response): The answer.
            label (str): The request's path (unused).

        Returns:
            _Payload: The rows (an empty list for HTTP 204 or an empty body),
            or a metadata dict.

        Raises:
            RuntimeError: If the body is not JSON (often an HTML page for an
                invalid key), with the key removed.
        """
        del label
        if _no_rows(resp):
            return []
        try:
            payload: _Payload = resp.json()
        except ValueError:
            # Raised below, outside this block: the parser's error keeps the
            # whole answer, which can quote the key, and would stay attached.
            pass
        else:
            return payload
        body = _redact(resp.text.strip(), self._api_key)[:300]
        msg = f"Census API returned a non-JSON response (often an invalid API key): {body}"
        raise RuntimeError(msg)

    def _failure(self, exc: Exception) -> RuntimeError:
        """
        This method turns a transport error into the module's error, with the key removed.

        Args:
            exc (Exception): The ``requests`` or ``httpx`` error (wrapkit has
                already masked the ``key`` parameter in its message).

        Returns:
            RuntimeError: The error to raise (``from None``).
        """
        return RuntimeError(
            _redact(f"Request to the Census API failed: {exc}", self._api_key)
        )

    def _key_params(self) -> list[tuple[str, str]]:
        """
        This method returns the ``key`` parameter, checking that a key is configured.

        A client that replays a wrapkit snapshot sends nothing, so it needs no
        key: without one it gets wrapkit's placeholder, which the snapshot
        leaves out of a request's name like any key.

        Returns:
            list[tuple[str, str]]: A one-element list with the ``key`` pair.

        Raises:
            ValueError: If no API key was configured and the query would be
                sent to the API.
        """
        if not self.api_key:
            if self._snapshot is not None and self._snapshot.replaying:
                return [("key", REPLAY_KEY)]
            msg = (
                "No Census API key configured. Pass api_key=... or set the "
                f"{_ENV_KEY} environment variable. Register for a free key at "
                "https://api.census.gov/data/key_signup.html."
            )
            raise ValueError(msg)
        return [("key", self.api_key)]

    @staticmethod
    def _check_endpoint(endpoint: str) -> str:
        """
        This method normalises and validates an endpoint name.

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
        This method lists the supported endpoints.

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
        This method turns an endpoint's ``variables.json`` into a table.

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
        This method returns the default ``get`` list for an endpoint.

        Args:
            name (str): A validated endpoint name.

        Returns:
            list[str]: Partner, value, charge and weight variables, the
            quantity fields on the HS endpoints, and the endpoint's commodity
            code (``I_COMMODITY``, ``NAICS``...). The API returns a predicate
            only when it is one, so without the code a query that does not
            name a commodity would leave the rows of different commodities
            indistinguishable.
        """
        imports = name.startswith("imports/")
        base = list(_DEFAULT_IMPORT_VARIABLES if imports else _DEFAULT_EXPORT_VARIABLES)
        if name.endswith("/hs"):
            base += list(_HS_IMPORT_EXTRA if imports else _HS_EXPORT_EXTRA)
        return [*base, _ENDPOINTS[name][0]]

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
        This method turns :meth:`CensusTrade.get_data`'s arguments into the yearly requests.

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
            _Plan: The endpoint, the requested variables, the flags of their
            quantities, the time spans and each span's parameters.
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
        flags = self._extra_flags(name, wanted, [k for k, _ in filters])
        get = ",".join([*wanted, *flags])
        requests_ = [
            [("get", get), *filters, ("time", span), *self._key_params()]
            for span in spans
        ]
        return _Plan(name, wanted, flags, spans, requests_)

    @staticmethod
    def _extra_flags(
        name: str, wanted: Sequence[str], predicates: Sequence[str]
    ) -> list[str]:
        """
        This method lists the missing-value flags to request with a query's quantities.

        The API sends ``0`` for a quantity it does not have, and only the
        quantity's flag tells that from a true zero.

        Args:
            name (str): The validated endpoint.
            wanted (Sequence[str]): The requested variables.
            predicates (Sequence[str]): The names of the filters, which the
                API returns as well.

        Returns:
            list[str]: The flags that the query does not name itself, as many
            as the API's limit of variables leaves room for.
        """
        named = {*wanted, *predicates}
        flags = [f for f in _quantity_flags(wanted) if f not in named]
        room = max(0, _MAX_VARIABLES - len(wanted))
        if flags[room:]:
            _log.warning(
                "%s: a query takes %d variables, so %s cannot be checked for "
                "missing values: a 0 in it may stand for one; request fewer variables",
                name,
                _MAX_VARIABLES,
                ", ".join(f.removesuffix("_FLAG") for f in flags[room:]),
            )
        return flags[:room]

    @staticmethod
    def _assemble(
        plan: _Plan,
        payloads: Sequence[_Payload],
        *,
        countries_only: bool,
        tidy: bool,
    ) -> pd.DataFrame:
        """
        This method stacks the yearly payloads into the result DataFrame.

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
            # The API returns every predicate (``time`` included) as a column
            # too, so a frame without rows gets the columns of one with rows.
            predicates = [k for k, _ in plan.requests[0] if k not in {"get", "key"}]
            columns = dict.fromkeys(["date", *plan.wanted, *predicates])
            frame = pd.DataFrame(columns=list(columns))
        else:
            stacked = pd.concat(frames, ignore_index=True)
            split = _rows_split_by_flags(stacked, plan.flags)
            if split:
                _log.warning(
                    "%s: %d rows have the codes and month of another row and differ "
                    "from it in the missing-value flag, which is not returned. They "
                    "may be parts of one row: name the code that tells them apart, "
                    "or the flag, in variables before you add them up",
                    plan.name,
                    split,
                )
            frame = _tidy(_blank_missing_quantities(stacked, plan.flags))
            if countries_only:
                frame = drop_aggregates(frame)
        _log.info(
            "Fetched %d rows from %s in %d request(s)",
            len(frame),
            plan.name,
            len(plan.spans),
        )
        return _to_tidy(frame, plan.name) if tidy else frame


class CensusTrade(_CensusBase, BaseClient):
    """
    This class is the client for the U.S. Census Bureau international trade timeseries API.

    One instance authenticates, lists endpoints and their variables, and pulls
    monthly trade rows into tidy DataFrames. The session, the User-Agent, the
    timeout, the throttle, the retries and the masking of the key come from
    wrapkit's :class:`~wrapkit.client.BaseClient`; use the client as a
    context manager, or call :meth:`close`, to close a session it created.
    The async twin is :class:`AsyncCensusTrade`, also reachable as
    ``CensusTrade.AsyncAPI``.

    Args:
        api_key (str | None): Census API key. When omitted the
            ``CENSUS_API_KEY`` environment variable is used; if neither is set,
            data queries raise :class:`ValueError`. Register for a free key at
            https://api.census.gov/data/key_signup.html.
        timeout (float): Per-request timeout in seconds.
        requests_per_second (float | None): Network requests per second. The Census Bureau publishes no
            limit; this client allows at most one request per second
            (:data:`RATE_LIMIT`), shared by every client in the process.
            ``None`` means that rate; a slower rate is allowed, a faster one
            raises :class:`~wrapkit.http.RateLimitError`.
        session (requests.Session | None): Optional pre-configured session; it
            is never closed by the client, and a User-Agent it sets is kept
            (one that sets none, keeping requests' own, sends the package
            User-Agent). When omitted the client makes (and closes) its own.
        max_retries (int): How often a transient failure (HTTP 429, 500, 502,
            503, 504, a connection error or a timeout) is retried, with
            exponential backoff (about 1s, 2s, 4s, 8s, jittered, capped at 30s;
            a numeric ``Retry-After`` on 429/503 is waited out in full up to
            120s, and a longer one is not retried). Other 4xx answers are
            never retried. The retries are done by this client, so they also
            apply to a supplied ``session``; pass 0 if that session already
            retries on its own.
    """

    # The async client, set below once AsyncCensusTrade is defined.
    AsyncAPI: ClassVar[type[AsyncCensusTrade]]

    def __init__(
        self,
        api_key: str | None = None,
        timeout: float = _TIMEOUT,
        requests_per_second: float | None = None,
        session: requests.Session | None = None,
        max_retries: int = _MAX_RETRIES,
    ) -> None:
        """
        This method initialises the client; no network access happens here.

        Args:
            api_key (str | None): API key, or ``None`` to read ``CENSUS_API_KEY``.
            timeout (float): Per-request timeout in seconds.
            requests_per_second (float | None): Network requests per second,
                at most :data:`RATE_LIMIT`; ``None`` for that limit.
            session (requests.Session | None): Optional HTTP session.
            max_retries (int): Retries of a transient failure; 0 disables them.

        Raises:
            ValueError: If ``max_retries`` is negative, or (as
                :class:`~wrapkit.http.RateLimitError`, from the throttle) if
                ``requests_per_second`` is faster than :data:`RATE_LIMIT`.
        """  # ruff: ignore[extraneous-docstring-exception] - raised by _check_retries and wrapkit's throttle
        _check_retries(max_retries)
        super().__init__(
            api_key=api_key,
            timeout=timeout,
            requests_per_second=requests_per_second,
            session=session,
            max_retries=max_retries,
        )
        self.user_agent = _USER_AGENT
        self.max_retries = max_retries
        self.requests_per_second = requests_per_second

    # ------------------------------------------------------------------ #
    # HTTP
    # ------------------------------------------------------------------ #
    def _request(self, path: str, params: Sequence[tuple[str, str]]) -> _Payload:
        """
        This method performs one GET against the API and returns the decoded JSON payload.

        The request goes through wrapkit's ``_send``: every attempt waits on
        the throttle, and HTTP 429/500/502/503/504 and connection errors or
        timeouts are retried up to ``max_retries`` times (see
        :func:`_retry_policy` for the waits), each retry logged at WARNING
        with the path only. Every call goes to the API; nothing is stored on
        disk. The Census API answers "no rows" with HTTP 204 and an empty
        body, which is returned as an empty list. Errors come back as plain
        text with a 4xx status, or as an HTML page for a bad key; both are
        raised as :class:`RuntimeError` with the API key removed (by
        ``_check`` and ``_decode_json``).

        Args:
            path (str): Path below the base URL (an endpoint, or its
                ``variables.json``).
            params (Sequence[tuple[str, str]]): Query parameters as (name, value)
                pairs, including ``key`` for data queries.

        Returns:
            _Payload: The decoded payload (a list of rows, or a metadata dict).

        Raises:
            RuntimeError: On a network failure that is not retried, or
                persists, with the key removed.
        """  # ruff: ignore[extraneous-docstring-exception] - raised as self._failure(exc)
        try:
            resp = self._send("GET", path, params=list(params))
        except requests.RequestException as exc:
            raise self._failure(exc) from None
        return self._decode_json(resp, path)

    # ------------------------------------------------------------------ #
    # Metadata
    # ------------------------------------------------------------------ #
    def variables(self, endpoint: str) -> pd.DataFrame:
        """
        This method lists an endpoint's variables (public metadata; no key needed).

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
        This method does the work of :meth:`get_data`, always returning pandas.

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
        This method fetches monthly trade rows into a tidy DataFrame.

        The month range is requested one calendar year at a time; the results
        are stacked, numeric fields are converted and a ``date`` column is added.

        Args:
            endpoint (str): An endpoint such as ``"imports/hs"``.
            variables (str | Sequence[str] | None): Variables to request (a list
                or a comma-separated string); ``None`` uses a default set of
                partner, value, charge and weight fields and the endpoint's
                commodity code.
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
        This method fetches data with :meth:`get_data` and writes it to a CSV file.

        Args:
            path (str | Path): Destination file.
            endpoint (str): An endpoint such as ``"imports/hs"``.
            **kwargs (Any): Passed to :meth:`get_data` (``tidy`` included).

        Returns:
            Path: The path written.
        """
        frame = self._get_frame(endpoint, **kwargs)
        out = write_frame(frame, path, "csv")
        _log.info("Wrote %d rows to %s", len(frame), out)
        return out

    def to_excel(self, path: str | Path, endpoint: str, **kwargs: Any) -> Path:
        """
        This method fetches data with :meth:`get_data` and writes it to an Excel workbook.

        Args:
            path (str | Path): Destination ``.xlsx`` file.
            endpoint (str): An endpoint such as ``"imports/hs"``.
            **kwargs (Any): Passed to :meth:`get_data` (``tidy`` included).

        Returns:
            Path: The path written.
        """
        out = Path(path)
        frame = self._get_frame(endpoint, **kwargs)
        _write_excel(frame, out)
        _log.info("Wrote %d rows to %s", len(frame), out)
        return out

    def to_parquet(self, path: str | Path, endpoint: str, **kwargs: Any) -> Path:
        """
        This method fetches data with :meth:`get_data` and writes it to a Parquet file.

        Args:
            path (str | Path): Destination ``.parquet`` file.
            endpoint (str): An endpoint such as ``"imports/hs"``.
            **kwargs (Any): Passed to :meth:`get_data` (``tidy`` included).

        Returns:
            Path: The path written.
        """
        frame = self._get_frame(endpoint, **kwargs)
        out = write_frame(frame, path, "parquet")
        _log.info("Wrote %d rows to %s", len(frame), out)
        return out

    def to_json(self, path: str | Path, endpoint: str, **kwargs: Any) -> Path:
        """
        This method fetches data with :meth:`get_data` and writes it as JSON records.

        Args:
            path (str | Path): Destination ``.json`` file.
            endpoint (str): An endpoint such as ``"imports/hs"``.
            **kwargs (Any): Passed to :meth:`get_data` (``tidy`` included).

        Returns:
            Path: The path written.
        """
        frame = self._get_frame(endpoint, **kwargs)
        out = write_frame(frame, path, "json")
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
        This method fetches only the rows missing from what is already held.

        The file-free building block of :meth:`update_csv`: it fetches the
        query and returns the rows whose key (``time`` and the code columns;
        in the tidy shape the dimension codes, ``variable`` and ``date``) is
        not in ``existing``, plus, with ``include_revisions``, rows whose
        values, units or ``*_FLAG`` variables changed. ``LAST_UPDATE`` and the
        flags are not part of the key. Each fetched row must have its own key, or a
        :class:`ValueError` is raised (a custom ``variables`` list without the
        commodity code, on a query that does not name one, can break this).
        Tidy rows held with a level and asked without one, or the reverse,
        raise :class:`ValueError` too. In the default shape every fetched row
        counts as new when the held ones lack one of the key columns.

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
        _check_unique_keys(fresh)
        held = _coerce_existing(existing, fresh)
        name = "existing" if isinstance(existing, pd.DataFrame) else str(existing)
        _check_levels(held, fresh, name)
        new = _select_new(fresh, held, include_revisions=include_revisions)
        _log.info(
            "%s: %d new/revised rows versus the existing extract", endpoint, len(new)
        )
        return new

    def update_csv(
        self, path: str | Path, endpoint: str, **kwargs: Any
    ) -> pd.DataFrame:
        """
        This method creates or updates a CSV with new and revised rows.

        The first run (no file yet, or one that holds a header only) writes
        the whole extract. Later runs fetch
        the query again and upsert on the row key (see
        :meth:`new_observations`): revised values overwrite the stored ones,
        new rows are added and rows the fresh pull does not cover are kept. If
        nothing changed, or the API has no rows for the period asked for, the
        file is left untouched. Works in the default and
        the ``tidy=True`` shape (use the same one on every run: a CSV in the
        other shape raises :class:`ValueError`). A query whose rows do not
        each have their own key (see :meth:`new_observations`) raises too, as
        does a stored file with several rows for one key (earlier versions
        wrote these for queries with ``LAST_UPDATE`` or a ``*_FLAG``
        variable; delete it and run again over the whole period), and
        a stored file with other columns than the rows fetched (another
        ``variables`` list) raises
        ``wrapkit.incremental.SchemaChangeError``. The file is written through
        wrapkit's ``update_frame``, so the same extract has the same bytes on
        every run.

        Args:
            path (str | Path): The CSV.
            endpoint (str): An endpoint such as ``"imports/hs"``.
            **kwargs (Any): Passed to :meth:`get_data`.

        Returns:
            pd.DataFrame: The rows added or revised (everything on the first
            run); empty when the file was already up to date.
        """
        from wrapkit.incremental import update_frame  # For the shared update

        target = Path(path)
        fresh = self._get_frame(endpoint, **kwargs)
        _check_unique_keys(fresh)
        target.parent.mkdir(parents=True, exist_ok=True)
        _check_shape(target, fresh)
        _check_stored(target, fresh)
        if not _holds_rows(target):
            # A run that found no rows left a header, or nothing: this is
            # still the first run, and that header must not fix the columns.
            target.unlink(missing_ok=True)
        elif fresh.empty:
            _log.info("%s is already up to date", target)
            return fresh
        result = update_frame(
            target,
            fresh,
            _row_key_columns(fresh),
            _sort_columns(fresh),
            value_cols=_compared_columns(fresh),
            number_cols=_number_columns(fresh),
            date_cols=["date"] if "date" in fresh.columns else [],
        )
        if result.created:
            _log.info("Created %s with %d rows", target, result.rows)
        elif not result.written:
            _log.info("%s is already up to date", target)
        else:
            _log.info(
                "Upserted %d new/revised rows into %s (%d rows total)",
                len(result.changes),
                target,
                result.rows,
            )
        return result.changes


class AsyncCensusTrade(_CensusBase, AsyncBaseClient):
    """
    This class is the async counterpart of :class:`CensusTrade`, backed by ``httpx.AsyncClient``.

    Mirrors the read surface of :class:`CensusTrade`: :meth:`endpoints`,
    :meth:`variables` and :meth:`get_data`, with the same arguments (``tidy``
    and ``as_polars`` included) and the same rows. The yearly requests of one
    query run concurrently, at most ``max_concurrency`` at a time, while the
    throttle still spaces network requests (one budget with the sync
    client). The User-Agent, the error handling and the log lines are shared
    with the sync client; the transport comes from wrapkit's
    :class:`~wrapkit.client.AsyncBaseClient`.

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
        timeout (float): Per-request timeout in seconds.
        requests_per_second (float | None): As for :class:`CensusTrade`: at
            most :data:`RATE_LIMIT`, ``None`` for that limit.
        client (httpx.AsyncClient | None): HTTP client to reuse; it is never
            closed by this object, and a User-Agent it sets is kept. By
            default one is created with the object and closed by
            :meth:`aclose`.
        max_concurrency (int): Most requests in flight at once.
        max_retries (int): Retries of a transient failure, as for
            :class:`CensusTrade` (waits use ``asyncio.sleep``); 0 disables them.
    """

    def __init__(
        self,
        api_key: str | None = None,
        timeout: float = _TIMEOUT,
        requests_per_second: float | None = None,
        client: httpx.AsyncClient | None = None,
        max_concurrency: int = _MAX_CONCURRENCY,
        max_retries: int = _MAX_RETRIES,
    ) -> None:
        """
        This method initialises the async client; no network access happens here.

        Args:
            api_key (str | None): API key, or ``None`` to read ``CENSUS_API_KEY``.
            timeout (float): Per-request timeout in seconds.
            requests_per_second (float | None): Network requests per second,
                at most :data:`RATE_LIMIT`; ``None`` for that limit.
            client (httpx.AsyncClient | None): Optional HTTP client.
            max_concurrency (int): Most requests in flight at once.
            max_retries (int): Retries of a transient failure; 0 disables them.

        Raises:
            ValueError: If ``max_retries`` is negative or ``max_concurrency``
                is below 1 (a ``requests_per_second`` faster than
                :data:`RATE_LIMIT` raises :class:`~wrapkit.http.RateLimitError`,
                a ``ValueError``).
        """
        _check_retries(max_retries)
        if max_concurrency < 1:
            msg = f"max_concurrency must be at least 1, not {max_concurrency}"
            raise ValueError(msg)
        super().__init__(
            api_key=api_key,
            timeout=timeout,
            requests_per_second=requests_per_second,
            session=client,
            max_retries=max_retries,
        )
        self.user_agent = _USER_AGENT
        self.max_retries = max_retries
        self.requests_per_second = requests_per_second
        self.max_concurrency = max_concurrency

    # ------------------------------------------------------------------ #
    # HTTP
    # ------------------------------------------------------------------ #
    async def _request(self, path: str, params: Sequence[tuple[str, str]]) -> _Payload:
        """
        This method performs one async GET and returns the decoded JSON payload.

        The async twin of :meth:`CensusTrade._request`: the same throttle,
        retries (waiting with ``asyncio.sleep``), HTTP 204 handling and
        errors, with the key removed from every message.

        Args:
            path (str): Path below the base URL.
            params (Sequence[tuple[str, str]]): Query parameters, including
                ``key`` for data queries.

        Returns:
            _Payload: The decoded payload (a list of rows, or a metadata dict).

        Raises:
            RuntimeError: On a network failure that is not retried, or
                persists, with the key removed.
        """  # ruff: ignore[extraneous-docstring-exception] - raised as self._failure(exc)
        try:
            resp = await self._send("GET", path, params=list(params))
        except httpx.HTTPError as exc:
            raise self._failure(exc) from None
        return self._decode_json(resp, path)

    # ------------------------------------------------------------------ #
    # Metadata
    # ------------------------------------------------------------------ #
    async def variables(self, endpoint: str) -> pd.DataFrame:
        """
        This method lists an endpoint's variables (async :meth:`CensusTrade.variables`).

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
        This method does the work of :meth:`get_data`, always returning pandas.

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
            This function fetches one yearly request once a slot is free.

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
        This method fetches monthly trade rows (async :meth:`CensusTrade.get_data`).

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
