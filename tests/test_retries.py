"""Tests for the retry policy of :class:`CensusTrade` and :class:`AsyncCensusTrade`.

No network: the sync client gets a fake session that plays back a script of
answers (statuses or exceptions), the async client an ``httpx.MockTransport``
doing the same. Sleeps are patched out and recorded, and wrapkit's jitter is
pinned to 1.0, so the waits can be asserted exactly. The request-limit tests at
the end keep the real limit (the ``provider_limit`` fixture). The disk cache is either off or
in ``tmp_path``, never the home directory.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import TYPE_CHECKING

import httpx
import pytest
import requests
import wrapkit.http

from census_trade import AsyncCensusTrade, CensusTrade, RateLimitError, core

if TYPE_CHECKING:
    from pathlib import Path

_KEY = "SECRET-RETRY-KEY-456"
_ROWS = [["GEN_VAL_MO", "time"], ["100", "2024-01"]]


class _FakeResponse:
    """Minimal stand-in for :class:`requests.Response`."""

    def __init__(self, status: int, retry_after: str | None = None) -> None:
        """Serve the canned rows on 200, a short error text otherwise."""
        self.status_code = status
        self.text = json.dumps(_ROWS) if status == 200 else f"error {status}"
        self.headers = {"Retry-After": retry_after} if retry_after else {}

    def json(self) -> object:
        """Decode the body like ``requests`` does."""
        return json.loads(self.text)


class _ScriptedSession:
    """Answer successive GETs from a script, then 200 once it runs out."""

    def __init__(self, *script: int | tuple[int, str] | Exception) -> None:
        """Keep the script and count the calls."""
        self.script = list(script)
        self.calls = 0

    def get(self, *_args: object, **_kwargs: object) -> _FakeResponse:
        """Play the next step of the script."""
        self.calls += 1
        step = self.script.pop(0) if self.script else 200
        if isinstance(step, Exception):
            raise step
        if isinstance(step, tuple):
            return _FakeResponse(*step)
        return _FakeResponse(step)


@pytest.fixture
def slept(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Record sync and async sleeps instead of sleeping; pin the jitter to 1."""
    waits: list[float] = []
    real_sleep = asyncio.sleep

    async def asleep(seconds: float) -> None:
        """Record an async wait instead of waiting."""
        waits.append(seconds)
        await real_sleep(0)

    monkeypatch.setattr(time, "sleep", waits.append)
    monkeypatch.setattr(asyncio, "sleep", asleep)
    monkeypatch.setattr(wrapkit.http, "_jitter", lambda: 1.0)
    return waits


def _sync(
    *script: int | tuple[int, str] | Exception, cache_dir: object = "", **kwargs: object
) -> tuple[CensusTrade, _ScriptedSession]:
    """A sync client on a scripted session (no throttle unless asked)."""
    session = _ScriptedSession(*script)
    options: dict[str, object] = {"requests_per_second": None, **kwargs}
    ct = CensusTrade(
        api_key=_KEY,
        cache_dir=cache_dir,  # type: ignore[arg-type]
        session=session,  # type: ignore[arg-type]
        **options,  # type: ignore[arg-type]
    )
    return ct, session


def _async(
    *script: int | tuple[int, str] | Exception, **kwargs: object
) -> tuple[AsyncCensusTrade, list[httpx.Request]]:
    """An async client on a scripted mock transport (no throttle, no cache)."""
    steps = list(script)
    seen: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        step = steps.pop(0) if steps else 200
        if isinstance(step, Exception):
            raise step
        status, retry_after = step if isinstance(step, tuple) else (step, None)
        headers = {"Retry-After": retry_after} if retry_after else {}
        if status == 200:
            return httpx.Response(200, json=_ROWS)
        return httpx.Response(status, text=f"error {status}", headers=headers)

    options: dict[str, object] = {
        "cache_dir": "",
        "requests_per_second": None,
        **kwargs,
    }
    client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    ct = AsyncCensusTrade(api_key=_KEY, client=client, **options)  # type: ignore[arg-type]
    return ct, seen


def _fetch_async(ct: AsyncCensusTrade) -> object:
    """Run one async query and close the client."""

    async def main() -> object:
        """Fetch inside the client's context."""
        async with ct:
            return await ct.get_data("imports/hs", start="2024-01")

    return asyncio.run(main())


