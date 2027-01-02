"""Tests for the FutureImageLoop weather map loop generator."""

from datetime import datetime, timedelta, timezone
import time
from unittest.mock import MagicMock, patch

from PIL import Image
import pytest

from custom_components.dwd_weather.map_loop import (
    _FRAME_NOT_PUBLISHED,
    _RETRY_COOLDOWN,
    FrameNotPublished,
    FutureImageLoop,
)
from simple_dwd_weatherforecast.dwdmap import (
    WeatherBackgroundMapType,
    WeatherMapType,
    WMSRedirectError,
    WMSServiceException,
)

FETCH_WMS_IMAGE = "custom_components.dwd_weather.map_loop.fetch_wms_image"

# The real check, the fixture below replaces it in all other tests
_MODEL_RUN_PUBLISHED = FutureImageLoop._model_run_published


@pytest.fixture(autouse=True)
def no_fetch_pause():
    """Tests do not wait between two WMS requests."""
    with patch("custom_components.dwd_weather.map_loop._FETCH_PAUSE", 0):
        yield


@pytest.fixture(autouse=True)
def no_model_run_check():
    """Tests do not ask the WMS for model runs unless they say so."""
    with patch.object(FutureImageLoop, "_model_run_published", return_value=False):
        yield


def test_future_image_loop_initialization():
    """Test initializing FutureImageLoop does not trigger synchronous fetches."""
    loop = FutureImageLoop(
        minx=9.0,
        miny=47.0,
        maxx=15.0,
        maxy=55.0,
        map_types=["niederschlagsradar"],
        background_types=[],
        image_width=520,
        image_height=580,
        steps_past=6,
        steps_future=12,
        hours_future=3,
        dark_mode=False,
    )

    assert loop._minx == 9.0
    assert loop._miny == 47.0
    assert loop._steps_past == 6
    assert loop._steps_future == 12
    assert loop._hours_future == 3
    assert loop.get_images() == []


def test_future_image_loop_find_fallback():
    """Test nearest-neighbor fallback logic for missing timestamps."""
    loop = FutureImageLoop(
        minx=9.0,
        miny=47.0,
        maxx=15.0,
        maxy=55.0,
        map_types=["niederschlagsradar"],
        background_types=[],
        image_width=520,
        image_height=580,
        steps_past=6,
        steps_future=12,
        hours_future=3,
    )

    now = datetime(2026, 8, 9, 12, 0, 0, tzinfo=timezone.utc)
    img_sample = Image.new("RGB", (10, 10))

    available = {
        now - timedelta(minutes=10): img_sample,
    }

    # Timestamp with available image should find nearest, along with its actual time
    target = now - timedelta(minutes=5)
    fallback = loop._find_fallback(target, available, now)
    assert fallback == (img_sample, now - timedelta(minutes=10))

    # Prefer the latest earlier past frame over a later past frame
    earlier_img = Image.new("RGB", (10, 10), color=(10, 10, 10))
    later_img = Image.new("RGB", (10, 10), color=(20, 20, 20))
    available = {
        now - timedelta(minutes=5): later_img,
        now - timedelta(minutes=15): earlier_img,
    }
    target = now - timedelta(minutes=10)
    assert loop._find_fallback(target, available, now) == (
        earlier_img,
        now - timedelta(minutes=15),
    )

    # Current or future timestamps should not get a fallback image
    assert loop._find_fallback(now, available, now) is None
    assert loop._find_fallback(now + timedelta(minutes=5), available, now) is None

    # Empty available should return None
    assert loop._find_fallback(target, {}, now) is None

    # Far-away timestamps fall back to the earliest later past image
    far_past = now - timedelta(hours=3)
    assert loop._find_fallback(far_past, available, now) == (
        earlier_img,
        now - timedelta(minutes=15),
    )

    # Very stale older frames outside the bounded lookback window are ignored
    stale_available = {
        now - timedelta(hours=2): img_sample,
    }
    assert loop._find_fallback(target, stale_available, now) is None


def test_future_image_loop_skips_now_frame_when_no_image_is_available():
    """Missing current radar images should not be replaced by a stale fallback frame."""
    loop = FutureImageLoop(
        minx=9.0,
        miny=47.0,
        maxx=15.0,
        maxy=55.0,
        map_types=["niederschlagsradar"],
        background_types=[],
        image_width=520,
        image_height=580,
        steps_past=2,
        steps_future=0,
        hours_future=0,
    )

    now = datetime(2026, 8, 9, 12, 0, 0, tzinfo=timezone.utc)
    available = {now - timedelta(minutes=5): Image.new("RGB", (10, 10))}

    assert loop._find_fallback(now, available, now) is None


