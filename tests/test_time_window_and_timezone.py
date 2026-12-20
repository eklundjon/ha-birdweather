"""Tests for the time-windowed detection fetch and the station-local day boundaries.

The poll asks BirdWeather for every detection in the trailing 24 hours (paged,
with a safety limit) and anchors "today" to the station's own time zone, falling
back to Home Assistant's zone and then UTC.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta, timezone, tzinfo
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest
from freezegun import freeze_time
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import UpdateFailed
from homeassistant.util import dt as dt_util

from custom_components.birdweather.client import API_BATS, API_BIRDS, BirdWeatherError
from custom_components.birdweather.const import (
    DAILY_WINDOW_HOURS,
    DETECTION_SAFETY_LIMIT,
)
from custom_components.birdweather.coordinator import _timezone_name
from custom_components.birdweather.diagnostics import async_get_config_entry_diagnostics

from .coordinator_helpers import make_client, make_coordinator


def _raw(cn: str, sp: str, at: datetime) -> dict:
    return {
        "cn": cn, "sn": f"{cn} sci", "spCode": sp,
        "dt": at.strftime("%Y-%m-%dT%H:%M:%S+00:00"),
        "image": "i.jpg", "audio": None, "confidence": 0.9,
        "ebird_url": None, "wikipedia_url": None, "birdweather_url": None,
        "alpha": None, "alpha6": None,
    }


_BASELINE = [{"bird": "American Robin", "count": 100}]


@pytest.fixture
def ha_default_zone():
    """Switch Home Assistant's default zone for a test and restore it after."""
    previous = dt_util.get_default_time_zone()

    def _set(zone: str | tzinfo) -> None:
        dt_util.set_default_time_zone(ZoneInfo(zone) if isinstance(zone, str) else zone)

    yield _set
    dt_util.set_default_time_zone(previous)


# ---- the windowed feed -------------------------------------------------------- #


async def test_bird_feed_asks_for_the_trailing_day_with_a_safety_limit(hass: HomeAssistant) -> None:
    client = make_client(baseline=_BASELINE)
    coord = make_coordinator(hass, client=client)
    await coord._async_update_data()

    call = client.get_raw_detections.await_args
    assert call.kwargs["classifications"] == [API_BIRDS]
    assert call.kwargs["first"] == DETECTION_SAFETY_LIMIT
    assert call.kwargs["period"] == {"count": DAILY_WINDOW_HOURS, "unit": "hour"}


async def test_bat_feed_keeps_its_own_unwindowed_page(hass: HomeAssistant) -> None:
    client = make_client(baseline=_BASELINE)
    coord = make_coordinator(hass, client=client, _bat_support=True)
    await coord._async_update_data()

    bat_call = next(
        c for c in client.get_raw_detections.await_args_list
        if c.kwargs.get("classifications") == [API_BATS]
    )
    assert "period" not in bat_call.kwargs


async def test_busy_station_keeps_every_detection_of_the_window(hass: HomeAssistant) -> None:
    now = datetime.now(UTC)
    # 450 events in the last 20 hours: more than the old 300-event cap, so the
    # earliest species would have been lost. All of them must reach the lists.
    events = [
        _raw(f"Bird {i % 45}", f"b{i % 45}", now - timedelta(minutes=i * 2 + 1))
        for i in range(450)
    ]
    client = make_client(baseline=_BASELINE, detections={"detections": events, "truncated": False})
    coord = make_coordinator(hass, client=client)
    data = await coord._async_update_data()

    assert len({d["species"] for d in data["detections_24h"]}) == 45
    assert data["detections_truncated"] is False


