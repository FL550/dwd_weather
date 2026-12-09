"""Tests for the forecast file saved between restarts."""

import base64
import zlib
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

import pytest
from homeassistant.const import EVENT_HOMEASSISTANT_FINAL_WRITE
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import async_fire_time_changed
from simple_dwd_weatherforecast import dwdforecast

from custom_components.dwd_weather.connector import (
    FORECAST_SAVE_DELAY,
    DWDWeatherData,
)
from custom_components.dwd_weather.const import CONF_DATA_TYPE_FORECAST

STATION = "10410"
TIME = "%Y-%m-%dT%H:00:00.000Z"


def _kml(temperature: float) -> bytes:
    """Build a minimal forecast file, starting a few hours ago."""
    start = datetime.now(UTC) - timedelta(hours=3)
    steps = "".join(
        f"<dwd:TimeStep>{(start + timedelta(hours=i)).strftime(TIME)}</dwd:TimeStep>"
        for i in range(48)
    )
    values = " ".join([str(temperature)] * 48)
    return (
        '<?xml version="1.0"?><kml:kml xmlns:kml="http://www.opengis.net/kml/2.2" '
        'xmlns:dwd="https://opendata.dwd.de/weather/lib/pointforecast_dwd_extension_V1_0.xsd">'
        "<kml:Document><kml:ExtendedData><dwd:ProductDefinition>"
        f"<dwd:IssueTime>{start.strftime(TIME)}</dwd:IssueTime>"
        f"<dwd:ForecastTimeSteps>{steps}</dwd:ForecastTimeSteps>"
        "</dwd:ProductDefinition></kml:ExtendedData><kml:Placemark>"
        f"<kml:name>{STATION}</kml:name><kml:description>TEST</kml:description>"
        f'<kml:ExtendedData><dwd:Forecast dwd:elementName="TTT"><dwd:value>{values}'
        "</dwd:value></dwd:Forecast></kml:ExtendedData></kml:Placemark>"
        "</kml:Document></kml:kml>"
    ).encode()


@pytest.fixture(name="downloads")
def downloads_fixture(monkeypatch):
    """Fake only the network part of the library."""
    state = {"calls": [], "temperature": 280.0, "etag_seen": [], "fail": False}

    def fake(kind):
        def download(self, station_id):
            state["calls"].append(kind)
            state["etag_seen"].append(self.etags.get(kind))
            if state["fail"]:
                raise dwdforecast.ForecastDownloadError("timeout")
            if self.etags.get(kind) == str(state["temperature"]):
                return None  # not modified
            self.etags[kind] = str(state["temperature"])
            return _kml(state["temperature"])

        return download

    weather = dwdforecast.Weather
    monkeypatch.setattr(weather, "download_small_kml", fake("small"))
    monkeypatch.setattr(weather, "download_large_kml", fake("large"))
    for name in (
        "download_weather_report",
        "download_uv_index",
        "download_apparent_temperature",
        "download_fire_indexes",
        "download_latest_report",
    ):
        monkeypatch.setattr(weather, name, lambda *args: None)
    return state


async def _start(hass: HomeAssistant, hourly: bool) -> DWDWeatherData:
    """Run the part of setup that Home Assistant waits for."""
    entry = MagicMock(
        entry_id="cache",
        data={
            "station_id": STATION,
            "station_name": "Test",
            "hourly_update": hourly,
            "data_type": CONF_DATA_TYPE_FORECAST,
        },
    )
    data = DWDWeatherData(hass, entry)
    await data.async_initialize()
    await data.async_update()
    return data


async def _stop(hass: HomeAssistant) -> None:
    """Let Home Assistant write what is waiting, as it does on shutdown."""
    hass.bus.async_fire(EVENT_HOMEASSISTANT_FINAL_WRITE)
    await hass.async_block_till_done()


def _temperature(data: DWDWeatherData) -> float:
    key = data.dwd_weather.strip_to_hour_str(datetime.now(UTC))
    return data.dwd_weather.forecast_data[key]["TTT"]


