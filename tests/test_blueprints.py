"""The blueprints have to stay in step with the device triggers they use."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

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


def test_first_of_day_blueprint_queues_runs_and_has_a_plain_title() -> None:
    """Several first_of_day events can fire in one poll, so runs are queued
    instead of dropped, and the default title has no emoji."""
    text = (BLUEPRINTS / "first_of_day_notification.yaml").read_text(encoding="utf-8")
    assert re.search(r"^mode: queued$", text, re.MULTILINE)
    title = re.search(r"^      default: (.*)$", text, re.MULTILINE).group(1)
    assert title == "First of the day!"
