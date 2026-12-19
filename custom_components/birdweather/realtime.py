"""Live detections from BirdWeather's real-time (ActionCable) endpoint.

BirdWeather's web app gets new detections pushed over a WebSocket served by
"cable.birdweather.com" (a Rails ActionCable server) instead of polling. This
module is the small client the integration needs for that: it connects
anonymously, subscribes to the GraphQL "newDetection" subscription filtered to
one station, and hands every detection that arrives to a callback.

It is HA-agnostic and uses only aiohttp. It never talks to Home Assistant
itself: the coordinator supplies the callbacks and owns the task that runs
BirdWeatherRealtime.run(). See docs/api.md for the protocol.

The socket is an optimisation, not a dependency. If it can't connect, is
rejected, or drops, run() keeps retrying with bounded exponential backoff and
the coordinator's regular poll carries on unchanged.
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import time
from collections.abc import Callable
from typing import Any

import aiohttp

from .client import DETECTION_FIELDS, USER_AGENT

_LOGGER = logging.getLogger(__name__)

CABLE_URL = "wss://cable.birdweather.com/cable"
# ActionCable's JSON subprotocol; BirdWeather's cable server accepts anonymous
# connections with our standard User-Agent header.
CABLE_PROTOCOL = "actioncable-v1-json"
CABLE_CHANNEL = "GraphqlChannel"
# The identifier is echoed back verbatim on every frame for this subscription.
_IDENTIFIER = json.dumps(
    {"channel": CABLE_CHANNEL, "channelId": "1"}, separators=(",", ":")
)

# ActionCable servers send a ping about every 3 seconds, so a connection that
# has been silent this long is dead even if the OS hasn't noticed.
STALE_AFTER = 30.0
CONNECT_TIMEOUT = 15.0

# Reconnect backoff: BACKOFF_BASE * 2^(n-1) seconds after the n-th consecutive
# failure, capped at BACKOFF_MAX, with +/-BACKOFF_JITTER so many installs don't
# reconnect in lockstep after a BirdWeather restart. A session that lasted at
# least STABLE_AFTER seconds counts as healthy and resets the sequence.
BACKOFF_BASE = 5.0
BACKOFF_MAX = 300.0
BACKOFF_JITTER = 0.2
STABLE_AFTER = 60.0


async def _sleep(delay: float) -> None:
    await asyncio.sleep(delay)


def _monotonic() -> float:
    return time.monotonic()


class CableError(Exception):
    """The cable connection ended abnormally (rejected, errored, or went stale)."""


def subscription_query(station_id: str) -> str:
    """The newDetection subscription for one station, selecting a detection's
    usual fields plus its station, which is checked again on arrival."""
    return (
        "subscription { newDetection(stationIds: ["
        + json.dumps(str(station_id))
        + "]) { detection {"
        + DETECTION_FIELDS
        + " station { id } } } }"
    )


def backoff_delay(failures: int, rng: Callable[[float, float], float] = random.uniform) -> float:
    """Seconds to wait after the given number of consecutive failures (>= 1)."""
    base = min(BACKOFF_MAX, BACKOFF_BASE * 2 ** max(0, failures - 1))
    return min(BACKOFF_MAX, base * rng(1 - BACKOFF_JITTER, 1 + BACKOFF_JITTER))


class BirdWeatherRealtime:
    """One station's live-detection subscription.

    on_detection(node) is called with each pushed Detection node (the dict under
    newDetection.detection) for this station. on_connection_change(connected) is
    called when the subscription starts or ends. Both run on the event loop and
    must not block.
    """

    def __init__(
        self,
        session: aiohttp.ClientSession,
        station_id: str,
        on_detection: Callable[[dict[str, Any]], None],
        on_connection_change: Callable[[bool], None] | None = None,
        url: str = CABLE_URL,
    ) -> None:
        self._session = session
        self._station_id = str(station_id)
        self._on_detection = on_detection
        self._on_connection_change = on_connection_change
        self._url = url
        self._connected = False
        self._warned = False

    @property
    def connected(self) -> bool:
        """True while the subscription is live (confirmed and started)."""
        return self._connected

    async def run(self) -> None:
        """Stay connected until cancelled, reconnecting with backoff."""
        failures = 0
        while True:
            started = _monotonic()
            try:
                await self._run_once()
                reason = "the server closed the connection"
            except (aiohttp.ClientError, CableError, OSError, TimeoutError) as err:
                reason = str(err) or type(err).__name__
            finally:
                self._set_connected(False)

            failures = 1 if _monotonic() - started >= STABLE_AFTER else failures + 1
            delay = backoff_delay(failures)
            # Say it once at warning level, then stay quiet until it works again.
            log = _LOGGER.debug if self._warned else _LOGGER.warning
            log(
                "BirdWeather live detections unavailable (%s); retrying in %.0f s. "
                "Polling continues meanwhile",
                reason,
                delay,
            )
            self._warned = True
            await _sleep(delay)

    async def _run_once(self) -> None:
        """One connection: handshake, subscribe, then pump frames until it ends."""
        async with asyncio.timeout(CONNECT_TIMEOUT):
            ws = await self._session.ws_connect(
                self._url,
                protocols=(CABLE_PROTOCOL,),
                headers={"User-Agent": USER_AGENT},
            )
        try:
            while True:
                msg = await ws.receive(timeout=STALE_AFTER)
                if msg.type is aiohttp.WSMsgType.TEXT:
                    await self._handle_frame(ws, msg.data)
                elif msg.type is aiohttp.WSMsgType.ERROR:
                    raise CableError(f"websocket error: {ws.exception()}")
                elif msg.type in (
                    aiohttp.WSMsgType.CLOSE,
                    aiohttp.WSMsgType.CLOSING,
                    aiohttp.WSMsgType.CLOSED,
                ):
                    return
        finally:
            await ws.close()

    async def _handle_frame(self, ws: aiohttp.ClientWebSocketResponse, raw: str) -> None:
        try:
            frame = json.loads(raw)
        except ValueError:
            _LOGGER.debug("Ignoring a non-JSON frame from the cable")
            return
        if not isinstance(frame, dict):
            return

        kind = frame.get("type")
        if kind == "welcome":
            await ws.send_json({"command": "subscribe", "identifier": _IDENTIFIER})
        elif kind == "confirm_subscription":
            await ws.send_json(
                {
                    "command": "message",
                    "identifier": _IDENTIFIER,
                    "data": json.dumps(
                        {
                            "action": "execute",
                            "query": subscription_query(self._station_id),
                            "variables": {},
                            "operationName": None,
                        }
                    ),
                }
            )
            self._warned = False
            self._set_connected(True)
        elif kind == "reject_subscription":
            raise CableError("the subscription was rejected")
        elif kind == "disconnect":
            raise CableError(f"disconnected by the server ({frame.get('reason', 'no reason given')})")
        elif kind is None and frame.get("identifier") == _IDENTIFIER:
            self._handle_message(frame.get("message"))
        # "ping" frames, and anything unrecognised, need no action: any frame
        # at all proves the connection is alive, which is what STALE_AFTER checks.

    def _handle_message(self, message: Any) -> None:
        if not isinstance(message, dict):
            return
        result = message.get("result")
        if not isinstance(result, dict):
            return
        if result.get("errors"):
            raise CableError(f"the subscription failed: {result['errors']}")
        data = result.get("data")
        payload = data.get("newDetection") if isinstance(data, dict) else None
        node = payload.get("detection") if isinstance(payload, dict) else None
        if not isinstance(node, dict):
            return
        # The server already filters by station; this guards against it ever not.
        station = node.get("station")
        if isinstance(station, dict) and str(station.get("id")) != self._station_id:
            return
        try:
            self._on_detection(node)
        except Exception:
            _LOGGER.exception("Error handling a live BirdWeather detection")

    def _set_connected(self, connected: bool) -> None:
        if connected == self._connected:
            return
        self._connected = connected
        if self._on_connection_change is not None:
            try:
                self._on_connection_change(connected)
            except Exception:
                _LOGGER.exception("Error handling a BirdWeather live connection change")
