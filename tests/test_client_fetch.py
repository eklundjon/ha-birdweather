"""Tests for the BirdWeatherClient data-fetch/parse methods.

Each method issues one GraphQL query and shapes the response; these feed a
canned `{"data": {...}}` payload through a fake session and assert the parse.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from email.utils import format_datetime

import aiohttp
import pytest
from multidict import CIMultiDict, CIMultiDictProxy
from yarl import URL

from custom_components.birdweather import client as client_module
from custom_components.birdweather.client import (
    BirdWeatherClient,
    BirdWeatherError,
    BirdWeatherNotFoundError,
    retry_after_seconds,
)


class _Resp:
    def __init__(self, payload):
        self._payload = payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def raise_for_status(self):
        return None

    async def json(self):
        return self._payload


class _Session:
    def __init__(self, data):
        self._data = data

    def post(self, url, json=None, headers=None, timeout=None):
        return _Resp({"data": self._data})


class _PagedSession:
    """Serves one canned payload per request, in order, and records each
    request's GraphQL body, for exercising cursor pagination."""

    def __init__(self, pages):
        self._pages = list(pages)
        self.requests: list[dict] = []

    def post(self, url, json=None, headers=None, timeout=None):
        self.requests.append(json)
        return _Resp({"data": self._pages.pop(0)})


def _client(data) -> BirdWeatherClient:
    return BirdWeatherClient(_Session(data))


def _species(cn, sci="Sci", code="code"):
    return {
        "commonName": cn, "scientificName": sci, "ebirdCode": code,
        "alpha": "ALPH", "alpha6": "ALPHA6", "imageUrl": "i.jpg",
        "ebirdUrl": "e", "wikipediaUrl": "w", "birdweatherUrl": "bw",
        "imageCredit": '<a href="https://x/u">Pat</a>',
        "imageLicense": "CC BY-SA 4.0", "imageLicenseUrl": "https://cc/x",
    }


# ---- get_raw_detections ----------------------------------------------- #


async def test_get_raw_detections_emits_pipeline_shape() -> None:
    data = {"station": {"detections": {"nodes": [
        {"species": _species("Barred Owl", code="brdowl"), "timestamp": "2026-06-01T00:00:00Z",
         "soundscape": {"url": "owl.mp3"}, "confidence": 0.7},
    ]}}}
    out = await _client(data).get_raw_detections("1")
    assert "detections" in out
    rec = out["detections"][0]
    # Haikubox raw keys, with the BirdWeather extras threaded alongside.
    assert rec["cn"] == "Barred Owl"
    assert rec["spCode"] == "brdowl"
    assert rec["dt"] == "2026-06-01T00:00:00Z"
    assert rec["audio"] == "owl.mp3"
    assert rec["image_credit"] == "Pat"


@pytest.mark.parametrize("method", ["get_raw_detections", "get_baseline_count"])
async def test_inaccessible_station_raises(method) -> None:
    with pytest.raises(BirdWeatherNotFoundError, match="station not found"):
        await getattr(_client({"station": None}), method)("1")


async def test_accessible_station_without_detections() -> None:
    data = {"station": {"detections": {"nodes": []}, "topSpecies": []}}
    client = _client(data)
    assert await client.get_raw_detections("1") == {
        "detections": [], "truncated": False, "overlapped": False
    }
    assert await client.get_baseline_count("1") == []


def _detection_page(ids, *, cursor=None, has_next=False):
    return {"station": {"detections": {
        "nodes": [{"id": str(i), "species": _species("Robin")} for i in ids],
        "pageInfo": {"endCursor": cursor, "hasNextPage": has_next},
    }}}


async def test_detection_pagination_respects_total_and_page_size() -> None:
    session = _PagedSession([
        _detection_page(range(100), cursor="page-1", has_next=True),
        _detection_page(range(100, 150), cursor="page-2", has_next=True),
    ])
    result = await BirdWeatherClient(session).get_raw_detections("1", first=150)
    assert len(result["detections"]) == 150
    assert [r["variables"] for r in session.requests] == [
        {"id": "1", "first": 100, "after": None},
        {"id": "1", "first": 50, "after": "page-1"},
    ]
    assert "pageInfo { hasNextPage endCursor }" in session.requests[0]["query"]


