"""Live detections in the coordinator: pushed detections are de-duplicated,
merged straight into the in-memory detection window, rebuild from cache without
hitting the API until the scan interval elapses or a reconnect catch-up is
pending, and the socket is started and stopped with the config entry.
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr

import custom_components.birdweather.coordinator as coordinator_module
from custom_components.birdweather.const import (
    CONF_BAT_SUPPORT,
    CONF_REALTIME_ENABLED,
    CONF_STATION_ID,
    CONF_STATION_NAME,
    DOMAIN,
    EVENT_BIRDWEATHER,
    KNOWN_DETECTION_IDS_LIMIT,
    LIVE_DETECTION_LIMIT,
)
from custom_components.birdweather.diagnostics import async_get_config_entry_diagnostics

from .coordinator_helpers import make_client, make_coordinator
from .ha_compat import MockConfigEntry

STATION_ID = "12345"
_BASELINE = [{"bird": "American Robin", "count": 500}, {"bird": "Barred Owl", "count": 5}]


def _iso(minutes_ago: float) -> str:
    return (datetime.now(UTC) - timedelta(minutes=minutes_ago)).strftime("%Y-%m-%dT%H:%M:%S+00:00")


def _raw(det_id, cn="American Robin", sp="amerob", minutes_ago=5, cls="bird"):
    """A raw detection as the coordinator's pipeline consumes it."""
    return {
        "id": det_id, "cn": cn, "sn": f"{cn} sci", "spCode": sp, "dt": _iso(minutes_ago),
        "image": "i.jpg", "audio": None, "confidence": 0.9, "classification": cls,
    }


def _node(det_id, cn="American Robin", sp="amerob", minutes_ago=1, cls="avian", **extra):
    """A Detection node as the live socket delivers it."""
    return {
        "id": det_id, "timestamp": _iso(minutes_ago), "confidence": 0.9,
        "species": {"commonName": cn, "scientificName": f"{cn} sci", "ebirdCode": sp,
                    "classification": cls, "imageUrl": "i.jpg"},
        "station": {"id": STATION_ID}, **extra,
    }


def _wired(hass: HomeAssistant, **kwargs):
    """A coordinator whose refresh requests are recorded rather than run."""
    c = make_coordinator(hass, **kwargs)
    c.config_entry.async_create_task = MagicMock()
    c.async_request_refresh = MagicMock(return_value="refresh-coroutine")
    return c


# ---- _on_live_detection ----------------------------------------------------- #


async def test_a_pushed_detection_is_merged_into_the_window_and_requests_a_refresh(hass: HomeAssistant) -> None:
    c = _wired(hass)
    c._on_live_detection(_node("1"))

    assert list(c._pushed_ids) == ["1"]
    assert [d["id"] for d in c._detection_window] == ["1"]
    assert c._detection_window[0]["cn"] == "American Robin"
    assert "1" in c._known_ids
    c.config_entry.async_create_task.assert_called_once()
    assert c.config_entry.async_create_task.call_args.args[:2] == (hass, "refresh-coroutine")


async def test_a_repeated_push_is_ignored(hass: HomeAssistant) -> None:
    c = _wired(hass)
    c._on_live_detection(_node("1"))
    c._on_live_detection(_node("1"))
    assert c.config_entry.async_create_task.call_count == 1


async def test_a_push_the_poll_already_delivered_is_ignored(hass: HomeAssistant) -> None:
    c = _wired(hass, _known_ids=OrderedDict({"1": None}))
    c._on_live_detection(_node("1"))
    assert list(c._pushed_ids) == []
    assert c._detection_window is None
    c.config_entry.async_create_task.assert_not_called()


async def test_a_push_without_an_id_is_ignored(hass: HomeAssistant) -> None:
    c = _wired(hass)
    c._on_live_detection(_node(None))
    assert list(c._pushed_ids) == []
    c.config_entry.async_create_task.assert_not_called()


