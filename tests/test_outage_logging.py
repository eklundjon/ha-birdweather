"""A best-effort fetch that keeps failing warns once, not on every poll."""

from __future__ import annotations

import logging

import pytest
from homeassistant.core import HomeAssistant

from custom_components.birdweather.client import BirdWeatherError

from .coordinator_helpers import make_client, make_coordinator


def _records(caplog: pytest.LogCaptureFixture, level: int, text: str) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno == level and text in r.getMessage()]


async def test_failing_side_fetches_warn_once_and_log_the_recovery(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    client = make_client()
    coordinator = make_coordinator(hass, client=client)
    client.get_time_of_day.side_effect = BirdWeatherError("transport error: timed out")
    client.get_overview.side_effect = BirdWeatherError("transport error: timed out")
    caplog.set_level(logging.DEBUG, logger="custom_components.birdweather")

    for _ in range(3):
        await coordinator._async_update_data()

    for what in ("time-of-day activity", "station overview"):
        assert len(_records(caplog, logging.WARNING, f"Could not fetch {what}")) == 1
        assert len(_records(caplog, logging.DEBUG, f"Still could not fetch {what}")) == 2
    # The once-a-day fetch was retried on every poll, not given up for the day.
    assert client.get_time_of_day.await_count == 3

    client.get_time_of_day.side_effect = None
    client.get_overview.side_effect = None
    await coordinator._async_update_data()
    await coordinator._async_update_data()
    for what in ("time-of-day activity", "station overview"):
        assert len(_records(caplog, logging.INFO, f"Fetched {what} again")) == 1

    # A later outage warns again.
    client.get_overview.side_effect = BirdWeatherError("transport error: timed out")
    await coordinator._async_update_data()
    assert len(_records(caplog, logging.WARNING, "Could not fetch station overview")) == 2


async def test_a_fetch_that_never_failed_logs_no_recovery(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    coordinator = make_coordinator(hass, client=make_client())
    caplog.set_level(logging.INFO, logger="custom_components.birdweather")
    await coordinator._async_update_data()
    assert not _records(caplog, logging.INFO, "again")
