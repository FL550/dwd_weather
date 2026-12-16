"""Tests for the shared DWD request queue."""

import asyncio
import threading
import time
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.core import HomeAssistant

from custom_components.dwd_weather.connector import DWDMapData
from custom_components.dwd_weather.request_queue import (
    QUEUE_MAPS,
    QUEUE_OPENDATA,
    DWDRequestQueue,
    async_run_queued,
    get_request_queue,
)


async def test_jobs_run_one_after_the_other(hass: HomeAssistant):
    """Jobs started at the same time must never overlap."""
    queue = DWDRequestQueue("test", delay_min=0, delay_max=0)
    running = 0
    max_running = 0
    guard = threading.Lock()

    def job(nr):
        nonlocal running, max_running
        with guard:
            running += 1
            max_running = max(max_running, running)
        time.sleep(0.02)
        with guard:
            running -= 1
        return nr

    results = await asyncio.gather(*(queue.async_run(hass, job, nr) for nr in range(5)))

    assert results == [0, 1, 2, 3, 4]
    assert max_running == 1


async def test_random_delay_between_jobs(hass: HomeAssistant):
    """The first job starts at once, following jobs wait a random delay."""
    queue = DWDRequestQueue("test", delay_min=2, delay_max=4)

    with (
        patch(
            "custom_components.dwd_weather.request_queue.random.uniform",
            return_value=3.0,
        ) as uniform,
        patch(
            "custom_components.dwd_weather.request_queue.asyncio.sleep",
            new_callable=AsyncMock,
        ) as sleep,
    ):
        await queue.async_run(hass, lambda: None)
        sleep.assert_not_awaited()

        await queue.async_run(hass, lambda: None)

    uniform.assert_called_with(2, 4)
    sleep.assert_awaited_once()
    assert 2.5 < sleep.await_args.args[0] <= 3.0


async def test_no_delay_when_last_job_is_long_ago(hass: HomeAssistant):
    """A job that comes long after the previous one is not delayed."""
    queue = DWDRequestQueue("test", delay_min=2, delay_max=4)
    await queue.async_run(hass, lambda: None)
    queue._last_finished = time.monotonic() - 60

    with patch(
        "custom_components.dwd_weather.request_queue.asyncio.sleep",
        new_callable=AsyncMock,
    ) as sleep:
        await queue.async_run(hass, lambda: None)

    sleep.assert_not_awaited()


async def test_failing_job_releases_the_queue(hass: HomeAssistant):
    """An error is passed on and the next job still runs."""
    queue = DWDRequestQueue("test", delay_min=0, delay_max=0)

    def fail():
        raise RuntimeError("timeout")

    with pytest.raises(RuntimeError):
        await queue.async_run(hass, fail)

    assert await queue.async_run(hass, lambda: "ok") == "ok"


async def test_queues_are_shared_per_server(hass: HomeAssistant):
    """All entries share one queue per DWD server."""
    opendata = get_request_queue(hass, QUEUE_OPENDATA)

    assert get_request_queue(hass, QUEUE_OPENDATA) is opendata
    assert get_request_queue(hass, QUEUE_MAPS) is not opendata
    assert await async_run_queued(hass, QUEUE_OPENDATA, lambda x: x * 2, 21) == 42


async def test_station_update_uses_queue_and_time_before_waiting(mock_dwd_data):
    """The update time is taken before waiting in the queue."""
    data = mock_dwd_data
    data._update = MagicMock(return_value=False)
    data._reset_sunshine_accumulator_if_new_day = MagicMock(return_value=False)
    before = datetime.now(UTC)

    with patch(
        "custom_components.dwd_weather.connector.async_run_queued",
        new_callable=AsyncMock,
        return_value=False,
    ) as run_queued:
        await data.async_update()

    run_queued.assert_awaited_once()
    _hass, queue_name, func, timestamp = run_queued.await_args.args
    assert queue_name == QUEUE_OPENDATA
    assert func is data._update
    assert before <= timestamp <= datetime.now(UTC)


async def test_update_uses_given_timestamp(mock_dwd_data):
    """A refresh queued at xx:10 still does the full update when it runs later."""
    data = mock_dwd_data
    data.latest_update = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)

    with patch(
        "custom_components.dwd_weather.connector.datetime", wraps=datetime
    ) as dt:
        # The queue made the job start in the next minute
        dt.now.return_value = datetime(2026, 1, 1, 12, 11, 5, tzinfo=UTC)
        assert data._update(datetime(2026, 1, 1, 12, 10, 50, tzinfo=UTC))

    data.dwd_weather.update.assert_called_once()


async def test_map_update_uses_maps_queue(hass: HomeAssistant):
    """Map entries queue their downloads separately from the forecasts."""
    entry = MagicMock()
    entry.data = {}
    data = DWDMapData(hass, entry)

    with patch(
        "custom_components.dwd_weather.connector.async_run_queued",
        new_callable=AsyncMock,
    ) as run_queued:
        await data.async_update()

    run_queued.assert_awaited_once_with(hass, QUEUE_MAPS, data._update)
