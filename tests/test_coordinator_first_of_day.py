"""Tests for the first_of_day event: the first detection of each species on the
station's local day, reset at the station's local midnight."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from freezegun import freeze_time
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr

from custom_components.birdweather.client import BirdWeatherError
from custom_components.birdweather.const import (
    CONF_ALERT_MIN_CONFIDENCE,
    DOMAIN,
    EVENT_BIRDWEATHER,
    TRIGGER_FIRST_OF_DAY,
)
from custom_components.birdweather.coordinator import _STORE_SUFFIXES
from custom_components.birdweather.normalize import _normalise_detections

from .coordinator_helpers import ENTRY_ID, make_client, make_coordinator
from .ha_compat import MockConfigEntry

CHICAGO = ZoneInfo("America/Chicago")
_BASELINE = [{"bird": "American Robin", "count": 500}, {"bird": "Barred Owl", "count": 5}]


def _register_device(hass: HomeAssistant) -> str:
    entry = MockConfigEntry(domain=DOMAIN, unique_id="12345", entry_id=ENTRY_ID)
    entry.add_to_hass(hass)
    return dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, "12345")}
    ).id


def _capture(hass: HomeAssistant) -> list:
    events: list = []

    @callback
    def _record(event) -> None:
        events.append(event)

    hass.bus.async_listen(EVENT_BIRDWEATHER, _record)
    return events


def _fod(events: list) -> list[str]:
    """Species of the first_of_day events captured so far, in order."""
    return [e.data["species"] for e in events if e.data["type"] == TRIGGER_FIRST_OF_DAY]


def _rec(species: str, heard: datetime, confidence: float = 0.9, **extra) -> dict:
    """One raw detection as the coordinator's 24-hour window holds them."""
    return {
        "cn": species,
        "sn": f"{species} sci",
        "spCode": "",
        "dt": heard.isoformat(),
        "image": "i.jpg",
        "audio": None,
        "confidence": confidence,
        "classification": "bird",
        **extra,
    }


async def _fire(coord, detections: list[dict], now: datetime) -> None:
    """Evaluate first_of_day the way a poll does: the individual detections
    plus their per-species records."""
    await coord._async_fire_first_of_day(
        detections, _normalise_detections({"detections": detections}, audio_enabled=False), now
    )


def _local(year, month, day, hour, minute=0) -> datetime:
    """A moment on the Chicago clock, as the aware datetime BirdWeather would send."""
    return datetime(year, month, day, hour, minute, tzinfo=CHICAGO)


class _SavingStore:
    """A Store that serves a canned value and remembers what's saved."""

    def __init__(self, value=None):
        self.value = value
        self.saved: list = []

    async def async_load(self):
        return self.value

    async def async_save(self, data) -> None:
        self.saved.append(data)


def _coordinator(hass: HomeAssistant, **attrs):
    """A coordinator whose station is on Chicago time and past its first
    (quiet) evaluation, so every call here is a live one."""
    return make_coordinator(
        hass=hass,
        _station_tz=CHICAGO,
        _local_tz=CHICAGO,
        _station_timezone_generation=1,
        _first_of_day_primed=True,
        _first_of_day_tz_generation=1,
        _seen_today_date="2026-06-10",
        **attrs,
    )


# ---- Firing and de-duplication --------------------------------------------- #


async def test_first_detection_of_the_day_fires(hass: HomeAssistant) -> None:
    _register_device(hass)
    events = _capture(hass)
    coord = _coordinator(hass)

    now = _local(2026, 6, 10, 8).astimezone(UTC)
    await _fire(coord,[_rec("Barred Owl", _local(2026, 6, 10, 7, 50))], now)
    await hass.async_block_till_done()

    assert _fod(events) == ["Barred Owl"]
    data = events[0].data
    assert data["type"] == "first_of_day"
    assert data["station_id"] == "12345"
    assert data["classification"] == "bird"
    assert data["local_date"] == "2026-06-10"
    assert coord._seen_today == {"Barred Owl"}


async def test_second_detection_same_day_does_not_fire(hass: HomeAssistant) -> None:
    _register_device(hass)
    events = _capture(hass)
    coord = _coordinator(hass)

    await _fire(coord,
        [_rec("Barred Owl", _local(2026, 6, 10, 7, 50))], _local(2026, 6, 10, 8)
    )
    await _fire(coord,
        [_rec("Barred Owl", _local(2026, 6, 10, 9, 15))], _local(2026, 6, 10, 9, 20)
    )
    await hass.async_block_till_done()

    assert _fod(events) == ["Barred Owl"]


