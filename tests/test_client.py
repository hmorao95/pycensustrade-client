"""
This module tests :mod:`census_trade.client`: the sync client, key handling and logging.

The tests never touch the network. A fake ``requests`` session serves canned
Census payloads (an array of arrays with a header row, as the API returns), so
every code path below :meth:`CensusTrade._request` runs for real.
"""

from __future__ import annotations  # For postponed evaluation of annotations

import logging  # For capturing log lines at DEBUG and INFO
import time  # For patching out throttle sleeps
from typing import TYPE_CHECKING  # For imports needed only by the type checker

import pandas as pd  # For timestamps, dtype checks and frame comparison
import pytest  # For monkeypatching, log capture and raises
import requests  # For a real session and connection errors
from openpyxl import load_workbook  # For reading back the Excel workbook

from census_trade import CensusTrade  # For the client under test
from census_trade.client import _USER_AGENT, _redact  # For the User-Agent and redaction
from census_trade.endpoints import _ENDPOINTS  # For the endpoint table
from tests.conftest import (
    _DATA_ROUTES,  # For the canned data routes
    _KEY,  # For the test key
    _client,  # For a client on the fake API
    _FakeResponse,  # For canned answers
    _FakeSession,  # For an empty fake session
)

if TYPE_CHECKING:
    from pathlib import Path  # For the temporary file paths


def test_get_data_year_alone_is_the_whole_year(tmp_path: Path) -> None:
    """This function checks that ``start="2024"`` without an end requests January through December."""
    ct, session = _client(_DATA_ROUTES)
    ct.get_data("imports/hs", start="2024")
    assert [dict(p)["time"] for _, p in session.calls] == ["from 2024-01 to 2024-12"]


def test_redact() -> None:
    """This function checks that the key is replaced; text without a secret is unchanged."""
    assert _redact(f"url?key={_KEY}&x=1", _KEY) == "url?key=***&x=1"
    assert _redact("plain", None) == "plain"


# --------------------------------------------------------------------------- #
# Client
# --------------------------------------------------------------------------- #
def test_endpoints_table() -> None:
    """This function checks that there are six endpoints, each with its code variable."""
    table = CensusTrade.endpoints()
    assert len(table) == 6
    assert (
        table.set_index("endpoint").loc["exports/hs", "code_variable"] == "E_COMMODITY"
    )


def test_variables_are_public_and_sorted(tmp_path: Path) -> None:
    """This function checks that variable metadata needs no key and skips geography clauses."""
    ct, session = _client(_DATA_ROUTES)
    ct.api_key = None
    table = ct.variables("/imports/hs/")
    assert list(table["name"]) == ["CTY_CODE", "GEN_VAL_MO"]
    assert session.calls == [("imports/hs/variables.json", [])]


def test_unknown_endpoint() -> None:
    """This function checks that an unsupported endpoint is rejected before any request."""
    with pytest.raises(ValueError, match="Unknown endpoint"):
        CensusTrade(api_key=_KEY).get_data("imports/sitc")


def test_get_data_stacks_years_and_converts(tmp_path: Path) -> None:
    """This function checks that two yearly requests are stacked, numbers converted, dates parsed."""
    ct, session = _client(_DATA_ROUTES)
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
    """This function checks that groupings and totals are dropped on request."""
    ct, _ = _client(_DATA_ROUTES)
    frame = ct.get_data(
        "imports/hs", start="2023-12", end="2024-01", countries_only=True
    )
    assert set(frame["CTY_CODE"]) == {"5520"}


def test_get_data_variables_country_and_predicates(tmp_path: Path) -> None:
    """This function checks that custom variables, a partner code and raw predicates reach the request."""
    ct, session = _client(_DATA_ROUTES)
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
    """This function checks that HS endpoints add quantities; exports use export fields."""
    assert "GEN_QY1_MO" in CensusTrade._default_variables("imports/hs")
    assert "GEN_QY1_MO" not in CensusTrade._default_variables("imports/naics")
    assert "QTY_1_MO" in CensusTrade._default_variables("exports/hs")
    assert "ALL_VAL_MO" in CensusTrade._default_variables("exports/enduse")
    # The commodity code is always requested: the API echoes only predicates.
    for name, (code, _) in _ENDPOINTS.items():
        assert CensusTrade._default_variables(name)[-1] == code


