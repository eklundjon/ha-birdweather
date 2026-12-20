# Station tokens

The integration reads BirdWeather's public API. BirdWeather also has a *private station* state: its app shows a **Private Station** badge when a station's data is refused. We haven't found a setting that turns it on (the station configuration has none, its `locationPrivacy` setting covers only how precisely the location is shown, and our own stations can't be made private), so it appears to be set on BirdWeather's side, and we haven't seen a private station yet. A **station token** is an optional fallback for a station the public API doesn't return, private or otherwise, and it can be stored for any station. On setup and on every reload, if a token is stored, the integration asks the public API whether it can see the station. A station it can see keeps using the public API, including live detections and the PUC sensors. A station it can't see is read through BirdWeather's authenticated REST API with the saved token. If the public API can't be reached at all, the entry reads through the token for now and asks again on each poll, switching to the public API once it sees the station. An entry without a token behaves exactly as before.

For a station the public API returns, which is every station we've seen, a stored token is never used.

## What you need

- The station's **authentication token**. It's the secret a station uses to report to BirdWeather (BirdNET-Pi calls it the *BirdWeather ID*). Treat it like a password.
- The station's numeric **station ID**, only if the station hasn't recorded a detection yet. Otherwise the integration reads the ID off the station's newest detection, since a token doesn't say which station it belongs to. The ID is the number at the end of the station's URL on [app.birdweather.com](https://app.birdweather.com) (`.../stations/<id>`).

## Adding a station with a token

1. Go to **Settings → Devices & Services → Add Integration → BirdWeather**.
2. Fill in **Station token (optional)**. You can leave the station list alone. If the station has no detections yet, paste its station ID as well.
3. Choose whether to turn on **Bat support**. It's pre-ticked when the station has recorded bats in the last 30 days.

The integration checks the token against BirdWeather first, and the dialog shows one of these errors if it can't continue:

| Error | Meaning |
|---|---|
| *BirdWeather didn't accept that station token.* | BirdWeather answered, but the token isn't valid. Check for a stray character, or a token that was regenerated. The dialog also shows this, without asking BirdWeather, for a token that can't be one: blank, `.`, `..`, or containing spaces. |
| *A station ID is a number, such as 12345. Enter the number only, not a link.* | The **Station** field holds something other than digits, e.g. a pasted station URL. |
| *Could not reach the BirdWeather API. Please try again.* | No answer from BirdWeather. This is a network problem, not a bad token. |
| *This station has no detections yet, so its ID can't be read from the token. Enter the station ID as well.* | Paste the station ID into the **Station** field. |
| *That station token belongs to a different station than the ID.* | The station ID you chose or pasted doesn't match the token's station. |

A station the public API returns keeps its own name. One it doesn't return can't be looked up, so it's titled `Station <id>`. You can rename the device in Home Assistant.

A station that's already configured can't be added a second time. To give an existing entry a token, use **Reconfigure** (below).

## Adding, replacing or removing a token later

Open the integration's **⋮ → Reconfigure**:

- **New station token.** Enter a token to add one, or to replace the saved one. It's checked, and it has to belong to this station. The saved token is never shown again, so leave the field empty to keep it. A token is stored even when the public API can see the station, and used only if a later reload finds the station missing from it.
- **Remove the saved station token.** Only shown when a token is saved. The integration checks the public API first. While that API can see the station, the token is removed and the entry keeps using it. While the public API can't see the station, removal is refused (*This station isn't visible on the public API, so its station token can't be removed. The entry would stop working.*) and the saved token stays. If that check can't reach BirdWeather, the dialog shows *Could not reach the BirdWeather API. Please try again.* and the token stays. Ignored if you also enter a new token.

Changing the token reloads the entry. The station, its entities and its saved history stay as they are. The next setup chooses the public API or REST from whether the public API can see the station.

## When BirdWeather stops accepting the token

If BirdWeather rejects the saved token with HTTP 401 or 403 (for example because it was regenerated), Home Assistant starts its re-authentication flow: the entry shows a **Re-authenticate** prompt. Enter the current token and the entry reloads. Until then the entities are unavailable. HTTP 404 is a temporary request failure: the next poll tries again, and re-authentication does not start.

## What's the same, and what's different

A station the public API can see is read entirely over GraphQL, whether or not a token is stored. The differences below apply when the public API can't see the station and the saved token is used. Detection, species and count sensors, the events, the device triggers, the cards, the options and bat support still work: the REST API's figures are shaped the same way.

| | Public API | REST (public API can't see the station) |
|---|---|---|
| Detections, counts, top species, new species, rarity, bats | ✔ | ✔ |
| Audio ("play the call") and photos | ✔ | ✔ |
| eBird code, alpha code, photo credit and reference links | ✔ | Filled from the public species list (`allSpecies(ids:)`). If that lookup fails, the poll keeps going and tries the missed species again next time. |
| PUC hardware sensors (temperature, battery, …) | ✔ on a PUC | Not created. The REST API doesn't report them. |
| Peak activity hour, per-species hourly chart | ✔ | `unknown`, and the chart is empty. The REST API has no time-of-day data. |
| Detection history start and the long-term statistics backfill | ✔ | Not available. The REST API doesn't report the first detection or per-day history. |
| Station time zone for "today" | The station's zone, then Home Assistant's, then UTC | Home Assistant's zone, then UTC. The REST API doesn't report a zone. |
| Live detections | On when the option is on | The same. The socket is independent of which client runs the poll. |

On an entry that started on the public API and later switched to REST, the PUC hardware sensor entities already exist, so they stay registered and show `unavailable` rather than disappearing.

See [api.md](api.md) for the exact requests, and [troubleshooting.md](troubleshooting.md) if something doesn't load.

## How the token is handled

- It's stored in the config entry's data, in Home Assistant's own `.storage/core.config_entries`, like any other integration's credentials. It isn't an option and isn't written to any other file.
- It's redacted from the diagnostics download, from the entry data and from any fetched data that might carry it.
- It's sent in the path of requests to `app.birdweather.com`, the way the REST API requires, over HTTPS.
- It never appears in a log line, an error message or an exception: the client builds its own error text and drops the request URL.
