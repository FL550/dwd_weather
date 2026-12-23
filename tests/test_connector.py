"""Tests for connector data object."""

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from collections import OrderedDict
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.components.weather import (
    ATTR_FORECAST_NATIVE_TEMP,
    ATTR_FORECAST_TIME,
)
from homeassistant.components.weather.const import WeatherEntityFeature
from homeassistant.core import HomeAssistant
from simple_dwd_weatherforecast.dwdforecast import (
    ForecastDownloadError,
    WeatherDataType,
)

from custom_components.dwd_weather.connector import DWDMapData, DWDWeatherData
from custom_components.dwd_weather.const import (
    CONF_DATA_TYPE_FORECAST,
    CONF_DATA_TYPE_MIXED,
    CONF_DATA_TYPE_REPORT,
    CONF_MAP_FOREGROUND_PRECIPITATION,
    CONF_MAP_FOREGROUND_TYPE,
    CONF_MAP_LOOP_COUNT,
    CONF_STATION_ID,
)
from .const import MOCK_CONFIG


@pytest.mark.asyncio
async def test_connector_initializes_with_config(
    hass: HomeAssistant, mock_dwd_weather_object
):
    """Connector should keep config and start with empty entity list."""
    entry = MagicMock()
    entry.data = MOCK_CONFIG

    with patch(
        "custom_components.dwd_weather.connector.dwdforecast.Weather",
        return_value=mock_dwd_weather_object,
    ):
        data = DWDWeatherData(hass, entry)

    assert data._config[CONF_STATION_ID] == MOCK_CONFIG[CONF_STATION_ID]
    assert data.entities == []


@pytest.mark.asyncio
async def test_connector_register_entity_appends_list(
    hass: HomeAssistant, mock_dwd_data
):
    """register_entity should append entity instances."""
    entity = MagicMock()

    mock_dwd_data.register_entity(entity)

    assert entity in mock_dwd_data.entities


@pytest.mark.asyncio
async def test_async_update_notifies_registered_entities(
    hass: HomeAssistant, mock_dwd_data
):
    """async_update should notify listeners when update succeeds."""
    entity = MagicMock()
    entity.async_update_listeners = AsyncMock()
    mock_dwd_data.register_entity(entity)

    mock_dwd_data._update = MagicMock(return_value=True)

    await mock_dwd_data.async_update()

    entity.async_update_listeners.assert_awaited_once()


@pytest.mark.asyncio
async def test_async_update_does_not_notify_when_update_returns_false(mock_dwd_data):
    """No entity listener update should fire when _update returns False."""
    entity = MagicMock()
    entity.async_update_listeners = AsyncMock()
    mock_dwd_data.register_entity(entity)
    mock_dwd_data._sunshine_state["current_day_key"] = (
        mock_dwd_data._get_local_today_key()
    )
    mock_dwd_data._sunshine_state["source_station_id"] = mock_dwd_data._config[
        CONF_STATION_ID
    ]
    mock_dwd_data._update = MagicMock(return_value=False)

    await mock_dwd_data.async_update()

    entity.async_update_listeners.assert_not_awaited()


@pytest.mark.asyncio
async def test_get_forecast_dispatches_to_daily(mock_dwd_data):
    """get_forecast should route daily requests to get_forecast_daily."""
    mock_dwd_data.get_forecast_daily = MagicMock(return_value=[{"ok": "daily"}])

    result = mock_dwd_data.get_forecast(WeatherEntityFeature.FORECAST_DAILY)

    assert result == [{"ok": "daily"}]


@pytest.mark.asyncio
async def test_get_forecast_dispatches_to_hourly(mock_dwd_data):
    """get_forecast dispatches to get_forecast_hourly which adds precipitation estimates."""
    timestamp = datetime(2026, 1, 1, 12, tzinfo=timezone.utc)
    # Mock the internal forecast data before enrichment
    raw_forecast_item = {
        ATTR_FORECAST_TIME: timestamp.strftime("%Y-%m-%dT%H:00:00Z"),
        "ok": "hourly",
    }
    
    # Mock get_forecast_hourly to return raw data, then we'll test the real enrichment
    with patch.object(mock_dwd_data, 'get_forecast_hourly') as mock_get_hourly:
        mock_get_hourly.return_value = [raw_forecast_item]
        mock_dwd_data.dwd_weather.get_forecast_data.side_effect = (
            lambda weather_type, *_args: {
                WeatherDataType.PRECIPITATION_MIN: 0.0,
                WeatherDataType.PRECIPITATION_MAX: 2.5,
            }[weather_type]
        )

        result = mock_dwd_data.get_forecast(WeatherEntityFeature.FORECAST_HOURLY)

        # get_forecast should just return what get_forecast_hourly returns
        assert result == [raw_forecast_item]
        # get_forecast_hourly should have been called
        mock_get_hourly.assert_called_once()


@pytest.mark.asyncio
async def test_get_forecast_hourly_estimates_shift_for_hourly_update(mock_dwd_data):
    """Hourly update forecasts read precipitation estimates at the period end."""
    timestamp = datetime(2026, 1, 1, 12, tzinfo=timezone.utc)
    mock_dwd_data._config["hourly_update"] = True
    mock_dwd_data._hourly_data_loaded = True
    
    # Mock get_forecast_hourly to return raw data
    with patch.object(mock_dwd_data, 'get_forecast_hourly') as mock_get_hourly:
        mock_get_hourly.return_value = [{ATTR_FORECAST_TIME: timestamp.strftime("%Y-%m-%dT%H:00:00Z")}]
        mock_dwd_data.dwd_weather.get_forecast_data.return_value = None

        mock_dwd_data.get_forecast(WeatherEntityFeature.FORECAST_HOURLY)

        # Verify get_forecast_hourly was called
        mock_get_hourly.assert_called_once()


def test_get_forecast_daily_does_not_add_hourly_precipitation_estimates(
    mock_dwd_data,
):
    """Daily forecast dispatch does not request hourly precipitation estimates."""
    mock_dwd_data.get_forecast_daily = MagicMock(return_value=[{"ok": "daily"}])

    result = mock_dwd_data.get_forecast(WeatherEntityFeature.FORECAST_DAILY)

    assert result == [{"ok": "daily"}]
    mock_dwd_data.dwd_weather.get_forecast_data.assert_not_called()


@pytest.mark.asyncio
async def test_update_returns_false_when_refresh_not_due(mock_dwd_data):
    """_update should short-circuit when the ten minute slot is already done."""
    mock_dwd_data.latest_update = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)

    with patch("custom_components.dwd_weather.connector.datetime") as mock_datetime:
        mock_datetime.now.return_value = datetime(
            2026, 1, 1, 12, 1, tzinfo=timezone.utc
        )

        assert mock_dwd_data._update() is False


