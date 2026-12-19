from __future__ import annotations

from typing import Any

import aiohttp
import voluptuous as vol
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.core import callback
from homeassistant.data_entry_flow import section
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    BooleanSelector,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
)

from .client import BirdWeatherClient, BirdWeatherError
from .const import (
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
    CONF_WATCHED_EXTRA,
    CONF_WATCHED_SPECIES,
    DEFAULT_ABSENCE_DAYS,
    DEFAULT_ALERT_MIN_CONFIDENCE,
    DEFAULT_AUDIO_ENABLED,
    DEFAULT_BAT_SUPPORT,
    DEFAULT_FEED_MIN_CONFIDENCE,
    DEFAULT_NOTABLE_RARITY_WEIGHT,
    DEFAULT_RADIUS_KM,
    DEFAULT_REALTIME_ENABLED,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    NEW_SPECIES_WINDOW_DAYS,
    RARITY_PERIOD_MONTHS,
    RECENT_WINDOW_HOURS,
)

SECTION_ADVANCED = "advanced"

# Every numeric option is a whole number, but NumberSelector always returns a
# float (3 comes back as 3.0). Stored as floats, they'd reach GraphQL Int fields
# (rarity_period_months is a topSpecies period count), which reject 3.0.
_INT_OPTIONS = (
    CONF_NOTABLE_RARITY_WEIGHT,
    CONF_ABSENCE_DAYS,
    CONF_FEED_MIN_CONFIDENCE,
    CONF_ALERT_MIN_CONFIDENCE,
    CONF_RECENT_WINDOW_HOURS,
    CONF_SCAN_INTERVAL,
    CONF_RARITY_PERIOD_MONTHS,
    CONF_NEW_SPECIES_WINDOW_DAYS,
)


def _station_label(s: dict[str, Any]) -> str:
    region = s.get("state") or s.get("country") or ""
    dist = s.get("distance_km")
    parts = [s.get("name") or f"Station {s['id']}"]
    if region:
        parts.append(region)
    if dist is not None:
        parts.append(f"{dist:.0f} km")
    return " · ".join(parts)


