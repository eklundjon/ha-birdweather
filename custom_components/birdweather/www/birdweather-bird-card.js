// Bird photo card. GENERATED from ha-haikubox's haikubox-bird-card.js (the
// canonical card) via scripts/sync-cards.sh — brand substitution plus the
// FEATURES flip below. The render code is identical generic logic that reads
// only the common `detections[]` sensor contract and null-guards on missing
// data; the only BirdWeather divergence is the FEATURES object (BirdWeather
// supplies confidence and photo-credit data, so those toggles are enabled).
// Don't hand-edit: change the Haikubox card and re-run sync-cards.sh.
function _esc(s) {
  return String(s ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

// A value for a quoted CSS string, such as url('...') in a style attribute.
// _esc alone isn't enough there: the browser decodes &quot; and &#39; back to
// quotes before the CSS parser sees the attribute. Backslash-escape quotes and
// backslashes for CSS, drop newlines (a CSS string can't hold one), then _esc
// the result for the HTML attribute.
function _cssStr(s) {
  return String(s ?? "").replace(/[\\'"]/g, "\\$&").replace(/[\n\r\f]/g, "");
}

// Per-integration feature flags (see sync-cards.sh — the one substitution the
// sync makes beyond brand tokens). The render code carries the full feature set
// and null-guards on missing data; these flags just show/hide the matching
// editor toggles. BirdWeather supplies confidence and photo-credit data, so
// both are enabled here (Haikubox sets them false).
const FEATURES = { confidence: true, attribution: true };

// Confidence band → display label. The integration derives the low/medium/high
// band from each detection's numeric confidence and surfaces it as
// `confidence_band`; the card just labels it (the raw number stays hidden).
function _bandLabel(band) {
  return { low: "Low", medium: "Medium", high: "High" }[band] ?? "";
}

// Bat behavior → display label: BirdWeather's behavior plus how sure its
// classifier was, e.g. "Search/Clutter · 60%". Only BirdWeather reports
// behavior (for bats), so on other records this never renders.
function _behaviorLabel(record) {
  const c = record.behavior_confidence;
  const pct = typeof c === "number" && c >= 0 && c <= 1 ? ` · ${Math.round(c * 100)}%` : "";
  return `${record.behavior}${pct}`;
}

// Editor entity-picker filter: only show BirdWeather sensors that expose
// a `detections` list (so the bird/list cards have something to render).
// Excludes daily_count, which is a numeric-only total. Returns true
// (allow) when we can't read the registry, so the picker degrades to
// "all matching sensors" rather than "no sensors" on older HA.
function _isBirdWeatherListEntity(hass, state) {
  if (!Array.isArray(state?.attributes?.detections)) return false;
  const entries = hass?.entities;
  if (!entries) return true;
  const entry = entries[state.entity_id];
  if (!entry) return true;
  return entry.platform === "birdweather";
}

// Card-picker suggestions ("By entity" in "Add to dashboard", Home Assistant
// 2026.6+): whether an entity is one of this integration's sensors with a
// `detections` list. Stricter than _isBirdWeatherListEntity, which lets entities
// through when the registry can't be read: a suggestion must never appear for
// another integration's entity. Older Home Assistant ignores the hook.
function _isOwnListEntity(hass, entityId) {
  return (
    Array.isArray(hass?.states?.[entityId]?.attributes?.detections) &&
    hass?.entities?.[entityId]?.platform === "birdweather"
  );
}

// ── Editor ────────────────────────────────────────────────────────────────────

class BirdWeatherBirdCardEditor extends HTMLElement {
  // No shadow DOM — light DOM avoids isolation issues with ha-entity-picker

  setConfig(config) {
    this._config = config;
    if (!this._built) {
      this._built = true;
      this._init();
    } else {
      if (this._picker) this._picker.value = config.entity ?? "";
      if (this._positionField) this._positionField.value = config.position ?? 1;
      const ta = config.tap_action ?? { action: "more-info" };
      this._actionValue = ta.action ?? "more-info";
      this._pathValue = ta.navigation_path ?? ta.url_path ?? "";
      if (this._actionField) this._actionField.value = this._actionValue;
      if (this._pathField) {
        this._pathField.value = this._pathValue;
        this._syncPathField();
      }
      if (this._attrField) this._attrField.value = config.show_attribution !== false;
      if (this._confField) this._confField.value = config.show_confidence !== false;
      if (this._audioField) this._audioField.value = config.show_audio !== false;
      if (this._detailsField) this._detailsField.value = config.show_details !== false;
    }
  }

  set hass(hass) {
    this._hass = hass;
    if (!this._built) {
      this._built = true;
      this._init();
    } else {
      if (this._picker) this._picker.hass = hass;
      if (this._positionField) this._positionField.hass = hass;
      if (this._actionField) this._actionField.hass = hass;
      if (this._pathField) this._pathField.hass = hass;
      if (this._attrField) this._attrField.hass = hass;
      if (this._confField) this._confField.hass = hass;
      if (this._audioField) this._audioField.hass = hass;
      if (this._detailsField) this._detailsField.hass = hass;
    }
  }

  _fire(update) {
    this.dispatchEvent(new CustomEvent("config-changed", {
      detail: { config: { ...this._config, ...update } },
      bubbles: true,
      composed: true,
    }));
  }

  // Show the navigate/url path field only for those actions; relabel it
  // to match. Other actions (more-info, show-list, none) take no path.
  _syncPathField() {
    if (!this._pathField) return;
    if (this._actionValue === "navigate") {
      this._pathField.label = "Navigation path";
      this._pathField.style.display = "block";
    } else if (this._actionValue === "url") {
      this._pathField.label = "URL";
      this._pathField.style.display = "block";
    } else {
      this._pathField.style.display = "none";
    }
  }

  // Build the tap_action object from our action dropdown + path field and
  // fire it. navigate/url carry their path under the standard key names
  // so the card's _handleTapAction (and raw-YAML users) see a normal
  // tap_action schema.
  _fireAction() {
    const action = this._actionValue || "more-info";
    const ta = { action };
    if (action === "navigate") ta.navigation_path = this._pathValue || "";
    else if (action === "url") ta.url_path = this._pathValue || "";
    this._fire({ tap_action: ta });
  }

  async _init() {
    try {
      if (window.loadCardHelpers) await window.loadCardHelpers();
    } catch (_) { /* ignore */ }

    let field;
    if (customElements.get("ha-entity-picker")) {
      field = document.createElement("ha-entity-picker");
      field.label = "Entity";
      field.setAttribute("allow-custom-entity", "");
      field.includeDomains = ["sensor"];
      field.entityFilter = (state) => _isBirdWeatherListEntity(this._hass, state);
      if (this._hass) field.hass = this._hass;
      field.value = this._config?.entity ?? "";
      field.addEventListener("value-changed", (e) => this._fire({ entity: e.detail.value }));
    } else {
      field = document.createElement("ha-selector");
      field.label = "Entity";
      field.selector = { entity: { domain: ["sensor"], integration: "birdweather" } };
      if (this._hass) field.hass = this._hass;
      field.value = this._config?.entity ?? "";
      field.addEventListener("value-changed", (e) => this._fire({ entity: e.detail.value }));
    }
    field.style.cssText = "display:block;padding:0 16px 16px";
    this._picker = field;
    this.appendChild(field);

    // Position (1-based: 1 = top-ranked). For a column of single-bird
    // cards each showing a different rank from the same sensor.
    // Every field below is an ha-selector, which Home Assistant has had
    // since 2022.4. ha-textfield isn't reliably registered in the
    // card-editor context and renders invisibly.
    const pos = document.createElement("ha-selector");
    pos.label = "Position (1 = top-ranked)";
    pos.selector = { number: { min: 1, step: 1, mode: "box" } };
    if (this._hass) pos.hass = this._hass;
    pos.value = this._config?.position ?? 1;
    pos.style.cssText = "display:block;padding:0 16px 16px";
    pos.addEventListener("value-changed", (e) => {
      const v = parseInt(e.detail.value, 10);
      this._fire({ position: Number.isFinite(v) && v >= 1 ? v : 1 });
    });
    this._positionField = pos;
    this.appendChild(pos);

    // Tap action — our own picker (not HA's ui_action selector) so we can
    // offer "Show species list", a custom action HA's selector can't list.
    // navigate/url still set the standard path keys via _fireAction.
    const ta = this._config?.tap_action ?? { action: "more-info" };
    this._actionValue = ta.action ?? "more-info";
    this._pathValue = ta.navigation_path ?? ta.url_path ?? "";

    const action = document.createElement("ha-selector");
    action.label = "Tap action";
    action.selector = {
      select: {
        mode: "dropdown",
        options: [
          { value: "more-info", label: "More info" },
          { value: "show-list", label: "Show species list" },
          { value: "navigate", label: "Navigate" },
          { value: "url", label: "Open URL" },
          { value: "none", label: "None" },
        ],
      },
    };
    if (this._hass) action.hass = this._hass;
    action.value = this._actionValue;
    action.addEventListener("value-changed", (e) => {
      this._actionValue = e.detail.value;
      this._syncPathField();
      this._fireAction();
    });
    action.style.cssText = "display:block;padding:0 16px 16px";
    this._actionField = action;
    this.appendChild(action);

    const path = document.createElement("ha-selector");
    path.selector = { text: {} };
    if (this._hass) path.hass = this._hass;
    path.value = this._pathValue;
    path.style.cssText = "display:block;padding:0 16px 16px";
    path.addEventListener("value-changed", (e) => {
      this._pathValue = e.detail.value ?? "";
      this._fireAction();
    });
    this._pathField = path;
    this.appendChild(path);
    this._syncPathField();

    // Photo credit toggle (default on). The station photos are CC-licensed,
    // so the credit is normally required — hiding it may breach the licence.
    if (FEATURES.attribution) {
      const attr = document.createElement("ha-selector");
      attr.label = "Show photo credit";
      attr.selector = { boolean: {} };
      if (this._hass) attr.hass = this._hass;
      attr.value = this._config?.show_attribution !== false;
      attr.style.cssText = "display:block;padding:0 16px 16px";
      attr.addEventListener("value-changed", (e) =>
        this._fire({ show_attribution: e.detail.value })
      );
      this._attrField = attr;
      this.appendChild(attr);
    }

    // Confidence band toggle (default on). Shows a low/medium/high label
    // under the timestamp for detections that carry a confidence.
    if (FEATURES.confidence) {
      const conf = document.createElement("ha-selector");
      conf.label = "Show confidence";
      conf.selector = { boolean: {} };
      if (this._hass) conf.hass = this._hass;
      conf.value = this._config?.show_confidence !== false;
      conf.style.cssText = "display:block;padding:0 16px 16px";
      conf.addEventListener("value-changed", (e) =>
        this._fire({ show_confidence: e.detail.value })
      );
      this._confField = conf;
      this.appendChild(conf);
    }

    // "Play the call" toggle (default on). Adds a play button over the photo
    // that plays the detection's soundscape recording in the browser.
    const audio = document.createElement("ha-selector");
    audio.label = "Show play-call button";
    audio.selector = { boolean: {} };
    if (this._hass) audio.hass = this._hass;
    audio.value = this._config?.show_audio !== false;
    audio.style.cssText = "display:block;padding:0 16px 16px";
    audio.addEventListener("value-changed", (e) =>
      this._fire({ show_audio: e.detail.value })
    );
    this._audioField = audio;
    this.appendChild(audio);

    // "Details" button toggle (default on). Adds an ⓘ button over the photo
    // that opens this bird's full detail view in a popup.
    const details = document.createElement("ha-selector");
    details.label = "Show details button";
    details.selector = { boolean: {} };
    if (this._hass) details.hass = this._hass;
    details.value = this._config?.show_details !== false;
    details.style.cssText = "display:block;padding:0 16px 16px";
    details.addEventListener("value-changed", (e) =>
      this._fire({ show_details: e.detail.value })
    );
    this._detailsField = details;
    this.appendChild(details);
  }
}

// Idempotent define: if the script gets loaded twice in the same page
// (cache flap during an HA upgrade, version-bust transient, etc.) a
// second `define` would throw and abort the script mid-execution,
// stranding window.customCards in an inconsistent state.
//
// It also covers HA's scoped custom element registry polyfill, which replaces
// window.customElements with a registry of its own, the one Lovelace looks
// in. HA starts its app bundle and this module in parallel, so this module can
// run first and define its elements on the native registry, which the
// polyfill's get() and whenDefined() never see. The card then shows "Custom
// element doesn't exist". HA installs the polyfill before it defines
// <home-assistant>, so once that's defined, define the same class again on
// whatever registry is current. The polyfill accepts a class that's already
// on the native registry.
function _defineElement(tag, cls) {
  const registry = customElements;
  if (!registry.get(tag)) registry.define(tag, cls);
  registry.whenDefined("home-assistant").then(() => {
    if (customElements !== registry && !customElements.get(tag)) {
      customElements.define(tag, cls);
    }
  });
}

_defineElement("birdweather-bird-card-editor", BirdWeatherBirdCardEditor);

// ── Card ──────────────────────────────────────────────────────────────────────

class BirdWeatherBirdCard extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
  }

  static getConfigElement() {
    return document.createElement("birdweather-bird-card-editor");
  }

  static getStubConfig() {
    return { entity: "", tap_action: { action: "more-info" }, position: 1 };
  }

  // Home Assistant tells a card which layout it's in: "grid" in a Sections
  // view, where the grid cell gives the card a fixed height. Anywhere else (a
  // Masonry view, the "By entity" card-picker preview) the parent's height is
  // auto, and this card's size-contained host would collapse to a sliver with
  // no photo. There it sizes itself from its width instead (see :host([free])).
  set layout(value) {
    this._layout = value;
    this.toggleAttribute("free", value !== "grid");
  }

  get layout() {
    return this._layout;
  }

  setConfig(config) {
    if (config.entity === undefined) throw new Error("'entity' is required");
    // `position` is 1-based: 1 = top-ranked bird, 2 = second, etc. Lets a
    // column of single-bird cards each show a different rank from the same
    // sensor. Coerced to a positive integer; anything invalid falls to 1.
    const p = parseInt(config.position, 10);
    const position = Number.isFinite(p) && p >= 1 ? p : 1;
    // tap_action follows HA's standard schema. Default to more-info
    // (HA's universal default for entity-bound cards); { action: "none" }
    // restores the card's previous inert behaviour.
    this._config = { tap_action: { action: "more-info" }, ...config, position };
    // A config change (e.g. in the card editor's live preview) arrives
    // without a new hass, and `set hass` skips rendering until the entity
    // updates, so render here.
    if (this._hass) this._render();
  }

  // 0-based array index into detections[], derived from the 1-based
  // `position` config. Used by both _render and _fillTokens so the tap
  // action targets the same bird the card displays.
  _index() {
    return (this._config?.position ?? 1) - 1;
  }

  set hass(hass) {
    this._hass = hass;
    // Keep an open list popup live across polls.
    if (this._popupListCard && hass) this._popupListCard.hass = hass;
    const stateObj = hass?.states[this._config?.entity];
    // Gate on last_updated, not last_changed: this entity's state is a
    // species name that often stays constant across polls while the
    // attributes (image, timestamp) change. last_changed only moves when
    // .state changes, so it would freeze the card on attribute-only updates.
    // Always render at least once, even when the entity is missing
    // (lastUpdated undefined): otherwise a misconfigured card would
    // short-circuit forever and stay permanently blank instead of
    // showing its empty state.
    const lastUpdated = stateObj?.last_updated;
    if (this._rendered && lastUpdated === this._lastUpdated) return;
    this._lastUpdated = lastUpdated;
    this._rendered = true;
    this._render();
  }

  // Lifecycle: a 60s ticker keeps the "5m ago" label honest between
  // polls. We don't re-render the whole card on the tick — just rewrite
  // the .time text node, which avoids image flicker and animation resets.
  connectedCallback() {
    if (this._timeTicker) return;  // already running (HA can disconnect/reconnect cards)
    this._timeTicker = setInterval(() => this._updateTime(), 60_000);
  }
  disconnectedCallback() {
    if (this._timeTicker) {
      clearInterval(this._timeTicker);
      this._timeTicker = null;
    }
    // Close a list popup if the card is torn down while it's open.
    if (this._popupDialog) this._popupDialog.close();
    if (this._audio) {
      this._audio.pause();
      this._audio = null;
    }
  }

  // Play/pause the detection's soundscape in the browser (one Audio instance).
  // FLAC plays in modern browsers; failures fall back to the play glyph.
  _togglePlay(btn) {
    const url = btn.dataset.audio;
    if (!url) return;
    if (this._playingBtn === btn && this._audio && !this._audio.paused) {
      this._audio.pause();
      return;
    }
    if (this._audio) this._audio.pause();
    const audio = new Audio(url);
    this._audio = audio;
    this._playingBtn = btn;
    const reset = () => {
      btn.textContent = "▶";
      btn.classList.remove("playing");
    };
    audio.addEventListener("ended", reset);
    audio.addEventListener("pause", reset);
    audio.addEventListener("error", reset);
    btn.textContent = "⏸";
    btn.classList.add("playing");
    audio.play().catch(reset);
  }
  _updateTime() {
    if (!this._lastSeenIso) return;
    const el = this.shadowRoot.querySelector(".time");
    if (el) el.textContent = this._relativeTime(this._lastSeenIso);
  }

  _relativeTime(isoString) {
    if (!isoString) return "";
    // Clamp: a future timestamp (clock skew) must not show "-3s ago".
    const diff = Math.max(0, Math.floor((Date.now() - new Date(isoString)) / 1000));
    if (diff < 60) return `${diff}s ago`;
    if (diff < 3600) return `${Math.floor(diff / 60)}m ago`;
    if (diff < 86400) return `${Math.floor(diff / 3600)}h ago`;
    return `${Math.floor(diff / 86400)}d ago`;
  }

  _fillTokens(str) {
    // Pull tokens from the same detections[0] record _render shows, so a
    // tap_action URL like `…/{sp_code}` resolves to the actual bird the
    // user is looking at (not the sensor's sticky state, which may be
    // stale relative to the displayed record).
    //
    // `{species_slug}` is the common name with spaces converted to
    // underscores — the slug format used by sites like
    // allaboutbirds.org. Hyphens (e.g. "White-winged Dove") are
    // preserved by the transform and by URL encoding.
    const stateObj = this._hass?.states[this._config.entity];
    const attrs = stateObj?.attributes ?? {};
    const top = Array.isArray(attrs.detections) ? attrs.detections[this._index()] : null;
    const species = String(top?.species ?? "");
    const fields = {
      species,
      species_slug: species.replace(/ /g, "_"),
      sp_code: top?.sp_code ?? "",
      scientific_name: top?.scientific_name ?? "",
    };
    return String(str).replace(
      /\{(species|species_slug|sp_code|scientific_name)\}/g,
      (_, key) => encodeURIComponent(fields[key] ?? ""),
    );
  }

  _handleTapAction() {
    const cfg = this._config.tap_action ?? { action: "more-info" };
    const action = cfg.action ?? "more-info";
    if (action === "none") return;
    if (action === "more-info") {
      const entityId = cfg.entity ?? this._config.entity;
      if (!entityId) return;
      this.dispatchEvent(new CustomEvent("hass-more-info", {
        detail: { entityId },
        bubbles: true,
        composed: true,
      }));
    } else if (action === "navigate") {
      if (!cfg.navigation_path) return;
      history.pushState(null, "", this._fillTokens(cfg.navigation_path));
      window.dispatchEvent(new Event("location-changed"));
    } else if (action === "url") {
      if (!cfg.url_path) return;
      window.open(this._fillTokens(cfg.url_path), "_blank", "noreferrer");
    } else if (action === "show-list") {
      this._openListPopup();
    }
  }

  // Custom action: pop up a modal showing the full ranked species list for
  // this card's sensor, using the bird-list card.
  _openListPopup() {
    this._openCardPopup(
      { entity: this._config?.entity, top: 50, row_size: "large" },
      "display:block;width:min(92vw,560px);height:min(80vh,720px)",
    );
  }

  // "Details" button: pop up THIS bird's full detail view — the bird-list card
  // in detail_only mode, scoped to this card's `position`. Reuses the list
  // card's entire detail render (description, sparkline, audio, links,
  // attribution); no duplicated rendering here.
  _openDetailsPopup() {
    this._openCardPopup(
      {
        entity: this._config?.entity,
        position: this._config?.position ?? 1,
        detail_only: true,
        row_size: "large",
      },
      "display:block;width:clamp(320px,70vw,920px);height:auto;max-height:85vh;overflow:auto",
    );
  }

  // Shared <dialog> popup hosting a birdweather-bird-list-card. Native <dialog>
  // gives us a backdrop, focus trap, and ESC-to-close for free; no external
  // dependency (e.g. browser_mod) required.
  _openCardPopup(cardConfig, sizeCss) {
    const entity = this._config?.entity;
    if (!entity || !customElements.get("birdweather-bird-list-card")) return;
    if (this._popupDialog) return;  // already open

    // One-time backdrop style (document-level; ::backdrop on a body-level
    // dialog can't be reached from our shadow DOM).
    if (!document.getElementById("birdweather-list-popup-style")) {
      const s = document.createElement("style");
      s.id = "birdweather-list-popup-style";
      s.textContent = "dialog.birdweather-list-popup::backdrop{background:rgba(0,0,0,0.55);}";
      document.head.appendChild(s);
    }

    const dialog = document.createElement("dialog");
    dialog.className = "birdweather-list-popup";
    dialog.style.cssText = [
      "padding:0", "border:none", "background:transparent",
      "overflow:visible", "color:inherit",
    ].join(";");

    const listCard = document.createElement("birdweather-bird-list-card");
    listCard.setConfig(cardConfig);
    // Give the card a concrete box; its internal list scrolls past this.
    listCard.style.cssText = sizeCss;
    if (this._hass) listCard.hass = this._hass;

    dialog.appendChild(listCard);
    document.body.appendChild(dialog);

    // Backdrop click (target is the dialog itself, outside the card) closes.
    dialog.addEventListener("click", (e) => {
      if (e.target === dialog) dialog.close();
    });
    dialog.addEventListener("close", () => {
      this._popupDialog = null;
      this._popupListCard = null;
      dialog.remove();
    });

    this._popupDialog = dialog;
    this._popupListCard = listCard;
    dialog.showModal();
  }

  // Photo credit/license caption. The coordinator sanitises BirdWeather's
  // (HTML) credit into plain text + a URL, so these are safe to link. Shown
  // because the station photos are CC-licensed and require attribution.
  _attributionHtml(bird) {
    const link = (text, url) =>
      url
        ? `<a href="${_esc(url)}" target="_blank" rel="noopener noreferrer">${_esc(text)}</a>`
        : _esc(text);
    const parts = [];
    if (bird.image_credit) parts.push(link(bird.image_credit, bird.image_credit_url));
    if (bird.image_license) parts.push(link(bird.image_license, bird.image_license_url));
    if (!parts.length) return "";
    return `<div class="attribution" title="Photo credit">📷 ${parts.join(" · ")}</div>`;
  }

  _render() {
    // Defensive: HA's card lifecycle is normally setConfig → set hass
    // (which calls _render), but during a reload or first-mount edge
    // case `set hass` can arrive before `setConfig` lands. Bail until
    // the config exists rather than throwing on `this._config.entity`.
    if (!this._config) return;
    const stateObj = this._hass?.states[this._config.entity];
    const attrs = stateObj?.attributes ?? {};
    // Every BirdWeather sensor exposes a ranked `detections` list under
    // each sensor's own ordering criterion. The top entry is the right
    // thing to show: highest count / rarest / most recent / etc. If the
    // list is empty (no data in the sensor's window), show empty rather
    // than substitute stale state — a blank card is honest signal that
    // something's gone wrong upstream (24h+ silence = likely hardware).
    // `position` (1-based) selects which ranked entry to show.
    const top = Array.isArray(attrs.detections) ? attrs.detections[this._index()] : null;
    const bird = top
      ? {
          species: top.species,
          image_url: top.image_url,
          scientific_name: top.scientific_name,
          last_seen: top.last_seen,
          confidence_band: top.confidence_band,
          behavior: top.behavior,
          behavior_confidence: top.behavior_confidence,
          audio_url: top.audio_url,
          image_credit: top.image_credit,
          image_credit_url: top.image_credit_url,
          image_license: top.image_license,
          image_license_url: top.image_license_url,
        }
      : null;
    const empty = !bird || !bird.species;
    const actionable = (this._config.tap_action?.action ?? "more-info") !== "none";
    // Stash for the 60s ticker so it can refresh just the .time element
    // without a full re-render.
    this._lastSeenIso = bird?.last_seen ?? null;

    this.shadowRoot.innerHTML = `
      <style>
        :host {
          display: block;
          height: 100%;
          container-type: size;
        }
        :host([free]) {
          height: auto;
          aspect-ratio: 1;
        }
        ha-card {
          overflow: hidden;
          height: 100%;
          padding: 0;
        }
        ha-card.actionable { cursor: pointer; }
        ha-card.actionable:focus-visible {
          outline: 2px solid var(--primary-color);
          outline-offset: -2px;
        }
        .layout {
          display: flex;
          flex-direction: column;
          height: 100%;
          overflow: hidden;
        }
        /* A bat's behavior adds a line under the confidence, so the portrait
           layouts reserve one more line of text below the photo. */
        .layout.has-behavior {
          --text-reserve: clamp(128px, 40cqh, 230px);
          --squat-text-reserve: clamp(110px, 36cqh, 190px);
        }

        /*
         * Portrait layout — priorities when vertical space is tight. The photo
         * is always FULL WIDTH (a contained image over an edge-to-edge blur
         * fill), so the fill reaches both side edges in every case:
         *  1. Photo height = card width (square), capped to leave a text area
         *  2. Drop the scientific name         [portrait B query below]
         *  3. Reduce the photo height for text  [portrait C query below]
         */
        .img-wrap {
          flex: 0 0 auto;
          position: relative;
          /*
           * Portrait: photo height = card width (square), but not more than
           * card height minus a text area. The reserve grows with card
           * height (clamped 104–200px) so the responsive text block below —
           * up to four lines (species, scientific name, time, confidence) —
           * has room to grow on large cards instead of being clipped under
           * the photo. Sized for the worst case so the species name never
           * collides with the photo / its credit overlay.
           */
          height: min(100cqw, calc(100cqh - var(--text-reserve, clamp(104px, 34cqh, 200px))));
          width: 100%;
          align-self: center;
          overflow: hidden;
          border-radius: var(--ha-card-border-radius, 4px)
            var(--ha-card-border-radius, 4px) 0 0;
        }
        /* Blur-fill: show the whole photo (contain) so the bird is never
         * cropped, over a blurred, zoomed copy of the same image that fills
         * the box. Aspect-agnostic — handles BirdWeather's 1:1 source (and any
         * other ratio) in any card shape without slicing off heads/feet. */
        .img-blur {
          position: absolute;
          inset: 0;
          z-index: 0;
          background-size: cover;
          background-position: center;
          filter: blur(16px) saturate(1.15);
          transform: scale(1.2);  /* overscan to hide the blurred edges */
        }
        img {
          display: block;
          position: relative;
          z-index: 1;
          width: 100%;
          height: 100%;
          object-fit: contain;
        }
        .img-placeholder {
          width: 100%;
          height: 100%;
          display: flex;
          align-items: center;
          justify-content: center;
          background: var(--secondary-background-color);
          font-size: 3em;
        }
        /* Body fills remaining space; justify-content centres text vertically */
        .body {
          flex: 1 1 auto;
          min-height: 0;
          display: flex;
          flex-direction: column;
          align-items: center;
          justify-content: center;
          padding: 10px 16px;
          text-align: center;
        }

        /* Text block — centered in every layout (portrait and wide). */
        .text-group {
          display: flex;
          flex-direction: column;
          align-items: center;
          gap: 3px;
        }

        /* Wide layout: image left, text right */
        @container (aspect-ratio > 3/2) {
          .layout { flex-direction: row; }
          .img-wrap {
            flex: 0 0 auto;
            align-self: stretch;
            border-radius: var(--ha-card-border-radius, 4px) 0 0
              var(--ha-card-border-radius, 4px);
            width: 100cqh; /* square: width = card height */
            height: 100%;  /* override portrait square formula */
          }
          .body {
            flex: 1 1 auto;
            min-height: 0;
            padding: 16px 20px;
          }
        }

        /* The scientific name is always shown in portrait now. (It used to be
         * dropped at aspect 1.05–1.5; many squat-but-roomy cards lost it with
         * space to spare.) If a layout looks crowded, grow the photo-height
         * reserve rather than hiding the name. */

        /*
         * Portrait priority 3: card is too short for a full-height photo + text.
         * Reduce the photo HEIGHT to free text space — but keep it FULL WIDTH so
         * the blur-fill still reaches the card's side edges (the contained image
         * just letterboxes within). (It used to shrink to a centered 3:2 box, a
         * leftover from the object-fit:cover era, which left bare card showing
         * at the sides.) The body here can be up to four lines (species,
         * scientific name, time, confidence); reserve clamps 86–160px. If the
         * name rides up under the photo on squat cards, grow this reserve.
         */
        @container (min-aspect-ratio: 1.2) and (max-aspect-ratio: 3/2) {
          .img-wrap {
            height: calc(100cqh - var(--squat-text-reserve, clamp(86px, 30cqh, 160px)));
            width: 100%;
          }
        }

        /*
         * Responsive type: sizes scale with the card via container-query
         * units (cqw/cqh) so the common name reads at a distance on large
         * cards but stays bounded on small ones. The common name is the
         * most aggressive; scientific name and timestamp scale gently to
         * keep the visual hierarchy. clamp(min, preferred, max) — min/max
         * in rem for predictability, preferred blends width and height.
         */
        .species {
          font-size: clamp(1.1rem, 4cqw + 2.5cqh, 2.8rem);
          font-weight: 600;
          line-height: 1.1;
          overflow-wrap: anywhere;
          color: var(--primary-text-color);
        }
        .scientific {
          font-size: clamp(0.8rem, 2.4cqw + 1.4cqh, 1.4rem);
          font-style: italic;
          line-height: 1.15;
          color: var(--secondary-text-color);
        }
        .time {
          font-size: clamp(0.75rem, 2cqw + 1.1cqh, 1.15rem);
          color: var(--secondary-text-color);
        }
        /* Confidence band — a colored dot + low/medium/high label. The dot
         * carries the band colour; the text stays in the secondary colour so
         * it reads as a quiet caption, not an alert. */
        .confidence {
          display: inline-flex;
          align-items: center;
          gap: 5px;
          font-size: clamp(0.72rem, 1.8cqw + 1cqh, 1.05rem);
          color: var(--secondary-text-color);
        }
        .confidence .dot {
          width: 0.6em;
          height: 0.6em;
          border-radius: 50%;
          flex-shrink: 0;
          background: var(--secondary-text-color);
        }
        .confidence.conf-high .dot { background: var(--success-color, #43a047); }
        .confidence.conf-medium .dot { background: var(--warning-color, #fb8c00); }
        .confidence.conf-low .dot { background: var(--error-color, #e53935); }

        /* Wide layout: drop scientific + confidence / shrink fonts when short */
        .behavior {
          font-size: clamp(0.72rem, 1.8cqw + 1cqh, 1.05rem);
          color: var(--secondary-text-color);
        }
        @container (aspect-ratio > 3/2) and (max-height: 71px) {
          .scientific,
          .confidence,
          .behavior { display: none; }
        }
        @container (aspect-ratio > 3/2) and (max-height: 51px) {
          .species { font-size: 0.95em; }
          .time { font-size: 0.72em; }
        }
        .empty {
          padding: 24px 16px;
          text-align: center;
          color: var(--secondary-text-color);
          font-style: italic;
        }
        /* Photo credit/license — required for the CC-licensed station photos. */
        .attribution {
          position: absolute;
          right: 0;
          bottom: 0;
          z-index: 2;  /* above the blur layer (0) and the photo (1) */
          max-width: 100%;
          box-sizing: border-box;
          padding: 1px 6px;
          font-size: clamp(0.6rem, 1.3cqw + 0.4cqh, 0.72rem);
          line-height: 1.3;
          color: #fff;
          background: rgba(0, 0, 0, 0.45);
          border-top-left-radius: 4px;
          white-space: nowrap;
          overflow: hidden;
          text-overflow: ellipsis;
        }
        .attribution a {
          color: inherit;
          text-decoration: underline;
        }
        /* "Play the call" — a round button over the photo (top-left). Kept at the
         * top, paired with the details button at top-right, so neither overlaps
         * the photo-credit strip, which can span the full bottom edge. Plays the
         * detection's soundscape in-browser. */
        .play-call {
          position: absolute;
          left: 6px;
          top: 6px;
          z-index: 3;  /* above the blur (0), photo (1), credit (2) */
          width: 34px;
          height: 34px;
          padding: 0;
          border: none;
          border-radius: 50%;
          display: flex;
          align-items: center;
          justify-content: center;
          font-size: 0.95rem;
          line-height: 1;
          color: #fff;
          background: rgba(0, 0, 0, 0.5);
          cursor: pointer;
        }
        .play-call:hover { background: rgba(0, 0, 0, 0.7); }
        .play-call:focus-visible {
          outline: 2px solid var(--primary-color);
          outline-offset: 2px;
        }
        .play-call.playing { background: var(--accent-color, #ff9800); }
        /* "Details" button — round overlay, top-right, paired with the play
         * button at top-left. Both sit at the top so neither overlaps the
         * photo-credit strip, which can span the full bottom edge. Opens this
         * bird's full detail view in a popup. */
        .details-btn {
          position: absolute;
          right: 6px;
          top: 6px;
          z-index: 3;  /* above the blur (0), photo (1), credit (2) */
          width: 34px;
          height: 34px;
          padding: 0;
          border: none;
          border-radius: 50%;
          display: flex;
          align-items: center;
          justify-content: center;
          font-size: 1.1rem;
          line-height: 1;
          color: #fff;
          background: rgba(0, 0, 0, 0.5);
          cursor: pointer;
        }
        .details-btn:hover { background: rgba(0, 0, 0, 0.7); }
        .details-btn:focus-visible {
          outline: 2px solid var(--primary-color);
          outline-offset: 2px;
        }
      </style>
      <ha-card class="${actionable ? "actionable" : ""}"${actionable ? ' role="button" tabindex="0"' : ""}>
        <div class="layout${bird?.behavior ? " has-behavior" : ""}">
          ${empty ? `
            <div class="empty">No recent detections</div>
          ` : `
            <div class="img-wrap">
              ${bird.image_url
                ? `<div class="img-blur" style="background-image:url('${_esc(_cssStr(bird.image_url))}')"></div>
                   <img src="${_esc(bird.image_url)}" alt="${_esc(bird.species)}">`
                : `<div class="img-placeholder">🐦</div>`}
              ${bird.image_url && this._config.show_attribution !== false
                ? this._attributionHtml(bird)
                : ""}
              ${this._config.show_audio !== false && bird.audio_url
                ? `<button class="play-call" type="button" data-audio="${_esc(bird.audio_url)}" aria-label="Play recording of ${_esc(bird.species)}" title="Play call">▶</button>`
                : ""}
              ${this._config.show_details !== false
                ? `<button class="details-btn" type="button" aria-label="Show details for ${_esc(bird.species)}" title="Details">ⓘ</button>`
                : ""}
            </div>
            <div class="body">
              <div class="text-group">
                <div class="species">${_esc(bird.species)}</div>
                <div class="scientific">${_esc(bird.scientific_name ?? "")}</div>
                <div class="time">${_esc(this._relativeTime(bird.last_seen))}</div>
                ${this._config.show_confidence !== false && bird.confidence_band
                  ? `<div class="confidence conf-${_esc(bird.confidence_band)}" title="Detection confidence"><span class="dot"></span>${_esc(_bandLabel(bird.confidence_band))} confidence</div>`
                  : ""}
                ${bird.behavior
                  ? `<div class="behavior" title="Bat behavior">${_esc(_behaviorLabel(bird))}</div>`
                  : ""}
              </div>
            </div>
          `}
        </div>
      </ha-card>
    `;

    // If the image fails to load (S3 404, network drop), swap in the
    // placeholder so users don't see the browser's broken-image glyph.
    const img = this.shadowRoot.querySelector(".img-wrap img");
    if (img) {
      img.addEventListener("error", () => {
        // Drop the blurred backdrop too (its background-image is the same
        // broken URL) so a failed load falls back cleanly to the placeholder.
        this.shadowRoot.querySelector(".img-wrap .img-blur")?.remove();
        const placeholder = document.createElement("div");
        placeholder.className = "img-placeholder";
        placeholder.textContent = "🐦";
        img.replaceWith(placeholder);
      });
    }

    // Let credit/license links work without also triggering the card's tap
    // action (more-info), and without keyboard activation bubbling up.
    this.shadowRoot.querySelectorAll(".attribution a").forEach((a) => {
      a.addEventListener("click", (e) => e.stopPropagation());
      a.addEventListener("keydown", (e) => e.stopPropagation());
    });

    // Play-call button: play in-browser without triggering the card tap action.
    const playBtn = this.shadowRoot.querySelector(".play-call");
    if (playBtn) {
      playBtn.addEventListener("click", (e) => {
        e.stopPropagation();
        this._togglePlay(playBtn);
      });
      playBtn.addEventListener("keydown", (e) => {
        if (e.key === "Enter" || e.key === " ") e.stopPropagation();
      });
    }

    // Details button: open this bird's full detail popup. stopPropagation keeps
    // it from also firing the card's tap action.
    const detailsBtn = this.shadowRoot.querySelector(".details-btn");
    if (detailsBtn) {
      detailsBtn.addEventListener("click", (e) => {
        e.stopPropagation();
        this._openDetailsPopup();
      });
      detailsBtn.addEventListener("keydown", (e) => {
        if (e.key === "Enter" || e.key === " ") e.stopPropagation();
      });
    }

    if (actionable) {
      const card = this.shadowRoot.querySelector("ha-card");
      card.addEventListener("click", () => this._handleTapAction());
      card.addEventListener("keydown", (e) => {
        if (e.key !== "Enter" && e.key !== " ") return;
        e.preventDefault();  // Space would otherwise scroll the page
        this._handleTapAction();
      });
    }
  }

  getCardSize() {
    return 4;
  }

  getGridOptions() {
    // Sections grid is a 12-column scale (not the small scale the old
    // getLayoutOptions numbers assumed). Half-width photo card.
    return {
      columns: 6,
      rows: 4,
      min_columns: 4,
    };
  }
}

_defineElement("birdweather-bird-card", BirdWeatherBirdCard);

// A second copy of this module (see _defineElement) must not list the card
// twice in the card picker.
window.customCards ??= [];
if (!window.customCards.some((c) => c.type === "birdweather-bird-card")) {
  window.customCards.push({
    type: "birdweather-bird-card",
    name: "BirdWeather Bird Card",
    description: "Displays a BirdWeather bird or bat detection with photo, species name, and timestamp.",
    documentationURL: "https://github.com/eklundjon/ha-birdweather/blob/main/docs/cards.md",
    getEntitySuggestion: (hass, entityId) =>
      _isOwnListEntity(hass, entityId)
        ? { config: { type: "custom:birdweather-bird-card", entity: entityId } }
        : null,
  });
}
