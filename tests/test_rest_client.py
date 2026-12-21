"""Tests for BirdWeatherRestClient (the station-token REST API).

Requests go through a fake session that serves canned JSON by path, so these
check the query parameters sent, the parsing, and above all that the station
token never appears in an error message, exception chain or log record.
"""

from __future__ import annotations

import inspect
import json
import logging
from datetime import UTC, date, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

import aiohttp
import pytest
from homeassistant.core import HomeAssistant
from multidict import CIMultiDict, CIMultiDictProxy
from yarl import URL

from custom_components.birdweather import rest_client as rest_client_module
from custom_components.birdweather.client import (
    BirdWeatherAuthError,
    BirdWeatherClient,
    BirdWeatherError,
    BirdWeatherSource,
)
from custom_components.birdweather.rest_client import (
    BirdWeatherRestClient,
    _months_ago,
)

TOKEN = "example-station-token"
BASE = "https://app.birdweather.com/api/v1/stations/" + TOKEN


class _Resp:
    def __init__(self, status: int, payload: Any, url: str, headers=None) -> None:
        self.status = status
        self._payload = payload
        self._url = url
        self._headers = headers or {}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def raise_for_status(self) -> None:
        if self.status >= 400:
            info = aiohttp.RequestInfo(
                url=URL(self._url),
                method="GET",
                headers=CIMultiDictProxy(CIMultiDict()),
                real_url=URL(self._url),
            )
            raise aiohttp.ClientResponseError(
                info,
                (),
                status=self.status,
                message="Too Many Requests",
                headers=CIMultiDictProxy(CIMultiDict(self._headers)),
            )

    async def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


class _Session:
    """Answers each GET from `handler(path, params)`, which returns a payload
    dict, a `(status, payload[, headers])` tuple, or raises."""

    def __init__(self, handler) -> None:
        self._handler = handler
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def get(self, url, params=None, headers=None, timeout=None):
        assert url.startswith(BASE + "/")
        path = url[len(BASE) + 1 :]
        params = dict(params or {})
        assert None not in params.values()
        assert (headers or {}).get("User-Agent") == "ha-birdweather"
        self.calls.append((path, params))
        out = self._handler(path, params)
        if isinstance(out, tuple):
            status, payload, *rest = out
            return _Resp(status, payload, url, rest[0] if rest else None)
        return _Resp(200, out, url)


def _client(handler) -> tuple[BirdWeatherRestClient, _Session]:
    session = _Session(handler)
    return BirdWeatherRestClient(session, TOKEN), session  # type: ignore[arg-type]


def _det(i: int, cn: str = "American Robin", **extra) -> dict[str, Any]:
    return {
        "id": i,
        "stationId": 12345,
        "timestamp": "2026-12-01T08:00:00.000-08:00",
        "confidence": 0.9,
        "species": {
            "id": 7,
            "commonName": cn,
            "scientificName": f"{cn} sci",
            "classification": "avian",
            "imageUrl": f"https://media.example/{i}.jpg",
            "thumbnailUrl": f"https://media.example/{i}-t.jpg",
        },
        "soundscape": {"url": f"https://media.example/sound/{i}", "mode": "live"},
        **extra,
    }


def _sp(cn: str, total: int, **extra) -> dict[str, Any]:
    return {
        "id": 1,
        "commonName": cn,
        "scientificName": f"{cn} sci",
        "classification": "avian",
        "imageUrl": f"https://media.example/{cn}.jpg",
        "detections": {"total": total, "almostCertain": total},
        **extra,
    }


# --- stats / station id ---------------------------------------------------- #


async def test_get_stats_parses_counts_and_sends_period() -> None:
    client, session = _client(
        lambda p, q: {"success": True, "detections": 12345, "species": 99}
    )
    assert await client.get_stats(period="day") == {"detections": 12345, "species": 99}
    assert session.calls == [("stats", {"period": "day"})]


async def test_get_stats_since_overrides_period_and_formats_utc() -> None:
    client, session = _client(lambda p, q: {"success": True})
    since = datetime(2026, 12, 1, 8, 30, tzinfo=UTC) + timedelta(seconds=5)
    stats = await client.get_stats(
        period="week", since=since, classification="avian"
    )
    assert stats == {"detections": 0, "species": 0}
    assert session.calls == [
        ("stats", {"since": "2026-12-01T08:30:05Z", "classification": "avian"})
    ]


