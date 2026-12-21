DOMAIN = "birdweather"

# A BirdWeather station is identified by its station ID (chosen during
# onboarding via nearby-station discovery, or pasted). Stations need no
# credential — the GraphQL API serves their data anonymously.
CONF_STATION_ID = "station_id"
CONF_STATION_NAME = "station_name"
# Optional station auth token, a fallback for a station the public API doesn't
# return (BirdWeather can apparently mark one private; we haven't seen one).
# It's a credential: kept in the entry's data, redacted from diagnostics, and
# never logged. With no token the entry reads the public GraphQL API.
CONF_STATION_TOKEN = "station_token"
# Bat support is part of the entry's data, set in the setup flow and changed
# through reconfigure (not an option): it decides which entities exist. When
# it's off, bats are ignored entirely; when on, they get their own sensors and
# events. Bird figures never include bats either way.
CONF_BAT_SUPPORT = "bat_support"
DEFAULT_BAT_SUPPORT = False
# bat_activity fires when bats are heard after at least this long without one.
BAT_ACTIVITY_QUIET_MINUTES = 60

# Onboarding discovery radius (km) around HA's configured location.
CONF_RADIUS_KM = "radius_km"
DEFAULT_RADIUS_KM = 25

# Public GraphQL endpoint (see client.py). No auth needed.
API_URL = "https://app.birdweather.com/graphql"
# Station-token REST API (see rest_client.py), used when a token is configured.
REST_API_URL = "https://app.birdweather.com/api/v1"

# How often to poll (seconds). User-tunable via CONF_SCAN_INTERVAL (in MINUTES,
# 5–60); an options change reloads the entry so a new interval takes effect.
DEFAULT_SCAN_INTERVAL = 600  # 10 minutes
CONF_SCAN_INTERVAL = "scan_interval"  # stored in minutes

# Sliding windows, mirroring the Haikubox pipeline: the recent (1h) view is
# derived client-side from the 24h pull; "daily" sensors use the trailing 24h.
# The recent window is user-tunable via CONF_RECENT_WINDOW_HOURS (1–24).
RECENT_WINDOW_HOURS = 1
CONF_RECENT_WINDOW_HOURS = "recent_window_hours"
DAILY_WINDOW_HOURS = 24

# The bird feed asks BirdWeather for every detection in the trailing
# DAILY_WINDOW_HOURS (detections(period:), newest first, in pages of 100); the
# recent (1h) view is cut out of it client-side. This is only a safety ceiling on
# how many events one poll will pull, so an unusually busy station can't turn a
# poll into dozens of requests. When it is hit, the oldest detections of the
# window are the ones left out, and the coordinator reports it
# (detections_truncated).
DETECTION_SAFETY_LIMIT = 2000
# Bats come from their own classification-filtered feed (one page), so a busy
# night of bats can't crowd the birds out of the bird feed.
BAT_FETCH_LIMIT = 100

# Soft caps on the per-sensor list attributes (same rationale as Haikubox:
# bound state-attribute size). Per-event vs per-species as in haikubox.
LAST_DETECTION_EVENT_LIMIT = 50
NEW_SPECIES_HISTORY_LIMIT = 50

# Species log reconciliation (coordinator._reconcile_species_log). A bird
# BirdWeather no longer lists is dropped from the log once its first-heard
# time is this old: long enough for BirdWeather's species lists to include a
# new species (the REST client's all-time list is cached for the day).
SPECIES_LOG_GRACE_HOURS = 48
# More than this share of the log vanishing at once (and at least the minimum
# count) looks like a deleted history rather than deleted misidentifications,
# so the log is left alone and a warning points at the troubleshooting docs.
SPECIES_LOG_PURGE_SHARE = 0.25
SPECIES_LOG_PURGE_MIN = 5

# Notability tuning (identical model to Haikubox): notability_score =
# w*rarity + (1-w)*recency over a 24h linear-decay window; w is the
# user-facing "% weight toward rarity".
CONF_NOTABLE_RARITY_WEIGHT = "notable_rarity_weight"
DEFAULT_NOTABLE_RARITY_WEIGHT = 70  # percent
NOTABILITY_WINDOW_HOURS = 24

# Rarity baseline: BirdWeather's per-station topSpecies counts over a trailing
# period stand in for Haikubox's yearly-count endpoint. Default 12 months, the
# same span as Haikubox's 365 days: a trailing year covers every season (and
# never resets like a calendar year), while one month ranked few species and
# tied the rest at the rarest score.
RARITY_PERIOD_MONTHS = 12
CONF_RARITY_PERIOD_MONTHS = "rarity_period_months"  # user-tunable (1–24 months)

# Activity / diversity / new-species windows. BirdWeather serves true per-period
# counts natively, so these are computed from the API directly (no local per-day
# store or backfill — unlike Haikubox, whose REST surface forced that).
ACTIVITY_BASELINE_DAYS = 30  # "typical day" = trailing-window total / this
NEW_SPECIES_WINDOW_DAYS = 30  # species first heard within this many days = "new"
CONF_NEW_SPECIES_WINDOW_DAYS = "new_species_window_days"  # user-tunable (7–365)