def test_no_rows_gives_an_empty_frame(tmp_path: Path) -> None:
    """This function checks that HTTP 204 (no data) yields an empty frame with the requested columns."""
    ct, _ = _client({})
    frame = ct.get_data("imports/hs", variables=["GEN_VAL_MO"], start="2020-01")
    assert frame.empty
    assert list(frame.columns) == ["date", "GEN_VAL_MO", "time"]


def test_missing_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """This function checks that a data query without a key explains how to get one."""
    monkeypatch.delenv("CENSUS_API_KEY", raising=False)
    ct = CensusTrade(session=_FakeSession({}))  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="CENSUS_API_KEY"):
        ct.get_data("imports/hs", start="2024-01")


def test_key_from_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """This function checks that the key is read from the environment and hidden from repr."""
    monkeypatch.setenv("CENSUS_API_KEY", _KEY)
    ct = CensusTrade()
    assert ct.api_key == _KEY
    assert _KEY not in repr(ct)
    assert "api_key=set" in repr(ct)
    assert isinstance(ct.session, requests.Session)
    assert ct.user_agent == _USER_AGENT


def test_empty_key_falls_back_to_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """This function checks that ``api_key=""`` reads ``CENSUS_API_KEY``, as ``None`` does."""
    monkeypatch.setenv("CENSUS_API_KEY", _KEY)
    assert CensusTrade(api_key="").api_key == _KEY
    monkeypatch.delenv("CENSUS_API_KEY")
    assert repr(CensusTrade(api_key="")) == "CensusTrade(api_key=missing)"


def test_repr_says_only_whether_a_key_is_set(monkeypatch: pytest.MonkeyPatch) -> None:
    """This function checks that the repr names the class and the key's presence, nothing else."""
    monkeypatch.delenv("CENSUS_API_KEY", raising=False)
    assert repr(CensusTrade(api_key=_KEY)) == "CensusTrade(api_key=set)"
    assert repr(CensusTrade()) == "CensusTrade(api_key=missing)"


def test_user_agent_on_a_callers_session() -> None:
    """This function checks that a caller's session keeps its own User-Agent; one without gets the package's."""
    ct, session = _client(_DATA_ROUTES)
    ct.variables("imports/hs")
    session.headers["User-Agent"] = "someone-else/1.0"
    ct.variables("imports/hs")
    assert session.sent_headers == [{"User-Agent": _USER_AGENT}, {}]


def test_own_session_sends_the_user_agent() -> None:
    """This function checks that a session the client made sends the package User-Agent, not requests' own."""
    ct = CensusTrade(api_key=_KEY)
    sent: list[object] = []

    def get(url: str, **kwargs: object) -> _FakeResponse:
        sent.append(kwargs.get("headers"))
        return _DATA_ROUTES["imports/hs/variables.json", "*"]

    ct.session.get = get  # type: ignore[method-assign,assignment]
    ct.variables("imports/hs")
    assert sent == [{"User-Agent": _USER_AGENT}]


def test_key_assigned_later_is_masked(caplog: pytest.LogCaptureFixture) -> None:
    """This function checks that a key set on the attribute after construction is masked in logs too."""
    ct = CensusTrade(api_key=None)
    canary = "assigned-later-canary-246"
    ct.api_key = canary
    assert ct.api_key == canary
    with caplog.at_level(logging.DEBUG, logger="census_trade"):
        logging.getLogger("census_trade").debug("key is %s", canary)
    assert canary not in caplog.text
    assert "key is ***" in caplog.text


def test_error_status_without_a_body_means_no_rows() -> None:
    """This function checks that an empty answer is "no rows" whatever its status, as before."""
    ct, _ = _client({("imports/hs", "*"): _FakeResponse(404, "")})
    frame = ct.get_data("imports/hs", variables=["GEN_VAL_MO"], start="2024-01")
    assert frame.empty


