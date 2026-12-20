# Contributing

This page covers setting up a development environment, running the tests and linter, what CI checks on a pull request, the smoke tests used for refactors, and how releases are cut.

If you haven't read [architecture.md](architecture.md) yet, start there. It explains how the code fits together.

## Setup

The integration has no runtime dependencies of its own; it uses the `aiohttp` that comes with Home Assistant. The tests also need Home Assistant, which comes from a test package that pins one Home Assistant release:

- [pytest-homeassistant](https://pypi.org/project/pytest-homeassistant/), published from Home Assistant core, for 2026.12 and later. Its version number is the Home Assistant version it pins.
- [pytest-homeassistant-custom-component](https://github.com/MatthewFlamm/pytest-homeassistant-custom-component) (PHACC) for older releases. It stopped at Home Assistant 2026.10 and is no longer maintained, but the tests still use it for the 2025.4 minimum.

`requirements_test.txt` lists neither, because either one would break a CI job: PHACC installed on top of pytest-homeassistant quietly downgrades Home Assistant, and pytest-homeassistant won't install on the minimum job's Python 3.13 (it needs 3.14.2 or later). Install one first, then `requirements_test.txt`. Don't put both in the same venv. The tests import from whichever is there (`tests/ha_compat.py`).

With [`uv`](https://github.com/astral-sh/uv), for the same Home Assistant as CI's "HA latest" job:

```bash
uv venv --python 3.14 .venv-test
uv pip install --python .venv-test/bin/python \
  -r requirements_ha_latest.txt -r requirements_test.txt
.venv-test/bin/python -m pytest
```

A `.venv-test` built before the switch to pytest-homeassistant has PHACC in it. Delete it and build it again.

CI also tests against the oldest supported version, so something that passes locally can still fail there. To run that version yourself, build a second venv the way CI does:

```bash
uv venv --python 3.13 .venv-min
uv pip install --python .venv-min/bin/python \
  "pytest-homeassistant-custom-component==0.13.236" -r requirements_test.txt
.venv-min/bin/python -m pytest
```

It's worth doing for anything that touches a Home Assistant API. Several of the APIs used here are newer than the 2025.4 minimum and have a fallback for older versions (see "Minimum HA version" in [architecture.md](architecture.md)), and the fallback only runs on the old version.

> `uv venv` doesn't put `pip` in the venv. You don't need it for the commands above, but if you want it, run `.venv-test/bin/python -m ensurepip`.

## Tests

```bash
.venv-test/bin/python -m pytest                          # everything
.venv-test/bin/python -m pytest tests/test_client.py     # one file
.venv-test/bin/python -m pytest -k rarity                # by keyword
```

The tests in `tests/` are roughly one file per module:

- `test_client.py` and `test_client_fetch.py`: the GraphQL client, including the batched `allSpecies(ids:)` lookup
- `test_rest_client.py`: the station-token REST client. The token never reaches an error or a log. HTTP 401 and 403 are auth failures and HTTP 404 is not. Public methods on `BirdWeatherSource`, `BirdWeatherClient` and `BirdWeatherRestClient` share one signature. Species details are batched, cached and merged, and a failed lookup is skipped. The all-time species list is fetched once per calendar day.
- `test_config_flow_token.py` and `test_station_token_entry.py`: setup, reconfigure and re-authentication with a token, which client an entry uses (GraphQL when the station is visible, REST when it isn't, including after a reload, and retrying a failed visibility check on each poll), refusing to remove a token the public API still needs, token redaction in diagnostics, and the strings/translations check
- `test_coordinator_pure.py`: the `normalize` helpers
- `test_coordinator_update.py` and `test_coordinator_events.py`: the poll and the automation events
- `test_coordinator_bats.py`: bat support
- `test_coordinator_first_of_day.py`: the `first_of_day` event (local midnight, restarts, time zones)
- `test_blueprints.py`: the blueprints staying in step with the device triggers
- `test_realtime.py` and `test_coordinator_live.py`: the live-detection WebSocket client (against a scripted fake socket) and how the coordinator handles pushed detections
- `test_statistics.py`, `test_config_flow.py`, `test_advanced_options.py`, `test_device_trigger.py`, `test_diagnostics.py` and `test_store_migration.py`
- `test_entry_setup.py`: setting up a whole entry
- `test_card_resources.py`: keeping the cards' dashboard resources current
- `test_legacy_card_loader.py`: removing the card loader that 0.6.0 and 0.7.0 installed

The cards also have JavaScript tests in `tests/js/`: defining their elements again when Home Assistant's scoped registry polyfill replaces the registry, the guards against loading twice, card-picker suggestions, and what the cards render. The render tests give each card a stub shadow root that only records its `innerHTML`, so they check the HTML, not layout or event wiring. They use Node's built-in test runner (Node 22 or newer) and have no dependencies, so there's nothing to install:

```bash
node --test "tests/js/*.test.mjs"
```

### How the tests build a coordinator

Tests build the coordinator with its real `__init__`, so a test coordinator has every attribute a real one does. An earlier helper skipped `__init__` and set attributes by hand, and every new attribute had to be added there too; when one was missed, tests and the smoke script broke far from the cause.

- **`tests/coordinator_helpers.py`**: `make_coordinator(hass, ...)` adds a `MockConfigEntry` (station `12345`, bat support off, plus any `data` and `options` given) and builds a `BirdWeatherCoordinator` from it. If a test already added an entry under `ENTRY_ID` to register the device, it uses that one. The `Store` objects are real, and the `hass` fixture mocks storage, so saves land in `hass_storage`, and a second coordinator built on the same `hass` loads them with `await c._load_stores()` (a restart). Only the client is swapped: `make_client(...)` returns an `AsyncMock` client with canned answers for each poll query (baseline, detections, overview, time of day, sensors), so a whole `_async_update_data` runs without the network. To change options mid-test, use `hass.config_entries.async_update_entry`; a real entry doesn't allow assigning them.
- **`tests/conftest.py`**: turns on `enable_custom_integrations` for every test so HA will load the integration (pytest-homeassistant does that anyway, PHACC doesn't), has a `no_live_socket` fixture that stops setting up an entry from opening a real WebSocket to BirdWeather (tests that start the socket mark themselves `live_socket` and bring their own stand-in), and has a `bypass_frontend_setup` fixture that stubs out `frontend`. The integration depends on `frontend` to register its cards, but the real frontend needs the large `home-assistant-frontend` package, which neither test package includes, and the tests don't touch the UI anyway. Its `hass_config_dir` gives each test an empty config directory under pytest's `tmp_path`, so files the tests write don't end up in `tests/testing_config` in the repo. PHACC has no such fixture, so in the minimum job the tests share one directory inside that package, and a test that writes files has to cope with what an earlier test left there.
- **`tests/ha_compat.py`**: what differs between the two test packages and the Home Assistant versions they pin. Tests import `MockConfigEntry` (and the smoke script `async_test_home_assistant` and `mock_storage`) from here, not from either package, and the Lovelace tests get their YAML-resources config here (`mode: yaml` before 2026.12, `resource_mode: yaml` from then on).

The HTTP side is tested directly against `BirdWeatherClient`, in `test_client.py` and `test_client_fetch.py`, with a small fake session that returns canned GraphQL answers, rather than by mocking aiohttp deep inside the coordinator.

## Linting

The linter is `ruff`, pinned in `requirements_test.txt`. CI reads the pin from that file instead of repeating it, so local and CI always use the same version. Change it in one place and both follow.

```bash
.venv-test/bin/python -m ruff check .
```

The rules are set in `pyproject.toml`: pyflakes, pycodestyle, isort, bugbear, comprehensions and pyupgrade. I don't follow Home Assistant core's ruff config, since nothing requires it for a custom integration and keeping up with it would be churn. Line length (`E501`) isn't checked, and there's no formatter.

## What CI checks

`.github/workflows/test.yml` runs on every push to `main` and every pull request. The ruff and pytest jobs come from the shared [eklundjon/ha-workflows](https://github.com/eklundjon/ha-workflows) test workflow, pinned to a release tag (Dependabot proposes new ones), and `test.yml` passes it this repo's settings. The checks report as `test / <job>`:

- **test / ruff**: `ruff check .` on Python 3.13, with the ruff version pinned in `requirements_test.txt`.
- **test / HA 2025.4 (minimum)** and **test / HA latest**: the tests against two Home Assistant versions, each pinned through its test package:

  | Job | Python | Test package, pinned in | Home Assistant |
  |---|---|---|---|
  | minimum | 3.13 | PHACC, `test.yml` (`min-phacc`, `0.13.236`) | 2025.4.4 |
  | latest | 3.14 | pytest-homeassistant, `requirements_ha_latest.txt` | the same as that pin |

  The minimum matches `hacs.json` (2025.4, because of the recorder statistics API the long-term statistics need; see "Minimum HA version" in [architecture.md](architecture.md)), and the job fails if the two disagree on year and month. If you raise the minimum, change `min-phacc` in `test.yml` and `hacs.json` together. It's pinned in `test.yml` so Dependabot can't move it.

  The latest pin is in its own file so Dependabot keeps it current: each week it opens a PR bumping pytest-homeassistant, in its own `home-assistant` group, and that PR's CI run is where a new Home Assistant release first meets this code. Dependabot holds back brand-new releases for a few days (a cooldown), so the PR shows up a little after the release. The package's Python floor moves with Home Assistant's. When it rises, set `latest-python` in `test.yml` (it defaults to 3.14) and the repo's `.python-version` (which Dependabot resolves with) in the same PR.

  The latest job ran PHACC until it stopped being updated, and from then until the switch it quietly kept testing Home Assistant 2026.10. Nothing failed, so it went unnoticed for a month. After a change to either requirements file, check that the latest job's install step ends with the Home Assistant version you expect.

- **card JS**: the tests in `tests/js/` on Node 24. This job is specific to this repo, so it's defined in `test.yml` itself.

A pull request needs the ruff and both pytest checks, plus `hassfest` and HACS validation, to pass before it can merge. Documentation-only changes run everything too.

*Note:* the minimum-version pytest job sometimes fails with a "Lingering timer after test" error during teardown. It's an intermittent problem with PHACC at that pin, not with the code under test, and re-running the job clears it.

### Coverage

The pytest jobs fail if coverage drops below a minimum, set by `coverage` in `test.yml`. Locally:

```bash
.venv-test/bin/python -m pytest \
  --cov=custom_components.birdweather --cov-report=term-missing --cov-fail-under=88
```

The minimum is a few points under the current coverage (about 95%), so a small change doesn't trip it. Raise it over time instead of letting coverage slide down to meet it.

## The smoke tests

`scripts/coordinator_smoke.py` builds the real `BirdWeatherCoordinator`, runs its startup (`_async_setup`) and one poll against the live BirdWeather API, and prints a summary of the result. It runs on a test Home Assistant from the HA test package with storage mocked, so nothing is written:

```bash
.venv-test/bin/python scripts/coordinator_smoke.py [station_id]
```

Use it to check that a refactor doesn't change behavior: save the output, make your change, run it again, and diff the two. The split into `normalize.py` and `statistics.py`, and the merging of the saved files, were each checked this way.

Two smaller scripts run against the live API too, from any directory, with the HA venv:

- `scripts/pipeline_smoke.py [station_id]` runs the normalize pipeline (rarity baseline, the 24-hour and recent windows, rarity and notability scores, recent events) with the coordinator's defaults, and prints a readable summary. It's a quick way to see what a pipeline change does to real data.
- `scripts/smoke.py [lat] [lon]` exercises the client on its own: nearby stations, a few detections and the top species.

None of these replace the tests. The tests check specific behavior. The smoke tests catch any unexpected change to the output during a restructuring.

## Cards

The two cards in `custom_components/birdweather/www/` are generated from the Haikubox integration's cards by `scripts/sync-cards.sh`, which swaps the brand names and flips a few feature switches. Don't edit them by hand except for the bits the script tells you to re-apply. See the comment at the top of each card and [cards.md](cards.md).

`card_resources.py`, `legacy_card_loader.py` and their tests, `tests/js/cards.test.mjs` and `tests/js/render.test.mjs` are copied from Haikubox by hand, with only the names (and release numbers) changed, rather than generated. Keep them in step with the Haikubox originals. The one addition is the last test in `render.test.mjs`, which checks the BirdWeather link that `sync-cards.sh` doesn't carry.

## Pull requests

- Branch off `main` and keep each PR to one change.
- Run `ruff check .` and the tests before pushing. CI runs the same things, so it's faster to catch problems locally.
- Don't change the `version` in `manifest.json` in a feature PR. Changing it starts a release (see [Cutting a release](#cutting-a-release)).
- Keep commit messages and PR descriptions to plain text, with no emoji.

## Cutting a release

The version lives in one place: `custom_components/birdweather/manifest.json`. The release tag is made from it, never the other way around.

1. **Change the version** in `manifest.json` in its own PR, and merge it. Write the release notes in that commit (see below).
2. **CI creates a draft release** (`.github/workflows/release.yaml`, which calls the shared release workflow in ha-workflows) pointing at the merge commit. There's no tag yet. A version that isn't a plain `X.Y.Z`, such as `1.0.0rc1`, is drafted as a pre-release, so HACS only offers it to people who've turned on beta versions.
3. **Check the draft and publish.** Publishing creates the tag. It's the only step that can't be undone, so a person does it.

The draft's title and notes come from the version-bump commit:

- A subject of the form `Release 0.7.0: Bats and polish` titles the draft `Bats and polish`. The title carries no version, because HACS and the update dialog show a release as `<tag> - <title>`. Any other subject leaves the title empty, and GitHub shows the tag.
- The body, minus trailers like `Co-Authored-By`, goes above GitHub's generated list of merged PRs.
- Write the message in a file and commit with `git commit -F <file>`. Git's editor mode deletes lines starting with `#`, which would take markdown headings with them.

Write the notes for where people read them, which is mostly not GitHub. Home Assistant's update dialog (**Settings → Updates**) shows them under the version numbers, and when someone skips versions it stacks every release in between, newest first, each under a big heading HACS adds itself. So:

- Lead with what a user has to know or do: anything that breaks, needs a restart or needs reconfiguring. Then the headline changes. Details and the PR list come last.
- Use `###` headings or bold inside the notes. HACS already puts a `#` heading on each release.
- Use full URLs. The dialog doesn't rewrite relative links.

HACS shows this repository's `README.md` as its page, before and after install, and it fetches the README as of the latest release (or the installed one), not `main`. A README change reaches HACS users only with the next release.

If you change your mind before step 3, delete the draft and change the version again. Nothing has been tagged, so there's nothing to clean up.

It's done this way because HACS gets an integration's version from the tag of the latest release, and installs the code at that tag. The code at the tag has to have the matching version in `manifest.json`, and making the tag from the manifest guarantees it. The old workflow went the other way: publish a release, then update `manifest.json` and move the tag to the new commit. For a while the published tag pointed at the old version, and releases could change after they were published.

The release workflow itself lives in ha-workflows. Its comments explain two details that look like they could be simplified but can't: the draft is pinned to the commit SHA rather than `main`, and the check for an existing release uses `gh release list` rather than `gh release view`.