async def test_truncation_flag_is_reported_and_logged_once(hass: HomeAssistant, caplog) -> None:
    detections = {"detections": [], "truncated": True}
    client = make_client(baseline=_BASELINE, detections=detections)
    coord = make_coordinator(hass, client=client)

    with caplog.at_level(logging.WARNING):
        first = await coord._async_update_data()
        second = await coord._async_update_data()
    assert first["detections_truncated"] is True
    assert second["detections_truncated"] is True
    warnings = [r for r in caplog.records if "more than" in r.getMessage()]
    assert len(warnings) == 1

    client.get_raw_detections.return_value = {"detections": [], "truncated": False}
    assert (await coord._async_update_data())["detections_truncated"] is False


async def test_missing_truncation_key_means_not_truncated(hass: HomeAssistant) -> None:
    client = make_client(baseline=_BASELINE, detections={"detections": []})
    data = await make_coordinator(hass, client=client)._async_update_data()
    assert data["detections_truncated"] is False


# ---- station time zone resolution -------------------------------------------- #


async def test_station_timezone_drives_today_and_the_overview(hass: HomeAssistant) -> None:
    client = make_client(baseline=_BASELINE, timezone="Pacific/Auckland")
    coord = make_coordinator(hass, client=client)
    # 20:00 UTC on the 12th is already 09:00 on the 13th in Auckland.
    with freeze_time("2026-12-12 20:00:00"):
        await coord._async_update_data()

    assert coord.baseline_fetched_date.isoformat() == "2026-12-13"
    assert coord.station_timezone == "Pacific/Auckland"
    kwargs = client.get_overview.await_args.kwargs
    assert kwargs["today"].isoformat() == "2026-12-13"
    assert kwargs["timezone"] == "Pacific/Auckland"


async def test_late_evening_detection_stays_in_the_local_day(hass: HomeAssistant) -> None:
    client = make_client(baseline=_BASELINE, timezone="America/Los_Angeles")
    coord = make_coordinator(hass, client=client)
    # 19:30 on the 12th in Los Angeles, but already the 13th in UTC.
    with freeze_time("2026-12-13 03:30:00"):
        client.get_raw_detections.return_value = {
            "detections": [_raw("American Robin", "amerob", datetime.now(UTC) - timedelta(minutes=30))]
        }
        await coord._async_update_data()

    assert coord.baseline_fetched_date.isoformat() == "2026-12-12"
    assert set(coord._seven_day_data) == {"2026-12-12"}


async def test_daily_rollover_happens_at_station_midnight(hass: HomeAssistant) -> None:
    client = make_client(baseline=_BASELINE, timezone="America/Los_Angeles")
    coord = make_coordinator(hass, client=client)

    with freeze_time("2026-12-13 07:00:00"):  # 23:00 on the 12th (PST)
        await coord._async_update_data()
    with freeze_time("2026-12-13 07:59:00"):  # 23:59, still the 12th
        await coord._async_update_data()
    # Past UTC midnight, so the old UTC-anchored code would have refreshed already.
    assert client.get_baseline_count.await_count == 1
    assert client.get_time_of_day.await_count == 1

    with freeze_time("2026-12-13 08:00:00"):  # 00:00 on the 13th
        await coord._async_update_data()
    assert client.get_baseline_count.await_count == 2
    assert client.get_time_of_day.await_count == 2
    assert coord.baseline_fetched_date.isoformat() == "2026-12-13"


async def test_rollover_follows_daylight_saving_time(hass: HomeAssistant) -> None:
    client = make_client(baseline=_BASELINE, timezone="America/Los_Angeles")
    coord = make_coordinator(hass, client=client)

    with freeze_time("2026-07-15 06:59:00"):  # 23:59 on the 14th (PDT, UTC-7)
        await coord._async_update_data()
        assert coord.baseline_fetched_date.isoformat() == "2026-07-14"
    with freeze_time("2026-07-15 07:00:00"):  # midnight PDT
        await coord._async_update_data()
        assert coord.baseline_fetched_date.isoformat() == "2026-07-15"
    assert client.get_baseline_count.await_count == 2


