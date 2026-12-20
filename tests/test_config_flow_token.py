"""Config, reconfigure and reauth flows for a station token (private stations)."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from homeassistant import config_entries
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType

from custom_components.birdweather.client import BirdWeatherAuthError, BirdWeatherError
from custom_components.birdweather.config_flow import CONF_REMOVE_STATION_TOKEN
from custom_components.birdweather.const import (
    CONF_BAT_SUPPORT,
    CONF_STATION_ID,
    CONF_STATION_NAME,
    CONF_STATION_TOKEN,
    DOMAIN,
)

from .ha_compat import MockConfigEntry

STATION_ID = "12345"
TOKEN = "example-station-token"
NEW_TOKEN = "another-example-token"
_CLIENT = "custom_components.birdweather.config_flow.BirdWeatherClient"
_REST = "custom_components.birdweather.config_flow.BirdWeatherRestClient"
_PATCH_SETUP_ENTRY = "custom_components.birdweather.async_setup_entry"

pytestmark = pytest.mark.usefixtures("skip_component_setup")


def _public_client(station=None) -> AsyncMock:
    """The GraphQL client: no nearby stations; a private station isn't visible."""
    client = AsyncMock()
    client.nearby_stations = AsyncMock(return_value=[])
    client.search_stations = AsyncMock(return_value=[])
    client.get_station = AsyncMock(return_value=station)
    return client


def _rest_client(
    *, station_id=STATION_ID, bats=False, stats_exc=None, id_exc=None, bats_exc=None
) -> AsyncMock:
    client = AsyncMock()
    client.get_stats = AsyncMock(
        return_value={"detections": 3, "species": 2}, side_effect=stats_exc
    )
    client.get_station_id = AsyncMock(return_value=station_id, side_effect=id_exc)
    client.station_has_bats = AsyncMock(return_value=bats, side_effect=bats_exc)
    return client


async def _start(hass: HomeAssistant, public=None, rest=None, user_input=None):
    with patch(_CLIENT, return_value=public or _public_client()), patch(
        _REST, return_value=rest or _rest_client()
    ) as rest_cls:
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        if user_input is not None:
            result = await hass.config_entries.flow.async_configure(
                result["flow_id"], user_input
            )
    return result, rest_cls


def _bat_default(result) -> bool:
    key = next(k for k in result["data_schema"].schema if str(k) == CONF_BAT_SUPPORT)
    return key.default()


def _fields(result) -> list[str]:
    return [str(k) for k in result["data_schema"].schema]


async def _finish_bats(hass, result, bats=False):
    with patch(_PATCH_SETUP_ENTRY, return_value=True):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_BAT_SUPPORT: bats}
        )
        await hass.async_block_till_done()
    return result


# ---- setup ----------------------------------------------------------------- #


async def test_user_form_offers_an_optional_token_field(hass: HomeAssistant) -> None:
    result, _ = await _start(hass)
    assert CONF_STATION_TOKEN in _fields(result)
    selector = next(
        v for k, v in result["data_schema"].schema.items() if str(k) == CONF_STATION_TOKEN
    )
    assert selector.config["type"] == "password"
    key = next(k for k in result["data_schema"].schema if str(k) == CONF_STATION_TOKEN)
    assert key.__class__.__name__ == "Optional"


async def test_token_alone_sets_up_a_private_station(hass: HomeAssistant) -> None:
    rest = _rest_client()
    result, rest_cls = await _start(hass, rest=rest, user_input={CONF_STATION_TOKEN: TOKEN})
    assert result["step_id"] == "bats"
    assert rest_cls.call_args.args[1] == TOKEN
    rest.get_stats.assert_awaited_once_with(period="day")

    result = await _finish_bats(hass, result)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == f"Station {STATION_ID}"
    assert result["data"] == {
        CONF_STATION_ID: STATION_ID,
        CONF_STATION_NAME: f"Station {STATION_ID}",
        CONF_BAT_SUPPORT: False,
        CONF_STATION_TOKEN: TOKEN,
    }
    assert result["result"].unique_id == STATION_ID


async def test_token_strips_whitespace(hass: HomeAssistant) -> None:
    result, rest_cls = await _start(
        hass, user_input={CONF_STATION_TOKEN: f"  {TOKEN}\n"}
    )
    assert rest_cls.call_args.args[1] == TOKEN
    result = await _finish_bats(hass, result)
    assert result["data"][CONF_STATION_TOKEN] == TOKEN


