"""End-to-end entry setup: a mocked poll wires up the real entities.

Setting the entry up runs async_setup_entry -> the coordinator's first refresh
(against a stubbed client) -> both platforms, so this exercises every sensor's
native_value / attributes and the binary sensor in one pass.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from homeassistant import const as ha_const
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

import custom_components.birdweather as integration
from custom_components.birdweather import sensor as sensor_platform
from custom_components.birdweather.client import BirdWeatherError
from custom_components.birdweather.const import (
    CONF_BAT_SUPPORT,
    CONF_FEED_MIN_CONFIDENCE,
    CONF_STATION_ID,
    CONF_STATION_NAME,
    DOMAIN,
)
from custom_components.birdweather.coordinator import (
    BirdWeatherCoordinator,
    async_get_entry_device,
)

from .coordinator_helpers import make_client
from .ha_compat import MockConfigEntry

STATION_ID = "12345"
# A fixed clock, 18:00 UTC (midday across the Americas, clear of both UTC and
# local midnight): the coordinator reads the clock, so a run that straddled
# midnight used to count a day off from these fixtures.
_NOW = datetime(2026, 6, 15, 18, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _frozen_clock(freezer) -> None:
    freezer.move_to(_NOW)


def _iso(minutes_ago: int) -> str:
    return (_NOW - timedelta(minutes=minutes_ago)).strftime("%Y-%m-%dT%H:%M:%S+00:00")


def _raw(cn, sp, minutes_ago):
    return {
        "cn": cn, "sn": f"{cn} sci", "spCode": sp, "dt": _iso(minutes_ago),
        "image": "i.jpg", "audio": None, "confidence": 0.9,
    }


_BASELINE = [
    {"bird": "American Robin", "count": 500},
    {"bird": "Northern Cardinal", "count": 200},
    {"bird": "Barred Owl", "count": 5},
]
_DETECTIONS = {"detections": [
    _raw("American Robin", "amerob", 30),
    _raw("Northern Cardinal", "norcar", 45),
    _raw("Barred Owl", "brdowl", 300),
]}
_OVERVIEW = {
    "today_total": 142,
    "typical_daily": 88,
    "new_species_window": 4,
    # earliestDetectionAt is a full tz-aware ISO timestamp (see client.get_overview).
    "history_earliest": "2024-01-01T08:30:00-05:00",
    "lifetime_species": 57,
    "today_top": [{"species": "American Robin", "sp_code": "amerob", "count": 120}],
}
_PUC_SENSORS = {
    "environment": {"temperature": 21.5, "humidity": 55, "barometricPressure": 1013.2,
                    "soundPressureLevel": 47, "voc": 0.5, "aqi": 12},
    "light": {"clear": 1600},
    "system": {"batteryVoltage": 5.1, "powerSource": "USB-C", "wifiRssi": -55,
               "sdAvailable": "30000000000", "sdCapacity": "31000000000"},
}


async def _setup_entry(
    hass: HomeAssistant,
    *,
    sensors=None,
    has_bats=False,
    options=None,
    overview=None,
    detections=None,
    model=None,
    **data,
) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=STATION_ID,
        data={CONF_STATION_ID: STATION_ID, CONF_STATION_NAME: "Backyard", **data},
        options=options or {},
    )
    entry.add_to_hass(hass)
    client = make_client(
        baseline=_BASELINE,
        detections=detections if detections is not None else _DETECTIONS,
        overview=overview if overview is not None else _OVERVIEW,
        time_of_day={"by_species": {}, "station": ([0] * 7 + [99] + [0] * 16)},
        sensors=sensors if sensors is not None else {},
        has_bats=has_bats,
        model=model,
    )
    with (
        # The component-level async_setup only registers card JS + static paths
        # (needs the frontend wheel); not what we're exercising here.
        patch("custom_components.birdweather.async_setup", return_value=True),
        patch(
            "custom_components.birdweather.coordinator.BirdWeatherClient",
            return_value=client,
        ),
    ):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    return entry


async def test_entry_setup_creates_entities_with_states(hass: HomeAssistant) -> None:
    entry = await _setup_entry(hass)

    assert entry.state is ConfigEntryState.LOADED
    assert isinstance(entry.runtime_data, BirdWeatherCoordinator)

    registry = er.async_get(hass)
    entities = er.async_entries_for_config_entry(registry, entry.entry_id)
    # 15 sensors + 1 binary sensor; no hardware suites in this poll.
    assert sum(e.domain == "sensor" for e in entities) == 15
    assert sum(e.domain == "binary_sensor" for e in entities) == 1

    def _state(suffix: str) -> str:
        uid = f"{STATION_ID}_{suffix}"
        ent = next(e for e in entities if e.unique_id == uid)
        return hass.states.get(ent.entity_id).state

    assert _state("recent_detections") == "2"   # Robin + Cardinal in the last hour
    assert _state("last_detection") == "American Robin"
    assert _state("daily_count") == "142"        # today_total from the overview
    assert _state("lifetime_species") == "57"
    assert _state("peak_activity_hour") == "07:00"  # hour 7 rendered as a time
    # The timestamp sensor parses the tz-aware ISO into a normalised UTC instant.
    assert _state("history_start") == "2024-01-01T13:30:00+00:00"
    # 24h list is non-empty → extended-silence problem sensor is off.
    assert _state("extended_silence") == "off"

    # Both platforms share one device with a configuration_url back to the
    # station page. No serial_number — a station ID isn't a serial number, and
    # HA would label it "Serial number" on the device page.
    device = async_get_entry_device(hass, (DOMAIN, STATION_ID), entry.entry_id)
    assert device is not None
    assert device.serial_number is None
    assert device.configuration_url == f"https://app.birdweather.com/stations/{STATION_ID}"


async def test_device_model_comes_from_the_station_type(hass: HomeAssistant) -> None:
    entry = await _setup_entry(hass, model="PUC (bat edition)")
    device = async_get_entry_device(hass, (DOMAIN, STATION_ID), entry.entry_id)
    assert device.model == "PUC (bat edition)"


async def test_device_model_is_generic_without_a_station_type(hass: HomeAssistant) -> None:
    entry = await _setup_entry(hass)
    device = async_get_entry_device(hass, (DOMAIN, STATION_ID), entry.entry_id)
    assert device.model == "BirdWeather Station"


async def test_device_model_updates_when_the_type_arrives_later(hass: HomeAssistant) -> None:
    """A lookup that fails at setup leaves the generic model; the next poll that
    gets an answer updates the device already registered."""
    entry = await _setup_entry(hass)
    coordinator = entry.runtime_data
    client = coordinator._client
    client.get_station_model.side_effect = BirdWeatherError("unavailable")
    coordinator.station_model = None
    coordinator._station_model_checked_date = None
    await coordinator.async_refresh()
    device = async_get_entry_device(hass, (DOMAIN, STATION_ID), entry.entry_id)
    assert device.model == "BirdWeather Station"

    client.get_station_model.side_effect = None
    client.get_station_model.return_value = "PUC (standard edition)"
    await coordinator.async_refresh()
    device = async_get_entry_device(hass, (DOMAIN, STATION_ID), entry.entry_id)
    assert device.model == "PUC (standard edition)"
    assert client.get_station_model.await_count == 3

    # Known now, so it isn't asked again.
    await coordinator.async_refresh()
    assert client.get_station_model.await_count == 3


async def test_setup_clears_legacy_serial_number(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """A serial_number stamped by an older version is cleared on setup (HA keeps
    device fields the integration stops supplying, so dropping it from DeviceInfo
    isn't enough on its own)."""
    entry = MockConfigEntry(
        domain=DOMAIN, unique_id=STATION_ID,
        data={CONF_STATION_ID: STATION_ID, CONF_STATION_NAME: "Backyard"}, options={},
    )
    entry.add_to_hass(hass)
    dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, STATION_ID)},
        serial_number="2724",
    )
    client = make_client(
        baseline=_BASELINE, detections=_DETECTIONS, overview=_OVERVIEW,
        time_of_day={"by_species": {}, "station": [0] * 24}, sensors={},
    )
    with (
        patch("custom_components.birdweather.async_setup", return_value=True),
        patch(
            "custom_components.birdweather.coordinator.BirdWeatherClient",
            return_value=client,
        ),
    ):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    device = async_get_entry_device(hass, (DOMAIN, STATION_ID), entry.entry_id)
    assert device.serial_number is None
    # Calling the deprecated device_registry.async_get_device logs a warning (2026.9+).
    assert "device_registry.async_get_device" not in caplog.text