async def test_raw_detections_default_fetches_three_pages() -> None:
    session = _PagedSession([
        _detection_page(range(i * 100, (i + 1) * 100), cursor=f"p{i}", has_next=True)
        for i in range(3)
    ])
    result = await BirdWeatherClient(session).get_raw_detections("1")
    assert len(result["detections"]) == 300
    assert len(session.requests) == 3


async def test_detection_pagination_deduplicates_overlapping_ids() -> None:
    session = _PagedSession([
        _detection_page(range(100), cursor="page-1", has_next=True),
        _detection_page([99, *range(100, 199)], cursor="page-2", has_next=True),
    ])
    result = await BirdWeatherClient(session).get_raw_detections("1", first=200)
    assert len(result["detections"]) == 199
    assert len(session.requests) == 2


@pytest.mark.parametrize("cursor", [None, "", 123])
async def test_detection_pagination_stops_without_valid_cursor(cursor) -> None:
    session = _PagedSession([_detection_page(range(100), cursor=cursor, has_next=True)])
    result = await BirdWeatherClient(session).get_raw_detections("1")
    assert len(result["detections"]) == 100
    assert len(session.requests) == 1


@pytest.mark.parametrize("cursors", [["a", "a"], ["a", "b", "a"]])
async def test_detection_pagination_stops_on_repeated_cursor(cursors) -> None:
    session = _PagedSession([
        _detection_page(range(i * 100, (i + 1) * 100), cursor=cursor, has_next=True)
        for i, cursor in enumerate(cursors)
    ])
    result = await BirdWeatherClient(session).get_raw_detections("1", first=400)
    assert len(result["detections"]) == len(cursors) * 100
    assert len(session.requests) == len(cursors)


@pytest.mark.parametrize("second_ids", [[], range(100)])
async def test_detection_pagination_stops_without_new_data(second_ids) -> None:
    session = _PagedSession([
        _detection_page(range(100), cursor="a", has_next=True),
        _detection_page(second_ids, cursor="b", has_next=True),
    ])
    result = await BirdWeatherClient(session).get_raw_detections("1")
    assert len(result["detections"]) == 100
    assert len(session.requests) == 2


async def test_detection_pagination_stops_at_last_page() -> None:
    session = _PagedSession([_detection_page(range(40), cursor="a", has_next=False)])
    result = await BirdWeatherClient(session).get_raw_detections("1")
    assert len(result["detections"]) == 40
    assert len(session.requests) == 1


@pytest.mark.parametrize("first", [0, -1])
async def test_detection_pagination_nonpositive_limit_does_not_fetch(first) -> None:
    session = _PagedSession([])
    result = await BirdWeatherClient(session).get_raw_detections("1", first=first)
    assert result["detections"] == []
    assert session.requests == []


async def test_detection_pagination_truncates_oversized_response() -> None:
    session = _PagedSession([_detection_page(range(100))])
    result = await BirdWeatherClient(session).get_raw_detections("1", first=20)
    assert len(result["detections"]) == 20
    assert session.requests[0]["variables"]["first"] == 20


async def test_raw_detections_carry_classification_and_behavior() -> None:
    bat = {"species": {**_species("Bats", code=None), "classification": "bat"},
           "timestamp": "t", "behavior": "Search/Clutter",
           "behaviorCode": "bat_search_clutter", "behaviorConfidence": 0.6}
    bird = {"species": {**_species("Robin"), "classification": "avian"}, "timestamp": "t"}
    rows = (await _client({"station": {"detections": {"nodes": [bat, bird]}}})
            .get_raw_detections("1"))["detections"]
    assert rows[0]["classification"] == "bat"
    assert rows[0]["behavior_code"] == "bat_search_clutter"
    assert rows[0]["behavior_confidence"] == 0.6
    assert rows[1]["classification"] == "bird"
    assert rows[1]["behavior"] is None


async def test_raw_detections_pass_the_class_filter() -> None:
    session = _PagedSession([_detection_page(range(3))])
    await BirdWeatherClient(session).get_raw_detections("1", classifications=["bat"])
    assert session.requests[0]["variables"]["classifications"] == ["bat"]