async def test_seven_day_window_uses_local_dates(hass: HomeAssistant) -> None:
    client = make_client(baseline=_BASELINE, timezone="Pacific/Auckland")
    coord = make_coordinator(hass, client=client)
    coord._seven_day_data = {
        "2026-12-05": [{"species": "Old", "rarity_score": 1.0}],  # 8 local days back
        "2026-12-07": [{"species": "Kept", "rarity_score": 1.0}],  # 6 local days back
    }
    with freeze_time("2026-12-12 20:00:00"):  # the 13th in Auckland
        await coord._async_update_data()

    assert "2026-12-05" not in coord._seven_day_data
    assert "2026-12-07" in coord._seven_day_data


async def test_seven_day_store_is_saved_only_when_a_row_changes(hass: HomeAssistant) -> None:
    coord = make_coordinator(hass, client=make_client(baseline=_BASELINE))
    coord._seven_day_store.async_save = AsyncMock()  # type: ignore[method-assign]
    today = datetime(2026, 12, 12).date()
    sighting = {
        "species": "American Robin", "sp_code": "amerob", "scientific_name": "T. m.",
        "rarity_score": 0.5, "yearly_rank": 3, "count": 4,
        "last_seen": "2026-12-12T08:00:00-06:00",
    }
    await coord._update_seven_day([sighting], today)
    assert coord._seven_day_store.async_save.await_count == 1

    # The same poll again: nothing to save.
    await coord._update_seven_day([dict(sighting)], today)
    assert coord._seven_day_store.async_save.await_count == 1

    # Equally rare, heard again: count and last_seen refresh and are saved.
    again = {**sighting, "count": 5, "last_seen": "2026-12-12T09:00:00-06:00"}
    await coord._update_seven_day([again], today)
    assert coord._seven_day_store.async_save.await_count == 2
    assert coord._seven_day_data["2026-12-12"][0]["count"] == 5


async def test_last_seen_advances_across_a_utc_offset_change(hass: HomeAssistant) -> None:
    # In the hour after a fall-back change, a later detection's string sorts
    # before the stored one: 01:15-06:00 is half an hour after 01:45-05:00.
    now = datetime.now(UTC).replace(microsecond=0)
    stored = (now - timedelta(minutes=40)).astimezone(timezone(timedelta(hours=-5)))
    heard = (now - timedelta(minutes=10)).astimezone(timezone(timedelta(hours=-6)))
    assert heard.isoformat() < stored.isoformat()
    client = make_client(
        baseline=_BASELINE,
        detections={"detections": [{
            "cn": "American Robin", "sn": "Turdus migratorius", "spCode": "amerob",
            "dt": heard.isoformat(), "confidence": 0.9,
        }]},
    )
    coord = make_coordinator(hass, client=client)
    coord._last_seen = {"American Robin": stored.isoformat()}
    await coord._async_update_data()
    assert coord._last_seen["American Robin"] == heard.isoformat()


async def test_timezone_is_looked_up_once(hass: HomeAssistant) -> None:
    client = make_client(baseline=_BASELINE, timezone="Europe/Berlin")
    coord = make_coordinator(hass, client=client)
    await coord._async_update_data()
    await coord._async_update_data()

    client.get_station_timezone.assert_awaited_once_with("12345")


@pytest.mark.parametrize("missing", [None, ""])
async def test_missing_station_timezone_falls_back_to_home_assistant(
    hass: HomeAssistant,
    missing, ha_default_zone
) -> None:
    ha_default_zone("Australia/Sydney")
    client = make_client(baseline=_BASELINE, timezone=missing)
    coord = make_coordinator(hass, client=client)
    with freeze_time("2026-12-12 20:00:00"):  # the 13th in Sydney
        await coord._async_update_data()

    assert coord.station_timezone is None
    assert coord.baseline_fetched_date.isoformat() == "2026-12-13"
    assert client.get_overview.await_args.kwargs["timezone"] == "Australia/Sydney"


