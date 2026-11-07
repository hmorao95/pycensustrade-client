"""Unit tests for :mod:`census_trade`.

The tests never touch the network. A fake ``requests`` session serves canned
Census payloads (an array of arrays with a header row, as the API returns), so
every code path below :meth:`CensusTrade._request` runs for real.
"""

from __future__ import annotations

import json
import logging
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING

import colorlog
import fire
import pandas as pd
import pytest
import requests

from census_trade import CensusTrade, add_freight_metrics, core, drop_aggregates

if TYPE_CHECKING:
    from collections.abc import Iterator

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
    """Return one payload row with consistent values, charges and weights."""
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
    """Minimal stand-in for :class:`requests.Response`."""

    def __init__(self, status: int, body: object) -> None:
        """Store a status code and a body (JSON-serialisable or raw text)."""
        self.status_code = status
        self.text = body if isinstance(body, str) else json.dumps(body)

    def json(self) -> object:
        """Decode the body like ``requests`` does."""
        return json.loads(self.text)


class _FakeSession:
    """Serve canned responses keyed by path and record every request."""

    def __init__(self, routes: dict[tuple[str, str], _FakeResponse]) -> None:
        """Keep the routing table: (path, time predicate) -> response."""
        self.routes = routes
        self.calls: list[tuple[str, list[tuple[str, str]]]] = []

    def get(
        self,
        url: str,
        params: list[tuple[str, str]],
        timeout: float,  # ruff: ignore[unused-method-argument] - mirrors requests
    ) -> _FakeResponse:
        """Return the canned response for a URL and its ``time`` predicate."""
        path = url.removeprefix(core._BASE_URL)
        self.calls.append((path, params))
        span = dict(params).get("time", "")
        return self.routes.get(
            (path, span), self.routes.get((path, "*"), _FakeResponse(204, ""))
        )


def _client(
    tmp_path: Path, routes: dict[tuple[str, str], _FakeResponse], cache: bool = False
) -> tuple[CensusTrade, _FakeSession]:
    """Build a client wired to a fake session (no throttle; cache optional)."""
    session = _FakeSession(routes)
    ct = CensusTrade(
        api_key=_KEY,
        cache_dir=tmp_path / "cache" if cache else "",
        requests_per_second=None,
        session=session,  # type: ignore[arg-type]
    )
    return ct, session


_DATA_ROUTES = {
    ("imports/hs", "from 2023-12 to 2023-12"): _FakeResponse(200, _ROWS_2023),
    ("imports/hs", "from 2024-01 to 2024-01"): _FakeResponse(200, _ROWS_2024),
    ("imports/hs/variables.json", "*"): _FakeResponse(200, _VARIABLES),
}


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def test_time_chunks_split_by_calendar_year() -> None:
    """A range is split at year boundaries; one month gives one chunk."""
    assert core._time_chunks("2023-11", "2025-02") == [
        "from 2023-11 to 2023-12",
        "from 2024-01 to 2024-12",
        "from 2025-01 to 2025-02",
    ]
    assert core._time_chunks("2024-05", "2024-05") == ["from 2024-05 to 2024-05"]


def test_time_chunks_reject_bad_input() -> None:
    """Reversed ranges and malformed months fail loudly."""
    with pytest.raises(ValueError, match="before start"):
        core._time_chunks("2024-05", "2024-01")
    with pytest.raises(ValueError, match="YYYY-MM"):
        core._time_chunks("May 2024", "2024-06")


@pytest.mark.parametrize(
    ("start", "end", "expected"),
    [
        # A year, quarter or month end covers the whole period.
        ("2023-11", "2024", ["from 2023-11 to 2023-12", "from 2024-01 to 2024-12"]),
        ("2024-01", "2024-Q2", ["from 2024-01 to 2024-06"]),
        ("2024-01", "2024-q1", ["from 2024-01 to 2024-03"]),
        ("2024-01", "2024-05", ["from 2024-01 to 2024-05"]),
        # A year or quarter start is the period's first month.
        ("2024", "2024-03", ["from 2024-01 to 2024-03"]),
        ("2024-Q3", "2024-12", ["from 2024-07 to 2024-12"]),
        # python-fire hands a bare year over as an int.
        (2023, 2023, ["from 2023-01 to 2023-12"]),
    ],
)
def test_time_chunks_bounds_are_whole_periods(
    start: str | int, end: str | int, expected: list[str]
) -> None:
    """Coarse bounds start at the period's first month and end at its last."""
    assert core._time_chunks(start, end) == expected