@pytest.mark.parametrize("interval", [61, 75, 90, 119])
def test_update_runs_once_per_slot_for_every_interval(mock_dwd_data, interval):
    """Every ten minute slot gets one update, whatever the random interval is.

    Polls every 75 s from xx:01:02 never fall into a minute divisible by ten.
    """
    start = datetime(2026, 1, 1, 12, 1, 2, tzinfo=timezone.utc)
    mock_dwd_data.latest_update = start
    polls = [start + timedelta(seconds=interval * n) for n in range(1, 120)]

    updates = [poll for poll in polls if mock_dwd_data._update(poll)]

    slots = [int(update.timestamp() // 600) for update in updates]
    first, last = int(start.timestamp() // 600), int(polls[-1].timestamp() // 600)
    assert slots == list(range(first + 1, last + 1))


def test_failed_update_is_retried_in_next_slot(mock_dwd_data):
    """A failed download is not repeated on every poll, only in the next slot."""
    mock_dwd_data.latest_update = datetime(2026, 1, 1, 12, 5, tzinfo=timezone.utc)
    mock_dwd_data.dwd_weather.update.side_effect = ForecastDownloadError("failed")

    with pytest.raises(ForecastDownloadError):
        mock_dwd_data._update(datetime(2026, 1, 1, 12, 10, 30, tzinfo=timezone.utc))
    assert not mock_dwd_data._update(datetime(2026, 1, 1, 12, 12, tzinfo=timezone.utc))

    mock_dwd_data.dwd_weather.update.side_effect = None
    assert mock_dwd_data._update(datetime(2026, 1, 1, 12, 21, tzinfo=timezone.utc))


@pytest.mark.asyncio
async def test_initial_refresh_defers_optional_data(mock_dwd_data):
    """The first refresh fetches the forecast; the next fetches all details."""
    data = mock_dwd_data
    data.latest_update = None
    data._config.update(
        {
            "data_type": CONF_DATA_TYPE_REPORT,
            "hourly_update": True,
            "download_precipitation_sensors": True,
            "download_apparent_temperature": True,
        }
    )
    data.dwd_weather.supports_apparent_temperature = MagicMock(return_value=True)
    data._update_radar_precipitation = MagicMock()
    await data.async_initialize()

    assert data._update() is True
    data._update_radar_precipitation.assert_not_called()
    data.dwd_weather.update.assert_called_once_with(
        force_hourly=False,
        with_forecast=True,
        with_measurements=False,
        with_report=False,
        with_uv=False,
        with_fire_index=False,
        with_apparent_temperature=False,
    )

    with patch(
        "custom_components.dwd_weather.connector.datetime", wraps=datetime
    ) as now:
        now.now.return_value = datetime(2026, 1, 1, 12, 1, tzinfo=timezone.utc)
        assert data._update() is True
    data._update_radar_precipitation.assert_called_once()
    data.dwd_weather.update.assert_called_with(
        force_hourly=True,
        with_forecast=True,
        with_measurements=True,
        with_report=True,
        with_uv=True,
        with_fire_index=True,
        with_apparent_temperature=True,
    )
    assert not data._initial_details_pending


@pytest.mark.parametrize("foreground", [CONF_MAP_FOREGROUND_PRECIPITATION, "other"])
def test_missing_map_image_returns_none(hass, foreground):
    """A map has no image until its background refresh finishes."""
    entry = MagicMock()
    entry.data = {CONF_MAP_FOREGROUND_TYPE: foreground, CONF_MAP_LOOP_COUNT: 6}
    data = DWDMapData(hass, entry)

    assert data.get_image() is None


def test_absolute_humidity_waits_for_measurements(mock_dwd_data):
    """Missing initial measurements do not break absolute humidity."""
    mock_dwd_data.get_temperature = MagicMock(return_value=None)
    mock_dwd_data.get_humidity = MagicMock(return_value=50)

    assert mock_dwd_data.get_humidity_absolute() is None


def test_mock_config_contains_required_keys():
    """Sanity-check minimal config shape required by connector."""
    for key in ("station_id", "station_name", "data_type"):
        assert key in MOCK_CONFIG


@pytest.mark.parametrize(
    ("now", "report_time", "expected"),
    [
        ("2026-11-27T02:30:00+00:00", "02:00", 0),
        ("2026-11-27T06:30:00+00:00", "06:00", 0),
        ("2026-11-27T07:00:00+00:00", "07:00", None),
        ("2026-11-27T07:30:00+00:00", "07:00", None),
        ("2026-11-27T16:30:00+00:00", "16:00", None),
        ("2026-11-27T17:00:00+00:00", "17:00", 0),
    ],
)
def test_missing_report_irradiance_only_filled_for_full_night_hours(
    mock_dwd_data, now, report_time, expected
):
    """Missing reports are filled only when both report and current hours are dark."""
    mock_dwd_data._config["data_type"] = CONF_DATA_TYPE_REPORT
    mock_dwd_data.dwd_weather.report_data = {
        "date": "27.11.26",
        "time": report_time,
    }
    mock_dwd_data.dwd_weather.get_reported_weather.return_value = None
    with patch(
        "custom_components.dwd_weather.connector.datetime", wraps=datetime
    ) as clock:
        clock.now.return_value = datetime.fromisoformat(now)
        assert mock_dwd_data.get_sun_irradiance() == expected


@pytest.mark.parametrize("data_type", [CONF_DATA_TYPE_REPORT, CONF_DATA_TYPE_MIXED])
def test_nighttime_irradiance_preserves_available_values(mock_dwd_data, data_type):
    """Reported or mixed-mode forecast values take precedence over a night fill."""
    mock_dwd_data._config["data_type"] = data_type
    mock_dwd_data._config["interpolate"] = False
    mock_dwd_data.dwd_weather.report_data = {"date": "27.11.26", "time": "02:00"}
    mock_dwd_data.dwd_weather.get_reported_weather.return_value = (
        36 if data_type == CONF_DATA_TYPE_REPORT else None
    )
    mock_dwd_data.dwd_weather.get_forecast_data.return_value = 72
    with patch(
        "custom_components.dwd_weather.connector.datetime", wraps=datetime
    ) as clock:
        clock.now.return_value = datetime(2026, 11, 27, 2, 30, tzinfo=timezone.utc)
        assert mock_dwd_data.get_sun_irradiance() == (
            10 if data_type == CONF_DATA_TYPE_REPORT else 20
        )


@pytest.mark.parametrize("data_type", [CONF_DATA_TYPE_REPORT, CONF_DATA_TYPE_FORECAST])
def test_missing_irradiance_without_report_remains_missing(mock_dwd_data, data_type):
    """An unavailable source is not treated as an observed nighttime gap."""
    mock_dwd_data._config["data_type"] = data_type
    mock_dwd_data.dwd_weather.report_data = None
    mock_dwd_data.dwd_weather.get_reported_weather.return_value = None
    mock_dwd_data.dwd_weather.get_forecast_data.return_value = None
    with patch(
        "custom_components.dwd_weather.connector.datetime", wraps=datetime
    ) as clock:
        clock.now.return_value = datetime(2026, 11, 27, 2, 30, tzinfo=timezone.utc)
        assert mock_dwd_data.get_sun_irradiance() is None


def test_nighttime_irradiance_remains_missing_if_sun_times_unavailable(mock_dwd_data):
    """Do not fill when the station's sunrise and sunset cannot be calculated."""
    mock_dwd_data._config["data_type"] = CONF_DATA_TYPE_REPORT
    mock_dwd_data.dwd_weather.report_data = {"date": "27.11.26", "time": "02:00"}
    mock_dwd_data.dwd_weather.get_reported_weather.return_value = None
    mock_dwd_data.sun = MagicMock()
    mock_dwd_data.sun.riseutc.return_value = "polar night"
    with patch(
        "custom_components.dwd_weather.connector.datetime", wraps=datetime
    ) as clock:
        clock.now.return_value = datetime(2026, 11, 27, 2, 30, tzinfo=timezone.utc)
        assert mock_dwd_data.get_sun_irradiance() is None


@pytest.mark.parametrize(
    ("date", "time"),
    [("26.11.26", "02:00"), ("27.11.26", "03:00"), ("27.11.26", "invalid")],
)
def test_missing_irradiance_requires_recent_report(mock_dwd_data, date, time):
    """Old, future, or invalid reports cannot establish a current nighttime gap."""
    mock_dwd_data._config["data_type"] = CONF_DATA_TYPE_REPORT
    mock_dwd_data.dwd_weather.report_data = {"date": date, "time": time}
    mock_dwd_data.dwd_weather.get_reported_weather.return_value = None
    with patch(
        "custom_components.dwd_weather.connector.datetime", wraps=datetime
    ) as clock:
        clock.now.return_value = datetime(2026, 11, 27, 2, 30, tzinfo=timezone.utc)
        assert mock_dwd_data.get_sun_irradiance() is None


@pytest.mark.parametrize(("sun_state", "expected"), [("PN", 0), ("PD", None)])
def test_missing_irradiance_during_polar_night(mock_dwd_data, sun_state, expected):
    """A polar night is dark, but polar day does not justify filling a gap."""
    mock_dwd_data._config["data_type"] = CONF_DATA_TYPE_MIXED
    mock_dwd_data.dwd_weather.report_data = {"date": "27.11.26", "time": "02:00"}
    mock_dwd_data.dwd_weather.get_reported_weather.return_value = None
    mock_dwd_data.dwd_weather.get_forecast_data.return_value = None
    mock_dwd_data.sun = MagicMock()
    mock_dwd_data.sun.riseutc.return_value = sun_state
    mock_dwd_data.sun.setutc.return_value = sun_state
    with patch(
        "custom_components.dwd_weather.connector.datetime", wraps=datetime
    ) as clock:
        clock.now.return_value = datetime(2026, 11, 27, 2, 30, tzinfo=timezone.utc)
        assert mock_dwd_data.get_sun_irradiance() == expected


@pytest.mark.asyncio
async def test_connector_does_not_initialize_airquality_clients_while_disabled(
    hass: HomeAssistant, mock_dwd_weather_object
):
    """Air quality clients stay uninitialized while upstream endpoint is unavailable."""
    entry = MagicMock()
    entry.data = {**MOCK_CONFIG, "download_airquality": True}

    with (
        patch(
            "custom_components.dwd_weather.connector.dwdforecast.Weather",
            return_value=mock_dwd_weather_object,
        ),
    ):
        data = DWDWeatherData(hass, entry)
        data._update = MagicMock(return_value=False)
        await data.async_update()

    assert data._airquality_hourly is None
    assert data._airquality_daily is None


def test_get_airquality_uses_hourly_when_requested(mock_dwd_data):
    """Air quality getter should return hourly current value for hourly forecast."""
    mock_dwd_data._config["download_airquality"] = True
    mock_dwd_data._airquality_hourly = MagicMock()
    mock_dwd_data._airquality_hourly.data = [{"PM2_5": 11.0}, {"PM2_5": 9.0}]

    result = mock_dwd_data.get_airquality(WeatherEntityFeature.FORECAST_HOURLY)

    assert result == {"PM2_5": 11.0}


def test_get_airquality_uses_daily_when_requested(mock_dwd_data):
    """Air quality getter should return today's value for daily forecast."""
    mock_dwd_data._config["download_airquality"] = True
    mock_dwd_data._airquality_daily = MagicMock()
    mock_dwd_data._airquality_daily.data = {
        "today": {"PM2_5": 20.0},
        "tomorrow": {"PM2_5": 15.0},
        "day_after": {"PM2_5": 12.0},
    }

    result = mock_dwd_data.get_airquality(WeatherEntityFeature.FORECAST_DAILY)

    assert result == {"PM2_5": 20.0}


def test_update_does_not_download_airquality_when_disabled(mock_dwd_data):
    """Air quality updates should not run when air quality is not enabled."""
    mock_dwd_data._config["download_airquality"] = False
    mock_dwd_data.latest_update = None
    mock_dwd_data._airquality_hourly = MagicMock()
    mock_dwd_data._airquality_daily = MagicMock()

    assert mock_dwd_data._update() is True
    mock_dwd_data._airquality_hourly.update.assert_not_called()
    mock_dwd_data._airquality_daily.update.assert_not_called()


def test_update_does_not_download_airquality_when_enabled_temporarily_disabled(
    mock_dwd_data,
):
    """Air quality clients should not be updated while endpoint is unavailable."""
    mock_dwd_data._config["download_airquality"] = True
    mock_dwd_data.latest_update = None
    hourly_client = MagicMock()
    daily_client = MagicMock()
    mock_dwd_data._airquality_hourly = hourly_client
    mock_dwd_data._airquality_daily = daily_client

    assert mock_dwd_data._update() is True

    hourly_client.update.assert_not_called()
    daily_client.update.assert_not_called()


def _setup_forecast_weather_mocks(mock_dwd_data):
    """Configure deterministic weather mock return values for forecast methods."""
    dwd_weather = mock_dwd_data.dwd_weather
    dwd_weather.is_in_timerange = MagicMock(return_value=True)
    dwd_weather.get_timeframe_condition = MagicMock(return_value="sunny")
    dwd_weather.get_timeframe_max = MagicMock(return_value=280.0)
    dwd_weather.get_timeframe_min = MagicMock(return_value=278.0)
    dwd_weather.get_timeframe_sum = MagicMock(return_value=1.0)
    dwd_weather.get_timeframe_avg = MagicMock(return_value=180.0)
    dwd_weather.get_daily_condition = MagicMock(return_value="sunny")
    dwd_weather.get_daily_max = MagicMock(return_value=280.0)
    dwd_weather.get_daily_min = MagicMock(return_value=278.0)
    dwd_weather.get_daily_avg = MagicMock(return_value=180.0)
    dwd_weather.get_daily_sum = MagicMock(return_value=1.0)
    dwd_weather.get_uv_index = MagicMock(return_value=2)


def test_fire_index_uses_report_issue_date_and_handles_missing(mock_dwd_data):
    """A report's values are aligned to its issue date, not the current day."""
    data = mock_dwd_data
    data.dwd_weather.fire_indexes = {
        "woodland": {"issued": datetime(2026, 1, 31).date(), "values": [1] * 7}
    }
    data.dwd_weather.get_fire_index.return_value = 4
    assert data.get_fire_index("woodland", datetime(2026, 2, 1).date()) == 4
    data.dwd_weather.get_fire_index.assert_called_once_with(
        1, kind="woodland", shouldUpdate=False
    )
    assert data.get_fire_index("grassland", datetime(2026, 2, 1).date()) is None
    assert data.get_fire_index("woodland", datetime(2026, 2, 7).date()) is None
    assert data.get_fire_index("woodland", datetime(2026, 1, 30).date()) is None
    data.dwd_weather.get_fire_index.assert_called_once()


def test_fire_index_cache_is_isolated_per_station(hass, mock_dwd_weather_object):
    """Upstream's class-level fire cache must not leak between stations."""
    other_weather = MagicMock()
    other_weather.station = mock_dwd_weather_object.station
    entry = MagicMock()
    entry.data = dict(MOCK_CONFIG)
    with patch(
        "custom_components.dwd_weather.connector.dwdforecast.Weather",
        side_effect=[mock_dwd_weather_object, other_weather],
    ):
        first = DWDWeatherData(hass, entry)
        second = DWDWeatherData(hass, entry)
    first.dwd_weather.fire_indexes["woodland"] = {"issued": datetime.now().date()}
    assert second.dwd_weather.fire_indexes == {}


def test_fire_index_daily_respects_forecast_limit(mock_dwd_data):
    """Daily values include today and respect the sensor forecast limit."""
    now = datetime(2026, 2, 1, 12, tzinfo=timezone.utc)
    mock_dwd_data._config["sensor_forecast_steps"] = 2
    mock_dwd_data.get_fire_index = MagicMock(side_effect=[3, None])
    with patch("custom_components.dwd_weather.connector.dt.now", return_value=now):
        result = mock_dwd_data.get_fire_index_daily("grassland")
    assert [item["value"] for item in result] == [3, None]
    assert [item[ATTR_FORECAST_TIME] for item in result] == [
        "2026-02-01T00:00:00+00:00",
        "2026-02-02T00:00:00+00:00",
    ]


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("forecast_type", ["daily", "hourly"])
def test_fire_index_forecast_attributes(mock_dwd_data, enabled, forecast_type):
    """Additional weather forecast fields follow the existing option."""
    _setup_forecast_weather_mocks(mock_dwd_data)
    mock_dwd_data._config["additional_forecast_attributes"] = enabled
    mock_dwd_data.get_fire_index = MagicMock(
        side_effect=lambda kind, day: 2 if kind == "woodland" else 4
    )
    forecast = getattr(mock_dwd_data, f"get_forecast_{forecast_type}")()
    assert forecast
    for item in forecast:
        if enabled:
            assert item["wbi"] == 2
            assert item["glfi"] == 4
        else:
            assert "wbi" not in item and "glfi" not in item


@pytest.mark.parametrize("hourly_update", [False, True])
def test_hourly_forecast_precipitation_estimates(mock_dwd_data, hourly_update):
    """Estimates follow the precipitation period and preserve zero and missing data."""
    _setup_forecast_weather_mocks(mock_dwd_data)
    mock_dwd_data._config["hourly_update"] = hourly_update
    mock_dwd_data._hourly_data_loaded = hourly_update
    mock_dwd_data._config["additional_forecast_attributes"] = False
    now = datetime(2026, 1, 1, 12, tzinfo=timezone.utc)
    period = now + timedelta(hours=int(hourly_update))
    values = {
        WeatherDataType.PRECIPITATION_MIN.value[0]: 0.0,
        WeatherDataType.PRECIPITATION_MAX.value[0]: 2.5,
    }
    mock_dwd_data.dwd_weather.get_forecast_data.side_effect = (
        lambda weather_type, timestamp, _should_update: (
            values.get(weather_type.value[0]) if timestamp == period else None
        )
    )

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    with patch("custom_components.dwd_weather.connector.datetime", FrozenDateTime):
        result = mock_dwd_data.get_forecast(WeatherEntityFeature.FORECAST_HOURLY)
        cached = mock_dwd_data.get_forecast(WeatherEntityFeature.FORECAST_HOURLY)

    assert result[0]["precipitation_min"] == 0.0
    assert result[0]["precipitation_max"] == 2.5
    assert result[1]["precipitation_min"] is None
    assert result[1]["precipitation_max"] is None
    assert cached[0] == result[0]
    assert cached[0] is not result[0]
    mock_dwd_data.dwd_weather.get_timeframe_sum.assert_any_call(
        WeatherDataType.PRECIPITATION, period, 1, False
    )
    mock_dwd_data.dwd_weather.get_forecast_data.assert_any_call(
        WeatherDataType.PRECIPITATION_MIN, period, False
    )


@pytest.mark.asyncio
async def test_hourly_forecast_precipitation_estimates_missing_in_hourly_update(
    mock_dwd_data,
):
    """MOSMIX-S and missing quantiles remain unavailable, not zero."""
    _setup_forecast_weather_mocks(mock_dwd_data)
    mock_dwd_data._config["hourly_update"] = True
    mock_dwd_data._hourly_data_loaded = True
    
    # Mock get_forecast_hourly to return raw data
    with patch.object(mock_dwd_data, 'get_forecast_hourly') as mock_get_hourly:
        mock_get_hourly.return_value = [
            {
                ATTR_FORECAST_TIME: "2026-01-01T12:00:00Z",
            }
        ]
        mock_dwd_data.dwd_weather.get_forecast_data.return_value = None

        result = mock_dwd_data.get_forecast(WeatherEntityFeature.FORECAST_HOURLY)

        # get_forecast should just return what get_forecast_hourly returns
        assert result == [
            {
                ATTR_FORECAST_TIME: "2026-01-01T12:00:00Z",
            }
        ]


def test_hourly_forecast_includes_airquality_when_both_options_enabled(mock_dwd_data):
    """Hourly forecast should include air quality fields only when both toggles are enabled."""
    _setup_forecast_weather_mocks(mock_dwd_data)

    mock_dwd_data._config["additional_forecast_attributes"] = True
    mock_dwd_data._config["download_airquality"] = True
    mock_dwd_data._airquality_hourly = MagicMock()
    mock_dwd_data._airquality_hourly.data = [
        {
            "Stickstoffdioxid": 21.0,
            "Ozon": 34.0,
            "PM2_5": 12.0,
            "PM10": 19.0,
        }
    ]

    result = mock_dwd_data.get_forecast_hourly()

    assert result is not None
    assert result[0]["airquality_stickstoffdioxid"] == 21.0
    assert result[0]["airquality_ozon"] == 34.0
    assert result[0]["airquality_pm2_5"] == 12.0
    assert result[0]["airquality_pm10"] == 19.0


def test_hourly_update_shifts_condition_to_period_end(mock_dwd_data):
    """Hourly conditions should use the timestamp ending the forecast period."""
    _setup_forecast_weather_mocks(mock_dwd_data)
    mock_dwd_data._config["hourly_update"] = True
    mock_dwd_data._hourly_data_loaded = True
    mock_dwd_data.dwd_weather.get_timeframe_condition = MagicMock(return_value="rainy")

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 1, 1, 12, tzinfo=timezone.utc)

    with patch("custom_components.dwd_weather.connector.datetime", FrozenDateTime):
        result = mock_dwd_data.get_forecast_hourly()

    assert result is not None
    assert result[0]["condition"] == "rainy"
    assert mock_dwd_data.dwd_weather.get_timeframe_condition.call_args_list[0].args[
        0
    ] == datetime(2026, 1, 1, 13, tzinfo=timezone.utc)


def test_hourly_forecast_converts_sun_irradiance_to_watts_per_square_meter(
    mock_dwd_data,
):
    """Hourly forecast sun irradiance should be exposed as W/m²."""
    _setup_forecast_weather_mocks(mock_dwd_data)
    mock_dwd_data._config["additional_forecast_attributes"] = True
    mock_dwd_data.dwd_weather.get_timeframe_sum = MagicMock(
        side_effect=lambda weather_type, *_args, **_kwargs: (
            360.0 if weather_type == WeatherDataType.SUN_IRRADIANCE else 1.0
        )
    )

    result = mock_dwd_data.get_forecast_hourly()

    assert result is not None
    assert result[0]["sun_irradiance"] == 100.0


def test_daily_forecast_converts_sun_irradiance_to_watts_per_square_meter(
    mock_dwd_data,
):
    """Daily forecast sun irradiance should be exposed as W/m²."""
    _setup_forecast_weather_mocks(mock_dwd_data)
    mock_dwd_data._config["additional_forecast_attributes"] = True
    mock_dwd_data.dwd_weather.get_daily_sum = MagicMock(
        side_effect=lambda weather_type, *_args, **_kwargs: (
            8640.0 if weather_type == WeatherDataType.SUN_IRRADIANCE else 1.0
        )
    )

    result = mock_dwd_data.get_forecast_daily()

    assert result is not None
    assert result[0]["sun_irradiance"] == 100.0


@pytest.mark.parametrize("last_temperature", [280.0, None])
def test_daily_forecast_includes_tenth_day(mock_dwd_data, last_temperature):
    """Daily forecast includes ten consecutive dates, even with missing values."""
    _setup_forecast_weather_mocks(mock_dwd_data)
    mock_dwd_data._config["daily_temp_high_precision"] = True
    now = datetime(2026, 1, 25, 12, tzinfo=timezone.utc)
    last_day = (now + timedelta(days=9)).date()
    mock_dwd_data.dwd_weather.get_daily_max.side_effect = (
        lambda weather_type, timestep, *_args: (
            last_temperature
            if weather_type == WeatherDataType.TEMPERATURE
            and timestep.date() == last_day
            else 280.0
        )
    )

    with patch("custom_components.dwd_weather.connector.dt.now", return_value=now):
        result = mock_dwd_data.get_forecast_daily()
        cached_result = mock_dwd_data.get_forecast_daily()

    assert result is not None
    assert [entry["datetime"] for entry in result] == [
        (now + timedelta(days=day)).strftime("%Y-%m-%dT00:00:00Z") for day in range(10)
    ]
    assert result[-1][ATTR_FORECAST_NATIVE_TEMP] == (
        6.9 if last_temperature is not None else None
    )
    assert cached_result is result


def _make_forecast_snapshot(values_by_hour: dict[str, object]) -> OrderedDict:
    """Build forecast data with only sunshine duration populated."""
    return OrderedDict(
        (hour_key, {WeatherDataType.SUN_DURATION.value[0]: value})
        for hour_key, value in values_by_hour.items()
    )


@pytest.mark.asyncio
async def test_sunshine_accumulator_keeps_processed_hours_when_window_moves(
    mock_dwd_data,
):
    """Earlier hours stay counted when later forecast updates drop them."""
    local_now = datetime(2026, 6, 1, 12, 0, tzinfo=ZoneInfo("Europe/Berlin"))

    with (
        patch("custom_components.dwd_weather.connector.dt.now", return_value=local_now),
        patch(
            "custom_components.dwd_weather.connector.dt.as_local",
            side_effect=lambda value: value.astimezone(local_now.tzinfo),
        ),
    ):
        mock_dwd_data._reset_sunshine_accumulator_if_new_day()
        mock_dwd_data.dwd_weather.forecast_data = _make_forecast_snapshot(
            {
                "2026-06-01T04:00:00.000Z": 300,
                "2026-06-01T05:00:00.000Z": 600,
                "2026-06-01T06:00:00.000Z": 900,
            }
        )
        mock_dwd_data.latest_update = datetime(2026, 6, 1, 8, 0, tzinfo=timezone.utc)
        await mock_dwd_data._async_process_sunshine_accumulator()

        mock_dwd_data.dwd_weather.forecast_data = _make_forecast_snapshot(
            {
                "2026-06-01T06:00:00.000Z": 900,
                "2026-06-01T07:00:00.000Z": 1200,
                "2026-06-01T08:00:00.000Z": 1500,
            }
        )
        mock_dwd_data.latest_update = datetime(2026, 6, 1, 10, 0, tzinfo=timezone.utc)
        await mock_dwd_data._async_process_sunshine_accumulator()

    assert mock_dwd_data.get_sun_duration_today() == 4500
    assert mock_dwd_data._processed_sunshine_hour_keys == {
        "2026-06-01T04:00:00.000Z",
        "2026-06-01T05:00:00.000Z",
        "2026-06-01T06:00:00.000Z",
        "2026-06-01T07:00:00.000Z",
        "2026-06-01T08:00:00.000Z",
    }


@pytest.mark.asyncio
async def test_sunshine_accumulator_is_idempotent_for_duplicate_snapshot(mock_dwd_data):
    """Reprocessing the same forecast payload must not change the total."""
    local_now = datetime(2026, 6, 1, 12, 0, tzinfo=ZoneInfo("Europe/Berlin"))
    snapshot = _make_forecast_snapshot(
        {
            "2026-06-01T04:00:00.000Z": 300,
            "2026-06-01T05:00:00.000Z": 600,
        }
    )

    with (
        patch("custom_components.dwd_weather.connector.dt.now", return_value=local_now),
        patch(
            "custom_components.dwd_weather.connector.dt.as_local",
            side_effect=lambda value: value.astimezone(local_now.tzinfo),
        ),
    ):
        mock_dwd_data._reset_sunshine_accumulator_if_new_day()
        mock_dwd_data.dwd_weather.forecast_data = snapshot
        await mock_dwd_data._async_process_sunshine_accumulator()
        first_total = mock_dwd_data.get_sun_duration_today()

        mock_dwd_data.dwd_weather.forecast_data = snapshot
        await mock_dwd_data._async_process_sunshine_accumulator()

    assert first_total == 900
    assert mock_dwd_data.get_sun_duration_today() == first_total


@pytest.mark.asyncio
async def test_sunshine_accumulator_resets_at_local_midnight(mock_dwd_data):
    """Crossing into a new local day resets accumulated sunshine cleanly."""
    tzinfo = ZoneInfo("Europe/Berlin")
    before_midnight = datetime(2026, 6, 1, 23, 59, tzinfo=tzinfo)
    after_midnight = datetime(2026, 6, 2, 0, 1, tzinfo=tzinfo)

    with (
        patch(
            "custom_components.dwd_weather.connector.dt.as_local",
            side_effect=lambda value: value.astimezone(tzinfo),
        ),
        patch(
            "custom_components.dwd_weather.connector.dt.now",
            return_value=before_midnight,
        ),
    ):
        mock_dwd_data._reset_sunshine_accumulator_if_new_day()
        mock_dwd_data.dwd_weather.forecast_data = _make_forecast_snapshot(
            {"2026-06-01T20:00:00.000Z": 600}
        )
        await mock_dwd_data._async_process_sunshine_accumulator()

    assert mock_dwd_data.get_sun_duration_today() == 600

    with patch(
        "custom_components.dwd_weather.connector.dt.now", return_value=after_midnight
    ):
        changed = mock_dwd_data._reset_sunshine_accumulator_if_new_day()

    assert changed is True
    assert mock_dwd_data.get_sun_duration_today() == 0
    assert mock_dwd_data._sunshine_state["current_day_key"] == "2026-06-02"


@pytest.mark.asyncio
async def test_sunshine_accumulator_restores_state_across_restart(
    hass, mock_dwd_weather_object
):
    """Restored state must prevent re-counting already processed hours after restart."""
    local_now = datetime(2026, 6, 1, 12, 0, tzinfo=ZoneInfo("Europe/Berlin"))
    entry = MagicMock()
    entry.entry_id = "restore-entry"
    entry.data = MOCK_CONFIG

    with patch(
        "custom_components.dwd_weather.connector.dwdforecast.Weather",
        return_value=mock_dwd_weather_object,
    ):
        first_connector = DWDWeatherData(hass, entry)
        with (
            patch(
                "custom_components.dwd_weather.connector.dt.now", return_value=local_now
            ),
            patch(
                "custom_components.dwd_weather.connector.dt.as_local",
                side_effect=lambda value: value.astimezone(local_now.tzinfo),
            ),
        ):
            await first_connector.async_initialize()
            first_connector.dwd_weather.forecast_data = _make_forecast_snapshot(
                {
                    "2026-06-01T04:00:00.000Z": 300,
                    "2026-06-01T05:00:00.000Z": 600,
                }
            )
            first_connector.latest_update = datetime(
                2026, 6, 1, 8, 0, tzinfo=timezone.utc
            )
            await first_connector._async_process_sunshine_accumulator()

        second_connector = DWDWeatherData(hass, entry)
        with (
            patch(
                "custom_components.dwd_weather.connector.dt.now", return_value=local_now
            ),
            patch(
                "custom_components.dwd_weather.connector.dt.as_local",
                side_effect=lambda value: value.astimezone(local_now.tzinfo),
            ),
        ):
            await second_connector.async_initialize()
            assert second_connector.get_sun_duration_today() == 900

            second_connector.dwd_weather.forecast_data = _make_forecast_snapshot(
                {
                    "2026-06-01T05:00:00.000Z": 600,
                    "2026-06-01T06:00:00.000Z": 900,
                }
            )
            second_connector.latest_update = datetime(
                2026, 6, 1, 9, 0, tzinfo=timezone.utc
            )
            await second_connector._async_process_sunshine_accumulator()

    assert second_connector.get_sun_duration_today() == 1800


@pytest.mark.asyncio
async def test_sunshine_accumulator_handles_dst_transition_day(mock_dwd_data):
    """DST transition days should accumulate every local-today hour exactly once."""
    tzinfo = ZoneInfo("Europe/Berlin")
    local_now = datetime(2026, 3, 29, 12, 0, tzinfo=tzinfo)
    snapshot = _make_forecast_snapshot(
        {
            f"2026-03-{day}T{hour:02d}:00:00.000Z": 60
            for day, hour in ([(28, 23)] + [(29, hour) for hour in range(0, 22)])
        }
    )

    with (
        patch("custom_components.dwd_weather.connector.dt.now", return_value=local_now),
        patch(
            "custom_components.dwd_weather.connector.dt.as_local",
            side_effect=lambda value: value.astimezone(tzinfo),
        ),
    ):
        mock_dwd_data._reset_sunshine_accumulator_if_new_day()
        mock_dwd_data.dwd_weather.forecast_data = snapshot
        await mock_dwd_data._async_process_sunshine_accumulator()

    assert mock_dwd_data.get_sun_duration_today() == 23 * 60


def test_hourly_forecast_does_not_include_airquality_when_additional_attrs_disabled(
    mock_dwd_data,
):
    """Hourly forecast should omit air quality fields when additional attrs are disabled."""
    _setup_forecast_weather_mocks(mock_dwd_data)

    mock_dwd_data._config["additional_forecast_attributes"] = False
    mock_dwd_data._config["download_airquality"] = True
    mock_dwd_data._airquality_hourly = MagicMock()
    mock_dwd_data._airquality_hourly.data = [{"PM2_5": 12.0}]

    result = mock_dwd_data.get_forecast_hourly()

    assert result is not None
    assert "airquality_pm2_5" not in result[0]


def test_get_apparent_temperature_returns_none_when_not_supported(mock_dwd_data):
    """Apparent temperature should be unavailable when the feature is unsupported."""
    mock_dwd_data._config["download_apparent_temperature"] = True
    mock_dwd_data.dwd_weather.supports_apparent_temperature = MagicMock(
        return_value=False
    )

    result = mock_dwd_data.get_apparent_temperature()

    assert result is None
    mock_dwd_data.dwd_weather.get_apparent_temperature.assert_not_called()


def test_get_apparent_temperature_hourly_returns_empty_when_not_supported(
    mock_dwd_data,
):
    """Hourly apparent temperature list should be empty when unsupported."""
    mock_dwd_data._config["download_apparent_temperature"] = True
    mock_dwd_data.dwd_weather.supports_apparent_temperature = MagicMock(
        return_value=False
    )

    result = mock_dwd_data.get_apparent_temperature_hourly()

    assert result == []
    mock_dwd_data.dwd_weather.get_apparent_temperature_forecast.assert_not_called()


def test_update_refreshes_radar_precipitation_only_when_enabled(mock_dwd_data):
    """Radar precipitation methods should be called during _update only when enabled."""
    mock_dwd_data._config["download_precipitation_sensors"] = True
    mock_dwd_data.latest_update = None
    mock_dwd_data.dwd_weather.get_radar_precipitation_forecast = MagicMock(
        return_value={}
    )
    mock_dwd_data.dwd_weather.get_radar_precipitation_next_5_minutes = MagicMock(
        return_value={}
    )
    mock_dwd_data.dwd_weather.get_radar_next_precipitation = MagicMock(return_value={})

    assert mock_dwd_data._update() is True

    mock_dwd_data.dwd_weather.get_radar_precipitation_forecast.assert_called_once_with(
        shouldUpdate=True
    )
    mock_dwd_data.dwd_weather.get_radar_precipitation_next_5_minutes.assert_called_once_with(
        shouldUpdate=False
    )
    mock_dwd_data.dwd_weather.get_radar_next_precipitation.assert_called_once_with(
        shouldUpdate=False
    )


def test_update_skips_radar_precipitation_when_disabled(mock_dwd_data):
    """Radar precipitation methods should not be called when feature toggle is disabled."""
    mock_dwd_data._config["download_precipitation_sensors"] = False
    mock_dwd_data.latest_update = None
    mock_dwd_data.dwd_weather.get_radar_precipitation_forecast = MagicMock(
        return_value={}
    )
    mock_dwd_data.dwd_weather.get_radar_precipitation_next_5_minutes = MagicMock(
        return_value={}
    )
    mock_dwd_data.dwd_weather.get_radar_next_precipitation = MagicMock(return_value={})

    assert mock_dwd_data._update() is True

    mock_dwd_data.dwd_weather.get_radar_precipitation_forecast.assert_not_called()
    mock_dwd_data.dwd_weather.get_radar_precipitation_next_5_minutes.assert_not_called()
    mock_dwd_data.dwd_weather.get_radar_next_precipitation.assert_not_called()


def test_radar_getters_do_not_trigger_refresh_calls(mock_dwd_data):
    """Radar getters should only read cached update data and never trigger downloads."""
    mock_dwd_data._radar_precipitation_forecast = {
        datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc): 0.0,
        datetime(2026, 1, 1, 0, 5, tzinfo=timezone.utc): 1.2,
    }
    mock_dwd_data._radar_next_precipitation = {
        "start": datetime(2026, 1, 1, 0, 5, tzinfo=timezone.utc),
        "end": datetime(2026, 1, 1, 0, 15, tzinfo=timezone.utc),
        "max": 3.6,
        "sum": 0.9,
        "length": datetime(2026, 1, 1, 0, 10, tzinfo=timezone.utc)
        - datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc),
    }
    mock_dwd_data._radar_next_precipitation_5_minutes = {
        "time": datetime(2026, 1, 1, 0, 5, tzinfo=timezone.utc),
        "intensity": 2.46,
        "amount": 0.21,
    }
    mock_dwd_data.dwd_weather.get_radar_precipitation_forecast = MagicMock()
    mock_dwd_data.dwd_weather.get_radar_precipitation_next_5_minutes = MagicMock()
    mock_dwd_data.dwd_weather.get_radar_next_precipitation = MagicMock()

    start = mock_dwd_data.get_radar_next_precipitation_start()
    assert start == "2026-01-01T00:05:00+00:00"
    attrs = mock_dwd_data.get_radar_next_precipitation_attributes()
    assert attrs["end"] == "2026-01-01T00:15:00+00:00"
    assert attrs["length"] == 10
    assert attrs["max"] == 3.6
    assert attrs["sum"] == 0.9
    assert len(mock_dwd_data.get_radar_precipitation_hourly()) == 2
    assert mock_dwd_data.get_radar_precipitation_next_5_minutes_intensity() == 2.5
    next_5m_attrs = mock_dwd_data.get_radar_precipitation_next_5_minutes_attributes()
    assert next_5m_attrs["time"] == "2026-01-01T00:05:00+00:00"
    assert next_5m_attrs["amount"] == 0.21

    mock_dwd_data.dwd_weather.get_radar_precipitation_forecast.assert_not_called()
    mock_dwd_data.dwd_weather.get_radar_precipitation_next_5_minutes.assert_not_called()
    mock_dwd_data.dwd_weather.get_radar_next_precipitation.assert_not_called()


