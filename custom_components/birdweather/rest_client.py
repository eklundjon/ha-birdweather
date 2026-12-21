"""Async client for BirdWeather's station-token REST API (v1).

A station the anonymous GraphQL API doesn't return can still be read by its
owner with the station's auth token: `GET /api/v1/stations/{token}/...`. This
client subclasses `BirdWeatherSource` and returns the same shapes as
`BirdWeatherClient`, so the rest of the pipeline doesn't know which one it's
talking to. It does not subclass the GraphQL client.

Species rows from REST omit the eBird and alpha codes, photo credit and
reference links. Those come from the public `allSpecies(ids:)` query: this
client holds a `BirdWeatherClient` and fills in ids it hasn't cached yet. A
failed lookup is logged and skipped, and nothing empty is cached, so the next
poll tries again.

The token is a credential and travels in the URL path, so this module never lets
it reach an exception message or a log line: every error text is built here from
the status code or scrubbed of the token first, and errors are raised `from
None` so no chained exception can carry the request URL.

Endpoints used (all documented at https://app.birdweather.com/api/v1/index.html):

  * `/stats`       -> `{"success", "detections", "species"}`; filters `period`
                     (day / week / month / all), `since`, `classification`.
  * `/species`     -> `{"success", "species": [{id, commonName, scientificName,
                     imageUrl, thumbnailUrl, detections: {total, ...}, ...}]}`;
                     filters `period`, `from`, `to`, `since`, `classification`;
                     `limit` (max 100) and `page`.
  * `/detections`  -> `{"success", "detections": [{id, stationId, timestamp,
                     confidence, species, soundscape: {url}, behavior,
                     behavior_key, behavior_confidence, ...}]}`, newest first;
                     `limit` (max 100), `cursor` (the last detection ID seen),
                     `from` / `to`, `classification`.

Hardware sensors, the time-of-day histogram, per-day history and the station
time zone have no REST equivalent. Those methods are the empty defaults on
`BirdWeatherSource` (no PUC entities, no hourly curve, no statistics backfill,
and Home Assistant's time zone for day boundaries).
"""

from __future__ import annotations

import asyncio
import logging
import math
import re
from collections.abc import Iterable
from datetime import UTC, date, datetime, timedelta
from typing import Any
from urllib.parse import quote

import aiohttp

from .client import (
    API_BATS,
    API_BIRDS,
    BAT,
    BIRD,
    REQUEST_TIMEOUT,
    BirdWeatherAuthError,
    BirdWeatherClient,
    BirdWeatherError,
    BirdWeatherSource,
    _species_attribution,
    raw_detection_from_node,
    retry_after_seconds,
)
from .const import REST_API_URL

_LOGGER = logging.getLogger(__name__)

# The REST API returns at most 100 detections or species per request.
_PAGE_SIZE = 100
# Safety bound on species paging (a station hears a few hundred species, so ten
# pages of 100 is far more than any real list).
_MAX_SPECIES_PAGES = 10
# Species lists the overview needs: the day's top species, and the sets whose
# difference gives the new-species count.
_TODAY_TOP_LIMIT = 200
_SPECIES_SET_LIMIT = _PAGE_SIZE * _MAX_SPECIES_PAGES
_BAT_TOP_LIMIT = 100

# Statuses that mean the token itself was rejected. A 404 is a missing route
# or a transient miss, not a bad token: treating it as auth failure would stop
# polling until the user re-authenticates. An unknown token comes back as 403
# `{"success": false, "message": "Access denied"}`.
_AUTH_STATUSES = frozenset({401, 403})
_REDACTED = "***"
# The token's path segment, however the URL ended up encoded. aiohttp's URL
# handling decodes some characters the client percent-encoded (`=` stays `=`,
# `+` stays `+`), so neither the raw nor the quoted token may match the URL in
# an error message.
_TOKEN_SEGMENT = re.compile(r"(/stations/)[^/?#\s]+")
_STATION_ID = re.compile(r"[0-9]+")


def is_valid_token(token: str) -> bool:
    """Whether `token` can stand as one path segment of the REST URL.

    Empty, `.` and `..` would change the path itself (`..` reaches
    `/api/v1/stats`), and whitespace or control characters are never part of a
    real token. BirdWeather decides whether the rest is a valid token.
    """
    return (
        bool(token)
        and token not in {".", ".."}
        and token.isprintable()
        and not any(c.isspace() for c in token)
    )


def is_valid_station_id(station_id: str) -> bool:
    """BirdWeather station IDs are numbers. The ID ends up in `.storage` file
    names and statistic IDs, so nothing else may get through."""
    return bool(_STATION_ID.fullmatch(station_id))