async def test_without_any_zone_day_boundaries_are_utc(hass: HomeAssistant, ha_default_zone) -> None:
    ha_default_zone("UTC")
    client = make_client(baseline=_BASELINE, timezone=None)
    coord = make_coordinator(hass, client=client)
    with freeze_time("2026-12-12 23:30:00"):
        await coord._async_update_data()

    assert coord.baseline_fetched_date.isoformat() == "2026-12-12"
    assert client.get_overview.await_args.kwargs["timezone"] == "UTC"


async def test_invalid_station_timezone_is_ignored_and_not_retried(
    hass: HomeAssistant,
    caplog, ha_default_zone
) -> None:
    ha_default_zone("America/Chicago")
    client = make_client(baseline=_BASELINE, timezone="Mars/Olympus_Mons")
    coord = make_coordinator(hass, client=client)

    with caplog.at_level(logging.WARNING):
        await coord._async_update_data()
        await coord._async_update_data()

    assert coord.station_timezone is None
    assert client.get_overview.await_args.kwargs["timezone"] == "America/Chicago"
    assert client.get_station_timezone.await_count == 1
    assert sum("Mars/Olympus_Mons" in r.getMessage() for r in caplog.records) == 1


async def test_failed_timezone_lookup_does_not_fail_the_poll_and_is_retried(hass: HomeAssistant) -> None:
    client = make_client(baseline=_BASELINE)
    client.get_station_timezone.side_effect = BirdWeatherError("unavailable")
    coord = make_coordinator(hass, client=client)

    data = await coord._async_update_data()
    assert data["detections_24h"] == []
    assert coord.station_timezone is None

    client.get_station_timezone.side_effect = None
    client.get_station_timezone.return_value = "Asia/Tokyo"
    await coord._async_update_data()
    assert coord.station_timezone == "Asia/Tokyo"
    assert client.get_overview.await_args.kwargs["timezone"] == "Asia/Tokyo"


def test_timezone_name_for_each_kind_of_zone() -> None:
    assert _timezone_name(ZoneInfo("Europe/Paris")) == "Europe/Paris"
    assert _timezone_name(UTC) == "UTC"
    assert _timezone_name(timezone(timedelta(hours=2))) is None


async def test_overview_gets_no_timezone_for_an_unnamed_zone(hass: HomeAssistant, ha_default_zone) -> None:
    ha_default_zone(timezone(timedelta(hours=2)))
    client = make_client(baseline=_BASELINE)
    coord = make_coordinator(hass, client=client)
    await coord._async_update_data()

    assert client.get_overview.await_args.kwargs["timezone"] is None


async def test_diagnostics_report_the_station_timezone(hass: HomeAssistant) -> None:
    from types import SimpleNamespace

    client = make_client(baseline=_BASELINE, timezone="Pacific/Auckland")
    coord = make_coordinator(hass, client=client)
    coord.last_update_success = True
    coord.data = await coord._async_update_data()
    entry = SimpleNamespace(runtime_data=coord, as_dict=lambda: {"data": {}})

    diag = await async_get_config_entry_diagnostics(None, entry)
    assert diag["coordinator"]["station_timezone"] == "Pacific/Auckland"
    assert diag["data"]["detections_truncated"] is False


# ---- incremental detection fetching ------------------------------------------ #


def _identified(det_id: str, cn: str, at: datetime, confidence: float = 0.9) -> dict:
    return {**_raw(cn, cn[:6].lower().replace(" ", ""), at), "id": det_id, "confidence": confidence}


def _species_24h(data) -> set[str]:
    return {d["species"] for d in data["detections_24h"]}


async def test_later_polls_pass_the_held_detection_ids(hass: HomeAssistant) -> None:
    now = datetime.now(UTC)
    client = make_client(
        baseline=_BASELINE,
        detections={"detections": [_identified("a", "American Robin", now - timedelta(minutes=5))]},
    )
    coord = make_coordinator(hass, client=client)
    await coord._async_update_data()
    assert client.get_raw_detections.await_args.kwargs["stop_at_ids"] is None

    await coord._async_update_data()
    assert client.get_raw_detections.await_args.kwargs["stop_at_ids"] == {"a"}


