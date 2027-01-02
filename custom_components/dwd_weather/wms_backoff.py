"""Pause all requests to the DWD map server while it blocks or fails them.

maps.dwd.de redirects requests it does not want to serve (see issue #332) and
fails under load with timeouts or server errors. Repeating the requests every
few minutes only adds to that load. After such an answer all maps pause for 15
minutes, then for 30 and at most 60 minutes while the errors go on. The pause is
shared by all map entries because they all use the same server.

Each pause is made up to 50 % longer at random, so installations that failed at
the same moment do not all come back at the same moment. After a pause the
first update only sends a single request as a probe, see probing().
"""

from __future__ import annotations

import logging
import random
import threading
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from simple_dwd_weatherforecast.dwdmap import WMSRedirectError, WMSServiceException

_LOGGER = logging.getLogger(__name__)

BACKOFF_STEPS = (
    timedelta(minutes=15),
    timedelta(minutes=30),
    timedelta(minutes=60),
)

# A pause is made longer by a random factor up to this
JITTER = 0.5

# Errors that come from the server or the connection to it. WMSServiceException
# covers errors reported by the Geoserver itself, e.g. an OutOfMemoryError.
# ConnectionError, the errors of requests and timeouts are all OSErrors.
SERVER_ERRORS = (OSError, WMSServiceException)


@dataclass(frozen=True)
class WMSServerStatus:
    """What the map server did last, for a notice on the map image."""

    # True if the server redirected (blocked) the requests, False if they failed
    blocked: bool
    # End of the current pause, in the past while the next try is pending
    until: datetime


class WMSBackoff:
    """Shared pause for requests to the DWD map server."""

    def __init__(self) -> None:
        """Initialize without a pause."""
        self._lock = threading.Lock()
        self._level = 0
        self._until: datetime | None = None
        self._blocked = False

    def status(self) -> WMSServerStatus | None:
        """Return the state of the map server while it blocks or fails, else None."""
        with self._lock:
            if self._until is None:
                return None
            return WMSServerStatus(blocked=self._blocked, until=self._until)

    def active(self, now: datetime | None = None) -> bool:
        """Return True while requests to the map server should pause."""
        now = now or datetime.now(UTC)
        with self._lock:
            return self._until is not None and now < self._until

    def probing(self, now: datetime | None = None) -> bool:
        """Return True after a pause until a request went through again.

        Callers then send a single request first instead of all they missed.
        """
        now = now or datetime.now(UTC)
        with self._lock:
            return self._until is not None and now >= self._until

    def failed(self, error: BaseException | str, now: datetime | None = None) -> None:
        """Start or extend the pause after a blocked or failed request."""
        now = now or datetime.now(UTC)
        with self._lock:
            if self._until is not None and now < self._until:
                # Requests that were already running when the pause started
                return
            step = BACKOFF_STEPS[min(self._level, len(BACKOFF_STEPS) - 1)]
            step *= random.uniform(1, 1 + JITTER)
            self._level += 1
            self._until = now + step
            self._blocked = isinstance(error, WMSRedirectError)
        kind = (
            "redirects (blocks) the requests"
            if isinstance(error, WMSRedirectError)
            else "fails"
        )
        _LOGGER.warning(
            "DWD map server %s, pausing all map requests for %d minutes: %s",
            kind,
            round(step.total_seconds() / 60),
            error,
        )

    def succeeded(self) -> None:
        """End the pause after a request went through."""
        with self._lock:
            had_pause = self._level > 0
            self._level = 0
            self._until = None
            self._blocked = False
        if had_pause:
            _LOGGER.info("DWD map server answers again, map requests resume")

    def reset(self) -> None:
        """Forget all failures, e.g. in tests."""
        with self._lock:
            self._level = 0
            self._until = None
            self._blocked = False


WMS_BACKOFF = WMSBackoff()