async def test_entry_setup_creates_puc_hardware_entities(hass: HomeAssistant) -> None:
    entry = await _setup_entry(hass, sensors=_PUC_SENSORS)
    registry = er.async_get(hass)
    entities = er.async_entries_for_config_entry(registry, entry.entry_id)

    uids = {e.unique_id for e in entities}
    # environment(6) + light(1) + system(4) hardware sensors are added.
    assert f"{STATION_ID}_temperature" in uids
    assert f"{STATION_ID}_light_level" in uids
    assert f"{STATION_ID}_battery_voltage" in uids
    assert sum(e.domain == "sensor" for e in entities) == 15 + 11

    temp = next(e for e in entities if e.unique_id == f"{STATION_ID}_temperature")
    assert hass.states.get(temp.entity_id).state == "21.5"

    voc = next(e for e in entities if e.unique_id == f"{STATION_ID}_voc")
    assert hass.states.get(voc.entity_id).attributes["unit_of_measurement"] == "ppm"

    # The device-health diagnostics are registered but disabled by default.
    disabled = {
        e.unique_id.removeprefix(f"{STATION_ID}_")
        for e in entities
        if e.disabled_by is er.RegistryEntryDisabler.INTEGRATION
    }
    assert disabled == {"battery_voltage", "power_source", "wifi_rssi", "sd_free"}