async def test_other_species_same_day_fires(hass: HomeAssistant) -> None:
    _register_device(hass)
    events = _capture(hass)
    coord = _coordinator(hass)

    await _fire(coord,
        [_rec("Barred Owl", _local(2026, 6, 10, 7, 50))], _local(2026, 6, 10, 8)
    )
    await _fire(coord,
        [
            _rec("Barred Owl", _local(2026, 6, 10, 9, 15)),
            _rec("American Robin", _local(2026, 6, 10, 9, 10)),
        ],
        _local(2026, 6, 10, 9, 20),
    )
    await hass.async_block_till_done()

    assert _fod(events) == ["Barred Owl", "American Robin"]


async def test_several_new_species_in_one_poll_fire_oldest_first(hass: HomeAssistant) -> None:
    _register_device(hass)
    events = _capture(hass)
    coord = _coordinator(hass)

    await _fire(coord,
        [
            _rec("Northern Cardinal", _local(2026, 6, 10, 7, 55)),
            _rec("American Robin", _local(2026, 6, 10, 7, 41)),
        ],
        _local(2026, 6, 10, 8),
    )
    await hass.async_block_till_done()

    assert _fod(events) == ["American Robin", "Northern Cardinal"]


async def test_species_without_a_usable_timestamp_is_skipped(hass: HomeAssistant) -> None:
    _register_device(hass)
    events = _capture(hass)
    coord = _coordinator(hass)

    await _fire(coord,
        [
            {"cn": "Barred Owl", "dt": None},
            {"cn": "American Robin", "dt": "not a date"},
            {"cn": "", "dt": _local(2026, 6, 10, 7).isoformat()},
        ],
        _local(2026, 6, 10, 8),
    )
    await hass.async_block_till_done()

    assert events == []
    assert coord._seen_today == set()


# ---- Local midnight -------------------------------------------------------- #


async def test_rollover_past_local_midnight_resets_and_fires_again(
    hass: HomeAssistant,
) -> None:
    _register_device(hass)
    events = _capture(hass)
    coord = _coordinator(hass)

    await _fire(coord,
        [_rec("Barred Owl", _local(2026, 6, 10, 23, 40))], _local(2026, 6, 10, 23, 45)
    )
    # Still the same local day for another 10 minutes: no repeat.
    await _fire(coord,
        [_rec("Barred Owl", _local(2026, 6, 10, 23, 55))], _local(2026, 6, 10, 23, 58)
    )
    # Past local midnight: the set resets, and the owl is the first of the new day.
    await _fire(coord,
        [_rec("Barred Owl", _local(2026, 6, 11, 0, 5))], _local(2026, 6, 11, 0, 8)
    )
    await hass.async_block_till_done()

    assert _fod(events) == ["Barred Owl", "Barred Owl"]
    assert [e.data["local_date"] for e in events] == ["2026-06-10", "2026-06-11"]
    assert coord._seen_today_date == "2026-06-11"


async def test_yesterdays_detection_is_not_todays_first(hass: HomeAssistant) -> None:
    """The 24-hour list still holds last night's birds just after midnight."""
    _register_device(hass)
    events = _capture(hass)
    coord = _coordinator(hass)

    await _fire(coord,
        [
            _rec("Barred Owl", _local(2026, 6, 10, 23, 50)),
            _rec("Great Horned Owl", _local(2026, 6, 11, 0, 2)),
        ],
        _local(2026, 6, 11, 0, 5),
    )
    await hass.async_block_till_done()

    assert _fod(events) == ["Great Horned Owl"]


async def test_the_day_follows_the_station_zone_not_utc(hass: HomeAssistant) -> None:
    """At 22:00 Chicago it's already the next day in UTC; the station day wins."""
    _register_device(hass)
    events = _capture(hass)
    coord = _coordinator(hass)

    await _fire(coord,
        [_rec("Barred Owl", _local(2026, 6, 10, 20))], _local(2026, 6, 10, 20, 5)
    )
    # 22:10 Chicago is 03:10 UTC on the 11th.
    late = _local(2026, 6, 10, 22, 10)
    assert late.astimezone(UTC).date().isoformat() == "2026-06-11"
    await _fire(coord,[_rec("Barred Owl", _local(2026, 6, 10, 22, 5))], late)
    await hass.async_block_till_done()

    assert _fod(events) == ["Barred Owl"]
    assert coord._seen_today_date == "2026-06-10"