# --------------------------------------------------------------------------- #
# Sync client
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("status", [429, 500, 502, 503, 504])
def test_transient_status_then_success(slept: list[float], status: int) -> None:
    """A transient status is retried with 1s, 2s backoff until it succeeds."""
    ct, session = _sync(status, status)
    frame = ct.get_data("imports/hs", start="2024-01")
    assert frame["GEN_VAL_MO"].tolist() == [100]
    assert session.calls == 3
    assert slept == [1.0, 2.0]


@pytest.mark.parametrize("status", [400, 401, 403, 404])
def test_other_4xx_is_not_retried(slept: list[float], status: int) -> None:
    """A client error fails at once, with the usual message."""
    ct, session = _sync(status)
    with pytest.raises(RuntimeError, match=rf"Census API error \(HTTP {status}\)"):
        ct.get_data("imports/hs", start="2024-01")
    assert session.calls == 1
    assert slept == []


def test_exhausted_retries_raise_the_original_error(slept: list[float]) -> None:
    """Five 503s in a row: four waits, then the usual HTTP error."""
    ct, session = _sync(503, 503, 503, 503, 503)
    with pytest.raises(RuntimeError, match=r"Census API error \(HTTP 503\): error 503"):
        ct.get_data("imports/hs", start="2024-01")
    assert session.calls == 5
    assert slept == [1.0, 2.0, 4.0, 8.0]


@pytest.mark.parametrize(
    ("status", "header", "wait"),
    [
        (429, "7", 7.0),
        (503, "2.5", 2.5),
        (429, "0", 0.0),
        (429, "120", 120.0),  # waited out in full up to 120s
        (429, "Wed, 21 Oct 2026 07:28:00 GMT", 1.0),  # HTTP-date: backoff instead
        (429, "nan", 1.0),
        (500, "7", 1.0),  # only honoured on 429/503
    ],
)
def test_retry_after(slept: list[float], status: int, header: str, wait: float) -> None:
    """A numeric Retry-After on 429/503 sets the wait, honoured in full."""
    ct, session = _sync((status, header))
    ct.get_data("imports/hs", start="2024-01")
    assert session.calls == 2
    assert slept == [wait]


@pytest.mark.parametrize("status", [429, 503])
def test_long_retry_after_is_not_retried(slept: list[float], status: int) -> None:
    """A Retry-After over 120s is not cut short: no retry, the usual error."""
    ct, session = _sync((status, "121"))
    with pytest.raises(RuntimeError, match=rf"HTTP {status}"):
        ct.get_data("imports/hs", start="2024-01")
    assert session.calls == 1
    assert slept == []


def test_max_retries_zero_disables_retries(slept: list[float]) -> None:
    """With max_retries=0 the first transient failure is final."""
    ct, session = _sync(503, max_retries=0)
    with pytest.raises(RuntimeError, match=r"HTTP 503"):
        ct.get_data("imports/hs", start="2024-01")
    assert session.calls == 1
    assert slept == []


def test_custom_max_retries(slept: list[float]) -> None:
    """max_retries sets how many retries follow the first attempt."""
    ct, session = _sync(503, 503, 503, max_retries=2)
    with pytest.raises(RuntimeError, match=r"HTTP 503"):
        ct.get_data("imports/hs", start="2024-01")
    assert session.calls == 3
    assert slept == [1.0, 2.0]


def test_negative_max_retries_is_rejected() -> None:
    """A negative retry count is a usage error."""
    with pytest.raises(ValueError, match="max_retries"):
        CensusTrade(api_key=_KEY, cache_dir="", max_retries=-1)
    with pytest.raises(ValueError, match="max_retries"):
        AsyncCensusTrade(api_key=_KEY, cache_dir="", max_retries=-1)


@pytest.mark.parametrize(
    "error",
    [
        requests.ConnectionError(f"refused: https://x/?key={_KEY}"),
        requests.ReadTimeout(f"timed out: https://x/?key={_KEY}"),
        requests.exceptions.ChunkedEncodingError("truncated"),
    ],
)
def test_transport_errors_are_retried(
    slept: list[float], error: Exception, caplog: pytest.LogCaptureFixture
) -> None:
    """Connection errors and timeouts are retried and logged without the key."""
    ct, session = _sync(error)
    with caplog.at_level(logging.WARNING, logger="census_trade"):
        ct.get_data("imports/hs", start="2024-01")
    assert session.calls == 2
    assert slept == [1.0]
    expected = f"Retrying GET imports/hs in 1.0s (attempt 2/5): {type(error).__name__}"
    assert expected in caplog.text
    assert _KEY not in caplog.text


