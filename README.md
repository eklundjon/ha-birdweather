# BirdWeather for Home Assistant

<!-- ha-marketplace:exclude-start -->
[![HACS Default](https://img.shields.io/badge/HACS-Default-41BDF5.svg)](https://www.home-assistant.io/integrations/marketplace/)
[![HA Version](https://img.shields.io/badge/Home%20Assistant-2025.4+-blue.svg?logo=homeassistant)](https://www.home-assistant.io)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)
<!-- ha-marketplace:exclude-end -->

This is a Home Assistant integration for [BirdWeather](https://www.birdweather.com/) stations: PUCs, BirdNET-Pis, and any other registered station. It shows what the station has been hearing, keeps daily and rolling species counts, tracks activity and diversity, points out unusual visitors, and comes with two dashboard cards that show bird photos.

**Before you start:**

- **No account or API token needed.** The integration reads BirdWeather's public API without logging in. A station token is optional, a fallback for a station the public API doesn't return ([docs/station-token.md](https://github.com/eklundjon/ha-birdweather/blob/main/docs/station-token.md)).
- **You'll need the station's ID**, or you can pick a nearby station from a list during setup. The ID is the number at the end of the station's URL on [app.birdweather.com](https://app.birdweather.com) (`.../stations/<id>`).
- **Home Assistant 2025.4 or later.**
- On a bat-edition PUC, leave **Bat support** ticked during setup.

## Features

- **Live detections (optional).** Turn on **Live detections** in the options to receive new detections within moments of BirdWeather hearing them over BirdWeather's real-time feed, without extra API polls. Regular polling stays on as the fallback that keeps everything complete.
- **Recent detections.** Species heard in the last hour.
- **Last detection.** The most recent bird the station heard. It never goes back to unknown between detections.
- **24-hour counts.** True total detections and top species over the last 24 hours.
- **Species diversity.** A diversity score for the last 24 hours (the Shannon index), with species richness and evenness as attributes.
- **Activity vs. typical.** How busy the station is right now compared with its own 30-day average. 1.0 is a normal day.
- **Notable species.** The most unusual recent visitor, scored on how rare it is against the station's own history and how recently it was heard. You can adjust the balance between the two.
- **New species.** Species heard for the first time at the station, plus a count of how many were new in the last 30 days.
- **Top, rarest and lifetime species.** The station's most common species, its rarest species of the last 7 days, and the number of species it has ever recorded.
- **Detection history start.** A diagnostic timestamp of the station's earliest recorded detection.
- **Extended silence.** A diagnostic problem sensor that turns on when the station goes a full day without reporting.
- **Dashboard cards.** A single-bird photo card and a ranked list card, with optional links on each row to eBird, All About Birds, the Macaulay Library and BirdWeather.
- **Species details.** Expand a species in the list card for a Wikipedia description (fetched when you open it; tap it for the full article), its alpha banding code, and the same reference links.
- **Play the call** (beta). A play button on the bird card and in the list card's details plays the detection's recording (its soundscape) in your browser. It's off by default; turn it on in the integration's options. If the station has audio sharing turned off, its soundscapes are silent, so the button plays nothing. The integration streams BirdWeather's clip directly and can't tell that a clip is silent.
- **Daily activity rhythm.** A **Peak activity hour** sensor (the station's dawn-chorus peak) with a 24-hour `hourly_activity` curve for chart cards, plus a small hourly chart (▁▂▅█) for each species in the list card's details, showing when that bird is most active.
- **Long-term history.** The integration loads the station's real daily history into Home Assistant's Statistics, detections per day and species per day all the way back to its first day, so the built-in Statistics graph card can chart months of trends. No Grafana required.
- **Automations.** Device triggers for new species, unusual visitors, species you're watching for and the first detection of each species each day, plus blueprints for photo notifications and for playing a call on a speaker.
- **Watched species.** Pick (or type) species you want to hear about. A device trigger fires when one is heard, and a **Watched species** sensor lists the ones your station has recorded, which you can put in the list card for a "birds of interest" view.
- **Confidence controls.** Two optional thresholds: one hides low-confidence "maybe" detections from the feed, and one only fires alerts for confident detections. They're independent, so you can still see the maybes but only get notified about sure things. The cards show a low, medium or high confidence label.
- **Bats.** On a bat-edition PUC, turn on bat support for bat sensors (the last bat, and bats in the last 24 hours), a bat list card that shows each bat's reported behavior, and a "bat activity" trigger. Bird counts never include bats ([details](https://github.com/eklundjon/ha-birdweather/blob/main/docs/bats.md)).
- **PUC hardware sensors.** On a BirdWeather PUC, onboard environment readings (temperature, humidity, air pressure, sound level, air quality and light) and device-health diagnostics (battery voltage, power source, Wi-Fi signal and free SD card space, disabled by default). They're created automatically, and only for the hardware your station reports, so a BirdNET-Pi gets none.

## Quick start

<!-- ha-marketplace:exclude-start -->

### Install

It's in the default catalog of the Marketplace (and of HACS before it), so you can find it by name. The badge opens it directly:

[![Open this repository in your Home Assistant instance.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=eklundjon&repository=ha-birdweather&category=integration)

**Marketplace (Home Assistant 2026.11 and later)**

Go to Settings → **Marketplace**, search for **BirdWeather**, open it and install it. If Home Assistant needs a restart before the integration can load, a repair notice says so.

**HACS (Home Assistant before 2026.11)**

Search HACS for **BirdWeather**, open it, click **Download**, and restart Home Assistant. When you update Home Assistant to 2026.11 or later, it moves to the Marketplace along with everything else HACS installed, and keeps getting updates.

**Manual**

1. Copy the `custom_components/birdweather` folder into your Home Assistant `config/custom_components/` folder.
2. Restart Home Assistant.

<!-- ha-marketplace:exclude-end -->

### Add the integration

1. Go to **Settings → Devices & Services → Add Integration**.
2. Search for **BirdWeather**.
3. Pick a nearby station from the list, type a name to search for one, or paste a station ID. The **Station token** field is optional (see [docs/station-token.md](https://github.com/eklundjon/ha-birdweather/blob/main/docs/station-token.md)).
4. Choose whether to turn on **Bat support**. It's already ticked for a bat-edition PUC (see [docs/bats.md](https://github.com/eklundjon/ha-birdweather/blob/main/docs/bats.md)). You can change it later with **Reconfigure**.

To find your station ID, open your station on [app.birdweather.com](https://app.birdweather.com). The ID is the number at the end of the URL (`.../stations/<id>`).

The integration creates a device named after the station, with the sensors above and an "extended silence" binary sensor.

### Add a card

The cards install themselves, including their dashboard resources, so there's nothing to add by hand. The simplest card is:

```yaml
type: custom:birdweather-bird-card
entity: sensor.<station>_last_detection
```

A ranked list, here the top species of the last 24 hours:

```yaml
type: custom:birdweather-bird-list-card
entity: sensor.<station>_top_species_24_h
```

### Long-term history

To chart the station's history, add a **Statistics graph** card. The statistic IDs are `birdweather:station_<id>_daily_detections` (detections per day, which can also be totaled by week or month) and `birdweather:station_<id>_daily_species` (species per day).

```yaml
type: statistics-graph
title: Detections per day
chart_type: bar
period: day
stat_types: [sum]
entities:
  - birdweather:station_<id>_daily_detections
```

### Automations

The automation editor offers device triggers (**When → Device**) for new species, unusual visitors, watched species and the first detection of the day, and there are five blueprints for photo notifications and for playing a call on a speaker, each with a one-click import badge. See [docs/automations.md](https://github.com/eklundjon/ha-birdweather/blob/main/docs/automations.md).

## Options

After setup, open the integration's **Configure** dialog for live detections, the notability balance, the unusual-visitor threshold, the two confidence filters, audio, watched species, and (under **Advanced**) the time windows and poll interval. Every option, with its default and range, is in [docs/advanced.md](https://github.com/eklundjon/ha-birdweather/blob/main/docs/advanced.md).

## Tested with

These stations have been polled continuously on the author's Home Assistant (checked December 2026). Type and edition are what BirdWeather reports for each station, and the device page shows them as its model (e.g. "PUC (bat edition)").

| Station | Type, edition | Whose | What's verified |
|---|---|---|---|
| BirdWeather PUC | `puc`, `standard` | a public station | everything but bats, including the hardware sensors |
| BirdWeather PUC, bat edition | `puc`, `bat` | the author's | everything, including bats and their behaviors |

BirdNET-Pis, the mobile app and audio streams registered on BirdWeather should work too, since they answer the same public API, but they haven't been tested. Expect no hardware sensors on them (those come from the PUC's onboard sensors), and no bats unless the station reports any. If yours doesn't work, please [open an issue](https://github.com/eklundjon/ha-birdweather/issues) with its diagnostics attached.

## Documentation

| Topic | Doc |
|---|---|
| Every sensor, the `detections` attribute, how rarity is scored, what's saved between restarts | [docs/sensors.md](https://github.com/eklundjon/ha-birdweather/blob/main/docs/sensors.md) |
| The two cards, YAML examples, tap actions, a sample dashboard | [docs/cards.md](https://github.com/eklundjon/ha-birdweather/blob/main/docs/cards.md) |
| Device triggers, the `birdweather_event` event, notification blueprints | [docs/automations.md](https://github.com/eklundjon/ha-birdweather/blob/main/docs/automations.md) |
| Bat support: what it adds, and how bats are kept out of bird counts | [docs/bats.md](https://github.com/eklundjon/ha-birdweather/blob/main/docs/bats.md) |
| Every option and its default, polling on your own schedule, changing the station or bat support | [docs/advanced.md](https://github.com/eklundjon/ha-birdweather/blob/main/docs/advanced.md) |
| Setup errors, the first poll after install, sensors that go offline, cards not updating, diagnostics | [docs/troubleshooting.md](https://github.com/eklundjon/ha-birdweather/blob/main/docs/troubleshooting.md) |
| Station tokens: adding one, when it's used, replacing or removing it, and what differs when the public API can't see the station | [docs/station-token.md](https://github.com/eklundjon/ha-birdweather/blob/main/docs/station-token.md) |
| Which BirdWeather queries the integration makes, the live WebSocket feed, how often, and what happens when they fail | [docs/api.md](https://github.com/eklundjon/ha-birdweather/blob/main/docs/api.md) |
| How the code is organized | [docs/architecture.md](https://github.com/eklundjon/ha-birdweather/blob/main/docs/architecture.md) |
| Development setup, tests, CI, the refactor smoke test | [docs/contributing.md](https://github.com/eklundjon/ha-birdweather/blob/main/docs/contributing.md) |

## Troubleshooting

See [docs/troubleshooting.md](https://github.com/eklundjon/ha-birdweather/blob/main/docs/troubleshooting.md) for setup errors, sensors that are empty or `unknown`, cards that don't load or look out of date, oddly cropped photos, and how to download diagnostics for a bug report.

## Known limitations

- **Polling interval vs. live updates.** By default the integration polls every 10 minutes (5 to 60 in the options), so a detection can take that long to show up. Turn on **Live detections** in the options to receive pushed detections over BirdWeather's WebSocket feed within moments (rebuilding from cached feeds without extra API calls); if the feed is unreachable, polling continues as normal. See [docs/api.md](https://github.com/eklundjon/ha-birdweather/blob/main/docs/api.md#live-detections-websocket).
- **A station token is only a fallback.** The integration reads BirdWeather's public API. A token can be stored for any station, but while the public API can see the station, polling stays on that API. If a later reload finds the station missing from it, the saved token is used to read it over the REST API. That path has no PUC hardware sensors, hourly activity, detection-history start, or long-term statistics backfill, and day boundaries use Home Assistant's time zone. See [docs/station-token.md](https://github.com/eklundjon/ha-birdweather/blob/main/docs/station-token.md).
- **Very busy stations.** The first poll fetches every detection of the last 24 hours, page by page, up to a safety limit of 2,000, and later polls only fetch what is newer. A station busier than that leaves out the oldest detections of the window from the 24-hour species lists and new-species tracking, and the `detections_truncated` value in the diagnostics says when it happened. The 24-hour total comes from BirdWeather's own count, so it isn't affected.
- **Day boundaries.** "Today" follows the station's own time zone, as BirdWeather reports it (falling back to Home Assistant's time zone, then UTC). The 24-hour and 1-hour windows are rolling and don't depend on it. A station read over the REST API has no reported zone, so Home Assistant's zone applies. See [docs/api.md](https://github.com/eklundjon/ha-birdweather/blob/main/docs/api.md#day-boundaries-and-time-zones).
- **Silent calls.** If the station has audio sharing turned off, its recordings are silent, and the play button plays nothing.
- **Tight photo crops.** BirdWeather's square crops can cut off part of the bird. See [docs/troubleshooting.md](https://github.com/eklundjon/ha-birdweather/blob/main/docs/troubleshooting.md).

## Removing the integration

1. Go to **Settings → Devices & services → BirdWeather** and delete each station's entry (**⋮ → Delete**).
2. Remove the integration's files: open BirdWeather in the Marketplace (or HACS), remove it, and restart Home Assistant.

Deleting a station removes its device and sensors, its saved state (`config/.storage/birdweather.<id>.*`) and its long-term statistics (`birdweather:station_<id>_daily_detections` and `_daily_species`). Adding the station again imports its whole history again. Deleting the last station also removes the cards' dashboard resources. The integration keeps nothing else on disk.

What stays:

- Dashboard cards that use `custom:birdweather-bird-card` or `custom:birdweather-bird-list-card` show an error until you take them off the dashboard.
- Blueprints you imported, and automations made from them.

## Attribution & data licensing

**BirdWeather data and photos.** Detections, species counts and bird photos (served from BirdWeather's media CDN) come from the BirdWeather public API, which is powered by [BirdNET](https://birdnet.cornell.edu/). If you use the data for research, please cite BirdNET:

> Kahl, S., Wood, C. M., Eibl, M., & Klinck, H. (2021). BirdNET: A deep learning
> solution for avian diversity monitoring. *Ecological Informatics*, 61, 101236.

The bird photos are served by BirdWeather and may be licensed individually by the people who took them. Check BirdWeather's terms before redistributing them or using them commercially.

## License

The code is released under the MIT License (see [LICENSE](https://github.com/eklundjon/ha-birdweather/blob/main/LICENSE)). The bird data and photos it displays (from BirdWeather, BirdNET and photo contributors) are covered by their own terms, not by the MIT license.