def test_future_image_loop_update():
    """Test update method builds loop images and uses cache."""
    loop = FutureImageLoop(
        minx=9.0,
        miny=47.0,
        maxx=15.0,
        maxy=55.0,
        map_types=["niederschlagsradar"],
        background_types=[],
        image_width=520,
        image_height=580,
        steps_past=2,
        steps_future=2,
        hours_future=1,
    )

    mock_img = Image.new("RGB", (100, 100))

    with patch.object(loop, "_get_image_safe", return_value=mock_img) as mock_fetch:
        loop.update()
        images = loop.get_images()
        assert len(images) > 0
        assert mock_fetch.called


def test_future_image_loop_skips_refetch_for_complete_unchanged_slot():
    """A complete loop should be reused until the 5-minute slot changes."""
    loop = FutureImageLoop(
        minx=9.0,
        miny=47.0,
        maxx=15.0,
        maxy=55.0,
        map_types=["niederschlagsradar"],
        background_types=[],
        steps_past=1,
        steps_future=1,
        hours_future=0,
    )

    now = datetime(2026, 8, 9, 12, 0, 0, tzinfo=timezone.utc)
    img = Image.new("RGB", (10, 10))

    with patch(
        "custom_components.dwd_weather.map_loop.get_time_last_5_min",
        return_value=now,
    ):
        with patch.object(loop, "_get_image_safe", return_value=img) as mock_fetch:
            loop.update()
            first_update_calls = mock_fetch.call_count
            loop.update()

    assert first_update_calls == 2
    assert mock_fetch.call_count == first_update_calls
    assert loop._last_complete is True


def test_future_image_loop_reuses_nowcast_frames_across_slots():
    """Only the newly current nowcast frame is fetched at the next slot."""
    loop = FutureImageLoop(
        minx=9.0,
        miny=47.0,
        maxx=15.0,
        maxy=55.0,
        map_types=["niederschlagsradar"],
        background_types=[],
        steps_past=1,
        steps_future=2,
        hours_future=0,
    )

    first_now = datetime(2026, 8, 9, 12, 0, 0, tzinfo=timezone.utc)
    second_now = first_now + timedelta(minutes=5)
    image = Image.new("RGB", (10, 10))

    with patch(
        "custom_components.dwd_weather.map_loop.get_time_last_5_min",
        side_effect=[first_now, second_now],
    ):
        with patch.object(loop, "_get_image_safe", return_value=image) as mock_fetch:
            loop.update()
            loop.update()

    assert sorted(call.args[0] for call in mock_fetch.call_args_list) == sorted(
        [
            first_now,
            first_now + timedelta(minutes=5),
            first_now + timedelta(minutes=10),
            second_now,
            second_now + timedelta(minutes=10),
        ]
    )


def test_future_image_loop_does_not_show_old_nowcast_as_past_frame():
    """A forecast frame is replaced by the radar image once its time has passed.

    Without an update in between (e.g. during a pause) the cached nowcast frame
    of a past slot is still the old forecast. Shown among the past frames, the
    rain jumps back and forth in the loop.
    """
    loop = FutureImageLoop(
        minx=9.0,
        miny=47.0,
        maxx=15.0,
        maxy=55.0,
        map_types=["niederschlagsradar"],
        background_types=[],
        steps_past=4,
        steps_future=2,
        hours_future=0,
    )

    first_now = datetime(2026, 8, 9, 12, 0, 0, tzinfo=timezone.utc)
    # Two slots without an update
    second_now = first_now + timedelta(minutes=15)
    forecast = Image.new("RGB", (10, 10), "red")
    radar = Image.new("RGB", (10, 10), "blue")

    with patch(
        "custom_components.dwd_weather.map_loop.get_time_last_5_min",
        side_effect=[first_now, second_now],
    ):
        with patch.object(
            loop,
            "_get_image_safe",
            side_effect=lambda t: forecast if t > first_now else radar,
        ):
            loop.update()
        with patch.object(loop, "_get_image_safe", return_value=radar) as mock_fetch:
            loop.update()

    fetched = {call.args[0] for call in mock_fetch.call_args_list}
    # The former nowcast frames 12:05 and 12:10 are past frames now
    assert first_now + timedelta(minutes=5) in fetched
    assert first_now + timedelta(minutes=10) in fetched
    for slot, image in zip(loop._all_times, loop.get_images()):
        if slot <= second_now:
            assert image is radar, slot


