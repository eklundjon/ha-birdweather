"""Tests for the BirdWeather GraphQL client and its pure helpers."""

from __future__ import annotations

import json
from unittest.mock import AsyncMock

import aiohttp
import pytest
from multidict import CIMultiDict, CIMultiDictProxy
from yarl import URL

from custom_components.birdweather.client import (
    BirdWeatherClient,
    BirdWeatherError,
    BirdWeatherNotFoundError,
    _clean_station,
    _haversine_km,
    _normalise_detection,
    _parse_image_credit,
    _species_attribution,
)

# ---- fake transport -------------------------------------------------------- #


class _Resp:
    def __init__(self, status=200, payload=None):
        self.status = status
        self._payload = payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def raise_for_status(self):
        if self.status >= 400:
            url = URL("https://app.birdweather.com/graphql")
            info = aiohttp.RequestInfo(
                url=url, method="POST", headers=CIMultiDictProxy(CIMultiDict()), real_url=url
            )
            raise aiohttp.ClientResponseError(info, (), status=self.status)

    async def json(self):
        return self._payload


class _Session:
    def __init__(self, resp=None, exc=None):
        self._resp = resp
        self._exc = exc

    def post(self, url, json=None, headers=None):
        if self._exc is not None:
            raise self._exc
        return self._resp


def _client(resp=None, exc=None) -> BirdWeatherClient:
    return BirdWeatherClient(_Session(resp, exc))


# ---- _query contract ------------------------------------------------------- #


async def test_query_returns_data() -> None:
    c = _client(_Resp(payload={"data": {"station": {"id": "1"}}}))
    out = await c._query("q", {})
    assert out == {"station": {"id": "1"}}


async def test_query_transport_error_wrapped() -> None:
    c = _client(exc=aiohttp.ClientError("boom"))
    with pytest.raises(BirdWeatherError, match="transport error"):
        await c._query("q", {})


async def test_query_timeout_wrapped() -> None:
    c = _client(exc=TimeoutError())
    with pytest.raises(BirdWeatherError, match="timed out"):
        await c._query("q", {})


async def test_query_invalid_json_wrapped() -> None:
    c = _client(_Resp())
    c._session._resp.json = AsyncMock(side_effect=json.JSONDecodeError("x", "{", 1))
    with pytest.raises(BirdWeatherError, match="invalid JSON"):
        await c._query("q", {})


@pytest.mark.parametrize("payload", [None, []])
async def test_query_non_object_reply_raises(payload) -> None:
    # resp.json() returns None for an empty body.
    c = _client(_Resp(payload=payload))
    with pytest.raises(BirdWeatherError, match="unexpected response"):
        await c._query("q", {})


async def test_query_graphql_errors_raise() -> None:
    c = _client(_Resp(payload={"errors": [{"message": "bad"}], "data": None}))
    with pytest.raises(BirdWeatherError):
        await c._query("q", {})


async def test_query_http_404_is_not_found() -> None:
    # station(id:) for an ID the public API doesn't return: HTTP 404, HTML body.
    with pytest.raises(BirdWeatherNotFoundError) as exc:
        await _client(_Resp(status=404))._query("q", {})
    assert isinstance(exc.value, BirdWeatherError)


async def test_query_other_http_errors_are_not_not_found() -> None:
    with pytest.raises(BirdWeatherError) as exc:
        await _client(_Resp(status=500))._query("q", {})
    assert not isinstance(exc.value, BirdWeatherNotFoundError)


async def test_get_station_is_none_when_the_api_answers_404() -> None:
    assert await _client(_Resp(status=404)).get_station("999999999") is None


async def test_get_station_still_raises_on_other_failures() -> None:
    with pytest.raises(BirdWeatherError):
        await _client(_Resp(status=500)).get_station("42")
    with pytest.raises(BirdWeatherError):
        await _client(exc=aiohttp.ClientError("boom")).get_station("42")


async def test_get_station_clean_or_none() -> None:
    c = _client(_Resp(payload={"data": {"station": {"id": "42", "name": "  Backyard "}}}))
    assert (await c.get_station("42"))["name"] == "Backyard"
    c = _client(_Resp(payload={"data": {"station": None}}))
    assert await c.get_station("42") is None


class _SpeciesPages:
    def __init__(self, payloads: list[dict]) -> None:
        self._payloads = list(payloads)
        self.calls: list[dict] = []

    def post(self, url, json=None, headers=None):
        self.calls.append(json)
        return _Resp(payload=self._payloads.pop(0))