async def test_get_station_id_from_newest_detection() -> None:
    client, session = _client(lambda p, q: {"success": True, "detections": [_det(5)]})
    assert await client.get_station_id() == "12345"
    assert session.calls == [("detections", {"limit": 1})]


@pytest.mark.parametrize(
    "payload",
    [
        {"success": True, "detections": []},
        {"success": True, "detections": [{"id": 1}]},
        {"success": True},
    ],
)
async def test_get_station_id_none_without_detections(payload) -> None:
    client, _ = _client(lambda p, q: payload)
    assert await client.get_station_id() is None


# --- detections ------------------------------------------------------------ #


async def test_raw_detections_maps_to_pipeline_shape() -> None:
    bat = _det(
        9,
        "Little Brown Bat",
        behavior="Chase",
        behavior_key="bat_chase",
        behavior_confidence=0.7,
    )
    bat["species"]["classification"] = "bat"
    client, session = _client(
        lambda p, q: {"success": True, "detections": [_det(10), bat]}
    )
    out = await client.get_raw_detections("ignored", first=50, classifications=["avian", "bat"])
    assert session.calls == [("detections", {"limit": 50, "classification": "avian,bat"})]
    robin, little_brown = out["detections"]
    assert robin["cn"] == "American Robin"
    assert robin["sn"] == "American Robin sci"
    assert robin["spCode"] == ""
    assert robin["dt"] == "2026-12-01T08:00:00-08:00"
    assert robin["image"] == "https://media.example/10.jpg"
    assert robin["audio"] == "https://media.example/sound/10"
    assert robin["confidence"] == 0.9
    assert robin["classification"] == "bird"
    assert robin["behavior"] is None
    assert robin["image_credit"] is None
    assert little_brown["classification"] == "bat"
    assert little_brown["behavior"] == "Chase"
    assert little_brown["behavior_code"] == "bat_chase"
    assert little_brown["behavior_confidence"] == 0.7


async def test_raw_detections_without_soundscape_has_no_audio() -> None:
    node = _det(1)
    node["soundscape"] = None
    client, _ = _client(lambda p, q: {"success": True, "detections": [node]})
    out = await client.get_raw_detections("x", first=10)
    assert out["detections"][0]["audio"] is None


async def test_detections_page_with_cursor_until_enough() -> None:
    def handler(path, params):
        cursor = params.get("cursor")
        start = 1000 if cursor is None else cursor - 1
        return {
            "success": True,
            "detections": [_det(i) for i in range(start, start - params["limit"], -1)],
        }

    client, session = _client(handler)
    out = await client.get_raw_detections("x", first=250, classifications=["avian"])
    assert len(out["detections"]) == 250
    assert session.calls == [
        ("detections", {"limit": 100, "classification": "avian"}),
        ("detections", {"limit": 100, "cursor": 901, "classification": "avian"}),
        ("detections", {"limit": 50, "cursor": 801, "classification": "avian"}),
    ]


async def test_detections_stop_on_short_page() -> None:
    client, session = _client(
        lambda p, q: {"success": True, "detections": [_det(i) for i in (3, 2, 1)]}
    )
    out = await client.get_raw_detections("x", first=300)
    assert len(out["detections"]) == 3
    assert out["truncated"] is False
    assert out["overlapped"] is False
    assert len(session.calls) == 1


async def test_detections_stop_on_empty_page_and_ignore_fallback_list() -> None:
    client, session = _client(
        lambda p, q: {"success": True, "detections": [], "unfiltered_detections": [_det(1)]}
    )
    assert (await client.get_raw_detections("x", first=300))["detections"] == []
    assert len(session.calls) == 1


async def test_detections_drop_overlapping_ids_and_stop_when_nothing_new() -> None:
    pages = iter(
        [
            [_det(i) for i in range(100, 0, -1)],
            [_det(i) for i in range(100, 0, -1)],  # the same page again
        ]
    )
    client, session = _client(lambda p, q: {"success": True, "detections": next(pages)})
    out = await client.get_raw_detections("x", first=300)
    assert len(out["detections"]) == 100
    assert len(session.calls) == 2