@pytest.mark.parametrize("value", ["2024-13", "2024-Q5", "24", "2024-03-15", True])
def test_month_rejects_other_formats(value: str | bool) -> None:
    """Days, bad months/quarters and booleans are not accepted as bounds."""
    with pytest.raises(ValueError, match="YYYY-MM"):
        core._month(value)


def test_get_data_year_alone_is_the_whole_year(tmp_path: Path) -> None:
    """``start="2024"`` without an end requests January through December."""
    ct, session = _client(tmp_path, _DATA_ROUTES)
    ct.get_data("imports/hs", start="2024")
    assert [dict(p)["time"] for _, p in session.calls] == ["from 2024-01 to 2024-12"]


def test_rows_to_frame_drops_duplicate_columns() -> None:
    """A variable requested and used as a predicate appears once."""
    frame = core._rows_to_frame(_ROWS_2024)
    assert list(frame.columns).count("I_COMMODITY") == 1
    assert core._rows_to_frame([]).empty


def test_cache_path_ignores_the_key(tmp_path: Path) -> None:
    """The cache filename does not depend on, or contain, the key."""
    a = core._cache_path(tmp_path, "imports/hs", [("get", "X"), ("key", _KEY)])
    b = core._cache_path(tmp_path, "imports/hs", [("key", "other"), ("get", "X")])
    assert a == b
    assert a is not None
    assert _KEY not in a.name
    assert core._cache_path(None, "imports/hs", []) is None


def test_redact() -> None:
    """The key is replaced; text without a secret is unchanged."""
    assert core._redact(f"url?key={_KEY}&x=1", _KEY) == "url?key=***&x=1"
    assert core._redact("plain", None) == "plain"


# --------------------------------------------------------------------------- #
# Client
# --------------------------------------------------------------------------- #
def test_endpoints_table() -> None:
    """Six endpoints, each with its code variable."""
    table = CensusTrade.endpoints()
    assert len(table) == 6
    assert (
        table.set_index("endpoint").loc["exports/hs", "code_variable"] == "E_COMMODITY"
    )


def test_variables_are_public_and_sorted(tmp_path: Path) -> None:
    """Variable metadata needs no key and skips geography clauses."""
    ct, session = _client(tmp_path, _DATA_ROUTES)
    ct.api_key = None
    table = ct.variables("/imports/hs/")
    assert list(table["name"]) == ["CTY_CODE", "GEN_VAL_MO"]
    assert session.calls == [("imports/hs/variables.json", [])]


def test_unknown_endpoint() -> None:
    """An unsupported endpoint is rejected before any request."""
    with pytest.raises(ValueError, match="Unknown endpoint"):
        CensusTrade(api_key=_KEY, cache_dir="").get_data("imports/sitc")


def test_get_data_stacks_years_and_converts(tmp_path: Path) -> None:
    """Two yearly requests are stacked, numbers converted, dates parsed."""
    ct, session = _client(tmp_path, _DATA_ROUTES)
    frame = ct.get_data(
        "imports/hs", commodity="090111", level="HS6", start="2023-12", end="2024-01"
    )
    assert len(session.calls) == 2
    params = dict(session.calls[0][1])
    assert params["I_COMMODITY"] == "090111"
    assert params["COMM_LVL"] == "HS6"
    assert params["key"] == _KEY
    assert params["get"].startswith("CTY_CODE,CTY_NAME,GEN_VAL_MO")
    assert len(frame) == 5
    assert frame["GEN_VAL_MO"].dtype.kind in "if"
    assert frame["date"].iloc[0] == pd.Timestamp("2023-12-01")
    assert not pd.api.types.is_numeric_dtype(frame["CTY_CODE"])


