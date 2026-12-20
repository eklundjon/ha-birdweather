// Render tests for the cards, against a stub DOM: each card's shadow root
// just records the innerHTML it's given, which is enough to check what the
// cards render. Run with `node --test "tests/js/*.test.mjs"`.
import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { beforeEach, test } from "node:test";

const WWW = new URL("../../custom_components/birdweather/www/", import.meta.url);

const stubElement = { addEventListener() {}, remove() {}, replaceWith() {} };

class StubShadowRoot {
  innerHTML = "";
  querySelector() {
    return stubElement;
  }
  querySelectorAll() {
    return [];
  }
}

class StubElement {
  attachShadow() {
    this.shadowRoot = new StubShadowRoot();
    return this.shadowRoot;
  }
  toggleAttribute() {}
  dispatchEvent() {}
}

beforeEach(() => {
  globalThis.HTMLElement = StubElement;
  globalThis.window = globalThis;
  const defs = new Map();
  globalThis.customElements = {
    define: (tag, cls) => defs.set(tag, cls),
    get: (tag) => defs.get(tag),
    whenDefined: () => new Promise(() => {}),
  };
  delete globalThis.customCards;
});

let runs = 0;
async function load(file, tag) {
  const source = await readFile(new URL(file, WWW), "utf8");
  await import(`data:text/javascript,${encodeURIComponent(`${source}\n// run ${++runs}`)}`);
  return customElements.get(tag);
}

const birdCard = () => load("birdweather-bird-card.js", "birdweather-bird-card");
const listCard = () => load("birdweather-details-card.js", "birdweather-bird-list-card");

const ENTITY = "sensor.box_last_detection";
let polls = 0;
function hass(detections) {
  return {
    states: {
      [ENTITY]: {
        last_updated: `2026-12-19T12:00:${String(++polls).padStart(2, "0")}Z`,
        attributes: { friendly_name: "Box", detections },
      },
    },
  };
}

const record = (species, last_seen, extra = {}) => ({ species, last_seen, ...extra });

// What a browser does with the style attribute: decode the HTML entities,
// then read the single-quoted CSS string that follows `url('`.
function cssUrl(html) {
  const attr = html.match(/style="background-image:url\('([^"]*)"/)[1];
  const css = attr
    .replace(/&quot;/g, '"')
    .replace(/&#39;/g, "'")
    .replace(/&lt;/g, "<")
    .replace(/&gt;/g, ">")
    .replace(/&amp;/g, "&");
  let value = "";
  for (let i = 0; i < css.length; i++) {
    if (css[i] === "\\") value += css[++i];
    else if (css[i] === "'") return { value, rest: css.slice(i + 1) };
    else value += css[i];
  }
  throw new Error(`unterminated CSS string: ${css}`);
}

test("a quote in a photo URL stays inside the bird card's CSS url()", async () => {
  const Card = await birdCard();
  const card = new Card();
  const url = `https://example.com/it's "a" \\ photo.jpg`;
  card.setConfig({ entity: ENTITY, tap_action: { action: "none" } });
  card.hass = hass([record("American Robin", "2026-12-19T11:00:00Z", { image_url: url })]);

  assert.deepEqual(cssUrl(card.shadowRoot.innerHTML), { value: url, rest: ")" });
});

test("a config change re-renders the bird card without a new hass", async () => {
  const Card = await birdCard();
  const card = new Card();
  const config = { entity: ENTITY, tap_action: { action: "none" } };
  card.setConfig(config);
  card.hass = hass([record("American Robin", "2026-12-19T11:00:00Z", { audio_url: "/clip.m4a" })]);
  assert.match(card.shadowRoot.innerHTML, /class="play-call"/);

  card.setConfig({ ...config, show_audio: false });
  assert.doesNotMatch(card.shadowRoot.innerHTML, /class="play-call"/);
});

test("a config change re-renders the list card without a new hass", async () => {
  const Card = await listCard();
  const card = new Card();
  card.setConfig({ entity: ENTITY, title: "Before" });
  card.hass = hass([record("American Robin", "2026-12-19T11:00:00Z")]);
  assert.match(card.shadowRoot.innerHTML, /Before/);

  card.setConfig({ entity: ENTITY, title: "After" });
  assert.match(card.shadowRoot.innerHTML, /After/);
});

test("the bird card editor passes hass to every field", async () => {
  await birdCard();
  const editor = new (customElements.get("birdweather-bird-card-editor"))();
  editor._built = true;
  const fields = [
    "_picker",
    "_positionField",
    "_actionField",
    "_pathField",
    "_attrField",
    "_confField",
    "_audioField",
    "_detailsField",
  ];
  for (const name of fields) editor[name] = {};
  const h = hass([]);
  editor.hass = h;

  for (const name of fields) assert.equal(editor[name].hass, h, name);
});

// Opens a row the way a tap does, through _toggleItem.
function tapRow(card, idx) {
  card._toggleItem({
    dataset: { idx: String(idx) },
    classList: { contains: () => false, add() {}, remove() {} },
    setAttribute() {},
  });
}

const openRows = (card) =>
  [...card.shadowRoot.innerHTML.matchAll(/class="item is-open" data-idx="(\d+)"/g)].map((m) =>
    Number(m[1]),
  );

test("one detection stays open on a sensor that lists a species more than once", async () => {
  const Card = await listCard();
  const card = new Card();
  card.setConfig({ entity: ENTITY });
  const robinLater = record("American Robin", "2026-12-19T11:30:00Z");
  const jay = record("Blue Jay", "2026-12-19T11:20:00Z");
  const robinEarlier = record("American Robin", "2026-12-19T11:10:00Z");
  card.hass = hass([robinLater, jay, robinEarlier]);
  tapRow(card, 2);

  // A new detection pushes the rows down one.
  card.hass = hass([record("Cooper's Hawk", "2026-12-19T11:40:00Z"), robinLater, jay, robinEarlier]);

  assert.deepEqual(openRows(card), [3]);
});

test("a species' row stays open when it's heard again", async () => {
  const Card = await listCard();
  const card = new Card();
  card.setConfig({ entity: ENTITY });
  card.hass = hass([record("American Robin", "2026-12-19T11:00:00Z"), record("Blue Jay", "2026-12-19T10:00:00Z")]);
  tapRow(card, 0);

  card.hass = hass([record("Blue Jay", "2026-12-19T11:05:00Z"), record("American Robin", "2026-12-19T11:10:00Z")]);

  assert.deepEqual(openRows(card), [1]);
});

// BirdWeather-only: the reference link the canonical Haikubox card omits.
// sync-cards.sh doesn't carry it, so check it survives a re-sync. The toggle
// covers the compact row; the detail view always shows the link.
const rowLinks = (card) => card.shadowRoot.innerHTML.match(/class="row-links">(.*?)<\/div>/s)?.[1] ?? "";

test("the list card's compact row links to BirdWeather only when show_birdweather is on", async () => {
  const Card = await listCard();
  const url = "https://app.birdweather.com/species/american-robin";
  const detections = [record("American Robin", "2026-12-19T11:00:00Z", { birdweather_url: url })];
  const card = new Card();
  card.setConfig({ entity: ENTITY, show_birdweather: true });
  card.hass = hass(detections);
  assert.match(rowLinks(card), /href="https:\/\/app\.birdweather\.com\/species\/american-robin"/);

  card.setConfig({ entity: ENTITY });
  assert.equal(rowLinks(card), "");
  assert.ok(card.shadowRoot.innerHTML.includes(`href="${url}"`), "detail view keeps the link");
});
