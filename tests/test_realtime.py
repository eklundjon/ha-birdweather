"""The live-detection socket client: the ActionCable handshake, frame handling,
station filtering, reconnect backoff and shutdown. A scripted fake WebSocket
stands in for the connection, so nothing here touches the network.
"""

from __future__ import annotations

import asyncio
import json
import logging
from types import SimpleNamespace
from typing import Any

import aiohttp
import pytest

from custom_components.birdweather import realtime
from custom_components.birdweather.client import USER_AGENT
from custom_components.birdweather.realtime import (
    BACKOFF_BASE,
    BACKOFF_JITTER,
    BACKOFF_MAX,
    CABLE_PROTOCOL,
    STABLE_AFTER,
    BirdWeatherRealtime,
    CableError,
    backoff_delay,
    subscription_query,
)

STATION = "12345"
IDENT = '{"channel":"GraphqlChannel","channelId":"1"}'
TEXT, CLOSE, CLOSING, CLOSED, ERROR = (
    aiohttp.WSMsgType.TEXT,
    aiohttp.WSMsgType.CLOSE,
    aiohttp.WSMsgType.CLOSING,
    aiohttp.WSMsgType.CLOSED,
    aiohttp.WSMsgType.ERROR,
)


def text(frame: Any) -> SimpleNamespace:
    return SimpleNamespace(type=TEXT, data=frame if isinstance(frame, str) else json.dumps(frame))


def pushed(detection: dict[str, Any] | None, **extra: Any) -> SimpleNamespace:
    """A newDetection message frame, as the server sends it."""
    return text(
        {
            "identifier": IDENT,
            "message": {"result": {"data": {"newDetection": {"detection": detection}}}, "more": True},
            **extra,
        }
    )


def detection(det_id: str = "1", station: str | None = STATION) -> dict[str, Any]:
    node: dict[str, Any] = {"id": det_id, "timestamp": "2026-06-01T08:00:00-07:00"}
    if station is not None:
        node["station"] = {"id": station}
    return node


class FakeWS:
    """Plays back scripted messages, then looks like a closed socket."""

    def __init__(self, script: list[Any], *, then: str = "close") -> None:
        self._script = list(script)
        self._then = then
        self.sent: list[dict[str, Any]] = []
        self.closed = False
        self.timeouts: list[float | None] = []

    async def receive(self, timeout: float | None = None) -> SimpleNamespace:
        self.timeouts.append(timeout)
        if self._script:
            item = self._script.pop(0)
            if isinstance(item, BaseException):
                raise item
            return item
        if self._then == "hang":
            await asyncio.Event().wait()
        if self._then == "stale":
            raise TimeoutError
        return SimpleNamespace(type=CLOSED, data=None)

    async def send_json(self, payload: dict[str, Any]) -> None:
        self.sent.append(payload)

    async def close(self) -> None:
        self.closed = True

    def exception(self) -> BaseException:
        return RuntimeError("boom")


class FakeSession:
    """ws_connect hands out the given sockets (or raises the given errors) in turn."""

    def __init__(self, *outcomes: Any) -> None:
        self._outcomes = list(outcomes)
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def ws_connect(self, url: str, **kwargs: Any) -> Any:
        self.calls.append((url, kwargs))
        outcome = self._outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


def make(session: Any, got: list, conn: list | None = None) -> BirdWeatherRealtime:
    return BirdWeatherRealtime(
        session,  # type: ignore[arg-type]
        STATION,
        got.append,
        conn.append if conn is not None else None,
    )


HANDSHAKE = [text({"type": "welcome"}), text({"type": "confirm_subscription", "identifier": IDENT})]


# ---- the handshake ---------------------------------------------------------- #