async def test_overlapping_poll_merges_new_detections_and_drops_old_ones(hass) -> None:
    now = datetime.now(UTC)
    robin = _identified("a", "American Robin", now - timedelta(minutes=30))
    stale = _identified("old", "Barred Owl", now - timedelta(hours=23, minutes=55))
    client = make_client(baseline=_BASELINE, detections={"detections": [robin, stale]})
    coord = make_coordinator(hass, client=client)
    await coord._async_update_data()

    jay = _identified("b", "Blue Jay", now - timedelta(minutes=1))
    client.get_raw_detections.return_value = {
        "detections": [jay, robin], "truncated": False, "overlapped": True,
    }
    data = await coord._async_update_data()
    assert _species_24h(data) == {"American Robin", "Blue Jay", "Barred Owl"}
    assert [d["id"] for d in coord._detection_window] == ["b", "a", "old"]

    # Ten minutes later the stale owl has left the 24-hour window.
    with freeze_time(now + timedelta(minutes=10)):
        data = await coord._async_update_data()
    assert _species_24h(data) == {"American Robin", "Blue Jay"}


async def test_poll_without_overlap_replaces_the_cached_window(hass) -> None:
    now = datetime.now(UTC)
    client = make_client(
        baseline=_BASELINE,
        detections={"detections": [_identified("a", "American Robin", now - timedelta(hours=2))]},
    )
    coord = make_coordinator(hass, client=client)
    await coord._async_update_data()

    client.get_raw_detections.return_value = {
        "detections": [_identified("z", "Blue Jay", now - timedelta(minutes=1))],
        "truncated": False,
        "overlapped": False,
    }
    data = await coord._async_update_data()
    assert _species_24h(data) == {"Blue Jay"}


async def test_failed_poll_keeps_the_cached_window(hass: HomeAssistant) -> None:
    now = datetime.now(UTC)
    client = make_client(
        baseline=_BASELINE,
        detections={"detections": [_identified("a", "American Robin", now - timedelta(minutes=5))]},
    )
    coord = make_coordinator(hass, client=client)
    await coord._async_update_data()

    client.get_raw_detections.side_effect = BirdWeatherError("unavailable")
    with pytest.raises(UpdateFailed):
        await coord._async_update_data()
    client.get_raw_detections.side_effect = None
    await coord._async_update_data()
    assert client.get_raw_detections.await_args.kwargs["stop_at_ids"] == {"a"}


async def test_changing_the_confidence_filter_uses_the_unfiltered_window(hass) -> None:
    from custom_components.birdweather.const import CONF_FEED_MIN_CONFIDENCE

    now = datetime.now(UTC)
    events = [
        _identified("a", "American Robin", now - timedelta(minutes=5), confidence=0.95),
        _identified("b", "Blue Jay", now - timedelta(minutes=6), confidence=0.4),
    ]
    client = make_client(
        baseline=_BASELINE, detections={"detections": events, "truncated": False}
    )
    coord = make_coordinator(hass, client=client, options={CONF_FEED_MIN_CONFIDENCE: 80})
    data = await coord._async_update_data()
    assert _species_24h(data) == {"American Robin"}
    assert [d["id"] for d in coord._detection_window] == ["a", "b"]

    hass.config_entries.async_update_entry(
        coord.config_entry, options={CONF_FEED_MIN_CONFIDENCE: 0}
    )
    client.get_raw_detections.return_value = {
        "detections": list(events), "truncated": False, "overlapped": True,
    }
    data = await coord._async_update_data()
    assert _species_24h(data) == {"American Robin", "Blue Jay"}

    hass.config_entries.async_update_entry(
        coord.config_entry, options={CONF_FEED_MIN_CONFIDENCE: 80}
    )
    data = await coord._async_update_data()
    assert _species_24h(data) == {"American Robin"}


# ---- daily time zone re-check ------------------------------------------------ #