async def test_a_bat_is_ignored_without_bat_support_and_kept_with_it(hass: HomeAssistant) -> None:
    off = _wired(hass, _bat_support=False)
    off._on_live_detection(_node("1", cn="Little Brown Bat", sp="", cls="bat"))
    assert list(off._pushed_ids) == []
    assert off._bat_window == []
    off.config_entry.async_create_task.assert_not_called()

    on = _wired(hass, _bat_support=True)
    on._on_live_detection(_node("1", cn="Little Brown Bat", sp="", cls="bat"))
    assert list(on._pushed_ids) == ["1"]
    assert on._bat_window[0]["classification"] == "bat"
    on.config_entry.async_create_task.assert_called_once()


async def test_held_detections_and_remembered_ids_are_bounded(hass: HomeAssistant) -> None:
    c = _wired(hass)
    for n in range(LIVE_DETECTION_LIMIT + 5):
        c._on_live_detection(_node(str(n)))
    assert len(c._pushed_ids) == LIVE_DETECTION_LIMIT
    assert "0" not in c._pushed_ids  # the oldest went first
    assert "0" not in {d["id"] for d in c._detection_window}
    assert str(LIVE_DETECTION_LIMIT + 4) in c._pushed_ids

    c._remember_ids(str(n) for n in range(KNOWN_DETECTION_IDS_LIMIT + 10))
    assert len(c._known_ids) == KNOWN_DETECTION_IDS_LIMIT
    assert "0" not in c._known_ids


# ---- _reconcile_window & cached windows ------------------------------------ #


async def test_a_pushed_detection_newer_than_the_feed_fills_the_lag(hass: HomeAssistant) -> None:
    c = make_coordinator(hass)
    c._add_pushed_detection(_raw("9", minutes_ago=1))
    window = c._reconcile_window(
        [_raw("1", minutes_ago=5), _raw("2", minutes_ago=9)],
        c._detection_window,
        overlapped=False,
        now=datetime.now(UTC),
        bat=False,
    )

    assert [d["id"] for d in window] == ["9", "1", "2"]  # newest first
    assert "9" in c._pushed_ids  # kept until a poll lists it
    assert {"1", "2"} <= set(c._known_ids)


async def test_the_cached_window_copy_is_independent_of_the_stored_one(hass: HomeAssistant) -> None:
    c = make_coordinator(hass)
    c._add_pushed_detection(_raw("9", minutes_ago=1))
    birds = c._cached_bird_window(datetime.now(UTC))
    birds["detections"][0]["audio"] = "changed"
    assert c._detection_window[0]["audio"] is None


async def test_a_detection_the_poll_now_lists_is_confirmed_and_not_duplicated(hass: HomeAssistant) -> None:
    c = make_coordinator(hass)
    c._add_pushed_detection(_raw("9", minutes_ago=1))
    window = c._reconcile_window(
        [_raw("9", minutes_ago=1), _raw("1", minutes_ago=5)],
        c._detection_window,
        overlapped=False,
        now=datetime.now(UTC),
        bat=False,
    )
    assert [d["id"] for d in window] == ["9", "1"]  # once, not twice
    assert list(c._pushed_ids) == []


async def test_a_detection_the_feed_has_moved_past_is_dropped(hass: HomeAssistant) -> None:
    """The feed holds something newer but not this: it will never list it."""
    c = make_coordinator(hass)
    c._add_pushed_detection(_raw("9", minutes_ago=3))
    window = c._reconcile_window(
        [_raw("1", minutes_ago=1)],
        c._detection_window,
        overlapped=False,
        now=datetime.now(UTC),
        bat=False,
    )
    assert [d["id"] for d in window] == ["1"]
    assert list(c._pushed_ids) == []


async def test_a_stale_or_undated_pushed_detection_is_dropped(hass: HomeAssistant) -> None:
    c = make_coordinator(hass)
    c._add_pushed_detection(_raw("old", minutes_ago=24 * 60 + 5))
    c._add_pushed_detection({**_raw("undated"), "dt": None})
    window = c._reconcile_window(
        [],
        c._detection_window,
        overlapped=False,
        now=datetime.now(UTC),
        bat=False,
    )
    assert window == []
    assert list(c._pushed_ids) == []