@pytest.mark.parametrize(
    ("edition", "bat_detections", "expected"),
    [("bat", 0, True), ("standard", 12, True), ("standard", 0, False), (None, None, False)],
)
async def test_station_has_bats(edition, bat_detections, expected) -> None:
    data = {"station": {"edition": edition}, "counts": {"detections": bat_detections}}
    assert await _client(data).station_has_bats("1") is expected


# ---- get_baseline_count ---------------------------------------------------- #


async def test_get_baseline_count_keys_by_common_name() -> None:
    data = {"station": {"id": "1"}, "topSpecies": [
        {"species": {"commonName": "Robin"}, "count": 50},
        {"species": {"commonName": None}, "count": 9},  # skipped (no name)
        {"species": {"commonName": "Owl"}, "count": 3},
    ]}
    out = await _client(data).get_baseline_count("1", months=2)
    assert out == [{"bird": "Robin", "count": 50}, {"bird": "Owl", "count": 3}]


async def test_get_baseline_count_asks_for_birds_only() -> None:
    session = _PagedSession([{"station": {"id": "1"}, "topSpecies": []}])
    await BirdWeatherClient(session).get_baseline_count("1")
    assert 'classifications: ["avian"]' in session.requests[0]["query"]
    assert session.requests[0]["variables"]["ids"] == ["1"]


async def test_get_baseline_count_sends_an_int_period() -> None:
    """Options saved by earlier versions hold floats; GraphQL's Int rejects 2.0."""
    session = _PagedSession([{"station": {"id": "1"}, "topSpecies": []}])
    await BirdWeatherClient(session).get_baseline_count("1", months=2.0)
    count = session.requests[0]["variables"]["period"]["count"]
    assert count == 2 and type(count) is int


# ---- get_known_species ----------------------------------------------------- #


async def test_get_known_species_returns_each_name_once() -> None:
    data = {"topSpecies": [
        {"species": {"commonName": "Robin"}},
        {"species": {"commonName": None}},  # skipped (no name)
        {"species": None},                  # skipped
        {"species": {"commonName": "Owl"}},
        {"species": {"commonName": "Robin"}},  # repeated name
    ]}
    out = await _client(data).get_known_species("1", today=date(2026, 6, 1))
    assert out == ["Robin", "Owl"]


@pytest.mark.parametrize("data", [{}, {"topSpecies": None}, {"topSpecies": []}])
async def test_get_known_species_empty(data) -> None:
    assert await _client(data).get_known_species("1", today=date(2026, 6, 1)) == []


async def test_get_known_species_asks_for_the_whole_history_of_birds() -> None:
    session = _PagedSession([{"topSpecies": []}])
    await BirdWeatherClient(session).get_known_species("7", today=date(2026, 6, 1))
    req = session.requests[0]
    assert 'classifications: ["avian"]' in req["query"]
    assert req["variables"]["ids"] == ["7"]
    # An all-time window ending today, and a limit well above a station's life list.
    assert req["variables"]["period"] == {"from": "2015-01-01", "to": "2026-06-01"}
    assert req["variables"]["limit"] >= 1000


async def test_get_known_species_returns_a_long_list_whole() -> None:
    names = [f"Species {i}" for i in range(250)]
    data = {"topSpecies": [{"species": {"commonName": n}} for n in names]}
    assert await _client(data).get_known_species("1", today=date(2026, 6, 1)) == names


# ---- get_overview ---------------------------------------------------------- #


async def test_get_overview_derives_scalars_and_today_top() -> None:
    data = {
        "station": {"earliestDetectionAt": "2024-01-01T08:30:00-05:00"},
        "today": {"detections": 142, "species": 12},
        "baseline": {"detections": 880},  # / baseline_days(10) = 88.0
        "todayTop": [
            {"species": _species("Robin"), "count": 120},
            {"species": {"commonName": None}, "count": 5},  # nameless → skipped
        ],
        "life": {"species": 57},
        "recent": [{"species": {"commonName": "Robin"}}, {"species": {"commonName": "Owl"}}],
        "hist": [{"species": {"commonName": "Robin"}}],  # Owl is new in the window
        "batToday": {"detections": 37},
        "batTop": [{"species": _species("Bats", code=None), "count": 37}],
    }
    out = await _client(data).get_overview(
        "1", today=date(2026, 6, 1), new_species_cutoff=date(2026, 5, 2), baseline_days=10
    )
    assert out["today_total"] == 142
    assert out["today_species_count"] == 12
    assert out["lifetime_species"] == 57
    assert out["typical_daily"] == 88.0
    assert out["new_species_window"] == 1  # recent - hist = {Owl}
    assert out["known_species"] == ["Owl", "Robin"]  # recent | hist
    assert out["history_earliest"] == "2024-01-01T08:30:00-05:00"
    assert out["today_top"][0]["species"] == "Robin"
    assert out["today_top"][0]["image_credit"] == "Pat"
    assert out["today_top"][0]["classification"] == "bird"
    assert out["bat_today_total"] == 37
    assert [(r["species"], r["count"], r["classification"]) for r in out["bat_today_top"]] == [
        ("Bats", 37, "bat")
    ]