async def test_valid_station_timezone_is_not_rechecked_the_next_day(hass: HomeAssistant) -> None:
    client = make_client(baseline=_BASELINE, timezone="Europe/Berlin")
    coord = make_coordinator(hass, client=client)
    with freeze_time("2026-12-12 12:00:00"):
        await coord._async_update_data()
    with freeze_time("2026-12-14 12:00:00"):
        await coord._async_update_data()
    assert client.get_station_timezone.await_count == 1


async def test_missing_station_timezone_is_rechecked_once_per_local_day(hass: HomeAssistant) -> None:
    client = make_client(baseline=_BASELINE, timezone=None)
    coord = make_coordinator(hass, client=client)
    with freeze_time("2026-12-12 18:00:00"):  # 10:00 in US/Pacific
        await coord._async_update_data()
        await coord._async_update_data()
    assert client.get_station_timezone.await_count == 1

    # Next UTC day, but still the same day in US/Pacific.
    with freeze_time("2026-12-13 03:00:00"):
        await coord._async_update_data()
    assert client.get_station_timezone.await_count == 1

    with freeze_time("2026-12-13 18:00:00"):
        await coord._async_update_data()
        await coord._async_update_data()
    assert client.get_station_timezone.await_count == 2


async def test_empty_station_timezone_is_rechecked_the_next_local_day(hass: HomeAssistant) -> None:
    client = make_client(baseline=_BASELINE, timezone="")
    coord = make_coordinator(hass, client=client)
    with freeze_time("2026-12-12 18:00:00"):
        await coord._async_update_data()
    with freeze_time("2026-12-13 18:00:00"):
        await coord._async_update_data()
    assert client.get_station_timezone.await_count == 2


async def test_invalid_station_timezone_is_rechecked_the_next_local_day(hass: HomeAssistant, caplog) -> None:
    client = make_client(baseline=_BASELINE, timezone="Mars/Olympus_Mons")
    coord = make_coordinator(hass, client=client)
    with caplog.at_level(logging.WARNING):
        with freeze_time("2026-12-12 18:00:00"):
            await coord._async_update_data()
        with freeze_time("2026-12-13 18:00:00"):
            await coord._async_update_data()
    assert client.get_station_timezone.await_count == 2
    assert sum("Mars/Olympus_Mons" in r.getMessage() for r in caplog.records) == 1


async def test_zone_fixed_by_birdweather_is_picked_up_the_next_local_day(hass: HomeAssistant) -> None:
    client = make_client(baseline=_BASELINE, timezone="")
    coord = make_coordinator(hass, client=client)
    with freeze_time("2026-12-12 18:00:00"):
        await coord._async_update_data()
    assert coord.station_timezone is None

    client.get_station_timezone.return_value = "Pacific/Auckland"
    with freeze_time("2026-12-12 20:00:00"):
        await coord._async_update_data()
    assert coord.station_timezone is None  # same local day: not asked again

    with freeze_time("2026-12-13 20:00:00"):  # 09:00 on the 14th in Auckland
        await coord._async_update_data()
    assert coord.station_timezone == "Pacific/Auckland"
    assert coord.station_tzinfo == ZoneInfo("Pacific/Auckland")
    assert coord.baseline_fetched_date.isoformat() == "2026-12-14"


async def test_failed_timezone_lookup_is_retried_on_the_next_poll_same_day(hass: HomeAssistant) -> None:
    client = make_client(baseline=_BASELINE)
    client.get_station_timezone.side_effect = [BirdWeatherError("unavailable"), None]
    coord = make_coordinator(hass, client=client)
    with freeze_time("2026-12-12 18:00:00"):
        await coord._async_update_data()
        await coord._async_update_data()
        await coord._async_update_data()
    assert client.get_station_timezone.await_count == 2


# ---- the resolved zone and its change counter -------------------------------- #


