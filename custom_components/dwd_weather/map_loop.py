from datetime import datetime, timedelta, timezone
import logging
import time
from typing import Iterable

from PIL import ImageFile
from simple_dwd_weatherforecast.basemap import BaseMap
from simple_dwd_weatherforecast.dwdmap import (
    WMS_URL,
    ImageBoundaries,
    Marker,
    WMSRedirectError,
    WMSServiceException,
    WeatherBackgroundMapType,
    WeatherMapType,
    draw_marker,
    fetch_wms_image,
    get_time_last_5_min,
    put_on_basemap,
    split_basemap,
)

try:
    from .const import CONF_MAP_DEFAULT_WMS_STYLE
except (ImportError, ModuleNotFoundError):
    try:
        from const import CONF_MAP_DEFAULT_WMS_STYLE
    except (ImportError, ModuleNotFoundError):
        CONF_MAP_DEFAULT_WMS_STYLE = "niederschlagsradar"

try:
    from .wms_backoff import WMS_BACKOFF
except ImportError:
    from wms_backoff import WMS_BACKOFF

_LOGGER = logging.getLogger(__name__)

# Frames are fetched one after the other to keep the load on the DWD servers
# low. Pause between two requests (seconds).
_FETCH_PAUSE = 0.5

# Past frames missed e.g. during a pause are fetched at most this many per
# update while the loop already shows images, so a pause is not followed by a
# burst. The others show the nearest image until a later update fetches them.
_MAX_PAST_CATCH_UP = 2

# After this many failed requests in a row the server is probably overloaded.
# The remaining frames of the slot are skipped and all map requests pause, see
# wms_backoff.py.
_MAX_CONSECUTIVE_FAILURES = 3

# Precipitation of the ICON-EU model, shown after the nowcast
_MODEL_LAYER = "dwd:Icon-eu_reg00625_fd_sl_TOTPREC01H"

# The WMS gets a new ICON-EU run every six hours (00, 06, 12, 18 UTC), published
# some hours later. Between two runs the model frames do not change.
_MODEL_RUN_INTERVAL = timedelta(hours=6)

# How often to ask the WMS whether a new model run is published
_MODEL_RUN_CHECK_INTERVAL = timedelta(hours=1)

# How many runs to look back for the newest published one when none is known yet
_MODEL_RUN_LOOKBACK = 4

# DIM_REFERENCE_TIME needs milliseconds, unlike TIME the WMS refuses ".0Z"
_REFERENCE_TIME_FORMAT = "%Y-%m-%dT%H:%M:%S.000Z"

# DWD publishes a new nowcast raster every five minutes.
_NOWCAST_CACHE_TTL = timedelta(minutes=5)

# Avoid retrying an incomplete window on every coordinator tick.
_RETRY_COOLDOWN = timedelta(minutes=5)

_FRAME_NOT_PUBLISHED = object()


class FrameNotPublished(Exception):
    """Raised when the requested frame is not yet published by the WMS service."""