def _months_ago(now: datetime, months: int) -> datetime:
    """`now` minus whole calendar months, clamped to the target month's length."""
    index = now.year * 12 + (now.month - 1) - max(0, months)
    year, month = divmod(index, 12)
    month += 1
    for day in (now.day, 30, 29, 28):
        try:
            return now.replace(year=year, month=month, day=day)
        except ValueError:
            continue
    return now  # pragma: no cover - day 28 exists in every month


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _period_query(period: dict[str, Any] | None) -> dict[str, str]:
    """Map a GraphQL InputDuration onto the detections endpoint's `from` / `to`.

    `{"count", "unit"}` is a trailing window ending now. `{"from", "to"}` is
    passed through (dates or timestamps). Anything else is unfiltered.
    """
    if not period:
        return {}
    if period.get("from") or period.get("to"):
        bounds: dict[str, str] = {}
        if period.get("from"):
            bounds["from"] = str(period["from"])
        if period.get("to"):
            bounds["to"] = str(period["to"])
        return bounds
    count = period.get("count")
    unit = period.get("unit")
    if not isinstance(count, (int, float)) or isinstance(count, bool) or not isinstance(unit, str):
        return {}
    now = datetime.now(UTC)
    if unit == "hour":
        start = now - timedelta(hours=int(count))
    elif unit == "day":
        start = now - timedelta(days=int(count))
    elif unit == "week":
        start = now - timedelta(weeks=int(count))
    elif unit == "month":
        start = _months_ago(now, int(count))
    else:
        return {}
    return {"from": _iso(start)}


def _merge_species(row: dict[str, Any], details: dict[str, Any] | None) -> dict[str, Any]:
    """Fill blank species fields from a cached public-API record.

    Values already on the REST row win, so a detection keeps the name and
    photo the station reported. `id` is the lookup key, not a field to copy.
    """
    if not details:
        return row
    merged = dict(row)
    for key, value in details.items():
        if key == "id" or value in (None, ""):
            continue
        if merged.get(key) in (None, ""):
            merged[key] = value
    return merged


# A fractional-second part right after the seconds, e.g. ".5" or ".000".
_FRACTIONAL_SECONDS = re.compile(r"(T\d{2}:\d{2}:\d{2})\.\d+")


def _whole_seconds(timestamp: Any) -> Any:
    """Drop a timestamp's fractional seconds, keeping its offset as written.

    GraphQL reports detection timestamps to the second; REST adds milliseconds
    (".000" or a real fraction). The recent-event buffer de-duplicates on the
    timestamp string, so a REST copy has to read exactly like the GraphQL one,
    or an entry that switches from GraphQL to REST lists each detection twice.
    Anything that isn't a string with a fraction is returned unchanged.
    """
    if not isinstance(timestamp, str):
        return timestamp
    return _FRACTIONAL_SECONDS.sub(r"\1", timestamp, count=1)