async def test_handshake_subscribes_then_starts_the_station_subscription() -> None:
    ws = FakeWS([*HANDSHAKE, text({"type": "ping", "message": 1780000000})])
    got: list = []
    conn: list = []
    session = FakeSession(ws)
    await make(session, got, conn)._run_once()

    subscribe, execute = ws.sent
    assert subscribe == {"command": "subscribe", "identifier": IDENT}
    assert execute["command"] == "message"
    assert execute["identifier"] == IDENT
    body = json.loads(execute["data"])
    assert body["action"] == "execute"
    assert body["query"] == subscription_query(STATION)
    assert 'newDetection(stationIds: ["12345"])' in body["query"]
    assert conn == [True]
    assert ws.closed

    url, kwargs = session.calls[0]
    assert url == "wss://cable.birdweather.com/cable"
    assert kwargs["protocols"] == (CABLE_PROTOCOL,)
    assert kwargs["headers"] == {"User-Agent": USER_AGENT}
    assert "Origin" not in kwargs["headers"]


async def test_subscription_query_selects_the_polled_fields_plus_station() -> None:
    query = subscription_query("42")
    for field in ("id", "timestamp", "confidence", "soundscape { url }", "commonName", "ebirdCode", "station { id }"):
        assert field in query
    assert query.startswith("subscription { newDetection(")


async def test_each_confirmation_starts_the_subscription_again() -> None:
    ws = FakeWS([*HANDSHAKE, text({"type": "confirm_subscription", "identifier": IDENT})])
    await make(FakeSession(ws), [])._run_once()
    assert [m["command"] for m in ws.sent] == ["subscribe", "message", "message"]


# ---- pushed detections ------------------------------------------------------ #


async def test_pushed_detection_is_forwarded() -> None:
    got: list = []
    ws = FakeWS([*HANDSHAKE, pushed(detection("7")), text({"type": "ping", "message": 1})])
    await make(FakeSession(ws), got)._run_once()
    assert [d["id"] for d in got] == ["7"]


async def test_detection_for_another_station_is_dropped() -> None:
    got: list = []
    ws = FakeWS([*HANDSHAKE, pushed(detection("1", station="999")), pushed(detection("2"))])
    await make(FakeSession(ws), got)._run_once()
    assert [d["id"] for d in got] == ["2"]


async def test_detection_without_station_is_kept() -> None:
    got: list = []
    ws = FakeWS([*HANDSHAKE, pushed(detection("3", station=None))])
    await make(FakeSession(ws), got)._run_once()
    assert [d["id"] for d in got] == ["3"]


async def test_numeric_station_id_matches() -> None:
    got: list = []
    node = detection("4")
    node["station"] = {"id": 12345}
    await make(FakeSession(FakeWS([*HANDSHAKE, pushed(node)])), got)._run_once()
    assert len(got) == 1


@pytest.mark.parametrize(
    "frame",
    [
        "not json",
        "[1, 2]",
        '"just a string"',
        {"type": "welcome-ish"},
        {"identifier": "something else", "message": {"result": {}}},
        {"identifier": IDENT, "message": 5},
        {"identifier": IDENT, "message": {"result": None}},
        {"identifier": IDENT, "message": {"result": {"data": None}}},
        {"identifier": IDENT, "message": {"result": {"data": {"newDetection": None}}}},
        {"identifier": IDENT, "message": {"result": {"data": {"newDetection": {"detection": "x"}}}}},
        {"identifier": IDENT, "message": {"result": {"data": "not a dict"}}},
        {"identifier": IDENT, "message": {"result": {"data": [1, 2]}}},
        {"identifier": IDENT, "message": {"result": {"data": {"newDetection": "not a dict"}}}},
        {"identifier": IDENT, "message": {"result": {"data": {"newDetection": [1]}}}},
    ],
)
async def test_unusable_frames_are_ignored(frame: Any) -> None:
    got: list = []
    ws = FakeWS([text(frame)])
    await make(FakeSession(ws), got)._run_once()
    assert got == []
    assert ws.sent == []