async def test_species_by_ids_batches_and_skips_rows_without_an_id(monkeypatch) -> None:
    monkeypatch.setattr(
        "custom_components.birdweather.client._SPECIES_ID_BATCH", 2
    )
    session = _SpeciesPages(
        [
            {
                "data": {
                    "allSpecies": {
                        "nodes": [
                            {"id": "1", "ebirdCode": "amerob"},
                            {"id": 2, "commonName": "Two"},
                            "skip",
                            {"commonName": "no id"},
                        ]
                    }
                }
            },
            {"data": {"allSpecies": {"nodes": [{"id": "3", "alpha": "BLJA"}]}}},
        ]
    )
    found = await BirdWeatherClient(session).get_species_by_ids(
        ["1", "1", "  ", None, "2", "3"]  # type: ignore[list-item]
    )
    assert set(found) == {"1", "2", "3"}
    assert found["2"]["commonName"] == "Two"
    assert [call["variables"] for call in session.calls] == [
        {"ids": ["1", "2"], "first": 2},
        {"ids": ["3"], "first": 1},
    ]
    query = session.calls[0]["query"]
    assert "allSpecies(ids: $ids, first: $first)" in query
    assert "nodes {" in query
    for field in ("ebirdCode", "alpha", "alpha6", "thumbnailUrl", "imageCredit", "ebirdUrl", "birdweatherUrl"):
        assert field in query


async def test_species_by_ids_with_nothing_to_ask_makes_no_request() -> None:
    session = _SpeciesPages([])
    assert await BirdWeatherClient(session).get_species_by_ids([]) == {}
    assert session.calls == []


# ---- _parse_image_credit --------------------------------------------------- #


def test_parse_image_credit_extracts_text_and_href() -> None:
    raw = '<a href="//commons.wikimedia.org/wiki/User:Foo">Foo</a>'
    text, url = _parse_image_credit(raw)
    assert text == "Foo"
    assert url == "https://commons.wikimedia.org/wiki/User:Foo"  # protocol-relative fixed


def test_parse_image_credit_strips_tags_unescapes() -> None:
    text, url = _parse_image_credit("Jane &amp; John")
    assert text == "Jane & John"
    assert url is None


def test_parse_image_credit_empty() -> None:
    assert _parse_image_credit(None) == (None, None)
    assert _parse_image_credit("") == (None, None)


# ---- _species_attribution -------------------------------------------------- #


def test_species_attribution_maps_fields() -> None:
    sp = {
        "imageCredit": '<a href="https://x.test/u">Pat</a>',
        "imageLicense": "CC BY-SA 4.0",
        "imageLicenseUrl": "https://creativecommons.org/x",
    }
    out = _species_attribution(sp)
    assert out == {
        "image_credit": "Pat",
        "image_credit_url": "https://x.test/u",
        "image_license": "CC BY-SA 4.0",
        "image_license_url": "https://creativecommons.org/x",
    }


# ---- _clean_station -------------------------------------------------------- #


def test_clean_station_name_fallback() -> None:
    out = _clean_station({"id": "7", "name": "   "})
    assert out["name"] == "Station 7"


def test_clean_station_passes_through() -> None:
    node = {"id": "7", "name": "Yard", "type": "puc", "country": "US",
            "state": "MN", "coords": {"lat": 1, "lon": 2}, "latestDetectionAt": "t"}
    out = _clean_station(node)
    assert out["type"] == "puc"
    assert out["coords"] == {"lat": 1, "lon": 2}
    assert out["latest_detection_at"] == "t"


# ---- _normalise_detection (singular) --------------------------------------- #


def test_normalise_detection_maps_species_and_extras() -> None:
    node = {
        "species": {
            "commonName": "American Robin", "scientificName": "Turdus migratorius",
            "ebirdCode": "amerob", "imageUrl": "i.jpg", "thumbnailUrl": "t.jpg",
            "ebirdUrl": "e", "wikipediaUrl": "w",
            "imageCredit": '<a href="//commons.wikimedia.org/wiki/User:Cred">Cred</a>',
        },
        "timestamp": "2026-06-01T12:00:00Z",
        "confidence": 0.9, "score": 1, "certainty": "likely",
        "soundscape": {"url": "s.mp3"},
    }
    out = _normalise_detection(node)
    assert out["species"] == "American Robin"
    assert out["sp_code"] == "amerob"
    assert out["audio_url"] == "s.mp3"
    assert out["confidence"] == 0.9
    assert out["image_credit"] == "Cred"
    assert out["image_credit_url"] == "https://commons.wikimedia.org/wiki/User:Cred"


def test_normalise_detection_handles_missing_species() -> None:
    out = _normalise_detection({"timestamp": "t"})
    assert out["species"] is None
    assert out["audio_url"] is None


# ---- _haversine_km --------------------------------------------------------- #


def test_haversine_zero_distance() -> None:
    assert _haversine_km(45.0, -93.0, 45.0, -93.0) == pytest.approx(0.0, abs=1e-9)


def test_haversine_known_distance() -> None:
    # ~1 deg of latitude is ~111 km.
    assert _haversine_km(45.0, -93.0, 46.0, -93.0) == pytest.approx(111.2, abs=1.0)
