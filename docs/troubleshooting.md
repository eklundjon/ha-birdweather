# Troubleshooting

## Setup can't find the station

During setup the integration looks the station up in BirdWeather's API. The error tells you which way it failed:

- ***No station was found with that ID.*** BirdWeather answered but didn't recognize the station. Most likely the ID is wrong. BirdWeather can also mark a station private, which hides it from the public API; a station token may work for one (see [station-token.md](station-token.md)), though we haven't been able to try it.
- ***Could not reach the BirdWeather API. Please try again.*** The request got no answer at all. That's a network problem on the Home Assistant machine, not a problem with the station ID.

For the first error, check the station ID. Open your station on [app.birdweather.com](https://app.birdweather.com). The ID is the number at the end of the URL (`.../stations/<id>`). You can also pick a nearby station from the list in the setup dialog, or type a name to search for it, instead of pasting an ID.

## Setup or re-authentication rejects the station token

With a station token, setup, **Reconfigure** and re-authentication check the token against BirdWeather's REST API first:

- ***BirdWeather didn't accept that station token.*** BirdWeather answered and refused it. Copy it again without extra characters, and make sure it hasn't been regenerated.
- ***This station has no detections yet, so its ID can't be read from the token.*** Enter the station ID too.
- ***That station token belongs to a different station than the ID.*** The ID and the token are for two different stations.
- ***Could not reach the BirdWeather API.*** A network problem, as above.

If a token that worked is later refused (HTTP 401 or 403), Home Assistant asks you to re-authenticate the entry, and its entities are unavailable until you do. An HTTP 404 is treated as a temporary request failure, and the next poll tries again. See [station-token.md](station-token.md).

Removing a saved token is refused while the public API can't see the station (*This station isn't visible on the public API, so its station token can't be removed. The entry would stop working.*). If that check can't reach BirdWeather, reconfigure shows *Could not reach the BirdWeather API. Please try again.* and the token stays.

## Some sensors are `unknown` when the station is read over REST

When the public API can't see the station, the integration reads BirdWeather's REST API with the saved token. That API doesn't report the PUC hardware readings, the time-of-day activity, the station's first detection and per-day history, or a station time zone. So there are no hardware sensors, **Peak activity hour** and the hourly charts are empty, **Detection history start** and the long-term statistics backfill aren't available, and "today" follows Home Assistant's time zone. Species codes, photo credits and reference links are filled from the public species list when that lookup succeeds. A station the public API can see keeps the PUC sensors, the hourly chart and the station time zone, including when a token is stored for later. See [station-token.md](station-token.md#whats-the-same-and-whats-different).

## Entities are unavailable: *BirdWeather's API doesn't return this station*

BirdWeather answered, but not with the station: its public API returns HTTP 404 for the station ID. That happens when the station was removed or the ID is wrong, and it isn't a network problem. Open `app.birdweather.com/stations/<id>` with the entry's station ID to check. The integration keeps trying on each poll, so if the station comes back, the entities recover by themselves.

## A new station has no detections yet

The integration still sets up its sensors, including any PUC hardware readings. Recent detections shows zero, and last detection stays `unknown` until BirdWeather has a public detection for the station. An empty history is fine, including after a Home Assistant restart.

## Sensors show `0` or `unknown` right after install

Each poll fetches the last 24 hours of detections plus BirdWeather's own totals for each period, so most sensors fill in on the first poll if the station has been active. What to expect:

- `recent_detections_1_h` fills in on the first poll that finds detections in the last hour. It's empty between active hours.
- `last_detection`, `notable_species` and `new_species` fill in on the first poll that finds detections in the last 24 hours. After that, `last_detection` keeps its value (from its saved list of recent detections, through restarts and outages) and so does `new_species` (from the saved record of first-heard species). `notable_species` only covers the last 24 hours, so it goes to `unknown` after 24 hours with nothing heard.
- `total_detections_24_h`, `top_species_24_h`, `species_diversity_24_h`, `activity_vs_typical`, `new_species_30_d` and `lifetime_species` come from BirdWeather's own counts and fill in on the first successful poll. `activity_vs_typical` stays `unknown` until there's a 30-day baseline.
- `notable_species`, `rarest_species_7_d` and `top_species_baseline` are scored against the rarity baseline (BirdWeather's top species over the baseline window), which is fetched once a day. They're available from the first poll.
- `peak_activity_hour` comes from the station's time-of-day activity over the last 7 days, fetched once a day.
- The PUC hardware sensors are created only for the groups of readings your station reports, so a station that isn't a PUC gets none. A group that's missing at first (the sensor fetch failed, or the station starts reporting it later) appears on the first poll that reports it, without a restart.

## Daily values reset at an odd time of day

"Today" follows the station's own time zone as BirdWeather reports it (falling back to Home Assistant's time zone, then UTC), so the daily refresh and the 7-day rarity list roll over at the station's midnight. If they don't, check `station_timezone` in the integration's diagnostics: `null` means BirdWeather reported no usable zone and Home Assistant's own time zone (**Settings → System → General**) is in use. The rolling 24-hour and 1-hour windows never depend on the time zone.

## `last_detection` is fine but `notable_species` is `unknown`

These behave differently on purpose:

- **`last_detection`** reads a saved list of the most recent detections (`.storage/birdweather.<station_id>.recent_events`), loaded again on startup, so it survives restarts and outages. It's only `unknown` before the station's very first detection.
- **`notable_species`** isn't saved, on purpose. It's the most notable bird of the last 24 hours, so it goes to `unknown` (with the bird-off icon) when nothing has been heard for 24 hours. During an outage, that's the sign to expect. Check the BirdWeather app to see whether the station is still hearing birds.

## New detections only show up every ten minutes

**Live detections** is off by default, so new detections appear on the regular poll interval unless you turn it on. If you turned it on and detections still only show up at the poll interval, check, in order:

1. **Is it on?** Open the integration's **Configure** dialog and make sure **Live detections** is ticked. Download the diagnostics and look at `realtime_enabled` and `realtime_connected` under `coordinator`.
2. **Is it connected?** If `realtime_connected` is `false` while `realtime_enabled` is `true`, look in **Settings → System → Logs** for "BirdWeather live detections unavailable". The message gives the reason (a refused connection, a rejected subscription, a timeout) and when the next attempt is. The integration retries on its own, waiting longer each time, up to five minutes.
3. **Can Home Assistant reach it?** The feed is a WebSocket to `cable.birdweather.com` on port 443. A proxy, firewall or DNS filter that blocks WebSockets, or that blocks that host while allowing `app.birdweather.com`, stops the feed but not the polling.

While the feed is down nothing is lost: polling continues, and one catch-up poll runs as soon as the feed reconnects.

## The "play the call" button does nothing

Audio is off by default. Turn it on under **Configure → Audio**. Even then, if your station has audio sharing turned off, its soundscapes are silent: the button appears but plays nothing, since the integration plays BirdWeather's clip as it is and can't tell that it's silent. FLAC also may not play in some browsers.

## Bird counts dropped after upgrading

On a bat-edition PUC, earlier versions counted bats as birds. Bird counts now leave bats out, so the 24-hour totals, top species, lifetime species, the activity curve and the long-term statistics can drop when you upgrade, and the statistics graph shows a one-time step. Turn on **Bat support** with **Reconfigure** to see the bats on their own sensors. See [bats.md](bats.md).

## New species misses a species after the station's history was deleted

When a station owner has BirdWeather delete detections (for example everything before a date, after moving the station), BirdWeather's figures start over from what's left, but the integration's log of species heard keeps the ones it already recorded. A species the station hasn't heard since then won't fire **New species** when it returns, and the `lifetime_species_count` in `new_species` events stays higher than the **Lifetime species** sensor.

Deleted misidentifications take care of themselves: a species BirdWeather no longer lists leaves the log on the next poll, as long as it was first heard more than two days ago. A deletion that takes out more than a quarter of the log is left alone, since it's more likely a deleted history, and the log shows a warning: "... species in ...'s log are no longer in BirdWeather's history".

If the entry was set up after the deletion, nothing needs doing. Otherwise, to start the log over, remove the integration entry and add the station again: removing it deletes the saved log, and the new entry rebuilds it from what BirdWeather has now. The station gets a new device, so automations made from the blueprints need the device picked again, and the options (and a station token, if you use one) need entering again.

**Detection history start** can keep showing the old first detection after a deletion, since BirdWeather doesn't always update the station's first-detection date.

## The cards don't appear in the dashboard editor

The integration adds `birdweather-bird-card` and `birdweather-bird-list-card` itself when it starts, so you don't need to add them as dashboard resources. If the card picker doesn't list them:

1. Restart Home Assistant once. The cards are added while the integration sets up.
2. Force-refresh the dashboard (**Shift+Cmd+R** or **Ctrl+F5**). Browsers hold on to the card code.
3. Look in **Settings → System → Logs** for `birdweather` setup errors. If setup failed, the cards were never added.

## Cards show "Custom element doesn't exist" after a restart

Home Assistant starts serving the dashboard before integrations like this one have finished loading, and an open dashboard reloads itself when Home Assistant restarts after an update. A dashboard that reloads in that gap gets a page without the cards.

The integration adds both cards to your dashboard resources (**Settings → Dashboards → ⋮ → Resources**, as `/birdweather/birdweather-bird-card.js` and `/birdweather/birdweather-bird-list-card.js`), so a browser that has shown the cards before loads them from its cache and they appear on their own once the page has loaded. That's what keeps a kiosk or wall tablet working across a Home Assistant update. You don't need to edit those entries. Setup updates them on every upgrade and adds them back on the next restart if they're deleted, and removing the integration takes them out.

A refresh is still needed after a restart in these cases:

- **A browser that has never shown the cards**, or whose cache was cleared.
- **The first restart after upgrading this integration.** The page loads the previous version's cards from the cache, and a refresh gets the new ones.
- **Dashboard resources kept in YAML**, i.e. `resource_mode: yaml` under `lovelace:` in `configuration.yaml` (`mode: yaml` before Home Assistant 2026.12). An integration can't change those resources, so the cards only arrive with `index.html`. For a kiosk on such a setup, have the kiosk app reload the page periodically.

Versions 0.6.0 and 0.7.0 used a loader they copied to `config/www/birdweather-card-loader.js` and added to your dashboard resources. An integration shouldn't write into `config/www` (the copy outlives an uninstall, and everything there is served without authentication), so newer versions delete that file and its resource on startup. If your resources are kept in YAML and you listed `/local/birdweather-card-loader.js` under `resources`, remove that entry.

If the error is still there after a refresh, see [The cards don't appear in the dashboard editor](#the-cards-dont-appear-in-the-dashboard-editor).

## A card looks out of date right after updating the integration

Your browser caches the card code and only fetches it again when the integration's version changes, and a dashboard tab that's already open keeps running the old code until it reloads. Force-refresh the dashboard once after upgrading.

## A bird photo looks oddly cropped, or shows a placeholder

Photos come from BirdWeather, which serves one square crop for each species, and a few are cropped tightly at the source. The cards always show the whole image (the soft blurred edges are just fill), so a clipped bird means BirdWeather's own image is cropped that way. A bird placeholder means BirdWeather has no image for that species yet, or it didn't load. It shows up once a photo is available and the next poll saves its address.

## Sensor entity IDs don't match the docs

The IDs in these docs are for a station named "Backyard". If your station has a different name, its sensors start with `sensor.<your_device_name>_` instead.

The rest of the ID comes from the entity's name, e.g. "Top species (24 h)" becomes `top_species_24_h`, and the docs show the IDs a new install gets. Home Assistant sets the ID once, when the entity is first created, and never changes it, so an install that's older than a sensor rename keeps the old ID. To find the real ID, open the entity from the device page and check its settings. You can rename it there to match the docs, but anything that already uses the old ID (dashboards, automations) has to be updated by hand.

## Filing a bug report

Open the BirdWeather device page and choose **⋮ → Download diagnostics**. The download is a snapshot of the integration's state, including the latest poll's data and a short coordinator summary. The station ID and name are removed, so it's safe to attach.

**Debug logs.** The quickest way to get them is **Settings → Devices & services → BirdWeather → ⋮ → Enable debug logging**. Reproduce the problem, then choose **Disable debug logging**, and Home Assistant downloads the log.

To keep debug logging on across restarts (e.g. for a problem during startup), add this to `configuration.yaml` and restart:

```yaml
logger:
  logs:
    custom_components.birdweather: debug
```

Remove it again afterwards, since debug logging is chatty.

Then [open an issue](https://github.com/eklundjon/ha-birdweather/issues/new/choose) and attach both. The bug report form asks for your Home Assistant and integration versions too.