async def test_detections_stop_without_usable_cursor() -> None:
    nodes = [{"species": {"commonName": f"Bird {i}"}} for i in range(100)]
    client, session = _client(lambda p, q: {"success": True, "detections": nodes})
    out = await client.get_raw_detections("x", first=300)
    assert len(out["detections"]) == 100
    assert len(session.calls) == 1


async def test_detections_zero_requested_makes_no_request() -> None:
    client, session = _client(lambda p, q: {"success": True})
    assert (await client.get_raw_detections("x", first=0))["detections"] == []
    assert session.calls == []


# --- species / baseline ---------------------------------------------------- #


async def test_baseline_count_pages_species_and_maps_totals() -> None:
    def handler(path, params):
        assert path == "species"
        assert params["classification"] == "avian"
        assert params["since"].endswith("Z")
        page = params["page"]
        rows = [_sp(f"Bird {page}-{i}", 100 - i) for i in range(params["limit"])]
        return {"success": True, "species": rows}

    client, session = _client(handler)
    out = await client.get_baseline_count("x", months=1, limit=130)
    assert len(out) == 130
    assert out[0] == {"bird": "Bird 1-0", "count": 100}
    assert [c[1]["limit"] for c in session.calls] == [100, 30]
    assert [c[1]["page"] for c in session.calls] == [1, 2]


async def test_baseline_count_skips_nameless_rows_and_stops_on_short_page() -> None:
    client, session = _client(
        lambda p, q: {
            "success": True,
            "species": [_sp("Robin", 4), {"detections": {"total": 9}}],
        }
    )
    assert await client.get_baseline_count("x") == [{"bird": "Robin", "count": 4}]
    assert len(session.calls) == 1


async def test_baseline_count_accepts_float_months() -> None:
    client, session = _client(lambda p, q: {"success": True, "species": []})
    await client.get_baseline_count("x", months=2.0)  # type: ignore[arg-type]
    assert session.calls[0][1]["since"] > "2000"


def test_months_ago_handles_year_and_short_months() -> None:
    assert _months_ago(datetime(2026, 3, 31, 12, tzinfo=UTC), 1) == datetime(
        2026, 2, 28, 12, tzinfo=UTC
    )
    assert _months_ago(datetime(2028, 3, 31, tzinfo=UTC), 1) == datetime(
        2028, 2, 29, tzinfo=UTC
    )
    assert _months_ago(datetime(2026, 1, 15, tzinfo=UTC), 2) == datetime(
        2025, 11, 15, tzinfo=UTC
    )
    assert _months_ago(datetime(2026, 5, 31, tzinfo=UTC), 0) == datetime(
        2026, 5, 31, tzinfo=UTC
    )


# --- overview -------------------------------------------------------------- #


def _age(params) -> timedelta | None:
    since = params.get("since")
    if not since:
        return None
    moment = (
        datetime.fromisoformat(since.replace("Z", "+00:00"))
        if "T" in since
        else datetime.fromisoformat(since).replace(tzinfo=UTC)
    )
    return datetime.now(UTC) - moment


def _overview_handler(*, bats: int = 0, all_total: int = 40):
    def handler(path, params):
        cls = params.get("classification")
        age = _age(params)
        if path == "stats":
            if cls == "bat":
                return {"success": True, "detections": bats, "species": 1 if bats else 0}
            if params.get("period") == "all":
                return {"success": True, "detections": 5000, "species": 77}
            if age < timedelta(days=2):
                return {"success": True, "detections": 120, "species": 31}
            return {"success": True, "detections": 2640, "species": 60}
        assert path == "species"
        if cls == "bat":
            return {
                "success": True,
                "species": [_sp("Little Brown Bat", bats, classification="bat")],
            }
        if params.get("period") == "all":
            return {
                "success": True,
                "species": [
                    _sp("American Robin", 500),
                    _sp("Brand New Bird", all_total),
                    _sp("Returning Bird", 12),
                ],
            }
        if age < timedelta(days=2):
            return {
                "success": True,
                "species": [_sp("American Robin", 20, ebirdCode="amerob"), _sp("Brand New Bird", 40)],
            }
        # Since the new-species cutoff.
        return {
            "success": True,
            "species": [
                _sp("American Robin", 200),
                _sp("Brand New Bird", 40),
                _sp("Returning Bird", 3),
                _sp("Unlisted Bird", 1),
            ],
        }

    return handler


