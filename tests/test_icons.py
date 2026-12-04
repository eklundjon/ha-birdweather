"""icons.json has to stay in step with the entities' translation keys."""

from __future__ import annotations

import json
from pathlib import Path

# Sensors whose device class supplies the icon.
_DEVICE_CLASS_SENSORS = {
    # The PUC's environment and system readings: the device class picks the icon.
    "env_aqi",
    "env_humidity",
    "env_pressure",
    "env_sound_pressure",
    "env_temperature",
    "env_voc",
    "sys_battery_voltage",
    "sys_wifi_rssi",
}

PKG = Path(__file__).parent.parent / "custom_components" / "birdweather"


def _load(name: str) -> dict:
    return json.loads((PKG / name).read_text(encoding="utf-8"))


def test_every_icon_belongs_to_a_translated_entity() -> None:
    icons = _load("icons.json")["entity"]
    strings = _load("strings.json")["entity"]
    for platform, keys in icons.items():
        for key, icon in keys.items():
            assert key in strings[platform], f"{platform}.{key} has no translation"
            assert icon["default"].startswith("mdi:"), f"{platform}.{key}"


def test_every_sensor_has_an_icon() -> None:
    """A sensor without a device class needs one, or the frontend shows a generic eye."""
    icons = _load("icons.json")["entity"]["sensor"]
    missing = set(_load("strings.json")["entity"]["sensor"]) - set(icons)
    assert missing <= _DEVICE_CLASS_SENSORS, sorted(missing - _DEVICE_CLASS_SENSORS)
