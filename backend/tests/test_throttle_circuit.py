"""Tests for the upstream throttle circuit breaker (daily_limit / 429 storms).

Regression context: daily-refresh runs #48/#49 and deploy-backend #14/#15
burned whole job timeouts retrying HTTP 429 daily_limit responses. The
fetchers must abort fast on daily_limit and after a run of consecutive
retryable responses, instead of sleeping through capped Retry-After waits.
"""
from __future__ import annotations

import pytest

import scripts.collect_raw_data as collect_raw
import scripts.fetch_fixture_details as fixture_details
import scripts.fetch_fixtures as fixtures
from scripts.db_common import is_daily_limit_response


class FakeResponse:
    def __init__(self, status_code=429, retry_after="34843", code="daily_limit"):
        self.status_code = status_code
        self.headers = {"retry-after": retry_after} if retry_after else {}
        self._code = code
        self.content = b"{}"

    def json(self):
        return {"error": {"code": self._code, "message": "Daily limit reached"}}


class FakeClient:
    def __init__(self, response):
        self._response = response
        self.calls = 0

    def get(self, url, params=None):
        self.calls += 1
        return self._response


@pytest.fixture()
def sleeps(monkeypatch):
    recorded = []
    monkeypatch.setattr("time.sleep", lambda s: recorded.append(s))
    return recorded


def _reset(monkeypatch, module):
    monkeypatch.setattr(module, "_CONSECUTIVE_RETRYABLE", 0)
    monkeypatch.setattr(module, "_THROTTLE_CIRCUIT_OPEN", False)


def test_is_daily_limit_response_detects_code():
    assert is_daily_limit_response(FakeResponse(code="daily_limit")) is True
    assert is_daily_limit_response(FakeResponse(code="rate_limited")) is False
    assert is_daily_limit_response(FakeResponse(status_code=200)) is False


def test_collect_get_raw_aborts_on_daily_limit(monkeypatch, sleeps):
    _reset(monkeypatch, collect_raw)
    client = FakeClient(FakeResponse())
    assert collect_raw.get_raw(client, "/leagues/premier/results/", {"season": "2026"}, max_retries=6) is None
    assert client.calls == 1
    assert sleeps == []
    # Circuit stays open: later endpoints do not hit the network at all.
    assert collect_raw.get_raw(client, "/leagues/premier/teams/", None, max_retries=6) is None
    assert client.calls == 1


def test_fixtures_get_json_aborts_on_daily_limit(monkeypatch, sleeps):
    _reset(monkeypatch, fixtures)
    client = FakeClient(FakeResponse())
    assert fixtures.get_json(client, "/leagues/algir1/fixtures/") is None
    assert client.calls == 1
    assert sleeps == []
    assert fixtures.get_json(client, "/leagues/spain1/fixtures/") is None
    assert client.calls == 1


def test_fixture_details_get_json_aborts_on_daily_limit(monkeypatch, sleeps):
    _reset(monkeypatch, fixture_details)
    client = FakeClient(FakeResponse())
    assert fixture_details.get_json(client, "/matches/x-vs-y/") is None
    assert client.calls == 1
    assert sleeps == []


def test_fixtures_circuit_opens_after_consecutive_generic_429s(monkeypatch, sleeps):
    _reset(monkeypatch, fixtures)
    client = FakeClient(FakeResponse(code="rate_limited", retry_after="5"))
    # 9 consecutive retryable responses (3 leagues x 3 attempts) opens it.
    for league in ("a", "b", "c"):
        assert fixtures.get_json(client, f"/leagues/{league}/fixtures/") is None
    assert client.calls == 9
    # No sleep after each endpoint's final attempt: 2 sleeps per league.
    assert sleeps == [5.0] * 6
    assert fixtures.get_json(client, "/leagues/d/fixtures/") is None
    assert client.calls == 9


def test_fixture_details_delay_is_gentle():
    # 0.5s spacing (120 req/min) provoked throttling whose retries multiplied
    # daily-quota burn; the default must stay at the fixtures pace.
    assert fixture_details.REQUEST_DELAY_SECONDS >= 2.0