# ---- Quiet start ----------------------------------------------------------- #


async def test_first_evaluation_is_quiet_then_new_species_fire(hass: HomeAssistant) -> None:
    _register_device(hass)
    events = _capture(hass)
    coord = make_coordinator(hass=hass, _station_tz=CHICAGO, _local_tz=CHICAGO)

    morning = [
        _rec("American Robin", _local(2026, 6, 10, 6, 30)),
        _rec("Northern Cardinal", _local(2026, 6, 10, 7, 10)),
    ]
    await _fire(coord,morning, _local(2026, 6, 10, 8))
    await hass.async_block_till_done()
    assert events == []
    assert coord._seen_today == {"American Robin", "Northern Cardinal"}

    await _fire(coord,
        [*morning, _rec("Barred Owl", _local(2026, 6, 10, 8, 5))], _local(2026, 6, 10, 8, 10)
    )
    await hass.async_block_till_done()
    assert _fod(events) == ["Barred Owl"]


# ---- Persistence across restarts ------------------------------------------- #


async def test_save_is_written_when_the_set_changes(hass: HomeAssistant) -> None:
    _register_device(hass)
    store = _SavingStore()
    coord = _coordinator(hass, _seen_today_store=store)

    await _fire(coord,
        [_rec("Barred Owl", _local(2026, 6, 10, 7, 50))], _local(2026, 6, 10, 8)
    )
    assert store.saved == [{"date": "2026-06-10", "species": ["Barred Owl"]}]

    # Nothing new: no write.
    await _fire(coord,
        [_rec("Barred Owl", _local(2026, 6, 10, 7, 50))], _local(2026, 6, 10, 8, 10)
    )
    assert len(store.saved) == 1


async def test_restart_same_day_restores_the_set_without_refiring(
    hass: HomeAssistant,
) -> None:
    _register_device(hass)
    events = _capture(hass)
    # A fresh coordinator (restart) that loads what the previous one saved.
    coord = make_coordinator(hass=hass, _station_tz=CHICAGO, _local_tz=CHICAGO)
    coord._seen_today_store = _SavingStore(
        {"date": "2026-06-10", "species": ["Barred Owl", "American Robin"]}
    )
    await coord._load_stores()
    assert coord._seen_today == {"Barred Owl", "American Robin"}
    assert coord._seen_today_date == "2026-06-10"

    await _fire(coord,
        [
            _rec("Barred Owl", _local(2026, 6, 10, 9, 40)),
            _rec("American Robin", _local(2026, 6, 10, 9, 45)),
            _rec("Northern Cardinal", _local(2026, 6, 10, 9, 50)),
        ],
        _local(2026, 6, 10, 10),
    )
    await hass.async_block_till_done()

    # Only the species not yet announced today fires, even on the first poll.
    assert _fod(events) == ["Northern Cardinal"]


async def test_restart_on_a_new_day_resets_quietly(hass: HomeAssistant) -> None:
    _register_device(hass)
    events = _capture(hass)
    coord = make_coordinator(hass=hass, _station_tz=CHICAGO, _local_tz=CHICAGO)
    coord._seen_today_store = _SavingStore({"date": "2026-06-09", "species": ["Barred Owl"]})
    await coord._load_stores()

    await _fire(coord,
        [_rec("Barred Owl", _local(2026, 6, 10, 5, 30))], _local(2026, 6, 10, 6)
    )
    await hass.async_block_till_done()

    assert events == []
    assert coord._seen_today_date == "2026-06-10"
    assert coord._seen_today == {"Barred Owl"}
    # The same species fires on the next poll's new arrivals as usual.
    await _fire(coord,
        [_rec("American Robin", _local(2026, 6, 10, 6, 5))], _local(2026, 6, 10, 6, 10)
    )
    await hass.async_block_till_done()
    assert _fod(events) == ["American Robin"]