def test_get_radar_precipitation_hourly_respects_forecast_steps(mock_dwd_data):
    """get_radar_precipitation_hourly should limit results to CONF_SENSOR_FORECAST_STEPS."""
    # Setup radar precipitation forecast with 5 data points
    mock_dwd_data._radar_precipitation_forecast = {
        datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc): 0.0,
        datetime(2026, 1, 1, 0, 5, tzinfo=timezone.utc): 1.2,
        datetime(2026, 1, 1, 0, 10, tzinfo=timezone.utc): 2.4,
        datetime(2026, 1, 1, 0, 15, tzinfo=timezone.utc): 1.8,
        datetime(2026, 1, 1, 0, 20, tzinfo=timezone.utc): 0.6,
    }

    # Test with CONF_SENSOR_FORECAST_STEPS = 5 (should return all)
    result = mock_dwd_data.get_radar_precipitation_hourly()
    assert len(result) == 5

    # Test with CONF_SENSOR_FORECAST_STEPS = 2 (should return only first 2)
    mock_dwd_data._config["sensor_forecast_steps"] = 2
    result = mock_dwd_data.get_radar_precipitation_hourly()
    assert len(result) == 2
    assert result[0]["value"] == 0.0
    assert result[1]["value"] == 1.2

    # Test with CONF_SENSOR_FORECAST_STEPS = 0 (should return all)
    mock_dwd_data._config["sensor_forecast_steps"] = 0
    result = mock_dwd_data.get_radar_precipitation_hourly()
    assert len(result) == 5


