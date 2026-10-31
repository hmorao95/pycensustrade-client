"""
Tests for the ``cache_dir`` argument of both clients and the CLI.

``cache_dir`` defaults to :data:`census_trade.DEFAULT_CACHE_DIR`, which caches
in ``~/.cache/census_trade`` (the home directory is the per-test fake from
``conftest.py``); ``None`` or ``""`` turns the disk cache off; a path is used as
given. No test touches the network.
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any, ClassVar

import httpx
import pytest

import census_trade
from census_trade import AsyncCensusTrade, CensusTrade, core

_KEY = "SECRET-TEST-KEY-123"
_CLIENT_CLASSES = [CensusTrade, AsyncCensusTrade]
_ClientClass = type[CensusTrade] | type[AsyncCensusTrade]
_PATH = "imports/hs/variables.json"
_PAYLOAD: dict[str, Any] = {"variables": {"GEN_VAL_MO": {"label": "Value"}}}


class _FakeResponse:
    """Minimal stand-in for :class:`requests.Response` (always HTTP 200)."""

    status_code = 200
    headers: ClassVar[dict[str, str]] = {}
    text = json.dumps(_PAYLOAD)

    def json(self) -> object:
        """Decode the body like ``requests`` does.

        Returns:
            object: The decoded payload.
        """
        return json.loads(self.text)


class _CountingSession:
    """A ``requests.Session`` stand-in that serves the payload and counts calls."""

    def __init__(self) -> None:
        """Start with no calls recorded."""
        self.calls = 0

    def get(self, url: str, params: object, timeout: float) -> _FakeResponse:
        """Count the call and return the canned response.

        Args:
            url (str): The requested URL.
            params (object): The query parameters (unused).
            timeout (float): The request timeout.

        Returns:
            _FakeResponse: The canned answer.
        """
        assert url.endswith(_PATH)
        assert params is not None
        assert timeout > 0
        self.calls += 1
        return _FakeResponse()


def test_default_cache_dir_is_exported() -> None:
    """The sentinel is public, and it is the constructors' default."""
    assert census_trade.DEFAULT_CACHE_DIR is core.DEFAULT_CACHE_DIR
    assert "DEFAULT_CACHE_DIR" in census_trade.__all__
    assert repr(census_trade.DEFAULT_CACHE_DIR) == "DEFAULT_CACHE_DIR"


@pytest.mark.parametrize("cls", _CLIENT_CLASSES)
def test_no_cache_dir_argument_uses_default_dir(cls: _ClientClass, home: Path) -> None:
    """Omitting ``cache_dir`` caches under ``~/.cache/census_trade``."""
    client = cls(api_key=_KEY)
    assert client.cache_dir == home / ".cache" / "census_trade"
    assert client.cache_dir.is_dir()


@pytest.mark.parametrize("cls", _CLIENT_CLASSES)
def test_default_cache_dir_sentinel_uses_default_dir(
    cls: _ClientClass, home: Path
) -> None:
    """Passing ``DEFAULT_CACHE_DIR`` explicitly is the same as omitting it."""
    client = cls(api_key=_KEY, cache_dir=census_trade.DEFAULT_CACHE_DIR)
    assert client.cache_dir == home / ".cache" / "census_trade"