async def test_overview_derives_the_same_aggregates() -> None:
    client, session = _client(_overview_handler())
    today = datetime.now(UTC).date()
    out = await client.get_overview(
        "x",
        today=today,
        new_species_cutoff=today - timedelta(days=30),
        baseline_days=30,
    )
    assert out["history_earliest"] is None
    assert out["today_total"] == 120
    assert out["today_species_count"] == 31
    assert out["lifetime_species"] == 77
    assert out["typical_daily"] == 88.0
    # Only the bird whose whole history falls inside the window is new.
    assert out["new_species_window"] == 1
    assert out["known_species"] == ["American Robin", "Brand New Bird", "Returning Bird"]
    assert [r["species"] for r in out["today_top"]] == ["American Robin", "Brand New Bird"]
    top = out["today_top"][0]
    assert top["count"] == 20
    assert top["sp_code"] == "amerob"
    assert top["classification"] == "bird"
    assert top["image_url"].endswith("American Robin.jpg")
    assert out["bat_today_total"] == 0
    assert out["bat_today_top"] == []
    # No bats today, so no bat species request.
    assert not any(
        p == "species" and q.get("classification") == "bat" for p, q in session.calls
    )


async def test_overview_withholds_known_species_from_a_full_list(monkeypatch) -> None:
    # The all-time list fills the (lowered) limit, so it may be cut short.
    monkeypatch.setattr(rest_client_module, "_SPECIES_SET_LIMIT", 3)
    client, _ = _client(_overview_handler())
    today = datetime.now(UTC).date()
    out = await client.get_overview(
        "x", today=today, new_species_cutoff=today - timedelta(days=30), baseline_days=30
    )
    assert out["known_species"] is None


async def test_overview_includes_bats_when_heard() -> None:
    client, _ = _client(_overview_handler(bats=7))
    today = datetime.now(UTC).date()
    out = await client.get_overview(
        "x", today=today, new_species_cutoff=today - timedelta(days=30), baseline_days=30
    )
    assert out["bat_today_total"] == 7
    assert out["bat_today_top"][0]["species"] == "Little Brown Bat"
    assert out["bat_today_top"][0]["classification"] == "bat"
    assert out["bat_today_top"][0]["count"] == 7


async def test_overview_with_no_baseline_detections_has_no_typical_day() -> None:
    def handler(path, params):
        if path == "stats":
            return {"success": True, "detections": 0, "species": 0}
        return {"success": True, "species": []}

    client, _ = _client(handler)
    today = date(2026, 12, 12)
    out = await client.get_overview(
        "x", today=today, new_species_cutoff=today - timedelta(days=30), baseline_days=30
    )
    assert out["typical_daily"] is None
    assert out["new_species_window"] == 0
    assert out["today_top"] == []


async def test_station_has_bats() -> None:
    client, session = _client(
        lambda p, q: {"success": True, "detections": 3, "species": 1}
    )
    assert await client.station_has_bats("x", days=14) is True
    path, params = session.calls[0]
    assert (path, params["classification"]) == ("stats", "bat")
    client, _ = _client(lambda p, q: {"success": True, "detections": 0, "species": 0})
    assert await client.station_has_bats("x") is False


async def test_unsupported_surfaces_return_their_empty_values() -> None:
    client, session = _client(lambda p, q: pytest.fail("no request expected"))
    assert await client.get_sensors("x") is None
    assert await client.get_time_of_day("x") == {"by_species": {}, "station": []}
    assert await client.get_daily_history("x", date(2026, 1, 1), date(2026, 2, 1)) == []
    assert await client.get_station_timezone("x") is None
    assert session.calls == []


# --- errors never carry the token ------------------------------------------ #


@pytest.mark.parametrize("status", [401, 403])
async def test_rejected_token_is_an_auth_error(status) -> None:
    client, _ = _client(
        lambda p, q: (status, {"success": False, "message": "Access denied"})
    )
    with pytest.raises(BirdWeatherAuthError) as exc:
        await client.get_stats(period="day")
    assert TOKEN not in str(exc.value)
    assert isinstance(exc.value, BirdWeatherError)


async def test_http_404_is_not_an_auth_error() -> None:
    client, _ = _client(lambda p, q: (404, {"success": False, "message": "missing"}))
    with pytest.raises(BirdWeatherError) as exc:
        await client.get_stats(period="day")
    assert not isinstance(exc.value, BirdWeatherAuthError)
    assert str(exc.value) == "transport error: HTTP 404"
    assert TOKEN not in str(exc.value)


