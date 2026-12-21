"""Long-term-statistics backfill for the BirdWeather integration.

Imports the station's true daily history into Home Assistant's recorder
statistics: detections/day (a cumulative `sum` → the Statistics card shows totals
per day/week/month) and species richness/day (a daily `mean`). Kept out of the
coordinator so the recorder imports stay isolated and lazy.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import TYPE_CHECKING, Any

from homeassistant.core import HomeAssistant, callback

from .const import DOMAIN

if TYPE_CHECKING:
    from homeassistant.components.recorder.models import StatisticMetaData

    from .client import BirdWeatherSource


def _detections_statistic_id(station_id: str) -> str:
    return f"{DOMAIN}:station_{station_id}_daily_detections"


def _species_statistic_id(station_id: str) -> str:
    return f"{DOMAIN}:station_{station_id}_daily_species"


def _metadata(**fields: Any) -> StatisticMetaData:
    """StatisticMetaData with only the keys this Home Assistant's recorder takes.

    `unit_class` is required on current versions (leaving it out warns and
    breaks in 2026.11), but the recorder in 2025.4, the oldest supported,
    rejects it and drops the whole import.
    """
    from homeassistant.components.recorder.models import (  # noqa: PLC0415
        StatisticMetaData,
    )

    keys = StatisticMetaData.__required_keys__ | StatisticMetaData.__optional_keys__
    return StatisticMetaData(**{k: v for k, v in fields.items() if k in keys})


@callback
def async_clear_history_statistics(hass: HomeAssistant, station_id: str) -> None:
    """Delete a station's long-term statistics, if the recorder is running.

    Called when the entry is removed. Re-adding the station imports its whole
    history again on the first poll.
    """
    if "recorder" not in hass.config.components:
        return
    from homeassistant.components.recorder import get_instance  # noqa: PLC0415

    get_instance(hass).async_clear_statistics(
        [_detections_statistic_id(station_id), _species_statistic_id(station_id)]
    )


async def async_import_history_statistics(
    hass: HomeAssistant,
    client: BirdWeatherSource,
    station_id: str,
    device_name: str,
    today: date,
    earliest_iso: str,
    timezone: str | None = None,
) -> None:
    """Backfill HA long-term statistics with the station's true daily history
    from its first recorded day to today: detection totals (a cumulative `sum`)
    and species richness (a daily `mean`). Re-runs daily and is idempotent on
    (statistic_id, day), so it fills yesterday and corrects late data.

    The whole history is imported every day on purpose: that corrects late
    data on any day and keeps the cumulative sum right without tracked state,
    and at one point per day even a multi-year history is a few thousand rows,
    so an incremental import (get_last_statistics) would save nothing."""
    # Lazy imports: only pull in recorder internals when actually backfilling.
    from homeassistant.components.recorder.models import (  # noqa: PLC0415
        StatisticData,
        StatisticMeanType,
    )
    from homeassistant.components.recorder.statistics import (  # noqa: PLC0415
        async_add_external_statistics,
    )
    from homeassistant.util import dt as dt_util  # noqa: PLC0415

    try:
        earliest = datetime.fromisoformat(earliest_iso).date()
    except (TypeError, ValueError):
        return
    history = await client.get_daily_history(
        station_id, earliest, today, timezone=timezone
    )
    if not history:
        return

    det_stats: list[StatisticData] = []
    sp_stats: list[StatisticData] = []
    cumulative = 0.0
    for row in sorted(history, key=lambda r: r["date"]):
        try:
            day = date.fromisoformat(row["date"])
        except (TypeError, ValueError):
            continue
        start = dt_util.start_of_local_day(day)  # local midnight, hour-aligned
        cumulative += row["total"]
        det_stats.append(
            StatisticData(start=start, state=float(row["total"]), sum=cumulative)
        )
        species = float(row["species"])
        sp_stats.append(
            StatisticData(start=start, mean=species, min=species, max=species)
        )
    if not det_stats:
        return

    async_add_external_statistics(
        hass,
        _metadata(
            has_sum=True,
            mean_type=StatisticMeanType.NONE,
            name=f"{device_name} daily detections",
            source=DOMAIN,
            statistic_id=_detections_statistic_id(station_id),
            unit_of_measurement="detections",
            unit_class=None,
        ),
        det_stats,
    )
    async_add_external_statistics(
        hass,
        _metadata(
            has_sum=False,
            mean_type=StatisticMeanType.ARITHMETIC,
            name=f"{device_name} daily species",
            source=DOMAIN,
            statistic_id=_species_statistic_id(station_id),
            unit_of_measurement="species",
            unit_class=None,
        ),
        sp_stats,
    )