async def test_bats_merge_into_bat_window_and_birds_into_bird_window(hass: HomeAssistant) -> None:
    c = make_coordinator(hass, _bat_support=True)
    c._add_pushed_detection(_raw("b", cn="Little Brown Bat", sp="", minutes_ago=1, cls="bat"))
    c._add_pushed_detection(_raw("r", minutes_ago=2))
    now = datetime.now(UTC)
    assert [d["id"] for d in c._cached_bird_window(now)["detections"]] == ["r"]
    assert [d["id"] for d in c._cached_bat_window(now)["detections"]] == ["b"]


async def test_a_held_bat_is_dropped_once_bat_support_is_off(hass: HomeAssistant) -> None:
    c = make_coordinator(hass, _bat_support=True)
    c._add_pushed_detection(_raw("b", minutes_ago=1, cls="bat"))
    c._bat_support = False
    bats = c._cached_bat_window(datetime.now(UTC))
    assert bats["detections"] == []
    assert list(c._pushed_ids) == []


async def test_an_unmerged_feed_keeps_the_apis_order(hass: HomeAssistant) -> None:
    c = make_coordinator(hass)
    feed = [_raw("2", minutes_ago=2), _raw("1", minutes_ago=1)]  # deliberately not sorted
    window = c._reconcile_window(
        feed, None, overlapped=False, now=datetime.now(UTC), bat=False
    )
    assert [d["id"] for d in window] == ["2", "1"]


async def test_unconfirmed_push_does_not_cut_incremental_paging_short(hass: HomeAssistant) -> None:
    """stop_at_ids must only carry IDs confirmed by a prior poll, never unconfirmed pushes."""
    client = make_client(
        baseline=_BASELINE,
        detections={"detections": [_raw("1", minutes_ago=30)], "truncated": False, "overlapped": False},
    )
    c = make_coordinator(hass=hass, client=client, options={CONF_REALTIME_ENABLED: True})
    await c._async_update_data()

    c._add_pushed_detection(_raw("3", cn="Barred Owl", sp="brdowl", minutes_ago=2))
    c._last_poll_at -= c.update_interval  # age cache past scan interval
    client.get_raw_detections.return_value = {
        "detections": [_raw("3", cn="Barred Owl", sp="brdowl", minutes_ago=2), _raw("2", minutes_ago=10), _raw("1", minutes_ago=30)],
        "truncated": False,
        "overlapped": True,
    }
    await c._async_update_data()

    stop_at = client.get_raw_detections.call_args.kwargs["stop_at_ids"]
    assert stop_at == {"1"}
    assert "3" not in stop_at
    assert list(c._pushed_ids) == []
    assert [d["id"] for d in c._detection_window] == ["3", "2", "1"]


# ---- cache-age gating & zero API calls on pushes ---------------------------- #


async def test_burst_of_pushes_inside_scan_interval_makes_zero_api_calls(hass: HomeAssistant) -> None:
    client = make_client(
        baseline=_BASELINE,
        detections={"detections": [_raw("1", minutes_ago=30)]},
        overview={"today_total": 7, "today_top": [{"species": "American Robin", "sp_code": "amerob", "count": 7}]},
        sensors={"environment": {"temperature": 21.5}},
    )
    c = make_coordinator(hass=hass, client=client, options={CONF_REALTIME_ENABLED: True})
    await c._async_update_data()

    # Reset all client call counts after the initial poll.
    for method in (
        client.get_raw_detections,
        client.get_overview,
        client.get_sensors,
        client.get_station_timezone,
        client.get_baseline_count,
        client.get_time_of_day,
    ):
        method.reset_mock()

    # Burst of pushes inside one scan interval: every rebuild uses cache only.
    c._add_pushed_detection(_raw("2", cn="Barred Owl", sp="brdowl", minutes_ago=2))
    data1 = await c._async_update_data()
    c._add_pushed_detection(_raw("3", cn="Northern Cardinal", sp="norcar", minutes_ago=1))
    data2 = await c._async_update_data()

    assert data1["last_detection"]["species"] == "Barred Owl"
    assert data2["last_detection"]["species"] == "Northern Cardinal"
    assert data2["today_total"] == 7
    assert data2["sensors"] == {"environment": {"temperature": 21.5}}
    for method in (
        client.get_raw_detections,
        client.get_overview,
        client.get_sensors,
        client.get_station_timezone,
        client.get_baseline_count,
        client.get_time_of_day,
    ):
        method.assert_not_called()

    # Once the cache ages past the scan interval, the next refresh polls the API
    # (even if another push arrived on a busy station).
    c._last_poll_at -= c.update_interval
    c._add_pushed_detection(_raw("4", cn="Blue Jay", sp="blujay", minutes_ago=0.5))
    client.get_raw_detections.return_value = {
        "detections": [
            _raw("3", cn="Northern Cardinal", sp="norcar", minutes_ago=1),
            _raw("2", cn="Barred Owl", sp="brdowl", minutes_ago=2),
            _raw("1", minutes_ago=30),
        ],
        "overlapped": True,
    }
    data3 = await c._async_update_data()

    assert client.get_raw_detections.await_count == 1
    assert client.get_overview.await_count == 1
    assert client.get_sensors.await_count == 1
    assert data3["last_detection"]["species"] == "Blue Jay"
    assert list(c._pushed_ids) == ["4"]  # 2 and 3 confirmed; 4 still ahead of poll