async def test_http_error_carries_retry_after_but_not_the_url() -> None:
    client, _ = _client(lambda p, q: (429, {}, {"Retry-After": "120"}))
    with pytest.raises(BirdWeatherError) as exc:
        await client.get_stats(period="day")
    err = exc.value
    assert not isinstance(err, BirdWeatherAuthError)
    assert err.retry_after == 120
    assert str(err) == "transport error: HTTP 429"
    # No chained exception, which would hold the request URL and the token.
    assert err.__cause__ is None
    assert err.__suppress_context__ is True


async def test_client_error_text_is_scrubbed() -> None:
    def handler(path, params):
        raise aiohttp.ClientConnectionError(f"Cannot connect to {BASE}/{path}")

    client, _ = _client(handler)
    with pytest.raises(BirdWeatherError) as exc:
        await client.get_stats(period="day")
    assert TOKEN not in str(exc.value)
    assert "***" in str(exc.value)


async def test_url_encoded_token_is_scrubbed_too() -> None:
    token = "tok/en with space"
    encoded = "tok%2Fen%20with%20space"

    class _Boom:
        def get(self, url, params=None, headers=None, timeout=None):
            assert encoded in url
            raise aiohttp.InvalidURL(url)

    client = BirdWeatherRestClient(_Boom(), token)  # type: ignore[arg-type]
    with pytest.raises(BirdWeatherError) as exc:
        await client.get_stats(period="day")
    assert token not in str(exc.value)
    assert encoded not in str(exc.value)


async def test_token_as_the_request_url_writes_it_is_scrubbed() -> None:
    # aiohttp decodes `=` in the path, so the URL in a connection timeout's
    # text matches neither the raw token nor the quoted one.
    token = "abc/def="

    class _Boom:
        def get(self, url, params=None, headers=None, timeout=None):
            raise aiohttp.ConnectionTimeoutError(f"Connection timeout to host {URL(url)}")

    client = BirdWeatherRestClient(_Boom(), token)  # type: ignore[arg-type]
    with pytest.raises(BirdWeatherError) as exc:
        await client.get_stats(period="day")
    text = str(exc.value)
    assert "abc%2Fdef=" not in text
    assert "/stations/***/stats" in text
    assert exc.value.__cause__ is None


@pytest.mark.parametrize("station_id", ["../12345", "12345/x", "", "true"])
async def test_non_numeric_station_id_in_a_reply_is_refused(station_id) -> None:
    client, _ = _client(lambda p, q: {"detections": [{"stationId": station_id}]})
    with pytest.raises(BirdWeatherError, match="unexpected station ID"):
        await client.get_station_id()


@pytest.mark.parametrize(
    ("token", "valid"),
    [
        ("Ab3dEf6hIj9kLm2nOp5qRs8t", True),
        ("abc/def=", True),
        ("", False),
        (".", False),
        ("..", False),
        ("two words", False),
        ("tab\there", False),
        ("nul\x00", False),
    ],
)
def test_is_valid_token(token, valid) -> None:
    assert rest_client_module.is_valid_token(token) is valid


@pytest.mark.parametrize(
    ("station_id", "valid"),
    [("12345", True), ("0", True), ("", False), ("12 345", False), ("../1", False),
     ("https://app.birdweather.com/stations/12345", False), ("\u0663", False)],
)
def test_is_valid_station_id(station_id, valid) -> None:
    assert rest_client_module.is_valid_station_id(station_id) is valid


async def test_timeout_is_a_birdweather_error() -> None:
    def handler(path, params):
        raise TimeoutError

    client, _ = _client(handler)
    with pytest.raises(BirdWeatherError, match="timed out"):
        await client.get_stats(period="day")


async def test_malformed_json_is_a_birdweather_error() -> None:
    client, _ = _client(
        lambda p, q: (200, json.JSONDecodeError(f"bad {TOKEN}", "{", 1))
    )
    with pytest.raises(BirdWeatherError, match="invalid JSON") as exc:
        await client.get_stats(period="day")
    assert TOKEN not in str(exc.value)


