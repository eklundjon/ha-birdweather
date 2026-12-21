from __future__ import annotations

import asyncio
import inspect
import logging
from collections import OrderedDict
from datetime import UTC, date, datetime, timedelta, tzinfo
from typing import Any, cast
from zoneinfo import ZoneInfo

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.debounce import Debouncer
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .client import (
    API_BATS,
    API_BIRDS,
    BAT,
    BIRD,
    BirdWeatherAuthError,
    BirdWeatherClient,
    BirdWeatherError,
    BirdWeatherNotFoundError,
    BirdWeatherSource,
    raw_detection_from_node,
)
from .const import (
    ACTIVITY_BASELINE_DAYS,
    BAT_ACTIVITY_QUIET_MINUTES,
    BAT_FETCH_LIMIT,
    CONF_ABSENCE_DAYS,
    CONF_ALERT_MIN_CONFIDENCE,
    CONF_AUDIO_ENABLED,
    CONF_BAT_SUPPORT,
    CONF_FEED_MIN_CONFIDENCE,
    CONF_NEW_SPECIES_WINDOW_DAYS,
    CONF_NOTABLE_RARITY_WEIGHT,
    CONF_RARITY_PERIOD_MONTHS,
    CONF_REALTIME_ENABLED,
    CONF_RECENT_WINDOW_HOURS,
    CONF_SCAN_INTERVAL,
    CONF_STATION_ID,
    CONF_STATION_NAME,
    CONF_STATION_TOKEN,
    CONF_WATCHED_EXTRA,
    CONF_WATCHED_SPECIES,
    DAILY_WINDOW_HOURS,
    DEFAULT_ABSENCE_DAYS,
    DEFAULT_ALERT_MIN_CONFIDENCE,
    DEFAULT_AUDIO_ENABLED,
    DEFAULT_BAT_SUPPORT,
    DEFAULT_FEED_MIN_CONFIDENCE,
    DEFAULT_NOTABLE_RARITY_WEIGHT,
    DEFAULT_REALTIME_ENABLED,
    DEFAULT_SCAN_INTERVAL,
    DETECTION_SAFETY_LIMIT,
    DIEL_WINDOW_DAYS,
    DOMAIN,
    EVENT_BIRDWEATHER,
    KNOWN_DETECTION_IDS_LIMIT,
    LAST_DETECTION_EVENT_LIMIT,
    LIVE_DETECTION_LIMIT,
    LIVE_REFRESH_COOLDOWN,
    NEW_SPECIES_HISTORY_LIMIT,
    NEW_SPECIES_WINDOW_DAYS,
    NOTABILITY_WINDOW_HOURS,
    RARITY_PERIOD_MONTHS,
    RECENT_WINDOW_HOURS,
    SPECIES_LOG_GRACE_HOURS,
    SPECIES_LOG_PURGE_MIN,
    SPECIES_LOG_PURGE_SHARE,
    TRIGGER_BAT_ACTIVITY,
    TRIGGER_FIRST_OF_DAY,
    TRIGGER_NEW_SPECIES,
    TRIGGER_UNUSUAL_VISITOR,
    TRIGGER_WATCHED_SPECIES,
)
from .normalize import (
    _ATTR_KEYS,
    _allaboutbirds_url,
    _apply_notability_scores,
    _apply_rarity_scores,
    _build_recent_events,
    _confidence_band,
    _ebird_url,
    _filter_by_confidence,
    _filter_by_dt,
    _first_seen_per_species,
    _ml_url,
    _moment,
    _normalise_detections,
    _parse_dt,
    _peak_hour,
    _process_baseline_count,
    _ranked,
    _wikipedia_url,
)
from .realtime import BirdWeatherRealtime
from .rest_client import BirdWeatherRestClient
from .statistics import async_import_history_statistics

_LOGGER = logging.getLogger(__name__)

# UpdateFailed(retry_after=...) delays the next refresh (Home Assistant 2025.12+).
# Older versions don't accept the argument, so check once.
_UPDATE_FAILED_TAKES_RETRY_AFTER = (
    "retry_after" in inspect.signature(UpdateFailed.__init__).parameters
)


def _timezone_name(tz: tzinfo) -> str | None:
    """The IANA name for BirdWeather's period `timezone` field, or None for a zone
    that has no such name."""
    if isinstance(tz, ZoneInfo):
        return tz.key
    return "UTC" if tz is UTC else None


def _auth_failed() -> ConfigEntryAuthFailed:
    """A translated ConfigEntryAuthFailed: BirdWeather rejected the station token,
    which starts Home Assistant's re-authentication flow."""
    return ConfigEntryAuthFailed(
        translation_domain=DOMAIN, translation_key="invalid_token"
    )


def _update_failed(
    translation_key: str,
    retry_after: float | None = None,
    **placeholders: str,
) -> UpdateFailed:
    """A translated UpdateFailed, carrying retry_after where this Home Assistant
    supports it. The message comes from strings.json's `exceptions`.
    """
    kwargs: dict[str, Any] = {
        "translation_domain": DOMAIN,
        "translation_key": translation_key,
        "translation_placeholders": placeholders or None,
    }
    if retry_after is not None and _UPDATE_FAILED_TAKES_RETRY_AFTER:
        kwargs["retry_after"] = retry_after
    return UpdateFailed(**kwargs)


class _FetchLog:
    """Logs the best-effort fetches' failures once per outage.

    A fetch that fails keeps being retried on every poll (the once-a-day ones
    because their date is set only on success). Warn on its first failure,
    log the repeats at debug, and say when it works again, so an outage logs
    a pair of lines per fetch rather than one per poll.
    """

    def __init__(self) -> None:
        self._failing: set[str] = set()

    def failed(self, what: str, err: Exception) -> None:
        if what in self._failing:
            _LOGGER.debug("Still could not fetch %s: %s", what, err)
            return
        self._failing.add(what)
        _LOGGER.warning("Could not fetch %s: %s", what, err)

    def succeeded(self, what: str) -> None:
        if what in self._failing:
            self._failing.discard(what)
            _LOGGER.info("Fetched %s again", what)


def async_get_entry_device(
    hass: HomeAssistant, identifier: tuple[str, str], entry_id: str
) -> dr.DeviceEntry | None:
    """The entry's device with this identifier, or None.

    device_registry.async_get_device is deprecated from 2026.9 (identifiers
    are unique per config entry now) and breaks in 2027.8. Its replacement
    doesn't exist before 2026.8, so fall back on older versions.
    """
    reg = dr.async_get(hass)
    if hasattr(reg, "async_get_device_by_identifier"):
        return reg.async_get_device_by_identifier(identifier, entry_id)
    return reg.async_get_device(identifiers={identifier})

_STORE_VERSION = 1

# Per-station .storage suffixes — the live set, removed when the entry is removed
# (see async_remove_stores). Keep in sync with the Store(...) creation in __init__.
_STORE_SUFFIXES = (
    "seen_species",
    "last_seen",
    "yearly",
    "seven_day",
    "recent_events",
    "species_meta",
    "last_by_class",
    "seen_today",
)

# Legacy per-station stores from earlier versions: the five cold maps now folded
# into species_meta, plus the old .sticky (now the event buffer + live notable).
# Migrated/cleaned on load and also removed on entry removal.
_LEGACY_STORE_SUFFIXES = (
    "sp_codes",
    "sci_names",
    "image_urls",
    "image_attr",
    "links",
    "sticky",
)
# Keys of the consolidated species_meta store, in (key, in-memory attr) form.
_META_KEYS = ("sp_codes", "sci_names", "image_urls", "image_attr", "links")

type BirdWeatherConfigEntry = ConfigEntry[BirdWeatherCoordinator]


class BirdWeatherCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Polls the BirdWeather GraphQL API and normalises it for sensors.

    The data pipeline (normalise / rarity / notability / recency / new-species
    / unusual-visitor / sticky stores / 7-day / events) is the Haikubox
    pipeline reused verbatim; only the data *source* differs. The client
    presents BirdWeather data in the raw shape the pipeline expects, and
    BirdWeather supplies image URLs directly (no image cache needed).
    """

    def __init__(self, hass: HomeAssistant, entry: BirdWeatherConfigEntry) -> None:
        station_id = entry.data[CONF_STATION_ID]
        # Poll interval is user-tunable (minutes); an options change reloads the
        # entry, so a new interval takes effect via this fresh coordinator.
        scan_minutes = entry.options.get(
            CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL // 60
        )
        super().__init__(
            hass,
            _LOGGER,
            # Include the station id so log lines disambiguate which station they
            # refer to when more than one is configured.
            name=f"{DOMAIN} {station_id}",
            config_entry=entry,
            update_interval=timedelta(minutes=scan_minutes),
            # Live pushes ask for a refresh through this debouncer: the first
            # runs at once, the rest are batched (see LIVE_REFRESH_COOLDOWN).
            request_refresh_debouncer=Debouncer(
                hass,
                _LOGGER,
                cooldown=LIVE_REFRESH_COOLDOWN,
                immediate=True,
            ),
        )
        self.station_id = station_id
        self.device_name = entry.data.get(CONF_STATION_NAME, "BirdWeather Station")
        self._session = async_get_clientsession(hass)
        # GraphQL unless _async_setup finds a stored token whose station the
        # public API can't see. Both clients share BirdWeatherSource, so nothing
        # below depends on which one this becomes.
        self._client: BirdWeatherSource = BirdWeatherClient(self._session)
        # The GraphQL client while the visibility check is still unanswered
        # (it failed at setup, so polls use the token in the meantime); None
        # once the choice is made. See _async_select_client.
        self._graphql_pending: BirdWeatherClient | None = None

        # Rarity baseline (topSpecies counts) — refreshed once per calendar day.
        self._baseline_ranks: dict[str, int] = {}
        self._baseline_species_count: int = 0
        self._baseline_fetched_date: date | None = None
        self._baseline_available = False

        # Diel activity (time-of-day histogram) — a slow-changing daily rhythm,
        # so refreshed once per calendar day. `by_species` maps common name → a
        # 24-bucket hourly count array; `station` is the summed station-wide curve.
        self._diel_by_species: dict[str, list[int]] = {}
        self._diel_station: list[int] = []
        self._diel_fetched_date: date | None = None

        # Long-term statistics backfill — imported once per calendar day.
        self._stats_imported_date: date | None = None
        # Whether the "looks like a deleted history" warning has been logged
        # for the current mismatch (reset once the log and BirdWeather agree).
        self._purge_warned = False

        # The station's own time zone (BirdWeather's Station.timezone). None
        # until resolved, or when it is missing or invalid, in which case day
        # boundaries use Home Assistant's time zone.
        self._station_tz: ZoneInfo | None = None
        # The local date on which a reply with no usable zone was last
        # received; such a reply is asked again on the next local day.
        self._station_tz_checked_date: date | None = None
        # The zone name an "unknown zone" warning was last logged for.
        self._station_tz_warned: str | None = None
        # Which best-effort fetches are failing, so each logs once per outage.
        self._fetch_log = _FetchLog()
        # The device model from the station's type and edition ("PUC (bat
        # edition)"), once BirdWeather has reported one, and the local date
        # of the last reply without one (asked again the next local day).
        self.station_model: str | None = None
        self._station_model_checked_date: date | None = None
        # The zone day boundaries currently use, and a counter that goes up
        # whenever that zone changes (including when it is first resolved).
        self._local_tz: tzinfo | None = None
        self._station_timezone_generation = 0
        # The raw bird detections of the trailing 24 hours, before the
        # confidence filter, kept between polls so later polls only fetch
        # what is newer. None until the first successful poll.
        self._detection_window: list[dict[str, Any]] | None = None
        # True while the oldest part of the 24h window was left out because a
        # fetch hit DETECTION_SAFETY_LIMIT. The detections left out are older
        # than _detections_truncated_before (the oldest detection that fetch
        # returned), so the gap has left the window once the cutoff passes it.
        self._detections_truncated = False
        self._detections_truncated_before: datetime | None = None

        # Rolling buffer of the most-recent detection EVENTS (newest-first,
        # capped at LAST_DETECTION_EVENT_LIMIT), persisted. This backs
        # last_detection: "the last detection" is the last detection no matter
        # how old, so it must NOT drain when the live feed empties (station
        # offline). The buffer survives restarts and outages; its head is the
        # last_detection state. notable_species is deliberately NOT sticky — it's
        # "notable observed in the last 24 h", so it drains with its window.
        self._event_buffer: list[dict[str, Any]] = []

        # Bat support (entry data, changed via reconfigure, which reloads). Off:
        # bats aren't even fetched. On: they come from their own class-filtered
        # feed and get their own sensors and events. The bird feed and every
        # bird figure are filtered to BirdWeather's avian class either way.
        self._bat_support: bool = entry.data.get(CONF_BAT_SUPPORT, DEFAULT_BAT_SUPPORT)
        # The newest bird and newest bat event, persisted on their own: the
        # shared event buffer can be a single night of bats, so deriving
        # last_bird_detection from it would lose the bird after a restart.
        self._last_by_class: dict[str, dict[str, Any] | None] = {BIRD: None, BAT: None}
        # Bats in the recent window on the previous poll (watched_species edge).
        self._prev_recent_bats: set[str] | None = None

        # Persistent stores
        self._store           = Store(hass, _STORE_VERSION, f"{DOMAIN}.{station_id}.seen_species")
        self._last_seen_store  = Store(hass, _STORE_VERSION, f"{DOMAIN}.{station_id}.last_seen")
        self._yearly_store     = Store(hass, _STORE_VERSION, f"{DOMAIN}.{station_id}.yearly")
        self._seven_day_store  = Store(hass, _STORE_VERSION, f"{DOMAIN}.{station_id}.seven_day")
        self._events_store     = Store(hass, _STORE_VERSION, f"{DOMAIN}.{station_id}.recent_events")
        # The five cold per-species lookup maps (sp_codes, sci_names, image_urls,
        # image_attr, links) change together (when a new species is first seen)
        # and are static otherwise, so they share one store rather than five —
        # fewer files and one write instead of five. They stay separate dicts in
        # memory; only persistence is consolidated. (Migrated from the old
        # per-map stores on first load — see _load_stores.)
        self._meta_store       = Store(hass, _STORE_VERSION, f"{DOMAIN}.{station_id}.species_meta")
        self._by_class_store   = Store(hass, _STORE_VERSION, f"{DOMAIN}.{station_id}.last_by_class")
        self._seen_today_store = Store(hass, _STORE_VERSION, f"{DOMAIN}.{station_id}.seen_today")

        # In-memory store state
        # species → first_seen ISO. "" for a species the station had already
        # heard before this install (BirdWeather has no per-species first date).
        self._seen_species: dict[str, str] = {}
        # True on a fresh install until the station's full species history has
        # been folded into _seen_species (retried each poll if the request fails).
        self._history_pending = True
        self._sp_codes: dict[str, str] = {}           # species → sp_code
        self._sci_names: dict[str, str] = {}          # species → scientific_name
        self._last_seen: dict[str, str] = {}          # species → last_seen ISO
        self._image_urls: dict[str, str] = {}         # sp_code → image URL
        # sp_code → {image_credit, image_credit_url, image_license, image_license_url}
        self._image_attr: dict[str, dict[str, Any]] = {}
        # sp_code → {ebird_url, wikipedia_url} (upstream URLs BirdWeather supplies)
        self._links_cache: dict[str, dict[str, Any]] = {}
        # Bats seen, by name → {scientific_name, image_url, wikipedia_url,
        # birdweather_url, photo attribution}. Bats have no eBird code, which is
        # what the maps above are keyed by, so they keep their own. Also how a
        # name in _seen_species is known to be a bat.
        self._bats: dict[str, dict[str, Any]] = {}
        self._baseline_items: list[dict[str, Any]] = []
        self._seven_day_data: dict[str, list] = {}

        # unusual_visitor edge detection (None until first poll baselines).
        self._prev_recent_species: set[str] | None = None

        # first_of_day: the species already announced on the station's current
        # local day, and that day's date (ISO). Persisted, so a restart
        # mid-day doesn't announce them again. The day is the station's own
        # (its IANA zone from BirdWeather), falling back to Home Assistant's
        # zone until that's known. `_first_of_day_primed` is False until the
        # first evaluation of a session: a fresh install, or a restart onto a
        # new day, records what's already been heard without announcing it.
        self._seen_today: set[str] = set()
        self._seen_today_date: str | None = None
        self._first_of_day_primed = False
        # The station time zone generation seen at the last evaluation, so a
        # change of resolved zone can be noticed.
        self._first_of_day_tz_generation: int | None = None

        # Live detections (realtime.py). The socket runs in a background task of
        # the entry. _known_ids holds recently seen detection ids (polled or
        # pushed), newest last, so a repeat push is ignored. Pushed detections
        # merge straight into _detection_window (birds) and _bat_window (bats),
        # with _pushed_ids tracking the ones no API poll has confirmed yet.
        self._realtime: BirdWeatherRealtime | None = None
        self._realtime_task: asyncio.Task[None] | None = None
        self._realtime_was_down = False
        self._known_ids: OrderedDict[str, None] = OrderedDict()
        self._pushed_ids: OrderedDict[str, None] = OrderedDict()
        # Cached feeds and aggregates from the last API poll, so push-triggered
        # refreshes rebuild from memory until the scan interval elapses or a
        # reconnect catch-up is pending.
        self._bat_window: list[dict[str, Any]] = []
        self._cached_overview: dict[str, Any] = {}
        self._cached_sensors: dict[str, Any] = {}
        # When the last poll attempt started (successful or not), and how long
        # the API asked us to wait after it failed, if it sent a Retry-After.
        self._last_poll_at: datetime | None = None
        self._poll_retry_after: float | None = None
        self._catchup_pending = False

    # ------------------------------------------------------------------
    # DataUpdateCoordinator interface
    # ------------------------------------------------------------------

    async def _async_local_timezone(self) -> tzinfo:
        """The time zone that day boundaries are computed in.

        The station's own zone once BirdWeather has reported a valid one; until
        then, and whenever it is missing or invalid, Home Assistant's
        configured zone (UTC if that is unset). Once a valid zone is known it
        isn't asked for again. A reply with no usable zone (missing, empty or
        invalid) is asked again once per local day, in case BirdWeather fixes
        it. A failed request is retried on the next poll.
        """
        if self._station_tz is None:
            fallback = dt_util.get_default_time_zone()
            local_today = datetime.now(fallback).date()
            if self._station_tz_checked_date != local_today:
                try:
                    name = await self._client.get_station_timezone(self.station_id)
                except BirdWeatherError as err:
                    _LOGGER.debug("Could not fetch the station time zone: %s", err)
                else:
                    self._station_tz_checked_date = local_today
                    zone = await dt_util.async_get_time_zone(name) if name else None
                    if isinstance(zone, ZoneInfo):
                        self._station_tz = zone
                    elif name and name != self._station_tz_warned:
                        self._station_tz_warned = name
                        _LOGGER.warning(
                            "Ignoring unknown station time zone %r; using Home "
                            "Assistant's time zone for day boundaries",
                            name,
                        )
        resolved = self._station_tz or dt_util.get_default_time_zone()
        if resolved != self._local_tz:
            self._local_tz = resolved
            self._station_timezone_generation += 1
        return resolved

    async def _async_station_model(self, today: date) -> None:
        """Learn the device model from the station's type and edition.

        Asked once; a reply with no type is asked again the next local day,
        and a failed request on the next poll. On the first poll the device
        doesn't exist yet and the entities register it with this model; when
        the model arrives later, the existing device is updated.
        """
        if self.station_model is not None or self._station_model_checked_date == today:
            return
        try:
            model = await self._client.get_station_model(self.station_id)
        except BirdWeatherError as err:
            _LOGGER.debug("Could not fetch the station type: %s", err)
            return
        self._station_model_checked_date = today
        if model is None:
            return
        self.station_model = model
        device = async_get_entry_device(
            self.hass, (DOMAIN, self.station_id), self.config_entry.entry_id
        )
        if device is not None and device.model != model:
            dr.async_get(self.hass).async_update_device(device.id, model=model)

    async def _async_bird_window(self) -> dict[str, Any]:
        """The raw bird detections of the trailing 24 hours, before the
        confidence filter.

        The first poll after start-up fetches the whole window. Later polls
        page newest-first only until a page holds a detection already confirmed
        by a previous poll, merge the new detections in (by detection ID),
        reconcile any unconfirmed live pushes, and drop detections older than
        24 hours. When no overlap turns up, the pages already fetched cover the
        whole window (or hit the safety limit), so they replace the polled part
        of the cache.
        """
        cached = self._detection_window
        polled_known_ids = {
            str(d["id"])
            for d in cached or []
            if d.get("id") is not None and str(d["id"]) not in self._pushed_ids
        }
        raw = await self._client.get_raw_detections(
            self.station_id,
            first=DETECTION_SAFETY_LIMIT,
            classifications=[API_BIRDS],
            period={"count": DAILY_WINDOW_HOURS, "unit": "hour"},
            stop_at_ids=polled_known_ids or None,
        )
        fetched = list(raw.get("detections") or [])
        overlapped = bool(polled_known_ids) and bool(raw.get("overlapped"))
        now = datetime.now(UTC)
        threshold = now - timedelta(hours=DAILY_WINDOW_HOURS)
        if not overlapped:
            # A fetch that didn't overlap replaced the cache, so its own
            # truncation decides: truncated means everything older than its
            # oldest detection is missing.
            if raw.get("truncated"):
                stamps = [
                    dt for item in fetched if (dt := _parse_dt(item.get("dt"))) is not None
                ]
                self._detections_truncated_before = min(stamps) if stamps else now
            else:
                self._detections_truncated_before = None
        elif (
            self._detections_truncated_before is not None
            and threshold >= self._detections_truncated_before
        ):
            # The missing tail of the truncated fetch has aged out.
            self._detections_truncated_before = None
        self._note_truncation(self._detections_truncated_before is not None)
        window = self._reconcile_window(
            fetched, cached, overlapped=overlapped, now=now, bat=False
        )
        self._detection_window = window
        return {"detections": [dict(d) for d in window]}

    def _note_truncation(self, truncated: bool) -> None:
        """Record whether the 24h window is missing its oldest detections,
        logging the change once rather than on every poll."""
        if truncated and not self._detections_truncated:
            _LOGGER.warning(
                "The station has more than %d detections in the last %d hours; "
                "the oldest ones are left out of the feed-derived sensors",
                DETECTION_SAFETY_LIMIT,
                DAILY_WINDOW_HOURS,
            )
        self._detections_truncated = truncated

    async def _async_setup(self) -> None:
        """One-time setup before the first refresh: rehydrate persisted stores,
        choose GraphQL or REST, and decide bat support for an entry set up
        before it existed."""
        await self._load_stores()
        await self._async_select_client()
        if CONF_BAT_SUPPORT not in self.config_entry.data:
            await self._async_decide_bat_support()

    async def _async_select_client(self) -> None:
        """Use GraphQL whenever it can see the station.

        A stored token is kept for any station. On setup and on every reload
        this asks GraphQL: a station it returns stays on BirdWeatherClient, and
        None (not visible) switches this entry to the token's REST client.

        A failed check leaves the choice open. Polls use the token meanwhile,
        so a station GraphQL doesn't return still polls when it can't be reached,
        and each poll asks again (_async_recheck_client) until GraphQL answers.
        Staying on GraphQL instead would fail every poll of such a station.
        """
        token = self.config_entry.data.get(CONF_STATION_TOKEN)
        if not token:
            return
        # Still the GraphQL client from __init__: setup runs this first.
        graphql = cast(BirdWeatherClient, self._client)
        visible = await self._async_station_visible(graphql)
        if visible:
            return
        self._client = BirdWeatherRestClient(
            self._session, token, graphql_client=graphql
        )
        if visible is None:
            self._graphql_pending = graphql

    async def _async_recheck_client(self) -> None:
        """Retry a visibility check that failed at setup, once per poll.

        Visible switches the entry to GraphQL; not visible settles it on REST.
        """
        graphql = self._graphql_pending
        if graphql is None:
            return
        visible = await self._async_station_visible(graphql)
        if visible is None:
            return
        self._graphql_pending = None
        if not visible:
            return
        _LOGGER.debug("The public API can see the station; switching to it")
        self._client = graphql
        # REST has no time zone, hourly curve or daily history, and its empty
        # answers count as today's check. Ask GraphQL for them on this poll.
        self._station_tz_checked_date = None
        self._station_model_checked_date = None
        self._diel_fetched_date = None
        self._stats_imported_date = None

    async def _async_station_visible(self, graphql: BirdWeatherClient) -> bool | None:
        """Whether the public API returns the station; None if it can't be asked."""
        try:
            station = await graphql.get_station(self.station_id)
        except BirdWeatherError as err:
            _LOGGER.debug(
                "Could not check whether the station is visible to the public API: %s",
                err,
            )
            return None
        return station is not None

    async def _async_decide_bat_support(self) -> None:
        """One-time choice for an entry set up before bat support existed.

        Such a station has been counting any bats it hears as birds, so turn
        bat support on if BirdWeather says it hears bats, and save the answer
        either way so this never runs again (or overrides a later choice made
        in reconfigure). Runs during the first refresh, before the platforms
        set up and before the update listener is attached, so the bat sensors
        appear on this same start without a reload. If BirdWeather can't be
        reached, nothing is saved and it's tried again next start.
        """
        try:
            found = await self._client.station_has_bats(self.station_id)
        except BirdWeatherError as err:
            _LOGGER.debug("Could not check the station for bats: %s", err)
            return
        self._bat_support = found
        self.hass.config_entries.async_update_entry(
            self.config_entry,
            data={**self.config_entry.data, CONF_BAT_SUPPORT: found},
        )
        if found:
            _LOGGER.info(
                "%s hears bats, so bat support is now on; turn it off with "
                "Reconfigure if you don't want it",
                self.device_name,
            )

    # ------------------------------------------------------------------
    # Live detections (push), on top of the poll
    # ------------------------------------------------------------------

    @property
    def realtime_enabled(self) -> bool:
        return self.config_entry.options.get(
            CONF_REALTIME_ENABLED, DEFAULT_REALTIME_ENABLED
        )

    @property
    def realtime_connected(self) -> bool:
        """Whether the live subscription is up right now."""
        return self._realtime is not None and self._realtime.connected

    async def async_start_realtime(self) -> None:
        """Start the live-detection socket, unless the option is off.

        Called once after the first refresh. The socket runs in a background task
        of the config entry (cancelled with it) and never affects setup: if it
        can't connect it keeps retrying quietly while the poll does the work.
        """
        if not self.realtime_enabled or self._realtime is not None:
            return
        self._realtime = BirdWeatherRealtime(
            self._session,
            self.station_id,
            self._on_live_detection,
            self._on_realtime_connection,
        )
        self._realtime_task = self.config_entry.async_create_background_task(
            self.hass, self._realtime.run(), f"{DOMAIN} {self.station_id} live detections"
        )

    async def async_shutdown(self) -> None:
        """Stop the live socket too, then the coordinator."""
        task, self._realtime_task = self._realtime_task, None
        if task is not None and not task.done():
            task.cancel()
            await asyncio.wait({task})
        await super().async_shutdown()

    def _remember_ids(self, ids: Any) -> None:
        for detection_id in ids:
            if detection_id:
                self._known_ids[detection_id] = None
                self._known_ids.move_to_end(detection_id)
        while len(self._known_ids) > KNOWN_DETECTION_IDS_LIMIT:
            self._known_ids.popitem(last=False)

    def _should_poll(self, now: datetime) -> bool:
        """Whether this refresh should hit the BirdWeather API.

        When live detections are on, push-triggered refreshes rebuild from the
        cached feeds in memory until the last poll attempt is as old as the
        scan interval (or as the Retry-After a failed poll was given, if
        longer), or a reconnect catch-up is pending. Gating on the age of the
        last attempt, not the last success, keeps a failing API from being
        retried by every push, and gating on age rather than on what triggered
        the refresh ensures a busy station still polls on schedule even though
        each refresh reschedules the coordinator's periodic timer.
        """
        if not self.realtime_enabled or self._last_poll_at is None or self._catchup_pending:
            return True
        interval = self.update_interval
        if interval is None:
            return True
        wait = interval.total_seconds()
        if self._poll_retry_after is not None:
            wait = max(wait, self._poll_retry_after)
        age = (now - self._last_poll_at).total_seconds()
        return age < 0 or age >= wait

    def _add_pushed_detection(self, raw: dict[str, Any]) -> None:
        """Merge a pushed detection into the in-memory bird or bat window."""
        detection_id = str(raw["id"])
        self._pushed_ids[detection_id] = None
        self._pushed_ids.move_to_end(detection_id)
        while len(self._pushed_ids) > LIVE_DETECTION_LIMIT:
            evicted_id, _ = self._pushed_ids.popitem(last=False)
            if self._detection_window is not None:
                self._detection_window = [
                    d for d in self._detection_window if str(d.get("id")) != evicted_id
                ]
            self._bat_window = [
                d for d in self._bat_window if str(d.get("id")) != evicted_id
            ]
        if raw.get("classification") == BAT:
            self._bat_window.append(raw)
            self._bat_window.sort(
                key=lambda d: _parse_dt(d.get("dt")) or datetime.min.replace(tzinfo=UTC),
                reverse=True,
            )
        else:
            if self._detection_window is None:
                self._detection_window = [raw]
            else:
                self._detection_window.append(raw)
                self._detection_window.sort(
                    key=lambda d: _parse_dt(d.get("dt")) or datetime.min.replace(tzinfo=UTC),
                    reverse=True,
                )

    def _reconcile_window(
        self,
        fetched: list[dict[str, Any]],
        cached: list[dict[str, Any]] | None,
        *,
        overlapped: bool,
        now: datetime,
        bat: bool,
    ) -> list[dict[str, Any]]:
        """Combine freshly polled detections with the cached window and any
        unconfirmed live pushes.

        Records polled ids so a later push of one is ignored. An unconfirmed
        push is dropped once the poll lists it, once it is undated or older
        than the daily window, or once the poll has moved past it (the feed
        now holds something newer without it).
        """
        cutoff = now - timedelta(hours=DAILY_WINDOW_HOURS)
        fetched_ids = {str(d["id"]) for d in fetched if d.get("id") is not None}
        self._remember_ids(fetched_ids)

        kept_polled: list[dict[str, Any]] = []
        if overlapped and cached:
            for item in cached:
                det_id = item.get("id")
                key = str(det_id) if det_id is not None else None
                if key is not None and (key in self._pushed_ids or key in fetched_ids):
                    continue
                kept_polled.append(item)

        newest_polled = max(
            (t for d in (*fetched, *kept_polled) if (t := _parse_dt(d.get("dt")))),
            default=None,
        )

        kept_pushes: list[dict[str, Any]] = []
        for item in cached or []:
            det_id = item.get("id")
            key = str(det_id) if det_id is not None else None
            if key is None or key not in self._pushed_ids:
                continue
            seen_at = _parse_dt(item.get("dt"))
            if (
                key in fetched_ids
                or seen_at is None
                or seen_at < cutoff
                or (newest_polled is not None and seen_at <= newest_polled)
                or (bat and not self._bat_support)
            ):
                self._pushed_ids.pop(key, None)
                continue
            kept_pushes.append(item)

        merged: list[dict[str, Any]] = []
        seen: set[str] = set()
        for item in [*kept_pushes, *fetched, *kept_polled]:
            det_id = item.get("id")
            if det_id is not None:
                key = str(det_id)
                if key in seen:
                    continue
                seen.add(key)
            merged.append(item)

        if kept_pushes:
            merged.sort(
                key=lambda d: _parse_dt(d.get("dt")) or datetime.min.replace(tzinfo=UTC),
                reverse=True,
            )

        if not bat:
            merged = [
                item
                for item in merged
                if (dt := _parse_dt(item.get("dt"))) is None or dt >= cutoff
            ]
        return merged

    def _cached_bird_window(self, now: datetime) -> dict[str, Any]:
        """Return a trimmed copy of the in-memory bird window without polling."""
        cutoff = now - timedelta(hours=DAILY_WINDOW_HOURS)
        if (
            self._detections_truncated_before is not None
            and cutoff >= self._detections_truncated_before
        ):
            self._detections_truncated_before = None
        self._note_truncation(self._detections_truncated_before is not None)
        kept: list[dict[str, Any]] = []
        for item in self._detection_window or []:
            det_id = item.get("id")
            key = str(det_id) if det_id is not None else None
            dt = _parse_dt(item.get("dt"))
            if key is not None and key in self._pushed_ids:
                if dt is None or dt < cutoff:
                    self._pushed_ids.pop(key, None)
                    continue
            elif dt is not None and dt < cutoff:
                continue
            kept.append(item)
        if self._detection_window is not None:
            self._detection_window = kept
        return {"detections": [dict(d) for d in kept]}

    def _cached_bat_window(self, now: datetime) -> dict[str, Any]:
        """Return a trimmed copy of the in-memory bat window without polling."""
        if not self._bat_support:
            for item in self._bat_window:
                if item.get("id") is not None:
                    self._pushed_ids.pop(str(item["id"]), None)
            self._bat_window = []
            return {"detections": []}
        cutoff = now - timedelta(hours=DAILY_WINDOW_HOURS)
        kept: list[dict[str, Any]] = []
        for item in self._bat_window:
            det_id = item.get("id")
            key = str(det_id) if det_id is not None else None
            if key is not None and key in self._pushed_ids:
                dt = _parse_dt(item.get("dt"))
                if dt is None or dt < cutoff:
                    self._pushed_ids.pop(key, None)
                    continue
            kept.append(item)
        self._bat_window = kept
        return {"detections": [dict(d) for d in kept]}

    @callback
    def _on_live_detection(self, node: dict[str, Any]) -> None:
        """A detection arrived over the socket: fold it into the in-memory
        window and request a debounced rebuild.

        A detection the poll or an earlier push already delivered is ignored, and
        so is a bat when bat support is off (the poll wouldn't fetch it either).
        Anything else is added directly to the in-memory window so the next
        refresh rebuilds from cache without hitting the API.
        """
        raw = raw_detection_from_node(node)
        detection_id = raw["id"]
        if not detection_id or detection_id in self._known_ids:
            return
        self._remember_ids([detection_id])
        if raw["classification"] == BAT and not self._bat_support:
            return
        self._add_pushed_detection(raw)
        self.config_entry.async_create_task(
            self.hass, self.async_request_refresh(), f"{DOMAIN} live refresh"
        )

    @callback
    def _on_realtime_connection(self, connected: bool) -> None:
        """After a gap in the socket, poll once to fill in what it missed."""
        if not connected:
            self._realtime_was_down = True
        elif self._realtime_was_down:
            self._realtime_was_down = False
            self._catchup_pending = True
            self.config_entry.async_create_task(
                self.hass, self.async_request_refresh(), f"{DOMAIN} live catch-up"
            )

    def _merge_event_buffer(self, poll_events: list[dict[str, Any]]) -> bool:
        """Merge this poll's events into the rolling last-N buffer that backs
        last_detection. De-duped by species and last_seen, newest-first, capped
        at LAST_DETECTION_EVENT_LIMIT. Returns whether the buffer changed
        (→ persist). The species is its eBird code, or its name when it has
        none (every bat), so two bats heard in the same second both stay.
        """
        existing = {self._event_key(e) for e in self._event_buffer}
        added = False
        for ev in poll_events:
            key = self._event_key(ev)
            if ev.get("last_seen") and key not in existing:
                self._event_buffer.append(dict(ev))
                existing.add(key)
                added = True
        if added:
            self._event_buffer.sort(key=lambda e: _moment(e.get("last_seen")), reverse=True)
            del self._event_buffer[LAST_DETECTION_EVENT_LIMIT:]
        return added

    @staticmethod
    def _event_key(event: dict[str, Any]) -> tuple[Any, Any]:
        return (event.get("sp_code") or event.get("species"), event.get("last_seen"))

    def _buffer_view(self, audio_enabled: bool) -> list[dict[str, Any]]:
        """Display copies of the event buffer for last_detection: fresh image_url
        (a species' photo may have been cached after the event was buffered) and
        current rarity scores, without mutating the stored buffer. audio_url is
        gated on the current audio_enabled option so toggling audio off hides the
        play button; _with_links (applied by the caller) stamps reference links.
        Bats buffered while bat support was on are left out once it's off."""
        view = []
        for stored in self._event_buffer:
            e = dict(stored)
            # Events buffered before bat support existed carry no classification.
            e.setdefault("classification", BIRD)
            if e["classification"] == BAT and not self._bat_support:
                continue
            view.append(e)
        for e in view:
            img = self._image_urls.get(e.get("sp_code"))
            if img:
                e["image_url"] = img
            if not audio_enabled:
                e["audio_url"] = None
        _apply_rarity_scores(view, self._baseline_ranks, self._baseline_species_count)
        return view

    async def _save_meta(self) -> None:
        """Persist the cold per-species maps as one species_meta store."""
        await self._meta_store.async_save({
            "sp_codes": self._sp_codes,
            "sci_names": self._sci_names,
            "image_urls": self._image_urls,
            "image_attr": self._image_attr,
            "links": self._links_cache,
            "bats": self._bats,
            # Whether the station's full species history has been folded into
            # the first-heard log. Kept apart from the log itself, which is
            # non-empty after the 24-hour seed even if the history failed.
            "history_seeded": not self._history_pending,
        })

    @staticmethod
    async def async_remove_stores(hass: HomeAssistant, station_id: str) -> None:
        """Delete this station's persistent .storage files (live + legacy).

        Called from async_remove_entry when the integration entry is removed.
        Store.async_remove() no-ops if a file is already gone."""
        for suffix in (*_STORE_SUFFIXES, *_LEGACY_STORE_SUFFIXES):
            await Store(
                hass, _STORE_VERSION, f"{DOMAIN}.{station_id}.{suffix}"
            ).async_remove()

    async def _async_update_data(self) -> dict[str, Any]:
        poll_started = datetime.now(UTC)
        should_poll = self._should_poll(poll_started)
        if should_poll:
            # Counted from the attempt, so a failed poll is rate-limited too.
            self._last_poll_at = poll_started
            self._catchup_pending = False
            self._poll_retry_after = None
            await self._async_recheck_client()

        # Day boundaries follow the station's own time zone (then Home
        # Assistant's, then UTC), so "today" rolls over at the station's
        # midnight rather than at UTC midnight.
        if should_poll:
            local_tz = await self._async_local_timezone()
        else:
            local_tz = (
                self._local_tz or self._station_tz or dt_util.get_default_time_zone()
            )
        today = datetime.now(local_tz).date()
        if should_poll:
            await self._async_station_model(today)

        # Refresh the rarity baseline once per calendar day.
        if should_poll and self._baseline_fetched_date != today:
            rarity_months = self.config_entry.options.get(
                CONF_RARITY_PERIOD_MONTHS, RARITY_PERIOD_MONTHS
            )
            try:
                baseline_raw = await self._client.get_baseline_count(
                    self.station_id, months=rarity_months
                )
                self._baseline_ranks, self._baseline_species_count, self._baseline_items = (
                    _process_baseline_count(baseline_raw)
                )
                self._baseline_fetched_date = today
                self._baseline_available = True
                self._fetch_log.succeeded("rarity baseline")
                await self._yearly_store.async_save(self._baseline_items)
            except BirdWeatherAuthError:
                raise _auth_failed() from None
            except BirdWeatherNotFoundError:
                raise _update_failed("station_not_found") from None
            except BirdWeatherError as err:
                self._fetch_log.failed("rarity baseline", err)

        if not self._baseline_available:
            raise _update_failed("no_baseline")

        # Refresh the diel activity histogram once per calendar day (best-effort;
        # a blip leaves the prior curve in place rather than failing the poll).
        if should_poll and self._diel_fetched_date != today:
            try:
                diel = await self._client.get_time_of_day(
                    self.station_id, days=DIEL_WINDOW_DAYS
                )
                self._diel_by_species = diel["by_species"]
                self._diel_station = diel["station"]
                self._diel_fetched_date = today
                self._fetch_log.succeeded("time-of-day activity")
            except BirdWeatherError as err:
                self._fetch_log.failed("time-of-day activity", err)

        if should_poll:
            try:
                raw_all = await self._async_bird_window()
            except BirdWeatherAuthError:
                raise _auth_failed() from None
            except BirdWeatherNotFoundError:
                # The public API stopped returning the station (removed, or a
                # wrong ID). Entities go unavailable, with a message that says so
                # rather than a transport error.
                raise _update_failed("station_not_found") from None
            except BirdWeatherError as err:
                self._poll_retry_after = err.retry_after
                raise _update_failed(
                    "cannot_connect", self._compute_retry_after(err), error=str(err)
                ) from err
        else:
            raw_all = self._cached_bird_window(poll_started)

        # Bats come from their own feed, so they can't crowd birds out of the
        # bird feed's limit (or vice versa). Best-effort: a blip leaves the bat
        # data as it was rather than failing the poll.
        if should_poll and self._bat_support:
            try:
                fetched_bats = await self._client.get_raw_detections(
                    self.station_id, first=BAT_FETCH_LIMIT, classifications=[API_BATS]
                )
                self._bat_window = self._reconcile_window(
                    list(fetched_bats.get("detections") or []),
                    self._bat_window,
                    overlapped=False,
                    now=datetime.now(UTC),
                    bat=True,
                )
                bat_all = {"detections": [dict(d) for d in self._bat_window]}
                self._fetch_log.succeeded("bat detections")
            except BirdWeatherAuthError:
                raise _auth_failed() from None
            except BirdWeatherError as err:
                self._fetch_log.failed("bat detections", err)
                bat_all = self._cached_bat_window(poll_started)
        else:
            bat_all = self._cached_bat_window(poll_started)

        # No audio for bats yet: their ultrasonic clips need processing to be
        # audible, which is planned separately.
        for item in bat_all["detections"]:
            item["audio"] = None

        # Feed min-confidence: drop low-confidence "maybe" events before any
        # windowing, so every feed-derived sensor + alert sees only the kept
        # set. The native count/diversity/activity aggregates come from the
        # server (get_overview) and reflect the station's own minConfidence —
        # this filter does not, and cannot, reduce those.
        feed_min = self.config_entry.options.get(
            CONF_FEED_MIN_CONFIDENCE, DEFAULT_FEED_MIN_CONFIDENCE
        )
        # Extended silence asks whether the station reported anything at all, so
        # it looks at the trailing 24h before that filter: filtered-out "maybe"
        # detections still show the station is up.
        heard_24h = bool(
            _filter_by_dt(raw_all, datetime.now(UTC) - timedelta(hours=DAILY_WINDOW_HOURS))
        )
        if feed_min:
            # A new list, so the cached unfiltered window stays whole.
            raw_all = {
                "detections": _filter_by_confidence(
                    raw_all.get("detections", []), feed_min
                )
            }
            bat_all["detections"] = _filter_by_confidence(bat_all["detections"], feed_min)

        now = datetime.now(UTC)
        # The fetch already covers the trailing 24h; the timestamp filter keeps
        # that exact (and the confidence filter above may have thinned it), and
        # carves the 1h subset out client-side.
        recent_hours = self.config_entry.options.get(
            CONF_RECENT_WINDOW_HOURS, RECENT_WINDOW_HOURS
        )
        daily_raw = {"detections": _filter_by_dt(raw_all, now - timedelta(hours=DAILY_WINDOW_HOURS))}
        recent_raw = {"detections": _filter_by_dt(daily_raw, now - timedelta(hours=recent_hours))}
        bat_daily_raw = {"detections": _filter_by_dt(bat_all, now - timedelta(hours=DAILY_WINDOW_HOURS))}
        bat_recent_raw = {"detections": _filter_by_dt(bat_daily_raw, now - timedelta(hours=recent_hours))}

        # Master switch for "play the call" (opt-in; off by default). When off,
        # audio_url is never surfaced, so the cards render no play button.
        audio_enabled = self.config_entry.options.get(
            CONF_AUDIO_ENABLED, DEFAULT_AUDIO_ENABLED
        )

        detections = _normalise_detections(recent_raw, audio_enabled)
        _apply_rarity_scores(detections, self._baseline_ranks, self._baseline_species_count)

        daily_count = sorted(
            _normalise_detections(daily_raw, audio_enabled),
            key=lambda x: x.get("count", 0),
            reverse=True,
        )
        _apply_rarity_scores(daily_count, self._baseline_ranks, self._baseline_species_count)

        # Cache the upstream eBird/Wikipedia URLs BirdWeather supplies, keyed by
        # sp_code and persisted, so store-built lists (watch-list, baseline,
        # new-species) keep links for species not heard this session. eBird
        # falls back to a template; Wikipedia has no template, so this is its
        # only source.
        # The five cold per-species maps share one species_meta store; meta_dirty
        # tracks a change to any of them across the whole poll and they're saved
        # once, below, after the last one (today_top) is updated.
        meta_dirty = False
        for item in daily_raw["detections"]:
            code = item.get("spCode") or ""
            if not code:
                continue
            links = {
                "ebird_url": item.get("ebird_url"),
                "wikipedia_url": item.get("wikipedia_url"),
                "birdweather_url": item.get("birdweather_url"),
                "alpha": item.get("alpha"),
                "alpha6": item.get("alpha6"),
            }
            if any(links.values()) and self._links_cache.get(code) != links:
                self._links_cache[code] = links
                meta_dirty = True

        # Snapshot last_seen before the update loop (for absence-gap measuring).
        prior_last_seen = dict(self._last_seen)

        # Update sp_codes / scientific_name / last_seen / image lookups.
        last_seen_dirty = False
        for d in detections:
            sp = d["species"]
            if d.get("sp_code") and sp not in self._sp_codes:
                self._sp_codes[sp] = d["sp_code"]
                meta_dirty = True
            if d.get("scientific_name") and sp not in self._sci_names:
                self._sci_names[sp] = d["scientific_name"]
                meta_dirty = True
            if d.get("sp_code") and d.get("image_url"):
                if self._image_urls.get(d["sp_code"]) != d["image_url"]:
                    self._image_urls[d["sp_code"]] = d["image_url"]
                    meta_dirty = True
            if self._cache_image_attr(d.get("sp_code", ""), d):
                meta_dirty = True
            ts = d.get("last_seen")
            if ts and _moment(ts) > _moment(self._last_seen.get(sp)):
                self._last_seen[sp] = ts
                last_seen_dirty = True

        seen_dirty = False
        # Captured before the bootstrap below seeds it, so bats seed too.
        fresh_install = not self._seen_species

        # Fresh-install bootstrap for _seen_species from the 24h window.
        if not self._seen_species and daily_count:
            first_seen_by_species = _first_seen_per_species(daily_raw)
            for d in daily_count:
                sp = d["species"]
                if not sp:
                    continue
                if d.get("sp_code"):
                    if sp not in self._sp_codes:
                        self._sp_codes[sp] = d["sp_code"]
                        meta_dirty = True
                    if d.get("image_url") and self._image_urls.get(d["sp_code"]) != d["image_url"]:
                        self._image_urls[d["sp_code"]] = d["image_url"]
                        meta_dirty = True
                if self._cache_image_attr(d.get("sp_code", ""), d):
                    meta_dirty = True
                if d.get("scientific_name") and sp not in self._sci_names:
                    self._sci_names[sp] = d["scientific_name"]
                    meta_dirty = True
                ts = d.get("last_seen")
                if ts and _moment(ts) > _moment(self._last_seen.get(sp)):
                    self._last_seen[sp] = ts
                    last_seen_dirty = True
                self._seen_species[sp] = (
                    first_seen_by_species.get(sp) or d.get("last_seen") or today.isoformat()
                )
                seen_dirty = True

        # Bats: remember each one's name, photo and links (that's also how a
        # name is known to be a bat), track last-seen, and on a fresh install
        # seed the first-seen log like the birds above.
        for item in bat_daily_raw["detections"]:
            sp = item.get("cn")
            if not sp:
                continue
            meta = {
                "scientific_name": item.get("sn") or "",
                "image_url": item.get("image"),
                "wikipedia_url": item.get("wikipedia_url"),
                "birdweather_url": item.get("birdweather_url"),
                **{k: item.get(k) for k in _ATTR_KEYS},
            }
            if self._bats.get(sp) != meta:
                self._bats[sp] = meta
                meta_dirty = True
        bat_first_seen = _first_seen_per_species(bat_daily_raw) if fresh_install else {}
        for d in _normalise_detections(bat_daily_raw, audio_enabled=False):
            sp = d["species"]
            ts = d.get("last_seen")
            if ts and _moment(ts) > _moment(self._last_seen.get(sp)):
                self._last_seen[sp] = ts
                last_seen_dirty = True
            if fresh_install and sp not in self._seen_species:
                self._seen_species[sp] = bat_first_seen.get(sp) or ts or today.isoformat()
                seen_dirty = True

        # Until the history is folded in: also fold in every species the station
        # has ever heard, not just the last 24 hours, so a bird heard last month
        # doesn't fire new_species when it next appears. The 24h pass above has
        # already recorded real first-heard times; history only adds the rest,
        # with no date. Best-effort: on failure the 24h seed stands and it's
        # retried.
        history_attempted = should_poll and self._history_pending
        if should_poll and self._history_pending:
            try:
                known = await self._client.get_known_species(self.station_id, today=today)
            except BirdWeatherError as err:
                self._fetch_log.failed("the station's species history", err)
            else:
                self._fetch_log.succeeded("the station's species history")
                self._history_pending = False
                # A retry can land after new species have turned up in this
                # poll's recent window; they are already in the all-time list.
                # Leave them for the live check below, so they still fire
                # new_species and get a real first-heard time.
                recent_names = {d["species"] for d in detections}
                recent_names.update(
                    d["species"]
                    for d in _normalise_detections(bat_recent_raw, audio_enabled=False)
                    if d.get("species")
                )
                for sp in known:
                    if sp in recent_names:
                        continue
                    if sp not in self._seen_species:
                        self._seen_species[sp] = ""
                        seen_dirty = True

        # Persist the outcome of a history attempt (folded in, or still to
        # retry) with the rest of species_meta, saved later in this poll.
        if history_attempted:
            meta_dirty = True

        if last_seen_dirty:
            await self._last_seen_store.async_save(self._last_seen)

        # Live new-species detection from the recent window.
        newly_seen: set[str] = set()
        for d in detections:
            sp = d["species"]
            if sp not in self._seen_species:
                self._seen_species[sp] = d.get("last_seen") or today.isoformat()
                newly_seen.add(sp)
                seen_dirty = True
        # The same for bats in the recent window (empty without bat support).
        bat_recent = _normalise_detections(bat_recent_raw, audio_enabled=False)
        bat_daily = _normalise_detections(bat_daily_raw, audio_enabled=False)
        newly_seen_bats: set[str] = set()
        for d in bat_recent:
            sp = d["species"]
            if sp and sp not in self._seen_species:
                self._seen_species[sp] = d.get("last_seen") or today.isoformat()
                newly_seen_bats.add(sp)
                seen_dirty = True
        if seen_dirty:
            await self._store.async_save(self._seen_species)

        seven_day_rare = await self._update_seven_day(daily_count, today)

        # Notability: weighted blend of rarity + recency over the 24h list.
        # notable is deliberately NOT sticky — it drains with its 24h window, so
        # notable_detection is the current top, or None when the window is empty
        # (station quiet/offline) → sensor "unknown". (#62)
        rarity_weight = self.config_entry.options.get(
            CONF_NOTABLE_RARITY_WEIGHT, DEFAULT_NOTABLE_RARITY_WEIGHT
        ) / 100.0
        _apply_notability_scores(daily_count, now, NOTABILITY_WINDOW_HOURS, rarity_weight)
        notable = sorted(daily_count, key=lambda x: x.get("notability_score", 0), reverse=True)

        # last_detection is backed by a persisted rolling buffer of recent EVENTS
        # (per-event, newest-first, capped), NOT the live feed — so "the last
        # detection" persists across restarts and outages (#62). Build this
        # poll's events, merge the new ones in, and persist when it changes.
        # With bat support on, the buffer (and so last_detection) takes birds
        # and bats alike; each event carries its classification.
        poll_events = _build_recent_events(
            {"detections": daily_raw["detections"] + bat_daily_raw["detections"]},
            self._baseline_ranks,
            self._baseline_species_count,
            self._image_urls.get,
            LAST_DETECTION_EVENT_LIMIT,
            audio_enabled,
        )
        if self._merge_event_buffer(poll_events):
            await self._events_store.async_save(self._event_buffer)

        # The newest bird and bats, each from its own feed: the mixed list above
        # is capped at the newest events, which on a busy morning are all birds
        # (and on a busy night all bats).
        bird_head = _build_recent_events(
            daily_raw, self._baseline_ranks, self._baseline_species_count,
            self._image_urls.get, 1, audio_enabled,
        )
        bat_events = _build_recent_events(
            bat_daily_raw, self._baseline_ranks, self._baseline_species_count,
            self._image_urls.get, LAST_DETECTION_EVENT_LIMIT, False,
        )
        prior_bat = self._last_by_class[BAT]
        if self._update_last_by_class(bird_head + bat_events):
            await self._by_class_store.async_save(self._last_by_class)

        self._fire_detection_events(detections, newly_seen, prior_last_seen)
        if self._bat_support:
            self._fire_bat_events(bat_recent, newly_seen_bats, bat_events, prior_bat)
        await self._async_fire_first_of_day(
            daily_raw["detections"]
            + (bat_daily_raw["detections"] if self._bat_support else []),
            daily_count + (bat_daily if self._bat_support else []),
            now,
            audio_enabled,
        )

        # Native per-period aggregates (activity / diversity / new-species /
        # history). Best-effort: a blip here leaves those sensors unknown rather
        # than failing the whole poll. BirdWeather's true counts make this far
        # simpler than Haikubox's local per-day store + backfill.
        if should_poll:
            try:
                overview = await self._client.get_overview(
                    self.station_id,
                    today=today,
                    new_species_cutoff=today - timedelta(
                        days=self.config_entry.options.get(
                            CONF_NEW_SPECIES_WINDOW_DAYS, NEW_SPECIES_WINDOW_DAYS
                        )
                    ),
                    baseline_days=ACTIVITY_BASELINE_DAYS,
                    timezone=_timezone_name(local_tz),
                )
            except BirdWeatherError as err:
                self._fetch_log.failed("station overview", err)
                overview = {}
            else:
                self._fetch_log.succeeded("station overview")
            self._cached_overview = overview
            known = overview.get("known_species")
            if known is not None and self._reconcile_species_log(set(known), now):
                await self._store.async_save(self._seen_species)
        else:
            overview = self._cached_overview

        # Onboard PUC hardware sensors (best-effort). Null sub-suites on a
        # station without that hardware → the sensor platform creates no
        # entities for them. A blip here doesn't fail the poll: the hardware
        # entities read unknown until the next successful fetch. Suite presence
        # gates entity creation, on the first poll that reports each suite.
        if should_poll:
            try:
                sensors = await self._client.get_sensors(self.station_id)
            except BirdWeatherError as err:
                self._fetch_log.failed("station sensors", err)
                sensors = {}
            else:
                self._fetch_log.succeeded("station sensors")
            self._cached_sensors = sensors
        else:
            sensors = self._cached_sensors

        # Backfill HA long-term statistics with the station's true daily history
        # (once per calendar day; idempotent). Needs the recorder + the history
        # start from the overview. No recorder → skip cleanly for the day.
        if should_poll and self._stats_imported_date != today:
            if "recorder" not in self.hass.config.components:
                self._stats_imported_date = today
            elif overview.get("history_earliest"):
                try:
                    await self._import_history_statistics(
                        today, overview["history_earliest"], _timezone_name(local_tz)
                    )
                    self._stats_imported_date = today
                    self._fetch_log.succeeded("history for statistics")
                except BirdWeatherError as err:
                    self._fetch_log.failed("history for statistics", err)

        # Today's top species (true counts), enriched with the rarity baseline.
        # These records carry photo attribution from the API; fold it into the
        # cache so the baseline/new-species lists can show it for species that
        # only appear here (not in the recent detection feed).
        today_top = [dict(rec) for rec in (overview.get("today_top") or [])]
        for rec in today_top:
            rec["last_seen"] = self._last_seen.get(rec["species"])
            if self._cache_image_attr(rec.get("sp_code", ""), rec):
                meta_dirty = True
        # today_top is the last writer of the cold maps this poll, so persist the
        # consolidated species_meta store once here for all of them.
        if meta_dirty:
            await self._save_meta()
        _apply_rarity_scores(today_top, self._baseline_ranks, self._baseline_species_count)

        # last_detection's head + list come from the persisted event buffer (not
        # the live feed), so they never drain on an outage (#62). notable stays
        # live — head + list drain to None / [] with the 24h window.
        recent_events_out = _ranked(self._with_links(self._buffer_view(audio_enabled)))
        notable_out = _ranked(self._with_links(notable))
        new_species_out = _ranked(self._with_links(self._build_new_species_history()))

        # Stamp reference-link URLs (eBird/Wikipedia/All About Birds) onto every
        # card-facing list, so the cards render links without constructing URLs.
        return {
            "recent_detections": _ranked(self._with_links(detections)),
            "last_detection": recent_events_out[0] if recent_events_out else None,
            "recent_events": recent_events_out,
            "notable_detection": notable_out[0] if notable_out else None,
            # The trailing-24h detection list still feeds the 7-day rarest
            # rollup and notability. Distinct key
            # from the `daily_count` *sensor* (which shows today_total) — the
            # headline count/top-species come from true native totals.
            "detections_24h": daily_count,
            # Whether any bird detection, of any confidence, arrived in the
            # trailing 24h (the extended-silence sensor).
            "heard_24h": heard_24h,
            # True when a very busy station hit DETECTION_SAFETY_LIMIT, so the
            # oldest detections of the 24h window are missing from the lists.
            "detections_truncated": self._detections_truncated,
            "daily_top_species": _ranked(self._with_links(today_top)),
            "today_total": overview.get("today_total"),
            "today_top": today_top,
            "typical_daily_count": overview.get("typical_daily"),
            "new_species_window": overview.get("new_species_window"),
            "history_earliest": overview.get("history_earliest"),
            "notable_detections": notable_out,
            "new_detections": new_species_out,
            "new_detection": new_species_out[0] if new_species_out else None,
            "lifetime_species_count": (
                overview.get("lifetime_species") or self.lifetime_species_count
            ),
            "yearly_top_species": self._with_links(self._build_baseline_top()),
            "rarest_species": _ranked(self._with_links(seven_day_rare)),
            "watched_species": _ranked(self._with_links(self._build_watched())),
            "sensors": sensors,
            # Diel activity (trailing 7-day, station-wide): the hourly curve for a
            # chart card + the peak hour for the "Peak activity hour" sensor.
            "hourly_activity": self._diel_station or None,
            "peak_activity_hour": _peak_hour(self._diel_station),
            # Bat sensors (only created with bat support on; the keys are always
            # present so turning it on needs no other change).
            "last_bird_detection": self._class_head(BIRD, audio_enabled),
            "last_bat_detection": self._class_head(BAT, audio_enabled),
            "bat_today_total": overview.get("bat_today_total", 0) if self._bat_support else 0,
            "bats_today": (
                _ranked(self._with_links(self._build_bats_today(overview)))
                if self._bat_support else []
            ),
        }

    # ------------------------------------------------------------------
    # Automation events
    # ------------------------------------------------------------------

    def _fire_detection_events(
        self,
        detections: list[dict[str, Any]],
        newly_seen: set[str],
        prior_last_seen: dict[str, str],
    ) -> None:
        by_species = {d["species"]: d for d in detections if d.get("species")}
        current_recent = set(by_species)

        for sp in newly_seen:
            if self._is_alertable(by_species[sp]):
                self._fire_event(
                    TRIGGER_NEW_SPECIES,
                    by_species[sp],
                    lifetime_species_count=self.lifetime_species_count,
                )

        if self._prev_recent_species is not None:
            threshold_days = self.config_entry.options.get(
                CONF_ABSENCE_DAYS, DEFAULT_ABSENCE_DAYS
            )
            now = datetime.now(UTC)
            for sp in current_recent - self._prev_recent_species:
                if sp in newly_seen:
                    continue
                prior = _parse_dt(prior_last_seen.get(sp))
                if prior is None:
                    continue
                days_absent = (now - prior).days
                if days_absent >= threshold_days and self._is_alertable(by_species[sp]):
                    self._fire_event(
                        TRIGGER_UNUSUAL_VISITOR, by_species[sp], days_absent=days_absent
                    )

        # Watched species: fire when a user-chosen species enters the recent
        # window (edge-gated against the previous poll, like unusual_visitor, so
        # it fires on appearance — not every poll while it lingers). Silent on
        # the first poll of a session (prev is None → no restart flood). A
        # newly-seen species that's also watched fires both events — both true.
        watched = self._watched_species()
        if watched and self._prev_recent_species is not None:
            for sp in current_recent - self._prev_recent_species:
                if sp.casefold() in watched and self._is_alertable(by_species[sp]):
                    self._fire_event(TRIGGER_WATCHED_SPECIES, by_species[sp])

        self._prev_recent_species = current_recent

    def _fire_bat_events(
        self,
        bat_recent: list[dict[str, Any]],
        newly_seen_bats: set[str],
        bat_events: list[dict[str, Any]],
        prior_bat: dict[str, Any] | None,
    ) -> None:
        """Fire this poll's bat events: new_species and watched_species exactly
        as for birds, and bat_activity when bats are heard after at least
        BAT_ACTIVITY_QUIET_MINUTES without one. Bats aren't rarity-ranked, so
        there's no unusual_visitor for them. `bat_events` is this poll's bat
        events; `prior_bat` is the newest bat event as it was before this poll.
        Identification confidence gates them like bird alerts."""
        by_species = {d["species"]: d for d in bat_recent if d.get("species")}
        bat_species_seen = sum(1 for sp in self._seen_species if self._is_bat(sp))
        for sp in newly_seen_bats:
            if self._is_alertable(by_species[sp]):
                self._fire_event(
                    TRIGGER_NEW_SPECIES, by_species[sp], lifetime_species_count=bat_species_seen
                )

        current = set(by_species)
        watched = self._watched_species()
        if watched and self._prev_recent_bats is not None:
            for sp in current - self._prev_recent_bats:
                if sp.casefold() in watched and self._is_alertable(by_species[sp]):
                    self._fire_event(TRIGGER_WATCHED_SPECIES, by_species[sp])
        self._prev_recent_bats = current

        # No previous bat (first run, or bats newly enabled): nothing to measure
        # a quiet spell against, so this poll only establishes the baseline.
        prior_dt = _parse_dt(prior_bat.get("last_seen")) if prior_bat else None
        if prior_dt is None:
            return
        new_bats = [
            ev for ev in bat_events
            if (dt := _parse_dt(ev.get("last_seen"))) is not None and dt > prior_dt
        ]
        if not new_bats:
            return
        first = min(_parse_dt(ev["last_seen"]) for ev in new_bats)
        quiet = first - prior_dt
        if quiet >= timedelta(minutes=BAT_ACTIVITY_QUIET_MINUTES):
            newest = max(new_bats, key=lambda ev: _parse_dt(ev["last_seen"]))
            if self._is_alertable(newest):
                self._fire_event(
                    TRIGGER_BAT_ACTIVITY,
                    newest,
                    count=len(new_bats),
                    quiet_minutes=int(quiet.total_seconds() // 60),
                )

    async def _async_fire_first_of_day(
        self,
        detections: list[dict[str, Any]],
        records: list[dict[str, Any]],
        now: datetime,
        audio_enabled: bool = True,
    ) -> None:
        """Fire first_of_day for each species heard for the first time today.

        ``detections`` holds the individual detections of the trailing 24 hours
        (birds, plus bats with bat support) and ``records`` the matching
        per-species records, used for the event payload. For each species the
        earliest detection of today that clears the alert confidence gate is
        the one announced, so a later doubtful detection doesn't hold it back.
        "Today" is the station's local day (``station_tzinfo``), and the set of
        species already announced resets when that date changes. The first
        evaluation of a session is quiet when it has to start a new set (a
        fresh install, or a restart onto a new day), so setup never announces a
        burst of species heard earlier today. A restart later the same day
        restores the saved set and carries on from there. If the resolved
        station time zone changes after the first evaluation, today is recorded
        again quietly instead of mistaking the shift for a midnight rollover.
        """
        tz = self.station_tzinfo
        generation = self.station_timezone_generation
        local_today = now.astimezone(tz).date().isoformat()

        changed = False
        quiet = False
        zone_changed = (
            self._first_of_day_tz_generation is not None
            and generation != self._first_of_day_tz_generation
            and self._first_of_day_primed
        )
        self._first_of_day_tz_generation = generation
        if zone_changed:
            quiet = True
            self._seen_today = set()
            self._seen_today_date = local_today
            changed = True
        elif self._seen_today_date != local_today:
            quiet = not self._first_of_day_primed
            self._seen_today = set()
            self._seen_today_date = local_today
            changed = True
        self._first_of_day_primed = True

        # Each species' detections today, oldest first, keyed by species name.
        by_species: dict[str, list[tuple[datetime, dict[str, Any]]]] = {}
        for item in detections:
            if not isinstance(item, dict):
                continue
            sp = item.get("cn")
            heard = _parse_dt(item.get("dt"))
            if not sp or heard is None:
                continue
            if heard.astimezone(tz).date().isoformat() != local_today:
                continue
            by_species.setdefault(sp, []).append((heard, item))
        meta = {r["species"]: r for r in records if r.get("species")}

        candidates: list[tuple[datetime, str, dict[str, Any] | None]] = []
        for sp, items in by_species.items():
            if sp in self._seen_today:
                continue
            items.sort(key=lambda pair: pair[0])
            if quiet:
                candidates.append((items[0][0], sp, None))
                continue
            for heard, item in items:
                if self._is_alertable(item):
                    candidates.append((heard, sp, item))
                    break

        for _heard, sp, item in sorted(candidates, key=lambda c: c[0]):
            self._seen_today.add(sp)
            changed = True
            if item is None:
                continue
            record = dict(meta.get(sp) or _normalise_detections(
                {"detections": [item]}, audio_enabled
            )[0])
            # Describe the detection that was announced, not the newest one.
            record["last_seen"] = item.get("dt")
            record["confidence"] = item.get("confidence")
            record["confidence_band"] = _confidence_band(item.get("confidence"))
            record["audio_url"] = (
                item.get("audio")
                if audio_enabled and record.get("classification") != BAT
                else None
            )
            self._fire_event(TRIGGER_FIRST_OF_DAY, record, local_date=local_today)

        if changed:
            await self._seen_today_store.async_save(
                {"date": self._seen_today_date, "species": sorted(self._seen_today)}
            )

    def _is_alertable(self, record: dict[str, Any]) -> bool:
        """Whether a detection clears the alert min-confidence gate.

        Lets a user keep maybes in the feed (feed filter low or off) while only
        being alerted on confident hits. Always true at 0. With the gate on, a
        record with no numeric confidence isn't alertable (it can't be shown to
        clear the bar)."""
        alert_min = self.config_entry.options.get(
            CONF_ALERT_MIN_CONFIDENCE, DEFAULT_ALERT_MIN_CONFIDENCE
        ) / 100.0
        if alert_min <= 0:
            return True
        c = record.get("confidence")
        return isinstance(c, (int, float)) and c >= alert_min

    def _update_last_by_class(self, events: list[dict[str, Any]]) -> bool:
        """Keep the newest bird and newest bat event, given candidates tagged
        with their classification. Returns whether either changed (→ persist)."""
        changed = False
        for cls in (BIRD, BAT):
            stored = self._last_by_class[cls]
            stored_dt = _parse_dt(stored.get("last_seen")) if stored else None
            for ev in events:
                if ev.get("classification", BIRD) != cls:
                    continue
                dt = _parse_dt(ev.get("last_seen"))
                if dt is not None and (stored_dt is None or dt > stored_dt):
                    stored = dict(ev)
                    stored_dt = dt
                    changed = True
            self._last_by_class[cls] = stored
        return changed

    def _class_head(self, cls: str, audio_enabled: bool) -> dict[str, Any] | None:
        """Display copy of the newest bird or bat event (fresh image, links).
        audio_url is gated on the current audio_enabled option, as in
        _buffer_view: the stored event keeps the URL it was saved with."""
        rec = self._last_by_class[cls]
        if rec is None:
            return None
        rec = dict(rec)
        if not audio_enabled:
            rec["audio_url"] = None
        img = self._image_urls.get(rec.get("sp_code")) or (
            self._bats.get(rec.get("species"), {}).get("image_url")
        )
        if img:
            rec["image_url"] = img
        return self._with_links([rec])[0]

    def _build_bats_today(self, overview: dict[str, Any]) -> list[dict[str, Any]]:
        """Today's bats by true detection count (BirdWeather's bat-filtered
        topSpecies), the bat counterpart of daily_top_species — without rarity,
        which is a bird measure. Behavior comes from each bat's latest event."""
        latest = {
            e.get("species"): e
            for e in reversed(self._event_buffer)
            if e.get("classification") == BAT
        }
        if (head := self._last_by_class[BAT]) is not None:
            latest[head.get("species")] = head
        result = []
        for rec in overview.get("bat_today_top") or []:
            ev = latest.get(rec["species"]) or {}
            result.append({
                **rec,
                "last_seen": self._last_seen.get(rec["species"]),
                **{k: ev.get(k) for k in ("behavior", "behavior_code", "behavior_confidence")},
            })
        return result

    def _reconcile_species_log(self, known: set[str], now: datetime) -> bool:
        """Drop birds BirdWeather no longer lists from the species log.

        Station owners delete misidentified detections, and BirdWeather's lists
        then forget the species, but the log kept it: the species could never
        fire new_species again, and lifetime_species_count crept above the
        Lifetime species sensor. `known` is every bird species BirdWeather
        still lists for the station.

        Only birds are checked (the lists are birds only), and only entries
        first heard at least SPECIES_LOG_GRACE_HOURS ago, so a species just
        heard isn't dropped before BirdWeather's lists catch up. An undated
        entry came from BirdWeather's history, so it counts as old. If more
        than SPECIES_LOG_PURGE_SHARE of the log (and at least
        SPECIES_LOG_PURGE_MIN species) would go at once, the station's history
        was most likely deleted: the log is kept and a warning is logged once.
        Returns whether the log changed.
        """
        cutoff = now - timedelta(hours=SPECIES_LOG_GRACE_HOURS)
        gone = [
            sp
            for sp, first_seen in self._seen_species.items()
            if sp not in known
            and not self._is_bat(sp)
            and ((heard := _parse_dt(first_seen)) is None or heard < cutoff)
        ]
        if not gone:
            self._purge_warned = False
            return False
        birds = self.lifetime_species_count
        if len(gone) >= SPECIES_LOG_PURGE_MIN and len(gone) > birds * SPECIES_LOG_PURGE_SHARE:
            if not self._purge_warned:
                self._purge_warned = True
                _LOGGER.warning(
                    "%d of the %d species in %s's log are no longer in BirdWeather's "
                    "history. If the station's history was deleted, remove and re-add "
                    "the entry to start the log over (see the troubleshooting docs)",
                    len(gone),
                    birds,
                    self.device_name,
                )
            return False
        for sp in gone:
            del self._seen_species[sp]
        _LOGGER.info(
            "Removed %d species BirdWeather no longer lists from %s's log: %s",
            len(gone),
            self.device_name,
            ", ".join(sorted(gone)),
        )
        return True

    def _is_bat(self, species: str) -> bool:
        """Whether a name in the first-seen log is a bat."""
        return species in self._bats

    def _watched_species(self) -> set[str]:
        """Case-folded set of common names to watch, from the options flow:
        the pick-list selections plus the free-text list (one name per line)."""
        opts = self.config_entry.options
        names = list(opts.get(CONF_WATCHED_SPECIES) or [])
        names += [ln.strip() for ln in (opts.get(CONF_WATCHED_EXTRA) or "").splitlines()]
        return {n.casefold() for n in names if n.strip()}

    @property
    def known_species(self) -> list[str]:
        """Species this station has been seen to detect (for the watch-list
        picker in the options flow), sorted alphabetically. Bats only with bat
        support on."""
        return sorted(
            sp for sp in self._seen_species if self._bat_support or not self._is_bat(sp)
        )

    def _compute_retry_after(self, err: BirdWeatherError) -> float | None:
        """The API's Retry-After for a failed request, when it's worth honoring.

        Only a delay longer than the poll interval counts: Home Assistant uses
        retry_after as the next interval, so a shorter one would poll sooner.
        """
        seconds = err.retry_after
        interval = self.update_interval
        if seconds is None or (interval and seconds <= interval.total_seconds()):
            return None
        return seconds

    def _fire_event(self, trigger_type: str, record: dict[str, Any], **extra: Any) -> None:
        device = async_get_entry_device(
            self.hass, (DOMAIN, self.station_id), self.config_entry.entry_id
        )
        if device is None:
            return
        self.hass.bus.async_fire(
            EVENT_BIRDWEATHER,
            {
                "device_id": device.id,
                "station_id": self.station_id,
                "device_name": self.device_name,
                "type": trigger_type,
                "classification": record.get("classification") or BIRD,
                "species": record.get("species"),
                "scientific_name": record.get("scientific_name"),
                "sp_code": record.get("sp_code"),
                "image_url": record.get("image_url"),
                "audio_url": record.get("audio_url"),
                "confidence": record.get("confidence"),
                "confidence_band": record.get("confidence_band"),
                "last_seen": record.get("last_seen"),
                "rarity_score": record.get("rarity_score"),
                "yearly_rank": record.get("yearly_rank"),
                "behavior": record.get("behavior"),
                "behavior_code": record.get("behavior_code"),
                "behavior_confidence": record.get("behavior_confidence"),
                "count": record.get("count"),
                # Reference links, so automations (and the new-species
                # blueprint's buttons) can deep-link. Bats get only Wikipedia
                # and BirdWeather.
                **self._links_for(
                    record.get("species", ""),
                    record.get("sp_code", ""),
                    record.get("scientific_name"),
                ),
                **extra,
            },
        )

    # ------------------------------------------------------------------
    # Store helpers
    # ------------------------------------------------------------------

    def _store_for(self, suffix: str) -> Store:
        return Store(self.hass, _STORE_VERSION, f"{DOMAIN}.{self.station_id}.{suffix}")

    async def _load_stores(self) -> None:
        seen      = await self._store.async_load()
        last_seen = await self._last_seen_store.async_load()
        yearly    = await self._yearly_store.async_load()
        seven_day = await self._seven_day_store.async_load()
        events    = await self._events_store.async_load()
        by_class  = await self._by_class_store.async_load()
        seen_today = await self._seen_today_store.async_load()
        if (
            isinstance(seen_today, dict)
            and isinstance(seen_today.get("date"), str)
            and isinstance(seen_today.get("species"), list)
        ):
            self._seen_today_date = seen_today["date"]
            self._seen_today = {sp for sp in seen_today["species"] if isinstance(sp, str)}
        if isinstance(by_class, dict):
            for cls in (BIRD, BAT):
                rec = by_class.get(cls)
                if isinstance(rec, dict) and rec.get("last_seen"):
                    self._last_by_class[cls] = rec

        self._seen_species   = seen      if isinstance(seen, dict)      else {}
        self._last_seen      = last_seen if isinstance(last_seen, dict) else {}
        self._baseline_items   = yearly    if isinstance(yearly, list)    else []
        self._baseline_available = isinstance(yearly, list)
        self._seven_day_data = seven_day if isinstance(seven_day, dict) else {}

        # The five cold per-species maps load from one species_meta store. On the
        # first load after upgrade it won't exist yet — assemble it from the old
        # per-map stores (migrate), then persist the consolidated copy.
        meta = await self._meta_store.async_load()
        migrated = False
        if not isinstance(meta, dict):
            meta = {}
            for key in _META_KEYS:
                data = await self._store_for(key).async_load()
                if isinstance(data, dict):
                    meta[key] = data
            migrated = bool(meta)

        def _d(key: str) -> dict:
            value = meta.get(key)
            return value if isinstance(value, dict) else {}

        self._sp_codes    = _d("sp_codes")
        self._sci_names   = _d("sci_names")
        self._image_urls  = _d("image_urls")
        self._image_attr  = _d("image_attr")
        self._links_cache = _d("links")
        self._bats        = _d("bats")

        # Whether the history has been folded in is a persisted flag. Stores
        # written before the flag existed don't have it, so they are seeded
        # once too: an install that predates the history seed would otherwise
        # announce every species it hadn't heard since setup as new. Folding
        # only adds names missing from the log, so recorded dates stay as they
        # are.
        self._history_pending = meta.get("history_seeded") is not True

        if migrated:
            await self._save_meta()

        # Rehydrate the rolling event buffer so last_detection shows its last
        # value immediately after a restart (and survives an outage) instead of
        # "unknown" until the next live detection. Keep only well-formed records,
        # newest-first, capped — a corrupt/hand-edited store can't crash us.
        if isinstance(events, list):
            self._event_buffer = [
                e for e in events if isinstance(e, dict) and e.get("last_seen")
            ]
            self._event_buffer.sort(key=lambda e: _moment(e.get("last_seen")), reverse=True)
            del self._event_buffer[LAST_DETECTION_EVENT_LIMIT:]

        # One-time cleanup of the legacy per-map + .sticky stores now folded into
        # species_meta / the event buffer. async_remove no-ops if already gone.
        for legacy in _LEGACY_STORE_SUFFIXES:
            await self._store_for(legacy).async_remove()

        self._baseline_ranks = {
            item["species"]: item["rank"]
            for item in self._baseline_items
            if isinstance(item, dict) and item.get("species") and item.get("rank")
        }
        self._baseline_species_count = len(self._baseline_ranks)

    async def _update_seven_day(
        self, detections: list[dict[str, Any]], today: date
    ) -> list[dict[str, Any]]:
        today_str = today.isoformat()
        today_map: dict[str, dict] = {
            item["species"]: item for item in self._seven_day_data.get(today_str, [])
        }

        dirty = False
        for d in detections:
            sp = d["species"]
            existing = today_map.get(sp)
            if existing is None or d.get("rarity_score", 0) >= existing.get("rarity_score", 0):
                # >= so an equally rare sighting still refreshes count and
                # last_seen; saved only when the row actually changes.
                row = {
                    "species": sp,
                    "sp_code": d.get("sp_code", ""),
                    "scientific_name": d.get("scientific_name", ""),
                    "rarity_score": d.get("rarity_score", 0.0),
                    "yearly_rank": d.get("yearly_rank", 0),
                    "count": d.get("count", 0),
                    "last_seen": d.get("last_seen"),
                }
                if row != existing:
                    today_map[sp] = row
                    dirty = True

        self._seven_day_data[today_str] = list(today_map.values())

        cutoff = (today - timedelta(days=7)).isoformat()
        for k in [k for k in self._seven_day_data if k < cutoff]:
            del self._seven_day_data[k]
            dirty = True

        if dirty:
            await self._seven_day_store.async_save(self._seven_day_data)

        merged: dict[str, dict] = {}
        for day_items in self._seven_day_data.values():
            for item in day_items:
                sp = item["species"]
                existing = merged.get(sp)
                if existing is None or item.get("rarity_score", 0) >= existing.get("rarity_score", 0):
                    merged[sp] = dict(item)

        ordered = sorted(merged.values(), key=lambda x: x.get("rarity_score", 0), reverse=True)
        for rec in ordered:
            sp_code = rec.get("sp_code", "")
            rec["image_url"] = self._image_urls.get(sp_code)
            rec.update(self._image_attribution(sp_code))
        return ordered

    # ------------------------------------------------------------------
    # Dataset builders (store-only, no API calls)
    # ------------------------------------------------------------------

    def _cache_image_attr(self, sp_code: str, record: dict[str, Any]) -> bool:
        """Remember a species' photo credit/license (keyed by sp_code) so sticky
        and store-built records keep their attribution. Returns True if changed.
        """
        if not sp_code:
            return False
        attr = {k: record.get(k) for k in _ATTR_KEYS}
        if not any(attr.values()):  # nothing worth caching yet
            return False
        if self._image_attr.get(sp_code) != attr:
            self._image_attr[sp_code] = attr
            return True
        return False

    def _image_attribution(self, sp_code: str) -> dict[str, Any]:
        """Cached photo credit/license for a species code (None values if unknown)."""
        attr = self._image_attr.get(sp_code) or {}
        return {k: attr.get(k) for k in _ATTR_KEYS}

    async def _import_history_statistics(
        self, today: date, earliest_iso: str, timezone: str | None = None
    ) -> None:
        """Thin wrapper over statistics.async_import_history_statistics (keeps the
        recorder backfill — and its lazy recorder imports — out of this module)."""
        await async_import_history_statistics(
            self.hass,
            self._client,
            self.station_id,
            self.device_name,
            today,
            earliest_iso,
            timezone,
        )

    def _links_for(
        self, species: str, sp_code: str, scientific_name: str | None = None
    ) -> dict[str, Any]:
        """Reference-link URLs for a record, surfaced by the integration so the
        cards just render them (no URL construction in the card). BirdWeather
        supplies authoritative eBird / Wikipedia / BirdWeather URLs (cached); All
        About Birds and Macaulay Library are templated (from the common name and
        the eBird code respectively). eBird and Wikipedia fall back to a template
        (from the eBird code and the scientific name) if the upstream URL isn't
        cached yet, e.g. a watched species not heard since a restart.
        BirdWeather's species page has no template (it's a BirdWeather-only
        page), so it's only present once cached from the feed. Bats get only their Wikipedia and BirdWeather pages: eBird, All
        About Birds and Macaulay Library are bird references."""
        if bat := self._bats.get(species):
            return {
                "ebird_url": None,
                "wikipedia_url": bat.get("wikipedia_url"),
                "allaboutbirds_url": None,
                "macaulay_url": None,
                "birdweather_url": bat.get("birdweather_url"),
                "alpha": None,
                "alpha6": None,
            }
        cached = self._links_cache.get(sp_code) or {}
        return {
            "ebird_url": cached.get("ebird_url") or _ebird_url(sp_code),
            "wikipedia_url": cached.get("wikipedia_url")
            or _wikipedia_url(scientific_name or self._sci_names.get(species)),
            "allaboutbirds_url": _allaboutbirds_url(species),
            "macaulay_url": _ml_url(sp_code),
            "birdweather_url": cached.get("birdweather_url"),
            # Alpha banding codes ride along on the same per-species cache so the
            # detail-view chip is consistent across every card list (incl. the
            # store-built and native-aggregate lists, not just the live feed).
            "alpha": cached.get("alpha"),
            "alpha6": cached.get("alpha6"),
        }

    def _with_links(self, records: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Stamp per-species metadata onto each record: reference-link URLs plus
        the diel `hourly` activity array (24 buckets) for the card's sparkline."""
        for r in records:
            r.update(self._links_for(
                r.get("species", ""), r.get("sp_code", ""), r.get("scientific_name")
            ))
            r["hourly"] = self._diel_by_species.get(r.get("species", ""))
        return records

    def _build_baseline_top(self) -> list[dict[str, Any]]:
        result = []
        for item in self._baseline_items:
            sp = item["species"]
            sp_code = self._sp_codes.get(sp, "")
            result.append({
                **item,
                "sp_code": sp_code,
                "scientific_name": self._sci_names.get(sp, ""),
                "last_seen": self._last_seen.get(sp),
                "image_url": self._image_urls.get(sp_code),
                **self._image_attribution(sp_code),
            })
        return result

    def _build_new_species_history(self) -> list[dict[str, Any]]:
        if not self._seen_species:
            return []
        # A bird list: bats' first sightings fire new_species but aren't
        # listed here. Neither are species with no first-heard date (heard
        # before the install), which are known but not "new".
        sorted_items = sorted(
            (
                (sp, fs)
                for sp, fs in self._seen_species.items()
                if fs and not self._is_bat(sp)
            ),
            key=lambda kv: _moment(kv[1]),
            reverse=True,
        )[:NEW_SPECIES_HISTORY_LIMIT]
        denom = max(self._baseline_species_count, 1)
        result: list[dict[str, Any]] = []
        for species, first_seen in sorted_items:
            sp_code = self._sp_codes.get(species, "")
            rank = self._baseline_ranks.get(species, self._baseline_species_count)
            result.append({
                "species": species,
                "scientific_name": self._sci_names.get(species, ""),
                "sp_code": sp_code,
                "image_url": self._image_urls.get(sp_code),
                "last_seen": self._last_seen.get(species),
                "first_seen": first_seen,
                "rarity_score": round(rank / denom, 4),
                "yearly_rank": rank,
                **self._image_attribution(sp_code),
            })
        return result

    def _build_watched(self) -> list[dict[str, Any]]:
        """Watch-list species this station has detected, most-recently-heard
        first — powers the "Birds of interest" list card. Watched species the
        station has never recorded aren't listed (nothing to render); they're
        still covered by the watched_species device trigger when they arrive.
        Watched bats take their details from the bat map, and aren't listed
        while bat support is off."""
        watched = self._watched_species()
        if not watched:
            return []
        denom = max(self._baseline_species_count, 1)
        result: list[dict[str, Any]] = []
        for species in self._seen_species:
            if species.casefold() not in watched:
                continue
            if (bat := self._bats.get(species)) is not None:
                if not self._bat_support:
                    continue
                # Bats have no eBird code and no rarity (a bird measure).
                result.append({
                    "species": species,
                    "scientific_name": bat.get("scientific_name") or "",
                    "sp_code": "",
                    "image_url": bat.get("image_url"),
                    "last_seen": self._last_seen.get(species),
                    "first_seen": self._seen_species.get(species) or None,
                    "classification": BAT,
                    **{k: bat.get(k) for k in _ATTR_KEYS},
                })
                continue
            sp_code = self._sp_codes.get(species, "")
            rank = self._baseline_ranks.get(species, self._baseline_species_count)
            result.append({
                "species": species,
                "scientific_name": self._sci_names.get(species, ""),
                "sp_code": sp_code,
                "image_url": self._image_urls.get(sp_code),
                "last_seen": self._last_seen.get(species),
                "first_seen": self._seen_species.get(species) or None,
                "rarity_score": round(rank / denom, 4),
                "yearly_rank": rank,
                "classification": BIRD,
                **self._image_attribution(sp_code),
            })
        result.sort(key=lambda x: _moment(x.get("last_seen")), reverse=True)
        return result

    # ------------------------------------------------------------------
    # Public properties (diagnostics)
    # ------------------------------------------------------------------

    @property
    def station_tzinfo(self) -> tzinfo:
        """The time zone day boundaries are computed in: the station's own zone
        once known, otherwise Home Assistant's configured zone (then UTC)."""
        return self._local_tz or self._station_tz or dt_util.get_default_time_zone()

    @property
    def station_timezone_generation(self) -> int:
        """Goes up by one whenever the resolved time zone changes, including
        when it is first resolved, so a change can be detected by comparison."""
        return self._station_timezone_generation

    @property
    def station_timezone(self) -> str | None:
        """The station's own IANA time zone, or None while it is unknown or invalid
        (day boundaries then follow Home Assistant's time zone)."""
        return self._station_tz.key if self._station_tz else None

    @property
    def baseline_fetched_date(self) -> date | None:
        return self._baseline_fetched_date

    @property
    def baseline_species_count(self) -> int:
        return self._baseline_species_count

    @property
    def lifetime_species_count(self) -> int:
        """Bird species ever recorded (the first-seen log also holds bats)."""
        return sum(1 for sp in self._seen_species if not self._is_bat(sp))