def test_future_image_loop_cools_down_incomplete_unchanged_slot():
    """An incomplete loop should not retry on every coordinator tick."""
    loop = FutureImageLoop(
        minx=9.0,
        miny=47.0,
        maxx=15.0,
        maxy=55.0,
        map_types=["niederschlagsradar"],
        background_types=[],
        steps_past=1,
        steps_future=1,
        hours_future=0,
    )

    now = datetime(2026, 8, 9, 12, 0, 0, tzinfo=timezone.utc)
    now_img = Image.new("RGB", (10, 10))
    future_img = Image.new("RGB", (10, 10), color=(4, 4, 4))

    def _first_fetch(date):
        if date == now:
            return now_img
        return None

    with patch(
        "custom_components.dwd_weather.map_loop.get_time_last_5_min",
        return_value=now,
    ):
        with patch.object(loop, "_get_image_safe", side_effect=_first_fetch):
            loop.update()
        with patch.object(
            loop, "_get_image_safe", return_value=future_img
        ) as mock_retry:
            loop.update()
            assert mock_retry.call_count == 0
            loop._last_attempt = datetime.now(timezone.utc) - _RETRY_COOLDOWN
            loop.update()

    retried_times = sorted(call.args[0] for call in mock_retry.call_args_list)
    assert retried_times == [now, now + timedelta(minutes=5)]
    assert loop._last_complete is True


def test_future_image_loop_skips_unpublished_frame_retries_within_slot():
    """Unpublished edge frames should not prevent same-slot loop reuse."""
    loop = FutureImageLoop(
        minx=9.0,
        miny=47.0,
        maxx=15.0,
        maxy=55.0,
        map_types=["niederschlagsradar"],
        background_types=[],
        steps_past=1,
        steps_future=1,
        hours_future=0,
    )

    now = datetime(2026, 8, 9, 12, 0, 0, tzinfo=timezone.utc)
    now_img = Image.new("RGB", (10, 10))

    def _fetch(date):
        if date == now:
            return now_img
        return _FRAME_NOT_PUBLISHED

    with patch(
        "custom_components.dwd_weather.map_loop.get_time_last_5_min",
        return_value=now,
    ):
        with patch.object(loop, "_get_image_safe", side_effect=_fetch):
            loop.update()
        with patch.object(loop, "_get_image_safe") as mock_retry:
            loop.update()

    assert mock_retry.call_count == 0
    assert loop._last_complete is True


def test_future_image_loop_keeps_timestamps_aligned_with_available_images():
    """Missing frames should remove both the timestamp and the image slot together."""
    loop = FutureImageLoop(
        minx=9.0,
        miny=47.0,
        maxx=15.0,
        maxy=55.0,
        map_types=["niederschlagsradar"],
        background_types=[],
        image_width=520,
        image_height=580,
        steps_past=2,
        steps_future=0,
        hours_future=0,
    )

    now = datetime(2026, 8, 9, 12, 0, 0, tzinfo=timezone.utc)
    past_img = Image.new("RGB", (10, 10))

    def _mock_fetch(date):
        if date == now:
            return None
        if date == now - timedelta(minutes=5):
            return past_img
        return None

    with patch.object(loop, "_get_image_safe", side_effect=_mock_fetch):
        with patch(
            "custom_components.dwd_weather.map_loop.get_time_last_5_min",
            return_value=now,
        ):
            loop.update()

    assert len(loop._images) == len(loop._all_times)
    assert loop._all_times == [now - timedelta(minutes=5)]


def test_future_image_loop_preserves_chronological_image_order_with_out_of_order_fetches():
    """Missing past frames should fall back by time, not fetch completion order."""
    loop = FutureImageLoop(
        minx=9.0,
        miny=47.0,
        maxx=15.0,
        maxy=55.0,
        map_types=["niederschlagsradar"],
        background_types=[],
        image_width=520,
        image_height=580,
        steps_past=4,
        steps_future=0,
        hours_future=0,
    )

    now = datetime(2026, 8, 9, 12, 0, 0, tzinfo=timezone.utc)
    colors = {
        now - timedelta(minutes=10): (40, 40, 40),
        now - timedelta(minutes=5): (80, 80, 80),
        now: (120, 120, 120),
    }

    def _mock_fetch(date):
        if date == now - timedelta(minutes=15):
            return None
        if date == now - timedelta(minutes=10):
            time.sleep(0.01)
        elif date == now - timedelta(minutes=5):
            time.sleep(0.02)
        elif date == now:
            time.sleep(0.03)
        return Image.new("RGB", (10, 10), color=colors[date])

    with patch.object(loop, "_get_image_safe", side_effect=_mock_fetch):
        with patch(
            "custom_components.dwd_weather.map_loop.get_time_last_5_min",
            return_value=now,
        ):
            loop.update()

    assert loop._all_times == [
        now - timedelta(minutes=15),
        now - timedelta(minutes=10),
        now - timedelta(minutes=5),
        now,
    ]
    assert [image.getpixel((0, 0)) for image in loop._images] == [
        colors[now - timedelta(minutes=10)],
        colors[now - timedelta(minutes=10)],
        colors[now - timedelta(minutes=5)],
        colors[now],
    ]