async def test_invalid_json_is_scrubbed() -> None:
    client, _ = _client(
        lambda p, q: (200, aiohttp.ContentTypeError(  # type: ignore[arg-type]
            aiohttp.RequestInfo(
                url=URL(BASE), method="GET",
                headers=CIMultiDictProxy(CIMultiDict()), real_url=URL(BASE),
            ),
            (),
            message=f"Attempt to decode JSON with unexpected mimetype at {BASE}",
        ))
    )
    with pytest.raises(BirdWeatherError) as exc:
        await client.get_stats(period="day")
    assert TOKEN not in str(exc.value)


@pytest.mark.parametrize(
    "payload",
    [{"success": False, "message": f"Nope {TOKEN}"}, {"success": False}, [], None],
)
async def test_unsuccessful_payload_raises_without_the_token(payload) -> None:
    client, _ = _client(lambda p, q: payload)
    with pytest.raises(BirdWeatherError) as exc:
        await client.get_stats(period="day")
    assert TOKEN not in str(exc.value)


async def test_token_never_reaches_the_logs(caplog) -> None:
    caplog.set_level(logging.DEBUG)
    client, _ = _client(lambda p, q: (500, {}))
    with pytest.raises(BirdWeatherError):
        await client.get_raw_detections("x", first=10)
    assert TOKEN not in caplog.text


# --- period, overlap, species details, daily cache ------------------------- #


def test_source_method_signatures_match() -> None:
    assert issubclass(BirdWeatherClient, BirdWeatherSource)
    assert issubclass(BirdWeatherRestClient, BirdWeatherSource)
    assert not issubclass(BirdWeatherRestClient, BirdWeatherClient)
    assert not issubclass(BirdWeatherClient, BirdWeatherRestClient)
    names = [
        name
        for name, value in BirdWeatherSource.__dict__.items()
        if not name.startswith("_") and inspect.isfunction(value)
    ]
    assert {
        "get_raw_detections",
        "get_baseline_count",
        "get_overview",
        "station_has_bats",
        "get_known_species",
        "get_sensors",
        "get_time_of_day",
        "get_daily_history",
        "get_station_timezone",
    } <= set(names)
    for name in names:
        base = inspect.signature(getattr(BirdWeatherSource, name))
        for cls in (BirdWeatherClient, BirdWeatherRestClient):
            sig = inspect.signature(getattr(cls, name))
            assert list(sig.parameters) == list(base.parameters), (cls.__name__, name)
            for pname, param in sig.parameters.items():
                expected = base.parameters[pname]
                assert param.kind is expected.kind
                assert param.default == expected.default


@pytest.mark.parametrize(
    ("period", "sends_from"),
    [
        ({"count": 2, "unit": "day"}, True),
        ({"count": 1, "unit": "week"}, True),
        ({"count": 1, "unit": "month"}, True),
        ({"count": 24, "unit": "hour"}, True),
        ({"count": "nope", "unit": "hour"}, False),
        ({"count": 1, "unit": "year"}, False),
        ({"from": "2026-01-01"}, True),
        ({"to": "2026-01-02"}, False),
    ],
)
async def test_period_maps_onto_detection_bounds(period, sends_from) -> None:
    client, session = _client(lambda p, q: {"success": True, "detections": []})
    await client.get_raw_detections("x", first=1, period=period)
    params = session.calls[0][1]
    assert ("from" in params) is sends_from
    if period.get("from"):
        assert params["from"] == "2026-01-01"
    if period.get("to"):
        assert params["to"] == "2026-01-02"


async def test_raw_detections_stop_when_a_page_overlaps_known_ids() -> None:
    def handler(path, params):
        assert "cursor" not in params
        return {"success": True, "detections": [_det(i) for i in range(100, 0, -1)]}

    client, session = _client(handler)
    out = await client.get_raw_detections(
        "x",
        first=300,
        classifications=["avian"],
        period={"count": 24, "unit": "hour"},
        stop_at_ids={"50"},
    )
    assert len(session.calls) == 1
    assert session.calls[0][1]["classification"] == "avian"
    moment = datetime.fromisoformat(session.calls[0][1]["from"].replace("Z", "+00:00"))
    assert timedelta(hours=23) < datetime.now(UTC) - moment < timedelta(hours=25)
    assert out["overlapped"] is True
    assert out["truncated"] is False
    assert "50" in {d["id"] for d in out["detections"]}