async def test_station_tzinfo_is_the_resolved_zone(hass: HomeAssistant) -> None:
    client = make_client(baseline=_BASELINE, timezone="Pacific/Auckland")
    coord = make_coordinator(hass, client=client)
    assert coord.station_timezone_generation == 0
    await coord._async_update_data()
    assert coord.station_tzinfo == ZoneInfo("Pacific/Auckland")
    assert coord.station_timezone_generation == 1

    await coord._async_update_data()
    assert coord.station_timezone_generation == 1


async def test_station_tzinfo_falls_back_to_home_assistant(hass: HomeAssistant, ha_default_zone) -> None:
    ha_default_zone("Australia/Sydney")
    client = make_client(baseline=_BASELINE, timezone=None)
    coord = make_coordinator(hass, client=client)
    await coord._async_update_data()
    assert coord.station_tzinfo == ZoneInfo("Australia/Sydney")
    assert coord.station_timezone is None
    assert coord.station_timezone_generation == 1


async def test_generation_changes_when_the_zone_is_fixed_later(hass: HomeAssistant) -> None:
    client = make_client(baseline=_BASELINE, timezone=None)
    coord = make_coordinator(hass, client=client)
    with freeze_time("2026-12-12 18:00:00"):
        await coord._async_update_data()
    before = coord.station_timezone_generation
    fallback = coord.station_tzinfo

    client.get_station_timezone.return_value = "Asia/Tokyo"
    with freeze_time("2026-12-13 18:00:00"):
        await coord._async_update_data()
    assert coord.station_tzinfo == ZoneInfo("Asia/Tokyo") != fallback
    assert coord.station_timezone_generation == before + 1


# ---- "today" in tests follows the resolved zone, not UTC --------------------- #


async def test_day_boundaries_follow_the_fallback_zone_when_utc_is_a_day_ahead(
    hass: HomeAssistant,
    freezer,
) -> None:
    # 05:30 UTC is still the previous evening in US/Pacific, Home Assistant's
    # zone in the test harness and the fallback when the station has no zone.
    freezer.move_to("2026-12-18 05:30:00+00:00")
    fallback_today = datetime.now(dt_util.get_default_time_zone()).date()
    assert fallback_today.isoformat() == "2026-12-17"
    assert datetime.now(UTC).date().isoformat() == "2026-12-18"

    client = make_client(baseline=_BASELINE, detections={"detections": []})
    coord = make_coordinator(hass, client=client, options={"new_species_window_days": 7})
    data = await coord._async_update_data()

    assert data["recent_detections"] == []
    assert coord.baseline_fetched_date == fallback_today
    kwargs = client.get_overview.await_args.kwargs
    assert kwargs["today"] == fallback_today
    assert kwargs["new_species_cutoff"] == fallback_today - timedelta(days=7)


async def test_history_seed_asks_for_the_fallback_zone_day_when_utc_is_ahead(
    hass: HomeAssistant,
    freezer,
) -> None:
    freezer.move_to("2026-12-18 05:30:00+00:00")
    client = make_client(
        baseline=_BASELINE, detections={"detections": []}, known_species=["Barred Owl"]
    )
    coord = make_coordinator(hass, client=client)
    await coord._async_update_data()

    client.get_known_species.assert_awaited_once()
    assert client.get_known_species.await_args.kwargs == {
        "today": datetime.now(dt_util.get_default_time_zone()).date()
    }
    assert client.get_known_species.await_args.kwargs["today"].isoformat() == "2026-12-17"


async def test_statistics_backfill_gets_the_station_timezone(hass: HomeAssistant) -> None:
    from unittest.mock import patch

    client = make_client(baseline=_BASELINE, timezone="Pacific/Auckland")
    client.get_overview.return_value = {"history_earliest": "2026-01-01T00:00:00Z"}
    coord = make_coordinator(hass, client=client)
    coord.hass = SimpleNamespace(config=SimpleNamespace(components={"recorder"}))
    with patch(
        "custom_components.birdweather.coordinator.async_import_history_statistics",
        new_callable=AsyncMock,
    ) as backfill:
        await coord._async_update_data()

    backfill.assert_awaited_once()
    assert backfill.await_args.args[-1] == "Pacific/Auckland"