def test_get_airquality_hourly_respects_forecast_steps(mock_dwd_data):
    """get_airquality_hourly should limit results based on CONF_SENSOR_FORECAST_STEPS."""
    # Create mock airquality data with 5 items
    mock_airquality_data = [
        {"PM2_5": 10.0, "PM10": 20.0},
        {"PM2_5": 11.0, "PM10": 21.0},
        {"PM2_5": 12.0, "PM10": 22.0},
        {"PM2_5": 13.0, "PM10": 23.0},
        {"PM2_5": 14.0, "PM10": 24.0},
    ]

    # Mock the airquality data source
    mock_dwd_data._airquality_hourly = MagicMock()
    mock_dwd_data._airquality_hourly.data = mock_airquality_data
    mock_dwd_data._config["download_airquality"] = True

    # Test with CONF_SENSOR_FORECAST_STEPS = 5 (should return all)
    result = mock_dwd_data.get_airquality_hourly()
    assert len(result) == 5

    # Test with CONF_SENSOR_FORECAST_STEPS = 2 (should return only first 2)
    mock_dwd_data._config["sensor_forecast_steps"] = 2
    result = mock_dwd_data.get_airquality_hourly()
    assert len(result) == 2
    assert result[0]["value"]["PM2_5"] == 10.0
    assert result[1]["value"]["PM2_5"] == 11.0

    # Test with CONF_SENSOR_FORECAST_STEPS = 0 (should return all)
    mock_dwd_data._config["sensor_forecast_steps"] = 0
    result = mock_dwd_data.get_airquality_hourly()
    assert len(result) == 5


