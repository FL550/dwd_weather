"""Tests for the shared pause of requests to the DWD map server."""

from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from simple_dwd_weatherforecast.dwdmap import WMSRedirectError

from custom_components.dwd_weather.wms_backoff import WMSBackoff

START = datetime(2027, 1, 1, 12, 0, tzinfo=UTC)
RANDOM = "custom_components.dwd_weather.wms_backoff.random.uniform"


@pytest.fixture
def no_jitter():
    """Pauses without the random extension, unless a test sets one."""
    with patch(RANDOM, return_value=1.0) as uniform:
        yield uniform


def test_no_pause_without_failure():
    backoff = WMSBackoff()
    assert not backoff.active(START)
    assert not backoff.probing(START)


def test_pause_grows_to_one_hour(no_jitter):
    backoff = WMSBackoff()
    now = START
    for minutes in (15, 30, 60, 60):
        backoff.failed(ConnectionError("HTTP 503"), now)
        assert backoff.active(now + timedelta(minutes=minutes) - timedelta(seconds=1))
        now += timedelta(minutes=minutes)
        assert not backoff.active(now)


def test_pause_is_made_up_to_half_longer_at_random(no_jitter):
    no_jitter.return_value = 1.5
    backoff = WMSBackoff()
    backoff.failed("repeated errors", START)

    no_jitter.assert_called_once_with(1, 1.5)
    assert backoff.active(START + timedelta(minutes=22))
    assert not backoff.active(START + timedelta(minutes=22, seconds=30))


def test_pauses_of_several_installations_differ():
    """Without a fixed random value the pauses end at different times."""
    ends = set()
    for _ in range(20):
        backoff = WMSBackoff()
        backoff.failed("repeated errors", START)
        ends.add(backoff._until)

    assert len(ends) > 1
    assert all(
        START + timedelta(minutes=15) <= end <= START + timedelta(minutes=22.5)
        for end in ends
    )


def test_probing_after_the_pause_until_success(no_jitter):
    backoff = WMSBackoff()
    backoff.failed("repeated errors", START)

    assert not backoff.probing(START + timedelta(minutes=14))
    assert backoff.probing(START + timedelta(minutes=15))
    backoff.succeeded()
    assert not backoff.probing(START + timedelta(minutes=16))


def test_failure_during_pause_does_not_extend_it(no_jitter):
    """Requests that were already running when the pause began count once."""
    backoff = WMSBackoff()
    backoff.failed(WMSRedirectError("url", ""), START)
    backoff.failed(WMSRedirectError("url", ""), START + timedelta(minutes=1))

    assert not backoff.active(START + timedelta(minutes=15))
    # The next failure is the second step
    backoff.failed(ConnectionError(), START + timedelta(minutes=15))
    assert backoff.active(START + timedelta(minutes=44))


def test_success_ends_the_pause_and_resets_the_steps(no_jitter):
    backoff = WMSBackoff()
    backoff.failed("repeated errors", START)
    backoff.failed("repeated errors", START + timedelta(minutes=15))
    backoff.succeeded()

    assert not backoff.active(START + timedelta(minutes=16))
    backoff.failed("repeated errors", START + timedelta(minutes=20))
    assert not backoff.active(START + timedelta(minutes=35))


def test_redirect_is_logged_as_block(no_jitter, caplog):
    backoff = WMSBackoff()
    backoff.failed(WMSRedirectError("url", "https://brz-maps.dwd.de/x"), START)

    assert "redirects (blocks) the requests" in caplog.text
    assert "15 minutes" in caplog.text


def test_status_tells_block_and_end_of_pause(no_jitter):
    backoff = WMSBackoff()
    assert backoff.status() is None

    backoff.failed(WMSRedirectError("url", ""), START)
    status = backoff.status()
    assert status.blocked
    assert status.until == START + timedelta(minutes=15)

    backoff.succeeded()
    assert backoff.status() is None
