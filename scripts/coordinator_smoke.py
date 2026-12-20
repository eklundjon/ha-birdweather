"""Drive the real BirdWeatherCoordinator against the live API, to confirm the
full pipeline produces a complete sensor data dict.

    python scripts/coordinator_smoke.py [station_id]

Run it with .venv-test or .venv-min: it needs the HA test package
(pytest-homeassistant or PHACC), not just Home Assistant.

The coordinator is built with its real __init__ (and its real client), on a
test Home Assistant from the HA test package with storage mocked, so nothing
is written. It runs the real startup (_async_setup: stores, client choice)
and then one poll, with bat support on.
"""

import asyncio
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

from aiohttp.resolver import ThreadedResolver

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from custom_components.birdweather.const import CONF_BAT_SUPPORT  # noqa: E402
from custom_components.birdweather.coordinator import (  # noqa: E402
    BirdWeatherCoordinator,
)
from tests.coordinator_helpers import add_entry  # noqa: E402
from tests.ha_compat import async_test_home_assistant, mock_storage  # noqa: E402


async def main(station_id: str) -> None:
    # The client session HA hands the coordinator wants an mDNS resolver, which
    # needs HA's network integration; the test plugin swaps it out the same way.
    with (
        tempfile.TemporaryDirectory() as config_dir,
        mock_storage(),
        patch(
            "homeassistant.helpers.aiohttp_client._async_make_resolver",
            return_value=ThreadedResolver(),
        ),
    ):
        async with async_test_home_assistant(config_dir=config_dir) as hass:
            # Bat support on, to exercise the bat feed against the live station too.
            entry = add_entry(
                hass, station_id=station_id, data={CONF_BAT_SUPPORT: True}
            )
            coord = BirdWeatherCoordinator(hass, entry)
            await coord._async_setup()
            data = await coord._async_update_data()

    print("data keys:", list(data.keys()))
    print()

    def head(key):
        v = data.get(key)
        if isinstance(v, list):
            return f"[{len(v)}]" + (f" top={v[0].get('species')!r}" if v else "")
        if isinstance(v, dict):
            return f"{v.get('species')!r}"
        return repr(v)

    for k in ("recent_detections", "last_detection", "detections_24h",
              "daily_top_species", "notable_detection", "new_detection",
              "lifetime_species_count", "yearly_top_species", "rarest_species"):
        print(f"  {k:22} -> {head(k)}")

    print("\nnative-overview sensors:")
    for k in ("today_total", "typical_daily_count", "new_species_window",
              "history_earliest", "today_top"):
        print(f"  {k:22} -> {head(k)}")

    print("\nbat sensors:")
    for k in ("last_bird_detection", "last_bat_detection", "bat_today_total", "bats_today"):
        print(f"  {k:22} -> {head(k)}")
    bat = data.get("last_bat_detection") or {}
    if bat:
        print("  last bat:", {f: bat.get(f) for f in (
            "behavior", "behavior_code", "behavior_confidence", "ebird_url",
            "wikipedia_url", "birdweather_url", "audio_url", "image_url")})

    ld = data.get("last_detection") or {}
    print("\nlast_detection record:")
    for f in ("species", "scientific_name", "sp_code", "alpha", "alpha6",
              "ebird_url", "wikipedia_url", "allaboutbirds_url", "macaulay_url",
              "birdweather_url", "image_url", "audio_url",
              "confidence", "confidence_band", "last_seen", "rarity_score",
              "image_credit", "image_credit_url", "image_license", "image_license_url"):
        print(f"  {f:18} {ld.get(f)!r}")

    for key in ("daily_top_species", "yearly_top_species", "rarest_species"):
        lst = data.get(key) or []
        if lst:
            r = lst[0]
            print(f"\n{key}[0] attribution: {r.get('species')!r} -> "
                  f"credit={r.get('image_credit')!r} license={r.get('image_license')!r} "
                  f"credit_url={'yes' if r.get('image_credit_url') else None} "
                  f"license_url={'yes' if r.get('image_license_url') else None}")

    print("\nDiel activity:")
    hourly = data.get("hourly_activity")
    print(f"  peak_activity_hour -> {data.get('peak_activity_hour')!r}")
    print(f"  hourly_activity    -> {hourly}")
    ld = data.get("last_detection") or {}
    if ld.get("hourly"):
        print(f"  {ld.get('species')!r} hourly -> {ld.get('hourly')}")

    sensors = data.get("sensors") or {}
    print("\nPUC hardware sensors:")
    if not any(sensors.values()):
        print("  (none — not a PUC, or no hardware reported)")
    for suite in ("environment", "light", "system"):
        reading = sensors.get(suite)
        if reading:
            fields = {k: v for k, v in reading.items() if k != "timestamp"}
            print(f"  {suite:12} {fields}")


if __name__ == "__main__":
    station = sys.argv[1] if len(sys.argv) > 1 else "20184"
    asyncio.run(main(station))