async def test_token_with_public_station_uses_its_name_and_bat_edition(
    hass: HomeAssistant,
) -> None:
    public = _public_client({"id": STATION_ID, "name": "Backyard", "edition": "bat"})
    result, _ = await _start(hass, public=public, user_input={CONF_STATION_TOKEN: TOKEN})
    assert _bat_default(result) is True
    result = await _finish_bats(hass, result, bats=True)
    assert result["title"] == "Backyard"
    assert result["data"][CONF_STATION_NAME] == "Backyard"
    assert result["data"][CONF_STATION_TOKEN] == TOKEN


async def test_token_station_hearing_bats_pre_ticks_bat_support(hass: HomeAssistant) -> None:
    result, _ = await _start(
        hass, rest=_rest_client(bats=True), user_input={CONF_STATION_TOKEN: TOKEN}
    )
    assert _bat_default(result) is True


async def test_token_with_typed_station_id_when_station_has_no_detections(
    hass: HomeAssistant,
) -> None:
    rest = _rest_client(station_id=None)
    result, _ = await _start(
        hass,
        rest=rest,
        user_input={CONF_STATION_TOKEN: TOKEN, CONF_STATION_ID: f" {STATION_ID} "},
    )
    assert result["step_id"] == "bats"
    result = await _finish_bats(hass, result)
    assert result["data"][CONF_STATION_ID] == STATION_ID


async def test_token_beats_a_search_term(hass: HomeAssistant) -> None:
    result, _ = await _start(
        hass, user_input={CONF_STATION_TOKEN: TOKEN, "search": "backyard"}
    )
    assert result["step_id"] == "bats"


async def test_describing_the_station_survives_lookup_failures(hass: HomeAssistant) -> None:
    public = _public_client()
    public.get_station.side_effect = BirdWeatherError("boom")
    rest = _rest_client(bats_exc=BirdWeatherError("boom"))
    result, _ = await _start(
        hass, public=public, rest=rest, user_input={CONF_STATION_TOKEN: TOKEN}
    )
    assert result["step_id"] == "bats"
    assert _bat_default(result) is False
    result = await _finish_bats(hass, result)
    assert result["title"] == f"Station {STATION_ID}"


@pytest.mark.parametrize(
    ("rest_kwargs", "typed_id", "error"),
    [
        ({"stats_exc": BirdWeatherAuthError("no")}, None, "invalid_auth"),
        ({"id_exc": BirdWeatherAuthError("no")}, None, "invalid_auth"),
        ({"stats_exc": BirdWeatherError("boom")}, None, "cannot_connect"),
        ({"id_exc": BirdWeatherError("boom")}, None, "cannot_connect"),
        ({"station_id": None}, None, "station_id_required"),
        ({"station_id": "999"}, STATION_ID, "station_mismatch"),
    ],
)
async def test_token_errors_re_render_the_form(
    hass: HomeAssistant, rest_kwargs, typed_id, error
) -> None:
    user_input = {CONF_STATION_TOKEN: TOKEN}
    if typed_id:
        user_input[CONF_STATION_ID] = typed_id
    result, _ = await _start(hass, rest=_rest_client(**rest_kwargs), user_input=user_input)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    assert result["errors"] == {"base": error}


@pytest.mark.parametrize(
    ("user_input", "error"),
    [
        ({CONF_STATION_TOKEN: ".."}, "invalid_auth"),
        ({CONF_STATION_TOKEN: "."}, "invalid_auth"),
        ({CONF_STATION_TOKEN: "two words"}, "invalid_auth"),
        (
            {CONF_STATION_TOKEN: TOKEN, CONF_STATION_ID: "../../escape"},
            "invalid_station_id",
        ),
        (
            {
                CONF_STATION_TOKEN: TOKEN,
                CONF_STATION_ID: "https://app.birdweather.com/stations/12345",
            },
            "invalid_station_id",
        ),
    ],
)
async def test_unusable_token_or_station_id_is_refused_before_any_request(
    hass: HomeAssistant, user_input, error
) -> None:
    result, rest_cls = await _start(
        hass, rest=_rest_client(station_id=None), user_input=user_input
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": error}
    rest_cls.assert_not_called()


async def test_token_for_an_already_configured_station_aborts(hass: HomeAssistant) -> None:
    MockConfigEntry(
        domain=DOMAIN, unique_id=STATION_ID, data={CONF_STATION_ID: STATION_ID}
    ).add_to_hass(hass)
    result, _ = await _start(hass, user_input={CONF_STATION_TOKEN: TOKEN})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_public_setup_after_a_token_attempt_stores_no_token(
    hass: HomeAssistant,
) -> None:
    """A token typed on a failed attempt isn't kept by a later public setup."""
    public = _public_client({"id": STATION_ID, "name": "Backyard"})
    with patch(_CLIENT, return_value=public), patch(
        _REST, return_value=_rest_client(stats_exc=BirdWeatherAuthError("no"))
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_STATION_TOKEN: TOKEN}
        )
        assert result["errors"] == {"base": "invalid_auth"}
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_STATION_ID: STATION_ID}
        )
    result = await _finish_bats(hass, result)
    assert CONF_STATION_TOKEN not in result["data"]