def test_get_data_countries_only(tmp_path: Path) -> None:
    """Groupings and totals are dropped on request."""
    ct, _ = _client(tmp_path, _DATA_ROUTES)
    frame = ct.get_data(
        "imports/hs", start="2023-12", end="2024-01", countries_only=True
    )
    assert set(frame["CTY_CODE"]) == {"5520"}


def test_get_data_variables_country_and_predicates(tmp_path: Path) -> None:
    """Custom variables, a partner code and raw predicates reach the request."""
    ct, session = _client(tmp_path, _DATA_ROUTES)
    ct.get_data(  # type: ignore[call-overload]
        "exports/hs",
        variables="CTY_CODE, ALL_VAL_MO",
        country=5520,
        start="2024-01",
        predicates={"DISTRICT": "13"},
    )
    params = dict(session.calls[0][1])
    assert params["get"] == "CTY_CODE,ALL_VAL_MO"
    assert params["CTY_CODE"] == "5520"
    assert params["DISTRICT"] == "13"
    ct.get_data("exports/naics", variables=["ALL_VAL_MO"], start="2024-01")
    assert dict(session.calls[1][1])["get"] == "ALL_VAL_MO"


def test_default_variables_by_endpoint() -> None:
    """HS endpoints add quantities; exports use export fields."""
    assert "GEN_QY1_MO" in CensusTrade._default_variables("imports/hs")
    assert "GEN_QY1_MO" not in CensusTrade._default_variables("imports/naics")
    assert "QTY_1_MO" in CensusTrade._default_variables("exports/hs")
    assert "ALL_VAL_MO" in CensusTrade._default_variables("exports/enduse")
    # The commodity code is always requested: the API echoes only predicates.
    for name, (code, _) in core._ENDPOINTS.items():
        assert CensusTrade._default_variables(name)[-1] == code


def test_no_rows_gives_an_empty_frame(tmp_path: Path) -> None:
    """HTTP 204 (no data) yields an empty frame with the requested columns."""
    ct, _ = _client(tmp_path, {})
    frame = ct.get_data("imports/hs", variables=["GEN_VAL_MO"], start="2020-01")
    assert frame.empty
    assert list(frame.columns) == ["date", "GEN_VAL_MO"]


def test_missing_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A data query without a key explains how to get one."""
    monkeypatch.delenv("CENSUS_API_KEY", raising=False)
    ct = CensusTrade(cache_dir="", session=_FakeSession({}))  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="CENSUS_API_KEY"):
        ct.get_data("imports/hs", start="2024-01")


def test_key_from_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """The key is read from the environment and hidden from repr."""
    monkeypatch.setenv("CENSUS_API_KEY", _KEY)
    ct = CensusTrade(cache_dir="")
    assert ct.api_key == _KEY
    assert _KEY not in repr(ct)
    assert "api_key=set" in repr(ct)
    assert ct.session.headers["User-Agent"] == core._USER_AGENT


@pytest.mark.parametrize(
    ("response", "match"),
    [
        (_FakeResponse(400, f"error: unknown variable 'XYZ' key={_KEY}"), "HTTP 400"),
        (_FakeResponse(200, f"<html>Invalid Key {_KEY}</html>"), "non-JSON"),
    ],
)
def test_errors_never_reveal_the_key(
    tmp_path: Path, response: _FakeResponse, match: str
) -> None:
    """API errors become RuntimeError with the key removed."""
    ct, _ = _client(tmp_path, {("imports/hs", "*"): response})
    with pytest.raises(RuntimeError, match=match) as info:
        ct.get_data("imports/hs", start="2024-01")
    assert _KEY not in str(info.value)


def test_network_failure_never_reveals_the_key(tmp_path: Path) -> None:
    """A requests exception carrying the URL is re-raised without the key."""

    class _Broken:
        @staticmethod
        def get(url: str, params: list[tuple[str, str]], timeout: float) -> None:  # ruff: ignore[unused-static-method-argument] - mirrors requests
            msg = f"failed: {url}?key={dict(params)['key']}"
            raise requests.ConnectionError(msg)

    # max_retries=0: this checks the first failure (see test_retries.py).
    ct = CensusTrade(api_key=_KEY, cache_dir="", session=_Broken(), max_retries=0)  # type: ignore[arg-type]
    with pytest.raises(RuntimeError, match="failed") as info:
        ct.get_data("imports/hs", start="2024-01")
    assert _KEY not in str(info.value)
    assert info.value.__cause__ is None


def test_urllib3_logs_never_reveal_the_key(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """urllib3's DEBUG request line is kept, with the key replaced."""
    ct, _ = _client(tmp_path, _DATA_ROUTES)
    ct.get_data("imports/hs", start="2024-01")  # registers the key with the filter
    log = logging.getLogger("urllib3.connectionpool")
    with caplog.at_level(logging.DEBUG, logger="urllib3.connectionpool"):
        log.debug(
            '%s://%s "GET %s HTTP/1.1" 200',
            "https",
            "api.census.gov",
            f"/data?get=X&key={_KEY}",
        )
        log.debug("Starting new HTTPS connection (%d): %s:%s", 1, "api.census.gov", 443)
    assert _KEY not in caplog.text
    assert "key=***" in caplog.text
    assert "Starting new HTTPS connection (1)" in caplog.text