async def test_reconnect_catchup_polls_immediately_inside_scan_interval(hass: HomeAssistant) -> None:
    client = make_client(baseline=_BASELINE, detections={"detections": [_raw("1", minutes_ago=30)]})
    c = make_coordinator(hass=hass, client=client, options={CONF_REALTIME_ENABLED: True})
    await c._async_update_data()
    client.get_raw_detections.reset_mock()
    client.get_overview.reset_mock()
    client.get_sensors.reset_mock()

    # Cache is fresh, but a reconnect catch-up is pending -> polls right away.
    c._catchup_pending = True
    client.get_raw_detections.return_value = {
        "detections": [_raw("2", cn="Barred Owl", sp="brdowl", minutes_ago=1), _raw("1", minutes_ago=30)],
        "overlapped": True,
    }
    data = await c._async_update_data()

    assert client.get_raw_detections.await_count == 1
    assert client.get_overview.await_count == 1
    assert client.get_sensors.await_count == 1
    assert c._catchup_pending is False
    assert data["last_detection"]["species"] == "Barred Owl"


# ---- a failing API while pushes keep arriving ------------------------------- #


async def test_a_failed_poll_is_not_retried_by_pushes_inside_the_interval(
    hass: HomeAssistant,
) -> None:
    """While the API fails, pushes rebuild from the cache instead of retrying it."""
    from homeassistant.helpers.update_coordinator import UpdateFailed

    from custom_components.birdweather.client import BirdWeatherError

    client = make_client(
        baseline=_BASELINE, detections={"detections": [_raw("1", minutes_ago=30)]}
    )
    c = make_coordinator(hass=hass, client=client, options={CONF_REALTIME_ENABLED: True})
    await c._async_update_data()

    c._last_poll_at -= c.update_interval  # the scheduled poll is due
    client.get_raw_detections.side_effect = BirdWeatherError("transport error: down")
    attempts = client.get_raw_detections.await_count
    with pytest.raises(UpdateFailed):
        await c._async_update_data()
    assert client.get_raw_detections.await_count == attempts + 1

    for det_id, species, minutes_ago in (("2", "Barred Owl", 3), ("3", "Northern Cardinal", 2), ("4", "Blue Jay", 1)):
        c._add_pushed_detection(_raw(det_id, cn=species, minutes_ago=minutes_ago))
        data = await c._async_update_data()
        assert data["last_detection"]["species"] == species  # rebuilt from the cache
    assert client.get_raw_detections.await_count == attempts + 1

    # Once the scan interval has passed since the failed attempt, poll again.
    c._last_poll_at -= c.update_interval
    with pytest.raises(UpdateFailed):
        await c._async_update_data()
    assert client.get_raw_detections.await_count == attempts + 2


