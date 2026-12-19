"""Shared fixtures for the BirdWeather test suite."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import translation

# The HA test package (pytest-homeassistant, or PHACC in the minimum job)
# registers itself as a pytest plugin, so there's no `pytest_plugins` line.


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    """Allow Home Assistant to load the birdweather custom integration in tests.

    pytest-homeassistant's `hass` already does this; PHACC's doesn't.
    """
    yield


@pytest.fixture
def hass_config_dir(tmp_path: Path) -> str:
    """Give each test's Home Assistant an empty config directory of its own.

    pytest-homeassistant otherwise uses tests/testing_config, so files the
    tests write (caches, `www/`, blueprints) would land in the repo and carry
    over between tests. PHACC, in the minimum job, has no such fixture: there
    this goes unused and Home Assistant gets a directory inside that package.
    """
    return str(tmp_path)


@pytest.fixture(autouse=True)
def no_live_socket(request):
    """Keep setting up an entry from opening a real WebSocket to BirdWeather.

    Live detections are off by default, but a test may turn them on, and any
    entry setup that does would otherwise start one.
    Tests that exercise the socket's start-up mark themselves live_socket and
    supply their own stand-in for the connection.
    """
    if request.node.get_closest_marker("live_socket"):
        yield
        return
    with patch(
        "custom_components.birdweather.coordinator.BirdWeatherCoordinator.async_start_realtime",
        new_callable=AsyncMock,
    ):
        yield


@pytest.fixture(autouse=True)
def bypass_frontend_setup():
    """Stub the `frontend` dependency's setup.

    The integration declares `frontend` (it registers Lovelace card JS), and
    Home Assistant sets that dependency up when the integration loads. Real
    frontend setup needs the heavyweight `home-assistant-frontend` wheel, which
    the HA test package doesn't install; the tests here don't exercise the UI, so stub it so
    the dependency resolves.
    """
    with patch(
        "homeassistant.components.frontend.async_setup", return_value=True
    ):
        yield


@pytest.fixture
def skip_component_setup(hass: HomeAssistant):
    """Keep config and options flow tests from setting up anything for real.

    A flow sets up the manifest's dependencies first, and a created entry sets
    up the integration. Those really start `http` (whose auth setup saves the
    auth store on a 1-second delay), Lovelace and the card resources, none of
    which the flow tests use. On HA 2025.4 in CI, one of those delayed saves
    occasionally outlived the test and failed teardown with "Lingering timer".
    Marking the dependencies loaded and stubbing `async_setup` leaves nothing
    to save. Opt in with `pytestmark = pytest.mark.usefixtures(...)`.
    """
    hass.config.components.update({"frontend", "http", "lovelace"})
    with patch("custom_components.birdweather.async_setup", return_value=True):
        yield


@pytest.fixture
async def exception_translations(hass: HomeAssistant) -> None:
    """Load the integration's translations, so a translated exception renders
    its message rather than its key.

    Home Assistant loads them and marks the integration loaded when it sets it
    up; tests that call the coordinator directly skip both steps. The lookup
    only searches loaded integrations, so mark it loaded too.
    """
    await translation.async_load_integrations(hass, {"birdweather"})
    hass.config.components.add("birdweather")
