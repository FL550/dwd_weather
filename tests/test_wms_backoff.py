"""Tests for the shared pause of requests to the DWD map server."""

from datetime import UTC, datetime, timedelta

from simple_dwd_weatherforecast.dwdmap import WMSRedirectError

from custom_components.dwd_weather.wms_backoff import WMSBackoff

START = datetime(2027, 1, 1, 12, 0, tzinfo=UTC)


def test_no_pause_without_failure():
    assert not WMSBackoff().active(START)


def test_pause_grows_to_one_hour():
    backoff = WMSBackoff()
    now = START
    for minutes in (15, 30, 60, 60):
        backoff.failed(ConnectionError("HTTP 503"), now)
        assert backoff.active(now + timedelta(minutes=minutes) - timedelta(seconds=1))
        now += timedelta(minutes=minutes)
        assert not backoff.active(now)


def test_failure_during_pause_does_not_extend_it():
    """Requests that were already running when the pause began count once."""
    backoff = WMSBackoff()
    backoff.failed(WMSRedirectError("url", ""), START)
    backoff.failed(WMSRedirectError("url", ""), START + timedelta(minutes=1))

    assert not backoff.active(START + timedelta(minutes=15))
    # The next failure is the second step
    backoff.failed(ConnectionError(), START + timedelta(minutes=15))
    assert backoff.active(START + timedelta(minutes=44))


def test_success_ends_the_pause_and_resets_the_steps():
    backoff = WMSBackoff()
    backoff.failed("repeated errors", START)
    backoff.failed("repeated errors", START + timedelta(minutes=15))
    backoff.succeeded()

    assert not backoff.active(START + timedelta(minutes=16))
    backoff.failed("repeated errors", START + timedelta(minutes=20))
    assert not backoff.active(START + timedelta(minutes=35))


def test_redirect_is_logged_as_block(caplog):
    backoff = WMSBackoff()
    backoff.failed(WMSRedirectError("url", "https://brz-maps.dwd.de/x"), START)

    assert "redirects (blocks) the requests" in caplog.text
    assert "15 minutes" in caplog.text
