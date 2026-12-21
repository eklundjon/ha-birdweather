"""Helpers for building a BirdWeatherCoordinator in unit tests.

The coordinator is built with its real __init__, from a MockConfigEntry, so it
gets every attribute production does and real Store objects (the `hass`
fixture mocks storage, so saves land in `hass_storage`). Only the client is
swapped, for an AsyncMock with canned replies (make_client), so there's no
network. Construction doesn't load the stores; call `await c._async_setup()`
for that, or `await c._load_stores()` for the stores alone.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr

from custom_components.birdweather.const import (
    CONF_BAT_SUPPORT,
    CONF_STATION_ID,
    CONF_STATION_NAME,
    DOMAIN,
)
from custom_components.birdweather.coordinator import BirdWeatherCoordinator

from .ha_compat import MockConfigEntry

# The default config entry's id and station.
ENTRY_ID = "test_entry"
STATION_ID = "12345"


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
    model: str | None = None,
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
    client.get_station_model = AsyncMock(return_value=model)
    return client


def _entry_data(station_id: str) -> dict[str, Any]:
    # A recorded bat-support choice, so _async_setup doesn't make one.
    return {
        CONF_STATION_ID: station_id,
        CONF_STATION_NAME: "Test Station",
        CONF_BAT_SUPPORT: False,
    }


def add_entry(
    hass: HomeAssistant,
    *,
    station_id: str = STATION_ID,
    data: dict[str, Any] | None = None,
    options: dict[str, Any] | None = None,
    device: bool = False,
) -> MockConfigEntry:
    """Add a BirdWeather config entry, and with `device` register its device
    (which `_fire_event` needs before it fires anything)."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=station_id,
        entry_id=ENTRY_ID,
        data={**_entry_data(station_id), **(data or {})},
        options=options or {},
    )
    entry.add_to_hass(hass)
    if device:
        dr.async_get(hass).async_get_or_create(
            config_entry_id=entry.entry_id, identifiers={(DOMAIN, station_id)}
        )
    return entry


def make_coordinator(
    hass: HomeAssistant,
    *,
    client: AsyncMock | None = None,
    data: dict[str, Any] | None = None,
    options: dict[str, Any] | None = None,
    **attrs: Any,
) -> BirdWeatherCoordinator:
    """Build a coordinator with the real __init__ and a stub client.

    Uses the entry a test already added under ENTRY_ID (to register the
    device), filling in any station data it lacks, merging in `data` and
    replacing its options with `options`; otherwise adds one. Any extra keyword
    overrides an attribute after construction (e.g. ``_seen_species={...}``).
    """
    entry = hass.config_entries.async_get_entry(ENTRY_ID)
    if entry is None:
        entry = add_entry(hass, data=data, options=options)
    else:
        hass.config_entries.async_update_entry(
            entry,
            data={
                **_entry_data(entry.unique_id or STATION_ID),
                **entry.data,
                **(data or {}),
            },
            options=entry.options if options is None else options,
        )
    c = BirdWeatherCoordinator(hass, entry)
    c._client = client or make_client()
    for key, value in attrs.items():
        setattr(c, key, value)
    # As _load_stores sets it: history is seeded only when no seen-species log
    # was loaded.
    c._history_pending = attrs.get("_history_pending", not c._seen_species)
    return c