# ---- reconfigure ----------------------------------------------------------- #


def _entry(hass: HomeAssistant, **data) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=STATION_ID,
        title="Backyard",
        data={
            CONF_STATION_ID: STATION_ID,
            CONF_STATION_NAME: "Backyard",
            CONF_BAT_SUPPORT: False,
            **data,
        },
    )
    entry.add_to_hass(hass)
    return entry


async def _reconfigure(hass, entry, user_input, rest=None, station="visible"):
    result = await entry.start_reconfigure_flow(hass)
    if station == "visible":
        public = _public_client(
            {"id": entry.data[CONF_STATION_ID], "name": entry.title}
        )
    elif station == "error":
        public = _public_client()
        public.get_station = AsyncMock(side_effect=BirdWeatherError("down"))
    else:
        public = _public_client(None)
    with (
        patch(_CLIENT, return_value=public),
        patch(_REST, return_value=rest or _rest_client()) as rest_cls,
        patch(_PATCH_SETUP_ENTRY, return_value=True),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], user_input
        )
        await hass.async_block_till_done()
    return result, rest_cls


async def test_reconfigure_offers_remove_only_when_a_token_is_saved(
    hass: HomeAssistant,
) -> None:
    result = await _entry(hass).start_reconfigure_flow(hass)
    assert CONF_STATION_TOKEN in _fields(result)
    assert CONF_REMOVE_STATION_TOKEN not in _fields(result)
    hass.config_entries.flow.async_abort(result["flow_id"])

    other = MockConfigEntry(
        domain=DOMAIN, unique_id="777", title="Other",
        data={CONF_STATION_ID: "777", CONF_STATION_TOKEN: TOKEN},
    )
    other.add_to_hass(hass)
    result = await other.start_reconfigure_flow(hass)
    assert CONF_REMOVE_STATION_TOKEN in _fields(result)
    # The saved token is never put back into the form.
    assert TOKEN not in str(result["data_schema"].schema)
    assert TOKEN not in str(result["description_placeholders"])


async def test_reconfigure_adds_a_token(hass: HomeAssistant) -> None:
    entry = _entry(hass)
    result, rest_cls = await _reconfigure(
        hass, entry, {CONF_BAT_SUPPORT: True, CONF_STATION_TOKEN: TOKEN}
    )
    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_STATION_TOKEN] == TOKEN
    assert entry.data[CONF_BAT_SUPPORT] is True
    assert entry.data[CONF_STATION_ID] == STATION_ID
    assert rest_cls.call_args.args[1] == TOKEN


async def test_reconfigure_replaces_a_token_even_if_remove_is_ticked(
    hass: HomeAssistant,
) -> None:
    entry = _entry(hass, **{CONF_STATION_TOKEN: TOKEN})
    result, _ = await _reconfigure(
        hass,
        entry,
        {CONF_STATION_TOKEN: NEW_TOKEN, CONF_REMOVE_STATION_TOKEN: True},
    )
    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_STATION_TOKEN] == NEW_TOKEN


async def test_reconfigure_blank_token_keeps_the_saved_one(hass: HomeAssistant) -> None:
    entry = _entry(hass, **{CONF_STATION_TOKEN: TOKEN})
    result, rest_cls = await _reconfigure(hass, entry, {CONF_BAT_SUPPORT: True})
    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_STATION_TOKEN] == TOKEN
    assert entry.data[CONF_BAT_SUPPORT] is True
    rest_cls.assert_not_called()


async def test_reconfigure_removes_the_token(hass: HomeAssistant) -> None:
    entry = _entry(hass, **{CONF_STATION_TOKEN: TOKEN})
    result, _ = await _reconfigure(hass, entry, {CONF_REMOVE_STATION_TOKEN: True})
    assert result["reason"] == "reconfigure_successful"
    assert CONF_STATION_TOKEN not in entry.data


async def test_reconfigure_refuses_to_remove_the_token_of_a_private_station(
    hass: HomeAssistant,
) -> None:
    entry = _entry(hass, **{CONF_STATION_TOKEN: TOKEN})
    result, _ = await _reconfigure(
        hass, entry, {CONF_REMOVE_STATION_TOKEN: True}, station=None
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "token_required_private_station"}
    assert entry.data[CONF_STATION_TOKEN] == TOKEN