def test_cache_serves_repeat_calls(tmp_path: Path) -> None:
    """A fresh cached payload is reused; an expired one is refetched."""
    ct, session = _client(tmp_path, _DATA_ROUTES, cache=True)
    ct.get_data("imports/hs", start="2024-01")
    ct.get_data("imports/hs", start="2024-01")
    assert len(session.calls) == 1
    files = list((tmp_path / "cache").iterdir())
    assert len(files) == 1
    assert _KEY not in files[0].read_text("utf-8")
    ct.cache_ttl_seconds = 0.0
    ct.get_data("imports/hs", start="2024-01")
    assert len(session.calls) == 2


def test_throttle_sleeps_between_requests(monkeypatch: pytest.MonkeyPatch) -> None:
    """The throttle waits for the shortfall, and is a no-op when disabled."""
    slept: list[float] = []
    monkeypatch.setattr(time, "sleep", slept.append)
    ct = CensusTrade(api_key=_KEY, cache_dir="", requests_per_second=1.0)
    ct._last_request_monotonic = time.monotonic()
    ct._throttle()
    assert slept
    assert 0 < slept[0] <= 1.0
    CensusTrade(api_key=_KEY, cache_dir="", requests_per_second=None)._throttle()
    assert len(slept) == 1


def test_default_cache_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """With no cache_dir, responses are cached under ~/.cache/census_trade."""
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    ct = CensusTrade(api_key=_KEY)
    assert ct.cache_dir == tmp_path / ".cache" / "census_trade"
    assert ct.cache_dir.is_dir()


# --------------------------------------------------------------------------- #
# Transformations
# --------------------------------------------------------------------------- #
def test_drop_aggregates() -> None:
    """Totals, groupings and lettered regions are dropped; countries kept."""
    frame = pd.DataFrame({"CTY_CODE": ["-", "0003", "1XXX", "1220", "5520"]})
    assert list(drop_aggregates(frame)["CTY_CODE"]) == ["1220", "5520"]
    with pytest.raises(KeyError, match="CTY_CODE"):
        drop_aggregates(pd.DataFrame({"x": [1]}))


def test_add_freight_metrics(tmp_path: Path) -> None:
    """Freight measures are computed, with NaN where weight is zero."""
    ct, _ = _client(tmp_path, _DATA_ROUTES)
    frame = add_freight_metrics(ct.get_data("imports/hs", start="2024-01"))
    viet = frame[frame["CTY_CODE"] == "5520"].iloc[0]
    assert viet["vessel_fob_per_kg"] == pytest.approx(2000 / 400)
    assert viet["vessel_cif_per_kg"] == pytest.approx((2000 + 40) / 400)
    assert viet["vessel_charge_share"] == pytest.approx(40 / 2000)
    assert viet["container_charge_per_kg"] == pytest.approx(20 / 200)
    assert viet["container_charge_share"] == pytest.approx(20 / 1000)
    assert viet["container_value_share"] == pytest.approx(1000 / 2000)
    zero = add_freight_metrics(pd.DataFrame({"CNT_CHA_MO": [5.0], "CNT_WGT_MO": [0.0]}))
    assert zero["container_charge_per_kg"].isna().all()
    assert "vessel_fob_per_kg" not in zero.columns


