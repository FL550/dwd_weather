"""Run DWD downloads one after the other instead of all at once.

Every config entry has its own coordinator. Without coordination, all entries
start their downloads at the same moment (at startup and on every full update),
which puts a burst of parallel requests on the DWD servers and leads to
timeouts. The queue below lets only one update per DWD server run at a time and
waits a small random delay between two updates that follow each other.
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from collections.abc import Callable
from typing import Any, TypeVar

from homeassistant.core import HomeAssistant

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

_T = TypeVar("_T")

# Random pause between two downloads that follow each other (seconds).
REQUEST_DELAY_MIN = 1.0
REQUEST_DELAY_MAX = 5.0

# Queue names, one per DWD server.
QUEUE_OPENDATA = "opendata"  # opendata.dwd.de: forecasts, reports, radar
QUEUE_MAPS = "maps"  # maps.dwd.de: map images

_HASS_DATA_KEY = f"{DOMAIN}_request_queues"


class DWDRequestQueue:
    """Serialize blocking update jobs and space them out by a random delay."""

    def __init__(
        self,
        name: str,
        delay_min: float = REQUEST_DELAY_MIN,
        delay_max: float = REQUEST_DELAY_MAX,
    ) -> None:
        """Initialize the queue."""
        self.name = name
        self._delay_min = delay_min
        self._delay_max = delay_max
        self._lock = asyncio.Lock()
        self._last_finished: float | None = None

    async def async_run(
        self, hass: HomeAssistant, func: Callable[..., _T], *args: Any
    ) -> _T:
        """Run func in the executor once the previous job is done."""
        async with self._lock:
            if self._last_finished is not None:
                # Only wait if the last job ended less than the delay ago, so a
                # single entry on its own is not slowed down.
                delay = random.uniform(self._delay_min, self._delay_max)
                wait = self._last_finished + delay - time.monotonic()
                if wait > 0:
                    _LOGGER.debug(
                        "Waiting %.1f s before the next %s download", wait, self.name
                    )
                    await asyncio.sleep(wait)
            try:
                return await hass.async_add_executor_job(func, *args)
            finally:
                self._last_finished = time.monotonic()


def get_request_queue(hass: HomeAssistant, name: str) -> DWDRequestQueue:
    """Return the queue shared by all config entries for one DWD server."""
    queues: dict[str, DWDRequestQueue] = hass.data.setdefault(_HASS_DATA_KEY, {})
    if name not in queues:
        queues[name] = DWDRequestQueue(name)
    return queues[name]


async def async_run_queued(
    hass: HomeAssistant, name: str, func: Callable[..., _T], *args: Any
) -> _T:
    """Run a blocking download job through the shared queue of a DWD server."""
    return await get_request_queue(hass, name).async_run(hass, func, *args)
