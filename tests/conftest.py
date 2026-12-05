"""
Shared pytest fixtures for the whole suite.

The clients cache in ``~/.cache/census_trade`` by default, and that directory is
resolved from :meth:`pathlib.Path.home` each time a client is built. The
autouse :func:`home` fixture points ``Path.home`` at a fresh temporary
directory for every test, so no test (including ones that build a client, or
the CLI, with default arguments) can create or modify anything under the real
home directory.

The autouse :func:`request_limit` fixture gives each test a fresh throttle
budget and, unless the test asks for :func:`provider_limit`, lifts the
client's one-request-per-second ceiling so the suite does not sleep; tests that
check the ceiling request ``provider_limit`` and keep the real one.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import wrapkit.http
from wrapkit.http import RateLimit

from census_trade import core


@pytest.fixture(autouse=True)
def home(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> Path:
    """
    Redirect ``Path.home()`` to an empty per-test directory.

    Autouse, so isolation never depends on a test remembering to patch the
    home directory. A test that needs the fake home (to check where the default
    cache went) can request this fixture by name; tests that patch
    ``Path.home`` themselves simply override it for their own duration.

    Args:
        tmp_path_factory (pytest.TempPathFactory): Source of the fresh directory;
            kept separate from ``tmp_path`` so a test's own files never land
            in the fake home.
        monkeypatch (pytest.MonkeyPatch): Undoes the patch after the test.

    Returns:
        Path: The fake home directory (empty at the start of the test).
    """
    fake = tmp_path_factory.mktemp("home")
    monkeypatch.setattr(Path, "home", staticmethod(lambda: fake))
    return fake


@pytest.fixture(autouse=True)
def request_limit(
    monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    """
    Start every test with a fresh throttle budget and, usually, no ceiling.

    Throttles that share a key share one request history for the whole
    process, so a test would otherwise wait on a request made by the previous
    one. Unless the test requests :func:`provider_limit`, ``core.RATE_LIMIT``
    is replaced by an empty limit, so a client built with
    ``requests_per_second=None`` does not throttle at all.

    Args:
        monkeypatch (pytest.MonkeyPatch): Undoes the patches after the test.
        request (pytest.FixtureRequest): Tells whether the test asked for the
            real limit.
    """
    monkeypatch.setattr(wrapkit.http, "_SHARED", {})
    if "provider_limit" not in request.fixturenames:
        monkeypatch.setattr(core, "RATE_LIMIT", RateLimit(source="tests"))


@pytest.fixture
def provider_limit() -> RateLimit:
    """
    Keep the client's real request limit for this test.

    Returns:
        RateLimit: :data:`census_trade.core.RATE_LIMIT`, unpatched.
    """
    return core.RATE_LIMIT