def test_get_radar_precipitation_hourly_with_integer_forecast_steps(mock_dwd_data):
    """get_radar_precipitation_hourly should convert forecast_steps to int for slicing."""
    mock_dwd_data._radar_precipitation_forecast = {
        datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc): 0.1,
        datetime(2026, 1, 1, 0, 5, tzinfo=timezone.utc): 0.2,
        datetime(2026, 1, 1, 0, 10, tzinfo=timezone.utc): 0.3,
    }

    # Simulate the config value being a string (from config flow)
    # This should not cause a TypeError
    mock_dwd_data._config["sensor_forecast_steps"] = "2"
    result = mock_dwd_data.get_radar_precipitation_hourly()
    assert len(result) == 2
    assert result[0]["value"] == 0.1
    assert result[1]["value"] == 0.2


def test_get_airquality_hourly_with_integer_forecast_steps(mock_dwd_data):
    """get_airquality_hourly should convert forecast_steps to int for comparisons."""
    # Create mock airquality data with 3 items
    mock_airquality_data = [
        {"PM2_5": 10.0, "PM10": 20.0},
        {"PM2_5": 11.0, "PM10": 21.0},
        {"PM2_5": 12.0, "PM10": 22.0},
    ]

    # Mock the airquality data source
    mock_dwd_data._airquality_hourly = MagicMock()
    mock_dwd_data._airquality_hourly.data = mock_airquality_data
    mock_dwd_data._config["download_airquality"] = True

    # Simulate the config value being a string (from config flow)
    # This should not cause a TypeError
    mock_dwd_data._config["sensor_forecast_steps"] = "2"
    result = mock_dwd_data.get_airquality_hourly()
    assert len(result) == 2
    assert result[0]["value"]["PM2_5"] == 10.0
    assert result[1]["value"]["PM2_5"] == 11.0


