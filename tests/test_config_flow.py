"""Tests for the BirdWeather config and options flows."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType

from custom_components.birdweather.client import BirdWeatherError
from custom_components.birdweather.config_flow import SECTION_ADVANCED
from custom_components.birdweather.const import (
    CONF_ABSENCE_DAYS,
    CONF_ALERT_MIN_CONFIDENCE,
    CONF_AUDIO_ENABLED,
    CONF_BAT_SUPPORT,
    CONF_FEED_MIN_CONFIDENCE,
    CONF_NEW_SPECIES_WINDOW_DAYS,
    CONF_NOTABLE_RARITY_WEIGHT,
    CONF_RARITY_PERIOD_MONTHS,
    CONF_REALTIME_ENABLED,
    CONF_RECENT_WINDOW_HOURS,
    CONF_SCAN_INTERVAL,
    CONF_STATION_ID,
    CONF_STATION_NAME,
    CONF_WATCHED_EXTRA,
    CONF_WATCHED_SPECIES,
    DOMAIN,
)

from .ha_compat import MockConfigEntry

STATION_ID = "12345"
_CLIENT = "custom_components.birdweather.config_flow.BirdWeatherClient"
_PATCH_SETUP_ENTRY = "custom_components.birdweather.async_setup_entry"

pytestmark = pytest.mark.usefixtures("skip_component_setup")


def _fake_client(**methods) -> object:
    """A BirdWeatherClient stand-in: patch the class so it returns this.

    Defaults give an empty nearby list (so the initial form renders without
    network) and a valid station lookup; override per test.
    """
    client = AsyncMock()
    client.nearby_stations = AsyncMock(return_value=methods.get("nearby", []))
    client.search_stations = AsyncMock(return_value=methods.get("search", []))
    client.get_station = AsyncMock(
        return_value=methods.get("station", {"id": STATION_ID, "name": "Backyard"})
    )
    if "station_exc" in methods:
        client.get_station.side_effect = methods["station_exc"]
    return client


# ---- user flow ------------------------------------------------------------- #


async def test_user_flow_shows_form(hass: HomeAssistant) -> None:
    with patch(_CLIENT, return_value=_fake_client()):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"


async def test_user_flow_selects_station_creates_entry(hass: HomeAssistant) -> None:
    with (
        patch(_CLIENT, return_value=_fake_client()),
        patch(_PATCH_SETUP_ENTRY, return_value=True),
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_STATION_ID: STATION_ID}
        )
        # Then the bat support step, left at its default.
        assert result["step_id"] == "bats"
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
        await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Backyard"
    assert result["data"] == {
        CONF_STATION_ID: STATION_ID,
        CONF_STATION_NAME: "Backyard",
        CONF_BAT_SUPPORT: False,
    }


def _bat_default(result) -> bool:
    key = next(k for k in result["data_schema"].schema if str(k) == CONF_BAT_SUPPORT)
    return key.default()


async def test_bat_step_pre_ticked_for_bat_edition(hass: HomeAssistant) -> None:
    """A bat-edition PUC gets bat support ticked; the user can still decide."""
    bat_puc = {"id": STATION_ID, "name": "Buggalo Ranch", "edition": "bat"}
    with (
        patch(_CLIENT, return_value=_fake_client(station=bat_puc)),
        patch(_PATCH_SETUP_ENTRY, return_value=True),
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_STATION_ID: STATION_ID}
        )
        assert result["step_id"] == "bats"
        assert _bat_default(result) is True
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_BAT_SUPPORT: True}
        )
        await hass.async_block_till_done()

    assert result["data"][CONF_BAT_SUPPORT] is True


async def test_reconfigure_toggles_bat_support(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=STATION_ID,
        title="Backyard",
        data={CONF_STATION_ID: STATION_ID, CONF_STATION_NAME: "Backyard", CONF_BAT_SUPPORT: True},
    )
    entry.add_to_hass(hass)

    result = await entry.start_reconfigure_flow(hass)
    assert result["step_id"] == "reconfigure"
    assert _bat_default(result) is True

    with patch(_PATCH_SETUP_ENTRY, return_value=True):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_BAT_SUPPORT: False}
        )
        await hass.async_block_till_done()

    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_BAT_SUPPORT] is False
    assert entry.data[CONF_STATION_ID] == STATION_ID


async def test_user_flow_invalid_station(hass: HomeAssistant) -> None:
    """A serial the API doesn't recognise (None) surfaces as invalid_station."""
    with patch(_CLIENT, return_value=_fake_client(station=None)):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_STATION_ID: STATION_ID}
        )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_station"}


