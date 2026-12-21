"""Thin async client for the BirdWeather public GraphQL API.

BirdWeather exposes a single GraphQL endpoint that serves *public* station
data anonymously — no token needed. A station it doesn't return can be read
through the station-token REST API instead; see rest_client.py. This module covers the three things the integration consumes:

  * station discovery (bounding-box + free-text search) for onboarding,
  * recent detections for a station, and
  * per-species counts for the rarity baseline.

It is deliberately HA-agnostic and dependency-light (just aiohttp) so it can
be exercised against the live API outside Home Assistant — see
`scripts/smoke.py`. Field shapes were pinned against the live schema:
`Station.coords{lat,lon}`, `Detection{timestamp,confidence,score,certainty,
species{...},soundscape{url}}`, `Species{commonName,scientificName,ebirdCode,
imageUrl,thumbnailUrl,ebirdUrl,wikipediaUrl,...}`.
"""

from __future__ import annotations

import abc
import html
import math
import re
from collections.abc import Iterable
from datetime import UTC, date, datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Any

import aiohttp

API_URL = "https://app.birdweather.com/graphql"
USER_AGENT = "ha-birdweather"

# Per request, for both APIs. Home Assistant's shared session waits up to 5
# minutes, so a server that accepted the connection and then stalled held the
# poll (or setup) that long. The slowest real query takes under a second
# (overview and 24-hour detections, 2026-12-20), so this leaves wide margin.
REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=60)

# BirdWeather launched ~2021; this lower bound is "before any station existed"
# and serves as the from-edge of all-time windows (the API's from/to InputDuration
# requires both ends, so there's no open-ended "since the beginning").
_ALLTIME_FROM = "2015-01-01"

# --- GraphQL documents -------------------------------------------------------

_STATIONS_QUERY = """
query stations($query: String, $first: Int, $ne: InputLocation, $sw: InputLocation) {
  stations(query: $query, first: $first, ne: $ne, sw: $sw) {
    totalCount
    nodes {
      id
      name
      type
      country
      state
      coords { lat lon }
      latestDetectionAt
    }
  }
}
"""

# The API returns at most 100 detections per request, whatever `first` asks
# for, so larger samples are fetched as cursor pages of this size.
_DETECTION_PAGE_SIZE = 100

# The fields of a Detection the integration reads. Shared by the poll query and
# the live subscription (realtime.py), so a pushed detection has exactly the
# shape of a polled one.
DETECTION_FIELDS = """
        id
        timestamp
        confidence
        score
        certainty
        behavior
        behaviorCode
        behaviorConfidence
        soundscape { url }
        species {
          classification
          commonName
          scientificName
          ebirdCode
          alpha
          alpha6
          imageUrl
          thumbnailUrl
          imageCredit
          imageLicense
          imageLicenseUrl
          ebirdUrl
          wikipediaUrl
          birdweatherUrl
        }
"""

_DETECTIONS_QUERY = (
    """
query stationDetections(
  $id: ID!, $first: Int, $after: String, $classifications: [String!],
  $period: InputDuration
) {
  station(id: $id) {
    id
    name
    detections(
      first: $first, after: $after, classifications: $classifications, period: $period
    ) {
      pageInfo { hasNextPage endCursor }
      nodes {"""
    + DETECTION_FIELDS
    + """}
    }
  }
}
"""
)

_TOP_SPECIES_QUERY = """
query stationTopSpecies($id: ID!, $ids: [ID!], $period: InputDuration, $limit: Int) {
  station(id: $id) { id }
  topSpecies(stationIds: $ids, classifications: ["avian"], period: $period, limit: $limit) {
    count
    species {
      commonName
    }
  }
}
"""


# One round-trip powering the activity / diversity / new-species / history
# sensors entirely from BirdWeather's native per-period aggregates. `today` is a
# trailing 1-day window (true counts, not a sample); `baseline` a trailing 30-day
# total for the "typical day"; `life` an all-time distinct-species count; and the
# `recent` vs `hist` topSpecies sets diff to find species first heard recently.
# Row limits on the overview's new-species lists (written into the query
# below; a test keeps them in step). A list that comes back full may be cut
# short, so the all-time names built from them are withheld.
_RECENT_SPECIES_LIMIT = 1000
_HIST_SPECIES_LIMIT = 2000