async def test_a_failed_poll_honours_a_longer_retry_after(hass: HomeAssistant) -> None:
    from homeassistant.helpers.update_coordinator import UpdateFailed

    from custom_components.birdweather.client import BirdWeatherError

    client = make_client(
        baseline=_BASELINE, detections={"detections": [_raw("1", minutes_ago=30)]}
    )
    c = make_coordinator(hass=hass, client=client, options={CONF_REALTIME_ENABLED: True})
    await c._async_update_data()

    c._last_poll_at -= c.update_interval
    client.get_raw_detections.side_effect = BirdWeatherError("429", retry_after=1800)
    with pytest.raises(UpdateFailed):
        await c._async_update_data()
    attempts = client.get_raw_detections.await_count

    # Past the scan interval, but still inside the Retry-After delay.
    c._last_poll_at -= c.update_interval
    c._add_pushed_detection(_raw("2", cn="Barred Owl", sp="brdowl", minutes_ago=1))
    data = await c._async_update_data()
    assert data["last_detection"]["species"] == "Barred Owl"
    assert client.get_raw_detections.await_count == attempts

    # Once the Retry-After delay has passed, poll again.
    c._last_poll_at -= timedelta(seconds=1800)
    client.get_raw_detections.side_effect = None
    client.get_raw_detections.return_value = {
        "detections": [_raw("1", minutes_ago=30)], "overlapped": True,
    }
    await c._async_update_data()
    assert client.get_raw_detections.await_count == attempts + 1
    assert c._poll_retry_after is None


async def test_a_failed_reconnect_catchup_is_cleared_by_the_attempt(
    hass: HomeAssistant,
) -> None:
    from homeassistant.helpers.update_coordinator import UpdateFailed

    from custom_components.birdweather.client import BirdWeatherError

    client = make_client(
        baseline=_BASELINE, detections={"detections": [_raw("1", minutes_ago=30)]}
    )
    c = make_coordinator(hass=hass, client=client, options={CONF_REALTIME_ENABLED: True})
    await c._async_update_data()

    c._catchup_pending = True
    client.get_raw_detections.side_effect = BirdWeatherError("transport error: down")
    attempts = client.get_raw_detections.await_count
    with pytest.raises(UpdateFailed):
        await c._async_update_data()
    assert client.get_raw_detections.await_count == attempts + 1
    assert c._catchup_pending is False

    c._add_pushed_detection(_raw("2", cn="Barred Owl", sp="brdowl", minutes_ago=1))
    await c._async_update_data()
    assert client.get_raw_detections.await_count == attempts + 1


# ---- the poll with live detections ------------------------------------------ #


async def test_poll_shows_a_pushed_detection_the_api_has_not_listed_yet(hass: HomeAssistant) -> None:
    polled = {"detections": [_raw("1", minutes_ago=30)]}
    c = make_coordinator(
        hass,
        client=make_client(baseline=_BASELINE, detections=polled),
        options={CONF_REALTIME_ENABLED: True},
    )
    c._add_pushed_detection(_raw("9", cn="Barred Owl", sp="brdowl", minutes_ago=1))

    data = await c._async_update_data()

    assert data["last_detection"]["species"] == "Barred Owl"
    assert {d["species"] for d in data["recent_detections"]} == {"American Robin", "Barred Owl"}
    assert {d["species"] for d in data["detections_24h"]} == {"American Robin", "Barred Owl"}
    # Held until a poll lists it.
    assert "9" in c._pushed_ids


async def test_poll_does_not_double_count_once_the_api_lists_it(hass: HomeAssistant) -> None:
    owl = _raw("9", cn="Barred Owl", sp="brdowl", minutes_ago=1)
    client = make_client(baseline=_BASELINE, detections={"detections": [_raw("1", minutes_ago=30)]})
    c = make_coordinator(hass, client=client, options={CONF_REALTIME_ENABLED: True})
    c._add_pushed_detection(dict(owl))
    await c._async_update_data()

    c._last_poll_at -= c.update_interval
    client.get_raw_detections.return_value = {
        "detections": [dict(owl), _raw("1", minutes_ago=30)],
        "overlapped": True,
    }
    data = await c._async_update_data()

    assert list(c._pushed_ids) == []
    owls = [d for d in data["recent_detections"] if d["species"] == "Barred Owl"]
    assert len(owls) == 1
    assert owls[0]["count"] == 1


async def test_a_pushed_detection_honours_the_feed_confidence_filter(hass: HomeAssistant) -> None:
    c = make_coordinator(
        hass,
        client=make_client(baseline=_BASELINE, detections={"detections": []}),
        options={CONF_REALTIME_ENABLED: True, "feed_min_confidence": 95},
    )
    c._add_pushed_detection({**_raw("9", minutes_ago=1), "confidence": 0.5})
    data = await c._async_update_data()
    assert data["last_detection"] is None


