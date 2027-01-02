"""Tests that maps are not requested from the DWD more often than needed."""

from datetime import UTC, datetime
from unittest.mock import MagicMock, patch

import pytest
from PIL import Image
from pytest_homeassistant.common import MockConfigEntry
from simple_dwd_weatherforecast.dwdmap import WMSRedirectError, WMSServiceException

from custom_components.dwd_weather.connector import DWDMapData
from custom_components.dwd_weather.const import (
    CONF_MAP_BACKGROUND_BUNDESLAENDER,
    CONF_MAP_BACKGROUND_TYPE,
    CONF_MAP_CENTERMARKER,
    CONF_MAP_DARK_MODE,
    CONF_MAP_FOREGROUND_MAXTEMP,
    CONF_MAP_FOREGROUND_POLLENFLUG,
    CONF_MAP_FOREGROUND_PRECIPITATION,
    CONF_MAP_FOREGROUND_TYPE,
    CONF_MAP_FOREGROUND_UVINDEX,
    CONF_MAP_HOMEMARKER,
    CONF_MAP_LOOP_COUNT,
    CONF_MAP_TYPE,
    CONF_MAP_TYPE_GERMANY,
)
from custom_components.dwd_weather.wms_backoff import WMS_BACKOFF

CONNECTOR = "custom_components.dwd_weather.connector"


def _map_data(foreground: str) -> DWDMapData:
    entry = MockConfigEntry(
        data={
            CONF_MAP_FOREGROUND_TYPE: foreground,
            CONF_MAP_BACKGROUND_TYPE: CONF_MAP_BACKGROUND_BUNDESLAENDER,
            CONF_MAP_TYPE: CONF_MAP_TYPE_GERMANY,
            CONF_MAP_HOMEMARKER: False,
            CONF_MAP_CENTERMARKER: False,
            CONF_MAP_DARK_MODE: False,
            CONF_MAP_LOOP_COUNT: 6,
        }
    )
    hass = MagicMock()
    hass.config.cache_path.return_value = "/config/.cache/dwd_weather"
    data = DWDMapData(hass, entry)
    data.set_size(520, 580)
    return data


def test_loop_is_kept_when_only_the_width_changes():
    """The loop only depends on the height; another width must not reload it."""
    data = _map_data(CONF_MAP_FOREGROUND_PRECIPITATION)

    with patch(f"{CONNECTOR}.FutureImageLoop") as loop_class:
        data._update_loop()
        loop = loop_class.return_value
        assert loop_class.call_count == 1
        assert loop.update.call_count == 1

        data.set_size(400, 580)
        data._update_loop()
        assert loop_class.call_count == 1
        assert loop.update.call_count == 2

        data.set_size(400, 450)
        data._update_loop()
        assert loop_class.call_count == 2
        assert loop_class.call_args.kwargs["image_height"] == 450


class _Dwd:
    """Fake DWD: counts maps and run checks, publishes the run on demand."""

    def __init__(self):
        self.published_runs: set[str] = set()
        self.maps = 0
        self.checks: list[str] = []

    def get_germany(self, **_):
        self.maps += 1
        return Image.new("RGB", (4, 4), (self.maps, 0, 0))

    def fetch_wms_image(self, url):
        self.checks.append(url)
        run = url.split("DIM_REFERENCE_TIME=")[1][:10]
        if run not in self.published_runs:
            raise WMSServiceException(
                WMSServiceException.INVALID_DIMENSION_VALUE, "no match", url
            )
        return Image.new("RGB", (1, 1))


@pytest.fixture
def dwd():
    fake = _Dwd()
    with (
        patch(f"{CONNECTOR}.dwdmap.get_germany", side_effect=fake.get_germany),
        patch(f"{CONNECTOR}.dwdmap.fetch_wms_image", side_effect=fake.fetch_wms_image),
    ):
        yield fake


def _update_at(data: DWDMapData, when: datetime) -> None:
    with patch(f"{CONNECTOR}.datetime", wraps=datetime) as clock:
        clock.now.return_value = when
        data._update_single()