@pytest.mark.parametrize(
    "stored",
    [
        "not a dict",
        {"date": 20260610, "species": []},
        {"date": "2026-06-10", "species": "Barred Owl"},
        {"species": ["Barred Owl"]},
    ],
)
async def test_load_stores_tolerates_a_bad_seen_today_file(
    hass: HomeAssistant, stored
) -> None:
    coord = make_coordinator(hass=hass)
    coord._seen_today_store = _SavingStore(stored)
    await coord._load_stores()
    assert coord._seen_today == set()
    assert coord._seen_today_date is None


async def test_load_stores_ignores_non_string_species(hass: HomeAssistant) -> None:
    coord = make_coordinator(hass=hass)
    coord._seen_today_store = _SavingStore({"date": "2026-06-10", "species": ["Barred Owl", 7, None]})
    await coord._load_stores()
    assert coord._seen_today == {"Barred Owl"}


def test_seen_today_store_is_removed_with_the_entry() -> None:
    assert "seen_today" in _STORE_SUFFIXES


# ---- Alert confidence gate ------------------------------------------------- #


async def test_alert_gate_holds_back_a_low_confidence_first_detection(
    hass: HomeAssistant,
) -> None:
    _register_device(hass)
    events = _capture(hass)
    coord = _coordinator(hass, config_entry=_entry_with({CONF_ALERT_MIN_CONFIDENCE: 80}))

    await _fire(coord,
        [_rec("Barred Owl", _local(2026, 6, 10, 7, 50), confidence=0.4)],
        _local(2026, 6, 10, 8),
    )
    await hass.async_block_till_done()
    assert events == []
    assert coord._seen_today == set()  # not used up, so a sure hit can still fire

    await _fire(coord,
        [_rec("Barred Owl", _local(2026, 6, 10, 8, 20), confidence=0.95)],
        _local(2026, 6, 10, 8, 30),
    )
    await hass.async_block_till_done()
    assert _fod(events) == ["Barred Owl"]


def _entry_with(options: dict):
    from types import SimpleNamespace

    return SimpleNamespace(options=options, data={"bat_support": False}, entry_id=ENTRY_ID)


# ---- Bats ------------------------------------------------------------------ #


async def test_bats_fire_first_of_day_too(hass: HomeAssistant) -> None:
    _register_device(hass)
    events = _capture(hass)
    coord = _coordinator(hass)

    await _fire(coord,
        [_rec("Hoary Bat", _local(2026, 6, 10, 2, 10), classification="bat")],
        _local(2026, 6, 10, 2, 15),
    )
    await hass.async_block_till_done()

    assert _fod(events) == ["Hoary Bat"]
    assert events[0].data["classification"] == "bat"


# ---- Station time zone (resolved by the coordinator) ----------------------- #


async def _resolve_zone(coord) -> None:
    """Resolve the station zone the way a poll does, before first_of_day runs."""
    await coord._async_local_timezone()


async def test_first_of_day_uses_the_resolved_station_zone(hass: HomeAssistant) -> None:
    _register_device(hass)
    client = make_client(timezone="Pacific/Auckland")
    coord = make_coordinator(hass=hass, client=client)

    # 2026-06-10 20:00 UTC is already 08:00 on the 11th in Auckland.
    now = datetime(2026, 6, 10, 20, tzinfo=UTC)
    await _resolve_zone(coord)
    await _fire(coord, [], now)
    await _resolve_zone(coord)
    await _fire(coord, [], now + timedelta(minutes=10))

    assert coord.station_tzinfo == ZoneInfo("Pacific/Auckland")
    assert coord._seen_today_date == "2026-06-11"
    client.get_station_timezone.assert_awaited_once_with("12345")


async def test_first_of_day_falls_back_to_home_assistant_zone(
    hass: HomeAssistant,
) -> None:
    _register_device(hass)
    await hass.config.async_set_time_zone("Asia/Tokyo")
    coord = make_coordinator(hass=hass, client=make_client(timezone=None))

    # 20:00 UTC on the 10th is 05:00 on the 11th in Tokyo.
    now = datetime(2026, 6, 10, 20, tzinfo=UTC)
    await _resolve_zone(coord)
    await _fire(coord, [], now)

    assert coord._station_tz is None
    assert coord._seen_today_date == "2026-06-11"