def test_exhausted_transport_errors_raise_without_the_key(slept: list[float]) -> None:
    """The last connection error is raised as usual, key removed."""
    errors = [requests.ConnectionError(f"failed: ?key={_KEY}") for _ in range(5)]
    ct, session = _sync(*errors)
    with pytest.raises(RuntimeError, match="Request to the Census API failed") as info:
        ct.get_data("imports/hs", start="2024-01")
    assert _KEY not in str(info.value)
    assert info.value.__cause__ is None
    assert session.calls == 5
    assert slept == [1.0, 2.0, 4.0, 8.0]


def test_other_request_errors_are_not_retried(slept: list[float]) -> None:
    """A malformed request (not a transport hiccup) fails at once."""
    ct, session = _sync(requests.exceptions.InvalidURL("bad url"))
    with pytest.raises(RuntimeError, match="bad url"):
        ct.get_data("imports/hs", start="2024-01")
    assert session.calls == 1
    assert slept == []


def test_retry_log_line(slept: list[float], caplog: pytest.LogCaptureFixture) -> None:
    """Each retry is one WARNING on the package logger, with no key in it."""
    ct, _ = _sync(503, 429)
    with caplog.at_level(logging.WARNING, logger="census_trade"):
        ct.get_data("imports/hs", start="2024-01")
    retries = [r for r in caplog.records if r.getMessage().startswith("Retrying")]
    assert [r.levelno for r in retries] == [logging.WARNING, logging.WARNING]
    assert [r.name for r in retries] == ["census_trade", "census_trade"]
    assert retries[0].getMessage() == (
        "Retrying GET imports/hs in 1.0s (attempt 2/5): HTTP 503"
    )
    assert retries[1].getMessage() == (
        "Retrying GET imports/hs in 2.0s (attempt 3/5): HTTP 429"
    )
    assert _KEY not in caplog.text
    assert "key=" not in caplog.text


def test_only_the_successful_answer_is_cached(
    slept: list[float], tmp_path: Path
) -> None:
    """Failed attempts write nothing; the eventual success is cached and reused."""
    cache = tmp_path / "cache"
    ct, session = _sync(503, cache_dir=cache)
    ct.get_data("imports/hs", start="2024-01")
    files = list(cache.iterdir())
    assert len(files) == 1
    assert json.loads(files[0].read_text("utf-8")) == _ROWS
    ct.get_data("imports/hs", start="2024-01")  # served from the cache
    assert session.calls == 2


def test_exhausted_retries_cache_nothing(slept: list[float], tmp_path: Path) -> None:
    """A request that never succeeds leaves the cache empty."""
    cache = tmp_path / "cache"
    ct, _ = _sync(503, 503, cache_dir=cache, max_retries=1)
    with pytest.raises(RuntimeError, match="HTTP 503"):
        ct.get_data("imports/hs", start="2024-01")
    assert list(cache.iterdir()) == []