async def test_hardware_entities_appear_when_a_suite_first_reports(
    hass: HomeAssistant,
) -> None:
    # The first sensor fetch reports nothing (a blip, or an entry that started
    # on REST); a later poll reports the PUC suites.
    entry = await _setup_entry(hass, sensors={})
    registry = er.async_get(hass)

    def _uids() -> list[str]:
        return [
            e.unique_id for e in er.async_entries_for_config_entry(registry, entry.entry_id)
        ]

    assert f"{STATION_ID}_temperature" not in _uids()

    coordinator = entry.runtime_data
    coordinator._client.get_sensors.return_value = _PUC_SENSORS
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    temp = registry.async_get_entity_id("sensor", DOMAIN, f"{STATION_ID}_temperature")
    assert temp is not None
    assert hass.states.get(temp).state == "21.5"

    # Later polls don't add them again.
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    uids = _uids()
    assert len(uids) == len(set(uids))
    assert sum(uid.startswith(f"{STATION_ID}_") for uid in uids) == 15 + 11 + 1


@pytest.mark.parametrize(
    ("detections", "expected"),
    [(_DETECTIONS, "off"), ({"detections": []}, "on")],
)
async def test_extended_silence_ignores_the_feed_confidence_filter(
    hass: HomeAssistant, detections, expected
) -> None:
    # Every detection is 0.9, below the 95% feed filter: the lists are empty,
    # but the station did report.
    entry = await _setup_entry(
        hass, options={CONF_FEED_MIN_CONFIDENCE: 95}, detections=detections
    )
    coordinator = entry.runtime_data
    assert coordinator.data["detections_24h"] == []
    entity_id = er.async_get(hass).async_get_entity_id(
        "binary_sensor", DOMAIN, f"{STATION_ID}_extended_silence"
    )
    assert hass.states.get(entity_id).state == expected


async def test_history_start_reads_a_naive_timestamp_as_utc(hass: HomeAssistant) -> None:
    entry = await _setup_entry(
        hass, overview={**_OVERVIEW, "history_earliest": "2024-01-01T08:30:00"}
    )
    assert entry.state is ConfigEntryState.LOADED
    entity_id = er.async_get(hass).async_get_entity_id(
        "sensor", DOMAIN, f"{STATION_ID}_history_start"
    )
    assert hass.states.get(entity_id).state == "2024-01-01T08:30:00+00:00"


def test_sensor_module_avoids_deprecated_ppm_constant() -> None:
    """Where UnitOfRatio exists, the sensor platform takes ppm from it and never
    reaches CONCENTRATION_PARTS_PER_MILLION (Home Assistant logs a deprecation,
    and the constant is removed in 2027.8)."""
    unit_of_ratio = getattr(ha_const, "UnitOfRatio", None)
    if unit_of_ratio is not None:
        assert sensor_platform._PPM is unit_of_ratio.PARTS_PER_MILLION
    assert sensor_platform._PPM == "ppm"


async def test_unload_entry(hass: HomeAssistant) -> None:
    entry = await _setup_entry(hass)
    assert entry.state is ConfigEntryState.LOADED

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.NOT_LOADED


