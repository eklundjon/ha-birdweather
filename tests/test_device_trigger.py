"""Tests for the BirdWeather device triggers."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from homeassistant.components import automation
from homeassistant.const import CONF_DEVICE_ID, CONF_DOMAIN, CONF_PLATFORM, CONF_TYPE
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.setup import async_setup_component

from custom_components.birdweather import device_trigger
from custom_components.birdweather.const import (
    BAT_TRIGGER_TYPES,
    CONF_BAT_SUPPORT,
    CONF_STATION_ID,
    DOMAIN,
    EVENT_BIRDWEATHER,
    TRIGGER_FIRST_OF_DAY,
    TRIGGER_NEW_SPECIES,
    TRIGGER_TYPES,
    TRIGGER_UNUSUAL_VISITOR,
)

from .ha_compat import MockConfigEntry

STATION_ID = "12345"
_ACTION_EVENT = "birdweather_test_action"


@pytest.fixture
def device_id(hass: HomeAssistant) -> str:
    entry = MockConfigEntry(domain=DOMAIN, unique_id=STATION_ID, data={CONF_STATION_ID: STATION_ID})
    entry.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, STATION_ID)}
    )
    return device.id


@pytest.fixture
def action_events(hass: HomeAssistant) -> list:
    events: list = []
    hass.bus.async_listen(_ACTION_EVENT, callback(lambda e: events.append(e)))
    return events


async def _install_automation(hass: HomeAssistant, device_id: str, trigger_type: str):
    assert await async_setup_component(
        hass,
        automation.DOMAIN,
        {
            automation.DOMAIN: {
                "trigger": {
                    CONF_PLATFORM: "device",
                    CONF_DOMAIN: DOMAIN,
                    CONF_DEVICE_ID: device_id,
                    CONF_TYPE: trigger_type,
                },
                "action": {"event": _ACTION_EVENT},
            }
        },
    )
    await hass.async_block_till_done()


async def test_lists_all_trigger_types(hass: HomeAssistant, device_id: str) -> None:
    triggers = await device_trigger.async_get_triggers(hass, device_id)
    assert {t[CONF_TYPE] for t in triggers} == set(TRIGGER_TYPES)
    for t in triggers:
        assert t[CONF_PLATFORM] == "device"
        assert t[CONF_DOMAIN] == DOMAIN
        assert t[CONF_DEVICE_ID] == device_id


async def test_first_of_day_is_offered_and_fires(
    hass: HomeAssistant, device_id: str, action_events: list
) -> None:
    triggers = await device_trigger.async_get_triggers(hass, device_id)
    assert TRIGGER_FIRST_OF_DAY in {t[CONF_TYPE] for t in triggers}

    await _install_automation(hass, device_id, TRIGGER_FIRST_OF_DAY)
    hass.bus.async_fire(
        EVENT_BIRDWEATHER,
        {"device_id": device_id, "type": TRIGGER_FIRST_OF_DAY, "species": "Barred Owl"},
    )
    hass.bus.async_fire(
        EVENT_BIRDWEATHER,
        {"device_id": device_id, "type": TRIGGER_NEW_SPECIES, "species": "Barred Owl"},
    )
    await hass.async_block_till_done()
    assert len(action_events) == 1


def test_every_trigger_type_is_translated() -> None:
    """Each device trigger needs a label in the automation editor, and the
    translation file has to match strings.json."""
    pkg = Path(device_trigger.__file__).parent
    strings = json.loads((pkg / "strings.json").read_text(encoding="utf-8"))
    english = json.loads((pkg / "translations" / "en.json").read_text(encoding="utf-8"))
    labels = strings["device_automation"]["trigger_type"]
    assert set(labels) == set(TRIGGER_TYPES + BAT_TRIGGER_TYPES)
    assert english["device_automation"] == strings["device_automation"]


async def test_fires_on_matching_event(
    hass: HomeAssistant, device_id: str, action_events: list
) -> None:
    await _install_automation(hass, device_id, TRIGGER_NEW_SPECIES)
    hass.bus.async_fire(
        EVENT_BIRDWEATHER,
        {"device_id": device_id, "type": TRIGGER_NEW_SPECIES, "species": "Barred Owl"},
    )
    await hass.async_block_till_done()
    assert len(action_events) == 1


async def test_ignores_other_trigger_type(
    hass: HomeAssistant, device_id: str, action_events: list
) -> None:
    await _install_automation(hass, device_id, TRIGGER_NEW_SPECIES)
    hass.bus.async_fire(
        EVENT_BIRDWEATHER, {"device_id": device_id, "type": TRIGGER_UNUSUAL_VISITOR}
    )
    await hass.async_block_till_done()
    assert action_events == []


async def test_ignores_other_device(
    hass: HomeAssistant, device_id: str, action_events: list
) -> None:
    await _install_automation(hass, device_id, TRIGGER_NEW_SPECIES)
    hass.bus.async_fire(
        EVENT_BIRDWEATHER, {"device_id": "not-this-device", "type": TRIGGER_NEW_SPECIES}
    )
    await hass.async_block_till_done()
    assert action_events == []


async def test_bat_activity_only_with_bat_support(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    entry = MockConfigEntry(domain=DOMAIN, unique_id="28811", data={CONF_BAT_SUPPORT: True})
    entry.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, "28811")}
    )
    triggers = await device_trigger.async_get_triggers(hass, device.id)
    assert {t[CONF_TYPE] for t in triggers} == set(TRIGGER_TYPES + BAT_TRIGGER_TYPES)
    # Reading the deprecated DeviceEntry.config_entries logs a warning (2026.10+).
    assert "DeviceEntry.config_entries" not in caplog.text