async def test_raw_detections_are_truncated_when_a_full_page_hits_the_limit() -> None:
    client, session = _client(
        lambda p, q: {"success": True, "detections": [_det(i) for i in range(50, 0, -1)]}
    )
    out = await client.get_raw_detections(
        "x", first=50, period={"from": "2026-12-01", "to": "2026-12-02"}
    )
    assert len(out["detections"]) == 50
    assert out["truncated"] is True
    assert out["overlapped"] is False
    assert session.calls[0][1]["from"] == "2026-12-01"
    assert session.calls[0][1]["to"] == "2026-12-02"


def _public_species(sid: str, code: str) -> dict[str, Any]:
    return {
        "id": sid,
        "ebirdCode": code,
        "alpha": code.upper()[:4],
        "alpha6": "TURMIG" if code == "amerob" else "CYACYA",
        "imageCredit": '<a href="https://example.com/credit">Ada</a>',
        "imageLicense": "CC BY",
        "imageLicenseUrl": "https://creativecommons.org/licenses/by/4.0/",
        "ebirdUrl": f"https://ebird.org/species/{code}",
        "wikipediaUrl": "https://en.wikipedia.org/wiki/American_robin",
        "birdweatherUrl": f"https://app.birdweather.com/species/{sid}",
        "commonName": "",
    }


def _graphql(found: dict[str, Any] | None = None, exc: Exception | None = None) -> AsyncMock:
    graphql = AsyncMock()
    graphql.get_species_by_ids = AsyncMock(return_value=found or {}, side_effect=exc)
    return graphql


async def test_species_details_are_batched_cached_and_merged() -> None:
    other = _det(2, "Blue Jay")
    other["species"] = {**other["species"], "id": 8, "commonName": "Blue Jay"}
    client = BirdWeatherRestClient(
        _Session(lambda p, q: {"success": True, "detections": [_det(1), other]}),
        TOKEN,
        graphql_client=_graphql({"7": _public_species("7", "amerob"), "8": _public_species("8", "blujay")}),
    )
    out = await client.get_raw_detections("x", first=10)
    graphql = client._graphql
    graphql.get_species_by_ids.assert_awaited_once()
    assert set(graphql.get_species_by_ids.await_args.args[0]) == {"7", "8"}
    robin, jay = out["detections"]
    assert robin["cn"] == "American Robin"
    assert robin["spCode"] == "amerob"
    assert robin["alpha"] == "AMER"
    assert robin["alpha6"] == "TURMIG"
    assert robin["image_credit"] == "Ada"
    assert robin["image_credit_url"] == "https://example.com/credit"
    assert robin["image_license"] == "CC BY"
    assert robin["ebird_url"] == "https://ebird.org/species/amerob"
    assert robin["wikipedia_url"] == "https://en.wikipedia.org/wiki/American_robin"
    assert robin["birdweather_url"] == "https://app.birdweather.com/species/7"
    assert jay["spCode"] == "blujay"
    await client.get_raw_detections("x", first=10)
    graphql.get_species_by_ids.assert_awaited_once()


async def test_species_lookup_error_degrades_without_caching_a_placeholder(caplog) -> None:
    caplog.set_level(logging.DEBUG)
    graphql = _graphql(exc=BirdWeatherError("down"))
    client = BirdWeatherRestClient(
        _Session(lambda p, q: {"success": True, "detections": [_det(1)]}),
        TOKEN,
        graphql_client=graphql,
    )
    first = await client.get_raw_detections("x", first=10)
    assert first["detections"][0]["spCode"] == ""
    assert "7" not in client._species_meta
    assert TOKEN not in caplog.text
    await client.get_raw_detections("x", first=10)
    assert graphql.get_species_by_ids.await_count == 2


async def test_overview_merges_cached_species_details() -> None:
    def handler(path, params):
        if path == "stats":
            return {"success": True, "detections": 0, "species": 1}
        return {"success": True, "species": [_sp("American Robin", 3, id=7)]}

    client = BirdWeatherRestClient(
        _Session(handler),
        TOKEN,
        graphql_client=_graphql({"7": _public_species("7", "amerob")}),
    )
    today = date(2026, 12, 12)
    out = await client.get_overview(
        "x", today=today, new_species_cutoff=today - timedelta(days=30), baseline_days=30
    )
    top = out["today_top"][0]
    assert top["sp_code"] == "amerob"
    assert top["image_credit"] == "Ada"
    assert top["image_credit_url"] == "https://example.com/credit"
    assert top["species"] == "American Robin"