def _at(day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=UTC)


@pytest.mark.parametrize(
    "foreground", [CONF_MAP_FOREGROUND_UVINDEX, CONF_MAP_FOREGROUND_MAXTEMP]
)
def test_daily_map_is_fetched_once_per_run_and_day(dwd, foreground):
    """Daily maps are fetched when the run or the shown day changes only."""
    data = _map_data(foreground)

    # Before the run of the day: the map with the newest run there is
    _update_at(data, _at(11, 1))
    assert dwd.maps == 1
    assert "TIME=2026-12-11T00" in dwd.checks[-1]
    assert "DIM_REFERENCE_TIME=2026-12-11T00" in dwd.checks[-1]

    # Still no new run: only the check, no map
    _update_at(data, _at(11, 1, 2))
    assert dwd.maps == 1
    assert len(dwd.checks) == 2

    # The run is published: the map is fetched once
    dwd.published_runs.add("2026-12-11")
    _update_at(data, _at(11, 1, 4))
    assert dwd.maps == 2

    # Nothing changes until noon: no request at all
    checks = len(dwd.checks)
    _update_at(data, _at(11, 1, 6))
    _update_at(data, _at(11, 1, 50))
    assert dwd.maps == 2
    assert len(dwd.checks) == checks

    # From noon on the DWD shows the next day, the run is known to be there
    _update_at(data, _at(11, 12, 1))
    assert dwd.maps == 3
    assert len(dwd.checks) == checks

    # The hourly safety fetch, still without a check
    _update_at(data, _at(11, 23, 30))
    assert dwd.maps == 4
    assert len(dwd.checks) == checks

    # After midnight the next run is not there yet, the image shows the same day
    _update_at(data, _at(12, 0, 1))
    assert dwd.maps == 4
    assert "DIM_REFERENCE_TIME=2026-12-12T00" in dwd.checks[-1]

    # Once it is published, the map is fetched again
    dwd.published_runs.add("2026-12-12")
    _update_at(data, _at(12, 0, 3))
    assert dwd.maps == 5


def test_daily_map_is_fetched_again_after_an_hour(dwd):
    """A finished map is fetched again after the maximum age."""
    dwd.published_runs.add("2026-12-11")
    data = _map_data(CONF_MAP_FOREGROUND_UVINDEX)

    _update_at(data, _at(11, 5))
    _update_at(data, _at(11, 5, 59))
    assert dwd.maps == 1

    _update_at(data, _at(11, 6, 0))
    assert dwd.maps == 2
    assert len(dwd.checks) == 1


def test_daily_map_is_fetched_again_for_another_size(dwd):
    """Another size needs another image."""
    dwd.published_runs.add("2026-12-11")
    data = _map_data(CONF_MAP_FOREGROUND_UVINDEX)

    _update_at(data, _at(11, 5))
    data.set_size(400, 450)
    _update_at(data, _at(11, 5, 2))

    assert dwd.maps == 2


def test_daily_map_is_fetched_again_after_a_failed_fetch(dwd):
    """The state is only taken over once the map was fetched."""
    dwd.published_runs.add("2026-12-11")
    data = _map_data(CONF_MAP_FOREGROUND_UVINDEX)
    _update_at(data, _at(11, 5))

    with (
        patch(f"{CONNECTOR}.dwdmap.get_germany", side_effect=ConnectionError),
        pytest.raises(ConnectionError),
    ):
        _update_at(data, _at(11, 12, 1))

    _update_at(data, _at(11, 12, 3))
    assert dwd.maps == 2


def test_daily_map_falls_back_to_fetching_when_the_check_fails(dwd):
    """Without an answer to the check the map is fetched as before."""
    data = _map_data(CONF_MAP_FOREGROUND_UVINDEX)

    with patch(f"{CONNECTOR}.dwdmap.fetch_wms_image", side_effect=ConnectionError):
        _update_at(data, _at(11, 5))

    assert dwd.maps == 1