def test_future_image_loop_keeps_future_timestamps_when_images_are_identical():
    """Distinct future timestamps must remain even if image bytes are identical."""
    loop = FutureImageLoop(
        minx=9.0,
        miny=47.0,
        maxx=15.0,
        maxy=55.0,
        map_types=["niederschlagsradar"],
        background_types=[],
        image_width=520,
        image_height=580,
        steps_past=2,
        steps_future=0,
        hours_future=2,
        speed=0.5,
        speed_future=2.0,
    )

    now = datetime(2026, 8, 9, 12, 0, 0, tzinfo=timezone.utc)
    identical_img = Image.new("RGB", (10, 10))

    with patch.object(loop, "_get_image_safe", return_value=identical_img):
        with patch(
            "custom_components.dwd_weather.map_loop.get_time_last_5_min",
            return_value=now,
        ):
            loop.update()

    expected_times = [
        now - timedelta(minutes=5),
        now,
    ]
    first_model = datetime(2026, 8, 9, 13, 0, 0, tzinfo=timezone.utc)
    second_model = datetime(2026, 8, 9, 14, 0, 0, tzinfo=timezone.utc)
    expected_times.extend([first_model] * 4)
    expected_times.extend([second_model] * 4)

    assert loop._all_times == expected_times
    assert len(loop._images) == len(expected_times)


def test_future_image_loop_drops_duplicate_now_boundary_frame_when_future_enabled():
    """Drop now when it is identical to now-5 and future playback is active."""
    loop = FutureImageLoop(
        minx=9.0,
        miny=47.0,
        maxx=15.0,
        maxy=55.0,
        map_types=["niederschlagsradar"],
        background_types=[],
        image_width=520,
        image_height=580,
        steps_past=2,
        steps_future=1,
        hours_future=0,
    )

    now = datetime(2026, 8, 9, 12, 0, 0, tzinfo=timezone.utc)
    identical_observed = Image.new("RGB", (10, 10), color=(10, 10, 10))
    future_img = Image.new("RGB", (10, 10), color=(30, 30, 30))

    def _mock_fetch(date):
        if date == now - timedelta(minutes=5):
            return identical_observed
        if date == now:
            return identical_observed
        if date == now + timedelta(minutes=5):
            return future_img
        return None

    with patch.object(loop, "_get_image_safe", side_effect=_mock_fetch):
        with patch(
            "custom_components.dwd_weather.map_loop.get_time_last_5_min",
            return_value=now,
        ):
            loop.update()

    assert loop._all_times == [now - timedelta(minutes=5), now + timedelta(minutes=5)]
    assert len(loop._images) == 2


def test_future_image_loop_images_equal_handles_exceptions():
    """_images_equal should return False when image bytes access fails."""
    loop = FutureImageLoop(
        minx=9.0,
        miny=47.0,
        maxx=15.0,
        maxy=55.0,
        map_types=["niederschlagsradar"],
        background_types=[],
    )

    first = Image.new("RGB", (10, 10), color=(1, 2, 3))
    second = MagicMock()
    second.mode = "RGB"
    second.size = (10, 10)
    second.tobytes.side_effect = RuntimeError("broken image")

    assert loop._images_equal(first, second) is False


def test_future_image_loop_get_image_safe_returns_none_on_error():
    """_get_image_safe should swallow fetch errors and return None."""
    loop = FutureImageLoop(
        minx=9.0,
        miny=47.0,
        maxx=15.0,
        maxy=55.0,
        map_types=["niederschlagsradar"],
        background_types=[],
    )

    with patch.object(loop, "_get_image", side_effect=ConnectionError("boom")):
        assert loop._get_image_safe(datetime.now(timezone.utc)) is None


def _radar_loop(**kwargs) -> FutureImageLoop:
    return FutureImageLoop(
        minx=9.0,
        miny=47.0,
        maxx=15.0,
        maxy=55.0,
        map_types=[WeatherMapType.NIEDERSCHLAGSRADAR],
        background_types=[],
        **kwargs,
    )


def test_future_image_loop_get_image_builds_model_layer_url_and_dark_mode_bg():
    """_get_image should request model layer and dark mode background when configured."""
    loop = FutureImageLoop(
        minx=9.0,
        miny=47.0,
        maxx=15.0,
        maxy=55.0,
        map_types=[WeatherMapType.NIEDERSCHLAGSRADAR],
        background_types=[
            WeatherBackgroundMapType.SATELLIT,
            WeatherBackgroundMapType.LAENDER,
        ],
        dark_mode=True,
    )

    date = datetime(2026, 8, 9, 13, 0, 0, tzinfo=timezone.utc)
    loop._model_times = {date}

    with patch(FETCH_WMS_IMAGE, return_value=Image.new("RGB", (4, 4))) as mock_fetch:
        with patch(
            "custom_components.dwd_weather.map_loop.draw_marker",
            side_effect=lambda img, *_: img,
        ):
            result = loop._get_image(date)

    assert result.size == (4, 4)
    request_url = mock_fetch.call_args[0][0]
    assert request_url.startswith("https://maps.dwd.de/geoserver/dwd/wms?")
    assert (
        "layers=dwd:bluemarble,dwd:Icon-eu_reg00625_fd_sl_TOTPREC01H,dwd:Laender"
        in request_url
    )
    assert "styles=,niederschlagsradar," in request_url
    assert "bgcolor=0x1C1C1C" in request_url


