"""Helpers for building a BirdWeatherCoordinator in unit tests.

The coordinator does the real work, but its __init__ wires up an aiohttp
session, ten Store objects and the DataUpdateCoordinator base. For unit tests we
bypass __init__ (via __new__) and set just the attributes the poll touches —
the same approach scripts/coordinator_smoke.py uses to drive
_async_update_data deterministically, but with a stubbed client (no network).
"""

from __future__ import annotations

from collections import OrderedDict
from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

from custom_components.birdweather.coordinator import BirdWeatherCoordinator

_STORE_ATTRS = (
    "_store",
    "_last_seen_store",
    "_yearly_store",
    "_seven_day_store",
    "_events_store",
    "_meta_store",
    "_by_class_store",
    "_seen_today_store",
)


class FakeStore:
    """A Store that loads nothing and silently accepts saves."""

    async def async_load(self) -> Any:
        return None

    async def async_save(self, data: Any) -> None:
        return None


def make_client(
    *,
    baseline: list[dict[str, Any]] | None = None,
    detections: dict[str, Any] | None = None,
    overview: dict[str, Any] | None = None,
    time_of_day: dict[str, Any] | None = None,
    sensors: dict[str, Any] | None = None,
    has_bats: bool = False,
    known_species: list[str] | None = None,
    timezone: str | None = None,
) -> AsyncMock:
    """An AsyncMock BirdWeatherClient with canned poll responses."""
    client = AsyncMock()
    client.get_baseline_count = AsyncMock(
        return_value=baseline if baseline is not None else [{"bird": "American Robin", "count": 100}]
    )
    client.get_raw_detections = AsyncMock(
        return_value=detections if detections is not None else {"detections": []}
    )
    client.get_overview = AsyncMock(return_value=overview if overview is not None else {})
    client.get_time_of_day = AsyncMock(
        return_value=time_of_day if time_of_day is not None else {"by_species": {}, "station": []}
    )
    client.get_sensors = AsyncMock(return_value=sensors if sensors is not None else {})
    client.station_has_bats = AsyncMock(return_value=has_bats)
    client.get_known_species = AsyncMock(
        return_value=known_species if known_species is not None else []
    )
    client.get_station_timezone = AsyncMock(return_value=timezone)
    return client


# The throwaway config entry's id. A test that registers the device for event
# firing registers it under a MockConfigEntry with this id.
ENTRY_ID = "test_entry"


def make_coordinator(
    hass=None, *, client: AsyncMock | None = None, options: dict | None = None, **attrs
):
    """Build a coordinator via __new__ with deterministic fakes and a stub client."""
    c = BirdWeatherCoordinator.__new__(BirdWeatherCoordinator)
    c.hass = hass
    c.station_id = "12345"
    c.device_name = "Test Station"
    # data records a bat-support choice, so _async_setup doesn't make one.
    c.config_entry = SimpleNamespace(
        options=options or {}, data={"bat_support": False}, entry_id=ENTRY_ID
    )
    c._client = client or make_client()
    # The poll interval __init__ would set (the integration's default).
    c.update_interval = timedelta(minutes=10)

    c._baseline_ranks = {}
    c._baseline_species_count = 0
    c._baseline_fetched_date = None
    c._baseline_available = False
    c._baseline_items = []
    c._diel_by_species = {}
    c._diel_station = []
    c._diel_fetched_date = None
    c._stats_imported_date = None
    c._purge_warned = False
    c._graphql_pending = None
    c._station_tz = None
    c._station_tz_checked_date = None
    c._station_tz_warned = None
    c._local_tz = None
    c._station_timezone_generation = 0
    c._detection_window = None
    c._detections_truncated = False
    c._detections_truncated_before = None
    c._event_buffer = []
    c._seen_species = {}
    c._sp_codes = {}
    c._sci_names = {}
    c._last_seen = {}
    c._image_urls = {}
    c._image_attr = {}
    c._links_cache = {}
    c._bats = {}
    c._bat_support = False
    c._last_by_class = {"bird": None, "bat": None}
    c._prev_recent_bats = None
    c._baseline_items = []
    c._seven_day_data = {}
    c._prev_recent_species = None
    c._seen_today = set()
    c._seen_today_date = None
    c._first_of_day_primed = False
    c._first_of_day_tz_generation = None
    c._realtime = None
    c._realtime_task = None
    c._realtime_was_down = False
    c._known_ids = OrderedDict()
    c._pushed_ids = OrderedDict()
    c._bat_window = []
    c._cached_overview = {}
    c._cached_sensors = {}
    c._last_poll_at = None
    c._poll_retry_after = None
    c._catchup_pending = False
    for attr in _STORE_ATTRS:
        setattr(c, attr, FakeStore())
    for key, value in attrs.items():
        setattr(c, key, value)
    # As __init__ and _load_stores set it: history is only seeded when no
    # seen-species log was loaded.
    c._history_pending = attrs.get("_history_pending", not c._seen_species)
    return c