class BirdWeatherConfigFlow(ConfigFlow, domain=DOMAIN):
    """Onboarding: discover a nearby public BirdWeather station (or search)."""

    VERSION = 1

    def __init__(self) -> None:
        self._search: str = ""
        self._station: dict[str, Any] = {}

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return BirdWeatherOptionsFlow()

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        client = BirdWeatherClient(async_get_clientsession(self.hass))

        if user_input is not None:
            station_id = (user_input.get(CONF_STATION_ID) or "").strip()
            search = (user_input.get("search") or "").strip()

            if station_id:
                # A station was chosen (dropdown) or pasted (custom value).
                try:
                    station = await client.get_station(station_id)
                except (aiohttp.ClientError, BirdWeatherError):
                    station = None
                    errors["base"] = "cannot_connect"
                if not errors and station is None:
                    errors["base"] = "invalid_station"
                if not errors:
                    await self.async_set_unique_id(station_id)
                    self._abort_if_unique_id_configured()
                    self._station = station
                    return await self.async_step_bats()
            elif search:
                # Re-run discovery as a name search and re-render the form.
                self._search = search
            else:
                errors["base"] = "no_selection"

        # Build the station list: free-text search if given, else nearby.
        stations: list[dict[str, Any]] = []
        try:
            if self._search:
                stations = await client.search_stations(query=self._search, first=25)
            else:
                lat = self.hass.config.latitude
                lon = self.hass.config.longitude
                if lat is not None and lon is not None:
                    stations = await client.nearby_stations(
                        lat, lon, radius_km=DEFAULT_RADIUS_KM, first=25
                    )
        except (aiohttp.ClientError, BirdWeatherError):
            if not errors:
                errors["base"] = "cannot_connect"

        options = [
            SelectOptionDict(value=str(s["id"]), label=_station_label(s))
            for s in stations
        ]

        schema = vol.Schema(
            {
                vol.Optional("search", default=self._search): TextSelector(),
                vol.Optional(CONF_STATION_ID): SelectSelector(
                    SelectSelectorConfig(
                        options=options,
                        mode=SelectSelectorMode.DROPDOWN,
                        custom_value=True,
                        sort=False,
                    )
                ),
            }
        )

        return self.async_show_form(
            step_id="user",
            data_schema=schema,
            errors=errors,
            description_placeholders={"count": str(len(options))},
        )


    async def async_step_bats(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Second setup step: bat support, pre-ticked for a bat-edition PUC.

        It lives in the entry's data rather than the options because it decides
        which entities exist; reconfigure changes it later."""
        station = self._station
        if user_input is not None:
            return self.async_create_entry(
                title=station["name"],
                data={
                    CONF_STATION_ID: str(station["id"]),
                    CONF_STATION_NAME: station["name"],
                    CONF_BAT_SUPPORT: user_input.get(CONF_BAT_SUPPORT, DEFAULT_BAT_SUPPORT),
                },
            )
        return self.async_show_form(
            step_id="bats",
            data_schema=_bat_schema(station.get("edition") == "bat"),
            description_placeholders={"station": station["name"]},
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Change bat support (the station itself stays fixed)."""
        entry = self._get_reconfigure_entry()
        if user_input is not None:
            # Update only: the entry's update listener does the reload, and
            # reloading here too is deprecated from 2026.6 and an error in
            # 2026.12. This is async_update_and_abort, which ConfigFlow lacks on
            # our 2025.4 minimum.
            self.hass.config_entries.async_update_entry(
                entry,
                data={
                    **entry.data,
                    CONF_BAT_SUPPORT: user_input.get(CONF_BAT_SUPPORT, DEFAULT_BAT_SUPPORT),
                },
            )
            return self.async_abort(reason="reconfigure_successful")
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=_bat_schema(entry.data.get(CONF_BAT_SUPPORT, DEFAULT_BAT_SUPPORT)),
            description_placeholders={"station": entry.title},
        )


def _bat_schema(default: bool) -> vol.Schema:
    return vol.Schema(
        {vol.Optional(CONF_BAT_SUPPORT, default=default): BooleanSelector()}
    )