class BirdWeatherRestClient(BirdWeatherSource):
    """Reads one station through its auth token, in the GraphQL client's shapes."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        token: str,
        base_url: str = REST_API_URL,
        graphql_client: BirdWeatherClient | None = None,
    ) -> None:
        self._session = session
        self._token = token
        self._base = f"{base_url.rstrip('/')}/stations/{quote(token, safe='')}"
        # Composition, not inheritance: species details are an anonymous
        # GraphQL lookup, and every other method stays on the REST API.
        self._graphql = graphql_client if graphql_client is not None else BirdWeatherClient(session)
        # Species id -> public species record (codes, credit, reference URLs).
        self._species_meta: dict[str, dict[str, Any]] = {}
        # Calendar day -> the paged all-time bird list for that `today`.
        self._all_time_by_day: dict[date, list[dict[str, Any]]] = {}

    # --- transport -----------------------------------------------------------

    def _scrub(self, text: str) -> str:
        """Remove the token (raw, URL-encoded, or as a request URL carries it)
        from an error message."""
        for secret in (self._token, quote(self._token, safe="")):
            if secret:
                text = text.replace(secret, _REDACTED)
        return _TOKEN_SEGMENT.sub(rf"\g<1>{_REDACTED}", text)

    async def _get(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        query = {k: v for k, v in (params or {}).items() if v is not None}
        try:
            async with self._session.get(
                f"{self._base}/{path}",
                params=query,
                headers={"User-Agent": "ha-birdweather"},
                timeout=REQUEST_TIMEOUT,
            ) as resp:
                if resp.status in _AUTH_STATUSES:
                    raise BirdWeatherAuthError("BirdWeather rejected the station token")
                resp.raise_for_status()
                payload = await resp.json()
        except BirdWeatherAuthError:
            raise
        except aiohttp.ClientResponseError as err:
            # err's own text includes the request URL, token and all.
            raise BirdWeatherError(
                f"transport error: HTTP {err.status}",
                retry_after=retry_after_seconds(err),
            ) from None
        except aiohttp.ClientError as err:
            raise BirdWeatherError(f"transport error: {self._scrub(str(err))}") from None
        except TimeoutError:
            raise BirdWeatherError("transport error: request timed out") from None
        except ValueError:
            # Labelled JSON but not valid JSON. The decoder's text can quote
            # the body, so it isn't repeated.
            raise BirdWeatherError("invalid JSON reply") from None
        if not isinstance(payload, dict) or payload.get("success") is False:
            message = payload.get("message") if isinstance(payload, dict) else None
            raise BirdWeatherError(self._scrub(str(message or "unexpected response")))
        return payload

    # --- station checks (setup / reauth) -------------------------------------

    async def get_stats(
        self,
        *,
        period: str | None = None,
        since: datetime | None = None,
        classification: str | None = None,
    ) -> dict[str, int]:
        """`{"detections": n, "species": n}` over a period or since a moment."""
        payload = await self._get(
            "stats",
            {
                "period": None if since else period,
                "since": _iso(since) if since else None,
                "classification": classification,
            },
        )
        return {
            "detections": int(payload.get("detections") or 0),
            "species": int(payload.get("species") or 0),
        }

    async def get_station_id(self) -> str | None:
        """The station's numeric ID, read off its newest detection (None when it
        has none yet). The token itself says nothing about which station it is."""
        payload = await self._get("detections", {"limit": 1})
        for node in payload.get("detections") or []:
            if node.get("stationId") is not None:
                station_id = str(node["stationId"])
                if not is_valid_station_id(station_id):
                    raise BirdWeatherError("unexpected station ID in the reply")
                return station_id
        return None

    # --- species details (public GraphQL, cached here) -----------------------

    async def _ensure_species_details(self, species_ids: Iterable[Any]) -> None:
        """Fetch public species records for ids not already in `_species_meta`.

        One batched `allSpecies(ids:)` call per poll's unseen ids. A transient
        failure is logged and ignored: the poll keeps the REST fields, and the
        missed ids are not cached, so the next poll tries them again.
        """
        missing: list[str] = []
        seen: set[str] = set()
        for raw in species_ids:
            if raw is None:
                continue
            sid = str(raw)
            if not sid or sid in self._species_meta or sid in seen:
                continue
            seen.add(sid)
            missing.append(sid)
        if not missing:
            return
        try:
            found = await self._graphql.get_species_by_ids(missing)
        except (BirdWeatherError, AttributeError) as err:
            _LOGGER.debug("Could not look up species details: %s", err)
            return
        if not isinstance(found, dict):
            return
        for sid, details in found.items():
            if isinstance(details, dict) and details:
                self._species_meta[str(sid)] = details

    def _species_with_details(self, row: dict[str, Any]) -> dict[str, Any]:
        sid = row.get("id")
        details = self._species_meta.get(str(sid)) if sid is not None else None
        return _merge_species(row, details)

    def _graphql_detection(self, node: dict[str, Any]) -> dict[str, Any]:
        """REST detection node -> the shape `raw_detection_from_node` reads.

        The structural differences are small: REST calls the behavior fields
        `behavior_key` and `behavior_confidence`, and its `timestamp` carries
        milliseconds, which are dropped so it matches GraphQL's whole seconds.
        """
        mapped = dict(node)
        if "timestamp" in mapped:
            mapped["timestamp"] = _whole_seconds(mapped["timestamp"])
        if mapped.get("behaviorCode") in (None, "") and mapped.get("behavior_key") not in (None, ""):
            mapped["behaviorCode"] = mapped["behavior_key"]
        if mapped.get("behaviorConfidence") is None and mapped.get("behavior_confidence") is not None:
            mapped["behaviorConfidence"] = mapped["behavior_confidence"]
        mapped["species"] = self._species_with_details(dict(mapped.get("species") or {}))
        return mapped

    # --- data (same contract as BirdWeatherClient) ---------------------------

    async def _fetch_detection_nodes(
        self,
        first: int,
        classifications: list[str] | None = None,
        period: dict[str, Any] | None = None,
        stop_at_ids: set[str] | None = None,
    ) -> tuple[list[dict[str, Any]], bool, bool]:
        """Up to `first` newest detections, whether `first` cut the result
        short, and whether paging stopped because a page overlapped `stop_at_ids`.

        Paged with the last-seen-ID cursor. Stops on an empty or short page, a
        cursor it has already used, or the first page that contains an id in
        `stop_at_ids` (that page is included). Repeated detection IDs are
        dropped. `period` becomes the endpoint's `from` / `to`.
        """
        if first <= 0:
            return [], False, False
        nodes: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        stop = {str(item) for item in stop_at_ids} if stop_at_ids else set()
        bounds = _period_query(period)
        cursor: Any = None
        for _ in range(max(0, math.ceil(first / _PAGE_SIZE))):
            limit = min(_PAGE_SIZE, max(first - len(nodes), 1))
            payload = await self._get(
                "detections",
                {
                    "limit": limit,
                    "cursor": cursor,
                    "classification": ",".join(classifications) if classifications else None,
                    **bounds,
                },
            )
            page = payload.get("detections") or []
            if not page:
                return nodes, False, False
            added = 0
            page_ids: set[str] = set()
            for node in page:
                detection_id = node.get("id")
                if detection_id is not None:
                    sid = str(detection_id)
                    page_ids.add(sid)
                    if sid in seen_ids:
                        continue
                    seen_ids.add(sid)
                nodes.append(node)
                added += 1
            if stop and page_ids & stop:
                return nodes, False, True
            if len(nodes) >= first:
                return nodes[:first], len(page) >= limit, False
            last_id = page[-1].get("id")
            if added == 0 or len(page) < limit or last_id is None or last_id == cursor:
                return nodes, False, False
            cursor = last_id
        return nodes, False, False

    async def get_raw_detections(
        self,
        station_id: str,
        first: int = 300,
        classifications: list[str] | None = None,
        period: dict[str, Any] | None = None,
        stop_at_ids: set[str] | None = None,
    ) -> dict[str, Any]:
        """Recent detection events in the pipeline's raw-payload shape.

        `station_id` is accepted for interface parity and ignored: the token
        already scopes every request to one station. `truncated` is True when
        `first` cut the feed short, and `overlapped` is True when `stop_at_ids`
        ended the paging early. Species codes, photo credit and reference links
        are filled from the cached public species records when the REST row
        doesn't already carry them.
        """
        nodes, truncated, overlapped = await self._fetch_detection_nodes(
            first, classifications, period, stop_at_ids
        )
        await self._ensure_species_details(
            (node.get("species") or {}).get("id") for node in nodes
        )
        return {
            "detections": [
                raw_detection_from_node(self._graphql_detection(node)) for node in nodes
            ],
            "truncated": truncated,
            "overlapped": overlapped,
        }

    async def _list_species(
        self,
        *,
        limit: int,
        classification: str,
        period: str | None = None,
        since: datetime | date | None = None,
    ) -> list[dict[str, Any]]:
        """Species heard in a window, top first, fetched page by page."""
        rows: list[dict[str, Any]] = []
        for page_no in range(1, _MAX_SPECIES_PAGES + 1):
            size = min(_PAGE_SIZE, limit - len(rows))
            if size <= 0:
                break
            payload = await self._get(
                "species",
                {
                    "period": None if since else period,
                    "since": (
                        None if since is None
                        else _iso(since) if isinstance(since, datetime)
                        else since.isoformat()
                    ),
                    "classification": classification,
                    "limit": size,
                    "page": page_no,
                },
            )
            page = payload.get("species") or []
            rows.extend(page)
            if len(page) < size:
                break
        return rows[:limit]

    async def _all_time_species(self, today: date) -> list[dict[str, Any]]:
        """The paged all-time bird list for `today`, fetched at most once a day."""
        cached = self._all_time_by_day.get(today)
        if cached is not None:
            return cached
        rows = await self._list_species(
            limit=_SPECIES_SET_LIMIT, classification=API_BIRDS, period="all"
        )
        # One day at a time: a new `today` replaces yesterday's list.
        self._all_time_by_day = {today: rows}
        return rows

    @staticmethod
    def _total(row: dict[str, Any]) -> int:
        return int((row.get("detections") or {}).get("total") or 0)

    async def get_baseline_count(
        self, station_id: str, months: int = 1, limit: int = 200
    ) -> list[dict[str, Any]]:
        """Rarity baseline as `[{bird, count}]`: birds over the trailing months."""
        since = _months_ago(datetime.now(UTC), int(months))
        rows = await self._list_species(
            limit=limit, classification=API_BIRDS, since=since
        )
        return [
            {"bird": r["commonName"], "count": self._total(r)}
            for r in rows
            if r.get("commonName")
        ]

    async def get_overview(
        self,
        station_id: str,
        *,
        today: date,
        new_species_cutoff: date,
        baseline_days: int,
        timezone: str | None = None,
    ) -> dict[str, Any]:
        """The same aggregates as the GraphQL overview, from `stats` and `species`.

        "Today" is the trailing 24 hours (`timezone` is accepted so the
        signature matches the GraphQL client; REST windows are absolute). A
        species is new within the window when every one of its all-time
        detections falls inside it: its count since the cutoff equals its
        all-time count. The all-time list is cached for `today` and shared
        with `get_known_species`. `history_earliest` is always None (the REST
        API doesn't report the first detection), which also skips the
        long-term statistics backfill.

        eBird and alpha codes, photo credit and reference links on the top
        lists are filled from the cached public species records.
        """
        now = datetime.now(UTC)
        day_ago = now - timedelta(days=1)
        (
            today_stats,
            baseline_stats,
            life_stats,
            today_rows,
            recent_rows,
            all_rows,
            bat_stats,
        ) = await asyncio.gather(
            self.get_stats(since=day_ago, classification=API_BIRDS),
            self.get_stats(since=now - timedelta(days=baseline_days), classification=API_BIRDS),
            self.get_stats(period="all", classification=API_BIRDS),
            self._list_species(
                limit=_TODAY_TOP_LIMIT, classification=API_BIRDS, since=day_ago
            ),
            self._list_species(
                limit=_SPECIES_SET_LIMIT,
                classification=API_BIRDS,
                since=new_species_cutoff,
            ),
            self._all_time_species(today),
            self.get_stats(since=day_ago, classification=API_BATS),
        )
        bat_rows: list[dict[str, Any]] = []
        if bat_stats["detections"]:
            bat_rows = await self._list_species(
                limit=_BAT_TOP_LIMIT, classification=API_BATS, since=day_ago
            )
        await self._ensure_species_details(
            row.get("id")
            for row in (*today_rows, *recent_rows, *all_rows, *bat_rows)
        )

        all_time = {r["commonName"]: self._total(r) for r in all_rows if r.get("commonName")}
        new_names = {
            r["commonName"]
            for r in recent_rows
            if r.get("commonName")
            and r["commonName"] in all_time
            and self._total(r) >= all_time[r["commonName"]]
        }

        def _top(rows: list[dict[str, Any]], cls: str) -> list[dict[str, Any]]:
            out: list[dict[str, Any]] = []
            for raw in rows:
                row = self._species_with_details(raw)
                if not row.get("commonName"):
                    continue
                out.append(
                    {
                        "species": row["commonName"],
                        "scientific_name": row.get("scientificName") or "",
                        "sp_code": row.get("ebirdCode") or "",
                        "image_url": row.get("imageUrl"),
                        "count": self._total(row),
                        "classification": cls,
                        **_species_attribution(row),
                    }
                )
            return out

        baseline_det = baseline_stats["detections"]
        return {
            "history_earliest": None,
            "today_total": today_stats["detections"],
            "today_species_count": today_stats["species"],
            "lifetime_species": life_stats["species"],
            "typical_daily": (
                round(baseline_det / baseline_days, 1) if baseline_det else None
            ),
            "new_species_window": len(new_names),
            # Every bird species the station's all-time list holds, for
            # reconciling the species log; None when the list may be cut short.
            "known_species": (
                sorted({r["commonName"] for r in all_rows if r.get("commonName")})
                if len(all_rows) < _SPECIES_SET_LIMIT
                else None
            ),
            "today_top": _top(today_rows, BIRD),
            "bat_today_total": bat_stats["detections"],
            "bat_today_top": _top(bat_rows, BAT),
        }

    async def get_known_species(self, station_id: str, *, today: date) -> list[str]:
        """Names of every bird species the station has ever recorded.

        Uses the all-time species list cached for `today` (the same list
        `get_overview` pages at most once per calendar day). An empty list
        means the station has no detections yet.
        """
        names: list[str] = []
        seen: set[str] = set()
        for row in await self._all_time_species(today):
            name = row.get("commonName")
            if name and name not in seen:
                seen.add(name)
                names.append(name)
        return names

    async def station_has_bats(self, station_id: str, days: int = 30) -> bool:
        """Whether the station recorded any bats in the trailing `days`."""
        stats = await self.get_stats(
            since=datetime.now(UTC) - timedelta(days=days), classification=API_BATS
        )
        return stats["detections"] > 0