async def test_a_failing_callback_does_not_end_the_session(caplog: pytest.LogCaptureFixture) -> None:
    seen: list = []

    def callback(node: dict[str, Any]) -> None:
        seen.append(node["id"])
        if node["id"] == "1":
            raise ValueError("bad")

    ws = FakeWS([*HANDSHAKE, pushed(detection("1")), pushed(detection("2"))])
    rt = BirdWeatherRealtime(FakeSession(ws), STATION, callback)  # type: ignore[arg-type]
    with caplog.at_level(logging.ERROR):
        await rt._run_once()
    assert seen == ["1", "2"]
    assert "Error handling a live BirdWeather detection" in caplog.text


async def test_a_failing_connection_callback_is_contained(caplog: pytest.LogCaptureFixture) -> None:
    def boom(_: bool) -> None:
        raise ValueError("bad")

    rt = BirdWeatherRealtime(FakeSession(FakeWS(HANDSHAKE)), STATION, lambda n: None, boom)  # type: ignore[arg-type]
    with caplog.at_level(logging.ERROR):
        await rt._run_once()
    assert rt.connected is True
    assert "connection change" in caplog.text


# ---- failures --------------------------------------------------------------- #


async def test_rejected_subscription_ends_the_session() -> None:
    ws = FakeWS([text({"type": "welcome"}), text({"type": "reject_subscription", "identifier": IDENT})])
    with pytest.raises(CableError, match="rejected"):
        await make(FakeSession(ws), [])._run_once()
    assert ws.closed


async def test_server_disconnect_ends_the_session() -> None:
    ws = FakeWS([text({"type": "disconnect", "reason": "server_restart", "reconnect": True})])
    with pytest.raises(CableError, match="server_restart"):
        await make(FakeSession(ws), [])._run_once()


async def test_graphql_errors_end_the_session() -> None:
    errors = text({"identifier": IDENT, "message": {"result": {"errors": [{"message": "nope"}]}}})
    with pytest.raises(CableError, match="nope"):
        await make(FakeSession(FakeWS([*HANDSHAKE, errors])), [])._run_once()


async def test_websocket_error_frame_ends_the_session() -> None:
    ws = FakeWS([SimpleNamespace(type=ERROR, data=None)])
    with pytest.raises(CableError, match="websocket error"):
        await make(FakeSession(ws), [])._run_once()


@pytest.mark.parametrize("kind", [CLOSE, CLOSING, CLOSED])
async def test_close_frames_end_the_session_cleanly(kind: Any) -> None:
    ws = FakeWS([SimpleNamespace(type=kind, data=None)])
    await make(FakeSession(ws), [])._run_once()
    assert ws.closed


async def test_a_silent_connection_is_treated_as_dead() -> None:
    ws = FakeWS(HANDSHAKE, then="stale")
    with pytest.raises(TimeoutError):
        await make(FakeSession(ws), [])._run_once()
    assert ws.closed
    assert set(ws.timeouts) == {realtime.STALE_AFTER}


async def test_connect_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    class Hanging:
        async def ws_connect(self, *args: Any, **kwargs: Any) -> None:
            await asyncio.Event().wait()

    monkeypatch.setattr(realtime, "CONNECT_TIMEOUT", 0.01)
    with pytest.raises(TimeoutError):
        await make(Hanging(), [])._run_once()


# ---- reconnect backoff ------------------------------------------------------ #


def test_backoff_doubles_and_is_capped() -> None:
    delays = [backoff_delay(n, rng=lambda lo, hi: 1.0) for n in range(1, 9)]
    assert delays == [5, 10, 20, 40, 80, 160, 300, 300]
    assert delays[0] == BACKOFF_BASE
    assert max(delays) == BACKOFF_MAX


@pytest.mark.parametrize("failures", [1, 3, 20])
def test_backoff_jitter_stays_inside_its_bounds(failures: int) -> None:
    base = backoff_delay(failures, rng=lambda lo, hi: 1.0)
    low = backoff_delay(failures, rng=lambda lo, hi: lo)
    high = backoff_delay(failures, rng=lambda lo, hi: hi)
    assert low == pytest.approx(base * (1 - BACKOFF_JITTER))
    assert high == pytest.approx(min(BACKOFF_MAX, base * (1 + BACKOFF_JITTER)))
    assert high <= BACKOFF_MAX