_OVERVIEW_QUERY = """
query stationOverview(
  $id: ID!
  $ids: [ID!]
  $today: InputDuration
  $baseline: InputDuration
  $life: InputDuration
  $recent: InputDuration
  $hist: InputDuration
) {
  station(id: $id) { earliestDetectionAt }
  today: counts(stationIds: $ids, classifications: ["avian"], period: $today) { detections species }
  baseline: counts(stationIds: $ids, classifications: ["avian"], period: $baseline) { detections }
  life: counts(stationIds: $ids, classifications: ["avian"], period: $life) { species }
  todayTop: topSpecies(stationIds: $ids, classifications: ["avian"], period: $today, limit: 200) {
    count
    species {
      commonName
      scientificName
      ebirdCode
      imageUrl
      imageCredit
      imageLicense
      imageLicenseUrl
    }
  }
  recent: topSpecies(stationIds: $ids, classifications: ["avian"], period: $recent, limit: 1000) {
    species { commonName }
  }
  hist: topSpecies(stationIds: $ids, classifications: ["avian"], period: $hist, limit: 2000) {
    species { commonName }
  }
  batToday: counts(stationIds: $ids, classifications: ["bat"], period: $today) { detections }
  batTop: topSpecies(stationIds: $ids, classifications: ["bat"], period: $today, limit: 100) {
    count
    species {
      commonName
      scientificName
      ebirdCode
      imageUrl
      imageCredit
      imageLicense
      imageLicenseUrl
    }
  }
}
"""


# Every bird species a station has ever recorded, as names only. Used once, to
# seed the first-heard log on a fresh install, so a species heard before the
# install isn't announced as new when it next turns up.
_KNOWN_SPECIES_QUERY = """
query stationKnownSpecies($ids: [ID!], $period: InputDuration, $limit: Int) {
  topSpecies(stationIds: $ids, classifications: ["avian"], period: $period, limit: $limit) {
    species { commonName }
  }
}
"""

# Upper bound on species returned by the all-time list. topSpecies takes a limit
# rather than pages, so this is set far above any station's life list (the
# overview's all-time comparison uses the same figure).
_KNOWN_SPECIES_LIMIT = 2000

# allSpecies(ids:) is anonymous and accepts a list, but a station's life list
# is still sent in chunks so one lookup can't become an unbounded query.
_SPECIES_ID_BATCH = 100

# Species fields read by raw_detection_from_node, _species_attribution and the
# overview's per-species records. Every name below already appears in a query
# in this module (plus `id`, which keys the cache and is the argument itself).
_SPECIES_BY_IDS_QUERY = """
query speciesByIds($ids: [ID!]!, $first: Int) {
  allSpecies(ids: $ids, first: $first) {
    nodes {
      id
      classification
      commonName
      scientificName
      ebirdCode
      alpha
      alpha6
      imageUrl
      thumbnailUrl
      imageCredit
      imageLicense
      imageLicenseUrl
      ebirdUrl
      wikipediaUrl
      birdweatherUrl
    }
  }
}
"""


# Time-of-day ("diel") activity: one BinnedSpeciesCount per species over the
# period, each with sparse half-hourly bins {key (hour as float), count}. Powers
# the per-species hourly sparkline and (summed) the station-wide activity curve.
# Whether a station hears bats: a bat-edition PUC, or any bat detections in a
# recent window (other station types can report bats too).
_HAS_BATS_QUERY = """
query stationHasBats($id: ID!, $ids: [ID!], $period: InputDuration) {
  station(id: $id) { edition }
  counts(stationIds: $ids, classifications: ["bat"], period: $period) { detections }
}
"""

_TIME_OF_DAY_QUERY = """
query stationTimeOfDay($id: ID!, $period: InputDuration) {
  timeOfDayDetectionCounts(stationIds: [$id], period: $period) {
    species { commonName classification }
    bins { key count }
  }
}
"""


# True per-day history (a row per calendar day in the from/to window): `total`
# detections and a per-species `counts` breakdown (one entry per species heard
# that day, so its length is the day's species richness). Powers the long-term
# statistics backfill.
_DAILY_HISTORY_QUERY = """
query stationDailyHistory($id: ID!, $period: InputDuration) {
  dailyDetectionCounts(stationIds: [$id], period: $period) {
    date
    total
    counts { count species { classification } }
  }
}
"""


# The station's IANA time zone, in its own small query so that a problem with
# this one field can never break the station lookups the config flow relies on.
_STATION_TIMEZONE_QUERY = """
query stationTimezone($id: ID!) {
  station(id: $id) { timezone }
}
"""


# The station's type and PUC edition, for the device model. Its own query, like
# the time zone, so it can't break the lookups the config flow relies on.
_STATION_MODEL_QUERY = """
query stationModel($id: ID!) {
  station(id: $id) { type edition }
}
"""

# Display names for BirdWeather's station types (the `Station.type` values its
# schema lists). An unlisted type is shown as BirdWeather spells it.
_STATION_TYPE_NAMES = {
    "puc": "PUC",
    "birdnetpi": "BirdNET-Pi",
    "mobile": "Mobile app",
    "stream_youtube": "YouTube stream",
    "stream_audio": "Audio stream",
}