async def test_user_flow_cannot_connect(hass: HomeAssistant) -> None:
    """A transport/API failure during lookup surfaces as cannot_connect."""
    with patch(_CLIENT, return_value=_fake_client(station_exc=BirdWeatherError("boom"))):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_STATION_ID: STATION_ID}
        )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "cannot_connect"}


async def test_user_flow_no_selection(hass: HomeAssistant) -> None:
    """Submitting with neither a station nor a search re-renders with an error."""
    with patch(_CLIENT, return_value=_fake_client()):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {}
        )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "no_selection"}


def _station_options(result) -> list[dict]:
    selector = next(
        v for k, v in result["data_schema"].schema.items() if str(k) == CONF_STATION_ID
    )
    return list(selector.config["options"])


async def test_user_form_lists_nearby_stations(hass: HomeAssistant) -> None:
    nearby = [
        {"id": 1, "name": "Backyard", "state": "Texas", "distance_km": 3.4},
        {"id": 22, "name": None, "country": "Mexico", "distance_km": 18.0},
        {"id": 333, "name": "Ridge"},
    ]
    client = _fake_client(nearby=nearby)
    with patch(_CLIENT, return_value=client):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
    client.nearby_stations.assert_awaited_once_with(
        hass.config.latitude, hass.config.longitude, radius_km=25, first=25
    )
    assert _station_options(result) == [
        {"value": "1", "label": "Backyard · Texas · 3 km"},
        {"value": "22", "label": "Station 22 · Mexico · 18 km"},
        {"value": "333", "label": "Ridge"},
    ]
    assert result["description_placeholders"] == {"count": "3"}


async def test_user_search_re_renders_with_matching_stations(hass: HomeAssistant) -> None:
    client = _fake_client(search=[{"id": 7, "name": "Sandy Ranch", "state": "Texas"}])
    with patch(_CLIENT, return_value=client):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"search": " sandy "}
        )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    assert result["errors"] == {}
    client.search_stations.assert_awaited_once_with(query="sandy", first=25)
    assert _station_options(result) == [{"value": "7", "label": "Sandy Ranch · Texas"}]
    # The search term stays in its field for the next attempt.
    search_key = next(k for k in result["data_schema"].schema if str(k) == "search")
    assert search_key.default() == "sandy"


async def test_station_list_failure_shows_cannot_connect(hass: HomeAssistant) -> None:
    client = _fake_client()
    client.nearby_stations.side_effect = BirdWeatherError("boom")
    with patch(_CLIENT, return_value=client):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "cannot_connect"}
    # A station ID can still be pasted.
    assert _station_options(result) == []


async def test_user_flow_already_configured(hass: HomeAssistant) -> None:
    MockConfigEntry(
        domain=DOMAIN, unique_id=STATION_ID, data={CONF_STATION_ID: STATION_ID}
    ).add_to_hass(hass)

    with patch(_CLIENT, return_value=_fake_client()):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_STATION_ID: STATION_ID}
        )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


# ---- options flow ---------------------------------------------------------- #


def _entry(hass: HomeAssistant, **options) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=STATION_ID,
        data={CONF_STATION_ID: STATION_ID, CONF_STATION_NAME: "Backyard"},
        options=options,
    )
    entry.add_to_hass(hass)
    return entry


