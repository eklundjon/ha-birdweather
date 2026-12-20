"""Tests for reconciling the species log with what BirdWeather still lists.

Station owners delete misidentified detections, and BirdWeather's lists then
forget the species. The log used to keep them, so such a species could never
fire new_species again and lifetime_species_count crept above the Lifetime
species sensor. The coordinator now drops birds BirdWeather no longer lists,
unless they were heard too recently to judge or the loss looks like a deleted
history.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from homeassistant.core import HomeAssistant

from custom_components.birdweather.client import BirdWeatherError

from .coordinator_helpers import make_client, make_coordinator

_NOW = datetime(2026, 12, 19, 18, 0, tzinfo=UTC)
_OLD = "2026-06-02T19:38:52-05:00"


def _coordinator(hass: HomeAssistant, log: dict[str, str], bats: tuple[str, ...] = ()):
    coord = make_coordinator(hass, client=make_client())
    coord._seen_species = dict(log)
    coord._bats = {name: {} for name in bats}
    return coord


async def test_drops_old_birds_birdweather_no_longer_lists(hass: HomeAssistant) -> None:
    log = {f"Bird {i}": _OLD for i in range(20)}
    log["Rock Wren"] = _OLD
    log["Barn Owl"] = ""  # undated: came from BirdWeather's history
    coord = _coordinator(hass, log)

    assert coord._reconcile_species_log({f"Bird {i}" for i in range(20)}, _NOW)
    assert "Rock Wren" not in coord._seen_species
    assert "Barn Owl" not in coord._seen_species
    assert len(coord._seen_species) == 20


async def test_keeps_recently_heard_birds_and_bats(hass: HomeAssistant) -> None:
    log = {f"Bird {i}": _OLD for i in range(20)}
    # First heard an hour ago: BirdWeather's lists may not have caught up.
    log["Fish Crow"] = (_NOW - timedelta(hours=1)).isoformat()
    # The lists are birds only, so a bat is never missing from them.
    log["Big Brown Bat"] = _OLD
    coord = _coordinator(hass, log, bats=("Big Brown Bat",))

    assert not coord._reconcile_species_log({f"Bird {i}" for i in range(20)}, _NOW)
    assert coord._seen_species == log


async def test_a_small_log_still_drops_a_few_species(hass: HomeAssistant) -> None:
    # 3 of 8 is over a quarter, but under the minimum that looks like a purge.
    log = {f"Bird {i}": _OLD for i in range(8)}
    coord = _coordinator(hass, log)
    assert coord._reconcile_species_log({f"Bird {i}" for i in range(5)}, _NOW)
    assert set(coord._seen_species) == {f"Bird {i}" for i in range(5)}


async def test_a_deleted_history_keeps_the_log_and_warns_once(hass: HomeAssistant, caplog) -> None:
    caplog.set_level(logging.WARNING)
    log = {f"Bird {i}": _OLD for i in range(20)}
    coord = _coordinator(hass, log)
    known = {f"Bird {i}" for i in range(10)}  # half the log gone at once

    assert not coord._reconcile_species_log(known, _NOW)
    assert not coord._reconcile_species_log(known, _NOW)
    assert coord._seen_species == log
    warnings = [r for r in caplog.records if "no longer in BirdWeather" in r.message]
    assert len(warnings) == 1
    assert "10 of the 20 species" in warnings[0].getMessage()

    # Once the two agree again, a later mismatch warns again.
    assert not coord._reconcile_species_log(set(log), _NOW)
    assert not coord._reconcile_species_log(known, _NOW)
    assert len([r for r in caplog.records if "no longer in BirdWeather" in r.message]) == 2


# ---- wired into the poll ---------------------------------------------------- #


def _poll_coordinator(hass: HomeAssistant, overview):
    client = make_client(overview=overview)
    coord = make_coordinator(hass, client=client)
    coord._history_pending = False
    coord._seen_species = {f"Bird {i}": _OLD for i in range(20)} | {"Rock Wren": _OLD}
    coord._store.async_save = AsyncMock()  # type: ignore[method-assign]
    return coord, client


async def test_poll_drops_species_the_overview_no_longer_lists(hass: HomeAssistant) -> None:
    coord, _ = _poll_coordinator(hass, {"known_species": [f"Bird {i}" for i in range(20)]})
    await coord._async_update_data()
    assert "Rock Wren" not in coord._seen_species
    coord._store.async_save.assert_awaited_with(coord._seen_species)


@pytest.mark.parametrize("overview", [{}, {"known_species": None}])
async def test_poll_without_known_species_leaves_the_log(hass: HomeAssistant, overview) -> None:
    coord, _ = _poll_coordinator(hass, overview)
    await coord._async_update_data()
    assert "Rock Wren" in coord._seen_species


async def test_failed_overview_leaves_the_log(hass: HomeAssistant) -> None:
    coord, client = _poll_coordinator(hass, {})
    client.get_overview.side_effect = BirdWeatherError("down")
    await coord._async_update_data()
    assert "Rock Wren" in coord._seen_species