@pytest.mark.parametrize(
    "error",
    [
        ConnectionError("HTTP 500"),
        WMSRedirectError("url", "https://brz-maps.dwd.de/geoserver"),
        TypeError("Unexpected content type: text/html"),
        RuntimeError("Error during image parsing"),
    ],
)
def test_future_image_loop_get_image_raises_fetch_errors(error):
    """_get_image should pass on errors of the WMS request."""
    loop = _radar_loop()
    date = datetime(2026, 8, 9, 13, 0, 0, tzinfo=timezone.utc)

    with patch(FETCH_WMS_IMAGE, side_effect=error):
        with pytest.raises(type(error)):
            loop._get_image(date)


def test_future_image_loop_get_image_raises_frame_not_published_for_unknown_time():
    """An unknown time means that DWD has not published the frame yet."""
    loop = _radar_loop()
    date = datetime(2026, 8, 9, 12, 0, 0, tzinfo=timezone.utc)
    error = WMSServiceException(
        WMSServiceException.INVALID_DIMENSION_VALUE, "no match for time", "url"
    )

    with patch(FETCH_WMS_IMAGE, side_effect=error):
        with pytest.raises(FrameNotPublished):
            loop._get_image(date)
        assert loop._get_image_safe(date) is _FRAME_NOT_PUBLISHED


def test_future_image_loop_get_image_treats_other_service_exceptions_as_errors():
    """An unknown layer is an error, not an unpublished frame."""
    loop = _radar_loop()
    date = datetime(2026, 8, 9, 12, 0, 0, tzinfo=timezone.utc)
    error = WMSServiceException(
        WMSServiceException.LAYER_NOT_DEFINED, "Could not find layer", "url"
    )

    with patch(FETCH_WMS_IMAGE, side_effect=error):
        with pytest.raises(WMSServiceException):
            loop._get_image(date)
        assert loop._get_image_safe(date) is None


def test_future_image_loop_does_not_cache_fallback_as_past_frame():
    """A fallback image must not be cached under the time of the missing frame."""
    loop = _radar_loop(steps_past=3, steps_future=0, hours_future=0)

    now = datetime(2026, 8, 9, 12, 0, 0, tzinfo=timezone.utc)
    older = now - timedelta(minutes=10)
    missing = now - timedelta(minutes=5)
    images = {
        t: Image.new("RGB", (10, 10), color=(i, i, i))
        for i, t in enumerate((older, missing, now))
    }
    failing = {missing}

    def _fetch(date):
        return None if date in failing else images[date]

    with patch(
        "custom_components.dwd_weather.map_loop.get_time_last_5_min",
        return_value=now,
    ):
        with patch.object(loop, "_get_image_safe", side_effect=_fetch):
            loop.update()

        # The fallback is shown with the time it really shows
        assert loop._all_times == [older, missing, now]
        assert loop._display_times == [older, older, now]
        assert missing not in loop._past_cache
        assert older in loop._past_cache

        # The next try fetches the missing frame and shows it with its time
        failing.clear()
        loop._last_attempt = now - _RETRY_COOLDOWN
        with patch.object(loop, "_get_image_safe", side_effect=_fetch) as mock_fetch:
            loop.update()

    assert missing in [call.args[0] for call in mock_fetch.call_args_list]
    assert loop._display_times == [older, missing, now]
    assert loop._images[1] is images[missing]
    assert loop._past_cache[missing] is images[missing]


def test_future_image_loop_logs_fetch_errors(caplog):
    """The warning about missing frames should name the cause."""
    loop = _radar_loop(steps_past=1, steps_future=0, hours_future=0)
    now = datetime(2026, 8, 9, 12, 0, 0, tzinfo=timezone.utc)

    with patch(
        "custom_components.dwd_weather.map_loop.get_time_last_5_min",
        return_value=now,
    ):
        with patch.object(loop, "_get_image", side_effect=ConnectionError("HTTP 503")):
            loop.update()

    assert "Could not fetch 1 weather image(s)" in caplog.text
    assert "HTTP 503" in caplog.text