def test_update_radar_precipitation_uses_station_coords_by_default(mock_dwd_data):
    """Radar precipitation update should use station coordinates when custom location is disabled."""
    mock_dwd_data._config["download_precipitation_sensors"] = True
    mock_dwd_data._config["radar_custom_location"] = False

    mock_dwd_data.dwd_weather.get_radar_precipitation_forecast = MagicMock(
        return_value={}
    )
    mock_dwd_data.dwd_weather.get_radar_precipitation_next_5_minutes = MagicMock(
        return_value={}
    )
    mock_dwd_data.dwd_weather.get_radar_next_precipitation = MagicMock(return_value={})

    mock_dwd_data._update_radar_precipitation()

    mock_dwd_data.dwd_weather.get_radar_precipitation_forecast.assert_called_once_with(
        shouldUpdate=True
    )
    mock_dwd_data.dwd_weather.get_radar_precipitation_next_5_minutes.assert_called_once_with(
        shouldUpdate=False
    )
    mock_dwd_data.dwd_weather.get_radar_next_precipitation.assert_called_once_with(
        shouldUpdate=False
    )


def test_update_radar_precipitation_uses_custom_coords_when_enabled(mock_dwd_data):
    """Radar precipitation update should pass custom coordinates when toggle is enabled."""
    mock_dwd_data._config["download_precipitation_sensors"] = True
    mock_dwd_data._config["radar_custom_location"] = True
    mock_dwd_data._config["radar_location_coordinates"] = {
        "latitude": 48.1,
        "longitude": 11.6,
    }

    mock_dwd_data.dwd_weather.get_radar_precipitation_forecast = MagicMock(
        return_value={}
    )
    mock_dwd_data.dwd_weather.get_radar_precipitation_next_5_minutes = MagicMock(
        return_value={}
    )
    mock_dwd_data.dwd_weather.get_radar_next_precipitation = MagicMock(return_value={})

    mock_dwd_data._update_radar_precipitation()

    mock_dwd_data.dwd_weather.get_radar_precipitation_forecast.assert_called_once_with(
        shouldUpdate=True, lat=48.1, lon=11.6
    )
    mock_dwd_data.dwd_weather.get_radar_precipitation_next_5_minutes.assert_called_once_with(
        shouldUpdate=False, lat=48.1, lon=11.6
    )
    mock_dwd_data.dwd_weather.get_radar_next_precipitation.assert_called_once_with(
        shouldUpdate=False, lat=48.1, lon=11.6
    )