# ---- the truncation flag across incremental polls ---------------------------- #


async def test_truncated_flag_stays_while_the_missing_tail_is_in_the_window(hass: HomeAssistant, freezer) -> None:
    freezer.move_to("2026-12-18 12:00:00+00:00")
    now = datetime.now(UTC)
    # The full fetch hit the safety limit; its oldest detection is 20 hours old,
    # so older detections of the window are missing.
    oldest = _identified("old", "Barred Owl", now - timedelta(hours=20))
    newest = _identified("a", "American Robin", now - timedelta(minutes=5))
    client = make_client(
        baseline=_BASELINE, detections={"detections": [newest, oldest], "truncated": True}
    )
    coord = make_coordinator(hass, client=client)
    assert (await coord._async_update_data())["detections_truncated"] is True

    freezer.move_to("2026-12-18 13:00:00+00:00")  # cutoff 11:00 on the 17th, tail still inside
    client.get_raw_detections.return_value = {
        "detections": [newest, oldest], "truncated": False, "overlapped": True,
    }
    assert (await coord._async_update_data())["detections_truncated"] is True


async def test_truncated_flag_clears_once_the_missing_tail_ages_out(hass: HomeAssistant, freezer) -> None:
    freezer.move_to("2026-12-18 12:00:00+00:00")
    now = datetime.now(UTC)
    oldest = _identified("old", "Barred Owl", now - timedelta(hours=20))  # 16:00 on the 17th
    newest = _identified("a", "American Robin", now - timedelta(minutes=5))
    client = make_client(
        baseline=_BASELINE, detections={"detections": [newest, oldest], "truncated": True}
    )
    coord = make_coordinator(hass, client=client)
    assert (await coord._async_update_data())["detections_truncated"] is True

    freezer.move_to("2026-12-18 16:00:00+00:00")  # cutoff reaches 16:00 on the 17th
    client.get_raw_detections.return_value = {
        "detections": [newest], "truncated": False, "overlapped": True,
    }
    assert (await coord._async_update_data())["detections_truncated"] is False
    assert coord._detections_truncated_before is None


async def test_incremental_poll_that_hits_the_safety_limit_marks_truncated(hass, freezer) -> None:
    freezer.move_to("2026-12-18 12:00:00+00:00")
    now = datetime.now(UTC)
    held = _identified("a", "American Robin", now - timedelta(hours=2))
    client = make_client(
        baseline=_BASELINE, detections={"detections": [held], "truncated": False}
    )
    coord = make_coordinator(hass, client=client)
    assert (await coord._async_update_data())["detections_truncated"] is False

    # A burst of new detections: paging reaches the safety limit without
    # meeting a held detection, so the oldest part of the window is missing.
    burst = [
        _identified(f"n{i}", "Blue Jay", now - timedelta(minutes=i + 1))
        for i in range(5)
    ]
    client.get_raw_detections.return_value = {
        "detections": burst, "truncated": True, "overlapped": False,
    }
    assert (await coord._async_update_data())["detections_truncated"] is True
    assert coord._detections_truncated_before == now - timedelta(minutes=5)


async def test_untruncated_full_fetch_clears_the_truncated_flag(hass: HomeAssistant, freezer) -> None:
    freezer.move_to("2026-12-18 12:00:00+00:00")
    now = datetime.now(UTC)
    held = _identified("a", "American Robin", now - timedelta(hours=2))
    client = make_client(
        baseline=_BASELINE, detections={"detections": [held], "truncated": True}
    )
    coord = make_coordinator(hass, client=client)
    assert (await coord._async_update_data())["detections_truncated"] is True

    client.get_raw_detections.return_value = {
        "detections": [held], "truncated": False, "overlapped": False,
    }
    assert (await coord._async_update_data())["detections_truncated"] is False