def test_future_image_loop_reuses_non_expired_model_cache():
    """Valid model cache entries should be reused without refetching model frames."""
    loop = FutureImageLoop(
        minx=9.0,
        miny=47.0,
        maxx=15.0,
        maxy=55.0,
        map_types=["niederschlagsradar"],
        background_types=[],
        steps_past=1,
        steps_future=0,
        hours_future=1,
    )

    now = datetime(2026, 8, 9, 12, 0, 0, tzinfo=timezone.utc)
    model_time = datetime(2026, 8, 9, 13, 0, 0, tzinfo=timezone.utc)
    model_cached = Image.new("RGB", (10, 10), color=(7, 7, 7))
    now_img = Image.new("RGB", (10, 10), color=(8, 8, 8))

    loop._model_run = datetime(2026, 8, 9, 0, 0, 0, tzinfo=timezone.utc)
    loop._model_run_checked = now
    loop._model_cache = {model_time: model_cached}

    with patch(
        "custom_components.dwd_weather.map_loop.get_time_last_5_min",
        return_value=now,
    ):
        with patch.object(loop, "_get_image_safe", return_value=now_img) as mock_fetch:
            loop.update()

    assert mock_fetch.call_count == 1
    assert mock_fetch.call_args[0][0] == now
    assert loop._all_times == [now, model_time, model_time, model_time, model_time]
    assert len(loop._images) == len(loop._all_times)


def _h(hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, 11, hour, minute, tzinfo=timezone.utc)


def _model_loop() -> FutureImageLoop:
    return FutureImageLoop(
        minx=9.0,
        miny=47.0,
        maxx=15.0,
        maxy=55.0,
        map_types=[WeatherMapType.NIEDERSCHLAGSRADAR],
        background_types=[],
        steps_past=1,
        steps_future=0,
        hours_future=2,
    )


def _run_slots(loop, published: set, slots: list[datetime]) -> list[datetime]:
    """Update the loop in the given slots, return the model frames it fetched."""
    fetched: list[datetime] = []

    def _fetch(date):
        if date in loop._model_times:
            fetched.append(date)
        return Image.new("RGB", (10, 10), color=(date.hour, date.minute, 0))

    with (
        patch.object(
            loop, "_model_run_published", side_effect=lambda run: run in published
        ),
        patch.object(loop, "_get_image_safe", side_effect=_fetch),
    ):
        for slot in slots:
            with patch(
                "custom_components.dwd_weather.map_loop.get_time_last_5_min",
                return_value=slot,
            ):
                loop.update()
    return sorted(fetched)


def test_model_frames_are_kept_until_a_new_run_is_published():
    """Model frames are fetched again for a new run only, not every hour."""
    loop = _model_loop()
    published = {_h(0)}

    # The newest published run is found and all model frames are fetched
    assert _run_slots(loop, published, [_h(8)]) == [_h(9), _h(10)]
    assert loop._model_run == _h(0)

    # Within the hour nothing is checked or fetched again
    assert _run_slots(loop, published, [_h(8, 5), _h(8, 55)]) == []

    # An hour later, still no new run: only the hour that enters the window
    assert _run_slots(loop, published, [_h(9)]) == [_h(11)]

    # The 06 UTC run is published: all model frames are fetched again
    published.add(_h(6))
    assert _run_slots(loop, published, [_h(10, 5)]) == [_h(11), _h(12)]
    assert loop._model_run == _h(6)


def test_model_run_check_asks_for_the_next_run_only():
    """With a known run a single request checks for the next one."""
    loop = _model_loop()
    loop._model_run = _h(0)

    with patch.object(loop, "_model_run_published", return_value=False) as check:
        assert loop._latest_model_run(_h(9)) == _h(0)

    check.assert_called_once_with(_h(6))


def test_model_frames_are_fetched_hourly_without_an_answer():
    """If the run cannot be checked, the frames are fetched every hour as before."""
    loop = _model_loop()

    with patch.object(loop, "_model_run_published", side_effect=OSError("down")):
        loop._check_model_run(_h(8))
        assert loop._model_run is None
        loop._model_cache = {_h(9): Image.new("RGB", (10, 10))}

        loop._check_model_run(_h(8, 30))
        assert loop._model_cache != {}

        loop._check_model_run(_h(9))
        assert loop._model_cache == {}


def test_model_frames_are_requested_from_the_known_run():
    """All model frames come from the run the cache belongs to."""
    loop = _model_loop()
    loop._model_times = {_h(10)}

    with patch(FETCH_WMS_IMAGE, return_value=Image.new("RGB", (4, 4))) as fetch:
        loop._get_image(_h(10))
        assert "DIM_REFERENCE_TIME" not in fetch.call_args[0][0]

        loop._model_run = _h(6)
        loop._get_image(_h(10))
        assert "DIM_REFERENCE_TIME=2026-12-11T06:00:00.000Z" in fetch.call_args[0][0]

        # Radar frames have no model run
        loop._get_image(_h(9, 55))
        assert "DIM_REFERENCE_TIME" not in fetch.call_args[0][0]