@pytest.mark.parametrize(("alias", "limit"), [("recent", 1000), ("hist", 2000)])
async def test_get_overview_withholds_known_species_from_a_full_list(alias, limit) -> None:
    # A list that fills its row limit may have been cut short.
    data = {
        "recent": [{"species": {"commonName": "Robin"}}],
        "hist": [{"species": {"commonName": "Robin"}}],
    }
    data[alias] = [{"species": {"commonName": f"Bird {i}"}} for i in range(limit)]
    out = await _client(data).get_overview(
        "1", today=date(2026, 6, 1), new_species_cutoff=date(2026, 5, 2), baseline_days=10
    )
    assert out["known_species"] is None


def test_overview_species_limits_match_the_query() -> None:
    for alias, limit in (
        ("recent", client_module._RECENT_SPECIES_LIMIT),
        ("hist", client_module._HIST_SPECIES_LIMIT),
    ):
        line = next(
            ln for ln in client_module._OVERVIEW_QUERY.splitlines()
            if ln.strip().startswith(alias + ":")
        )
        assert f"limit: {limit})" in line, alias


async def test_get_overview_bird_figures_are_birds_only() -> None:
    """Every bird aggregate is filtered to BirdWeather's avian class."""
    session = _PagedSession([{}])
    await BirdWeatherClient(session).get_overview(
        "1", today=date(2026, 6, 1), new_species_cutoff=date(2026, 5, 2), baseline_days=10
    )
    query = session.requests[0]["query"]
    for alias in ("today", "baseline", "life", "todayTop", "recent", "hist"):
        line = next(ln for ln in query.splitlines() if ln.strip().startswith(alias + ":"))
        assert 'classifications: ["avian"]' in line, alias
    for alias in ("batToday", "batTop"):
        line = next(ln for ln in query.splitlines() if ln.strip().startswith(alias + ":"))
        assert 'classifications: ["bat"]' in line, alias


async def test_get_overview_typical_daily_none_without_baseline() -> None:
    data = {"station": {}, "today": {}, "baseline": {"detections": 0}}
    out = await _client(data).get_overview(
        "1", today=date(2026, 6, 1), new_species_cutoff=date(2026, 5, 2), baseline_days=10
    )
    assert out["typical_daily"] is None
    assert out["today_total"] == 0
    assert out["bat_today_total"] == 0
    assert out["bat_today_top"] == []


# ---- get_sensors ----------------------------------------------------------- #


async def test_get_sensors_splits_suites() -> None:
    data = {"station": {"sensors": {
        "environment": {"temperature": 21}, "light": {"clear": 100}, "system": None,
    }}}
    out = await _client(data).get_sensors("1")
    assert out["environment"] == {"temperature": 21}
    assert out["light"] == {"clear": 100}
    assert out["system"] is None


async def test_get_sensors_absent() -> None:
    out = await _client({"station": {"sensors": None}}).get_sensors("1")
    assert out == {"environment": None, "light": None, "system": None}


# ---- get_time_of_day ------------------------------------------------------- #


