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
    census-trade endpoints
    census-trade variables imports/hs
    census-trade to-csv coffee.csv --endpoint imports/hs --commodity 090111 --level HS6 --start 2024-01 --end 2024-12
    census-trade update-csv coffee.csv --endpoint imports/hs --commodity 090111 --start 2024-01 --end 2024-12 --tidy
"""

from __future__ import annotations

import asyncio  # Runs the async client's yearly requests concurrently.
import os  # Reads the CENSUS_API_KEY environment variable as a key fallback.
from pathlib import Path  # Cross-platform filesystem paths for the outputs.
from typing import TYPE_CHECKING, Any, ClassVar, Literal, NamedTuple, overload

import httpx  # Async HTTP client backing :class:`AsyncCensusTrade`.
import pandas as pd  # The core tabular data type used throughout the module.
import requests  # HTTP client for calling the Census API.
from wrapkit.http import (  # Shared request limit, throttles and retries.
    AsyncThrottle,
    RateLimit,
    RetryPolicy,
    Throttle,
    aget_with_retries,
    get_with_retries,
)
from wrapkit.io import write_frame  # Shared CSV/Parquet/JSON writer.
from wrapkit.log import (  # Shared logging and key redaction.
    RedactFilter,
    loggable,
    package_logger,
)

from census_trade.endpoints import _ENDPOINTS
from census_trade.incremental import (
    _check_unique_keys,
    _coerce_existing,
    _read_existing,
    _select_new,
    _upsert,
)
from census_trade.parsing import _as_polars, _rows_to_frame, _tidy
from census_trade.periods import _time_chunks
from census_trade.tidy import _to_tidy
from census_trade.transforms import drop_aggregates

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    import polars as pl


# A decoded response: rows (header first) for data queries, a dict for metadata.
_Payload = list[list[str]] | dict[str, Any]

# Root of the international trade timeseries. An endpoint path such as
# "imports/hs" is appended to it; its variable list lives at "<endpoint>/variables.json".
_BASE_URL = "https://api.census.gov/data/timeseries/intltrade/"

# Environment variable consulted for the API key when none is passed explicitly.
_ENV_KEY = "CENSUS_API_KEY"

# Sent with every request from a session this package creates.
_USER_AGENT = "census-trade-client (+https://github.com/hmorao95/census-trade-client)"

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

# The file suffixes CensusTrade.to_excel writes (with openpyxl); pandas has no
# writer for the others, so they raise as they did before.
_EXCEL_SUFFIXES = frozenset({"xlsx", "xlsm"})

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

# The Census API carries the key in the URL, and both HTTP clients log full URLs
# (urllib3 at DEBUG, also when it retries; httpx at INFO). One filter for the
# process masks any ``key=<value>`` query parameter (at a word boundary, so not
# inside ``api_key``) and every key a client uses (see ``_register_secret``) on
# those loggers and on the package logger. Records are never dropped.
_REDACT_FILTER = RedactFilter(["key"]).install("census_trade")


def _register_secret(api_key: str | None) -> None:
    """
    Register an API key with the redaction filter.

    Args:
        api_key (str | None): The key to scrub from logs; ``None`` or a key
            shorter than eight characters is ignored (the URL pattern still
            masks it).
    """
    _REDACT_FILTER.register(api_key)


def _loggable(params: Sequence[tuple[str, str]]) -> str:
    """
    Render request parameters for a log line, without the API key.

    Args:
        params (Sequence[tuple[str, str]]): Request parameters as (name, value)
            pairs, possibly including ``key``.

    Returns:
        str: ``name=value`` pairs joined by ``&``, with ``key`` left out.
    """
    return loggable(params, ["key"])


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


def _retry_policy(max_retries: int) -> RetryPolicy:
    """
    Return the retry rules for a client with ``max_retries`` retries.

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


