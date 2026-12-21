from __future__ import annotations

from pathlib import Path

from homeassistant.components.frontend import add_extra_js_url
from homeassistant.components.http import StaticPathConfig
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.loader import async_get_integration

from .card_resources import async_register_card_resources, async_remove_card_resources
from .const import CONF_STATION_ID, DOMAIN
from .coordinator import (
    BirdWeatherConfigEntry,
    BirdWeatherCoordinator,
    async_get_entry_device,
)
from .legacy_card_loader import async_remove_legacy_card_loader
from .statistics import async_clear_history_statistics

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

PLATFORMS = [Platform.SENSOR, Platform.BINARY_SENSOR]

_CARDS = [
    ("/birdweather/birdweather-bird-card.js",      "www/birdweather-bird-card.js"),
    ("/birdweather/birdweather-bird-list-card.js", "www/birdweather-details-card.js"),
]


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    """Register static paths and inject card JS once at integration load time."""
    www = Path(__file__).parent
    await hass.http.async_register_static_paths(
        [StaticPathConfig(url, str(www / path)) for url, path in _CARDS]
    )
    integration = await async_get_integration(hass, DOMAIN)
    version = integration.version or "dev"
    # The ?v= query busts the browser cache on upgrade; without it, default
    # cache headers would serve a stale card after an update.
    card_urls = [f"{url}?v={version}" for url, _ in _CARDS]
    # add_extra_js_url only reaches pages rendered after this point. The
    # Lovelace resources also cover a page loaded while HA was still starting
    # (see card_resources.py). Update them first, so no page gets the new
    # extra-JS URL alongside an old resource URL.
    await async_register_card_resources(hass, card_urls)
    for url in card_urls:
        add_extra_js_url(hass, url)
    await async_remove_legacy_card_loader(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: BirdWeatherConfigEntry) -> bool:
    coordinator = BirdWeatherCoordinator(hass, entry)
    await coordinator.async_config_entry_first_refresh()

    entry.runtime_data = coordinator
    entry.async_on_unload(entry.add_update_listener(_async_options_updated))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    # Live detections ride on top of the poll; they start after the first
    # refresh, and the coordinator stops them again on unload and shutdown.
    await coordinator.async_start_realtime()

    # One-time: clear a serial_number stamped on the device by older versions.
    # A station ID isn't a serial number, and HA labels it "Serial number" on the
    # device page. HA preserves device fields an integration stops supplying, so
    # dropping it from DeviceInfo doesn't clear an already-registered device —
    # do it explicitly here. Idempotent (no-op once cleared).
    device = async_get_entry_device(
        hass, (DOMAIN, entry.data[CONF_STATION_ID]), entry.entry_id
    )
    if device is not None and device.serial_number is not None:
        dr.async_get(hass).async_update_device(device.id, serial_number=None)

    return True


async def _async_options_updated(
    hass: HomeAssistant, entry: BirdWeatherConfigEntry
) -> None:
    # Reload so every knob takes effect — including the poll interval, which is
    # read in the coordinator's __init__ and so needs a fresh coordinator (a bare
    # refresh wouldn't pick it up).
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: BirdWeatherConfigEntry) -> bool:
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_entry(hass: HomeAssistant, entry: BirdWeatherConfigEntry) -> None:
    """Clean up a removed station's persistent .storage files and statistics.

    That's the six current stores plus any legacy ones left by older versions
    (see async_remove_stores), and the station's two long-term statistics.
    Both are namespaced by station id, so they're safe to delete regardless of
    any other configured stations. (BirdWeather streams audio, so there's no
    on-disk media cache to remove.)

    The cards' dashboard resources go once no BirdWeather entries remain. By
    the time this runs HA has already dropped the entry being removed, so an
    empty list means it was the last.
    """
    await BirdWeatherCoordinator.async_remove_stores(
        hass, entry.data[CONF_STATION_ID]
    )
    async_clear_history_statistics(hass, entry.data[CONF_STATION_ID])
    if not hass.config_entries.async_entries(DOMAIN):
        # Without a station the static paths go away on the next restart, so
        # the cards' resources would only 404.
        await async_remove_card_resources(hass, [url for url, _ in _CARDS])