async def test_get_time_of_day_folds_halfhour_bins_to_hours() -> None:
    data = {"timeOfDayDetectionCounts": [
        {"species": {"commonName": "Robin"}, "bins": [
            {"key": "7.0", "count": 3}, {"key": "7.5", "count": 2},  # both → hour 7
            {"key": "8.0", "count": 1},
            {"key": "bad", "count": 9},  # unparseable → skipped
            {"key": "25", "count": 9},   # out of range → skipped
        ]},
        {"species": {"commonName": None}, "bins": []},  # nameless → skipped
        {"species": {"commonName": "Bats", "classification": "bat"}, "bins": [
            {"key": "7.0", "count": 40},  # bats stay out of the bird curves
        ]},
    ]}
    out = await _client(data).get_time_of_day("1", days=7)
    robin = out["by_species"]["Robin"]
    assert robin[7] == 5
    assert robin[8] == 1
    assert out["station"][7] == 5  # station curve is the per-hour sum
    assert sum(out["station"]) == 6
    assert "Bats" not in out["by_species"]


# ---- get_daily_history ----------------------------------------------------- #


async def test_get_daily_history_rows() -> None:
    data = {"dailyDetectionCounts": [
        {"date": "2026-06-01", "total": 90, "counts": [
            {"count": 30, "species": {"classification": "avian"}},
            {"count": 15, "species": {"classification": "avian"}},
            {"count": 5, "species": {}},  # no classification → treated as a bird
            {"count": 40, "species": {"classification": "bat"}},  # left out
        ]},
        {"date": None, "total": 9, "counts": []},  # no date → skipped
    ]}
    out = await _client(data).get_daily_history("1", date(2026, 6, 1), date(2026, 6, 2))
    assert out == [{"date": "2026-06-01", "total": 50, "species": 3}]


# ---- search / nearby ------------------------------------------------------- #


async def test_search_stations_cleans_nodes() -> None:
    data = {"stations": {"nodes": [
        {"id": "7", "name": "  Yard ", "type": "puc", "coords": {"lat": 1, "lon": 2}},
    ]}}
    out = await _client(data).search_stations(query="yard")
    assert out[0]["name"] == "Yard"
    assert out[0]["type"] == "puc"


async def test_nearby_stations_sorts_by_distance() -> None:
    data = {"stations": {"nodes": [
        {"id": "far", "name": "Far", "coords": {"lat": 46.0, "lon": -93.0}},
        {"id": "near", "name": "Near", "coords": {"lat": 45.01, "lon": -93.0}},
        {"id": "nocoord", "name": "Unknown", "coords": None},
        {"id": "nolon", "name": "Half", "coords": {"lat": 45.0, "lon": None}},
    ]}}
    out = await _client(data).nearby_stations(45.0, -93.0, radius_km=200)
    # Nearest first; stations without both coordinates sort last with
    # distance None.
    assert [s["id"] for s in out] == ["near", "far", "nocoord", "nolon"]
    assert out[0]["distance_km"] < out[1]["distance_km"]
    assert out[2]["distance_km"] is None
    assert out[3]["distance_km"] is None


def _rate_limited_error(retry_after: str | None) -> aiohttp.ClientResponseError:
    url = URL("https://app.birdweather.com/graphql")
    headers = {"Retry-After": retry_after} if retry_after is not None else {}
    return aiohttp.ClientResponseError(
        aiohttp.RequestInfo(url, "POST", CIMultiDictProxy(CIMultiDict()), url),
        (),
        status=429,
        message="Too Many Requests",
        headers=headers,
    )


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        ("120", 120.0),
        ("0", 0.0),
        (None, None),
        ("", None),
        ("soon", None),
        ("86400", 3600.0),  # capped at an hour
        ("Wed, 21 Oct 2015 07:28:00 GMT", 0.0),  # a date in the past
    ],
)
def test_retry_after_seconds(header, expected) -> None:
    assert retry_after_seconds(_rate_limited_error(header)) == expected


def test_retry_after_seconds_http_date() -> None:
    when = datetime.now(UTC) + timedelta(seconds=900)
    seconds = retry_after_seconds(_rate_limited_error(format_datetime(when, usegmt=True)))
    assert 890 <= seconds <= 900


async def test_query_carries_retry_after_on_http_error() -> None:
    """An HTTP error surfaces as BirdWeatherError with the API's Retry-After."""

    class _RateLimitedResp(_Resp):
        def raise_for_status(self):
            raise _rate_limited_error("1800")

    class _RateLimitedSession:
        def post(self, url, json=None, headers=None, timeout=None):
            return _RateLimitedResp({})

    client = BirdWeatherClient(_RateLimitedSession())
    with pytest.raises(BirdWeatherError) as excinfo:
        await client.get_raw_detections("1", first=10)
    assert excinfo.value.retry_after == 1800


