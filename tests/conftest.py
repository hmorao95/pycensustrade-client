"""
Shared pytest fixtures for the whole suite.

The autouse :func:`request_limit` fixture gives each test a fresh throttle
budget and, unless the test asks for :func:`provider_limit`, lifts the
client's one-request-per-second ceiling so the suite does not sleep; tests that
check the ceiling request ``provider_limit`` and keep the real one.
"""

from __future__ import annotations

import pytest
import wrapkit.http
from wrapkit.http import RateLimit

from census_trade import core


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