def _write_excel(frame: pd.DataFrame, path: Path) -> None:
    """
    Write ``frame`` to an Excel workbook, keeping formula-like text as text.

    The data comes from a third-party API, and openpyxl stores any string that
    starts with ``=`` as a live formula, so a value such as ``=HYPERLINK(...)``
    would run when the file is opened. The engine is fixed to openpyxl and
    every cell it marked as a formula, header included, is turned back into
    the text it came from. The sheet keeps pandas' default name (``Sheet1``)
    and no index, as before.

    Args:
        frame (pd.DataFrame): The data.
        path (Path): The destination ``.xlsx`` (or ``.xlsm``) file.

    Raises:
        ValueError: If the file name does not end in ``.xlsx`` or ``.xlsm``,
            the message pandas gives when it has no Excel engine for a suffix.
    """
    # pandas picks an engine from the suffix and refuses others (".xls",
    # ".csv"); a fixed engine would write those as xlsx, so refuse them here.
    ext = path.suffix[1:]
    if ext not in _EXCEL_SUFFIXES:
        msg = f"No engine for filetype: '{ext}'"
        raise ValueError(msg)
    with pd.ExcelWriter(path, engine="openpyxl") as writer:
        frame.to_excel(writer, index=False)
        for sheet in writer.sheets.values():
            for row in sheet.iter_rows():
                for cell in row:
                    if cell.data_type == "f":
                        cell.data_type = "s"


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

    Everything here is free of I/O: the key, the timeout and retry settings,
    endpoint validation, the ``get`` list and predicates of a query,
    and turning the decoded payloads into a DataFrame. :class:`CensusTrade` and
    :class:`AsyncCensusTrade` add the transport.

    Args:
        api_key (str | None): Census API key, or ``None`` to read
            ``CENSUS_API_KEY``.
        timeout (float): Per-request timeout in seconds.
        requests_per_second (float | None): Network requests per second, at
            most :data:`RATE_LIMIT` (one per second); ``None`` means that
            limit. Faster raises :class:`~wrapkit.http.RateLimitError`.
        max_retries (int): Retries of a transient failure; 0 disables them.
    """

    def __init__(
        self,
        api_key: str | None = None,
        timeout: float = 120.0,
        requests_per_second: float | None = None,
        max_retries: int = _MAX_RETRIES,
    ) -> None:
        """
        Set up the shared settings; see the class docstring for the arguments.

        Args:
            api_key (str | None): API key, or ``None`` to read ``CENSUS_API_KEY``.
            timeout (float): Per-request timeout in seconds.
            requests_per_second (float | None): Network requests per second,
                at most :data:`RATE_LIMIT`; ``None`` for that limit.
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
        self.timeout = timeout
        self.requests_per_second = requests_per_second
        self._retry = _retry_policy(max_retries)

    def __repr__(self) -> str:
        """
        Describe the client without revealing the API key.

        Returns:
            str: A short representation saying whether a key is configured.
        """
        key = "set" if self.api_key else "missing"
        return f"{type(self).__name__}(api_key={key})"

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
    monthly trade rows into tidy DataFrames. Network access, throttling and
    retries are handled internally. The async twin is
    :class:`AsyncCensusTrade`, also reachable as ``CensusTrade.AsyncAPI``.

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
        session (requests.Session | None): Optional pre-configured session, used
            as passed. When omitted a new one with the package User-Agent is made.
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
        timeout: float = 120.0,
        requests_per_second: float | None = None,
        session: requests.Session | None = None,
        max_retries: int = _MAX_RETRIES,
    ) -> None:
        """
        Initialise the client; no network access happens here.

        Args:
            api_key (str | None): API key, or ``None`` to read ``CENSUS_API_KEY``.
            timeout (float): Per-request timeout in seconds.
            requests_per_second (float | None): Network requests per second,
                at most :data:`RATE_LIMIT`; ``None`` for that limit.
            session (requests.Session | None): Optional HTTP session, used as-is.
            max_retries (int): Retries of a transient failure; 0 disables them.
                A ``requests_per_second`` faster than :data:`RATE_LIMIT` raises
                :class:`~wrapkit.http.RateLimitError` (from the throttle).
        """
        super().__init__(
            api_key,
            timeout,
            requests_per_second,
            max_retries,
        )
        if session is None:
            session = requests.Session()
            session.headers["User-Agent"] = _USER_AGENT
        self.session = session
        # Gates every attempt; shares its budget with every client of the host.
        self._throttle = Throttle(
            requests_per_second, _log, limit=RATE_LIMIT, key=_HOST
        )

    # ------------------------------------------------------------------ #
    # HTTP
    # ------------------------------------------------------------------ #
    def _get(self, path: str, params: Sequence[tuple[str, str]]) -> requests.Response:
        """
        GET a path, retrying transient failures, and return the last response.

        Every attempt waits on the throttle. HTTP 429/500/502/503/504 and
        connection errors or timeouts are retried up to ``max_retries`` times
        by :func:`wrapkit.http.get_with_retries` (see :func:`_retry_policy` for
        the waits), each retry logged at WARNING with the path only. Once the
        retries are used up the last response is returned (and turned into the
        usual error by ``_decode``) or the last transport error raised.

        Args:
            path (str): Path below the base URL.
            params (Sequence[tuple[str, str]]): Query parameters, key included.

        Returns:
            requests.Response: The final response, whatever its status.

        Raises:
            RuntimeError: On a network failure that is not retried, or persists.
        """
        _log.debug("GET %s %s", path, _loggable(params))
        try:
            return get_with_retries(
                self.session,
                _BASE_URL + path,
                policy=self._retry,
                throttle=self._throttle,
                logger=_log,
                label=path,
                params=list(params),
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            # requests puts the full URL, key included, in its messages.
            msg = _redact(f"Request to the Census API failed: {exc}", self.api_key)
            raise RuntimeError(msg) from None

    def _request(self, path: str, params: Sequence[tuple[str, str]]) -> _Payload:
        """
        Perform one GET against the API and return the decoded JSON payload.

        Every call goes to the API (see :meth:`_get` for the retries); nothing
        is stored on disk. The Census API answers "no rows" with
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
        resp = self._get(path, params)
        return _decode(resp.status_code, resp.text, resp.json, self.api_key)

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
        Fetch data with :meth:`get_data` and write it to a CSV file.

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
        _write_excel(frame, out)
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
        frame = self._get_frame(endpoint, **kwargs)
        out = write_frame(frame, path, "parquet")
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
        Fetch only the rows missing from what is already held.

        The file-free building block of :meth:`update_csv`: it fetches the
        query and returns the rows whose key (``time`` and the code columns;
        in the tidy shape the dimension codes, ``variable`` and ``date``) is
        not in ``existing``, plus, with ``include_revisions``, rows whose
        values changed. Each fetched row must have its own key, or a
        :class:`ValueError` is raised (a custom ``variables`` list without the
        commodity code, on a query that does not name one, can break this).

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
        the ``tidy=True`` shape (use the same one on every run: a CSV in the
        other shape raises :class:`ValueError`). A query whose rows do not
        each have their own key (see :meth:`new_observations`) raises too.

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
        _check_unique_keys(fresh)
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
    throttle still spaces network requests (one budget with the sync
    client). The User-Agent, the error handling and the log lines are shared
    with the sync client.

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
            closed by this object. By default one is created on first use and
            closed by :meth:`aclose`.
        max_concurrency (int): Most requests in flight at once.
        max_retries (int): Retries of a transient failure, as for
            :class:`CensusTrade` (waits use ``asyncio.sleep``); 0 disables them.
    """

    def __init__(
        self,
        api_key: str | None = None,
        timeout: float = 120.0,
        requests_per_second: float | None = None,
        client: httpx.AsyncClient | None = None,
        max_concurrency: int = _MAX_CONCURRENCY,
        max_retries: int = _MAX_RETRIES,
    ) -> None:
        """
        Initialise the async client; no network access happens here.

        Args:
            api_key (str | None): API key, or ``None`` to read ``CENSUS_API_KEY``.
            timeout (float): Per-request timeout in seconds.
            requests_per_second (float | None): Network requests per second,
                at most :data:`RATE_LIMIT`; ``None`` for that limit.
            client (httpx.AsyncClient | None): Optional HTTP client, used as-is.
            max_concurrency (int): Most requests in flight at once.
            max_retries (int): Retries of a transient failure; 0 disables them.

        Raises:
            ValueError: If ``max_concurrency`` is below 1 (a
                ``requests_per_second`` faster than :data:`RATE_LIMIT` raises
                :class:`~wrapkit.http.RateLimitError`, a ``ValueError``).
        """
        super().__init__(
            api_key,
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
        # Gates every attempt; the same budget as the sync client's throttle.
        self._throttle = AsyncThrottle(
            requests_per_second, _log, limit=RATE_LIMIT, key=_HOST
        )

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
    # HTTP
    # ------------------------------------------------------------------ #
    async def _get(
        self, path: str, params: Sequence[tuple[str, str]]
    ) -> httpx.Response:
        """
        GET a path, retrying transient failures, and return the last response.

        The async twin of :meth:`CensusTrade._get`, over
        :func:`wrapkit.http.aget_with_retries`: the same retry policy and log
        lines, waiting with ``asyncio.sleep``; every attempt waits on the
        throttle.

        Args:
            path (str): Path below the base URL.
            params (Sequence[tuple[str, str]]): Query parameters, key included.

        Returns:
            httpx.Response: The final response, whatever its status.

        Raises:
            RuntimeError: On a network failure that is not retried, or persists.
        """
        _log.debug("GET %s %s", path, _loggable(params))
        try:
            return await aget_with_retries(
                self._http(),
                _BASE_URL + path,
                policy=self._retry,
                throttle=self._throttle,
                logger=_log,
                label=path,
                params=list(params),
                timeout=self.timeout,
            )
        except httpx.HTTPError as exc:
            # httpx may put the full URL, key included, in its messages.
            msg = _redact(f"Request to the Census API failed: {exc}", self.api_key)
            raise RuntimeError(msg) from None

    async def _request(self, path: str, params: Sequence[tuple[str, str]]) -> _Payload:
        """
        Perform one async GET and return the decoded JSON payload.

        The async twin of :meth:`CensusTrade._request`: the same throttle,
        retries, HTTP 204 handling and errors, with the key removed from every
        message.

        Args:
            path (str): Path below the base URL.
            params (Sequence[tuple[str, str]]): Query parameters, including
                ``key`` for data queries.

        Returns:
            _Payload: The decoded payload (a list of rows, or a metadata dict).
        """
        resp = await self._get(path, params)
        return _decode(resp.status_code, resp.text, resp.json, self.api_key)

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