async def test_options_flow_saves_values(hass: HomeAssistant) -> None:
    entry = _entry(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "init"

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={
            CONF_NOTABLE_RARITY_WEIGHT: 80,
            CONF_ABSENCE_DAYS: 20,
            CONF_FEED_MIN_CONFIDENCE: 50,
            CONF_ALERT_MIN_CONFIDENCE: 75,
            CONF_AUDIO_ENABLED: True,
            CONF_REALTIME_ENABLED: False,
            CONF_WATCHED_SPECIES: [],
            CONF_WATCHED_EXTRA: "Snowy Owl",
            SECTION_ADVANCED: {
                CONF_RECENT_WINDOW_HOURS: 6,
                CONF_SCAN_INTERVAL: 15,
                CONF_RARITY_PERIOD_MONTHS: 3,
                CONF_NEW_SPECIES_WINDOW_DAYS: 14,
            },
        },
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options[CONF_NOTABLE_RARITY_WEIGHT] == 80
    assert entry.options[CONF_AUDIO_ENABLED] is True
    assert entry.options[CONF_REALTIME_ENABLED] is False
    assert entry.options[CONF_WATCHED_EXTRA] == "Snowy Owl"
    # Advanced section is flattened to top-level options the coordinator reads.
    assert SECTION_ADVANCED not in entry.options
    assert entry.options[CONF_SCAN_INTERVAL] == 15
    assert entry.options[CONF_RECENT_WINDOW_HOURS] == 6
    assert entry.options[CONF_RARITY_PERIOD_MONTHS] == 3
    assert entry.options[CONF_NEW_SPECIES_WINDOW_DAYS] == 14
    # NumberSelector hands back floats; every numeric option is stored as an
    # int, because rarity_period_months feeds a GraphQL Int (which rejects 3.0).
    for key in (
        CONF_NOTABLE_RARITY_WEIGHT,
        CONF_ABSENCE_DAYS,
        CONF_FEED_MIN_CONFIDENCE,
        CONF_ALERT_MIN_CONFIDENCE,
        CONF_RECENT_WINDOW_HOURS,
        CONF_SCAN_INTERVAL,
        CONF_RARITY_PERIOD_MONTHS,
        CONF_NEW_SPECIES_WINDOW_DAYS,
    ):
        assert type(entry.options[key]) is int, key


async def test_options_flow_prefills_saved_values(hass: HomeAssistant) -> None:
    entry = _entry(hass, **{CONF_NOTABLE_RARITY_WEIGHT: 55})
    result = await hass.config_entries.options.async_init(entry.entry_id)
    weight_default = next(
        m.default()
        for m in result["data_schema"].schema
        if getattr(m, "schema", None) == CONF_NOTABLE_RARITY_WEIGHT
    )
    assert weight_default == 55


def _option_default(result, key):
    return next(
        m.default() for m in result["data_schema"].schema if getattr(m, "schema", None) == key
    )


async def test_options_flow_live_detections_default_off(hass: HomeAssistant) -> None:
    entry = _entry(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert _option_default(result, CONF_REALTIME_ENABLED) is False


async def test_options_flow_prefills_live_detections_on(hass: HomeAssistant) -> None:
    entry = _entry(hass, **{CONF_REALTIME_ENABLED: True})
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert _option_default(result, CONF_REALTIME_ENABLED) is True


async def test_options_form_fields_are_all_described(hass: HomeAssistant) -> None:
    """Every field in the options form has a label and a description, and the
    English translation file matches strings.json."""
    base = Path(__file__).parent.parent / "custom_components" / "birdweather"
    strings = json.loads((base / "strings.json").read_text(encoding="utf-8"))
    english = json.loads((base / "translations" / "en.json").read_text(encoding="utf-8"))
    assert strings == english

    entry = _entry(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    step = strings["options"]["step"]["init"]
    for marker in result["data_schema"].schema:
        key = getattr(marker, "schema", None)
        if key == SECTION_ADVANCED:
            continue
        assert key in step["data"], key
        assert key in step["data_description"], key