# --------------------------------------------------------------------------- #
# Writers and CLI
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("writer", ["to_csv", "to_excel", "to_parquet", "to_json"])
def test_writers(tmp_path: Path, writer: str) -> None:
    """Each writer creates its file."""
    ct, _ = _client(tmp_path, _DATA_ROUTES)
    suffix = {
        "to_csv": "csv",
        "to_excel": "xlsx",
        "to_parquet": "parquet",
        "to_json": "json",
    }
    out = getattr(ct, writer)(
        tmp_path / f"x.{suffix[writer]}", "imports/hs", start="2024-01"
    )
    assert out.exists()
    assert out.stat().st_size > 0


def _cli(tmp_path: Path) -> core._Cli:
    """Return a CLI facade wired to the fake API."""
    cli = core._Cli.__new__(core._Cli)
    cli._ct, _ = _client(tmp_path, _DATA_ROUTES)
    return cli


def test_cli_listing(tmp_path: Path) -> None:
    """Listing commands render text."""
    cli = _cli(tmp_path)
    assert "imports/hs" in fire.Fire(cli, command=["endpoints"])
    assert "GEN_VAL_MO" in fire.Fire(cli, command=["variables", "imports/hs"])
    text = fire.Fire(
        cli,
        command=["get-data", "imports/hs", "--start", "2024-01", "--countries-only"],
    )
    assert "VIETNAM" in text
    assert "NORTH AMERICA" not in text


def test_cli_bare_year_end_covers_the_whole_year(tmp_path: Path) -> None:
    """``--end 2024`` (an int after Fire's parsing) runs through 2024-12."""
    ct, session = _client(tmp_path, _DATA_ROUTES)
    cli = core._Cli.__new__(core._Cli)
    cli._ct = ct
    fire.Fire(
        cli, command=["get-data", "imports/hs", "--start", "2023", "--end", "2024"]
    )
    assert [dict(p)["time"] for _, p in session.calls] == [
        "from 2023-01 to 2023-12",
        "from 2024-01 to 2024-12",
    ]