def test_default_cache_dir_resolved_per_client(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The home directory is looked up when a client is built, not at import."""
    for name in ("first", "second"):
        monkeypatch.setattr(Path, "home", lambda name=name: tmp_path / name)
        expected = tmp_path / name / ".cache" / "census_trade"
        assert CensusTrade(api_key=_KEY).cache_dir == expected


@pytest.mark.parametrize("cls", _CLIENT_CLASSES)
@pytest.mark.parametrize("off", [None, ""])
def test_none_or_empty_cache_dir_disables_cache(
    cls: _ClientClass, off: str | None, home: Path
) -> None:
    """``None`` (and, as before, ``""``) turns the cache off: no dir is created."""
    assert cls(api_key=_KEY, cache_dir=off).cache_dir is None
    assert not any(home.iterdir())


@pytest.mark.parametrize("cls", _CLIENT_CLASSES)
def test_explicit_cache_dir_is_used(
    cls: _ClientClass, tmp_path: Path, home: Path
) -> None:
    """A path (``str`` or ``Path``) is used as given and created."""
    target = tmp_path / "explicit"
    assert cls(api_key=_KEY, cache_dir=target).cache_dir == target
    assert cls(api_key=_KEY, cache_dir=str(target)).cache_dir == target
    assert target.is_dir()
    assert not any(home.iterdir())


def _sync_fetch_twice(**kwargs: Any) -> int:
    """Make the same request twice on a counting session.

    Args:
        **kwargs (Any): Extra constructor arguments (``cache_dir``).

    Returns:
        int: How many requests reached the session.
    """
    session = _CountingSession()
    ct = CensusTrade(
        api_key=_KEY,
        requests_per_second=None,
        session=session,  # type: ignore[arg-type]
        **kwargs,
    )
    for _ in range(2):
        assert ct._request(_PATH, []) == _PAYLOAD
    return session.calls


def _async_fetch_twice(**kwargs: Any) -> int:
    """Make the same async request twice on a mock transport.

    Args:
        **kwargs (Any): Extra constructor arguments (``cache_dir``).

    Returns:
        int: How many requests reached the transport.
    """
    calls: list[int] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        """Count the call and return the canned payload.

        Args:
            request (httpx.Request): The outgoing request.

        Returns:
            httpx.Response: The canned answer.
        """
        calls.append(1)
        return httpx.Response(200, json=_PAYLOAD, request=request)

    async def _run() -> None:
        """Request twice, then close the mock client."""
        async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as http:
            ct = AsyncCensusTrade(
                api_key=_KEY, requests_per_second=None, client=http, **kwargs
            )
            for _ in range(2):
                assert await ct._request(_PATH, []) == _PAYLOAD

    asyncio.run(_run())
    return len(calls)


def test_sync_cache_dir_none_writes_nothing(home: Path) -> None:
    """With ``cache_dir=None`` every call hits the network; nothing is written."""
    assert _sync_fetch_twice(cache_dir=None) == 2
    assert not any(home.rglob("*"))


def test_sync_default_cache_writes_under_home(home: Path) -> None:
    """By default the response is cached in the default dir and reused."""
    assert _sync_fetch_twice() == 1
    assert len(list((home / ".cache" / "census_trade").glob("*.json"))) == 1


def test_async_cache_dir_none_writes_nothing(home: Path) -> None:
    """The async client with ``cache_dir=None`` writes no cache either."""
    assert _async_fetch_twice(cache_dir=None) == 2
    assert not any(home.rglob("*"))


def test_async_default_cache_writes_under_home(home: Path) -> None:
    """The async client caches in the default dir by default."""
    assert _async_fetch_twice() == 1
    assert len(list((home / ".cache" / "census_trade").glob("*.json"))) == 1


@pytest.mark.parametrize(
    ("command", "cached"),
    [
        (["endpoints"], True),
        (["--no-cache", "endpoints"], False),
        (["--no_cache", "endpoints"], False),
        (["endpoints", "--no-cache"], False),
        (["--log-level", "INFO", "--no-cache", "endpoints"], False),
        (["--no-cache", "--log-level", "INFO", "endpoints"], False),
    ],
)
def test_cli_caches_by_default_and_no_cache_disables(
    command: list[str],
    cached: bool,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    home: Path,
) -> None:
    """The CLI caches in the default dir unless ``--no-cache`` (anywhere) is given."""
    built: list[CensusTrade] = []

    class _Recording(CensusTrade):
        """A :class:`CensusTrade` that records each instance the CLI builds."""

        def __init__(self, *args: Any, **kwargs: Any) -> None:
            """Build the client as usual, then remember it.

            Args:
                *args (Any): Positional constructor arguments.
                **kwargs (Any): Keyword constructor arguments.
            """
            super().__init__(*args, **kwargs)
            built.append(self)

    monkeypatch.setattr(core, "CensusTrade", _Recording)
    monkeypatch.setattr(sys, "argv", ["census-trade", *command])
    core.main()
    assert "imports/hs" in capsys.readouterr().out
    (client,) = built
    default = home / ".cache" / "census_trade"
    assert client.cache_dir == (default if cached else None)
    assert default.is_dir() is cached


def test_bind_no_cache_flag_leaves_fire_flags_alone() -> None:
    """Only bare ``--no-cache`` before ``--`` is rewritten."""
    argv = ["--no-cache", "endpoints", "--", "--no-cache"]
    assert core._bind_no_cache_flag(argv) == [
        "--no_cache=True",
        "endpoints",
        "--",
        "--no-cache",
    ]