class FutureImageLoop:
    """Radar loop generator capable of displaying past, nowcast, and model forecast images.

    Caching strategy:
    - Past images (t < now):   Immutable observed radar data — cached forever until evicted from window.
    - Nowcast images (t > now, non-model): DWD recomputes with fresh radar every ~5 min — cached until
                               the next publication. Once t has passed they are replaced by the
                               observed radar image, a forecast is never shown as a past frame.
    - Model images:            Only change with a new ICON-EU run (every 6h) — cached until the
                               hourly check finds a new run, see _check_model_run.

    WMS fetches run one after the other with a short pause, so the DWD servers do not
    get a burst of parallel requests. After repeated errors the slot is retried later.
    """

    def __init__(
        self,
        minx: float,
        miny: float,
        maxx: float,
        maxy: float,
        map_types: list[WeatherMapType | str],
        background_types: list[WeatherBackgroundMapType],
        steps_past: int = 6,
        steps_future: int = 0,
        hours_future: int = 0,
        speed: float = 0.5,
        speed_future: float = 2.0,
        image_width: int = 520,
        image_height: int = 580,
        markers: list[Marker] = [],
        dark_mode: bool = False,
        basemap_cache_dir: str | None = None,
        basemap_blend: bool = False,
    ):
        self._minx = minx
        self._miny = miny
        self._maxx = maxx
        self._maxy = maxy
        self._map_types = map_types
        self._background_types = background_types
        self._steps_past = int(steps_past)
        self._steps_future = int(steps_future)
        self._hours_future = int(hours_future)
        self._speed = float(speed)
        self._speed_future = float(speed_future)
        self._image_width = image_width
        self._image_height = image_height
        self.markers = markers
        self.dark_mode = dark_mode
        # The BKG base map is drawn locally below the weather, so it is taken out of
        # the layers requested from the DWD.
        self._basemap, self._dwd_background_types = split_basemap(
            background_types,
            minx,
            miny,
            maxx,
            maxy,
            image_width,
            image_height,
            basemap_cache_dir,
        )
        self._basemap_blend = basemap_blend
        # Set from the fetch threads when a frame had to be drawn without the base
        # map. update() then retries the slot and drops the cached frames once the
        # map is back.
        self._basemap_missing = False

        # Cache for immutable past images (radar) — keyed by timestamp
        self._past_cache: dict[datetime, ImageFile.ImageFile] = {}

        # Cache for model forecast images of the run in _model_run
        self._model_cache: dict[datetime, ImageFile.ImageFile] = {}
        # Model run the frames are requested from, None if it is not known
        self._model_run: datetime | None = None
        self._model_run_checked: datetime | None = None

        # Cache for nowcast images until the next five-minute publication slot.
        self._nowcast_cache: dict[datetime, tuple[datetime, ImageFile.ImageFile]] = {}

        self._images: list[ImageFile.ImageFile] = []
        self._last_now: datetime | None = None
        self._last_complete = False
        self._last_attempt: datetime | None = None
        self._model_times: set[datetime] = set()
        self._all_times: list[datetime] = []
        # Actual valid-time of the image data shown at each slot in _all_times.
        # Differs from _all_times when a fallback/stale image is used because the
        # real frame for that slot has not been published by DWD yet.
        self._display_times: list[datetime] = []
        self._not_published_times: dict[datetime, set[datetime]] = {}
        # Errors of the last fetch round, filled by the fetch threads
        self._fetch_errors: dict[datetime, Exception] = {}

        # NOTE: Do NOT call self.update() here.
        # WMS fetching is deferred to the first explicit update() call.

    def __getitem__(self, key):
        return self._images[key]

    def get_images(self) -> Iterable[ImageFile.ImageFile]:
        return self._images

    @property
    def basemap(self) -> BaseMap | None:
        """The BKG base map below the weather, None if another background is used."""
        return self._basemap

    def update(self) -> None:
        """Update and rebuild the radar/nowcast/forecast loop image lists."""
        now = get_time_last_5_min(datetime.now(timezone.utc))

        if self._last_now == now and self._last_complete:
            _LOGGER.debug("Skipping map loop rebuild for unchanged slot %s", now)
            return

        attempt_time = datetime.now(timezone.utc)
        if WMS_BACKOFF.active(attempt_time):
            _LOGGER.debug("Skipping map loop update while the DWD map server pauses")
            return

        if (
            self._last_now == now
            and self._last_attempt is not None
            and attempt_time - self._last_attempt < _RETRY_COOLDOWN
        ):
            _LOGGER.debug("Skipping retry for incomplete map loop slot %s", now)
            return

        previous_now = self._last_now
        self._last_now = now
        self._last_attempt = attempt_time
        if previous_now != now:
            self._not_published_times = {}
        not_published_times = set(self._not_published_times.get(now, set()))

        # Frames drawn while the base map was not available have a blank background.
        if self._basemap_missing and self._basemap.available:
            _LOGGER.info("Base map is available again, dropping the cached frames")
            self._past_cache.clear()
            self._nowcast_cache.clear()
            self._model_cache.clear()
            self._basemap_missing = False

        # --- Calculate all required timestamps ---
        # Past: steps_past-1 frames before now (not including now itself)
        past_times = [
            now - timedelta(minutes=5 * i) for i in range(self._steps_past - 1, 0, -1)
        ]
        # Nowcast: 5-min steps into the future
        nowcast_times = [
            now + timedelta(minutes=5 * i) for i in range(1, self._steps_future + 1)
        ]

        # Model times: starting at next full hour after end of nowcast
        last_nowcast = nowcast_times[-1] if nowcast_times else now
        start_model = last_nowcast.replace(
            minute=0, second=0, microsecond=0
        ) + timedelta(hours=1)
        model_times = [
            start_model + timedelta(hours=i) for i in range(self._hours_future)
        ]

        self._model_times = set(model_times)

        # Determine repeat count for model frames (slower display speed)
        repeat_count = max(1, round(self._speed_future / self._speed))

        # Build the full loop timeline (model frames repeated for slower display)
        loop_times: list[datetime] = []
        for t in past_times + [now] + nowcast_times:
            loop_times.append(t)
        for t in model_times:
            for _ in range(repeat_count):
                loop_times.append(t)

        self._all_times = loop_times

        # Unique timestamps that need an image (de-duplicated but ordered)
        seen: set[datetime] = set()
        unique_times: list[datetime] = []
        for t in loop_times:
            if t not in seen:
                seen.add(t)
                unique_times.append(t)

        # --- Determine model cache validity ---
        if model_times:
            self._check_model_run(now)

        # --- Classify each timestamp: cached or needs fetch ---
        already_have: dict[datetime, ImageFile.ImageFile] = {}
        to_fetch: list[datetime] = []

        for t in unique_times:
            if t < now and t in self._past_cache:
                # Past radar images are immutable — reuse from cache
                already_have[t] = self._past_cache[t]
            elif t in self._model_times and t in self._model_cache:
                # Model image cached and still valid
                already_have[t] = self._model_cache[t]
            elif t > now and t in self._nowcast_cache:
                # Only while t is in the future. Once t has passed, the cached
                # frame is still the old forecast, not the observed radar, and
                # must not be shown among the past frames.
                cached_at, image = self._nowcast_cache[t]
                if attempt_time - cached_at < _NOWCAST_CACHE_TTL:
                    already_have[t] = image
                else:
                    del self._nowcast_cache[t]
                    if t not in not_published_times:
                        to_fetch.append(t)
            elif t in not_published_times:
                continue
            else:
                # Must fetch: now, all nowcast (change every 5 min), new/expired model, new past
                to_fetch.append(t)

        # --- Spread the requests after a pause over several updates ---
        deferred: list[datetime] = []
        probing = bool(to_fetch) and WMS_BACKOFF.probing(attempt_time)
        if probing:
            # One request tells whether the server answers again
            probe = now if now in to_fetch else to_fetch[0]
            deferred = [t for t in to_fetch if t != probe]
            to_fetch = [probe]
        elif self._images:
            missed_past = [t for t in to_fetch if t < now]
            if len(missed_past) > _MAX_PAST_CATCH_UP:
                # Newest first, older frames show the nearest image until then
                deferred = sorted(missed_past)[:-_MAX_PAST_CATCH_UP]
                to_fetch = [t for t in to_fetch if t not in deferred]
        if deferred:
            _LOGGER.debug(
                "Deferring %d weather image(s) to a later update", len(deferred)
            )

        _LOGGER.info(
            "Map update: now=%s, window=[%s -> %s], %d cached, %d to fetch (past cache: %d, model cache: %d)",
            now,
            unique_times[0].strftime("%H:%M") if unique_times else "?",
            unique_times[-1].strftime("%H:%M") if unique_times else "?",
            len(already_have),
            len(to_fetch),
            len(self._past_cache),
            len(self._model_cache),
        )

        # --- Fetch missing images one after the other ---
        fetched: dict[datetime, ImageFile.ImageFile] = {}
        failed: list[datetime] = []
        self._fetch_errors.clear()
        consecutive_failures = 0
        answered = False  # The server sent an image or "not published yet"
        # Set when the server blocks or keeps failing, then all maps pause
        server_error: BaseException | str | None = None
        for index, t in enumerate(to_fetch):
            if index > 0 and _FETCH_PAUSE > 0:
                time.sleep(_FETCH_PAUSE)
            result = self._get_image_safe(t)
            if result is _FRAME_NOT_PUBLISHED:
                not_published_times.add(t)
                consecutive_failures = 0
                answered = True
            elif result is not None:
                fetched[t] = result
                consecutive_failures = 0
                answered = True
            else:
                failed.append(t)
                consecutive_failures += 1
                error = self._fetch_errors.get(t)
                # A redirect means the server does not serve us right now.
                if isinstance(error, WMSRedirectError):
                    server_error = error
                # A failed probe starts the next, longer pause
                elif probing or consecutive_failures >= _MAX_CONSECUTIVE_FAILURES:
                    server_error = error or "repeated errors"
            if server_error is not None:
                skipped = to_fetch[index + 1 :]
                if skipped:
                    _LOGGER.debug(
                        "Skipping %d weather image(s) after %d failed request(s) in a row",
                        len(skipped),
                        consecutive_failures,
                    )
                failed.extend(skipped)
                break

        if server_error is not None:
            WMS_BACKOFF.failed(server_error)
        elif answered:
            WMS_BACKOFF.succeeded()

        if failed:
            reasons = sorted(
                {str(self._fetch_errors[t]) for t in failed if t in self._fetch_errors}
            )
            _LOGGER.warning(
                "Could not fetch %d weather image(s) for map loop slot %s: %s",
                len(failed),
                now,
                "; ".join(reasons) or "unknown error",
            )

        # --- Merge results ---
        new_images: dict[datetime, ImageFile.ImageFile] = {}
        new_images.update(already_have)
        new_images.update(fetched)
        # Without the base map the slot is retried, otherwise the blank frames
        # would stay until the next slot.
        self._last_complete = not self._basemap_missing and all(
            t in new_images or t in not_published_times for t in unique_times
        )

        # If now and previous observed radar frame are identical, keep only the
        # previous one when future playback is enabled. This avoids a visual
        # duplicate at the past/future boundary when DWD has not published a
        # distinct "now" radar raster yet.
        if self._steps_future > 0:
            previous_observed = now - timedelta(minutes=5)
            if now in new_images and previous_observed in new_images:
                if self._images_equal(new_images[now], new_images[previous_observed]):
                    del new_images[now]
                    _LOGGER.debug(
                        "Dropping duplicate now frame at %s (same as %s)",
                        now,
                        previous_observed,
                    )

        # --- Fill any gaps with nearest-neighbor fallback ---
        # actual_time_for tracks the real valid-time of the image data used for
        # each slot, which can differ from the slot's nominal time when a
        # fallback/stale image had to be used (e.g. DWD hasn't published the
        # current frame yet).
        actual_time_for: dict[datetime, datetime] = {t: t for t in new_images}
        for t in unique_times:
            if t not in new_images:
                # Try to find nearest available image for past timestamps only.
                # Current and future times should remain absent rather than showing
                # a stale image from a different moment.
                fallback = self._find_fallback(t, new_images, now)
                if fallback is not None:
                    fallback_image, fallback_time = fallback
                    new_images[t] = fallback_image
                    actual_time_for[t] = fallback_time
                    _LOGGER.debug(
                        "Using fallback image from %s for timestamp %s",
                        fallback_time,
                        t,
                    )

        # --- Update caches ---
        # Past cache: store past images (immutable). A fallback image shows another
        # time; cached under this slot it would later be shown with the slot's
        # time, so the slot is fetched again instead.
        for t in past_times:
            if t in new_images and actual_time_for.get(t) == t:
                self._past_cache[t] = new_images[t]
        # Evict past cache entries that are no longer in the window
        current_past_set = set(past_times)
        stale_past = [t for t in self._past_cache if t not in current_past_set]
        for t in stale_past:
            del self._past_cache[t]

        # Model cache: store all successfully fetched model images
        for t in model_times:
            if t in new_images:
                self._model_cache[t] = new_images[t]
        for t in nowcast_times:
            if t in fetched:
                self._nowcast_cache[t] = (attempt_time, fetched[t])
        for t in list(self._nowcast_cache):
            if t not in nowcast_times:
                del self._nowcast_cache[t]
        # Evict model cache entries that are no longer in the model window
        current_model_set = set(model_times)
        stale_model = [t for t in self._model_cache if t not in current_model_set]
        for t in stale_model:
            del self._model_cache[t]
        self._not_published_times[now] = not_published_times

        # --- Build final image list and matching timeline (with repeated model frames) ---
        available_times = [t for t in loop_times if t in new_images]
        self._all_times = available_times
        self._images = [new_images[t] for t in available_times]
        self._display_times = [actual_time_for.get(t, t) for t in available_times]

    def _check_model_run(self, now: datetime) -> None:
        """Drop the cached model frames once a new model run is published.

        Asks the WMS once an hour. Without an answer the frames are fetched again,
        so they are never older than an hour.
        """
        if (
            self._model_run_checked is not None
            and now - self._model_run_checked < _MODEL_RUN_CHECK_INTERVAL
        ):
            return
        try:
            run = self._latest_model_run(now)
        except (OSError, TypeError, RuntimeError, LookupError) as e:
            _LOGGER.debug("Could not check the model run: %s", e)
            run = None
        self._model_run_checked = now
        if run is None or run != self._model_run:
            _LOGGER.debug("Model run %s, fetching all model frames", run)
            self._model_cache.clear()
        self._model_run = run

    def _latest_model_run(self, now: datetime) -> datetime:
        """Return the newest model run the WMS has published."""
        if self._model_run is not None:
            # Usually a single request: is the run after the known one there?
            run = self._model_run
            while run + _MODEL_RUN_INTERVAL <= now and self._model_run_published(
                run + _MODEL_RUN_INTERVAL
            ):
                run += _MODEL_RUN_INTERVAL
            return run
        run = now.replace(
            hour=now.hour - now.hour % 6, minute=0, second=0, microsecond=0
        )
        for _ in range(_MODEL_RUN_LOOKBACK):
            if self._model_run_published(run):
                return run
            run -= _MODEL_RUN_INTERVAL
        raise LookupError("No published model run found")

    def _model_run_published(self, run: datetime) -> bool:
        """Ask the WMS whether a model run is published.

        A request of a single pixel is enough: without the run the WMS answers with
        an error instead of drawing a map.
        """
        url = (
            f"{WMS_URL}?service=WMS&version=1.3.0&request=GetMap&layers={_MODEL_LAYER}"
            f"&bbox={self._miny},{self._minx},{self._maxy},{self._maxx}"
            f"&width=1&height=1&srs=EPSG:4326&styles=&format=image/png"
            f"&TIME={(run + timedelta(hours=1)).strftime('%Y-%m-%dT%H:%M:00.0Z')}"
            f"&DIM_REFERENCE_TIME={run.strftime(_REFERENCE_TIME_FORMAT)}"
        )
        try:
            fetch_wms_image(url)
        except WMSServiceException as e:
            if e.code == WMSServiceException.INVALID_DIMENSION_VALUE:
                return False
            raise
        return True

    def _images_equal(
        self,
        first: ImageFile.ImageFile,
        second: ImageFile.ImageFile,
    ) -> bool:
        """Return True when two rendered frames are pixel-identical."""
        try:
            return (
                first.mode == second.mode
                and first.size == second.size
                and first.tobytes() == second.tobytes()
            )
        except Exception:
            return False

    def _find_fallback(
        self,
        t: datetime,
        available: dict[datetime, ImageFile.ImageFile],
        now: datetime | None = None,
    ) -> tuple[ImageFile.ImageFile, datetime] | None:
        """Find the nearest available image to timestamp t for past frames only.

        Returns the fallback image together with the timestamp it actually
        represents, so callers can display the real valid-time of the data
        instead of the (unpublished) nominal slot time.
        """
        if not available:
            return None
        if now is not None and t >= now:
            return None
        candidates = sorted(
            candidate_time
            for candidate_time in available
            if now is None or candidate_time < now
        )
        if not candidates:
            return None

        step = timedelta(hours=1) if t in self._model_times else timedelta(minutes=5)
        max_lookback = step * 12
        older_candidates = [
            candidate_time
            for candidate_time in candidates
            if t - max_lookback <= candidate_time <= t
        ]
        if older_candidates:
            nearest_time = older_candidates[-1]
        else:
            later_candidates = [
                candidate_time for candidate_time in candidates if candidate_time > t
            ]
            if not later_candidates:
                return None
            nearest_time = later_candidates[0]
        return available[nearest_time], nearest_time

    def _get_image_safe(self, date: datetime) -> ImageFile.ImageFile | None:
        """Fetch a single WMS image, returning None on failure instead of raising."""
        try:
            return self._get_image(date)
        except FrameNotPublished:
            _LOGGER.debug("Weather image for %s is not published yet", date)
            return _FRAME_NOT_PUBLISHED
        except Exception as e:
            _LOGGER.debug("Could not fetch weather image for %s: %s", date, e)
            self._fetch_errors[date] = e
            return None

    def _get_image(self, date: datetime) -> ImageFile.ImageFile:
        # Determine if we should request the model forecast or radar/nowcast layer
        if date in self._model_times:
            map_layers = _MODEL_LAYER
        else:
            map_layers = ",".join(
                map_type.value if hasattr(map_type, "value") else str(map_type)
                for map_type in self._map_types
            )

        # Separate special layers and others for background types
        special_layers = [
            layer.value
            for layer in self._dwd_background_types
            if layer
            in [
                WeatherBackgroundMapType.SATELLIT,
                WeatherBackgroundMapType.KREISE,
                WeatherBackgroundMapType.GEMEINDEN,
            ]
        ]
        other_layers = [
            layer.value
            for layer in self._dwd_background_types
            if layer
            not in [
                WeatherBackgroundMapType.SATELLIT,
                WeatherBackgroundMapType.KREISE,
                WeatherBackgroundMapType.GEMEINDEN,
            ]
        ]
        # Combine layers: special first, then map type, then others
        layers = (
            f"{','.join(special_layers)},{map_layers},{','.join(other_layers)}".lstrip(
                ","
            ).rstrip(",")
        )

        # Build style list matching the layers list exactly
        layer_styles = []
        for _ in special_layers:
            layer_styles.append("")
        for _ in range(len(self._map_types)):
            if date in self._model_times:
                layer_styles.append("niederschlagsradar")
            else:
                layer_styles.append("")
        for _ in other_layers:
            layer_styles.append("")
        styles = ",".join(layer_styles)

        bgcolor = "0xFFFFFF"
        if self.dark_mode:
            bgcolor = "0x1C1C1C"

        url = (
            f"{WMS_URL}?service=WMS&version=1.3.0"
            f"&request=GetMap&layers={layers}&bbox={self._miny},{self._minx},{self._maxy},{self._maxx}"
            f"&width={self._image_width}&height={self._image_height}&srs=EPSG:4326&styles={styles}&format=image/png"
            f"&TIME={date.strftime('%Y-%m-%dT%H:%M:00.0Z')}&bgcolor={bgcolor}"
        )
        if self._basemap is not None:
            url += "&transparent=true"
        # All model frames from the same run, the one the cache belongs to
        model_run = self._model_run
        if date in self._model_times and model_run is not None:
            url += f"&DIM_REFERENCE_TIME={model_run.strftime(_REFERENCE_TIME_FORMAT)}"

        _LOGGER.debug("Requesting WMS URL: %s", url)
        try:
            image = fetch_wms_image(url)
        except WMSServiceException as e:
            # Only an unknown time means that DWD has not published the frame yet.
            # Other errors, e.g. an unknown layer, are real errors.
            if e.code == WMSServiceException.INVALID_DIMENSION_VALUE:
                raise FrameNotPublished(
                    f"Frame not published for {date.strftime('%Y-%m-%dT%H:%M:00.0Z')}"
                ) from e
            raise

        if self._basemap is not None:
            image, complete = put_on_basemap(
                image, self._basemap, self.dark_mode, self._basemap_blend
            )
            if not complete:
                self._basemap_missing = True

        image = draw_marker(
            image,
            ImageBoundaries(self._minx, self._maxx, self._miny, self._maxy),
            self.markers,
        )
        return image