@pytest.mark.parametrize(
    ("answer", "published"),
    [
        (Image.new("RGB", (1, 1)), True),
        (
            WMSServiceException(
                WMSServiceException.INVALID_DIMENSION_VALUE, "no match", "url"
            ),
            False,
        ),
    ],
)
def test_model_run_published_asks_for_a_single_pixel(answer, published):
    """The check requests one pixel of the first hour of the run."""
    loop = _model_loop()

    with patch(FETCH_WMS_IMAGE, side_effect=[answer]) as fetch:
        assert _MODEL_RUN_PUBLISHED(loop, _h(6)) is published

    url = fetch.call_args[0][0]
    assert "layers=dwd:Icon-eu_reg00625_fd_sl_TOTPREC01H" in url
    assert "width=1&height=1" in url
    assert "TIME=2026-12-11T07:00:00.0Z" in url
    assert "DIM_REFERENCE_TIME=2026-12-11T06:00:00.000Z" in url


def test_model_run_published_passes_on_other_errors():
    """Other errors than an unknown run are errors of the check."""
    loop = _model_loop()
    error = WMSServiceException(WMSServiceException.LAYER_NOT_DEFINED, "x", "url")

    with patch(FETCH_WMS_IMAGE, side_effect=error), pytest.raises(WMSServiceException):
        _MODEL_RUN_PUBLISHED(loop, _h(6))


def _sequential_loop(steps_past: int = 6) -> FutureImageLoop:
    return FutureImageLoop(
        minx=9.0,
        miny=47.0,
        maxx=15.0,
        maxy=55.0,
        map_types=["niederschlagsradar"],
        background_types=[],
        image_width=520,
        image_height=580,
        steps_past=steps_past,
        steps_future=0,
        hours_future=0,
    )


def test_future_image_loop_fetches_frames_one_after_the_other():
    """Only one WMS request runs at a time, with a pause between two requests."""
    loop = _sequential_loop(steps_past=4)
    now = datetime(2026, 8, 9, 12, 0, 0, tzinfo=timezone.utc)
    running = 0
    max_running = 0
    order = []

    def _mock_fetch(date):
        nonlocal running, max_running
        running += 1
        max_running = max(max_running, running)
        order.append(date)
        running -= 1
        return Image.new("RGB", (10, 10))

    with (
        patch.object(loop, "_get_image_safe", side_effect=_mock_fetch),
        patch(
            "custom_components.dwd_weather.map_loop.get_time_last_5_min",
            return_value=now,
        ),
        patch("custom_components.dwd_weather.map_loop._FETCH_PAUSE", 0.5),
        patch("custom_components.dwd_weather.map_loop.time.sleep") as sleep,
    ):
        loop.update()

    assert max_running == 1
    assert order == [now - timedelta(minutes=5 * i) for i in range(3, -1, -1)]
    # A pause between two requests, none before the first
    assert sleep.call_count == 3
    sleep.assert_called_with(0.5)


def test_future_image_loop_stops_after_repeated_failures():
    """After three failed requests in a row the rest of the slot is skipped."""
    loop = _sequential_loop(steps_past=6)
    now = datetime(2026, 8, 9, 12, 0, 0, tzinfo=timezone.utc)
    requested = []

    def _mock_fetch(date):
        # Each request fails (None)
        requested.append(date)

    with (
        patch.object(loop, "_get_image_safe", side_effect=_mock_fetch),
        patch(
            "custom_components.dwd_weather.map_loop.get_time_last_5_min",
            return_value=now,
        ),
    ):
        loop.update()

    assert len(requested) == 3
    assert loop._last_complete is False
    assert loop.get_images() == []


def test_future_image_loop_counts_only_failures_in_a_row():
    """A successful request in between resets the failure count."""
    loop = _sequential_loop(steps_past=6)
    now = datetime(2026, 8, 9, 12, 0, 0, tzinfo=timezone.utc)
    requested = []

    def _mock_fetch(date):
        requested.append(date)
        # Every third request succeeds
        if len(requested) % 3 == 0:
            return Image.new("RGB", (10, 10))
        return None

    with (
        patch.object(loop, "_get_image_safe", side_effect=_mock_fetch),
        patch(
            "custom_components.dwd_weather.map_loop.get_time_last_5_min",
            return_value=now,
        ),
    ):
        loop.update()

    assert len(requested) == 6


