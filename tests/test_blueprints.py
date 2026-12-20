"""The blueprints have to stay in step with the device triggers they use."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers.template import Template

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


@pytest.mark.parametrize("path", sorted(BLUEPRINTS.glob("*.yaml")), ids=lambda p: p.name)
def test_blueprint_queues_runs(path: Path) -> None:
    """Several events can fire in one poll, so runs are queued instead of
    dropped."""
    text = path.read_text(encoding="utf-8")
    assert re.search(r"^mode: queued$", text, re.MULTILINE)


@pytest.mark.parametrize("path", _NOTIFICATIONS, ids=lambda p: p.name)
def test_notification_title_is_plain_text(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    title = re.search(
        r"^    notification_title:\n(?:      .*\n)*?      default: (.*)$", text, re.MULTILINE
    ).group(1)
    assert title.isascii(), title


def _data_template(path: Path) -> str:
    """The notify action's `data: >` block, unindented."""
    text = path.read_text(encoding="utf-8")
    block = re.search(r"^    data: >\n((?:      .*\n?)+)", text, re.MULTILINE).group(1)
    return "\n".join(line.removeprefix("      ") for line in block.splitlines())


_CLIP = "https://media.example/sound.flac"
_PHOTO = "https://media.example/bird.jpg"


@pytest.mark.parametrize(
    ("audio_url", "image_url", "expected"),
    [
        (_CLIP, _PHOTO, {
            "image": _PHOTO, "attachment": {"url": _CLIP, "content-type": "audio/flac"},
        }),
        (_CLIP, None, {"attachment": {"url": _CLIP, "content-type": "audio/flac"}}),
        (None, _PHOTO, {"image": _PHOTO, "attachment": {"url": _PHOTO}}),
        (None, None, {}),
    ],
)
async def test_unusual_visitor_data_never_sends_an_empty_image(
    hass: HomeAssistant, audio_url, image_url, expected
) -> None:
    template = Template(_data_template(BLUEPRINTS / "unusual_visitor_notification.yaml"), hass)
    data = template.async_render({"audio_url": audio_url, "image_url": image_url})
    assert data == expected