async def test_learning_the_zone_late_re_records_today_quietly(hass: HomeAssistant) -> None:
    """If the zone only becomes known after the first poll, the shift in day
    boundaries must not read as a midnight rollover and announce a burst."""
    _register_device(hass)
    events = _capture(hass)
    client = make_client(timezone="Pacific/Auckland")
    client.get_station_timezone.side_effect = [BirdWeatherError("down"), "Pacific/Auckland"]
    coord = make_coordinator(hass=hass, client=client)
    await hass.config.async_set_time_zone("America/Chicago")

    # First poll, 20:00 UTC = 15:00 Chicago on the 10th: Chicago's day is used.
    robin = datetime(2026, 6, 10, 19, 30, tzinfo=UTC)
    await _resolve_zone(coord)
    await _fire(coord, [_rec("American Robin", robin)], datetime(2026, 6, 10, 20, tzinfo=UTC))
    generation = coord.station_timezone_generation
    # Second poll learns it's Auckland, where it is already the 11th.
    await _resolve_zone(coord)
    assert coord.station_timezone_generation == generation + 1
    await _fire(coord, [_rec("American Robin", robin)], datetime(2026, 6, 10, 20, 10, tzinfo=UTC))
    await hass.async_block_till_done()

    assert events == []
    assert coord._seen_today_date == "2026-06-11"
    assert coord._seen_today == {"American Robin"}

    # The next poll, still on the new zone, announces new arrivals as usual.
    owl = datetime(2026, 6, 10, 20, 15, tzinfo=UTC)
    await _resolve_zone(coord)
    await _fire(coord, [_rec("American Robin", robin), _rec("Morepork", owl)], datetime(2026, 6, 10, 20, 20, tzinfo=UTC))
    await hass.async_block_till_done()
    assert _fod(events) == ["Morepork"]


async def test_a_zone_change_on_the_same_date_re_primes_quietly(
    hass: HomeAssistant,
) -> None:
    """A zone change re-primes today's set quietly even when the date stays the
    same, and species that move into the new "today" aren't announced."""
    _register_device(hass)
    events = _capture(hass)
    coord = _coordinator(hass)

    await _fire(coord, [_rec("Barred Owl", _local(2026, 6, 10, 7))], _local(2026, 6, 10, 8))
    await hass.async_block_till_done()
    assert _fod(events) == ["Barred Owl"]

    # The resolved zone changes; the robin was heard earlier on the new today.
    coord._local_tz = ZoneInfo("America/Denver")
    coord._station_timezone_generation += 1
    records = [
        _rec("Barred Owl", _local(2026, 6, 10, 7)),
        _rec("American Robin", _local(2026, 6, 10, 7, 30)),
    ]
    await _fire(coord, records, _local(2026, 6, 10, 8, 10))
    await hass.async_block_till_done()
    assert _fod(events) == ["Barred Owl"]
    assert coord._seen_today == {"Barred Owl", "American Robin"}


# ---- Earliest qualifying detection ---------------------------------------- #


async def test_a_later_doubtful_detection_does_not_hold_back_the_first(
    hass: HomeAssistant,
) -> None:
    """Confident at 6:00, doubtful at 6:05: the 6:00 detection is announced."""
    _register_device(hass)
    events = _capture(hass)
    coord = _coordinator(hass, config_entry=_entry_with({CONF_ALERT_MIN_CONFIDENCE: 80}))

    await _fire(
        coord,
        [
            _rec("Barred Owl", _local(2026, 6, 10, 6, 5), confidence=0.4),
            _rec("Barred Owl", _local(2026, 6, 10, 6, 0), confidence=0.95),
        ],
        _local(2026, 6, 10, 6, 10),
    )
    await hass.async_block_till_done()

    assert _fod(events) == ["Barred Owl"]
    data = [e.data for e in events if e.data["type"] == TRIGGER_FIRST_OF_DAY][0]
    assert data["confidence"] == 0.95
    assert data["last_seen"] == _local(2026, 6, 10, 6, 0).isoformat()


async def test_the_first_confident_detection_today_is_announced(
    hass: HomeAssistant,
) -> None:
    """Doubtful first, then confident, then confident again: the first
    confident detection of the day is the one announced."""
    _register_device(hass)
    events = _capture(hass)
    coord = _coordinator(hass, config_entry=_entry_with({CONF_ALERT_MIN_CONFIDENCE: 80}))

    await _fire(
        coord,
        [
            _rec("Barred Owl", _local(2026, 6, 10, 6, 0), confidence=0.3),
            _rec("Barred Owl", _local(2026, 6, 10, 6, 20), confidence=0.85),
            _rec("Barred Owl", _local(2026, 6, 10, 6, 40), confidence=0.99),
        ],
        _local(2026, 6, 10, 6, 45),
    )
    await hass.async_block_till_done()

    assert _fod(events) == ["Barred Owl"]
    data = [e.data for e in events if e.data["type"] == TRIGGER_FIRST_OF_DAY][0]
    assert data["last_seen"] == _local(2026, 6, 10, 6, 20).isoformat()