def station_model(station_type: Any, edition: Any) -> str | None:
    """Device model for a station's type and PUC edition, e.g. "PUC (bat
    edition)" or "BirdNET-Pi"; None without a type."""
    if not isinstance(station_type, str) or not station_type.strip():
        return None
    name = _STATION_TYPE_NAMES.get(station_type.strip(), station_type.strip())
    if isinstance(edition, str) and edition.strip():
        return f"{name} ({edition.strip()} edition)"
    return name


_STATION_QUERY = """
query station($id: ID!) {
  station(id: $id) {
    id
    name
    type
    edition
    country
    state
    coords { lat lon }
    latestDetectionAt
  }
}
"""


# Onboard PUC hardware sensors. Each sub-suite is null on stations without that
# hardware (e.g. a BirdNET-Pi registered on BirdWeather), so entities are
# created conditionally on what's actually reported. The gas readings come from a
# Bosch BME688 via the BSEC library: `voc` is bVOCeq in ppm (kept), `aqi` is the
# BSEC IAQ index 0–500 (kept), but `eco2` is a BSEC CO2-equivalent *estimate*
# (no real CO2 cell) that's unreliable fleet-wide — ~38% of public PUCs report it
# below the atmospheric floor, some negative — so it's deliberately not requested.
# Spectral light channels (f1–f8, nir), accel/mag, and GPS location are omitted.
_SENSORS_QUERY = """
query stationSensors($id: ID!) {
  station(id: $id) {
    sensors {
      environment {
        temperature
        humidity
        barometricPressure
        soundPressureLevel
        voc
        aqi
        timestamp
      }
      light { clear timestamp }
      system {
        batteryVoltage
        powerSource
        wifiRssi
        sdAvailable
        sdCapacity
        timestamp
      }
    }
  }
}
"""


# A Retry-After longer than this counts as this, so a bad header can't stall
# updates for hours.
_MAX_RETRY_AFTER = 3600


def retry_after_seconds(err: aiohttp.ClientResponseError) -> float | None:
    """How long the API asked us to wait (its Retry-After header), in seconds.

    The header is either a number of seconds or an HTTP date. Returns None when
    it's missing or unparseable, and caps it at an hour.
    """
    value = (err.headers or {}).get("Retry-After")
    if not value:
        return None
    try:
        seconds = float(value)
    except ValueError:
        try:
            when = parsedate_to_datetime(value)
        except (TypeError, ValueError):
            return None
        if when.tzinfo is None:
            when = when.replace(tzinfo=UTC)
        seconds = (when - datetime.now(UTC)).total_seconds()
    return min(max(seconds, 0.0), _MAX_RETRY_AFTER)