async def test_a_pushed_new_species_fires_its_event(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(domain=DOMAIN, unique_id=STATION_ID, entry_id="test_entry")
    entry.add_to_hass(hass)
    dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, STATION_ID)}
    )
    events: list = []
    hass.bus.async_listen(EVENT_BIRDWEATHER, callback(lambda e: events.append(e)))

    c = make_coordinator(
        hass=hass,
        client=make_client(baseline=_BASELINE, detections={"detections": [_raw("1", minutes_ago=30)]}),
        options={CONF_REALTIME_ENABLED: True},
        _seen_species={"American Robin": _iso(9999)},
        _prev_recent_species={"American Robin"},
    )
    c._add_pushed_detection(_raw("9", cn="Barred Owl", sp="brdowl", minutes_ago=1))
    await c._async_update_data()
    await hass.async_block_till_done()

    assert [e.data["species"] for e in events if e.data["type"] == "new_species"] == ["Barred Owl"]


# ---- reconnect catch-up ----------------------------------------------------- #


async def test_a_reconnect_marks_catchup_pending_and_requests_one_refresh(hass: HomeAssistant) -> None:
    c = _wired(hass)
    c._on_realtime_connection(True)            # first connection: nothing to catch up on
    assert c._catchup_pending is False
    c.config_entry.async_create_task.assert_not_called()

    c._on_realtime_connection(False)
    assert c._catchup_pending is False
    c.config_entry.async_create_task.assert_not_called()

    c._on_realtime_connection(True)
    assert c._catchup_pending is True
    c.config_entry.async_create_task.assert_called_once()

    c._on_realtime_connection(True)            # no second catch-up without another drop
    assert c.config_entry.async_create_task.call_count == 1


# ---- lifecycle -------------------------------------------------------------- #


class FakeRealtime:
    """Stands in for the socket client: records its callbacks, runs until cancelled."""

    instances: list[FakeRealtime] = []

    def __init__(self, session, station_id, on_detection, on_connection_change=None) -> None:
        self.station_id = station_id
        self.on_detection = on_detection
        self.on_connection_change = on_connection_change
        self.connected = False
        self.cancelled = False
        self.started = asyncio.Event()
        FakeRealtime.instances.append(self)

    async def run(self) -> None:
        self.started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.cancelled = True
            raise


@pytest.fixture
def fake_realtime():
    FakeRealtime.instances = []
    with patch.object(coordinator_module, "BirdWeatherRealtime", FakeRealtime):
        yield FakeRealtime


async def _setup(hass: HomeAssistant, client, **options) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN, unique_id=STATION_ID, title="Backyard",
        data={CONF_STATION_ID: STATION_ID, CONF_STATION_NAME: "Backyard", CONF_BAT_SUPPORT: False},
        options=options,
    )
    entry.add_to_hass(hass)
    with (
        patch("custom_components.birdweather.async_setup", return_value=True),
        patch("custom_components.birdweather.coordinator.BirdWeatherClient", return_value=client),
    ):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    return entry


@pytest.mark.live_socket
async def test_default_off_means_no_socket(hass: HomeAssistant, fake_realtime) -> None:
    entry = await _setup(hass, make_client(baseline=_BASELINE))
    assert entry.state is ConfigEntryState.LOADED
    assert fake_realtime.instances == []
    assert entry.runtime_data.realtime_enabled is False
    assert entry.runtime_data.realtime_connected is False
    await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.live_socket
async def test_entry_starts_the_socket_when_enabled_and_stops_it_on_unload(
    hass: HomeAssistant, fake_realtime
) -> None:
    entry = await _setup(hass, make_client(baseline=_BASELINE), **{CONF_REALTIME_ENABLED: True})
    assert entry.state is ConfigEntryState.LOADED

    (rt,) = fake_realtime.instances
    assert rt.station_id == STATION_ID
    await asyncio.wait_for(rt.started.wait(), 5)
    coordinator = entry.runtime_data
    assert coordinator.realtime_enabled is True

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert rt.cancelled
    assert coordinator._realtime_task is None