async def test_all_time_species_list_is_cached_per_day() -> None:
    calls = {"all": 0}

    def handler(path, params):
        if path == "stats":
            return {"success": True, "detections": 0, "species": 2}
        if params.get("period") == "all":
            calls["all"] += 1
            return {
                "success": True,
                "species": [_sp("American Robin", 4), _sp("American Robin", 9), _sp("Blue Jay", 1)],
            }
        return {"success": True, "species": [_sp("American Robin", 1)]}

    client, _ = _client(handler)
    today = date(2026, 12, 12)
    await client.get_overview(
        "x", today=today, new_species_cutoff=today - timedelta(days=30), baseline_days=30
    )
    assert await client.get_known_species("x", today=today) == ["American Robin", "Blue Jay"]
    await client.get_known_species("x", today=today)
    assert calls["all"] == 1
    assert await client.get_known_species("x", today=today + timedelta(days=1)) == [
        "American Robin",
        "Blue Jay",
    ]
    assert calls["all"] == 2



# --- timestamps match GraphQL's whole seconds ------------------------------- #


@pytest.mark.parametrize(
    ("rest", "expected"),
    [
        ("2026-12-18T17:58:58.500-06:00", "2026-12-18T17:58:58-06:00"),
        ("2026-12-18T17:58:58.000-06:00", "2026-12-18T17:58:58-06:00"),
        ("2026-12-18T23:58:58.250Z", "2026-12-18T23:58:58Z"),
        ("2026-12-18T23:58:58.000+00:00", "2026-12-18T23:58:58+00:00"),
        ("2026-12-18T17:58:58-06:00", "2026-12-18T17:58:58-06:00"),
        ("not a timestamp", "not a timestamp"),
        (None, None),
        (12345, 12345),
    ],
)
def test_graphql_detection_truncates_timestamp_to_whole_seconds(rest, expected) -> None:
    client, _ = _client(lambda p, q: {"success": True})
    node = _det(1)
    node["timestamp"] = rest
    assert client._graphql_detection(node)["timestamp"] == expected


def test_graphql_detection_leaves_a_missing_timestamp_missing() -> None:
    client, _ = _client(lambda p, q: {"success": True})
    node = _det(1)
    del node["timestamp"]
    assert "timestamp" not in client._graphql_detection(node)


async def test_graphql_buffered_event_is_not_duplicated_by_the_same_rest_detection(
    hass: HomeAssistant,
) -> None:
    """An entry that switches from GraphQL to REST keeps the events GraphQL
    buffered; the same detection read over REST must merge into them, not add
    a second copy because REST timestamps carry milliseconds."""
    from custom_components.birdweather.normalize import _build_recent_events

    from .coordinator_helpers import make_coordinator

    graphql_ts = "2026-12-18T17:58:58-06:00"
    coord = make_coordinator(hass=hass)
    graphql_raw = {
        "detections": [
            {
                "id": "1",
                "cn": "American Robin",
                "sn": "American Robin sci",
                "spCode": "amerob",
                "dt": graphql_ts,
            }
        ]
    }
    buffered = _build_recent_events(graphql_raw, {}, 1, lambda code: None, 25)
    assert coord._merge_event_buffer(buffered) is True
    assert len(coord._event_buffer) == 1

    for fraction in (".500", ".000"):
        node = _det(1)
        node["timestamp"] = "2026-12-18T17:58:58" + fraction + "-06:00"
        client = BirdWeatherRestClient(
            _Session(lambda p, q, node=node: {"success": True, "detections": [node]}),
            TOKEN,
            graphql_client=_graphql({"7": _public_species("7", "amerob")}),
        )
        rest_raw = await client.get_raw_detections("x", first=10)
        assert rest_raw["detections"][0]["dt"] == graphql_ts
        assert rest_raw["detections"][0]["spCode"] == "amerob"
        rest_events = _build_recent_events(rest_raw, {}, 1, lambda code: None, 25)
        coord._merge_event_buffer(rest_events)
        assert len(coord._event_buffer) == 1
        assert coord._event_buffer[0]["last_seen"] == graphql_ts
