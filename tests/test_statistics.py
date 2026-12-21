"""Tests for the long-term-statistics backfill."""

from __future__ import annotations

import asyncio
from datetime import date
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.core import HomeAssistant

from custom_components.birdweather.statistics import (
    async_clear_history_statistics,
    async_import_history_statistics,
)

_ADD = "homeassistant.components.recorder.statistics.async_add_external_statistics"


async def test_builds_cumulative_sum_and_daily_mean(hass: HomeAssistant) -> None:
    client = AsyncMock()
    client.get_daily_history = AsyncMock(return_value=[
        {"date": "2026-06-02", "total": 5, "species": 2},   # out of order on purpose
        {"date": "2026-06-01", "total": 10, "species": 3},
    ])
    with patch(_ADD) as add:
        await async_import_history_statistics(
            hass, client, "12345", "Backyard",
            date(2026, 6, 2), "2026-06-01T00:00:00-05:00",
        )

    assert add.call_count == 2
    det_meta, det_stats = add.call_args_list[0].args[1], add.call_args_list[0].args[2]
    sp_meta, sp_stats = add.call_args_list[1].args[1], add.call_args_list[1].args[2]

    # Detections: a cumulative sum, oldest day first.
    assert det_meta["statistic_id"] == "birdweather:station_12345_daily_detections"
    assert det_meta["has_sum"] is True
    assert [s["state"] for s in det_stats] == [10.0, 5.0]
    assert [s["sum"] for s in det_stats] == [10.0, 15.0]

    # Species richness: a daily mean.
    assert sp_meta["statistic_id"] == "birdweather:station_12345_daily_species"
    assert [s["mean"] for s in sp_stats] == [3.0, 2.0]


async def test_bad_earliest_is_noop(hass: HomeAssistant) -> None:
    client = AsyncMock()
    client.get_daily_history = AsyncMock()
    with patch(_ADD) as add:
        await async_import_history_statistics(
            hass, client, "1", "X", date(2026, 6, 2), "not-a-date"
        )
    add.assert_not_called()
    client.get_daily_history.assert_not_awaited()  # bails before any fetch


async def test_empty_history_is_noop(hass: HomeAssistant) -> None:
    client = AsyncMock()
    client.get_daily_history = AsyncMock(return_value=[])
    with patch(_ADD) as add:
        await async_import_history_statistics(
            hass, client, "1", "X", date(2026, 6, 2), "2026-06-01T00:00:00Z"
        )
    add.assert_not_called()


async def test_backfill_passes_the_timezone_to_daily_history(hass: HomeAssistant) -> None:
    client = AsyncMock()
    client.get_daily_history = AsyncMock(return_value=[])
    with patch(_ADD):
        await async_import_history_statistics(
            hass, client, "1", "X", date(2026, 6, 2), "2026-06-01T00:00:00Z",
            "Pacific/Auckland",
        )
    client.get_daily_history.assert_awaited_once_with(
        "1", date(2026, 6, 1), date(2026, 6, 2), timezone="Pacific/Auckland"
    )


async def _drain(recorder) -> None:
    """Wait until the recorder has run every task queued so far.

    Its own async_block_till_done can return while the thread is still running
    a task it has taken off the queue, so queue an empty clear behind them and
    wait for that to finish.
    """
    done = asyncio.Event()
    loop = asyncio.get_running_loop()
    recorder.async_clear_statistics([], on_done=lambda: loop.call_soon_threadsafe(done.set))
    await done.wait()


@pytest.fixture
def mock_recorder_before_hass(async_test_recorder) -> None:
    """Prepare the recorder's database before `hass` exists, as recorder_mock
    needs (the suite's autouse fixtures would otherwise set up `hass` first)."""


async def test_clear_deletes_only_this_stations_statistics(
    recorder_mock, hass: HomeAssistant
) -> None:
    """Against a real recorder: the clear removes the station's two statistics
    and leaves another station's."""
    from homeassistant.components.recorder.statistics import (  # noqa: PLC0415
        list_statistic_ids,
    )

    client = AsyncMock()
    client.get_daily_history = AsyncMock(
        return_value=[{"date": "2026-06-01", "total": 10, "species": 3}]
    )
    for station in ("12345", "999"):
        await async_import_history_statistics(
            hass, client, station, "Backyard", date(2026, 6, 1), "2026-06-01T00:00:00Z"
        )
    await _drain(recorder_mock)

    async def _ids() -> set[str]:
        rows = await recorder_mock.async_add_executor_job(list_statistic_ids, hass)
        return {row["statistic_id"] for row in rows}

    assert await _ids() == {
        "birdweather:station_12345_daily_detections",
        "birdweather:station_12345_daily_species",
        "birdweather:station_999_daily_detections",
        "birdweather:station_999_daily_species",
    }

    async_clear_history_statistics(hass, "12345")
    await _drain(recorder_mock)
    assert await _ids() == {
        "birdweather:station_999_daily_detections",
        "birdweather:station_999_daily_species",
    }


def test_clear_without_recorder_is_a_noop(hass: HomeAssistant) -> None:
    assert "recorder" not in hass.config.components
    async_clear_history_statistics(hass, "12345")