class Stop(BaseException):
    """Ends run() from inside the patched sleep."""


async def run_until_sleeps(rt: BirdWeatherRealtime, monkeypatch: pytest.MonkeyPatch, count: int) -> list[float]:
    delays: list[float] = []

    async def fake_sleep(delay: float) -> None:
        delays.append(delay)
        if len(delays) >= count:
            raise Stop

    monkeypatch.setattr(realtime, "_sleep", fake_sleep)
    monkeypatch.setattr(realtime, "backoff_delay", lambda n: float(n))
    with pytest.raises(Stop):
        await rt.run()
    return delays


async def test_run_backs_off_between_failures_and_reconnects(monkeypatch: pytest.MonkeyPatch) -> None:
    got: list = []
    conn: list = []
    session = FakeSession(
        aiohttp.ClientConnectionError("down"),
        FakeWS([text({"type": "welcome"}), text({"type": "reject_subscription"})]),
        TimeoutError(),
        FakeWS([*HANDSHAKE, pushed(detection("9"))]),
        FakeWS([]),
    )
    rt = make(session, got, conn)
    delays = await run_until_sleeps(rt, monkeypatch, 5)

    # Consecutive failures (1, 2, 3, 4, 5) lengthen the wait; nothing is dropped.
    assert delays == [1.0, 2.0, 3.0, 4.0, 5.0]
    assert [d["id"] for d in got] == ["9"]
    assert conn == [True, False]
    assert len(session.calls) == 5


async def test_a_stable_session_resets_the_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = iter([0.0, 1.0, 10.0, 10.0 + STABLE_AFTER + 1, 100.0, 101.0])
    monkeypatch.setattr(realtime, "_monotonic", lambda: next(clock))
    session = FakeSession(
        aiohttp.ClientConnectionError("down"),  # short: failure 1
        FakeWS(HANDSHAKE),                      # lasted past STABLE_AFTER: back to 1
        aiohttp.ClientConnectionError("down"),  # short again: failure 2
    )
    delays = await run_until_sleeps(make(session, []), monkeypatch, 3)
    assert delays == [1.0, 1.0, 2.0]


async def test_os_errors_are_retried_too(monkeypatch: pytest.MonkeyPatch) -> None:
    session = FakeSession(ConnectionResetError("reset"), FakeWS([]))
    delays = await run_until_sleeps(make(session, []), monkeypatch, 2)
    assert delays == [1.0, 2.0]


async def test_outage_is_logged_once_until_it_recovers(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    session = FakeSession(
        aiohttp.ClientConnectionError("down"),
        aiohttp.ClientConnectionError("down"),
        FakeWS(HANDSHAKE),
        aiohttp.ClientConnectionError("down again"),
    )
    with caplog.at_level(logging.DEBUG, logger=realtime.__name__):
        await run_until_sleeps(make(session, []), monkeypatch, 4)
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    # One warning for the first outage, none for its retry, and one more when the
    # confirmed subscription later drops; the repeat after that is only debug.
    assert len(warnings) == 2
    assert "down" in warnings[0].getMessage()
    assert "Polling continues" in warnings[0].getMessage()
    assert "server closed" in warnings[1].getMessage()


# ---- shutdown --------------------------------------------------------------- #


async def test_cancelling_closes_the_socket_and_reports_disconnected() -> None:
    ws = FakeWS(HANDSHAKE, then="hang")
    conn: list = []
    rt = make(FakeSession(ws), [], conn)
    task = asyncio.create_task(rt.run())
    for _ in range(50):
        await asyncio.sleep(0)
        if rt.connected:
            break
    assert rt.connected

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert ws.closed
    assert rt.connected is False
    assert conn == [True, False]


async def test_the_default_sleep_and_clock_are_the_real_ones() -> None:
    await realtime._sleep(0)
    assert isinstance(realtime._monotonic(), float)