class BirdWeatherError(Exception):
    """Raised when the API returns transport or GraphQL-level errors.

    `retry_after` carries the API's Retry-After, in seconds, when it sent one.
    """

    def __init__(self, message: str, *, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class BirdWeatherAuthError(BirdWeatherError):
    """Raised when BirdWeather rejects a station token (the REST client only)."""


class BirdWeatherNotFoundError(BirdWeatherError):
    """Raised when the public API doesn't return the station.

    A query that names the station with `station(id:)` gets HTTP 404 (an HTML
    page, not GraphQL) for an ID the public API doesn't know; a null `station`
    node in a 200 reply means the same.
    """


class BirdWeatherSource(abc.ABC):
    """The methods the coordinator and the statistics importer call.

    Both clients subclass this. Neither subclasses the other: a method the
    REST client forgot would otherwise run as an anonymous GraphQL call.
    Methods both can answer are abstract. Anything REST cannot provide has a
    concrete empty default here, so a new optional feature degrades on a token
    entry instead of raising AttributeError mid-poll.
    """

    @abc.abstractmethod
    async def get_raw_detections(
        self,
        station_id: str,
        first: int = 300,
        classifications: list[str] | None = None,
        period: dict[str, Any] | None = None,
        stop_at_ids: set[str] | None = None,
    ) -> dict[str, Any]:
        """Recent detections in the pipeline's raw shape, plus truncated/overlapped."""

    @abc.abstractmethod
    async def get_baseline_count(
        self, station_id: str, months: int = 1, limit: int = 200
    ) -> list[dict[str, Any]]:
        """Rarity baseline as `[{bird, count}]`."""

    @abc.abstractmethod
    async def get_overview(
        self,
        station_id: str,
        *,
        today: date,
        new_species_cutoff: date,
        baseline_days: int,
        timezone: str | None = None,
    ) -> dict[str, Any]:
        """Per-period aggregates for the activity, diversity and history sensors."""

    @abc.abstractmethod
    async def station_has_bats(self, station_id: str, days: int = 30) -> bool:
        """Whether the station has recorded bats in the trailing `days`."""

    @abc.abstractmethod
    async def get_known_species(self, station_id: str, *, today: date) -> list[str]:
        """Common names of every bird species the station has ever recorded."""

    async def get_sensors(self, station_id: str) -> dict[str, Any] | None:
        """No hardware readings. The sensor platform creates no PUC entities."""
        return None

    async def get_time_of_day(self, station_id: str, days: int = 7) -> dict[str, Any]:
        """No hourly histogram.

        The coordinator reads `by_species` and `station`. An empty `station`
        list is falsy, so peak hour and the activity chart stay unknown.
        """
        return {"by_species": {}, "station": []}

    async def get_daily_history(
        self,
        station_id: str,
        from_date: date,
        to_date: date,
        timezone: str | None = None,
    ) -> list[dict[str, Any]]:
        """No per-day rows. The statistics importer treats an empty list as nothing to import."""
        return []

    async def get_station_timezone(self, station_id: str) -> str | None:
        """No station zone. The coordinator then uses Home Assistant's zone."""
        return None

    async def get_station_model(self, station_id: str) -> str | None:
        """No station type. The device keeps the generic model."""
        return None


class BirdWeatherClient(BirdWeatherSource):
    """Minimal async wrapper over the BirdWeather GraphQL API."""

    def __init__(self, session: aiohttp.ClientSession, url: str = API_URL) -> None:
        self._session = session
        self._url = url

    async def _query(self, document: str, variables: dict[str, Any]) -> dict[str, Any]:
        try:
            async with self._session.post(
                self._url,
                json={"query": document, "variables": variables},
                headers={"User-Agent": USER_AGENT},
                timeout=REQUEST_TIMEOUT,
            ) as resp:
                resp.raise_for_status()
                payload = await resp.json()
        except aiohttp.ClientResponseError as err:
            if err.status == 404:
                raise BirdWeatherNotFoundError("station not found (HTTP 404)") from err
            raise BirdWeatherError(
                f"transport error: {err}", retry_after=retry_after_seconds(err)
            ) from err
        except aiohttp.ClientError as err:
            raise BirdWeatherError(f"transport error: {err}") from err
        except TimeoutError:
            raise BirdWeatherError("transport error: request timed out") from None
        except ValueError as err:
            # Labelled JSON but not valid JSON (or not valid in its charset).
            raise BirdWeatherError(f"invalid JSON reply: {err}") from err
        if not isinstance(payload, dict):
            # resp.json() returns None for an empty body.
            raise BirdWeatherError("unexpected response")
        if payload.get("errors"):
            raise BirdWeatherError(str(payload["errors"]))
        return payload["data"]

    # --- discovery -----------------------------------------------------------

    async def search_stations(
        self,
        *,
        query: str | None = None,
        ne: dict[str, float] | None = None,
        sw: dict[str, float] | None = None,
        first: int = 25,
    ) -> list[dict[str, Any]]:
        """Return stations matching a free-text query and/or bounding box."""
        data = await self._query(
            _STATIONS_QUERY,
            {"query": query, "first": first, "ne": ne, "sw": sw},
        )
        return [_clean_station(n) for n in data["stations"]["nodes"]]

    async def get_station(self, station_id: str) -> dict[str, Any] | None:
        """Look up a single station by ID (validation + canonical name);
        None when the public API doesn't return it."""
        try:
            data = await self._query(_STATION_QUERY, {"id": station_id})
        except BirdWeatherNotFoundError:
            return None
        node = data.get("station")
        return _clean_station(node) if node else None

    async def get_station_timezone(self, station_id: str) -> str | None:
        """The station's IANA time zone name (e.g. "America/Los_Angeles"), or
        None when BirdWeather reports none. Not validated here: the caller
        decides what to do with a name it can't resolve."""
        data = await self._query(_STATION_TIMEZONE_QUERY, {"id": station_id})
        name = (data.get("station") or {}).get("timezone")
        return (name.strip() or None) if isinstance(name, str) else None

    async def get_station_model(self, station_id: str) -> str | None:
        """The station's device model from its type and PUC edition (see
        station_model), or None when BirdWeather reports no type."""
        data = await self._query(_STATION_MODEL_QUERY, {"id": station_id})
        node = data.get("station") or {}
        return station_model(node.get("type"), node.get("edition"))

    async def nearby_stations(
        self, lat: float, lon: float, radius_km: float = 25.0, first: int = 25
    ) -> list[dict[str, Any]]:
        """Stations within ~radius_km of a point, nearest first.

        Builds a bounding box from the radius (1 deg lat ~= 111 km; lon scaled
        by cos(lat)), queries it, then sorts the results by great-circle
        distance and annotates each with `distance_km`.
        """
        dlat = radius_km / 111.0
        dlon = radius_km / (111.0 * max(math.cos(math.radians(lat)), 1e-6))
        ne = {"lat": lat + dlat, "lon": lon + dlon}
        sw = {"lat": lat - dlat, "lon": lon - dlon}
        stations = await self.search_stations(ne=ne, sw=sw, first=first)
        for s in stations:
            c = s.get("coords") or {}
            s["distance_km"] = (
                _haversine_km(lat, lon, c["lat"], c["lon"])
                if c.get("lat") is not None and c.get("lon") is not None
                else None
            )
        stations.sort(key=lambda s: (s["distance_km"] is None, s["distance_km"] or 0))
        return stations

    # --- data ----------------------------------------------------------------

    async def _fetch_detection_nodes(
        self,
        station_id: str,
        first: int,
        classifications: list[str] | None = None,
        period: dict[str, Any] | None = None,
        stop_at_ids: set[str] | None = None,
    ) -> tuple[list[dict[str, Any]], bool, bool]:
        """Up to `first` most recent detection nodes, fetched page by page,
        whether more matching detections were left behind, and whether paging
        stopped because a page overlapped `stop_at_ids`.

        With `stop_at_ids` (detection IDs already held from an earlier fetch),
        paging stops after the first page that contains one of them, so only
        the detections newer than that earlier fetch are requested.

        Without `period` this is a bounded recent sample. With `period` (an
        InputDuration, e.g. {"count": 24, "unit": "hour"}) it is every
        detection inside that window, newest first, so `first` acts only as a
        safety limit and the flag says whether it was hit before the window
        was exhausted (the oldest detections of the window are the ones left
        out). Stops early on an empty page, a page that adds nothing new, or a
        missing or repeated cursor, so a misbehaving API can't loop;
        overlapping pages are de-duplicated by detection id, so the result can
        hold fewer than `first` rows. `classifications` (BirdWeather's, e.g.
        ["avian"] or ["bat"]) limits the feed to those classes; None fetches
        every class.
        """
        nodes: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        seen_cursors: set[str] = set()
        after = None
        has_more = False
        overlapped = False
        for _ in range(max(0, math.ceil(first / _DETECTION_PAGE_SIZE))):
            variables: dict[str, Any] = {
                "id": station_id,
                "first": min(_DETECTION_PAGE_SIZE, max(first - len(nodes), 1)),
                "after": after,
            }
            if classifications is not None:
                variables["classifications"] = classifications
            if period is not None:
                variables["period"] = period
            data = await self._query(_DETECTIONS_QUERY, variables)
            station = data.get("station")
            if station is None:
                raise BirdWeatherNotFoundError("station not found")
            connection = station.get("detections") or {}
            page = connection.get("nodes") or []
            page_info = connection.get("pageInfo") or {}
            has_more = bool(page_info.get("hasNextPage"))
            if not page:
                has_more = False
                break
            previous_count = len(nodes)
            page_ids: set[str] = set()
            for node in page:
                if node.get("id") is not None:
                    detection_id = str(node["id"])
                    page_ids.add(detection_id)
                    if detection_id in seen_ids:
                        continue
                    seen_ids.add(detection_id)
                nodes.append(node)
            if stop_at_ids and page_ids & stop_at_ids:
                overlapped = True
                break
            if len(nodes) >= first:
                return nodes[:first], has_more or len(nodes) > first, False
            cursor = page_info.get("endCursor")
            if (
                len(nodes) == previous_count
                or not has_more
                or not isinstance(cursor, str)
                or not cursor
                or cursor in seen_cursors
            ):
                break
            seen_cursors.add(cursor)
            after = cursor
        return nodes, has_more and not overlapped, overlapped

    # --- pipeline-contract adapters --------------------------------------
    #
    # The Haikubox coordinator pipeline (normalise/rarity/notability/recent-
    # events) consumes a raw `{"detections": [{cn, sn, spCode, dt, …}]}` shape
    # and a rarity baseline as `[{bird, count}]`. These two methods present
    # BirdWeather data in exactly that shape so that pipeline reuses verbatim.

    async def get_raw_detections(
        self,
        station_id: str,
        first: int = 300,
        classifications: list[str] | None = None,
        period: dict[str, Any] | None = None,
        stop_at_ids: set[str] | None = None,
    ) -> dict[str, Any]:
        """Recent detection events in the Haikubox raw-payload shape.

        Per-event (not collapsed); carries the BirdWeather extras (`image`,
        `audio`, `confidence`) alongside the haikubox keys so the coordinator
        can thread them through after normalisation, plus `classification`
        ("bird" or "bat") and, for bats, the reported `behavior`.
        `classifications` limits the feed and `period` bounds it to a time
        window (see _fetch_detection_nodes). The result's `truncated` is True
        when `first` cut the feed short of the whole window, and `overlapped`
        is True when `stop_at_ids` ended the paging early.
        """
        nodes, truncated, overlapped = await self._fetch_detection_nodes(
            station_id, first, classifications, period, stop_at_ids
        )
        return {
            "detections": [raw_detection_from_node(n) for n in nodes],
            "truncated": truncated,
            "overlapped": overlapped,
        }

    async def get_baseline_count(
        self, station_id: str, months: int = 1, limit: int = 200
    ) -> list[dict[str, Any]]:
        """Rarity baseline as `[{bird, count}]` (the shape the pipeline ranks),
        keyed by common name. From topSpecies over a trailing `months` window,
        birds only: rarity is a bird measure."""
        data = await self._query(
            _TOP_SPECIES_QUERY,
            {
                "id": station_id,
                "ids": [station_id],
                # int(): options saved by earlier versions hold floats (2.0),
                # and InputDuration.count is a GraphQL Int that rejects them.
                "period": {"count": int(months), "unit": "month"},
                "limit": limit,
            },
        )
        if data.get("station") is None:
            raise BirdWeatherNotFoundError("station not found")
        out: list[dict[str, Any]] = []
        for n in data.get("topSpecies") or []:
            cn = (n.get("species") or {}).get("commonName")
            if cn:
                out.append({"bird": cn, "count": n.get("count") or 0})
        return out

    async def get_overview(
        self,
        station_id: str,
        *,
        today: date,
        new_species_cutoff: date,
        baseline_days: int,
        timezone: str | None = None,
    ) -> dict[str, Any]:
        """Native per-period aggregates for the activity / diversity / new-species
        / history sensors, in a single GraphQL round-trip. The bird figures are
        filtered to BirdWeather's "avian" class, so bats never count toward
        them; today's bat total and bat species list come back alongside.

        `new_species_cutoff` is `today - NEW_SPECIES_WINDOW_DAYS`; `baseline_days`
        sizes the typical-day divisor. Returns derived scalars plus a normalised
        today-top list (already ranked by count, with image + scientific name
        straight from the API). BirdWeather predates `_ALLTIME_FROM`, which stands
        in for "all time" on the from/to windows (InputDuration needs both bounds).

        `today` and the cutoff are dates in the station's own time zone, so
        `timezone` (an IANA name) goes into every period: BirdWeather then reads
        the from/to dates as days of that zone rather than UTC days.
        """
        today_iso = today.isoformat()
        cutoff_iso = new_species_cutoff.isoformat()
        # `hist` ends the day before `recent` starts, so the two don't share
        # the cutoff day. With a timezone BirdWeather's `to` also takes in the
        # following day (verified 2026-12-19), so `hist` reaches the cutoff
        # day after all and "new" means first heard in the N days after it.
        # Should BirdWeather fix that, the window grows a day; it never leaves
        # a gap between the two.
        hist_end_iso = (new_species_cutoff - timedelta(days=1)).isoformat()
        periods: dict[str, dict[str, Any]] = {
            "today": {"count": 1, "unit": "day"},
            "baseline": {"count": baseline_days, "unit": "day"},
            "life": {"from": _ALLTIME_FROM, "to": today_iso},
            "recent": {"from": cutoff_iso, "to": today_iso},
            "hist": {"from": _ALLTIME_FROM, "to": hist_end_iso},
        }
        if timezone:
            for period in periods.values():
                period["timezone"] = timezone
        data = await self._query(
            _OVERVIEW_QUERY,
            {"id": station_id, "ids": [station_id], **periods},
        )
        st = data.get("station") or {}
        today_c = data.get("today") or {}
        baseline_det = (data.get("baseline") or {}).get("detections") or 0

        def _top(key: str, cls: str) -> list[dict[str, Any]]:
            out: list[dict[str, Any]] = []
            for n in data.get(key) or []:
                sp = n.get("species") or {}
                name = sp.get("commonName")
                if not name:
                    continue
                out.append(
                    {
                        "species": name,
                        "scientific_name": sp.get("scientificName") or "",
                        "sp_code": sp.get("ebirdCode") or "",
                        "image_url": sp.get("imageUrl"),
                        "count": int(n.get("count") or 0),
                        "classification": cls,
                        **_species_attribution(sp),
                    }
                )
            return out

        def _names(key: str) -> set[str]:
            names: set[str] = set()
            for n in data.get(key) or []:
                cn = (n.get("species") or {}).get("commonName")
                if cn:
                    names.add(cn)
            return names

        recent_names, hist_names = _names("recent"), _names("hist")
        return {
            # Full tz-aware ISO timestamp of the station's first-ever detection.
            "history_earliest": st.get("earliestDetectionAt") or None,
            "today_total": int(today_c.get("detections") or 0),
            "today_species_count": int(today_c.get("species") or 0),
            "lifetime_species": int((data.get("life") or {}).get("species") or 0),
            "typical_daily": (
                round(baseline_det / baseline_days, 1) if baseline_det else None
            ),
            "new_species_window": len(recent_names - hist_names),
            # Every bird species BirdWeather still lists for the station (recent
            # and hist meet without a gap), for reconciling the species log;
            # None when either list may have been cut short.
            "known_species": (
                sorted(recent_names | hist_names)
                if len(data.get("recent") or []) < _RECENT_SPECIES_LIMIT
                and len(data.get("hist") or []) < _HIST_SPECIES_LIMIT
                else None
            ),
            "today_top": _top("todayTop", BIRD),
            "bat_today_total": int((data.get("batToday") or {}).get("detections") or 0),
            "bat_today_top": _top("batTop", BAT),
        }

    async def get_known_species(self, station_id: str, *, today: date) -> list[str]:
        """Names of every bird species the station has ever recorded.

        One all-time topSpecies request (birds only, like the rest of the bird
        figures). The API has no per-species first-heard date, so this is a
        set of names, not a log. Raises on a failed request; an empty list means
        the station has no detections yet.
        """
        data = await self._query(
            _KNOWN_SPECIES_QUERY,
            {
                "ids": [station_id],
                "period": {"from": _ALLTIME_FROM, "to": today.isoformat()},
                "limit": _KNOWN_SPECIES_LIMIT,
            },
        )
        names: list[str] = []
        seen: set[str] = set()
        for n in data.get("topSpecies") or []:
            cn = (n.get("species") or {}).get("commonName")
            if cn and cn not in seen:
                seen.add(cn)
                names.append(cn)
        return names

    async def get_species_by_ids(
        self, species_ids: Iterable[str]
    ) -> dict[str, dict[str, Any]]:
        """Species records keyed by id, from the anonymous `allSpecies(ids:)` query.

        IDs are de-duplicated and requested in batches. An id the API doesn't
        return is left out of the dict, so the caller can try it again later
        instead of caching an empty placeholder. Raises on a failed request.
        """
        ordered: list[str] = []
        seen: set[str] = set()
        for raw in species_ids:
            sid = str(raw).strip() if raw is not None else ""
            if not sid or sid in seen:
                continue
            seen.add(sid)
            ordered.append(sid)
        found: dict[str, dict[str, Any]] = {}
        for offset in range(0, len(ordered), _SPECIES_ID_BATCH):
            chunk = ordered[offset : offset + _SPECIES_ID_BATCH]
            data = await self._query(
                _SPECIES_BY_IDS_QUERY, {"ids": chunk, "first": len(chunk)}
            )
            nodes = (data.get("allSpecies") or {}).get("nodes") or []
            for sp in nodes:
                if not isinstance(sp, dict) or sp.get("id") is None:
                    continue
                found[str(sp["id"])] = sp
        return found

    async def get_sensors(self, station_id: str) -> dict[str, Any]:
        """Latest onboard hardware-sensor readings, by sub-suite.

        Returns `{"environment": {...}|None, "light": {...}|None,
        "system": {...}|None}` — each sub-suite is None on a station without
        that hardware, which the sensor platform uses to create entities only
        for what's actually reported. SD figures are BigInt (returned as
        strings); the sensor layer coerces them.
        """
        data = await self._query(_SENSORS_QUERY, {"id": station_id})
        sensors = (data.get("station") or {}).get("sensors") or {}
        return {
            "environment": sensors.get("environment"),
            "light": sensors.get("light"),
            "system": sensors.get("system"),
        }

    async def station_has_bats(self, station_id: str, days: int = 30) -> bool:
        """Whether a station hears bats: a bat-edition PUC, or bat detections
        in the trailing `days`. For deciding bat support on an entry set up
        before it existed."""
        data = await self._query(
            _HAS_BATS_QUERY,
            {
                "id": station_id,
                "ids": [station_id],
                "period": {"count": days, "unit": "day"},
            },
        )
        edition = (data.get("station") or {}).get("edition")
        detections = (data.get("counts") or {}).get("detections") or 0
        return edition == "bat" or detections > 0

    async def get_time_of_day(self, station_id: str, days: int = 7) -> dict[str, Any]:
        """Diel activity over the trailing `days`, folded to 24 hourly buckets.

        Returns `{"by_species": {common_name: [24 ints]}, "station": [24 ints]}`.
        The API's bins are sparse half-hourly floats (e.g. 7.0, 7.5); both fold
        into the same integer hour, and `station` is the per-hour sum across all
        species.
        """
        data = await self._query(
            _TIME_OF_DAY_QUERY,
            {"id": station_id, "period": {"count": days, "unit": "day"}},
        )
        rows = data.get("timeOfDayDetectionCounts") or []
        by_species: dict[str, list[int]] = {}
        station = [0] * 24
        for row in rows:
            sp = row.get("species") or {}
            name = sp.get("commonName")
            # Birds only: bats would dominate the station's night-time curve.
            if not name or sp.get("classification", API_BIRDS) != API_BIRDS:
                continue
            hourly = [0] * 24
            for b in row.get("bins") or []:
                try:
                    hour = int(float(b.get("key")))
                except (TypeError, ValueError):
                    continue
                if 0 <= hour <= 23:
                    count = int(b.get("count") or 0)
                    hourly[hour] += count
                    station[hour] += count
            by_species[name] = hourly
        return {"by_species": by_species, "station": station}

    async def get_daily_history(
        self,
        station_id: str,
        from_date: date,
        to_date: date,
        timezone: str | None = None,
    ) -> list[dict[str, Any]]:
        """True per-day history over [from_date, to_date], one row per day:
        `{"date": "YYYY-MM-DD", "total": int, "species": int}` where `species`
        is that day's richness (distinct species heard). For the long-term
        statistics backfill.

        `from_date` and `to_date` are dates in the station's own time zone, so
        `timezone` (an IANA name) goes into the period: BirdWeather then reads
        the dates as days of that zone rather than of its default zone."""
        period: dict[str, Any] = {"from": from_date.isoformat(), "to": to_date.isoformat()}
        if timezone:
            period["timezone"] = timezone
        data = await self._query(
            _DAILY_HISTORY_QUERY,
            {"id": station_id, "period": period},
        )
        out: list[dict[str, Any]] = []
        for row in data.get("dailyDetectionCounts") or []:
            day = row.get("date")
            if not day:
                continue
            # The day's `total` includes bats, so add up the bird rows instead.
            birds = [
                c for c in row.get("counts") or []
                if ((c.get("species") or {}).get("classification") or API_BIRDS) == API_BIRDS
            ]
            out.append(
                {
                    "date": day,
                    "total": sum(int(c.get("count") or 0) for c in birds),
                    "species": len(birds),
                }
            )
        return out


# --- normalisation -----------------------------------------------------------

_HREF_RE = re.compile(r'href="([^"]+)"', re.IGNORECASE)
_TAG_RE = re.compile(r"<[^>]+>")


def _parse_image_credit(raw: str | None) -> tuple[str | None, str | None]:
    """BirdWeather's `imageCredit` is HTML (usually a single `<a href>` to a
    Wikimedia/contributor page). Return `(plain-text credit, href)` — never the
    raw HTML, so it's safe to put in a state attribute / render as plain text.
    """
    if not raw:
        return None, None
    m = _HREF_RE.search(raw)
    url = html.unescape(m.group(1)) if m else None
    if url and url.startswith("//"):  # protocol-relative → https
        url = "https:" + url
    text = html.unescape(_TAG_RE.sub("", raw)).strip()
    return (text or None), (url or None)


# BirdWeather's classification for the feed filters, and ours for records.
API_BIRDS = "avian"
API_BATS = "bat"
BIRD = "bird"
BAT = "bat"


def _classification(sp: dict[str, Any]) -> str:
    """BAT for a species BirdWeather classifies as a bat, else BIRD."""
    return BAT if sp.get("classification") == API_BATS else BIRD


def _species_attribution(sp: dict[str, Any]) -> dict[str, Any]:
    """Photo credit/license for a Species node, as clean (non-HTML) fields."""
    credit, credit_url = _parse_image_credit(sp.get("imageCredit"))
    return {
        "image_credit": credit,
        "image_credit_url": credit_url,
        "image_license": sp.get("imageLicense") or None,
        "image_license_url": sp.get("imageLicenseUrl") or None,
    }


def _clean_station(node: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": node["id"],
        "name": (node.get("name") or "").strip() or f"Station {node['id']}",
        "type": node.get("type"),
        # "bat" for a bat-edition PUC (pre-ticks bat support in the setup flow).
        "edition": node.get("edition"),
        "country": node.get("country"),
        "state": node.get("state"),
        "coords": node.get("coords"),
        "latest_detection_at": node.get("latestDetectionAt"),
    }


def raw_detection_from_node(node: dict[str, Any]) -> dict[str, Any]:
    """Map a BirdWeather Detection node onto the coordinator's raw-detection shape.

    Used for polled detections and for ones pushed over the live socket, so the
    pipeline can't tell them apart. "id" is the detection's own id (None if the
    API didn't send one); it is how a pushed detection is matched to a polled one.
    """
    sp = node.get("species") or {}
    detection_id = node.get("id")
    return {
        "id": str(detection_id) if detection_id is not None else None,
        "cn": sp.get("commonName"),
        "sn": sp.get("scientificName"),
        "spCode": sp.get("ebirdCode") or "",
        "alpha": sp.get("alpha"),
        "alpha6": sp.get("alpha6"),
        "dt": node.get("timestamp"),
        "image": sp.get("imageUrl"),
        "audio": (node.get("soundscape") or {}).get("url"),
        "confidence": node.get("confidence"),
        "ebird_url": sp.get("ebirdUrl"),
        "wikipedia_url": sp.get("wikipediaUrl"),
        "birdweather_url": sp.get("birdweatherUrl"),
        "classification": _classification(sp),
        "behavior": node.get("behavior"),
        "behavior_code": node.get("behaviorCode"),
        "behavior_confidence": node.get("behaviorConfidence"),
        **_species_attribution(sp),
    }


def _haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return r * 2 * math.asin(math.sqrt(a))
