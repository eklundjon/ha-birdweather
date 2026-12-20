"""Tests for seeding the first-heard log from the station's full species history.

A fresh install used to seed _seen_species from the last 24 hours only, so a
bird the station heard last month fired new_species when it next appeared. The
coordinator now also folds in every species the station has ever recorded.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.util import dt as dt_util

from custom_components.birdweather.client import BirdWeatherError
from custom_components.birdweather.const import (
    CONF_WATCHED_EXTRA,
    DOMAIN,
    EVENT_BIRDWEATHER,
)

from .coordinator_helpers import ENTRY_ID, make_client, make_coordinator


def _iso(minutes_ago: int) -> str:
    return (datetime.now(UTC) - timedelta(minutes=minutes_ago)).strftime(
        "%Y-%m-%dT%H:%M:%S+00:00"
    )


def _raw(*, cn, sp, minutes_ago):
    return {
        "cn": cn, "sn": f"{cn} sci", "spCode": sp, "dt": _iso(minutes_ago),
        "image": "i.jpg", "audio": None, "confidence": 0.9,
    }


_BASELINE = [{"bird": "American Robin", "count": 500}, {"bird": "Barred Owl", "count": 5}]


def _feed(*items) -> dict:
    return {"detections": list(items)}


_ROBIN_30M = _raw(cn="American Robin", sp="amerob", minutes_ago=30)
_OWL_5M = _raw(cn="Barred Owl", sp="brdowl", minutes_ago=5)
_CARDINAL_5M = _raw(cn="Northern Cardinal", sp="norcar", minutes_ago=5)


def _register_device(hass: HomeAssistant) -> None:
    from .ha_compat import MockConfigEntry

    entry = MockConfigEntry(domain=DOMAIN, unique_id="12345", entry_id=ENTRY_ID)
    entry.add_to_hass(hass)
    dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, "12345")}
    )


def _capture(hass: HomeAssistant) -> list:
    events: list = []
    hass.bus.async_listen(EVENT_BIRDWEATHER, callback(lambda e: events.append(e)))
    return events


# ---- seeding ---------------------------------------------------------------- #


async def test_fresh_install_seeds_the_full_species_history(hass: HomeAssistant) -> None:
    history = ["American Robin", "Barred Owl"] + [f"Species {i}" for i in range(150)]
    client = make_client(
        baseline=_BASELINE, detections=_feed(_ROBIN_30M), known_species=history
    )
    coord = make_coordinator(hass, client=client)

    data = await coord._async_update_data()

    # Every species the station has ever heard is known, including more than a
    # hundred that were not heard in the last 24 hours.
    assert set(coord._seen_species) == set(history)
    assert len(coord._seen_species) == 152
    assert coord.lifetime_species_count == 152
    assert data["lifetime_species_count"] == 152
    # The history is requested once, for this station, as of today.
    client.get_known_species.assert_awaited_once()
    assert client.get_known_species.await_args.args == ("12345",)
    assert client.get_known_species.await_args.kwargs == {"today": datetime.now(dt_util.get_default_time_zone()).date()}


async def test_seeded_history_keeps_24h_first_heard_times_and_hides_undated(hass: HomeAssistant) -> None:
    client = make_client(
        baseline=_BASELINE,
        detections=_feed(_ROBIN_30M),
        known_species=["American Robin", "Barred Owl"],
    )
    coord = make_coordinator(hass, client=client)

    data = await coord._async_update_data()

    # Heard in the last 24h: a real timestamp, as before.
    assert coord._seen_species["American Robin"].startswith(_iso(30)[:13])
    # History only: known, but with no first-heard date.
    assert coord._seen_species["Barred Owl"] == ""
    # The "new species" list and sensor only carry species with a date.
    assert [d["species"] for d in data["new_detections"]] == ["American Robin"]
    assert data["new_detection"]["species"] == "American Robin"
    # The watch-list picker offers every known species.
    assert coord.known_species == ["American Robin", "Barred Owl"]


async def test_quiet_fresh_install_still_seeds_history(hass: HomeAssistant) -> None:
    """Nothing heard in 24 hours: the history alone seeds the log."""
    client = make_client(baseline=_BASELINE, known_species=["Barred Owl", "Wood Thrush"])
    coord = make_coordinator(hass, client=client)

    await coord._async_update_data()

    assert set(coord._seen_species) == {"Barred Owl", "Wood Thrush"}


async def test_history_is_saved_with_the_seen_species_log(hass: HomeAssistant) -> None:
    saved: list[dict] = []

    class _Store:
        async def async_load(self):
            return None

        async def async_save(self, data):
            saved.append(dict(data))

    coord = make_coordinator(
        hass,
        client=make_client(baseline=_BASELINE, known_species=["Barred Owl"]),
        _store=_Store(),
    )
    await coord._async_update_data()
    assert saved[-1] == {"Barred Owl": ""}


async def test_empty_history_falls_back_to_the_24h_seed_and_is_not_refetched(hass: HomeAssistant) -> None:
    client = make_client(baseline=_BASELINE, detections=_feed(_ROBIN_30M), known_species=[])
    coord = make_coordinator(hass, client=client)

    await coord._async_update_data()
    await coord._async_update_data()

    assert set(coord._seen_species) == {"American Robin"}
    client.get_known_species.assert_awaited_once()


async def test_failed_history_fetch_keeps_the_24h_seed_and_retries(hass: HomeAssistant) -> None:
    client = make_client(
        baseline=_BASELINE, detections=_feed(_ROBIN_30M), known_species=["Barred Owl"]
    )
    client.get_known_species.side_effect = BirdWeatherError("boom")
    coord = make_coordinator(hass, client=client)

    await coord._async_update_data()  # the poll itself still succeeds

    assert set(coord._seen_species) == {"American Robin"}
    assert coord._history_pending is True

    client.get_known_species.side_effect = None
    await coord._async_update_data()

    assert set(coord._seen_species) == {"American Robin", "Barred Owl"}
    assert coord._history_pending is False
    assert client.get_known_species.await_count == 2


class _MemoryStore:
    """A Store that keeps what was saved, so a restart can load it back."""

    def __init__(self, data=None) -> None:
        self.data = data

    async def async_load(self):
        return self.data

    async def async_save(self, data) -> None:
        self.data = data


async def test_history_retry_leaves_recent_species_to_the_live_check(
    hass: HomeAssistant,
) -> None:
    """History fails on poll 1. By poll 2 a species new since poll 1 is in the
    recent window and in the all-time history; it must still fire new_species."""
    _register_device(hass)
    events = _capture(hass)
    client = make_client(
        baseline=_BASELINE,
        detections=_feed(_ROBIN_30M),
        known_species=["American Robin", "Barred Owl"],
    )
    client.get_known_species.side_effect = BirdWeatherError("boom")
    coord = make_coordinator(hass=hass, client=client)
    await coord._async_update_data()
    await hass.async_block_till_done()
    assert events == []

    # The owl is heard for the first time, and the history request now works.
    client.get_known_species.side_effect = None
    client.get_raw_detections.return_value = _feed(_ROBIN_30M, _OWL_5M)
    await coord._async_update_data()
    await hass.async_block_till_done()

    # The owl is also its species' first detection of the day.
    assert [(e.data["type"], e.data["species"]) for e in events] == [
        ("new_species", "Barred Owl"),
        ("first_of_day", "Barred Owl"),
    ]
    assert coord._seen_species["Barred Owl"] != ""
    assert coord._history_pending is False


# ---- logs saved before the history seed ------------------------------------ #


async def test_log_saved_before_the_flag_is_seeded_once(hass: HomeAssistant) -> None:
    """An install that predates the history seed has a log but no
    history_seeded flag. It is seeded once, keeping its recorded dates, so a
    species it hasn't heard since setup doesn't fire new_species."""
    _register_device(hass)
    events = _capture(hass)
    client = make_client(
        baseline=_BASELINE,
        detections=_feed(_ROBIN_30M),
        known_species=["American Robin", "Barred Owl", "Wood Thrush"],
    )
    meta_store = _MemoryStore()
    coord = make_coordinator(
        hass=hass,
        client=client,
        _store=_MemoryStore({"American Robin": "2024-01-01T00:00:00+00:00"}),
        _meta_store=meta_store,
    )
    await coord._load_stores()
    assert coord._history_pending is True

    await coord._async_update_data()

    client.get_known_species.assert_awaited_once()
    assert coord._seen_species == {
        "American Robin": "2024-01-01T00:00:00+00:00",
        "Barred Owl": "",
        "Wood Thrush": "",
    }
    assert coord.lifetime_species_count == 3
    assert meta_store.data["history_seeded"] is True

    client.get_raw_detections.return_value = _feed(_ROBIN_30M, _OWL_5M)
    await coord._async_update_data()
    await hass.async_block_till_done()

    client.get_known_species.assert_awaited_once()
    assert [e.data["type"] for e in events] == ["first_of_day"]


async def test_empty_stored_log_is_seeded(hass: HomeAssistant) -> None:
    client = make_client(baseline=_BASELINE, known_species=["Barred Owl"])
    coord = make_coordinator(hass=hass, client=client)

    await coord._load_stores()
    assert coord._history_pending is True

    await coord._async_update_data()
    assert coord._seen_species == {"Barred Owl": ""}


# ---- events ----------------------------------------------------------------- #


async def test_historical_species_does_not_fire_new_species(hass: HomeAssistant) -> None:
    _register_device(hass)
    events = _capture(hass)
    client = make_client(
        baseline=_BASELINE,
        detections=_feed(_ROBIN_30M),
        known_species=["American Robin", "Barred Owl"],
    )
    coord = make_coordinator(hass=hass, client=client)
    await coord._async_update_data()

    # The owl wasn't heard in the last 24h, but the station has heard it before.
    client.get_raw_detections.return_value = _feed(_ROBIN_30M, _OWL_5M)
    await coord._async_update_data()
    await hass.async_block_till_done()

    # Not new, but still the owl's first detection of the day.
    assert [e.data["type"] for e in events] == ["first_of_day"]
    assert coord._seen_species["Barred Owl"] == ""


async def test_new_species_still_fires_for_a_species_never_heard(
    hass: HomeAssistant,
) -> None:
    _register_device(hass)
    events = _capture(hass)
    client = make_client(
        baseline=_BASELINE,
        detections=_feed(_ROBIN_30M),
        known_species=["American Robin", "Barred Owl"],
    )
    coord = make_coordinator(hass=hass, client=client)
    await coord._async_update_data()

    client.get_raw_detections.return_value = _feed(_ROBIN_30M, _OWL_5M, _CARDINAL_5M)
    data = await coord._async_update_data()
    await hass.async_block_till_done()

    # The owl and the cardinal are also each species' first detection of the day.
    assert [(e.data["type"], e.data["species"]) for e in events] == [
        ("new_species", "Northern Cardinal"),
        ("first_of_day", "Barred Owl"),
        ("first_of_day", "Northern Cardinal"),
    ]
    assert events[0].data["lifetime_species_count"] == 3
    assert coord._seen_species["Northern Cardinal"] != ""
    # The newcomer, not the undated history, is the latest new species.
    assert data["new_detection"]["species"] == "Northern Cardinal"
    assert data["new_detection"] is data["new_detections"][0]


async def test_without_history_a_known_species_would_fire(hass: HomeAssistant) -> None:
    """The failure this guards against: with no history, only the 24h seed is
    known, so a species outside that window reads as new."""
    _register_device(hass)
    events = _capture(hass)
    client = make_client(baseline=_BASELINE, detections=_feed(_ROBIN_30M), known_species=[])
    coord = make_coordinator(hass=hass, client=client)
    await coord._async_update_data()

    client.get_raw_detections.return_value = _feed(_ROBIN_30M, _OWL_5M)
    await coord._async_update_data()
    await hass.async_block_till_done()

    assert [(e.data["type"], e.data["species"]) for e in events] == [
        ("new_species", "Barred Owl"),
        ("first_of_day", "Barred Owl"),
    ]


async def test_watched_list_shows_no_date_for_historical_species(hass: HomeAssistant) -> None:
    coord = make_coordinator(
        hass,
        client=make_client(baseline=_BASELINE, known_species=["Barred Owl"]),
        options={CONF_WATCHED_EXTRA: "barred owl"},
    )
    await coord._async_update_data()
    watched = coord._build_watched()
    assert [(w["species"], w["first_seen"]) for w in watched] == [("Barred Owl", None)]


async def test_restart_before_history_succeeds_retries_the_history(
    hass: HomeAssistant,
) -> None:
    """History fails on poll 1, then Home Assistant restarts with the saved
    24-hour log. The next poll still fetches the history."""
    seen_store = _MemoryStore()
    meta_store = _MemoryStore()
    client = make_client(
        baseline=_BASELINE, detections=_feed(_ROBIN_30M), known_species=["Barred Owl"]
    )
    client.get_known_species.side_effect = BirdWeatherError("boom")
    coord = make_coordinator(
        hass=hass, client=client, _store=seen_store, _meta_store=meta_store
    )
    await coord._async_update_data()
    assert set(seen_store.data) == {"American Robin"}
    assert meta_store.data["history_seeded"] is False

    # Restart: a new coordinator loads the saved stores.
    client2 = make_client(
        baseline=_BASELINE, detections=_feed(_ROBIN_30M), known_species=["Barred Owl"]
    )
    restarted = make_coordinator(
        hass=hass,
        client=client2,
        _store=_MemoryStore(seen_store.data),
        _meta_store=_MemoryStore(dict(meta_store.data)),
    )
    await restarted._load_stores()
    assert restarted._history_pending is True

    await restarted._async_update_data()

    client2.get_known_species.assert_awaited_once()
    assert restarted._seen_species["Barred Owl"] == ""
    assert restarted._history_pending is False
    assert restarted._meta_store.data["history_seeded"] is True


async def test_restart_after_history_succeeds_does_not_refetch(
    hass: HomeAssistant,
) -> None:
    seen_store = _MemoryStore()
    meta_store = _MemoryStore()
    coord = make_coordinator(
        hass=hass,
        client=make_client(baseline=_BASELINE, known_species=["Barred Owl"]),
        _store=seen_store,
        _meta_store=meta_store,
    )
    await coord._async_update_data()
    assert meta_store.data["history_seeded"] is True

    client2 = make_client(baseline=_BASELINE, known_species=["Barred Owl"])
    restarted = make_coordinator(
        hass=hass,
        client=client2,
        _store=_MemoryStore(seen_store.data),
        _meta_store=_MemoryStore(meta_store.data),
    )
    await restarted._load_stores()
    await restarted._async_update_data()

    client2.get_known_species.assert_not_awaited()