def test_every_attempt_is_throttled(
    slept: list[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each retry goes through the throttle, not just the first attempt."""
    ct, session = _sync(503, 503, requests_per_second=0.5)
    throttled: list[int] = []
    monkeypatch.setattr(ct._throttle, "wait", lambda: throttled.append(session.calls))
    ct.get_data("imports/hs", start="2024-01")
    assert throttled == [0, 1, 2]


def test_retry_wait_backoff_and_jitter() -> None:
    """Unpatched: about 1, 2, 4, 8s (within the jitter), capped at 30s."""
    policy = core._retry_policy(4)
    assert policy.max_retries == 4
    assert policy.statuses == frozenset({429, 500, 502, 503, 504})
    for attempt, base in enumerate([1.0, 2.0, 4.0, 8.0, 16.0], start=1):
        wait = policy.wait(attempt)
        assert 0.8 * base <= wait <= 1.2 * base
    assert policy.wait(10, 503, None) == pytest.approx(30.0)
    assert policy.wait(1, 503, " 3 ") == pytest.approx(3.0)


# --------------------------------------------------------------------------- #
# Async client
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("status", [429, 500, 502, 503, 504])
def test_async_transient_status_then_success(slept: list[float], status: int) -> None:
    """The async client retries transient statuses with the same backoff."""
    ct, seen = _async(status, status)
    frame = _fetch_async(ct)
    assert frame["GEN_VAL_MO"].tolist() == [100]  # type: ignore[index]
    assert len(seen) == 3
    assert slept == [1.0, 2.0]


def test_async_other_4xx_is_not_retried(slept: list[float]) -> None:
    """An async client error fails at once."""
    ct, seen = _async(404)
    with pytest.raises(RuntimeError, match=r"Census API error \(HTTP 404\)"):
        _fetch_async(ct)
    assert len(seen) == 1
    assert slept == []


def test_async_exhausted_retries_raise_the_original_error(slept: list[float]) -> None:
    """Five async 502s: four waits, then the usual HTTP error."""
    ct, seen = _async(502, 502, 502, 502, 502)
    with pytest.raises(RuntimeError, match=r"Census API error \(HTTP 502\)"):
        _fetch_async(ct)
    assert len(seen) == 5
    assert slept == [1.0, 2.0, 4.0, 8.0]


def test_async_retry_after(slept: list[float]) -> None:
    """The async client honours a numeric Retry-After in full up to 120s."""
    ct, _ = _async((429, "4"), (503, "120"))
    _fetch_async(ct)
    assert slept == [4.0, 120.0]


def test_async_long_retry_after_is_not_retried(slept: list[float]) -> None:
    """An async Retry-After over 120s ends the retries with the usual error."""
    ct, seen = _async((503, "300"))
    with pytest.raises(RuntimeError, match="HTTP 503"):
        _fetch_async(ct)
    assert len(seen) == 1
    assert slept == []


def test_async_max_retries_zero(slept: list[float]) -> None:
    """max_retries=0 disables async retries too."""
    ct, seen = _async(503, max_retries=0)
    with pytest.raises(RuntimeError, match="HTTP 503"):
        _fetch_async(ct)
    assert len(seen) == 1
    assert slept == []


def test_async_transport_errors_are_retried(
    slept: list[float], caplog: pytest.LogCaptureFixture
) -> None:
    """Async connection errors and timeouts are retried, logged without the key."""
    request = httpx.Request("GET", f"https://x/?key={_KEY}")
    ct, seen = _async(
        httpx.ConnectError(f"refused {request.url}", request=request),
        httpx.ReadTimeout(f"slow {request.url}", request=request),
    )
    with caplog.at_level(logging.WARNING, logger="census_trade"):
        _fetch_async(ct)
    assert len(seen) == 3
    assert slept == [1.0, 2.0]
    assert "Retrying GET imports/hs in 1.0s (attempt 2/5): ConnectError" in caplog.text
    assert "Retrying GET imports/hs in 2.0s (attempt 3/5): ReadTimeout" in caplog.text
    assert _KEY not in caplog.text


def test_async_exhausted_transport_errors(slept: list[float]) -> None:
    """The last async transport error is raised as usual, key removed."""
    request = httpx.Request("GET", f"https://x/?key={_KEY}")
    errors = [httpx.ConnectError(f"refused {request.url}", request=request)] * 2
    ct, seen = _async(*errors, max_retries=1)
    with pytest.raises(RuntimeError, match="Request to the Census API failed") as info:
        _fetch_async(ct)
    assert _KEY not in str(info.value)
    assert len(seen) == 2


def test_async_every_attempt_is_throttled(
    slept: list[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each async retry goes through the throttle."""
    ct, seen = _async(503, requests_per_second=0.5)
    throttled: list[int] = []

    async def throttle() -> None:
        """Record the throttle call."""
        throttled.append(len(seen))
        await asyncio.sleep(0)

    monkeypatch.setattr(ct._throttle, "await_turn", throttle)
    _fetch_async(ct)
    assert throttled == [0, 1]


def test_async_only_the_successful_answer_is_cached(
    slept: list[float], tmp_path: Path
) -> None:
    """Async failed attempts write nothing; the success is cached."""
    cache = tmp_path / "cache"
    ct, _ = _async(500, cache_dir=cache)
    _fetch_async(ct)
    files = list(cache.iterdir())
    assert len(files) == 1
    assert json.loads(files[0].read_text("utf-8")) == _ROWS


# --------------------------------------------------------------------------- #
# Request limit (the real one: these tests request ``provider_limit``)
# --------------------------------------------------------------------------- #
def test_rate_limit_constant(provider_limit: object) -> None:
    """One request per second, stated as the client's own choice."""
    assert core.RATE_LIMIT.requests_per_second == pytest.approx(1.0)
    assert core.RATE_LIMIT.interval == pytest.approx(1.0)
    assert core.RATE_LIMIT.per_day is None
    assert "no published limit" in core.RATE_LIMIT.source
    assert "read 2026-12-05" in core.RATE_LIMIT.source


@pytest.mark.parametrize("rate", [None, 0, 1.0])
def test_default_rate_is_the_limit(provider_limit: object, rate: float | None) -> None:
    """None, 0 and the limit's own rate all give one request per second."""
    ct = CensusTrade(api_key=_KEY, cache_dir="", requests_per_second=rate)
    act = AsyncCensusTrade(api_key=_KEY, cache_dir="", requests_per_second=rate)
    assert ct._throttle.interval == pytest.approx(1.0)
    assert act._throttle.interval == pytest.approx(1.0)


def test_slower_rate_is_allowed(provider_limit: object) -> None:
    """A slower rate than the limit is kept."""
    ct = CensusTrade(api_key=_KEY, cache_dir="", requests_per_second=0.25)
    assert ct._throttle.interval == pytest.approx(4.0)


@pytest.mark.parametrize("client", [CensusTrade, AsyncCensusTrade])
def test_faster_rate_raises(
    provider_limit: object, client: type[CensusTrade | AsyncCensusTrade]
) -> None:
    """Asking for more than one request per second fails at construction."""
    with pytest.raises(RateLimitError, match="exceeds the provider's limit"):
        client(api_key=_KEY, cache_dir="", requests_per_second=5.0)


def test_sync_and_async_share_one_budget(provider_limit: object) -> None:
    """Every client of api.census.gov draws on the same request history."""
    one = CensusTrade(api_key=_KEY, cache_dir="")
    two = CensusTrade(api_key=_KEY, cache_dir="")
    act = AsyncCensusTrade(api_key=_KEY, cache_dir="")
    assert one._throttle._state is two._throttle._state is act._throttle._state


def test_sync_paging_and_retries_wait(
    provider_limit: object, slept: list[float], tmp_path: Path
) -> None:
    """Each yearly request and each retry waits a second; cache hits do not."""
    ct, session = _sync(503, cache_dir=tmp_path / "cache")
    ct.get_data("imports/hs", start="2023-01", end="2024-12")
    assert session.calls == 3  # 2023 (503, then 200) and 2024
    # Retry backoff 1.0, then a throttle wait before each later attempt.
    assert slept == pytest.approx([1.0, 1.0, 1.0], abs=0.1)
    slept.clear()
    ct.get_data("imports/hs", start="2023-01", end="2024-12")  # cache hits
    assert session.calls == 3
    assert slept == []


def test_async_paging_and_retries_wait(
    provider_limit: object, slept: list[float]
) -> None:
    """Async yearly requests and retries queue behind the same one-second gap."""
    ct, seen = _async(503)
    asyncio.run(_years_async(ct))
    assert len(seen) == 3
    assert len(slept) == 3
    assert sorted(slept) == pytest.approx([1.0, 1.0, 1.0], abs=0.1)


def test_sync_waits_behind_async(provider_limit: object, slept: list[float]) -> None:
    """A sync request right after an async one waits for the shared gap."""
    act, _ = _async()
    _fetch_async(act)
    ct, _ = _sync()
    ct.get_data("imports/hs", start="2024-01")
    assert slept == pytest.approx([1.0], abs=0.1)


async def _years_async(ct: AsyncCensusTrade) -> object:
    """
    Fetch two years with an async client and close it.

    Args:
        ct (AsyncCensusTrade): The client.

    Returns:
        object: The rows.
    """
    async with ct:
        return await ct.get_data("imports/hs", start="2023-01", end="2024-12")