async def test_reconfigure_remove_reports_cannot_connect_when_the_check_fails(
    hass: HomeAssistant,
) -> None:
    entry = _entry(hass, **{CONF_STATION_TOKEN: TOKEN})
    result, _ = await _reconfigure(
        hass, entry, {CONF_REMOVE_STATION_TOKEN: True}, station="error"
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "cannot_connect"}
    assert entry.data[CONF_STATION_TOKEN] == TOKEN


@pytest.mark.parametrize(
    ("rest_kwargs", "error"),
    [
        ({"stats_exc": BirdWeatherAuthError("no")}, "invalid_auth"),
        ({"stats_exc": BirdWeatherError("boom")}, "cannot_connect"),
        ({"station_id": "999"}, "station_mismatch"),
    ],
)
async def test_reconfigure_rejects_a_bad_token_and_keeps_the_entry(
    hass: HomeAssistant, rest_kwargs, error
) -> None:
    entry = _entry(hass, **{CONF_STATION_TOKEN: TOKEN})
    result, _ = await _reconfigure(
        hass, entry, {CONF_STATION_TOKEN: NEW_TOKEN}, rest=_rest_client(**rest_kwargs)
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": error}
    assert entry.data[CONF_STATION_TOKEN] == TOKEN


async def test_reconfigure_accepts_a_token_for_a_station_without_detections(
    hass: HomeAssistant,
) -> None:
    entry = _entry(hass)
    result, _ = await _reconfigure(
        hass, entry, {CONF_STATION_TOKEN: TOKEN}, rest=_rest_client(station_id=None)
    )
    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_STATION_TOKEN] == TOKEN


# ---- reauth ---------------------------------------------------------------- #


async def test_reauth_with_a_new_token_reloads_a_failed_entry(hass: HomeAssistant) -> None:
    entry = _entry(hass, **{CONF_STATION_TOKEN: TOKEN})
    entry.mock_state(hass, ConfigEntryState.SETUP_ERROR)
    result = await entry.start_reauth_flow(hass)
    assert result["step_id"] == "reauth_confirm"
    assert _fields(result) == [CONF_STATION_TOKEN]

    with patch(_REST, return_value=_rest_client()), patch.object(
        hass.config_entries, "async_schedule_reload"
    ) as schedule:
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_STATION_TOKEN: f" {NEW_TOKEN} "}
        )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert entry.data[CONF_STATION_TOKEN] == NEW_TOKEN
    schedule.assert_called_once_with(entry.entry_id)


async def test_reauth_of_a_loaded_entry_leaves_the_reload_to_its_listener(
    hass: HomeAssistant,
) -> None:
    entry = _entry(hass, **{CONF_STATION_TOKEN: TOKEN})
    entry.mock_state(hass, ConfigEntryState.LOADED)
    result = await entry.start_reauth_flow(hass)
    with patch(_REST, return_value=_rest_client()), patch.object(
        hass.config_entries, "async_schedule_reload"
    ) as schedule:
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_STATION_TOKEN: NEW_TOKEN}
        )
    assert result["reason"] == "reauth_successful"
    schedule.assert_not_called()


@pytest.mark.parametrize("token", ["   ", ".."])
async def test_reauth_refuses_a_blank_or_unusable_token(hass: HomeAssistant, token) -> None:
    entry = _entry(hass, **{CONF_STATION_TOKEN: TOKEN})
    result = await entry.start_reauth_flow(hass)
    with patch(_REST, return_value=_rest_client()) as rest_cls:
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_STATION_TOKEN: token}
        )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_auth"}
    assert entry.data[CONF_STATION_TOKEN] == TOKEN
    rest_cls.assert_not_called()


@pytest.mark.parametrize(
    ("rest_kwargs", "error"),
    [
        ({"stats_exc": BirdWeatherAuthError("no")}, "invalid_auth"),
        ({"stats_exc": BirdWeatherError("boom")}, "cannot_connect"),
        ({"station_id": "999"}, "station_mismatch"),
    ],
)
async def test_reauth_errors_keep_the_form_open(
    hass: HomeAssistant, rest_kwargs, error
) -> None:
    entry = _entry(hass, **{CONF_STATION_TOKEN: TOKEN})
    result = await entry.start_reauth_flow(hass)
    with patch(_REST, return_value=_rest_client(**rest_kwargs)):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_STATION_TOKEN: NEW_TOKEN}
        )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": error}
    assert entry.data[CONF_STATION_TOKEN] == TOKEN
