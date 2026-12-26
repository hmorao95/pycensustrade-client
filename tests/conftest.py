"""
This module provides shared pytest fixtures, and the fake session the module tests share.

The autouse :func:`request_limit` fixture gives each test a fresh throttle
budget (wrapkit's ``wrapkit_fresh_throttles``) and, unless the test asks for
:func:`provider_limit`, lifts the clients' one-request-per-second ceiling so
the suite does not sleep; tests that check the ceiling request
``provider_limit`` and keep the real one.
"""

from __future__ import annotations  # For postponed evaluation of annotations

import json  # For encoding and decoding fake bodies
import logging  # For resetting the package logger
from typing import TYPE_CHECKING  # For imports needed only by the type checker

import pytest  # For fixtures and monkeypatching
from wrapkit.http import RateLimit  # For a throttle limit with no ceiling

from census_trade import AsyncCensusTrade, CensusTrade  # For both clients' rate limits
from census_trade.cli import _CLI_HANDLER_FLAG  # For spotting the CLI's own handlers
from census_trade.client import _BASE_URL, RATE_LIMIT  # For the base URL and real limit

if TYPE_CHECKING:
    from collections.abc import Iterator  # For the logger fixture's return type

# wrapkit's fixtures: a fresh throttle history and a temporary daily ledger.
pytest_plugins = ["wrapkit.testing"]


@pytest.fixture(autouse=True)
def request_limit(
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
    wrapkit_fresh_throttles: None,
) -> None:
    """
    This function starts every test with a fresh throttle budget and, usually, no ceiling.

    Throttles that share a key share one request history for the whole
    process, so a test would otherwise wait on a request made by the previous
    one. Unless the test requests :func:`provider_limit`, the clients'
    ``rate_limit`` (:data:`census_trade.RATE_LIMIT`) is replaced by an empty
    limit, so a client built with ``requests_per_second=None`` does not
    throttle at all.

    Args:
        monkeypatch (pytest.MonkeyPatch): Undoes the patches after the test.
        request (pytest.FixtureRequest): Tells whether the test asked for the
            real limit.
        wrapkit_fresh_throttles (None): Clears the shared throttle history
            before and after the test.
    """
    if "provider_limit" not in request.fixturenames:
        for client in (CensusTrade, AsyncCensusTrade):
            monkeypatch.setattr(client, "rate_limit", RateLimit(source="tests"))


@pytest.fixture
def provider_limit() -> RateLimit:
    """
    This function keeps the client's real request limit for this test.

    Returns:
        RateLimit: :data:`census_trade.RATE_LIMIT`, unpatched.
    """
    return RATE_LIMIT


_KEY = "SECRET-TEST-KEY-123"

# Two months of coffee imports: one partner country, a regional group and the
# all-country total, as strings (the API returns every value as a string).
_HEADER = [
    "CTY_CODE",
    "CTY_NAME",
    "GEN_VAL_MO",
    "VES_VAL_MO",
    "VES_CHA_MO",
    "VES_WGT_MO",
    "CNT_VAL_MO",
    "CNT_CHA_MO",
    "CNT_WGT_MO",
    "I_COMMODITY",
    "COMM_LVL",
    "I_COMMODITY",
    "time",
]