def test_own_session_is_closed() -> None:
    """This function checks that a session the client made is closed with it; a caller's is not."""
    with CensusTrade(api_key=_KEY) as ct:
        own = ct.session
        closed: list[bool] = []
        own.close = lambda: closed.append(True)  # type: ignore[method-assign]
    assert closed == [True]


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
    """This function checks that API errors become RuntimeError with the key removed."""
    ct, _ = _client({("imports/hs", "*"): response})
    with pytest.raises(RuntimeError, match=match) as info:
        ct.get_data("imports/hs", start="2024-01")
    assert _KEY not in str(info.value)


def test_network_failure_never_reveals_the_key(tmp_path: Path) -> None:
    """This function checks that a requests exception carrying the URL is re-raised without the key."""

    class _Broken:
        headers: dict[str, str] = {}  # ruff: ignore[mutable-class-default] - read only

        @staticmethod
        def get(
            url: str,
            params: list[tuple[str, str]],
            timeout: float,  # ruff: ignore[unused-static-method-parameter] - mirrors requests
            headers: dict[str, str],  # ruff: ignore[unused-static-method-parameter] - mirrors requests
        ) -> None:
            msg = f"failed: {url}?key={dict(params)['key']}"
            raise requests.ConnectionError(msg)

    # max_retries=0: this checks the first failure (see test_retries.py).
    ct = CensusTrade(api_key=_KEY, session=_Broken(), max_retries=0)  # type: ignore[arg-type]
    with pytest.raises(RuntimeError, match="failed") as info:
        ct.get_data("imports/hs", start="2024-01")
    assert _KEY not in str(info.value)
    assert info.value.__cause__ is None