# ---- time-windowed detection fetches ---------------------------------------- #

_WINDOW = {"count": 24, "unit": "hour"}


async def test_windowed_fetch_sends_the_period_and_pages_through_the_window() -> None:
    session = _PagedSession([
        _detection_page(range(0, 100), cursor="p1", has_next=True),
        _detection_page(range(100, 200), cursor="p2", has_next=True),
        _detection_page(range(200, 250), cursor="p3", has_next=False),
    ])
    result = await BirdWeatherClient(session).get_raw_detections(
        "1", first=2000, classifications=["avian"], period=_WINDOW
    )
    # More than the old 300-detection cap: every detection in the window.
    assert len(result["detections"]) == 250
    assert result["truncated"] is False
    assert [r["variables"] for r in session.requests] == [
        {"id": "1", "first": 100, "after": None, "classifications": ["avian"], "period": _WINDOW},
        {"id": "1", "first": 100, "after": "p1", "classifications": ["avian"], "period": _WINDOW},
        {"id": "1", "first": 100, "after": "p2", "classifications": ["avian"], "period": _WINDOW},
    ]
    assert "period: $period" in session.requests[0]["query"]


async def test_windowed_fetch_beyond_three_pages() -> None:
    pages = [
        _detection_page(range(i * 100, (i + 1) * 100), cursor=f"p{i}", has_next=i < 9)
        for i in range(10)
    ]
    session = _PagedSession(pages)
    result = await BirdWeatherClient(session).get_raw_detections(
        "1", first=2000, period=_WINDOW
    )
    assert len(result["detections"]) == 1000
    assert result["truncated"] is False
    assert len(session.requests) == 10


async def test_safety_limit_caps_requests_and_reports_truncation() -> None:
    # An endless feed: the safety limit, not the API, ends the fetch.
    session = _PagedSession([
        _detection_page(range(i * 100, (i + 1) * 100), cursor=f"p{i}", has_next=True)
        for i in range(30)
    ])
    result = await BirdWeatherClient(session).get_raw_detections(
        "1", first=500, period=_WINDOW
    )
    assert len(result["detections"]) == 500
    assert result["truncated"] is True
    assert len(session.requests) == 5


async def test_limit_exactly_matching_the_window_is_not_truncated() -> None:
    session = _PagedSession([_detection_page(range(100), cursor="a", has_next=False)])
    result = await BirdWeatherClient(session).get_raw_detections(
        "1", first=100, period=_WINDOW
    )
    assert len(result["detections"]) == 100
    assert result["truncated"] is False


async def test_oversized_page_beyond_the_limit_counts_as_truncated() -> None:
    session = _PagedSession([_detection_page(range(100), has_next=False)])
    result = await BirdWeatherClient(session).get_raw_detections(
        "1", first=20, period=_WINDOW
    )
    assert len(result["detections"]) == 20
    assert result["truncated"] is True


async def test_unusable_cursor_with_more_pages_reports_truncation() -> None:
    session = _PagedSession([_detection_page(range(100), cursor=None, has_next=True)])
    result = await BirdWeatherClient(session).get_raw_detections(
        "1", first=500, period=_WINDOW
    )
    assert len(result["detections"]) == 100
    assert result["truncated"] is True


async def test_page_budget_exhausted_by_duplicates_reports_truncation() -> None:
    # Overlapping pages shrink the haul below the limit; the page budget ends
    # the loop with more still available.
    session = _PagedSession([
        _detection_page(range(100), cursor="a", has_next=True),
        _detection_page([99, *range(100, 199)], cursor="b", has_next=True),
    ])
    result = await BirdWeatherClient(session).get_raw_detections(
        "1", first=200, period=_WINDOW
    )
    assert len(result["detections"]) == 199
    assert result["truncated"] is True


async def test_unwindowed_fetch_sends_no_period() -> None:
    session = _PagedSession([_detection_page(range(3))])
    await BirdWeatherClient(session).get_raw_detections("1")
    assert "period" not in session.requests[0]["variables"]


# ---- station time zone ------------------------------------------------------ #