@pytest.mark.parametrize("hourly", [True, False])
async def test_restart_uses_saved_forecast(hass, downloads, hourly):
    """The second start needs no download before the background refresh."""
    first = await _start(hass, hourly)
    await first.async_update()
    await _stop(hass)

    downloads["calls"].clear()
    second = await _start(hass, hourly)
    assert downloads["calls"] == []
    assert _temperature(second) == 280.0

    downloads["etag_seen"].clear()
    await second.async_update()
    # Hourly data is always checked, with the saved ETag. The single station
    # file follows the library's rule: only when the forecast is 6 hours old.
    assert downloads["calls"] == (["large"] if hourly else [])
    assert downloads["etag_seen"] == (["280.0"] if hourly else [])
    assert _temperature(second) == 280.0


async def test_background_refresh_replaces_old_forecast(hass, downloads):
    """New data replaces the saved data, and is saved for the next start."""
    first = await _start(hass, True)
    await first.async_update()

    await _stop(hass)

    downloads["temperature"] = 290.0
    second = await _start(hass, True)
    assert _temperature(second) == 280.0
    await second.async_update()
    assert list(second.dwd_weather.forecast_data.values())[-1]["TTT"] == 290.0

    await _stop(hass)

    third = await _start(hass, True)
    assert _temperature(third) == 290.0


async def test_saved_forecast_survives_failing_download(hass, downloads):
    """Setup works from disk while the server is unreachable."""
    first = await _start(hass, True)
    await first.async_update()

    await _stop(hass)

    downloads["fail"] = True
    second = await _start(hass, True)
    assert _temperature(second) == 280.0
    with pytest.raises(Exception, match="Failed to download"):
        await second.async_update()
    assert _temperature(second) == 280.0


@pytest.mark.parametrize(
    "change",
    [
        {"saved_at": "2000-01-01T00:00:00+00:00"},
        {"kml_zlib": "bm90IHhtbA=="},
        {"kml_zlib": base64.b64encode(zlib.compress(b"not xml")).decode()},
        {"saved_at": None},
    ],
)
async def test_unusable_cache_downloads_again(hass, downloads, change):
    """An old or damaged saved file is ignored."""
    first = await _start(hass, False)
    await _stop(hass)
    await first._forecast_store.async_save(
        {**await first._forecast_store.async_load(), **change}
    )

    downloads["calls"].clear()
    downloads["etag_seen"].clear()
    second = await _start(hass, False)
    assert downloads["calls"] == ["small"]
    assert downloads["etag_seen"] == [None]
    assert _temperature(second) == 280.0


async def test_forecast_is_saved_compressed(hass, hass_storage, downloads):
    """The saved forecast is the downloaded file, compressed."""
    data = await _start(hass, False)
    await _stop(hass)

    saved = hass_storage[data._forecast_store.key]["data"]
    assert "kml" not in saved
    compressed = base64.b64decode(saved["kml_zlib"])
    assert zlib.decompress(compressed) == _kml(280.0)
    assert len(compressed) < len(_kml(280.0)) / 5


async def test_forecast_is_saved_after_delay(hass, hass_storage, downloads):
    """A download is not written at once, but by one scheduled save."""
    data = await _start(hass, True)
    await data.async_update()
    key = data._forecast_store.key
    assert key not in hass_storage

    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(hours=1))
    await hass.async_block_till_done()
    assert key not in hass_storage

    async_fire_time_changed(hass, dt_util.utcnow() + FORECAST_SAVE_DELAY)
    await hass.async_block_till_done()
    assert key in hass_storage

    # Nothing new: neither unload nor shutdown writes again
    hass_storage.pop(key)
    await data.async_update()
    await data.async_save_forecast()
    await _stop(hass)
    assert key not in hass_storage


async def test_reload_saves_waiting_forecast(hass, hass_storage, downloads):
    """Unloading the entry writes the forecast, as a reload does not stop HA."""
    data = await _start(hass, False)
    assert data._forecast_store.key not in hass_storage

    await data.async_save_forecast()
    assert data._forecast_store.key in hass_storage

    downloads["calls"].clear()
    second = await _start(hass, False)
    assert downloads["calls"] == []
    assert _temperature(second) == 280.0