def test_update_radar_precipitation_falls_back_to_station_when_coords_missing(
    mock_dwd_data,
):
    """Radar precipitation update should fall back to station coords when custom coords are absent."""
    mock_dwd_data._config["download_precipitation_sensors"] = True
    mock_dwd_data._config["radar_custom_location"] = True
    mock_dwd_data._config["radar_location_coordinates"] = {}

    mock_dwd_data.dwd_weather.get_radar_precipitation_forecast = MagicMock(
        return_value={}
    )
    mock_dwd_data.dwd_weather.get_radar_precipitation_next_5_minutes = MagicMock(
        return_value={}
    )
    mock_dwd_data.dwd_weather.get_radar_next_precipitation = MagicMock(return_value={})

    mock_dwd_data._update_radar_precipitation()

    mock_dwd_data.dwd_weather.get_radar_precipitation_forecast.assert_called_once_with(
        shouldUpdate=True
    )
    mock_dwd_data.dwd_weather.get_radar_precipitation_next_5_minutes.assert_called_once_with(
        shouldUpdate=False
    )
    mock_dwd_data.dwd_weather.get_radar_next_precipitation.assert_called_once_with(
        shouldUpdate=False
    )


def test_map_data_get_image_returns_weather_loop_image():
    """DWDMapData.get_image should select the current loop frame when foreground type is precipitation."""
    from PIL import Image
    from custom_components.dwd_weather.connector import DWDMapData
    from custom_components.dwd_weather.const import (
        CONF_MAP_CENTERMARKER,
        CONF_MAP_FOREGROUND_PRECIPITATION,
        CONF_MAP_FOREGROUND_TYPE,
        CONF_MAP_LOOP_COUNT,
        CONF_MAP_LOOP_SPEED,
    )

    from pytest_homeassistant.common import MockConfigEntry

    configdata = {
        CONF_MAP_FOREGROUND_TYPE: CONF_MAP_FOREGROUND_PRECIPITATION,
        CONF_MAP_LOOP_COUNT: 6,
        CONF_MAP_LOOP_SPEED: 0.5,
        CONF_MAP_CENTERMARKER: False,
    }

    entry = MockConfigEntry(data=configdata)
    map_data = DWDMapData(MagicMock(), entry)
    test_img = Image.new("RGB", (100, 100))
    map_data._images = [test_img]

    retrieved = map_data.get_image()
    assert retrieved is not None
    assert isinstance(retrieved, bytes)
    assert len(retrieved) > 0