@pytest.mark.parametrize(
    ("station", "expected"),
    [
        ({"timezone": "Pacific/Auckland"}, "Pacific/Auckland"),
        ({"timezone": "  America/Los_Angeles "}, "America/Los_Angeles"),
        ({"timezone": ""}, None),
        ({"timezone": "   "}, None),
        ({"timezone": None}, None),
        ({"timezone": 5}, None),
        ({}, None),
        (None, None),
    ],
)
async def test_get_station_timezone(station, expected) -> None:
    assert await _client({"station": station}).get_station_timezone("1") == expected


async def test_station_timezone_has_its_own_query() -> None:
    session = _PagedSession([{"station": {"timezone": "UTC"}}])
    await BirdWeatherClient(session).get_station_timezone("1")
    assert session.requests[0]["variables"] == {"id": "1"}
    assert "timezone" in session.requests[0]["query"]


@pytest.mark.parametrize(
    ("station", "expected"),
    [
        ({"type": "puc", "edition": "bat"}, "PUC (bat edition)"),
        ({"type": "puc", "edition": "standard"}, "PUC (standard edition)"),
        ({"type": "puc", "edition": None}, "PUC"),
        ({"type": "birdnetpi", "edition": None}, "BirdNET-Pi"),
        ({"type": "stream_youtube"}, "YouTube stream"),
        ({"type": "satellite", "edition": ""}, "satellite"),
        ({"type": "", "edition": "bat"}, None),
        ({"type": None}, None),
        (None, None),
    ],
)
async def test_get_station_model(station, expected) -> None:
    assert await _client({"station": station}).get_station_model("1") == expected


async def test_station_model_has_its_own_query() -> None:
    session = _PagedSession([{"station": {"type": "puc", "edition": "bat"}}])
    await BirdWeatherClient(session).get_station_model("1")
    assert session.requests[0]["variables"] == {"id": "1"}
    assert "station(id: $id) { type edition }" in session.requests[0]["query"]


async def test_overview_periods_carry_the_timezone() -> None:
    session = _PagedSession([{}])
    await BirdWeatherClient(session).get_overview(
        "1", today=date(2026, 12, 13), new_species_cutoff=date(2026, 11, 13),
        baseline_days=30, timezone="Pacific/Auckland",
    )
    variables = session.requests[0]["variables"]
    periods = {k: variables[k] for k in ("today", "baseline", "life", "recent", "hist")}
    assert all(p["timezone"] == "Pacific/Auckland" for p in periods.values())
    assert periods["recent"] == {
        "from": "2026-11-13", "to": "2026-12-13", "timezone": "Pacific/Auckland",
    }
    # hist ends the day before recent starts, so the cutoff day isn't in both.
    assert periods["hist"]["to"] == "2026-11-12"


async def test_overview_without_a_timezone_leaves_periods_untouched() -> None:
    session = _PagedSession([{}])
    await BirdWeatherClient(session).get_overview(
        "1", today=date(2026, 12, 13), new_species_cutoff=date(2026, 11, 13),
        baseline_days=30,
    )
    variables = session.requests[0]["variables"]
    assert all("timezone" not in variables[k] for k in ("today", "baseline", "life", "recent", "hist"))


# ---- incremental windowed fetch ---------------------------------------------- #


def _ids(result) -> list[str]:
    return [d["id"] for d in result["detections"]]


async def test_raw_detections_carry_the_detection_id() -> None:
    session = _PagedSession([_detection_page([7, 8])])
    result = await BirdWeatherClient(session).get_raw_detections("1")
    assert _ids(result) == ["7", "8"]


async def test_steady_state_incremental_poll_makes_one_request() -> None:
    session = _PagedSession([
        _detection_page(["new", *range(0, 99)], cursor="p1", has_next=True),
    ])
    result = await BirdWeatherClient(session).get_raw_detections(
        "1", first=2000, classifications=["avian"], period=_WINDOW,
        stop_at_ids={str(i) for i in range(0, 300)},
    )
    assert len(session.requests) == 1
    assert result["overlapped"] is True
    assert result["truncated"] is False
    assert _ids(result)[0] == "new"