async def test_remove_entry_cleans_storage(hass: HomeAssistant, hass_storage) -> None:
    # The HA test package mocks Store I/O in-memory via hass_storage, so assert on that.
    entry = await _setup_entry(hass)
    prefix = f"{DOMAIN}.{STATION_ID}."
    assert [k for k in hass_storage if k.startswith(prefix)]  # stores persisted

    with patch("custom_components.birdweather.async_clear_history_statistics") as clear:
        await hass.config_entries.async_remove(entry.entry_id)
        await hass.async_block_till_done()

    # async_remove_entry deleted this station's per-station .storage files,
    # and its long-term statistics.
    assert not [k for k in hass_storage if k.startswith(prefix)]
    clear.assert_called_once_with(hass, STATION_ID)


_BAT_UNIQUE_IDS = {
    f"{STATION_ID}_{suffix}"
    for suffix in ("last_bird_detection", "last_bat_detection", "bat_count_today", "bats_today")
}


async def test_bat_sensors_follow_bat_support(hass: HomeAssistant) -> None:
    """Bat support adds four sensors; turning it off removes them again."""
    entry = await _setup_entry(hass, **{CONF_BAT_SUPPORT: True})
    registry = er.async_get(hass)

    def _unique_ids() -> set[str]:
        return {
            e.unique_id for e in er.async_entries_for_config_entry(registry, entry.entry_id)
        }

    assert _BAT_UNIQUE_IDS <= _unique_ids()

    # What reconfigure does: update the entry's data and reload it.
    client = make_client(baseline=_BASELINE, detections=_DETECTIONS, overview=_OVERVIEW)
    hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_BAT_SUPPORT: False})
    with (
        patch("custom_components.birdweather.async_setup", return_value=True),
        patch("custom_components.birdweather.coordinator.BirdWeatherClient", return_value=client),
    ):
        await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert not _BAT_UNIQUE_IDS & _unique_ids()


async def test_reconfigure_reloads_once(hass: HomeAssistant) -> None:
    """Reconfiguring a loaded entry reloads it exactly once (via the update
    listener), and the new bat support setting takes effect."""
    entry = await _setup_entry(hass, **{CONF_BAT_SUPPORT: False})
    result = await entry.start_reconfigure_flow(hass)

    client = make_client(baseline=_BASELINE, detections=_DETECTIONS, overview=_OVERVIEW)
    with (
        patch("custom_components.birdweather.async_setup", return_value=True),
        patch("custom_components.birdweather.coordinator.BirdWeatherClient", return_value=client),
        patch.object(
            integration, "async_setup_entry", wraps=integration.async_setup_entry
        ) as setup_spy,
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_BAT_SUPPORT: True}
        )
        await hass.async_block_till_done()

    assert result["reason"] == "reconfigure_successful"
    assert setup_spy.call_count == 1
    assert entry.state is ConfigEntryState.LOADED
    assert entry.data[CONF_BAT_SUPPORT] is True
    registry = er.async_get(hass)
    unique_ids = {
        e.unique_id for e in er.async_entries_for_config_entry(registry, entry.entry_id)
    }
    assert _BAT_UNIQUE_IDS <= unique_ids


async def test_existing_station_hearing_bats_gets_bat_support(hass: HomeAssistant) -> None:
    """An entry from before bat support, at a station that hears bats, has bat
    support turned on at upgrade, with its sensors on the same start."""
    entry = await _setup_entry(hass, has_bats=True)

    assert entry.data[CONF_BAT_SUPPORT] is True
    registry = er.async_get(hass)
    uids = {e.unique_id for e in er.async_entries_for_config_entry(registry, entry.entry_id)}
    assert _BAT_UNIQUE_IDS <= uids
    assert entry.state is ConfigEntryState.LOADED


async def test_existing_station_without_bats_stays_off(hass: HomeAssistant) -> None:
    entry = await _setup_entry(hass, has_bats=False)
    assert entry.data[CONF_BAT_SUPPORT] is False


async def test_bat_support_choice_is_never_overridden(hass: HomeAssistant) -> None:
    """Someone who turned bat support off keeps it off, even at a bat station."""
    entry = await _setup_entry(hass, has_bats=True, **{CONF_BAT_SUPPORT: False})
    assert entry.data[CONF_BAT_SUPPORT] is False
    assert entry.runtime_data._client.station_has_bats.await_count == 0