def test_other_static_maps_are_fetched_every_time(dwd):
    """Maps without a daily run keep their update interval."""
    data = _map_data(CONF_MAP_FOREGROUND_POLLENFLUG)

    with patch(f"{CONNECTOR}.dwdmap.get_germany", side_effect=dwd.get_germany):
        _update_at(data, _at(11, 5))
        _update_at(data, _at(11, 5, 2))

    assert dwd.maps == 2
    assert dwd.checks == []


def test_static_map_pauses_after_a_redirect():
    """A blocked static map pauses the next updates instead of asking again."""
    data = _map_data(CONF_MAP_FOREGROUND_POLLENFLUG)
    redirect = WMSRedirectError("url", "")

    with patch(f"{CONNECTOR}.dwdmap.get_germany", side_effect=redirect) as get:
        with pytest.raises(WMSRedirectError):
            data._update()
        assert WMS_BACKOFF.active()

        data._update()
        data._update()
        assert get.call_count == 1


def test_static_map_success_ends_the_pause(dwd):
    data = _map_data(CONF_MAP_FOREGROUND_POLLENFLUG)
    WMS_BACKOFF.failed("repeated errors", datetime(2026, 1, 1, tzinfo=UTC))

    data._update()

    assert dwd.maps == 1
    assert not WMS_BACKOFF.active()


_NOTICE_RED = (180, 30, 30)


def _png_pixel(png: bytes, xy):
    from io import BytesIO

    return Image.open(BytesIO(png)).convert("RGB").getpixel(xy)


def _static_with_image(language: str = "de") -> DWDMapData:
    data = _map_data(CONF_MAP_FOREGROUND_POLLENFLUG)
    data._hass.config.language = language
    data._image = Image.new("RGB", (520, 580), (0, 90, 0))
    return data


def test_map_image_has_no_notice_while_the_server_answers():
    png = _static_with_image().get_image()

    assert _png_pixel(png, (260, 575)) == (0, 90, 0)


def test_map_image_shows_a_notice_while_the_server_pauses():
    data = _static_with_image()
    WMS_BACKOFF.failed(WMSRedirectError("url", ""))

    png = data.get_image()

    assert _png_pixel(png, (260, 575)) == _NOTICE_RED
    # The upper part of the map stays visible
    assert _png_pixel(png, (260, 100)) == (0, 90, 0)


def test_map_image_without_data_shows_only_the_notice():
    """Instead of no image (camera keeps loading) the notice is shown."""
    data = _map_data(CONF_MAP_FOREGROUND_POLLENFLUG)
    data._hass.config.language = "en"
    WMS_BACKOFF.failed(ConnectionError("HTTP 503"))

    png = data.get_image()

    assert png is not None
    assert _png_pixel(png, (260, 575)) == _NOTICE_RED


def test_map_image_without_data_and_without_notice_is_none():
    data = _map_data(CONF_MAP_FOREGROUND_POLLENFLUG)
    assert data.get_image() is None


@pytest.mark.parametrize(
    ("language", "blocked", "expected"),
    [
        ("de", True, "DWD lehnt Kartenabrufe ab"),
        ("de", False, "DWD-Kartenserver gestört"),
        ("en", True, "DWD blocks map requests"),
        ("en-GB", False, "DWD map server unavailable"),
    ],
)
def test_server_notice_text(language, blocked, expected):
    data = _static_with_image(language)
    error = WMSRedirectError("url", "") if blocked else ConnectionError()
    with patch(
        "custom_components.dwd_weather.wms_backoff.random.uniform", return_value=1.0
    ):
        WMS_BACKOFF.failed(error)
    status = WMS_BACKOFF.status()

    first, second = data._server_notice(status)

    assert first == expected
    assert ("Neuer Versuch um" if language == "de" else "Next try at") in second


def test_server_notice_while_the_next_try_is_pending():
    data = _static_with_image("de")
    WMS_BACKOFF.failed("repeated errors", datetime(2026, 1, 1, tzinfo=UTC))

    assert data._server_notice(WMS_BACKOFF.status())[1] == "Neuer Versuch läuft"