async def test_a_confident_detection_yesterday_does_not_count_today(
    hass: HomeAssistant,
) -> None:
    _register_device(hass)
    events = _capture(hass)
    coord = _coordinator(hass, config_entry=_entry_with({CONF_ALERT_MIN_CONFIDENCE: 80}))
    coord._seen_today_date = "2026-06-11"

    await _fire(
        coord,
        [
            _rec("Barred Owl", _local(2026, 6, 10, 22, 0), confidence=0.95),
            _rec("Barred Owl", _local(2026, 6, 11, 0, 5), confidence=0.3),
        ],
        _local(2026, 6, 11, 0, 10),
    )
    await hass.async_block_till_done()
    assert events == []


# ---- Through a full poll --------------------------------------------------- #


def _raw(cn: str, sp: str, heard: datetime, confidence: float = 0.9) -> dict:
    return {
        "cn": cn, "sn": f"{cn} sci", "spCode": sp, "dt": heard.isoformat(),
        "image": "i.jpg", "audio": None, "confidence": confidence,
    }


@freeze_time("2026-06-10 18:00:00+00:00")  # 13:00 in Chicago
async def test_full_poll_fresh_install_then_new_arrival(hass: HomeAssistant) -> None:
    _register_device(hass)
    events = _capture(hass)
    now = datetime.now(UTC)
    feed = {"detections": [
        _raw("American Robin", "amerob", now - timedelta(minutes=50)),
        _raw("Barred Owl", "brdowl", now - timedelta(minutes=20)),
    ]}
    client = make_client(baseline=_BASELINE, detections=feed, timezone="America/Chicago")
    coord = make_coordinator(hass=hass, client=client)

    # Fresh install: everything heard today is recorded quietly.
    await coord._async_update_data()
    await hass.async_block_till_done()
    assert events == []
    assert coord._seen_today == {"American Robin", "Barred Owl"}

    # A cardinal turns up, and the owl is heard again: only the cardinal fires.
    feed["detections"] = [
        _raw("Northern Cardinal", "norcar", now + timedelta(minutes=5)),
        _raw("Barred Owl", "brdowl", now + timedelta(minutes=4)),
        *feed["detections"],
    ]
    with freeze_time(now + timedelta(minutes=10)):
        await coord._async_update_data()
    await hass.async_block_till_done()

    assert _fod(events) == ["Northern Cardinal"]
    assert events[-1].data["local_date"] == "2026-06-10"
    assert events[-1].data["confidence"] == 0.9


async def test_full_poll_across_local_midnight(hass: HomeAssistant) -> None:
    _register_device(hass)
    events = _capture(hass)
    client = make_client(baseline=_BASELINE, timezone="America/Chicago")
    coord = make_coordinator(hass=hass, client=client)

    # 23:50 on the 10th in Chicago (04:50 UTC on the 11th).
    evening = _local(2026, 6, 10, 23, 50)
    client.get_raw_detections.return_value = {
        "detections": [_raw("Barred Owl", "brdowl", evening - timedelta(minutes=5))]
    }
    with freeze_time(evening):
        await coord._async_update_data()  # quiet start
        client.get_raw_detections.return_value = {"detections": [
            _raw("Barred Owl", "brdowl", evening),
            _raw("Barred Owl", "brdowl", evening - timedelta(minutes=5)),
        ]}
        await coord._async_update_data()
    # 00:10 on the 11th: the same owl calls again, now the day's first.
    after = _local(2026, 6, 11, 0, 10)
    client.get_raw_detections.return_value = {"detections": [
        _raw("Barred Owl", "brdowl", after - timedelta(minutes=2)),
        _raw("Barred Owl", "brdowl", evening),
    ]}
    with freeze_time(after):
        await coord._async_update_data()
    await hass.async_block_till_done()

    assert _fod(events) == ["Barred Owl"]
    assert events[0].data["local_date"] == "2026-06-11"
