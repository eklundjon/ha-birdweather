"""The blueprints have to stay in step with the device triggers they use."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers.template import Template
from homeassistant.util.yaml import load_yaml_dict

from custom_components.birdweather.const import BAT_TRIGGER_TYPES, TRIGGER_TYPES

BLUEPRINTS = Path(__file__).parent.parent / "blueprints" / "automation" / "birdweather"
_NOTIFICATIONS = sorted(BLUEPRINTS.glob("*_notification.yaml"))


def test_there_is_a_notification_blueprint_for_every_species_trigger() -> None:
    assert {p.name for p in _NOTIFICATIONS} == {
        f"{trigger_type}_notification.yaml" for trigger_type in TRIGGER_TYPES
    }


@pytest.mark.parametrize("path", _NOTIFICATIONS, ids=lambda p: p.name)
def test_notification_blueprint_uses_its_own_trigger(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    trigger_type = path.name.removesuffix("_notification.yaml")
    assert trigger_type in TRIGGER_TYPES + BAT_TRIGGER_TYPES
    assert re.search(rf"^    type: {trigger_type}$", text, re.MULTILINE)
    assert f"blob/main/blueprints/automation/birdweather/{path.name}" in text


def test_play_the_call_blueprint_only_offers_real_triggers() -> None:
    text = (BLUEPRINTS / "play_call_on_media_player.yaml").read_text(encoding="utf-8")
    offered = re.findall(r"^\s+value: (\w+)$", text, re.MULTILINE)
    assert offered
    assert set(offered) <= set(TRIGGER_TYPES + BAT_TRIGGER_TYPES)


def _load(path: Path) -> dict[str, Any]:
    """Parse a blueprint the way Home Assistant does (`!input` included)."""
    return load_yaml_dict(path)


@pytest.mark.parametrize("path", _NOTIFICATIONS, ids=lambda p: p.name)
def test_notification_blueprint_queues_runs(path: Path) -> None:
    """Several events of one type can fire in one poll, so runs are queued
    instead of dropped (single mode drops all but the first)."""
    assert _load(path)["mode"] == "queued"


@pytest.mark.parametrize("path", _NOTIFICATIONS, ids=lambda p: p.name)
def test_notification_blueprint_has_a_plain_title(path: Path) -> None:
    title = _load(path)["blueprint"]["input"]["notification_title"]["default"]
    assert title.isascii(), title


def test_play_the_call_blueprint_lets_the_first_clip_finish() -> None:
    """play_media returns once playback starts, so a queued run would cut the
    clip off; overlapping events are dropped without a warning instead."""
    config = _load(BLUEPRINTS / "play_call_on_media_player.yaml")
    assert config["mode"] == "single"
    assert config["max_exceeded"] == "silent"


def _none_values(value: Any) -> list[Any]:
    if isinstance(value, dict):
        return [v for item in value.values() for v in _none_values(item)]
    if isinstance(value, list):
        return [v for item in value for v in _none_values(item)]
    return [value] if value is None else []


def _render_data(hass: HomeAssistant, path: Path, variables: dict[str, Any]) -> Any:
    """Render the notify action's `data` template."""
    action = _load(path)["actions"][0]
    return Template(action["data"], hass).async_render(variables)


_CLIP = "https://media.example/sound.flac"
_PHOTO = "https://media.example/bird.jpg"


@pytest.mark.parametrize("path", _NOTIFICATIONS, ids=lambda p: p.name)
@pytest.mark.parametrize(
    ("image_url", "audio_url"),
    [(_PHOTO, _CLIP), (_PHOTO, None), (None, _CLIP), (None, None)],
    ids=["photo+clip", "photo", "clip", "neither"],
)
async def test_notification_data_has_no_null_fields(
    hass: HomeAssistant, path: Path, image_url: str | None, audio_url: str | None
) -> None:
    """The mobile app gets no `None` values, e.g. `image` with no photo."""
    variables = dict.fromkeys(("ebird_url", "wikipedia_url"))
    variables |= {"image_url": image_url, "audio_url": audio_url}
    data = _render_data(hass, path, variables)
    assert isinstance(data, dict)
    assert _none_values(data) == []
    if image_url:
        assert data["image"] == image_url
    else:
        assert "image" not in data


@pytest.mark.parametrize(
    ("image_url", "audio_url", "expected"),
    [
        (_PHOTO, _CLIP, {
            "image": _PHOTO, "attachment": {"url": _CLIP, "content-type": "audio/flac"},
        }),
        (_PHOTO, None, {"image": _PHOTO, "attachment": {"url": _PHOTO}}),
        (None, _CLIP, {"attachment": {"url": _CLIP, "content-type": "audio/flac"}}),
        (None, None, {}),
    ],
    ids=["photo+clip", "photo", "clip", "neither"],
)
async def test_unusual_visitor_attaches_the_clip_over_the_photo(
    hass: HomeAssistant, image_url: str | None, audio_url: str | None, expected: dict
) -> None:
    data = _render_data(
        hass,
        BLUEPRINTS / "unusual_visitor_notification.yaml",
        {"image_url": image_url, "audio_url": audio_url},
    )
    assert data == expected
