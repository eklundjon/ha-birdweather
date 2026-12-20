"""Tests for diagnostics redaction."""

from __future__ import annotations

import json
from datetime import date
from zoneinfo import ZoneInfo

from homeassistant.core import HomeAssistant

from custom_components.birdweather.const import (
    CONF_REALTIME_ENABLED,
    CONF_STATION_ID,
    CONF_STATION_NAME,
    DOMAIN,
)
from custom_components.birdweather.diagnostics import (
    async_get_config_entry_diagnostics,
)

from .coordinator_helpers import STATION_ID, make_coordinator
from .ha_compat import MockConfigEntry


def _coordinator(hass: HomeAssistant, options: dict | None = None):
    """A real coordinator on an entry whose title holds the station name."""
    coord = make_coordinator(
        hass, data={CONF_STATION_NAME: "Backyard"}, options=options or {}
    )
    hass.config_entries.async_update_entry(coord.config_entry, title="Backyard")
    coord.config_entry.runtime_data = coord
    return coord


async def test_diagnostics_redacts_station_identity(hass: HomeAssistant) -> None:
    coord = _coordinator(
        hass, options={"audio_enabled": True, CONF_REALTIME_ENABLED: True}
    )
    coord._baseline_species_count = 42
    coord._baseline_fetched_date = date(2026, 6, 15)
    coord._seen_species = {f"Bird {n}": "2026-01-01" for n in range(87)}
    coord._station_tz = ZoneInfo("Europe/Berlin")
    coord.data = {"recent_detections": []}

    diag = await async_get_config_entry_diagnostics(hass, coord.config_entry)

    # The station id must not survive anywhere in the dump.
    assert STATION_ID not in json.dumps(diag, default=str)
    e = diag["entry"]
    assert e["data"][CONF_STATION_ID] == "**REDACTED**"
    assert e["data"][CONF_STATION_NAME] == "**REDACTED**"
    assert e["unique_id"] == "**REDACTED**"
    assert e["title"] == "**REDACTED**"
    # Non-sensitive options pass through.
    assert e["options"] == {"audio_enabled": True, CONF_REALTIME_ENABLED: True}

    # Coordinator summary + data are included.
    summary = diag["coordinator"]
    assert summary["last_update_success"] is True
    assert summary["update_interval"] == "0:10:00"
    assert summary["baseline_species_count"] == 42
    assert summary["baseline_fetched_date"] == "2026-06-15"
    assert summary["lifetime_species_count"] == 87
    assert summary["station_timezone"] == "Europe/Berlin"
    assert summary["realtime_enabled"] is True
    assert summary["realtime_connected"] is False
    assert diag["data"] == {"recent_detections": []}


async def test_diagnostics_handles_unfetched_baseline(hass: HomeAssistant) -> None:
    coord = _coordinator(hass)
    coord.last_update_success = False

    diag = await async_get_config_entry_diagnostics(hass, coord.config_entry)
    assert diag["coordinator"]["baseline_fetched_date"] is None
    assert diag["coordinator"]["station_timezone"] is None
    assert diag["coordinator"]["realtime_enabled"] is False
    assert diag["data"] is None


async def test_diagnostics_available_when_setup_has_not_completed(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=STATION_ID,
        title="Backyard",
        data={CONF_STATION_ID: STATION_ID, CONF_STATION_NAME: "Backyard"},
    )
    entry.add_to_hass(hass)

    diag = await async_get_config_entry_diagnostics(hass, entry)

    assert diag["coordinator"] is None
    assert diag["data"] is None
    assert STATION_ID not in json.dumps(diag, default=str)
    assert diag["entry"]["title"] == "**REDACTED**"


async def test_diagnostics_scrubs_station_id_from_urls(hass: HomeAssistant) -> None:
    # With audio on, every audio_url is a soundscape URL that names the station
    # twice. Only URLs are scrubbed, and only the whole id: a longer number in
    # a URL and the same digits outside a URL stay intact.
    coord = _coordinator(hass, options={"audio_enabled": True})
    soundscape = (
        f"https://media.birdweather.com/soundscapes/{STATION_ID}/"
        f"{STATION_ID}-20261220-162703.flac"
    )
    image = f"https://media.birdweather.com/species/{STATION_ID}6/Wren.jpg"
    coord.data = {
        "last_detection": {
            "count": int(STATION_ID),
            "detections": [
                {"audio_url": soundscape, "image_url": image, "label": STATION_ID}
            ],
        }
    }

    diag = await async_get_config_entry_diagnostics(hass, coord.config_entry)

    row = diag["data"]["last_detection"]["detections"][0]
    assert row["audio_url"] == (
        "https://media.birdweather.com/soundscapes/**REDACTED**/"
        "**REDACTED**-20261220-162703.flac"
    )
    assert row["image_url"] == image
    assert row["label"] == STATION_ID
    assert diag["data"]["last_detection"]["count"] == int(STATION_ID)
    # The coordinator's own data is untouched.
    assert coord.data["last_detection"]["detections"][0]["audio_url"] == soundscape
