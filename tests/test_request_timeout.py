"""Both clients give up on a server that accepts a request and never answers.

Against a real local server: Home Assistant's shared session would otherwise
wait 5 minutes, holding the poll (or setup) that long.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from unittest.mock import patch

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from custom_components.birdweather.client import (
    REQUEST_TIMEOUT,
    BirdWeatherClient,
    BirdWeatherError,
)
from custom_components.birdweather.rest_client import BirdWeatherRestClient


@pytest.fixture
async def stalled_url(socket_enabled) -> AsyncIterator[str]:
    """A server that accepts every request and never replies."""
    release = asyncio.Event()

    async def stall(request: web.Request) -> web.Response:
        await release.wait()
        return web.Response()

    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", stall)
    server = TestServer(app)
    await server.start_server()
    yield str(server.make_url("/"))
    release.set()
    await server.close()


def test_timeout_is_a_minute() -> None:
    assert REQUEST_TIMEOUT.total == 60


@pytest.mark.parametrize("module", ["client", "rest_client"])
async def test_stalled_server_times_out(stalled_url: str, module: str) -> None:
    short = aiohttp.ClientTimeout(total=0.2)
    async with aiohttp.ClientSession() as session:
        if module == "client":
            client = BirdWeatherClient(session, url=stalled_url)
            call = client.get_station_timezone("1")
        else:
            client = BirdWeatherRestClient(session, "example-token", base_url=stalled_url.rstrip("/"))
            call = client.get_station_id()
        with (
            patch(f"custom_components.birdweather.{module}.REQUEST_TIMEOUT", short),
            pytest.raises(BirdWeatherError, match="timed out"),
        ):
            await asyncio.wait_for(call, timeout=5)