def _row(code: str, name: str, month: str, value: int) -> list[str]:
    """This function returns one payload row with consistent values, charges and weights."""
    return [
        code,
        name,
        str(value),
        str(value),
        str(value // 50),
        str(value // 5),
        str(value // 2),
        str(value // 100),
        str(value // 10),
        "090111",
        "HS6",
        "090111",
        month,
    ]


_ROWS_2023 = [
    _HEADER,
    _row("5520", "VIETNAM", "2023-12", 1000),
    _row("0003", "EUROPEAN UNION", "2023-12", 50),
    _row("-", "TOTAL FOR ALL COUNTRIES", "2023-12", 2000),
]
_ROWS_2024 = [
    _HEADER,
    _row("5520", "VIETNAM", "2024-01", 2000),
    _row("1XXX", "NORTH AMERICA", "2024-01", 10),
]
_VARIABLES = {
    "variables": {
        "GEN_VAL_MO": {"label": "General imports value", "predicateType": "int"},
        "CTY_CODE": {"label": "Country code", "predicateType": "string"},
        "for": {"label": "Census API FIPS 'for' clause", "predicateOnly": True},
    }
}


class _FakeResponse:
    """This class is a minimal stand-in for :class:`requests.Response`."""

    def __init__(self, status: int, body: object) -> None:
        """This method stores a status code and a body (JSON-serialisable or raw text)."""
        self.status_code = status
        self.text = body if isinstance(body, str) else json.dumps(body)

    def json(self) -> object:
        """This method decodes the body like ``requests`` does."""
        return json.loads(self.text)


class _FakeSession:
    """This class serves canned responses keyed by path and records every request."""

    def __init__(self, routes: dict[tuple[str, str], _FakeResponse]) -> None:
        """This method keeps the routing table: (path, time predicate) -> response."""
        self.routes = routes
        self.calls: list[tuple[str, list[tuple[str, str]]]] = []
        # The session's own headers (none), and those sent with each request.
        self.headers: dict[str, str] = {}
        self.sent_headers: list[dict[str, str]] = []

    def get(
        self,
        url: str,
        params: list[tuple[str, str]],
        timeout: float,  # ruff: ignore[unused-method-parameter] - mirrors requests
        headers: dict[str, str] | None = None,
    ) -> _FakeResponse:
        """This method returns the canned response for a URL and its ``time`` predicate."""
        path = url.removeprefix(_BASE_URL)
        self.calls.append((path, params))
        self.sent_headers.append(dict(headers or {}))
        span = dict(params).get("time", "")
        return self.routes.get(
            (path, span), self.routes.get((path, "*"), _FakeResponse(204, ""))
        )


def _wired(session: _FakeSession) -> CensusTrade:
    """This function builds a client that sends its requests to a fake session (no throttle)."""
    return CensusTrade(
        api_key=_KEY,
        requests_per_second=None,
        session=session,  # type: ignore[arg-type]
    )


def _client(
    routes: dict[tuple[str, str], _FakeResponse],
) -> tuple[CensusTrade, _FakeSession]:
    """This function builds a client with canned answers, and returns its fake session too."""
    session = _FakeSession(routes)
    return _wired(session), session


class _TableSession(_FakeSession):
    """
    This class answers data queries from a table of made-up records, like the API.

    An answer has the requested variables, then every predicate, for the
    records in the ``time`` range that match the other predicates; without any
    record it is HTTP 204 with an empty body.
    """

    def __init__(self, records: list[dict[str, str]]) -> None:
        """This method keeps the records; the caller may add to the list later."""
        super().__init__({})
        self.records = records

    def get(
        self,
        url: str,
        params: list[tuple[str, str]],
        timeout: float,
        headers: dict[str, str] | None = None,
    ) -> _FakeResponse:
        """This method returns the matching records for the requested variables."""
        del timeout, headers  # The signature mirrors requests.Session.get.
        self.calls.append((url.removeprefix(_BASE_URL), params))
        query = {name: value for name, value in params if name != "key"}
        wanted, span = query.pop("get").split(","), query.pop("time")
        first, last = span.removeprefix("from ").split(" to ")
        header = [*wanted, *query, "time"]
        rows = [
            [r.get(c, "" if c.endswith("_FLAG") else "0") for c in header]
            for r in self.records
            if first <= r["time"] <= last
            and all(r.get(name) == value for name, value in query.items())
        ]
        return _FakeResponse(200, [header, *rows]) if rows else _FakeResponse(204, "")


def _record(month: str, country: str = "5520", **values: str) -> dict[str, str]:
    """This function returns one made-up record of green coffee, for either HS endpoint."""
    return {
        "time": month,
        "CTY_CODE": country,
        "CTY_NAME": f"COUNTRY {country}",
        "I_COMMODITY": "090111",
        "E_COMMODITY": "090111",
        "COMM_LVL": "HS6",
        "GEN_VAL_MO": "1000",
        "ALL_VAL_MO": "1000",
        "GEN_QY1_MO": "250",
        "QTY_1_MO": "250",
        "UNIT_QY1": "KG",
        **values,
    }


def _table_client(records: list[dict[str, str]]) -> CensusTrade:
    """This function builds a client that answers from ``records`` (see :class:`_TableSession`)."""
    return _wired(_TableSession(records))


_DATA_ROUTES = {
    ("imports/hs", "from 2023-12 to 2023-12"): _FakeResponse(200, _ROWS_2023),
    ("imports/hs", "from 2024-01 to 2024-01"): _FakeResponse(200, _ROWS_2024),
    ("imports/hs/variables.json", "*"): _FakeResponse(200, _VARIABLES),
}


# --------------------------------------------------------------------------- #
# Logging
# --------------------------------------------------------------------------- #
@pytest.fixture(autouse=True)
def _reset_package_logger() -> Iterator[None]:
    """This function undoes any CLI logging setup a test made, so tests stay independent."""
    yield
    log = logging.getLogger("census_trade")
    for handler in list(log.handlers):
        if getattr(handler, _CLI_HANDLER_FLAG, False):
            log.removeHandler(handler)
            handler.close()
    log.setLevel(logging.NOTSET)