def test_cli_writers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Writers report the file; bare names go to outputs/."""
    monkeypatch.chdir(tmp_path)
    cli = _cli(tmp_path)
    status = fire.Fire(
        cli,
        command=[
            "to-csv",
            "coffee.csv",
            "--endpoint",
            "imports/hs",
            "--commodity",
            "090111",
            "--start",
            "2024-01",
        ],
    )
    assert "outputs" in status
    assert (tmp_path / "outputs" / "coffee.csv").exists()
    target = tmp_path / "sub" / "coffee.parquet"
    target.parent.mkdir()
    status = fire.Fire(
        cli,
        command=[
            "to-parquet",
            str(target),
            "--endpoint",
            "imports/hs",
            "--start",
            "2024-01",
        ],
    )
    assert target.exists()


def test_main_reports_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Expected errors exit with code 1 and a one-line message."""
    monkeypatch.delenv("CENSUS_API_KEY", raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(
        "sys.argv", ["census-trade", "get-data", "imports/hs", "--start", "2024-01"]
    )
    with pytest.raises(SystemExit) as info:
        core.main()
    assert info.value.code == 1
    assert "CENSUS_API_KEY" in capsys.readouterr().err


class _Recorder:
    """Stand-in client that records the keyword arguments the CLI passes on."""

    def __init__(self, calls: list[dict[str, object]]) -> None:
        """Keep the list that each call is appended to."""
        self.calls = calls

    def get_data(self, endpoint: str, **kwargs: object) -> pd.DataFrame:
        """Record the call and return an empty frame."""
        self.calls.append({"endpoint": endpoint, **kwargs})
        return pd.DataFrame()

    def to_csv(self, path: str, endpoint: str, **kwargs: object) -> str:
        """Record the call and return the path."""
        self.calls.append({"endpoint": endpoint, **kwargs})
        return path


def _recording_cli(calls: list[dict[str, object]]) -> core._Cli:
    """Return a CLI facade whose client records each call's keyword arguments."""
    cli = core._Cli.__new__(core._Cli)
    cli._ct = _Recorder(calls)  # type: ignore[assignment]
    return cli


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        # An end-use code made only of zeros would otherwise become the int 0.
        (["get-data", "imports/enduse", "--commodity", "00000"], "00000"),
        (["get-data", "imports/hs", "--commodity", "090111"], "090111"),
        # The --flag=value form.
        (["get-data", "imports/enduse", "--commodity=00000"], "00000"),
        # The flag before the positional endpoint.
        (["get-data", "--commodity", "00000", "imports/enduse"], "00000"),
        # Positionally: endpoint, variables, commodity.
        (["get-data", "imports/enduse", "GEN_VAL_MO", "00000"], "00000"),
        # A comma list would otherwise become a tuple of ints.
        (["get-data", "imports/hs", "--commodity", "2709,2710"], "2709,2710"),
        (["get-data", "imports/hs", "--commodity", "0901,0902"], "0901,0902"),
        # A value already quoted for Fire keeps working.
        (["get-data", "imports/hs", "--commodity", '"090111"'], "090111"),
    ],
)
def test_cli_keeps_commodity_codes_as_text(command: list[str], expected: str) -> None:
    """Commodity codes reach the client exactly as typed."""
    calls: list[dict[str, object]] = []
    core._keep_codes_as_text()
    fire.Fire(_recording_cli(calls), command=command)
    assert calls[-1]["commodity"] == expected


def test_cli_keeps_country_codes_and_writer_codes_as_text(tmp_path: Path) -> None:
    """Country codes and the writers' codes keep their leading zeros too."""
    calls: list[dict[str, object]] = []
    core._keep_codes_as_text()
    cli = _recording_cli(calls)
    fire.Fire(cli, command=["get-data", "imports/hs", "--country", "0003"])
    assert calls[-1]["country"] == "0003"
    fire.Fire(
        cli,
        command=[
            "to-csv",
            str(tmp_path / "out.csv"),
            "--endpoint",
            "imports/enduse",
            "--commodity",
            "00000",
            "--country=2010,5700",
        ],
    )
    written = calls[-1]
    assert (written["commodity"], written["country"]) == ("00000", "2010,5700")


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("00000", "00000"),
        ('"0901"', "0901"),
        ("'0901'", "0901"),
        ("\"0901'", "\"0901'"),
        ('"', '"'),
        ("", ""),
    ],
)
def test_code_text_drops_one_pair_of_quotes(text: str, expected: str) -> None:
    """Only a matching pair of quotes around the whole value is removed."""
    assert core._code_text(text) == expected


def test_every_command_with_codes_keeps_them_as_text() -> None:
    """Each command taking a code parameter gets the text parse function."""
    core._keep_codes_as_text()
    for name in ("get_data", "to_csv", "to_parquet"):
        named = fire.decorators.GetParseFns(getattr(core._Cli, name))["named"]
        assert named == dict.fromkeys(core._CODE_PARAMS, core._code_text)
    assert not fire.decorators.GetParseFns(core._Cli.variables)["named"]


def test_main_keeps_codes_as_text(monkeypatch: pytest.MonkeyPatch) -> None:
    """The console entry point applies the code handling itself."""
    calls: list[dict[str, object]] = []
    monkeypatch.setattr(core, "CensusTrade", lambda: _Recorder(calls))
    monkeypatch.setattr(
        "sys.argv",
        [
            "census-trade",
            "--log-level",
            "WARNING",
            "get-data",
            "--commodity",
            "00000",
            "imports/enduse",
            "--country=0003",
        ],
    )
    core.main()
    assert calls[-1]["commodity"] == "00000"
    assert calls[-1]["country"] == "0003"