def test_urllib3_logs_never_reveal_the_key(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """This function checks that urllib3's DEBUG request line is kept, with the key replaced."""
    ct, _ = _client(_DATA_ROUTES)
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


def test_repeat_calls_always_hit_the_api(tmp_path: Path) -> None:
    """This function checks that nothing is stored between calls: each call requests again, writing no file."""
    ct, session = _client(_DATA_ROUTES)
    first = ct.get_data("imports/hs", start="2024-01")
    second = ct.get_data("imports/hs", start="2024-01")
    assert len(session.calls) == 2
    pd.testing.assert_frame_equal(first, second)
    assert not any(tmp_path.iterdir())


def test_throttle_sleeps_between_requests(
    monkeypatch: pytest.MonkeyPatch, provider_limit: object
) -> None:
    """This function checks that the throttle waits for the shortfall; None does not turn it off."""
    slept: list[float] = []
    monkeypatch.setattr(time, "sleep", slept.append)
    ct = CensusTrade(api_key=_KEY, requests_per_second=None)
    ct._throttle.wait()
    assert slept == []  # the first request never waits
    ct._throttle.wait()
    assert len(slept) == 1
    assert 0 < slept[0] <= 1.0


# --------------------------------------------------------------------------- #
# Writers and CLI
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("writer", ["to_csv", "to_excel", "to_parquet", "to_json"])
def test_writers(tmp_path: Path, writer: str) -> None:
    """This function checks that each writer creates its file."""
    ct, _ = _client(_DATA_ROUTES)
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


def test_to_excel_keeps_formula_text_as_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """This function checks that text starting with ``=``, in a cell or a header, is stored as text."""
    ct, _ = _client(_DATA_ROUTES)
    payload = '=HYPERLINK("http://x","y")'
    frame = pd.DataFrame({"CTY_NAME": [payload], "=1+1": ["a"]})
    monkeypatch.setattr(ct, "_get_frame", lambda *_a, **_k: frame)
    out = ct.to_excel(tmp_path / "x.xlsx", "imports/hs", start="2024-01")
    book = load_workbook(out)
    assert book.sheetnames == ["Sheet1"]  # pandas' default sheet name, as before
    sheet = book.active
    assert sheet is not None
    header, value, text = sheet["A1"], sheet["A2"], sheet["B1"]
    assert (header.value, header.data_type) == ("CTY_NAME", "s")
    assert (value.value, value.data_type) == (payload, "s")
    assert (text.value, text.data_type) == ("=1+1", "s")


@pytest.mark.parametrize("name", ["x.xls", "x.csv", "x"])
def test_to_excel_refuses_non_excel_suffixes(tmp_path: Path, name: str) -> None:
    """This function checks that a suffix pandas has no Excel writer for raises, as pandas did."""
    ct, _ = _client(_DATA_ROUTES)
    with pytest.raises(ValueError, match="No engine for filetype"):
        ct.to_excel(tmp_path / name, "imports/hs", start="2024-01")
    assert not (tmp_path / name).exists()


def test_request_logs_without_the_key(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """This function checks that request, status and per-request lines are logged, and the key never is."""
    ct, _ = _client(_DATA_ROUTES)
    with caplog.at_level(logging.DEBUG, logger="census_trade"):
        ct.get_data("imports/hs", commodity="090111", start="2024-01")
    assert "GET imports/hs get=CTY_CODE" in caplog.text
    assert "HTTP 200 for imports/hs" in caplog.text
    assert "imports/hs: request 1 of 1 (from 2024-01 to 2024-01), 2 rows" in caplog.text
    assert _KEY not in caplog.text
    assert "key=" not in caplog.text


def test_throttle_sleep_is_logged(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """This function checks that a throttle wait is reported at DEBUG."""
    monkeypatch.setattr(time, "sleep", lambda _s: None)
    ct = CensusTrade(api_key=_KEY, requests_per_second=1.0)
    ct._throttle.wait()
    with caplog.at_level(logging.DEBUG, logger="census_trade"):
        ct._throttle.wait()
    assert "Throttling: sleeping" in caplog.text


def test_urllib3_logs_are_redacted_by_pattern(caplog: pytest.LogCaptureFixture) -> None:
    """This function checks that a key in a logged URL is masked even before any client registered it."""
    canary = "unregistered-canary-456"
    log = logging.getLogger("urllib3.connectionpool")
    with caplog.at_level(logging.DEBUG, logger="urllib3.connectionpool"):
        log.debug('"GET /data?get=X&key=%s&time=2024 HTTP/1.1" 200', canary)
    assert canary not in caplog.text
    assert "key=***&time=2024" in caplog.text


def test_urllib3_retry_logs_are_redacted(caplog: pytest.LogCaptureFixture) -> None:
    """This function checks that urllib3's retry logger, which prints the full URL, is masked too."""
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
    """This function checks that a key registered at construction is masked even outside a query string."""
    canary = "plain-text-canary-789"
    CensusTrade(api_key=canary)
    with caplog.at_level(logging.DEBUG, logger="census_trade"):
        logging.getLogger("census_trade").debug("oops, key was %s", canary)
    assert canary not in caplog.text
    assert "oops, key was ***" in caplog.text


def test_short_keys_are_not_registered(caplog: pytest.LogCaptureFixture) -> None:
    """This function checks that a tiny key is not masked as plain text, which would mangle other words."""
    CensusTrade(api_key="k")
    with caplog.at_level(logging.DEBUG, logger="census_trade"):
        logging.getLogger("census_trade").debug("keep k and kilo as they are")
    assert "keep k and kilo as they are" in caplog.text


def test_get_data_and_writer_log_summaries(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """This function checks that get_data reports rows and requests at INFO; a writer reports its file."""
    ct, _ = _client(_DATA_ROUTES)
    out = tmp_path / "coffee.csv"
    with caplog.at_level(logging.INFO, logger="census_trade"):
        ct.to_csv(out, "imports/hs", start="2023-12", end="2024-01")
    assert "Fetched 5 rows from imports/hs in 2 request(s)" in caplog.text
    assert f"Wrote 5 rows to {out}" in caplog.text