def test_future_image_loop_pauses_all_maps_after_a_redirect():
    """A redirect stops the slot at once and pauses later updates."""
    from custom_components.dwd_weather.wms_backoff import WMS_BACKOFF

    loop = _sequential_loop(steps_past=6)
    now = datetime(2026, 8, 9, 12, 0, 0, tzinfo=timezone.utc)
    requested = []

    def _mock_fetch(date):
        requested.append(date)
        loop._fetch_errors[date] = WMSRedirectError("url", "")

    with (
        patch.object(loop, "_get_image_safe", side_effect=_mock_fetch),
        patch(
            "custom_components.dwd_weather.map_loop.get_time_last_5_min",
            return_value=now,
        ),
    ):
        loop.update()
        assert len(requested) == 1
        assert WMS_BACKOFF.active()

        # The next slot does not ask the server while it pauses
        with patch(
            "custom_components.dwd_weather.map_loop.get_time_last_5_min",
            return_value=now + timedelta(minutes=5),
        ):
            loop.update()
        assert len(requested) == 1


def test_future_image_loop_pauses_after_repeated_failures():
    from custom_components.dwd_weather.wms_backoff import WMS_BACKOFF

    loop = _sequential_loop(steps_past=6)
    now = datetime(2026, 8, 9, 12, 0, 0, tzinfo=timezone.utc)

    with (
        patch.object(loop, "_get_image_safe", return_value=None),
        patch(
            "custom_components.dwd_weather.map_loop.get_time_last_5_min",
            return_value=now,
        ),
    ):
        loop.update()

    assert WMS_BACKOFF.active()


def test_future_image_loop_success_ends_the_pause():
    from custom_components.dwd_weather.wms_backoff import WMS_BACKOFF

    loop = _sequential_loop(steps_past=2)
    now = datetime(2026, 8, 9, 12, 0, 0, tzinfo=timezone.utc)
    WMS_BACKOFF.failed("repeated errors", now - timedelta(hours=1))

    with (
        patch.object(loop, "_get_image_safe", return_value=Image.new("RGB", (10, 10))),
        patch(
            "custom_components.dwd_weather.map_loop.get_time_last_5_min",
            return_value=now,
        ),
        patch.object(WMS_BACKOFF, "succeeded", wraps=WMS_BACKOFF.succeeded) as ok,
    ):
        loop.update()

    ok.assert_called_once()


def _update_loop_at(loop, now, fetch):
    with (
        patch.object(loop, "_get_image_safe", side_effect=fetch),
        patch(
            "custom_components.dwd_weather.map_loop.get_time_last_5_min",
            return_value=now,
        ),
    ):
        loop.update()


def test_future_image_loop_sends_a_single_probe_after_a_pause():
    """After a pause only the current frame is requested first."""
    from custom_components.dwd_weather.wms_backoff import WMS_BACKOFF

    loop = _sequential_loop(steps_past=6)
    now = datetime(2026, 8, 9, 12, 0, 0, tzinfo=timezone.utc)
    # The pause is over, no request went through since
    WMS_BACKOFF.failed(
        "repeated errors", datetime.now(timezone.utc) - timedelta(hours=2)
    )
    requested = []

    def _mock_fetch(date):
        requested.append(date)
        return Image.new("RGB", (10, 10))

    _update_loop_at(loop, now, _mock_fetch)

    assert requested == [now]
    assert not WMS_BACKOFF.probing()
    assert loop._last_complete is False


def test_future_image_loop_failed_probe_starts_the_next_pause():
    from custom_components.dwd_weather.wms_backoff import WMS_BACKOFF

    loop = _sequential_loop(steps_past=6)
    now = datetime(2026, 8, 9, 12, 0, 0, tzinfo=timezone.utc)
    WMS_BACKOFF.failed(
        "repeated errors", datetime.now(timezone.utc) - timedelta(hours=2)
    )
    requested = []

    def _mock_fetch(date):
        # Fails without a redirect (None)
        requested.append(date)

    _update_loop_at(loop, now, _mock_fetch)

    assert len(requested) == 1
    assert WMS_BACKOFF.active()


def test_future_image_loop_catches_up_missed_frames_over_several_updates():
    """After a gap the loop fetches at most two missed past frames per update."""
    loop = _sequential_loop(steps_past=6)
    start = datetime(2026, 8, 9, 12, 0, 0, tzinfo=timezone.utc)
    requested = []

    def _mock_fetch(date):
        requested.append(date)
        return Image.new("RGB", (10, 10))

    # First fill: the whole window at once
    _update_loop_at(loop, start, _mock_fetch)
    assert len(requested) == 6

    # 30 minutes later all past frames are missing: now and two past frames
    later = start + timedelta(minutes=30)
    requested.clear()
    _update_loop_at(loop, later, _mock_fetch)
    assert sorted(requested) == [
        later - timedelta(minutes=10),
        later - timedelta(minutes=5),
        later,
    ]
    assert loop._last_complete is False
    # Missing frames show the nearest image meanwhile
    assert len(loop.get_images()) == 6

    # The next slot fetches its new frames and two more of the missed ones
    requested.clear()
    _update_loop_at(loop, later + timedelta(minutes=5), _mock_fetch)
    assert len(requested) == 3
