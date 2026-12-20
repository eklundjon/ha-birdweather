from __future__ import annotations

import re
from typing import Any

from homeassistant.components.diagnostics import REDACTED, async_redact_data
from homeassistant.core import HomeAssistant

from .const import CONF_STATION_ID, CONF_STATION_NAME, CONF_STATION_TOKEN
from .coordinator import BirdWeatherConfigEntry

# The station id / name identify the station; redact them from diagnostics
# shared in bug reports. entry.as_dict() exposes the id in several places, so
# redact them all: data[station_id], the unique_id (which IS the station id), and
# title / station_name (the station's name). async_redact_data matches these keys
# at any depth. The station token is a credential, so it is always redacted.
# (The id is semi-public — it appears in app.birdweather.com URLs —
# but a bug report needn't broadcast it.)
TO_REDACT = {
    CONF_STATION_ID,
    CONF_STATION_NAME,
    CONF_STATION_TOKEN,
    "unique_id",
    "title",
}


def _redact_station_id(value: Any, pattern: re.Pattern[str]) -> Any:
    """Replace the station id embedded in URLs inside coordinator data.

    Soundscape audio URLs carry it twice
    (media.birdweather.com/soundscapes/<id>/<id>-<date>-<time>.flac). Only
    URLs are scrubbed: the id is a short number, so in other strings it would
    hit dates and counts (a station 2026 against "2026-12-20").
    """
    if isinstance(value, str):
        return pattern.sub(REDACTED, value) if "://" in value else value
    if isinstance(value, dict):
        return {k: _redact_station_id(v, pattern) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact_station_id(v, pattern) for v in value]
    return value


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: BirdWeatherConfigEntry
) -> dict[str, Any]:
    coordinator = getattr(entry, "runtime_data", None)
    entry_data = async_redact_data(entry.as_dict(), TO_REDACT)
    if coordinator is None:
        return {"entry": entry_data, "coordinator": None, "data": None}
    fetched = coordinator.baseline_fetched_date
    station_id = str(entry.data.get(CONF_STATION_ID) or "")
    data = (
        _redact_station_id(
            coordinator.data, re.compile(rf"(?<!\d){re.escape(station_id)}(?!\d)")
        )
        if station_id
        else coordinator.data
    )

    return {
        "entry": entry_data,
        "coordinator": {
            "last_update_success": coordinator.last_update_success,
            "update_interval": str(coordinator.update_interval),
            "baseline_species_count": coordinator.baseline_species_count,
            "baseline_fetched_date": fetched.isoformat() if fetched else None,
            "lifetime_species_count": coordinator.lifetime_species_count,
            "station_timezone": coordinator.station_timezone,
            "realtime_enabled": coordinator.realtime_enabled,
            "realtime_connected": coordinator.realtime_connected,
        },
        "data": data,
    }