async def test_incremental_poll_pages_until_it_overlaps() -> None:
    # More than a page of new detections since the last good poll (e.g. after
    # a failed poll), so paging goes on until a held ID shows up.
    session = _PagedSession([
        _detection_page(range(1000, 1100), cursor="p1", has_next=True),
        _detection_page(range(1100, 1200), cursor="p2", has_next=True),
        _detection_page([*range(1200, 1250), "held", *range(1250, 1299)], cursor="p3", has_next=True),
        _detection_page(range(1300, 1400), cursor="p4", has_next=True),
    ])
    result = await BirdWeatherClient(session).get_raw_detections(
        "1", first=2000, period=_WINDOW, stop_at_ids={"held", "older"},
    )
    assert len(session.requests) == 3
    assert result["overlapped"] is True
    assert result["truncated"] is False
    assert len(result["detections"]) == 300


async def test_incremental_poll_without_overlap_stops_at_the_window_edge() -> None:
    session = _PagedSession([
        _detection_page(range(0, 100), cursor="p1", has_next=True),
        _detection_page(range(100, 150), cursor="p2", has_next=False),
    ])
    result = await BirdWeatherClient(session).get_raw_detections(
        "1", first=2000, period=_WINDOW, stop_at_ids={"gone"},
    )
    assert len(session.requests) == 2
    assert result["overlapped"] is False
    assert result["truncated"] is False
    assert len(result["detections"]) == 150


async def test_incremental_poll_without_overlap_stops_at_the_safety_limit() -> None:
    session = _PagedSession([
        _detection_page(range(i * 100, (i + 1) * 100), cursor=f"p{i}", has_next=True)
        for i in range(30)
    ])
    result = await BirdWeatherClient(session).get_raw_detections(
        "1", first=500, period=_WINDOW, stop_at_ids={"gone"},
    )
    assert len(session.requests) == 5
    assert result["overlapped"] is False
    assert result["truncated"] is True
    assert len(result["detections"]) == 500


async def test_empty_stop_set_fetches_the_whole_window() -> None:
    session = _PagedSession([
        _detection_page(range(0, 100), cursor="p1", has_next=True),
        _detection_page(range(100, 120), cursor="p2", has_next=False),
    ])
    result = await BirdWeatherClient(session).get_raw_detections(
        "1", first=2000, period=_WINDOW, stop_at_ids=set(),
    )
    assert len(session.requests) == 2
    assert result["overlapped"] is False


async def test_daily_history_period_carries_the_timezone() -> None:
    session = _PagedSession([{"dailyDetectionCounts": []}])
    await BirdWeatherClient(session).get_daily_history(
        "1", date(2026, 6, 1), date(2026, 6, 2), timezone="Pacific/Auckland"
    )
    assert session.requests[0]["variables"] == {
        "id": "1",
        "period": {"from": "2026-06-01", "to": "2026-06-02", "timezone": "Pacific/Auckland"},
    }


async def test_daily_history_without_a_timezone_leaves_the_period_untouched() -> None:
    session = _PagedSession([{"dailyDetectionCounts": []}])
    await BirdWeatherClient(session).get_daily_history("1", date(2026, 6, 1), date(2026, 6, 2))
    assert session.requests[0]["variables"]["period"] == {
        "from": "2026-06-01", "to": "2026-06-02",
    }


async def test_raw_detection_carries_the_detection_id() -> None:
    node = {"id": 77, "species": _species("Barred Owl"), "timestamp": "t"}
    data = {"station": {"detections": {"nodes": [node, {"species": _species("Robin"), "timestamp": "t"}]}}}
    out = await _client(data).get_raw_detections("1")
    assert [d["id"] for d in out["detections"]] == ["77", None]


def test_a_pushed_node_maps_to_the_same_raw_shape_as_a_polled_one() -> None:
    from custom_components.birdweather.client import raw_detection_from_node

    bat = {"id": "5", "timestamp": "t", "species": {**_species("Little Brown Bat"), "classification": "bat"}}
    assert raw_detection_from_node(bat)["classification"] == "bat"
    assert raw_detection_from_node({"id": "6", "species": _species("Barred Owl")})["classification"] == "bird"
    # A sparse node (no species, no soundscape) still maps without error.
    sparse = raw_detection_from_node({})
    assert sparse["id"] is None
    assert sparse["cn"] is None
    assert sparse["audio"] is None
