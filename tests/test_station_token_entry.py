"""A config entry with a station token: client choice, polling, auth failures,
diagnostics redaction and translation parity."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant import config_entries
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import entity_registry as er

from custom_components.birdweather.client import (
    BirdWeatherAuthError,
    BirdWeatherClient,
    BirdWeatherError,
)
from custom_components.birdweather.config_flow import CONF_REMOVE_STATION_TOKEN
from custom_components.birdweather.const import (
    CONF_BAT_SUPPORT,
    CONF_STATION_ID,
    CONF_STATION_NAME,
    CONF_STATION_TOKEN,
    DOMAIN,
)
from custom_components.birdweather.coordinator import BirdWeatherCoordinator
from custom_components.birdweather.diagnostics import async_get_config_entry_diagnostics
from custom_components.birdweather.rest_client import BirdWeatherRestClient

from .coordinator_helpers import make_client, make_coordinator
from .ha_compat import MockConfigEntry

STATION_ID = "12345"
TOKEN = "example-station-token"
_COORD_REST = "custom_components.birdweather.coordinator.BirdWeatherRestClient"
_COORD_GRAPHQL = "custom_components.birdweather.coordinator.BirdWeatherClient"
_COMPONENT = Path(__file__).parents[1] / "custom_components" / "birdweather"
# A fixed clock, 18:00 UTC (midday across the Americas, clear of both UTC and
# local midnight): the coordinator reads the clock, so a run that straddled
# midnight used to count a day off from these fixtures.
_NOW = datetime(2026, 6, 15, 18, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _frozen_clock(freezer) -> None:
    freezer.move_to(_NOW)

_DETECTIONS = {
    "detections": [
        {
            "cn": "American Robin", "sn": "Turdus migratorius", "spCode": "",
            "dt": (_NOW - timedelta(minutes=20)).strftime("%Y-%m-%dT%H:%M:%S+00:00"),
            "image": "i.jpg", "audio": "https://media.example/sound/1",
            "confidence": 0.9,
        }
    ]
}
_BASELINE = [{"bird": "American Robin", "count": 500}]


async def _setup(hass: HomeAssistant, client, **data) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=STATION_ID,
        title="Station 12345",
        data={
            CONF_STATION_ID: STATION_ID,
            CONF_STATION_NAME: "Station 12345",
            CONF_BAT_SUPPORT: False,
            **data,
        },
        options={},
    )
    entry.add_to_hass(hass)
    with (
        patch("custom_components.birdweather.async_setup", return_value=True),
        patch(_COORD_REST, return_value=client) as rest_cls,
        patch(_COORD_GRAPHQL, return_value=client) as graphql_cls,
    ):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    entry.rest_cls = rest_cls
    entry.graphql_cls = graphql_cls
    return entry


# ---- which client ---------------------------------------------------------- #


async def test_token_entry_polls_through_the_rest_client(hass: HomeAssistant) -> None:
    client = make_client(
        baseline=_BASELINE,
        detections=_DETECTIONS,
        overview={"today_total": 9, "lifetime_species": 4},
        sensors={"environment": None, "light": None, "system": None},
    )
    # GraphQL can't see the station, so the stored token is how it's read.
    client.get_station = AsyncMock(return_value=None)
    entry = await _setup(hass, client, **{CONF_STATION_TOKEN: TOKEN})

    assert entry.state is ConfigEntryState.LOADED
    entry.rest_cls.assert_called_once()
    assert entry.rest_cls.call_args.args[1] == TOKEN
    entry.graphql_cls.assert_called()
    assert entry.runtime_data._client is client

    registry = er.async_get(hass)
    entities = er.async_entries_for_config_entry(registry, entry.entry_id)
    state = {
        e.unique_id: hass.states.get(e.entity_id).state for e in entities
    }
    assert state[f"{STATION_ID}_daily_count"] == "9"
    assert state[f"{STATION_ID}_last_detection"] == "American Robin"
    # No hardware suites over REST, so no PUC sensors.
    assert f"{STATION_ID}_temperature" not in state


async def test_public_entry_still_uses_the_graphql_client(hass: HomeAssistant) -> None:
    client = make_client(baseline=_BASELINE, detections=_DETECTIONS)
    entry = await _setup(hass, client)
    assert entry.state is ConfigEntryState.LOADED
    entry.graphql_cls.assert_called_once()
    entry.rest_cls.assert_not_called()


async def _coordinator(hass: HomeAssistant, **data) -> BirdWeatherCoordinator:
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=str(data.get(CONF_STATION_ID, STATION_ID)),
        data={CONF_STATION_ID: STATION_ID, CONF_BAT_SUPPORT: False, **data},
    )
    entry.add_to_hass(hass)
    coord = BirdWeatherCoordinator(hass, entry)
    coord._load_stores = AsyncMock()  # type: ignore[method-assign]
    return coord


async def test_public_station_with_a_token_uses_graphql(hass: HomeAssistant) -> None:
    graphql = make_client(baseline=_BASELINE, detections=_DETECTIONS)
    graphql.get_station = AsyncMock(return_value={"id": STATION_ID, "name": "Yard"})
    rest = make_client(baseline=_BASELINE, detections=_DETECTIONS)
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=STATION_ID,
        title="Yard",
        data={
            CONF_STATION_ID: STATION_ID,
            CONF_STATION_NAME: "Yard",
            CONF_BAT_SUPPORT: False,
            CONF_STATION_TOKEN: TOKEN,
        },
    )
    entry.add_to_hass(hass)
    with (
        patch("custom_components.birdweather.async_setup", return_value=True),
        patch(_COORD_GRAPHQL, return_value=graphql),
        patch(_COORD_REST, return_value=rest) as rest_cls,
    ):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert entry.runtime_data._client is graphql
    rest_cls.assert_not_called()


async def test_invisible_station_with_a_token_uses_rest(hass: HomeAssistant) -> None:
    coord = await _coordinator(hass, **{CONF_STATION_TOKEN: TOKEN})
    coord._client.get_station = AsyncMock(return_value=None)
    await coord._async_select_client()
    assert isinstance(coord._client, BirdWeatherRestClient)
    assert coord._client._token == TOKEN


async def test_visibility_check_error_uses_the_stored_token(hass: HomeAssistant) -> None:
    coord = await _coordinator(hass, **{CONF_STATION_TOKEN: TOKEN})
    graphql = coord._client
    graphql.get_station = AsyncMock(side_effect=BirdWeatherError("down"))
    await coord._async_select_client()
    assert isinstance(coord._client, BirdWeatherRestClient)
    # The choice stays open: each poll asks GraphQL again.
    assert coord._graphql_pending is graphql


async def test_failed_check_is_retried_each_poll_until_graphql_answers(
    hass: HomeAssistant,
) -> None:
    graphql = make_client(
        baseline=_BASELINE, detections=_DETECTIONS, timezone="America/Chicago"
    )
    # Down at setup and on the first poll, then the station is back.
    graphql.get_station = AsyncMock(
        side_effect=[BirdWeatherError("down"), BirdWeatherError("down"), {"id": STATION_ID}]
    )
    rest = make_client(baseline=_BASELINE, detections=_DETECTIONS)
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=STATION_ID,
        title="Yard",
        data={
            CONF_STATION_ID: STATION_ID,
            CONF_STATION_NAME: "Yard",
            CONF_BAT_SUPPORT: False,
            CONF_STATION_TOKEN: TOKEN,
        },
    )
    entry.add_to_hass(hass)
    with (
        patch("custom_components.birdweather.async_setup", return_value=True),
        patch(_COORD_GRAPHQL, return_value=graphql),
        patch(_COORD_REST, return_value=rest),
    ):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    coord = entry.runtime_data
    assert entry.state is ConfigEntryState.LOADED
    assert coord._client is rest
    assert graphql.get_station.await_count == 2
    graphql.get_time_of_day.assert_not_awaited()

    await coord.async_refresh()
    assert coord.last_update_success
    assert coord._client is graphql
    assert coord._graphql_pending is None
    # REST's empty answers counted as today's check; GraphQL is asked now.
    graphql.get_station_timezone.assert_awaited()
    graphql.get_time_of_day.assert_awaited()
    assert coord.station_timezone == "America/Chicago"

    await coord.async_refresh()
    assert graphql.get_station.await_count == 3


async def test_recheck_that_finds_no_station_settles_on_rest(hass: HomeAssistant) -> None:
    coord = await _coordinator(hass, **{CONF_STATION_TOKEN: TOKEN})
    graphql = coord._client
    graphql.get_station = AsyncMock(side_effect=[BirdWeatherError("down"), None])
    await coord._async_select_client()
    rest = coord._client

    await coord._async_recheck_client()
    await coord._async_recheck_client()
    assert coord._client is rest
    assert coord._graphql_pending is None
    assert graphql.get_station.await_count == 2


async def test_recheck_that_fails_again_keeps_the_choice_open(hass: HomeAssistant) -> None:
    coord = await _coordinator(hass, **{CONF_STATION_TOKEN: TOKEN})
    graphql = coord._client
    graphql.get_station = AsyncMock(side_effect=BirdWeatherError("down"))
    await coord._async_select_client()
    rest = coord._client

    await coord._async_recheck_client()
    assert coord._client is rest
    assert coord._graphql_pending is graphql


async def test_reload_switches_to_rest_when_the_station_becomes_invisible(
    hass: HomeAssistant,
) -> None:
    graphql = make_client(baseline=_BASELINE, detections=_DETECTIONS)
    graphql.get_station = AsyncMock(return_value={"id": STATION_ID, "name": "Yard"})
    rest = make_client(
        baseline=_BASELINE,
        detections=_DETECTIONS,
        overview={"today_total": 9, "lifetime_species": 4},
    )
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=STATION_ID,
        title="Yard",
        data={
            CONF_STATION_ID: STATION_ID,
            CONF_STATION_NAME: "Yard",
            CONF_BAT_SUPPORT: False,
            CONF_STATION_TOKEN: TOKEN,
        },
    )
    entry.add_to_hass(hass)
    with (
        patch("custom_components.birdweather.async_setup", return_value=True),
        patch(_COORD_GRAPHQL, return_value=graphql),
        patch(_COORD_REST, return_value=rest) as rest_cls,
    ):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert entry.runtime_data._client is graphql
        rest_cls.assert_not_called()

        graphql.get_station = AsyncMock(return_value=None)
        await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert entry.runtime_data._client is rest
    assert entry.data[CONF_STATION_TOKEN] == TOKEN
    rest_cls.assert_called_once()
    assert rest_cls.call_args.args[1] == TOKEN
    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert flows == []


async def test_coordinator_without_a_token_stays_on_graphql(hass: HomeAssistant) -> None:
    coord = await _coordinator(hass)
    await coord._async_select_client()
    assert type(coord._client) is BirdWeatherClient


# ---- a rejected token starts re-authentication ----------------------------- #


@pytest.mark.parametrize("failing", ["get_baseline_count", "get_raw_detections"])
async def test_rejected_token_at_setup_starts_reauth(hass: HomeAssistant, failing) -> None:
    client = make_client(baseline=_BASELINE, detections=_DETECTIONS)
    getattr(client, failing).side_effect = BirdWeatherAuthError("rejected")
    entry = await _setup(hass, client, **{CONF_STATION_TOKEN: TOKEN})

    assert entry.state is ConfigEntryState.SETUP_ERROR
    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert [f["context"]["source"] for f in flows] == [config_entries.SOURCE_REAUTH]


@pytest.mark.usefixtures("exception_translations")
@pytest.mark.parametrize("failing", ["get_baseline_count", "get_raw_detections"])
async def test_poll_raises_auth_failed_with_a_translated_message(hass: HomeAssistant, failing) -> None:
    client = make_client(baseline=_BASELINE, detections=_DETECTIONS)
    getattr(client, failing).side_effect = BirdWeatherAuthError("rejected")
    coord = make_coordinator(hass, client=client)
    with pytest.raises(ConfigEntryAuthFailed) as exc:
        await coord._async_update_data()
    assert exc.value.translation_key == "invalid_token"
    assert TOKEN not in str(exc.value)


@pytest.mark.usefixtures("exception_translations")
async def test_other_errors_are_still_plain_update_failures(hass: HomeAssistant) -> None:
    from homeassistant.helpers.update_coordinator import UpdateFailed

    client = make_client(baseline=_BASELINE)
    client.get_raw_detections.side_effect = BirdWeatherError("HTTP 500")
    with pytest.raises(UpdateFailed):
        await make_coordinator(hass, client=client)._async_update_data()


# ---- diagnostics ----------------------------------------------------------- #


async def test_diagnostics_redacts_the_station_token(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=STATION_ID,
        title="Backyard",
        data={
            CONF_STATION_ID: STATION_ID,
            CONF_STATION_NAME: "Backyard",
            CONF_STATION_TOKEN: TOKEN,
        },
    )
    entry.add_to_hass(hass)
    entry.runtime_data = SimpleNamespace(
        last_update_success=True,
        update_interval=timedelta(minutes=10),
        baseline_species_count=1,
        baseline_fetched_date=None,
        lifetime_species_count=1,
        station_timezone=None,
        realtime_enabled=False,
        realtime_connected=False,
        data={},
    )
    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert diag["entry"]["data"][CONF_STATION_TOKEN] == "**REDACTED**"
    assert TOKEN not in json.dumps(diag, default=str)


async def test_diagnostics_scrubs_the_token_from_coordinator_data(
    hass: HomeAssistant,
) -> None:
    # A token that contains the station id: the id pass mustn't split it first.
    token = f"tok{STATION_ID}en/x"
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=STATION_ID,
        data={CONF_STATION_ID: STATION_ID, CONF_STATION_TOKEN: token},
    )
    entry.add_to_hass(hass)
    entry.runtime_data = SimpleNamespace(
        last_update_success=True,
        update_interval=timedelta(minutes=10),
        baseline_species_count=1,
        baseline_fetched_date=None,
        lifetime_species_count=1,
        station_timezone=None,
        realtime_enabled=False,
        realtime_connected=False,
        data={
            "audio": f"https://media.example/private/{token}/clip.flac",
            "nested": [{"note": f"quoted tok{STATION_ID}en%2Fx here"}],
            "count": 3,
        },
    )
    diag = await async_get_config_entry_diagnostics(hass, entry)
    dumped = json.dumps(diag, default=str)
    assert token not in dumped
    assert f"tok{STATION_ID}en%2Fx" not in dumped
    assert diag["data"]["audio"] == "https://media.example/private/**REDACTED**/clip.flac"
    assert diag["data"]["nested"][0]["note"] == "quoted **REDACTED** here"
    assert diag["data"]["count"] == 3


# ---- translations ---------------------------------------------------------- #


def test_strings_and_english_translation_match() -> None:
    strings = json.loads((_COMPONENT / "strings.json").read_text())
    english = json.loads((_COMPONENT / "translations" / "en.json").read_text())
    assert strings == english


def test_every_flow_error_step_and_exception_is_translated() -> None:
    strings = json.loads((_COMPONENT / "strings.json").read_text())
    config = strings["config"]
    for error in (
        "invalid_auth",
        "station_id_required",
        "station_mismatch",
        "cannot_connect",
        "token_required_private_station",
    ):
        assert config["error"][error]
    assert config["abort"]["reauth_successful"]
    assert strings["exceptions"]["invalid_token"]["message"]
    user = config["step"]["user"]
    for step, field in (
        (user, CONF_STATION_TOKEN),
        (config["step"]["reconfigure"], CONF_STATION_TOKEN),
        (config["step"]["reconfigure"], CONF_REMOVE_STATION_TOKEN),
        (config["step"]["reauth_confirm"], CONF_STATION_TOKEN),
    ):
        assert step["data"][field]
    for step in ("user", "reconfigure"):
        assert config["step"][step]["data_description"][CONF_STATION_TOKEN]
    assert "{station}" in config["step"]["reauth_confirm"]["description"]
