"""Unit tests for :mod:`census_trade`.

The tests never touch the network. A fake ``requests`` session serves canned
Census payloads (an array of arrays with a header row, as the API returns), so
every code path below :meth:`CensusTrade._request` runs for real.
"""

from __future__ import annotations

import json
import logging
import time
from pathlib import Path

import fire
import pandas as pd
import pytest
import requests

from census_trade import CensusTrade, add_freight_metrics, core, drop_aggregates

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
    ct.get_data(
        "exports/hs",
        variables="CTY_CODE, ALL_VAL_MO",
        country=5520,  # type: ignore[arg-type]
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

    ct = CensusTrade(api_key=_KEY, cache_dir="", session=_Broken())  # type: ignore[arg-type]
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
