"""
This module tests tidy output, polars, incremental updates, Parquet and the async client.

Nothing touches the network: the sync client answers from a fake ``requests``
session, the async one from an ``httpx.MockTransport``.
"""

from __future__ import annotations  # For postponed evaluation of annotations

import asyncio  # For running coroutines and pausing handlers
import json  # For encoding and decoding fake bodies
import logging  # For capturing INFO log lines
import sys  # For hiding polars from imports
from typing import TYPE_CHECKING  # For imports needed only by the type checker

import fire  # For running CLI commands through Fire
import httpx  # For the mock transport, requests and errors
import pandas as pd  # For building, reading and comparing frames
import polars as pl  # For checking polars results
import pytest  # For monkeypatching, log capture, approx and raises
from wrapkit.incremental import SchemaChangeError  # For the column-change error

from census_trade import AsyncCensusTrade, CensusTrade  # For the clients under test
from census_trade.cli import _Cli  # For the CLI facade
from census_trade.client import _USER_AGENT  # For the package User-Agent
from census_trade.incremental import _read_existing  # For reading back a stored CSV

if TYPE_CHECKING:
    from collections.abc import Callable, Coroutine  # For handler and coroutine types
    from pathlib import Path  # For the temporary file paths


_KEY = "SECRET-FEATURE-KEY-456"

_HEADER = [
    "CTY_CODE",
    "CTY_NAME",
    "GEN_VAL_MO",
    "VES_WGT_MO",
    "GEN_QY1_MO",
    "UNIT_QY1",
    "I_COMMODITY",
    "COMM_LVL",
    "time",
]

_TIDY_COLUMNS = [
    "date",
    "flow",
    "classification",
    "commodity_level",
    "commodity_code",
    "commodity_name",
    "country_code",
    "country_name",
    "variable",
    "value",
    "unit",
]


