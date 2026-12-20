from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any
from urllib.parse import quote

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


def _map_strings(value: Any, fn: Callable[[str], str]) -> Any:
    """Apply `fn` to every string inside nested dicts and lists."""
    if isinstance(value, str):
        return fn(value)
    if isinstance(value, dict):
        return {k: _map_strings(v, fn) for k, v in value.items()}
    if isinstance(value, list):
        return [_map_strings(v, fn) for v in value]
    return value


def _station_id_redactor(station_id: str) -> Callable[[str], str]:
    """Replace the station id embedded in URLs inside coordinator data.

    Soundscape audio URLs carry it twice
    (media.birdweather.com/soundscapes/<id>/<id>-<date>-<time>.flac). Only
    URLs are scrubbed: the id is a short number, so in other strings it would
    hit dates and counts (a station 2026 against "2026-12-20").
    """
    pattern = re.compile(rf"(?<!\d){re.escape(station_id)}(?!\d)")
    return lambda text: pattern.sub(REDACTED, text) if "://" in text else text


def _token_redactor(token: str) -> Callable[[str], str]:
    """Replace the station token anywhere in coordinator data.

    No reply carries it today, but a future one might (a tokenized private
    media URL, say). Unlike the id it is long enough to match only itself, so
    every string is scrubbed, raw and URL-encoded.
    """
    secrets = {token, quote(token, safe="")}

    def redact(text: str) -> str:
        for secret in secrets:
            text = text.replace(secret, REDACTED)
        return text

    return redact


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: BirdWeatherConfigEntry
) -> dict[str, Any]:
    coordinator = getattr(entry, "runtime_data", None)
    entry_data = async_redact_data(entry.as_dict(), TO_REDACT)
    if coordinator is None:
        return {"entry": entry_data, "coordinator": None, "data": None}
    fetched = coordinator.baseline_fetched_date
    # Token first: the id pass could split a token that contains the id's
    # digits, leaving the rest of it behind.
    data = coordinator.data
    if token := str(entry.data.get(CONF_STATION_TOKEN) or ""):
        data = _map_strings(data, _token_redactor(token))
    if station_id := str(entry.data.get(CONF_STATION_ID) or ""):
        data = _map_strings(data, _station_id_redactor(station_id))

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