class BirdWeatherOptionsFlow(OptionsFlow):
    """Per-entry options: notability blend, unusual-visitor threshold,
    feed/alert confidence gates, and the watch list."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            # The Advanced knobs arrive nested under the section key; flatten them
            # back to top-level so the coordinator reads plain options.
            data = {k: v for k, v in user_input.items() if k != SECTION_ADVANCED}
            data.update(user_input.get(SECTION_ADVANCED, {}))
            for key in _INT_OPTIONS:
                if key in data:
                    data[key] = int(data[key])
            return self.async_create_entry(title="", data=data)

        opts = self.config_entry.options

        # Watch-list picker: union of species the station has detected with any
        # already-saved selections (so a saved name that's since dropped off the
        # seen list isn't silently lost from the dropdown).
        coordinator = getattr(self.config_entry, "runtime_data", None)
        known = coordinator.known_species if coordinator else []
        saved = opts.get(CONF_WATCHED_SPECIES) or []
        watch_options = [
            SelectOptionDict(value=n, label=n)
            for n in sorted(set(known) | set(saved))
        ]

        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_NOTABLE_RARITY_WEIGHT,
                        default=opts.get(
                            CONF_NOTABLE_RARITY_WEIGHT, DEFAULT_NOTABLE_RARITY_WEIGHT
                        ),
                    ): NumberSelector(
                        NumberSelectorConfig(
                            min=0, max=100, step=5,
                            mode=NumberSelectorMode.SLIDER,
                            unit_of_measurement="%",
                        )
                    ),
                    vol.Required(
                        CONF_ABSENCE_DAYS,
                        default=opts.get(CONF_ABSENCE_DAYS, DEFAULT_ABSENCE_DAYS),
                    ): NumberSelector(
                        NumberSelectorConfig(
                            min=1, max=365, step=1,
                            mode=NumberSelectorMode.BOX,
                            unit_of_measurement="days",
                        )
                    ),
                    vol.Required(
                        CONF_FEED_MIN_CONFIDENCE,
                        default=opts.get(
                            CONF_FEED_MIN_CONFIDENCE, DEFAULT_FEED_MIN_CONFIDENCE
                        ),
                    ): NumberSelector(
                        NumberSelectorConfig(
                            min=0, max=100, step=5,
                            mode=NumberSelectorMode.SLIDER,
                            unit_of_measurement="%",
                        )
                    ),
                    vol.Required(
                        CONF_ALERT_MIN_CONFIDENCE,
                        default=opts.get(
                            CONF_ALERT_MIN_CONFIDENCE, DEFAULT_ALERT_MIN_CONFIDENCE
                        ),
                    ): NumberSelector(
                        NumberSelectorConfig(
                            min=0, max=100, step=5,
                            mode=NumberSelectorMode.SLIDER,
                            unit_of_measurement="%",
                        )
                    ),
                    vol.Required(
                        CONF_REALTIME_ENABLED,
                        default=opts.get(
                            CONF_REALTIME_ENABLED, DEFAULT_REALTIME_ENABLED
                        ),
                    ): BooleanSelector(),
                    vol.Required(
                        CONF_AUDIO_ENABLED,
                        default=opts.get(CONF_AUDIO_ENABLED, DEFAULT_AUDIO_ENABLED),
                    ): BooleanSelector(),
                    vol.Optional(
                        CONF_WATCHED_SPECIES, default=saved
                    ): SelectSelector(
                        SelectSelectorConfig(
                            options=watch_options,
                            multiple=True,
                            custom_value=False,
                            mode=SelectSelectorMode.DROPDOWN,
                        )
                    ),
                    vol.Optional(
                        CONF_WATCHED_EXTRA,
                        default=opts.get(CONF_WATCHED_EXTRA, ""),
                    ): TextSelector(TextSelectorConfig(multiline=True)),
                    vol.Required(SECTION_ADVANCED): section(
                        vol.Schema(
                            {
                                vol.Required(
                                    CONF_RECENT_WINDOW_HOURS,
                                    default=opts.get(
                                        CONF_RECENT_WINDOW_HOURS, RECENT_WINDOW_HOURS
                                    ),
                                ): NumberSelector(
                                    NumberSelectorConfig(
                                        min=1, max=24, step=1,
                                        mode=NumberSelectorMode.BOX,
                                        unit_of_measurement="hours",
                                    )
                                ),
                                vol.Required(
                                    CONF_SCAN_INTERVAL,
                                    default=opts.get(
                                        CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL // 60
                                    ),
                                ): NumberSelector(
                                    NumberSelectorConfig(
                                        min=5, max=60, step=1,
                                        mode=NumberSelectorMode.BOX,
                                        unit_of_measurement="min",
                                    )
                                ),
                                vol.Required(
                                    CONF_RARITY_PERIOD_MONTHS,
                                    default=opts.get(
                                        CONF_RARITY_PERIOD_MONTHS, RARITY_PERIOD_MONTHS
                                    ),
                                ): NumberSelector(
                                    NumberSelectorConfig(
                                        min=1, max=24, step=1,
                                        mode=NumberSelectorMode.BOX,
                                        unit_of_measurement="months",
                                    )
                                ),
                                vol.Required(
                                    CONF_NEW_SPECIES_WINDOW_DAYS,
                                    default=opts.get(
                                        CONF_NEW_SPECIES_WINDOW_DAYS,
                                        NEW_SPECIES_WINDOW_DAYS,
                                    ),
                                ): NumberSelector(
                                    NumberSelectorConfig(
                                        min=7, max=365, step=1,
                                        mode=NumberSelectorMode.BOX,
                                        unit_of_measurement="days",
                                    )
                                ),
                            }
                        ),
                        {"collapsed": True},
                    ),
                }
            ),
        )