# Diel activity (time-of-day histogram) window: the trailing days aggregated into
# the per-hour "typical rhythm". A week smooths day-to-day noise while still
# reflecting the current season; refreshed once per calendar day.
DIEL_WINDOW_DAYS = 7

# Automation events — one bus event, type-discriminated, mirroring haikubox.
EVENT_BIRDWEATHER = "birdweather_event"
TRIGGER_NEW_SPECIES = "new_species"
TRIGGER_UNUSUAL_VISITOR = "unusual_visitor"
TRIGGER_WATCHED_SPECIES = "watched_species"  # a user-chosen species was detected
TRIGGER_BAT_ACTIVITY = "bat_activity"  # bats heard again after a quiet spell
# A species' first detection of the station's local day (resets at local midnight).
TRIGGER_FIRST_OF_DAY = "first_of_day"
TRIGGER_TYPES = (
    TRIGGER_NEW_SPECIES,
    TRIGGER_UNUSUAL_VISITOR,
    TRIGGER_WATCHED_SPECIES,
    TRIGGER_FIRST_OF_DAY,
)
# Offered only on stations with bat support turned on.
BAT_TRIGGER_TYPES = (TRIGGER_BAT_ACTIVITY,)

# unusual_visitor: known species reappearing after >= this many days unheard.
CONF_ABSENCE_DAYS = "absence_days"
DEFAULT_ABSENCE_DAYS = 30

# watched_species: fire the watched_species trigger when one of these is heard.
# Two options-flow inputs combine into the watch set: a multi-select picked from
# species the station has already detected, plus a free-text list (one common
# name per line) for species not yet seen here (the aspirational case).
CONF_WATCHED_SPECIES = "watched_species"       # list[str] from the pick-list
CONF_WATCHED_EXTRA = "watched_species_extra"   # newline-separated free text

# --- Confidence (Tier 2) -----------------------------------------------------
# BirdWeather detections carry a 0–1 `confidence`. Two independent, opt-in
# thresholds (percent; 0 = off) gate the pipeline:
#   * FEED  — suppress detections below it from the feed-derived sensors
#     (recent / last / 24h list / notable / new / watched / extended-silence).
#     The native count / diversity / activity aggregates are server-side and
#     reflect the station's OWN minConfidence; the feed filter doesn't touch them.
#   * ALERT — don't fire the new / unusual / watched device triggers below it.
# Independent so a user can keep seeing low-confidence "maybes" while only being
# pinged on confident hits. Both default to 0 → behaviour unchanged until opt-in.
CONF_FEED_MIN_CONFIDENCE = "feed_min_confidence"
CONF_ALERT_MIN_CONFIDENCE = "alert_min_confidence"
DEFAULT_FEED_MIN_CONFIDENCE = 0
DEFAULT_ALERT_MIN_CONFIDENCE = 0

# Live detections: BirdWeather pushes new detections over a WebSocket (see
# realtime.py). Off by default; polling stays on either way and is what keeps
# the data complete, so turning this on only adds the fast updates.
CONF_REALTIME_ENABLED = "realtime_enabled"
DEFAULT_REALTIME_ENABLED = False
# A pushed detection rebuilds from the cached feeds right away (no API call),
# and further pushes are batched for this many seconds to coalesce a burst.
LIVE_REFRESH_COOLDOWN = 3.0
# Detection ids remembered to ignore a push the poll (or an earlier push) has
# already delivered, and the cap on pushed detections held until a poll lists them.
KNOWN_DETECTION_IDS_LIMIT = 2000
LIVE_DETECTION_LIMIT = 200

# Master switch for "play the call" (in-browser detection audio). Opt-in: off by
# default. The feature is beta: BirdWeather soundscapes are silent when a station
# has audio sharing disabled, and — unlike the local Haikubox cache — we stream
# the CDN clip without measuring it, so we can't detect and hide a silent one.
# When off, audio_url is never surfaced, so the cards show no play button.
CONF_AUDIO_ENABLED = "audio_enabled"
DEFAULT_AUDIO_ENABLED = False

# Card confidence badge: a qualitative low / medium / high band DERIVED from the
# numeric confidence. BirdWeather's own `certainty` string is useless for this —
# ~99% of detections read "almost_certain" across the entire 0.36–0.98 range —
# so we band the number ourselves. Cutoffs are tuned to that real distribution
# (mean ~0.65): < LOW → low, < HIGH → medium, ≥ HIGH → high. Deliberately NOT
# the Haikubox app's (arbitrary, possibly-changing) bands, which don't transfer
# to BirdWeather's data; computed in the coordinator so the cards stay dumb.
CONFIDENCE_BAND_LOW = 0.55
CONFIDENCE_BAND_HIGH = 0.80