def _row(code: str, name: str, month: str, value: int) -> list[str]:
    """This function returns one payload row; quantities in kilograms."""
    return [
        code,
        name,
        str(value),
        str(value // 5),
        str(value // 4),
        "KG",
        "090111",
        "HS6",
        month,
    ]


def _rows(month: str, value: int = 1000) -> list[list[str]]:
    """This function returns a payload (header first) for one month: Vietnam and the EU group."""
    return [
        _HEADER,
        _row("5520", "VIETNAM", month, value),
        _row("0003", "EUROPEAN UNION", month, value // 10),
    ]


def _payload_for(span: str, values: dict[str, int] | None = None) -> list[list[str]]:
    """This function returns the payload of a ``from A to B`` span, one block of rows per month."""
    first, last = span.removeprefix("from ").split(" to ")
    months = pd.period_range(first, last, freq="M").astype(str)
    out = [_HEADER]
    for month in months:
        out += _rows(month, (values or {}).get(month, 1000))[1:]
    return out


class _FakeResponse:
    """This class is a minimal stand-in for :class:`requests.Response`."""

    def __init__(self, status: int, body: object) -> None:
        """This method stores a status and a body."""
        self.status_code = status
        self.text = body if isinstance(body, str) else json.dumps(body)

    def json(self) -> object:
        """This method decodes the body."""
        return json.loads(self.text)


class _FakeSession:
    """This class answers every data request from :func:`_payload_for` and counts the calls."""

    def __init__(
        self,
        values: dict[str, int] | None = None,
        response: _FakeResponse | None = None,
    ) -> None:
        """This method keeps the per-month values to serve, or one fixed response."""
        self.values = values
        self.response = response
        self.calls = 0
        self.headers: dict[str, str] = {}  # the session's own: none

    def get(
        self,
        url: str,
        params: list[tuple[str, str]],
        timeout: float,
        headers: dict[str, str] | None = None,
    ) -> _FakeResponse:
        """This method returns the rows for the request's ``time`` span."""
        del url, timeout, headers  # The signature mirrors requests.Session.get.
        self.calls += 1
        if self.response is not None:
            return self.response
        return _FakeResponse(200, _payload_for(dict(params)["time"], self.values))


def _client(
    values: dict[str, int] | None = None,
    response: _FakeResponse | None = None,
) -> CensusTrade:
    """This function returns a sync client on the fake session (no throttle)."""
    return CensusTrade(
        api_key=_KEY,
        requests_per_second=None,
        session=_FakeSession(values, response),  # type: ignore[arg-type]
    )


def _handler(
    seen: list[httpx.Request] | None = None,
) -> Callable[[httpx.Request], httpx.Response]:
    """This function returns an httpx handler serving :func:`_payload_for`."""

    def handle(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        if request.url.path.endswith("variables.json"):
            return httpx.Response(
                200, json={"variables": {"GEN_VAL_MO": {"label": "Value"}}}
            )
        return httpx.Response(200, json=_payload_for(request.url.params["time"]))

    return handle


def _async(
    handler: Callable[[httpx.Request], object] | None = None, **kwargs: object
) -> AsyncCensusTrade:
    """This function returns an async client on a mock transport (no throttle)."""
    options: dict[str, object] = {
        "requests_per_second": None,
        **kwargs,
    }
    transport = httpx.MockTransport(handler or _handler())  # type: ignore[arg-type]
    return AsyncCensusTrade(
        api_key=_KEY,
        client=httpx.AsyncClient(transport=transport),
        **options,  # type: ignore[arg-type]
    )


def run[T](coro: Coroutine[object, object, T]) -> T:
    """This function runs a coroutine to completion."""
    return asyncio.run(coro)


# --------------------------------------------------------------------------- #
# Tidy output
# --------------------------------------------------------------------------- #
def test_default_output_is_unchanged() -> None:
    """This function checks that without tidy the wide frame is returned."""
    frame = _client().get_data("imports/hs", start="2024-01")
    assert list(frame.columns) == ["date", *_HEADER]


def test_tidy_columns_dtypes_units_and_order() -> None:
    """This function checks that tidy rows have the tidy columns, dtypes and units, sorted."""
    frame = _client().get_data(
        "imports/hs", commodity="090111", start="2023-12", end="2024-01", tidy=True
    )
    assert list(frame.columns) == _TIDY_COLUMNS
    assert frame["date"].dtype == "datetime64[ns]"
    assert frame["value"].dtype == "float64"
    for column in [*_TIDY_COLUMNS[1:-3], "variable", "unit"]:
        assert isinstance(frame[column].dtype, pd.StringDtype), column
    # 2 months x 2 partners x 3 measures.
    assert len(frame) == 12
    units = frame.groupby("variable")["unit"].first().to_dict()
    assert units == {"GEN_VAL_MO": "USD", "VES_WGT_MO": "kg", "GEN_QY1_MO": "KG"}
    assert set(frame["flow"]) == {"imports"}
    assert set(frame["classification"]) == {"hs"}
    assert set(frame["commodity_code"]) == {"090111"}
    assert set(frame["country_code"]) == {"0003", "5520"}
    assert frame["commodity_name"].isna().all()
    keys = ["country_code", "variable", "date"]
    assert frame[keys].equals(frame.sort_values(keys)[keys].reset_index(drop=True))
    vietnam = frame.query("country_code == '5520' and variable == 'GEN_VAL_MO'")
    assert vietnam["value"].tolist() == [1000.0, 1000.0]


def test_tidy_extra_dims_and_unknown_units() -> None:
    """This function checks that predicate columns become dimensions; unknown and blank units are NA."""
    header = [
        "CTY_CODE",
        "CTY_NAME",
        "XYZ_MO",
        "QTY_1_MO",
        "UNIT_QY1",
        "DISTRICT",
        "E_COMMODITY_SDESC",
        "E_COMMODITY",
        "time",
    ]
    rows = [
        header,
        ["5520", "VIETNAM", "x", "3", "", "13", "COFFEE", "0901", "2024-01"],
    ]
    ct = _client(response=_FakeResponse(200, rows))
    frame = ct.get_data("exports/hs", start="2024-01", tidy=True)
    assert list(frame.columns) == [
        *_TIDY_COLUMNS[:-3],
        "district",
        "variable",
        "value",
        "unit",
    ]
    assert frame["district"].tolist() == ["13", "13"]
    assert frame["commodity_name"].tolist() == ["COFFEE", "COFFEE"]
    assert frame["flow"].tolist() == ["exports", "exports"]
    by_variable = frame.set_index("variable")
    assert pd.isna(by_variable.loc["XYZ_MO", "value"])
    assert pd.isna(by_variable.loc["XYZ_MO", "unit"])
    assert pd.isna(by_variable.loc["QTY_1_MO", "unit"])  # blank UNIT_QY1
    assert by_variable.loc["QTY_1_MO", "value"] == pytest.approx(3.0)


def test_tidy_of_empty_answer() -> None:
    """This function checks that no rows gives an empty tidy frame with the tidy columns."""
    ct = _client(response=_FakeResponse(204, ""))
    frame = ct.get_data("imports/hs", start="2024-01", tidy=True)
    assert frame.empty
    assert list(frame.columns) == _TIDY_COLUMNS
    assert frame["date"].dtype == "datetime64[ns]"


# --------------------------------------------------------------------------- #
# Polars
# --------------------------------------------------------------------------- #
def test_as_polars() -> None:
    """This function checks that as_polars returns polars, tidy or not, with the same columns."""
    ct = _client()
    wide = ct.get_data("imports/hs", start="2024-01", as_polars=True)
    assert isinstance(wide, pl.DataFrame)
    assert wide.columns == ["date", *_HEADER]
    tidy = ct.get_data("imports/hs", start="2024-01", tidy=True, as_polars=True)
    assert tidy.columns == _TIDY_COLUMNS


def test_missing_polars(monkeypatch: pytest.MonkeyPatch) -> None:
    """This function checks that without polars, the error names the extra."""
    monkeypatch.setitem(sys.modules, "polars", None)
    with pytest.raises(
        ImportError, match=r"pip install \"pycensustrade-client\[polars\]\""
    ):
        _client().get_data("imports/hs", start="2024-01", as_polars=True)


# --------------------------------------------------------------------------- #
# update_csv / new_observations
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("tidy", [False, True])
def test_update_csv_lifecycle(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, *, tidy: bool
) -> None:
    """This function checks that a first run writes, a rerun is a no-op, and revisions and new rows upsert."""
    caplog.set_level(logging.INFO, logger="census_trade")
    path = tmp_path / "sub" / "coffee.csv"
    first = _client().update_csv(
        path, "imports/hs", start="2024-01", end="2024-02", tidy=tidy
    )
    assert len(first) == (12 if tidy else 4)
    assert "Created" in caplog.text

    before = path.read_bytes()
    again = _client().update_csv(
        path, "imports/hs", start="2024-01", end="2024-02", tidy=tidy
    )
    assert again.empty
    assert path.read_bytes() == before
    assert "already up to date" in caplog.text

    # February revised, March new; January not fetched but kept.
    revised = _client({"2024-02": 7000})
    changed = revised.update_csv(
        path, "imports/hs", start="2024-02", end="2024-03", tidy=tidy
    )
    assert "Upserted" in caplog.text
    stored = pd.read_csv(path, dtype=str)
    assert stored.duplicated().sum() == 0
    if tidy:
        # Feb: all 3 measures of both partners changed; March: 6 new rows.
        assert len(changed) == 6 + 6
        assert len(stored) == 18
        feb = stored.query(
            "date == '2024-02-01' and variable == 'GEN_VAL_MO' and country_code == '5520'"
        )
        assert feb["value"].astype(float).tolist() == [7000.0]
    else:
        assert len(changed) == 2 + 2
        assert len(stored) == 6
        feb = stored.query("time == '2024-02' and CTY_CODE == '5520'")
        assert feb["GEN_VAL_MO"].astype(float).tolist() == [7000.0]
    # Codes keep their leading zeros through the round trip.
    code = "country_code" if tidy else "CTY_CODE"
    assert "0003" in set(stored[code])


def test_new_observations(tmp_path: Path) -> None:
    """This function checks that only missing (and optionally revised) rows come back."""
    held = _client().get_data("imports/hs", start="2024-01")
    revised = _client({"2024-01": 5})
    new = revised.new_observations(held, "imports/hs", start="2024-01", end="2024-02")
    assert sorted(new["time"]) == ["2024-01", "2024-01", "2024-02", "2024-02"]
    only_new = revised.new_observations(
        held, "imports/hs", start="2024-01", end="2024-02", include_revisions=False
    )
    assert sorted(only_new["time"]) == ["2024-02", "2024-02"]
    assert (
        len(
            _client().new_observations(
                tmp_path / "missing.csv", "imports/hs", start="2024-01"
            )
        )
        == 2
    )
    held.to_csv(tmp_path / "held.csv", index=False)
    assert (
        _client()
        .new_observations(tmp_path / "held.csv", "imports/hs", start="2024-01")
        .empty
    )
    tidy = _client().get_data("imports/hs", start="2024-01", tidy=True)
    assert (
        _client().new_observations(tidy, "imports/hs", start="2024-01", tidy=True).empty
    )


@pytest.mark.parametrize("tidy", [False, True])
def test_update_csv_rejects_other_shape(tmp_path: Path, *, tidy: bool) -> None:
    """This function checks that a run in the other shape raises and leaves the stored CSV untouched."""
    path = tmp_path / "coffee.csv"
    _client().update_csv(path, "imports/hs", start="2024-01", tidy=tidy)
    before = path.read_bytes()
    with pytest.raises(ValueError, match="tidy=True"):
        _client({"2024-01": 5}).update_csv(
            path, "imports/hs", start="2024-01", tidy=not tidy
        )
    assert path.read_bytes() == before
    with pytest.raises(ValueError, match="extract"):
        _client().new_observations(path, "imports/hs", start="2024-01", tidy=not tidy)


def test_update_csv_refuses_other_columns(tmp_path: Path) -> None:
    """This function checks that a query with other variables raises instead of mixing rows in the stored CSV."""
    header = ["CTY_CODE", "CTY_NAME", "GEN_VAL_MO", "time"]
    rows = [header, ["5520", "VIETNAM", "1000", "2024-01"]]
    path = tmp_path / "coffee.csv"
    _client(response=_FakeResponse(200, rows)).update_csv(
        path, "imports/hs", variables="CTY_CODE,CTY_NAME,GEN_VAL_MO", start="2024-01"
    )
    before = path.read_bytes()
    assert b"\r\n" not in before
    with pytest.raises(SchemaChangeError, match="I_COMMODITY"):
        _client().update_csv(path, "imports/hs", start="2024-01")
    assert path.read_bytes() == before
    # new_observations has no file to protect: every fetched row is new.
    assert len(_client().new_observations(path, "imports/hs", start="2024-01")) == 2


def test_update_csv_keeps_commodities_apart(tmp_path: Path) -> None:
    """This function checks that a query by level alone keeps one row per commodity, run after run."""
    header = ["CTY_CODE", "CTY_NAME", "GEN_VAL_MO", "I_COMMODITY", "COMM_LVL", "time"]
    rows = [
        header,
        ["5700", "CHINA", "100", "01", "HS2", "2024-01"],
        ["5700", "CHINA", "200", "02", "HS2", "2024-01"],
    ]
    client = _client(response=_FakeResponse(200, rows))
    path = tmp_path / "hs2.csv"
    for _ in range(2):
        client.update_csv(
            path, "imports/hs", level="HS2", country="5700", start="2024-01"
        )
    stored = pd.read_csv(path, dtype=str)
    assert sorted(stored["I_COMMODITY"]) == ["01", "02"]


def test_update_csv_refuses_rows_sharing_a_key(tmp_path: Path) -> None:
    """This function checks that rows a custom variable list cannot tell apart raise before any write."""
    header = ["CTY_CODE", "CTY_NAME", "GEN_VAL_MO", "COMM_LVL", "time"]
    rows = [
        header,
        ["5700", "CHINA", "100", "HS2", "2024-01"],
        ["5700", "CHINA", "200", "HS2", "2024-01"],
    ]
    client = _client(response=_FakeResponse(200, rows))
    path = tmp_path / "hs2.csv"
    wanted = "CTY_CODE,CTY_NAME,GEN_VAL_MO"
    with pytest.raises(ValueError, match="share a key"):
        client.update_csv(path, "imports/hs", variables=wanted, level="HS2")
    assert not path.exists()
    with pytest.raises(ValueError, match="commodity code"):
        client.new_observations(path, "imports/hs", variables=wanted, level="HS2")


def test_update_csv_blank_unit_is_not_a_revision(tmp_path: Path) -> None:
    """This function checks that a blank ``UNIT_QY1`` reads back as missing; a rerun changes nothing."""
    blank = _row("5520", "VIETNAM", "2024-01", 1000)
    blank[_HEADER.index("UNIT_QY1")] = ""
    rows = [_HEADER, blank, _row("0003", "EUROPEAN UNION", "2024-01", 100)]
    path = tmp_path / "coffee.csv"
    client = _client(response=_FakeResponse(200, rows))
    client.update_csv(path, "imports/hs", start="2024-01")
    before = path.read_bytes()
    again = client.update_csv(path, "imports/hs", start="2024-01")
    assert again.empty
    assert path.read_bytes() == before


@pytest.mark.parametrize("tidy", [False, True])
def test_update_csv_keeps_na_code_as_text(tmp_path: Path, *, tidy: bool) -> None:
    """This function checks that a code such as ``"NA"`` stays text, so a rerun adds no duplicate."""
    rows = _rows("2024-01")
    rows[1][_HEADER.index("CTY_CODE")] = "NA"
    rows[2][_HEADER.index("CTY_NAME")] = "NULL"
    path = tmp_path / "coffee.csv"
    client = _client(response=_FakeResponse(200, rows))
    client.update_csv(path, "imports/hs", start="2024-01", tidy=tidy)
    before = path.read_bytes()
    again = client.update_csv(path, "imports/hs", start="2024-01", tidy=tidy)
    assert again.empty
    assert path.read_bytes() == before
    held = _read_existing(path, again)
    code, name = ("country_code", "country_name") if tidy else ("CTY_CODE", "CTY_NAME")
    assert "NA" in set(held[code])
    assert "NULL" in set(held[name])
    measure = "value" if tidy else "GEN_VAL_MO"
    assert pd.api.types.is_numeric_dtype(held[measure])
    assert held["date"].dtype == "datetime64[ns]"


def test_read_existing_empty_file(tmp_path: Path) -> None:
    """This function checks that an empty file counts as nothing held."""
    path = tmp_path / "empty.csv"
    path.write_text("", encoding="utf-8")
    fresh = _client().get_data("imports/hs", start="2024-01")
    assert _read_existing(path, fresh).empty


# --------------------------------------------------------------------------- #
# Writers
# --------------------------------------------------------------------------- #
def test_to_parquet_and_csv_forward_tidy(tmp_path: Path) -> None:
    """This function checks that writers forward tidy; Parquet round-trips the frame."""
    expected = _client().get_data(
        "imports/hs", start="2023-12", end="2024-01", tidy=True
    )
    path = _client().to_parquet(
        tmp_path / "c.parquet", "imports/hs", start="2023-12", end="2024-01", tidy=True
    )
    pd.testing.assert_frame_equal(pd.read_parquet(path), expected)
    wide = _client().get_data("imports/hs", start="2024-01")
    path = _client().to_parquet(tmp_path / "w.parquet", "imports/hs", start="2024-01")
    pd.testing.assert_frame_equal(pd.read_parquet(path), wide)
    csv = _client().to_csv(tmp_path / "c.csv", "imports/hs", start="2024-01", tidy=True)
    assert list(pd.read_csv(csv).columns) == _TIDY_COLUMNS


# --------------------------------------------------------------------------- #
# Async client
# --------------------------------------------------------------------------- #
def test_async_matches_sync() -> None:
    """This function checks that the async client returns the sync client's rows, in every shape."""
    sync = _client()
    wide = sync.get_data(
        "imports/hs", commodity="090111", start="2022-11", end="2024-02"
    )
    tidy = sync.get_data("imports/hs", start="2023-12", end="2024-01", tidy=True)

    async def main() -> tuple[pd.DataFrame, pd.DataFrame, pl.DataFrame, pd.DataFrame]:
        """This function runs the async queries."""
        async with _async() as ct:
            return (
                await ct.get_data(
                    "imports/hs", commodity="090111", start="2022-11", end="2024-02"
                ),
                await ct.get_data(
                    "imports/hs", start="2023-12", end="2024-01", tidy=True
                ),
                await ct.get_data("imports/hs", start="2024-01", as_polars=True),
                await ct.variables("imports/hs"),
            )

    a_wide, a_tidy, a_pl, variables = run(main())
    pd.testing.assert_frame_equal(a_wide, wide)
    pd.testing.assert_frame_equal(a_tidy, tidy)
    assert isinstance(a_pl, pl.DataFrame)
    assert variables["name"].tolist() == ["GEN_VAL_MO"]
    assert len(AsyncCensusTrade.endpoints()) == 6


def test_async_marks_missing_quantities() -> None:
    """This function checks that the async client asks for the flag and returns no zero for a missing quantity."""

    def handle(request: httpx.Request) -> httpx.Response:
        """This function answers with the variables asked for, the quantity marked missing."""
        values = {"GEN_QY1_MO": "0", "GEN_QY1_MO_FLAG": "M", "CTY_CODE": "0003"}
        asked = request.url.params["get"].split(",")
        rows = [[*asked, "time"], [*(values[name] for name in asked), "2024-01"]]
        return httpx.Response(200, json=rows)

    async def main() -> pd.DataFrame:
        """This function asks for a country's quantity."""
        async with _async(handle) as ct:
            return await ct.get_data(
                "imports/hs", variables="CTY_CODE,GEN_QY1_MO", start="2024-01"
            )

    frame = run(main())
    assert list(frame.columns) == ["date", "CTY_CODE", "GEN_QY1_MO", "time"]
    assert frame["GEN_QY1_MO"].isna().tolist() == [True]


def test_async_concurrency_limit() -> None:
    """This function checks that at most max_concurrency yearly requests are in flight, and more than one."""
    state = {"now": 0, "peak": 0}

    async def handle(request: httpx.Request) -> httpx.Response:
        """This function answers after a short pause, tracking requests in flight."""
        state["now"] += 1
        state["peak"] = max(state["peak"], state["now"])
        await asyncio.sleep(0.01)
        state["now"] -= 1
        return _handler()(request)

    async def main() -> pd.DataFrame:
        """This function fetches five years."""
        async with _async(handle, max_concurrency=2) as ct:
            return await ct.get_data("imports/hs", start="2020-01", end="2024-12")

    frame = run(main())
    assert state["peak"] == 2
    assert len(frame) == 5 * 12 * 2
    assert frame["date"].is_monotonic_increasing


def test_async_throttle(monkeypatch: pytest.MonkeyPatch) -> None:
    """This function checks that concurrent requests queue behind the throttle, one at a time."""
    waits: list[float] = []
    real_sleep = asyncio.sleep

    async def record(seconds: float) -> None:
        """This function records a wait."""
        waits.append(seconds)
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", record)

    async def main() -> None:
        """This function fetches three years at one request per second."""
        async with _async(requests_per_second=1.0) as ct:
            await ct.get_data("imports/hs", start="2022-01", end="2024-12")

    run(main())
    # The sleeps are recorded, not slept, so each later request waits a full
    # second behind the one admitted before it.
    assert waits == pytest.approx([1.0, 1.0], abs=0.25)


def test_async_rejects_bad_concurrency() -> None:
    """This function checks that max_concurrency must be positive."""
    with pytest.raises(ValueError, match="max_concurrency"):
        AsyncCensusTrade(api_key=_KEY, max_concurrency=0)


def test_async_owned_client_closed_and_user_agent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """This function checks that the client's own httpx client carries the User-Agent and is closed on exit."""
    seen: list[httpx.Request] = []
    created: list[httpx.AsyncClient] = []
    real = httpx.AsyncClient

    def factory(**kwargs: object) -> httpx.AsyncClient:
        made = real(transport=httpx.MockTransport(_handler(seen)), **kwargs)  # type: ignore[arg-type]
        created.append(made)
        return made

    monkeypatch.setattr(httpx, "AsyncClient", factory)

    async def main() -> AsyncCensusTrade:
        """This function makes one request with an owned client."""
        async with AsyncCensusTrade(api_key=_KEY, requests_per_second=None) as ct:
            await ct.get_data("imports/hs", start="2024-01")
            return ct

    ct = run(main())
    assert created[0].is_closed
    assert ct.session is created[0]
    assert seen[0].headers["User-Agent"] == _USER_AGENT
    assert seen[0].url.params["key"] == _KEY
    assert _KEY not in repr(ct)
    assert repr(ct).startswith("AsyncCensusTrade(api_key=set")


@pytest.mark.parametrize(
    ("headers", "expected"),
    [({"User-Agent": "someone-else/1.0"}, "someone-else/1.0"), ({}, _USER_AGENT)],
)
def test_async_user_agent_on_a_callers_client(
    headers: dict[str, str], expected: str
) -> None:
    """This function checks that a caller's client keeps its own User-Agent; httpx's default is replaced."""
    seen: list[httpx.Request] = []
    supplied = httpx.AsyncClient(
        transport=httpx.MockTransport(_handler(seen)), headers=headers
    )

    async def main() -> AsyncCensusTrade:
        """This function makes one request through the caller's client."""
        async with AsyncCensusTrade(
            api_key=_KEY, requests_per_second=None, client=supplied
        ) as ct:
            await ct.variables("imports/hs")
        await supplied.aclose()
        return ct

    ct = run(main())
    assert seen[0].headers["User-Agent"] == expected
    assert repr(ct) == "AsyncCensusTrade(api_key=set)"


def test_async_supplied_client_stays_open() -> None:
    """This function checks that a caller's client is not closed."""
    supplied = httpx.AsyncClient(transport=httpx.MockTransport(_handler()))

    async def main() -> None:
        """This function uses and leaves the client."""
        async with AsyncCensusTrade(
            api_key=_KEY, requests_per_second=None, client=supplied
        ) as ct:
            await ct.get_data("imports/hs", start="2024-01")
        assert not supplied.is_closed
        await supplied.aclose()

    run(main())


@pytest.mark.parametrize(
    ("response", "match"),
    [
        (httpx.Response(400, text=f"error: unknown variable key={_KEY}"), "HTTP 400"),
        (httpx.Response(200, text=f"<html>Invalid Key {_KEY}</html>"), "non-JSON"),
    ],
)
def test_async_errors_never_reveal_the_key(
    response: httpx.Response, match: str
) -> None:
    """This function checks that API errors become RuntimeError with the key removed."""

    async def main() -> None:
        """This function makes the failing request."""
        async with _async(lambda _request: response) as ct:
            await ct.get_data("imports/hs", start="2024-01")

    with pytest.raises(RuntimeError, match=match) as info:
        run(main())
    assert _KEY not in str(info.value)


def test_async_network_failure_never_reveals_the_key() -> None:
    """This function checks that an httpx error carrying the URL is re-raised without the key."""

    def broken(request: httpx.Request) -> httpx.Response:
        msg = f"failed: {request.url}"
        raise httpx.ConnectError(msg, request=request)

    async def main() -> None:
        """This function makes the failing request."""
        async with _async(broken, max_retries=0) as ct:
            await ct.get_data("imports/hs", start="2024-01")

    with pytest.raises(RuntimeError, match="failed") as info:
        run(main())
    assert _KEY not in str(info.value)
    assert info.value.__cause__ is None


def test_async_alias_and_httpx_redaction(caplog: pytest.LogCaptureFixture) -> None:
    """This function checks that CensusTrade.AsyncAPI is the async client; httpx log lines are masked."""
    assert CensusTrade.AsyncAPI is AsyncCensusTrade
    caplog.set_level(logging.INFO, logger="httpx")

    async def main() -> None:
        """This function makes one request through httpx's own INFO logging."""
        async with _async() as ct:
            await ct.get_data("imports/hs", start="2024-01")

    run(main())
    lines = [r.getMessage() for r in caplog.records if r.name == "httpx"]
    assert lines
    assert all(_KEY not in line for line in lines)
    assert any("key=***" in line for line in lines)


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def _cli() -> _Cli:
    """This function returns a CLI facade on the fake session."""
    cli = _Cli.__new__(_Cli)
    cli._ct = _client()
    return cli


def test_cli_tidy_and_update_csv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """This function checks that --tidy reaches get-data and the writers; update-csv upserts."""
    monkeypatch.chdir(tmp_path)
    text = fire.Fire(
        _cli(), command=["get-data", "imports/hs", "--start", "2024-01", "--tidy"]
    )
    assert "GEN_VAL_MO" in text
    assert "variable" in text
    status = fire.Fire(
        _cli(),
        command=[
            "to-parquet",
            "c.parquet",
            "--endpoint",
            "imports/hs",
            "--start",
            "2024-01",
            "--tidy",
        ],
    )
    assert "outputs" in status
    assert (
        list(pd.read_parquet(tmp_path / "outputs" / "c.parquet").columns)
        == _TIDY_COLUMNS
    )
    fire.Fire(
        _cli(),
        command=[
            "to-csv",
            "c.csv",
            "--endpoint",
            "imports/hs",
            "--start",
            "2024-01",
            "--tidy",
        ],
    )
    assert list(pd.read_csv(tmp_path / "outputs" / "c.csv").columns) == _TIDY_COLUMNS
    command = [
        "update-csv",
        "u.csv",
        "--endpoint",
        "imports/hs",
        "--start",
        "2024-01",
        "--end",
        "2024-02",
    ]
    assert (
        fire.Fire(_cli(), command=command)
        == f"Wrote 4 new/revised rows -> {tmp_path.joinpath('outputs', 'u.csv').relative_to(tmp_path)}"
    )
    assert "Wrote 0 new" in fire.Fire(_cli(), command=command)
    fire.Fire(
        _cli(),
        command=[
            "update-csv",
            "t.csv",
            "--endpoint",
            "imports/hs",
            "--start",
            "2024-01",
            "--tidy",
        ],
    )
    assert list(pd.read_csv(tmp_path / "outputs" / "t.csv").columns) == _TIDY_COLUMNS