# --------------------------------------------------------------------------- #
# Logging
# --------------------------------------------------------------------------- #
@pytest.fixture(autouse=True)
def _reset_package_logger() -> Iterator[None]:
    """Undo any CLI logging setup a test made, so tests stay independent."""
    yield
    log = logging.getLogger("census_trade")
    for handler in list(log.handlers):
        if getattr(handler, core._CLI_HANDLER_FLAG, False):
            log.removeHandler(handler)
            handler.close()
    log.setLevel(logging.NOTSET)


def test_request_logs_without_the_key(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Request, status and per-request lines are logged, and the key never is."""
    ct, _ = _client(tmp_path, _DATA_ROUTES)
    with caplog.at_level(logging.DEBUG, logger="census_trade"):
        ct.get_data("imports/hs", commodity="090111", start="2024-01")
    assert "GET imports/hs get=CTY_CODE" in caplog.text
    assert "HTTP 200 for imports/hs" in caplog.text
    assert "imports/hs: request 1 of 1 (from 2024-01 to 2024-01), 2 rows" in caplog.text
    assert _KEY not in caplog.text
    assert "key=" not in caplog.text


def test_cache_hit_and_expiry_are_logged(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A response served from the disk cache says so, as does an expired one."""
    ct, _ = _client(tmp_path, _DATA_ROUTES, cache=True)
    ct.get_data("imports/hs", start="2024-01")
    with caplog.at_level(logging.DEBUG, logger="census_trade"):
        ct.get_data("imports/hs", start="2024-01")
        ct.cache_ttl_seconds = 0.0
        ct.get_data("imports/hs", start="2024-01")
    assert "Cache hit: imports/hs" in caplog.text
    assert "Cache expired: imports/hs" in caplog.text


def test_throttle_sleep_is_logged(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A throttle wait is reported at DEBUG."""
    monkeypatch.setattr(time, "sleep", lambda _s: None)
    ct = CensusTrade(api_key=_KEY, cache_dir="", requests_per_second=1.0)
    ct._last_request_monotonic = time.monotonic()
    with caplog.at_level(logging.DEBUG, logger="census_trade"):
        ct._throttle()
    assert "Throttling: sleeping" in caplog.text


def test_urllib3_logs_are_redacted_by_pattern(caplog: pytest.LogCaptureFixture) -> None:
    """A key in a logged URL is masked even before any client registered it."""
    canary = "unregistered-canary-456"
    log = logging.getLogger("urllib3.connectionpool")
    with caplog.at_level(logging.DEBUG, logger="urllib3.connectionpool"):
        log.debug('"GET /data?get=X&key=%s&time=2024 HTTP/1.1" 200', canary)
    assert canary not in caplog.text
    assert "key=***&time=2024" in caplog.text


def test_urllib3_retry_logs_are_redacted(caplog: pytest.LogCaptureFixture) -> None:
    """urllib3's retry logger, which prints the full URL, is masked too."""
    canary = "retry-canary-321"
    log = logging.getLogger("urllib3.util.retry")
    with caplog.at_level(logging.DEBUG, logger="urllib3.util.retry"):
        log.debug(
            "Incremented Retry for (url='/data?get=X&key=%s'): Retry(total=2)", canary
        )
    assert canary not in caplog.text
    assert "key=***" in caplog.text


def test_redaction_masks_registered_key_outside_urls(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A key registered at construction is masked even outside a query string."""
    canary = "plain-text-canary-789"
    CensusTrade(api_key=canary, cache_dir="")
    with caplog.at_level(logging.DEBUG, logger="census_trade"):
        logging.getLogger("census_trade").debug("oops, key was %s", canary)
    assert canary not in caplog.text
    assert "oops, key was ***" in caplog.text


def test_short_keys_are_not_registered() -> None:
    """A tiny key is not masked as plain text, which would mangle other words."""
    CensusTrade(api_key="k", cache_dir="")
    assert "k" not in core._REDACT_FILTER.secrets


def test_get_data_and_writer_log_summaries(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """get_data reports rows and requests at INFO; a writer reports its file."""
    ct, _ = _client(tmp_path, _DATA_ROUTES)
    out = tmp_path / "coffee.csv"
    with caplog.at_level(logging.INFO, logger="census_trade"):
        ct.to_csv(out, "imports/hs", start="2023-12", end="2024-01")
    assert "Fetched 5 rows from imports/hs in 2 request(s)" in caplog.text
    assert f"Wrote 5 rows to {out}" in caplog.text


def test_configure_logging_rejects_unknown_level() -> None:
    """A misspelled level is a clear error, not a silent default."""
    with pytest.raises(ValueError, match="log_level must be one of"):
        core._configure_logging("loud")


def test_configure_logging_does_not_stack_handlers() -> None:
    """Reconfiguring replaces the CLI handlers instead of adding more."""
    core._configure_logging("INFO")
    core._configure_logging("DEBUG")
    log = logging.getLogger("census_trade")
    ours = [h for h in log.handlers if getattr(h, core._CLI_HANDLER_FLAG, False)]
    assert len(ours) == 1
    assert log.level == logging.DEBUG


def test_configure_logging_console_goes_to_stderr(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Console log lines go to stderr so stdout stays pipeable."""
    core._configure_logging("INFO")
    logging.getLogger("census_trade").info("hello from the log")
    captured = capsys.readouterr()
    assert "hello from the log" in captured.err
    assert "hello from the log" not in captured.out


def test_configure_logging_file_gets_debug(tmp_path: Path) -> None:
    """The log file records DEBUG lines even when the console is quieter."""
    log_file = tmp_path / "run.log"
    core._configure_logging("WARNING", str(log_file))
    logging.getLogger("census_trade").debug("detail for the file")
    text = log_file.read_text(encoding="utf-8")
    assert "census_trade - DEBUG - detail for the file" in text


def _fail() -> None:
    """Raise an error, so a test can log a real traceback."""
    msg = "boom"
    raise RuntimeError(msg)


def test_log_file_tracebacks_have_no_color(tmp_path: Path) -> None:
    """A traceback in the log file is plain text, even when the console colors it."""
    log_file = tmp_path / "run.log"
    core._configure_logging("DEBUG", str(log_file))
    log = logging.getLogger("census_trade")
    for handler in log.handlers:
        if isinstance(handler.formatter, colorlog.ColoredFormatter):
            handler.formatter.force_color = True
    try:
        _fail()
    except RuntimeError as exc:
        log.debug("it failed", exc_info=exc)
    text = log_file.read_text(encoding="utf-8")
    assert "RuntimeError: boom" in text
    assert "\x1b[" not in text


@pytest.mark.parametrize(
    "command",
    [
        ["--log-level", "info", "endpoints"],
        ["endpoints", "--log-level", "info"],
    ],
)
def test_cli_log_level_flag(
    command: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """--log-level works before or after the subcommand."""
    # The real constructor builds a default client; keep its cache out of ~.
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    out = fire.Fire(core._Cli, command=command)
    assert "imports/hs" in out
    assert logging.getLogger("census_trade").level == logging.INFO
    # Log lines (none at INFO for endpoints) never land on stdout.
    assert "INFO" not in capsys.readouterr().out


def test_main_writes_traceback_to_log_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On an expected error the log file keeps the full traceback."""
    log_file = tmp_path / "census.log"
    monkeypatch.delenv("CENSUS_API_KEY", raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(
        sys,
        "argv",
        ["census-trade", "--log-file", str(log_file), "get-data", "imports/hs"],
    )
    with pytest.raises(SystemExit):
        core.main()
    text = log_file.read_text(encoding="utf-8")
    assert "Command failed" in text
    assert "Traceback" in text


def test_version_matches_citation() -> None:
    """The pyproject and CITATION.cff versions agree."""
    root = Path(__file__).resolve().parents[1]
    pyproject = (root / "pyproject.toml").read_text("utf-8")
    citation = (root / "CITATION.cff").read_text("utf-8")
    version = next(
        line.split('"')[1]
        for line in pyproject.splitlines()
        if line.startswith("version = ")
    )
    assert f'version: "{version}"' in citation