@pytest.mark.live_socket
async def test_starting_twice_opens_one_socket(hass: HomeAssistant, fake_realtime) -> None:
    entry = await _setup(hass, make_client(baseline=_BASELINE), **{CONF_REALTIME_ENABLED: True})
    await entry.runtime_data.async_start_realtime()
    assert len(fake_realtime.instances) == 1
    await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.live_socket
async def test_a_push_updates_entities_right_away_with_zero_api_calls(
    hass: HomeAssistant, fake_realtime
) -> None:
    client = make_client(
        baseline=_BASELINE,
        detections={"detections": [_raw("1", minutes_ago=30)]},
        overview={"today_total": 1, "today_top": []},
        time_of_day={"by_species": {}, "station": [0] * 24},
    )
    entry = await _setup(hass, client, **{CONF_REALTIME_ENABLED: True})
    coordinator = entry.runtime_data
    (rt,) = fake_realtime.instances
    assert coordinator.data["last_detection"]["species"] == "American Robin"
    polls = client.get_raw_detections.await_count
    overviews = client.get_overview.await_count
    sensors = client.get_sensors.await_count

    # BirdWeather pushes a detection: entities update immediately with ZERO API calls.
    rt.connected = True
    rt.on_detection(_node("2", cn="Barred Owl", sp="brdowl", minutes_ago=0))
    await hass.async_block_till_done()

    assert coordinator.data["last_detection"]["species"] == "Barred Owl"
    assert client.get_raw_detections.await_count == polls
    assert client.get_overview.await_count == overviews
    assert client.get_sensors.await_count == sensors
    assert coordinator.realtime_connected is True

    # A burst inside the cooldown also makes zero API calls, and isn't lost.
    rt.on_detection(_node("3", cn="Northern Cardinal", sp="norcar", minutes_ago=0))
    await hass.async_block_till_done()
    assert client.get_raw_detections.await_count == polls
    assert "3" in coordinator._pushed_ids

    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


@pytest.mark.live_socket
async def test_polling_carries_on_while_the_socket_is_down(hass: HomeAssistant, fake_realtime) -> None:
    client = make_client(baseline=_BASELINE, detections={"detections": [_raw("1", minutes_ago=30)]})
    entry = await _setup(hass, client, **{CONF_REALTIME_ENABLED: True})
    coordinator = entry.runtime_data
    assert coordinator.realtime_connected is False

    # Advance past the scan interval so the scheduled poll fetches from the API.
    coordinator._last_poll_at -= coordinator.update_interval
    client.get_raw_detections.return_value = {
        "detections": [_raw("5", cn="Barred Owl", sp="brdowl", minutes_ago=1), _raw("1", minutes_ago=30)],
        "overlapped": True,
    }
    await coordinator.async_refresh()

    assert coordinator.last_update_success
    assert coordinator.data["last_detection"]["species"] == "Barred Owl"
    await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.live_socket
async def test_reconnect_triggers_a_catch_up_poll(hass: HomeAssistant, fake_realtime) -> None:
    client = make_client(baseline=_BASELINE, detections={"detections": [_raw("1", minutes_ago=30)]})
    entry = await _setup(hass, client, **{CONF_REALTIME_ENABLED: True})
    (rt,) = fake_realtime.instances
    polls = client.get_raw_detections.await_count

    rt.on_connection_change(True)
    await hass.async_block_till_done()
    assert client.get_raw_detections.await_count == polls  # first connection: nothing missed

    rt.on_connection_change(False)
    rt.on_connection_change(True)
    await hass.async_block_till_done()
    assert client.get_raw_detections.await_count == polls + 1

    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


@pytest.mark.live_socket
async def test_diagnostics_report_the_socket(hass: HomeAssistant, fake_realtime) -> None:
    entry = await _setup(hass, make_client(baseline=_BASELINE), **{CONF_REALTIME_ENABLED: True})
    (rt,) = fake_realtime.instances
    rt.connected = True

    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert diag["coordinator"]["realtime_enabled"] is True
    assert diag["coordinator"]["realtime_connected"] is True
    await hass.config_entries.async_unload(entry.entry_id)
