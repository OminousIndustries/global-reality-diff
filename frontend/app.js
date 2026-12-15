/* ============================================================================
   GLOBAL REALITY DIFF — geo-divergence terminal SPA logic.
   Zero-build, zero-CDN: talks only to the local FastAPI backend and the
   vendored D3/TopoJSON/world-110m assets under /vendor/.

   Modules: globe.js (targeting globe) · meter.js (divergence reactor) ·
   app.js (this file: state, SSE wiring, panels, drawers).

   Wiring map (exact backend contract):
     GET  /api/config                        -> presets, countries, stages, counter
     POST /api/settings                      -> runtime settings (non-secret)
     POST /api/test-connection               -> LLM + Oxylabs health
     POST /api/session/reset-counter         -> zero the session counters
     GET  /api/diff/stream?query&stage&countries&demo_mode   -> SSE run
     GET  /api/runs/{run_id}/screenshots/{country}           -> full-res PNG

   SSE events consumed: run_started, region_status, inspector_event,
   api_counter, screenshot_ready, synthesis_started, synthesis_complete,
   run_complete, run_error.

   Every animated readout is driven by one of those events; the only
   decoration is glyph-scramble on text that is about to show a real value.
   ========================================================================== */

"use strict";

(() => {

  /* ------------------------------------------------------------------ */
  /* helpers                                                             */
  /* ------------------------------------------------------------------ */
  const $ = (sel) => document.querySelector(sel);
  const REDUCE = window.matchMedia("(prefers-reduced-motion: reduce)").matches;

  function el(tag, attrs = {}, children = []) {
    const node = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs)) {
      if (k === "class") node.className = v;
      else if (k === "text") node.textContent = v;
      else if (k === "dataset") Object.assign(node.dataset, v);
      else if (k.startsWith("on") && typeof v === "function") node.addEventListener(k.slice(2), v);
      else if (v !== null && v !== undefined) node.setAttribute(k, v);
    }
    for (const child of [].concat(children)) {
      if (child == null) continue;
      node.append(typeof child === "string" ? document.createTextNode(child) : child);
    }
    return node;
  }

  const clamp = (v, lo, hi) => Math.max(lo, Math.min(hi, v));

  function fmtBytes(n) {
    if (n == null) return "—";
    if (n >= 1_048_576) return `${(n / 1_048_576).toFixed(1)} MB`;
    if (n >= 1024) return `${Math.round(n / 1024)} KB`;
    return `${n} B`;
  }

  function fmtLatency(ms) {
    if (ms == null) return "—";
    return ms >= 1000 ? `${(ms / 1000).toFixed(1)}s` : `${Math.round(ms)}ms`;
  }

  function nowStamp() {
    const d = new Date();
    const p = (n, w = 2) => String(n).padStart(w, "0");
    return `${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}.${p(d.getMilliseconds(), 3)}`;
  }

  function safeDomain(u) {
    try { return new URL(u).hostname.replace(/^www\./, ""); }
    catch { return String(u || "").slice(0, 48) || "—"; }
  }

  function jsonBlock(obj) {
    return el("pre", { class: "json-block", text: JSON.stringify(obj, null, 2) });
  }

  function fmtCoord(lat, lon) {
    const a = `${Math.abs(lat).toFixed(2)}°${lat >= 0 ? "N" : "S"}`;
    const b = `${Math.abs(lon).toFixed(2).padStart(6, "0")}°${lon >= 0 ? "E" : "W"}`;
    return `${a} ${b}`;
  }

  /* Glyph-scramble a node into its final text (pure decoration; the text it
     settles on is always the real value). */
  const GLYPHS = "▚▞▙▟01<>/#=+*";
  const scrambles = new WeakMap();
  function scramble(node, text, dur = 360) {
    text = String(text);
    const prev = scrambles.get(node);
    if (prev) cancelAnimationFrame(prev);
    if (REDUCE || node.dataset.final === text) { node.textContent = text; node.dataset.final = text; return; }
    node.dataset.final = text;
    const t0 = performance.now();
    const step = (now) => {
      const k = clamp((now - t0) / dur, 0, 1);
      const keep = Math.floor(text.length * k);
      let out = text.slice(0, keep);
      for (let i = keep; i < text.length; i++) {
        out += text[i] === " " ? " " : GLYPHS[(Math.random() * GLYPHS.length) | 0];
      }
      node.textContent = out;
      if (k < 1) scrambles.set(node, requestAnimationFrame(step));
      else scrambles.delete(node);
    };
    scrambles.set(node, requestAnimationFrame(step));
  }

  /* ------------------------------------------------------------------ */
  /* constants                                                           */
  /* ------------------------------------------------------------------ */
  const ACTIVE_STATUSES = new Set(["SEARCHING", "SCRAPING_MD", "CAPTURING_VISUAL"]);
  const BAD_STATUSES = new Set(["BLOCKED", "ERROR", "UNREACHED"]);

  const STAGE_LABELS = ["Baseline", "Geo-Search", "Deep Markdown", "Vision + Screenshots"];
  const STAGE_HINTS = [
    "local fetch · no proxy · no JS",
    "POST /v1/search per node",
    "/v1/search + /v1/scrape → markdown",
    "/v1/scrape · run_js · screenshot + vision",
  ];

  const BAND_LABELS = {
    consensus: "CONSENSUS",
    regional_shift: "REGIONAL SHIFT",
    major_split: "ECHO CHAMBER / MAJOR SPLIT",
  };

  const ORIGIN_IDLE = "US EAST COAST · ORIGIN";

  /* ------------------------------------------------------------------ */
  /* state                                                               */
  /* ------------------------------------------------------------------ */
  const state = {
    config: null,
    meta: new Map(),          // code -> country meta
    selected: new Set(),
    stage: 3,
    demoMode: false,
    demoAI: false,
    oxylabsConfigured: false,

    streaming: false,
    es: null,
    runId: null,
    runStage: null,
    runQuery: "",
    runCountries: [],         // countries of the run currently on screen
    runView: false,           // node list + globe show run state (vs. idle roster)
    hasResult: false,         // meter is showing a synthesis result
    aborted: false,           // the run on screen was cut by the operator / a dead stream
    tldr: null,               // spoken one-breath summary of the result on screen
    lattice: null,
    latticeCodes: [],

    regions: new Map(),       // code -> {status, phase, latency_ms, http_status, detail}
    tunnels: new Map(),       // code -> {endpoint, request_id, http_status, latency_ms, calls}
    shots: [],                // session gallery of screenshot_ready payloads
    visualComparison: null,   // latest visual_comparison object
    reasoning: null,          // latest non-null reasoning trace + meta

    counter: { real: 0, sim: 0 },

    insp: { oxylabs: [], markdown: [], baseline: [], llm: [] },
    sseLog: [],
    inspectTab: "oxylabs",

    lbIndex: -1,
    lbZoomed: false,

    mapReady: false,
    originLabel: ORIGIN_IDLE,
  };

  // Wall-clock markers of the current run's lifecycle (harness/clip tooling).
  const runMarkers = { runStart: null, synthStart: null, synthComplete: null, runComplete: null };

  let globe = null;
  let meter = null;
  let voice = null;

  const orderedSelected = () =>
    ((state.config && state.config.supported_countries) || []).filter((c) => state.selected.has(c));

  /* ------------------------------------------------------------------ */
  /* toasts                                                              */
  /* ------------------------------------------------------------------ */
  function toast(msg, kind = "info", ttl = 4200) {
    const box = $("#toasts");
    const t = el("div", { class: `toast ${kind}`, text: msg, role: "status" });
    box.append(t);
    setTimeout(() => {
      t.classList.add("out");
      setTimeout(() => t.remove(), 320);
    }, ttl);
    while (box.children.length > 5) box.firstChild.remove();
  }

  /* ------------------------------------------------------------------ */
  /* console: presets / stage selector / launch facts                    */
  /* ------------------------------------------------------------------ */
  function renderPresets() {
    const box = $("#presets");
    box.textContent = "";
    for (const preset of state.config.preset_queries || []) {
      const chip = el("button", {
        class: "preset-chip", type: "button", text: preset,
        title: `Populate + run: “${preset}”`,
        onclick: () => {
          $("#query-input").value = preset;
          startRun(preset);
        },
      });
      box.append(chip);
    }
  }

  function renderStageBar() {
    const bar = $("#stage-bar");
    bar.textContent = "";
    (state.config.stages || []).forEach((s) => {
      const btn = el("button", {
        class: "stage-btn" + (s.id === state.stage ? " active" : ""),
        type: "button", role: "tab",
        "aria-selected": s.id === state.stage ? "true" : "false",
        title: s.description,
        dataset: { stage: String(s.id) },
        onclick: () => setStage(s.id),
      }, [
        el("span", { class: "stage-num", text: String(s.id) }),
        el("span", { class: "stage-txt" }, [
          el("span", { class: "stage-name", text: STAGE_LABELS[s.id] || s.name }),
          el("span", { class: "stage-hint", text: STAGE_HINTS[s.id] || "" }),
        ]),
        el("span", { class: "stage-depth", "aria-hidden": "true" },
          [0, 1, 2, 3].map((i) => el("i", { class: i <= s.id ? "on" : "" }))),
      ]);
      bar.append(btn);
    });
    updateStageCaption();
  }

  function setStage(id) {
    state.stage = id;
    document.querySelectorAll(".stage-btn").forEach((b) => {
      const on = Number(b.dataset.stage) === id;
      b.classList.toggle("active", on);
      b.setAttribute("aria-selected", on ? "true" : "false");
    });
    updateStageCaption();
    updateProofVisibility();
    updateLaunchFacts();
  }

  function updateStageCaption() {
    const s = (state.config.stages || [])[state.stage];
    $("#stage-caption").textContent = s ? `STAGE ${s.id} · ${s.description}` : "";
  }

  function updateLaunchFacts() {
    const n = state.selected.size;
    $("#lf-nodes").textContent = state.stage === 0 ? "LOCAL ONLY" : `${n} LOCKED`;
    $("#lf-stage").textContent = `${state.stage} · ${(STAGE_LABELS[state.stage] || "").toUpperCase()}`;
    const mode = $("#lf-mode");
    mode.textContent = state.demoMode ? "DEMO · 0 CREDITS" : "LIVE · REAL CREDITS";
    mode.className = state.demoMode ? "is-demo" : "is-live";
    const total = (state.config && state.config.supported_countries || []).length;
    $("#node-count").textContent = total ? `${n}/${total} LOCKED` : "";
    if (!state.streaming && !state.runView) setHudIdle();
  }

  /* ------------------------------------------------------------------ */
  /* mode pill (DEMO / LIVE)                                             */
  /* ------------------------------------------------------------------ */
  function updateModeUI() {
    const pill = $("#mode-pill");
    pill.classList.toggle("demo", state.demoMode);
    pill.classList.toggle("live", !state.demoMode);
    $("#mode-label").textContent = state.demoMode ? "DEMO" : "LIVE";
    $("#demo-banner").hidden = !state.demoMode;
    document.body.dataset.mode = state.demoMode ? "demo" : "live";
    for (const [id, label] of [["llm", "Local LLM"], ["oxylabs", "Oxylabs"]]) {
      const badge = $("#conn-" + id + "-label");
      const simulated = state.demoMode && (id === "oxylabs" || !state.demoAI);
      if (simulated || badge.textContent.endsWith(" · demo")) {
        badge.textContent = simulated ? label + " · demo" : label;
        setConnDot($("#conn-" + id + "-dot"), simulated ? "warn" : "");
      }
    }
    const sw = $("#set-demo");
    if (sw) sw.setAttribute("aria-checked", state.demoMode ? "true" : "false");
    $("#set-demo-ai").setAttribute("aria-checked", String(state.demoAI));
    updateDemoOptions();
    renderCounter();
    if (state.config) updateLaunchFacts();
  }

  function updateDemoOptions() {
    const demo = $("#set-demo").getAttribute("aria-checked") === "true";
    $("#demo-ai-row").hidden = !demo;
    $("#set-demo-note").textContent = demo
      ? "Sample results · no Oxylabs calls"
      : "Live searches use Oxylabs credits and your model.";
  }

  async function setMode(demo, { persist = true } = {}) {
    const prev = state.demoMode;
    state.demoMode = demo;
    updateModeUI();
    if (!persist) return true;
    try {
      const res = await fetch("/api/settings", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ demo_mode: demo }),
      });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const data = await res.json();
      if (data.settings) syncSettingsFromServer(data.settings);
      toast(demo ? "Demo Mode ON — zero Oxylabs credits." : "LIVE mode — real Oxylabs calls.", demo ? "warn" : "ok");
      return true;
    } catch (err) {
      state.demoMode = prev;
      updateModeUI();
      toast(`Could not persist mode: ${err.message}`, "err");
      return false;
    }
  }

  /* ------------------------------------------------------------------ */
  /* counter badge                                                       */
  /* ------------------------------------------------------------------ */
  function renderCounter() {
    $("#counter-real").textContent = String(state.counter.real).padStart(3, "0");
    const demoEl = $("#counter-demo");
    const showDemo = state.demoMode || state.counter.sim > 0;
    demoEl.hidden = !showDemo;
    demoEl.textContent = showDemo ? `SIM ${String(state.counter.sim).padStart(3, "0")}` : "";
  }

  function bumpCounter() {
    const badge = $("#counter-badge");
    badge.classList.remove("bump");
    void badge.offsetWidth;
    badge.classList.add("bump");
  }

  /* ------------------------------------------------------------------ */
  /* connection status pills                                             */
  /* ------------------------------------------------------------------ */
  let connTesting = false;

  async function refreshConnections() {
    if (connTesting) return;
    connTesting = true;
    const llmPill = $("#conn-llm");
    const oxPill = $("#conn-oxylabs");
    llmPill.classList.add("testing");
    oxPill.classList.add("testing");
    $("#conn-llm-label").textContent = "Local LLM…";
    $("#conn-oxylabs-label").textContent = "Oxylabs…";
    try {
      const res = await fetch("/api/test-connection", { method: "POST" });
      const data = await res.json();
      applyConnectionResult(data);
      renderTestCards(data);
    } catch (err) {
      setConnDot($("#conn-llm-dot"), "err");
      setConnDot($("#conn-oxylabs-dot"), "err");
      $("#conn-llm-label").textContent = "Local LLM";
      $("#conn-oxylabs-label").textContent = "Oxylabs";
      toast(`Connection test failed: ${err.message}`, "err");
    } finally {
      llmPill.classList.remove("testing");
      oxPill.classList.remove("testing");
      connTesting = false;
    }
  }

  function setConnDot(dot, cls) {
    const pill = dot.closest(".conn-pill");
    pill.classList.remove("ok", "warn", "err", "testing");
    if (cls) pill.classList.add(cls);
  }

  function applyConnectionResult(data) {
    const llm = data.llm || {};
    const ox = data.oxylabs || {};
    const llmDot = $("#conn-llm-dot");
    const llmLabel = $("#conn-llm-label");
    if (llm.status === "ok") {
      setConnDot(llmDot, "ok");
      llmLabel.textContent = `Local LLM · ${fmtLatency(llm.latency_ms)}`;
      llmDot.title = `Reachable · model ${llm.model} available · ${llm.latency_ms}ms`;
    } else if (llm.status === "model_not_found") {
      setConnDot(llmDot, "warn");
      llmLabel.textContent = `LLM · model missing`;
      llmDot.title = `Endpoint reachable but model "${llm.model}" not served`;
    } else {
      setConnDot(llmDot, "err");
      llmLabel.textContent = "Local LLM · offline";
      llmDot.title = llm.detail || "Local LLM unreachable";
    }

    const oxLabel = $("#conn-oxylabs-label");
    if (ox.status === "ok") {
      setConnDot($("#conn-oxylabs-dot"), "ok");
      oxLabel.textContent = "Oxylabs · OK";
    } else if (ox.status === "unconfigured") {
      setConnDot($("#conn-oxylabs-dot"), "warn");
      oxLabel.textContent = "Oxylabs · no key";
      $("#conn-oxylabs-dot").title = "OXYLABS_WEB_API_KEY not set — use DEMO mode";
    } else {
      setConnDot($("#conn-oxylabs-dot"), "err");
      oxLabel.textContent = "Oxylabs · error";
    }

    // brand signal dot mirrors LLM health
    const signal = $("#signal-dot");
    signal.classList.toggle("down", llm.status !== "ok");
    $("#brand-signal").textContent = llm.status === "ok" ? "SIGNAL LIVE" : "SIGNAL DEGRADED";

    wire("sys", `link check · llm ${llm.status || "error"}${llm.latency_ms != null ? ` ${fmtLatency(llm.latency_ms)}` : ""} · oxylabs ${ox.status || "error"}`,
      llm.status === "ok" ? "ok" : "warn");
  }

  /* ------------------------------------------------------------------ */
  /* wire log (live terminal feed of the real SSE stream)                */
  /* ------------------------------------------------------------------ */
  let wireLines = 0;
  function wire(name, text, tone = "") {
    const box = $("#wire");
    if (!box) return;
    const stick = box.scrollTop + box.clientHeight >= box.scrollHeight - 24;
    const line = el("div", { class: `wl ${tone}` }, [
      el("span", { class: "wl-t", text: nowStamp() }),
      el("span", { class: `wl-n ev-${name}`, text: name }),
      el("span", { class: "wl-b", text }),
    ]);
    box.append(line);
    while (box.children.length > 140) box.firstChild.remove();
    wireLines++;
    $("#wire-count").textContent = `${wireLines} lines`;
    if (stick) box.scrollTop = box.scrollHeight;
  }

  /* ------------------------------------------------------------------ */
  /* HUD: op readouts, mission timer, signal scope, banner               */
  /* ------------------------------------------------------------------ */
  function setHud({ op, query, proto, uplink }) {
    if (op != null) scramble($("#hud-op"), op);
    if (query != null) scramble($("#hud-query"), query.length > 34 ? `${query.slice(0, 33)}…` : query);
    if (proto != null) scramble($("#hud-proto"), proto);
    if (uplink != null) scramble($("#hud-uplink"), uplink);
  }

  function setHudIdle() {
    setHud({
      op: "STANDBY",
      query: $("#query-input").value.trim() || "—",
      proto: `STAGE ${state.stage} · ${(STAGE_LABELS[state.stage] || "").toUpperCase()}`,
      uplink: state.stage === 0 ? "LOCAL · NO PROXY" : `OXYLABS WEB API · ${state.demoMode ? "SIMULATED" : "LIVE"}`,
    });
    $("#hud-tunnels").textContent = `0/${state.selected.size}`;
  }

  const timer = { raf: null, t0: 0 };
  function fmtClock(ms) {
    const s = ms / 1000;
    const mm = String(Math.floor(s / 60)).padStart(2, "0");
    const ss = (s % 60).toFixed(1).padStart(4, "0");
    return `T+${mm}:${ss}`;
  }
  function startTimer() {
    stopTimer();
    timer.t0 = performance.now();
    const node = $("#hud-timer");
    node.classList.add("running");
    const tick = () => {
      node.textContent = fmtClock(performance.now() - timer.t0);
      timer.raf = requestAnimationFrame(tick);
    };
    timer.raf = requestAnimationFrame(tick);
  }
  function stopTimer(finalMs) {
    if (timer.raf) cancelAnimationFrame(timer.raf);
    timer.raf = null;
    const node = $("#hud-timer");
    node.classList.remove("running");
    if (finalMs != null) node.textContent = fmtClock(finalMs);
  }

  function updateTunnelCount() {
    let live = 0;
    for (const cc of state.runCountries) {
      const r = state.regions.get(cc);
      if (!state.aborted && r && (ACTIVE_STATUSES.has(r.status) || r.status === "QUEUED")) live++;
    }
    $("#hud-tunnels").textContent = `${live}/${state.runCountries.length}`;
  }

  /* Signal scope: an oscilloscope trace that spikes on every SSE event. */
  const scope = { buf: new Float32Array(180), amp: 0, phase: 0, raf: null, tone: "0,229,255" };
  function scopeKick(strength = 1) {
    scope.amp = Math.min(1.4, scope.amp + strength);
    if (!scope.raf && !REDUCE) scope.raf = requestAnimationFrame(scopeFrame);
  }
  function scopeFrame() {
    const cv = $("#scope");
    const rect = cv.getBoundingClientRect();
    const dpr = Math.min(window.devicePixelRatio || 1, 2);
    if (cv.width !== Math.round(rect.width * dpr)) {
      cv.width = Math.round(rect.width * dpr);
      cv.height = Math.round(rect.height * dpr);
    }
    const ctx = cv.getContext("2d");
    const w = rect.width, h = rect.height;
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, w, h);
    const buf = scope.buf;
    buf.copyWithin(0, 2);
    for (let k = 2; k > 0; k--) {
      scope.phase += 0.9;
      buf[buf.length - k] = scope.amp * (Math.sin(scope.phase) * 0.6 + (Math.random() - 0.5) * 0.9);
    }
    scope.amp *= 0.93;
    ctx.strokeStyle = `rgba(${scope.tone},0.9)`;
    ctx.lineWidth = 1.2;
    ctx.shadowColor = `rgba(${scope.tone},0.9)`;
    ctx.shadowBlur = 6;
    ctx.beginPath();
    for (let i = 0; i < buf.length; i++) {
      const x = (i / (buf.length - 1)) * w;
      const y = h / 2 - buf[i] * h * 0.42;
      if (i === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y);
    }
    ctx.stroke();
    let energy = scope.amp;
    for (let i = 0; i < buf.length; i += 12) energy = Math.max(energy, Math.abs(buf[i]));
    scope.raf = energy > 0.01 || state.streaming ? requestAnimationFrame(scopeFrame) : null;
  }

  let bannerTimer = null;
  function banner(kicker, text, tone = "cyan", ttl = 1700) {
    const box = $("#op-banner");
    const t = $("#op-banner-text");
    $("#op-banner-kicker").textContent = kicker;
    t.textContent = text;
    t.dataset.text = text;
    box.dataset.tone = tone;
    box.style.setProperty("--ttl", `${ttl}ms`);
    box.hidden = false;
    box.classList.remove("show");
    void box.offsetWidth;
    box.classList.add("show");
    if (bannerTimer) clearTimeout(bannerTimer);
    bannerTimer = setTimeout(() => { box.hidden = true; }, ttl);
  }

  function setPhase(phase) {
    $("#deck").dataset.phase = phase;
    document.body.dataset.phase = phase;
    scope.tone = phase === "synth" ? "176,112,255" : phase === "fetch" ? "252,238,10"
      : phase === "error" ? "255,43,94" : phase === "done" ? "57,255,136" : "0,229,255";
  }

  /* ------------------------------------------------------------------ */
  /* exit nodes: globe picking, search-to-lock, node cards               */
  /* ------------------------------------------------------------------ */
  function setHoverCard(info) {
    const title = $("#hc-title");
    const sub = $("#hc-sub");
    const card = $("#hover-card");
    card.classList.remove("ok", "bad", "locked");
    if (!info) {
      title.textContent = "DRAG TO ROTATE · CLICK A TERRITORY TO LOCK";
      sub.textContent = "SHIFT + SCROLL TO ZOOM · DOUBLE-CLICK TO DIVE";
      return;
    }
    if (!info.inPool) {
      card.classList.add("bad");
      title.textContent = `${String(info.name).toUpperCase()}${info.code ? ` // ${info.code}` : ""}`;
      sub.textContent = "NO EXIT NODE IN POOL";
      return;
    }
    const m = info.meta;
    const locked = state.selected.has(info.code);
    card.classList.add(locked ? "locked" : "ok");
    title.textContent = `${m.name.toUpperCase()} // ${info.code}`;
    const where = `${m.city.toUpperCase()} · ${fmtCoord(m.lat, m.lon)} · ${m.language.toUpperCase()} · ${m.currency}`;
    sub.textContent = state.streaming ? `${where} — RUN IN FLIGHT`
      : `${where} — ${locked ? "LOCKED · CLICK TO RELEASE" : "CLICK TO LOCK"}`;
  }

  function onGlobePick(info) {
    if (!info.inPool) {
      const card = $("#hover-card");
      card.classList.remove("deny");
      void card.offsetWidth;
      card.classList.add("deny");
      toast(`${info.name}: no exit node in the pool — pick a highlighted territory.`, "warn", 3200);
      return;
    }
    toggleCountry(info.code);
    setHoverCard(info);
  }

  function toggleCountry(code) {
    if (state.streaming) {
      toast("Targets are locked while a run is in flight.", "warn");
      return false;
    }
    if (state.selected.has(code)) {
      if (state.selected.size <= 1) {
        const card = document.querySelector(`.node-card[data-code="${code}"]`);
        if (card) { card.classList.remove("deny"); void card.offsetWidth; card.classList.add("deny"); }
        toast("At least one country must stay selected.", "warn");
        return false;
      }
      state.selected.delete(code);
      wire("sys", `node released · ${code} ${state.meta.get(code)?.city || ""}`);
    } else {
      state.selected.add(code);
      wire("sys", `node locked · ${code} ${state.meta.get(code)?.city || ""}`, "ok");
    }
    afterSelectionChange();
    return true;
  }

  function afterSelectionChange() {
    if (state.runView) {
      // leaving the finished run's view: back to the idle roster
      state.runView = false;
      if (globe) { globe.clearRun(); globe.setOrigin(ORIGIN_IDLE, "idle"); }
      state.originLabel = ORIGIN_IDLE;
      setPhase("idle");
    }
    if (globe) globe.setSelected(state.selected);
    renderNodeList();
    updateLaunchFacts();
    if (!state.hasResult) showIdleLattice();
    if (!$("#node-results").hidden) renderSearchResults();
  }

  /* -- node cards ------------------------------------------------------ */
  const cards = new Map(); // code -> {root, stateEl, bar, meta}

  function statusCls(status) {
    if (ACTIVE_STATUSES.has(status)) return "active";
    if (status === "QUEUED") return "armed";
    if (status === "DONE") return "done";
    if (status === "PARTIAL") return "partial";
    if (status === "UNREACHED") return "unreached";
    if (BAD_STATUSES.has(status)) return "blocked";
    return "idle";
  }

  function statusProgress(status) {
    if (status === "QUEUED") return 6;
    if (status === "SEARCHING") return state.runStage === 1 ? 62 : 36;
    if (status === "SCRAPING_MD" || status === "CAPTURING_VISUAL") return 74;
    if (status === "DONE" || status === "PARTIAL" || status === "BLOCKED" || status === "ERROR") return 100;
    return 0;
  }

  function nodeCard(code) {
    const isLocal = code === "LOCAL";
    const m = state.meta.get(code);
    const stateEl = el("span", { class: "nc-state", text: "ARMED" });
    const bar = el("i");
    const meta = el("div", { class: "nc-meta" });
    const release = el("button", {
      class: "nc-x", type: "button", title: `Release ${code}`, "aria-label": `Release ${m ? m.name : code}`,
      text: "×",
      onclick: (e) => { e.stopPropagation(); toggleCountry(code); },
    });
    const root = el("div", {
      class: "node-card st-idle", dataset: { code },
      onclick: () => { if (!isLocal && globe) globe.flyToCode(code); },
      onpointerenter: () => { if (!isLocal && globe) globe.highlight(code); },
      onpointerleave: () => { if (globe) globe.highlight(null); },
    }, [
      el("div", { class: "nc-top" }, [
        el("span", { class: "nc-iso", text: isLocal ? "LOC" : code }),
        el("span", { class: "nc-name" }, [
          el("b", { text: isLocal ? "LOCAL BASELINE" : (m ? m.city.toUpperCase() : code) }),
          el("small", { text: isLocal ? "unproxied vantage point" : (m ? `${m.name} · ${m.language} · ${m.currency}` : "") }),
        ]),
        stateEl,
        isLocal ? null : release,
      ]),
      el("div", { class: "nc-bar" }, [bar]),
      meta,
    ]);
    cards.set(code, { root, stateEl, bar, meta });
    return root;
  }

  function renderNodeList() {
    const box = $("#node-list");
    box.textContent = "";
    cards.clear();
    const codes = state.runView
      ? (state.runStage === 0 ? ["LOCAL", ...state.runCountries] : state.runCountries)
      : orderedSelected();
    for (const code of codes) {
      box.append(nodeCard(code));
      paintNodeCard(code);
    }
    box.classList.toggle("is-run", state.runView);
  }

  function paintNodeCard(code) {
    const c = cards.get(code);
    if (!c) return;
    const m = state.meta.get(code);
    c.meta.textContent = "";
    if (!state.runView) {
      c.root.className = "node-card st-idle";
      c.stateEl.textContent = "ARMED";
      c.bar.style.width = "0%";
      if (m) c.meta.append(el("span", { text: fmtCoord(m.lat, m.lon) }), el("span", { class: "nc-dim", text: "standing by" }));
      return;
    }
    const r = state.regions.get(code);
    const t = state.tunnels.get(code);
    let cls = "armed", label = "QUEUED", pct = 4;
    if (r) {
      cls = statusCls(r.status);
      label = r.status === "SCRAPING_MD" ? "SCRAPING MD"
        : r.status === "CAPTURING_VISUAL" ? "CAPTURING"
        : r.status === "DONE" ? `${r.http_status ?? 200} OK`
        : r.status === "BLOCKED" ? `${r.http_status ?? 403} BLOCKED`
        : r.status === "ERROR" ? `${r.http_status ? `${r.http_status} ` : ""}ERROR`
        : r.status;
      pct = statusProgress(r.status);
    }
    if (state.runStage === 0 && code !== "LOCAL") {
      cls = "unreached"; label = "UNREACHED"; pct = 0;
    } else {
      if (!r && state.runStage === 0) { cls = "active"; label = "FETCHING"; pct = 30; }
      if (state.aborted && (cls === "armed" || cls === "active")) { cls = "unreached"; label = "ABORTED"; pct = 0; }
    }
    c.root.className = `node-card st-${cls}`;
    if (c.stateEl.dataset.final !== label) scramble(c.stateEl, label, 300);
    c.bar.style.width = `${pct}%`;

    if (state.runStage === 0 && code !== "LOCAL") {
      c.meta.append(el("span", { class: "nc-dim", text: "stage 0 has no geo-proxy — this locale is never reached" }));
      return;
    }
    if (!t && m) c.meta.append(el("span", { text: fmtCoord(m.lat, m.lon) }));
    if (t && t.endpoint) c.meta.append(el("span", { class: "nc-ep", text: t.endpoint }));
    if (t && t.request_id) c.meta.append(el("span", { class: "nc-dim", text: `req ${String(t.request_id).slice(-10)}`, title: String(t.request_id) }));
    if (r && r.latency_ms != null) c.meta.append(el("span", { class: "nc-lat", text: fmtLatency(r.latency_ms) }));
    if (t && t.calls) c.meta.append(el("span", { class: "nc-dim", text: `${t.calls} call${t.calls === 1 ? "" : "s"}` }));
    if (r && r.detail && (cls === "blocked" || cls === "partial")) {
      c.meta.append(el("span", { class: "nc-detail", text: String(r.detail).slice(0, 120), title: String(r.detail) }));
    }
  }

  /* -- search-to-lock --------------------------------------------------- */
  const search = { items: [], active: 0, flyTimer: null };

  function searchItems(q) {
    q = q.trim().toLowerCase();
    const pool = (state.config.countries || []).map((c) => ({
      code: c.code, name: c.name, sub: `${c.city} · ${c.language} · ${c.currency}`,
      inPool: true, hay: `${c.code} ${c.name} ${c.city} ${c.language} ${c.currency}`.toLowerCase(),
    }));
    if (!q) return pool;
    const rank = (it) => (it.code.toLowerCase() === q ? 0 : it.name.toLowerCase().startsWith(q) ? 1 : 2);
    const hits = pool.filter((it) => it.hay.includes(q)).sort((a, b) => rank(a) - rank(b));
    if (q.length >= 2 && globe) {
      const others = globe.territories()
        .filter((t) => !t.inPool && (t.name.toLowerCase().includes(q) || (t.a2 && t.a2.toLowerCase() === q)))
        .slice(0, 6)
        .map((t) => ({ code: t.a2, name: t.name, sub: "no exit node in pool", inPool: false, centroid: t.centroid }));
      hits.push(...others);
    }
    return hits.slice(0, 14);
  }

  function renderSearchResults() {
    const input = $("#node-search");
    const box = $("#node-results");
    search.items = searchItems(input.value);
    search.active = clamp(search.active, 0, Math.max(0, search.items.length - 1));
    box.textContent = "";
    if (!search.items.length) {
      box.append(el("div", { class: "nr-empty", text: "no territory matches — try a country, city or ISO code" }));
    }
    search.items.forEach((it, i) => {
      const locked = it.inPool && state.selected.has(it.code);
      const row = el("div", {
        class: `nr-row${i === search.active ? " active" : ""}${it.inPool ? "" : " off"}${locked ? " locked" : ""}`,
        role: "option", "aria-selected": i === search.active ? "true" : "false",
        onpointerenter: () => { if (search.active !== i) { search.active = i; markActiveResult(); } },
        onpointerdown: (e) => { e.preventDefault(); commitSearch(i); },
      }, [
        el("span", { class: "nr-iso", text: it.code || "··" }),
        el("span", { class: "nr-name" }, [el("b", { text: it.name }), el("small", { text: it.sub })]),
        el("span", { class: "nr-state", text: !it.inPool ? "OFF-GRID" : locked ? "LOCKED" : "LOCK ⏎" }),
      ]);
      box.append(row);
    });
    box.hidden = false;
    input.setAttribute("aria-expanded", "true");
    previewActiveResult();
  }

  function markActiveResult() {
    document.querySelectorAll("#node-results .nr-row").forEach((row, i) => {
      row.classList.toggle("active", i === search.active);
      row.setAttribute("aria-selected", i === search.active ? "true" : "false");
      if (i === search.active) row.scrollIntoView({ block: "nearest" });
    });
    previewActiveResult();
  }

  // The globe follows the highlighted result: it turns to the territory and
  // outlines its boundary before anything is locked.
  function previewActiveResult() {
    const it = search.items[search.active];
    if (!globe || !it) return;
    globe.highlight(it.code || null);
    if (search.flyTimer) clearTimeout(search.flyTimer);
    search.flyTimer = setTimeout(() => {
      if (it.inPool) globe.flyToCode(it.code);
      else if (it.centroid) globe.flyToPoint(it.centroid[0], it.centroid[1]);
    }, 140);
  }

  function commitSearch(i) {
    const it = search.items[i];
    if (!it) return;
    if (!it.inPool) {
      toast(`${it.name}: no exit node in the pool.`, "warn", 3000);
      return;
    }
    toggleCountry(it.code);
    if (globe) globe.flyToCode(it.code);
  }

  function closeSearch() {
    $("#node-results").hidden = true;
    $("#node-search").setAttribute("aria-expanded", "false");
    if (search.flyTimer) clearTimeout(search.flyTimer);
    if (globe) globe.highlight(null);
  }

  function bindSearch() {
    const input = $("#node-search");
    input.addEventListener("focus", () => { search.active = 0; renderSearchResults(); });
    input.addEventListener("input", () => { search.active = 0; renderSearchResults(); });
    input.addEventListener("blur", () => setTimeout(closeSearch, 120));
    input.addEventListener("keydown", (e) => {
      if (e.key === "ArrowDown" || e.key === "ArrowUp") {
        e.preventDefault();
        if ($("#node-results").hidden) { renderSearchResults(); return; }
        const n = search.items.length;
        if (!n) return;
        search.active = (search.active + (e.key === "ArrowDown" ? 1 : -1) + n) % n;
        markActiveResult();
      } else if (e.key === "Enter") {
        e.preventDefault();
        if ($("#node-results").hidden) renderSearchResults();
        else commitSearch(search.active);
      } else if (e.key === "Escape") {
        e.stopPropagation();
        input.value = "";
        input.blur();
      }
    });
  }

  /* ------------------------------------------------------------------ */
  /* globe boot                                                          */
  /* ------------------------------------------------------------------ */
  async function buildGlobe() {
    globe = window.GRDGlobe.create({
      canvas: $("#globe-canvas"),
      wrap: $("#map-wrap"),
      onPick: onGlobePick,
      onHover: setHoverCard,
    });
    if (state.config) {
      globe.setPool(state.config.countries || [], state.config.origin);
      globe.setSelected(state.selected);
      globe.setOrigin(ORIGIN_IDLE, "idle");
    }
    state.mapReady = true;
    try {
      const res = await fetch("/vendor/world-110m.json");
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      globe.setWorld(await res.json());
    } catch (err) {
      // Never-blank guarantee: the sphere, graticule and exit-node beacons
      // still render (and stay clickable) without the atlas.
      toast(`World atlas failed to load (${err.message}) — beacons only.`, "warn", 6000);
    }
  }

  /* ------------------------------------------------------------------ */
  /* divergence reactor + hyperlink lattice                              */
  /* ------------------------------------------------------------------ */
  let meterLive = false;
  let synthSpin = null;

  function buildMeter() {
    meter = window.GRDMeter.create({
      svg: $("#gauge-svg"),
      onValue: (v) => {
        if (!meterLive) return;
        $("#meter-num").textContent = String(Math.round(v));
      },
      onHover: latticeHover,
    });
  }

  function setBand(band) {
    const pill = $("#meter-band");
    pill.className = `meter-band ${band ? `band-${band}` : ""}`;
    pill.textContent = BAND_LABELS[band] || "AWAITING RUN";
    $("#meter-panel").dataset.band = band || "";
    $("#meter-mini").textContent = band ? `${Math.round(state.score ?? 0)}% · ${BAND_LABELS[band]}` : "AWAITING RUN";
    if (meter) meter.setBand(band);
  }

  function stopSynthSpin() {
    if (synthSpin) { clearInterval(synthSpin); synthSpin = null; }
  }

  function resetMeter() {
    stopSynthSpin();
    meterLive = false;
    state.hasResult = false;
    state.lattice = null;
    state.score = null;
    meter.reset();
    $("#meter-num").textContent = "––";
    $("#meter-value").className = "meter-value is-idle";
    $("#meter-pct").hidden = true;
    setBand(null);
    $("#synth-idle").hidden = false;
    $("#synth-busy").hidden = true;
    $("#synth-error").hidden = true;
    $("#exec-summary").hidden = true;
    $("#synth-meta").hidden = true;
    $("#synth-warnings").textContent = "";
    setLatticeReadout(null);
  }

  function showIdleLattice() {
    const codes = orderedSelected();
    meter.setNodes(codes);
    for (const code of codes) meter.setNodeState(code, "dormant", "");
    state.latticeCodes = codes;
    renderMatrix(codes, null);
    renderDrift(codes, null);
  }

  function renderMatrix(codes, lattice) {
    const box = $("#matrix");
    box.textContent = "";
    if (codes.length < 2) {
      box.append(el("div", { class: "lat-empty", text: "Single vantage point — no cross-region lattice to compare." }));
      return;
    }
    const grid = el("div", { class: "mx-grid", style: `--n:${codes.length}` });
    const label = (c) => (c === "LOCAL" ? "LOC" : c);
    grid.append(el("span", { class: "mx-h mx-corner" }));
    for (const c of codes) grid.append(el("span", { class: "mx-h", text: label(c), dataset: { col: c } }));
    const byPair = new Map();
    if (lattice) for (const l of lattice.links) { byPair.set(`${l.a}|${l.b}`, l); byPair.set(`${l.b}|${l.a}`, l); }
    for (const a of codes) {
      grid.append(el("span", { class: "mx-h", text: label(a), dataset: { row: a } }));
      for (const b of codes) {
        if (a === b) { grid.append(el("span", { class: "mx-c mx-self", text: "■" })); continue; }
        const link = byPair.get(`${a}|${b}`);
        const cell = el("span", {
          class: `mx-c ${link ? `st-${link.cls}` : "st-idle"}`,
          dataset: { a, b },
          text: !link ? "··" : link.affinity == null ? "×" : String(Math.round(link.affinity * 100)),
          onpointerenter: () => latticeHover({ type: "link", a, b }),
          onpointerleave: () => latticeHover(null),
        });
        if (link && link.affinity != null) cell.style.setProperty("--a", String(link.affinity));
        grid.append(cell);
      }
    }
    box.append(grid);
  }

  function renderDrift(codes, lattice) {
    const box = $("#drift");
    box.textContent = "";
    if (codes.length < 2) {
      box.append(el("div", { class: "lat-empty", text: "Drift is measured between regions — needs two or more vantage points." }));
      return;
    }
    for (const code of codes) {
      const info = lattice ? lattice.nodes.get(code) : null;
      const pct = info ? Math.round(info.drift * 100) : 0;
      const row = el("div", {
        class: `dr-row ${info ? (info.dead ? "st-dead" : `sent-${info.sentiment}`) : "st-idle"}`,
        dataset: { code },
        onpointerenter: () => latticeHover({ type: "node", code }),
        onpointerleave: () => latticeHover(null),
      }, [
        el("span", { class: "dr-code", text: code === "LOCAL" ? "LOC" : code }),
        el("span", { class: "dr-track" }, [el("i", { style: `width:${info ? Math.max(3, pct) : 0}%` })]),
        el("span", { class: "dr-val", text: info ? String(pct).padStart(2, "0") : "··" }),
        el("span", { class: "dr-sent", text: info ? (info.dead ? "NO SIGNAL" : info.sentiment.toUpperCase()) : "—" }),
      ]);
      box.append(row);
    }
  }

  const LATTICE_HINT = "Hyperlinks are derived from the synthesis: shared consensus points, exclusive blind spots, overlapping entities and sentiment.";

  function setLatticeReadout(sel) {
    const box = $("#lattice-readout");
    const lat = state.lattice;
    box.classList.toggle("hot", !!(sel && lat));
    if (!sel || !lat) { box.textContent = LATTICE_HINT; return; }
    const name = (c) => (c === "LOCAL" ? "Local baseline" : (state.meta.get(c)?.name || c));
    if (sel.type === "link") {
      const l = lat.links.find((x) => (x.a === sel.a && x.b === sel.b) || (x.a === sel.b && x.b === sel.a));
      if (!l) { box.textContent = LATTICE_HINT; return; }
      box.textContent = l.affinity == null
        ? `${l.a} ⇄ ${l.b} · NO SIGNAL — one side returned nothing to compare.`
        : `${l.a} ⇄ ${l.b} · AFFINITY ${Math.round(l.affinity * 100)} · ${l.cls.toUpperCase()} — ` +
          `${l.shared}/${lat.consensus} consensus points co-supported · ${l.exclusive}/${lat.spots} blind spots only one of them sees · ` +
          `${l.entities} shared entit${l.entities === 1 ? "y" : "ies"}`;
    } else {
      const n = lat.nodes.get(sel.code);
      if (!n) { box.textContent = LATTICE_HINT; return; }
      box.textContent = n.dead
        ? `${sel.code} · ${name(sel.code)} — NO SIGNAL (blocked or missing from the synthesis).`
        : `${sel.code} · ${name(sel.code)} — DRIFT ${Math.round(n.drift * 100)} · supports ${n.supported}/${lat.consensus} consensus points · ` +
          `appears in ${n.solo}/${lat.spots} blind spots · sentiment ${n.sentiment.toUpperCase()}`;
    }
  }

  function latticeHover(sel) {
    if (meter) meter.focus(state.lattice ? sel : null);
    setLatticeReadout(sel);
    document.querySelectorAll("#matrix .mx-c.focus, #matrix .mx-h.focus, #drift .dr-row.focus")
      .forEach((n) => n.classList.remove("focus"));
    if (!sel || !state.lattice) return;
    const hot = (q) => document.querySelectorAll(q).forEach((n) => n.classList.add("focus"));
    if (sel.type === "link") {
      hot(`#matrix .mx-c[data-a="${sel.a}"][data-b="${sel.b}"], #matrix .mx-c[data-a="${sel.b}"][data-b="${sel.a}"]`);
      hot(`#drift .dr-row[data-code="${sel.a}"], #drift .dr-row[data-code="${sel.b}"]`);
    } else {
      hot(`#matrix .mx-c[data-a="${sel.code}"], #matrix .mx-c[data-b="${sel.code}"], #matrix .mx-h[data-row="${sel.code}"], #matrix .mx-h[data-col="${sel.code}"]`);
      hot(`#drift .dr-row[data-code="${sel.code}"]`);
    }
  }

  function followToMeter() {
    // Only follow the action if the operator is still parked on the deck.
    if (window.scrollY > 140) return;
    $("#meter-panel").scrollIntoView({ behavior: REDUCE ? "auto" : "smooth", block: "start" });
  }

  /* ------------------------------------------------------------------ */
  /* voice link — what the spoken conversation is allowed to do here      */
  /* ------------------------------------------------------------------ */
  let voiceLexicon = null;
  let voicePrevSelection = null;

  function buildVoice() {
    if (!window.GRDVoice) return;
    const poolEntry = (code) => ({ code, name: state.meta.get(code)?.name || code });
    voice = window.GRDVoice.create({
      els: {
        root: $("#vox"), btn: $("#voice-btn"), close: $("#vox-close"),
        state: $("#vox-state"), hint: $("#vox-hint"), engine: $("#vox-engine"),
        heard: $("#vox-heard"), said: $("#vox-said"), wave: $("#vox-wave"),
      },
      actions: {
        log: (text, tone) => wire("vox", text, tone === "vox" ? "" : tone),
        toast,
        busy: () => state.streaming,
        poolAll: () => ((state.config && state.config.supported_countries) || []).map(poolEntry),
        poolSelected: () => orderedSelected().map(poolEntry),
        // every name the globe knows; pool countries also answer to city + aliases
        lexicon: () => {
          if (voiceLexicon) return voiceLexicon;
          const atlas = globe ? globe.territories() : [];
          const entries = [...state.meta.values()].map((m) => ({
            code: m.code, name: m.name, city: m.city, inPool: true,
            extra: atlas.filter((t) => t.a2 === m.code).map((t) => t.name),
          }));
          for (const t of atlas) {
            if (t.a2 && !state.meta.has(t.a2)) entries.push({ code: t.a2, name: t.name, inPool: false });
          }
          const built = window.GRDVoice.buildLexicon(entries);
          if (atlas.length) voiceLexicon = built;      // cache once the atlas is in
          return built;
        },
        setQuery: (q) => {
          const input = $("#query-input");
          input.value = q;
          input.dispatchEvent(new Event("input", { bubbles: true }));
          const box = $("#searchbox");
          box.classList.remove("voiced"); void box.offsetWidth; box.classList.add("voiced");
        },
        beginTargeting: () => {
          voicePrevSelection = new Set(state.selected);
          if (!$("#lightbox").hidden) closeLightbox();
          if (openDrawerName) closeDrawer();
          closeSearch();
          window.scrollTo({ top: 0, behavior: REDUCE ? "auto" : "smooth" });
          state.selected = new Set();
          afterSelectionChange();
          wire("vox", "targeting sequence · roster cleared");
        },
        acquire: (t, deny) => {
          if (!globe) return Promise.resolve(false);
          const m = state.meta.get(t.code);
          return globe.acquire(t.code, {
            name: t.name, deny,
            sub: deny || !m ? "OFF-GRID" : `${m.city.toUpperCase()} · ${fmtCoord(m.lat, m.lon)}`,
          });
        },
        lock: (code) => {
          if (state.selected.has(code)) return;
          state.selected.add(code);
          wire("sys", `node locked · ${code} ${state.meta.get(code)?.city || ""}`, "ok");
          afterSelectionChange();
        },
        endTargeting: (ok) => {
          if ((!ok || !state.selected.size) && voicePrevSelection) {
            state.selected = new Set(voicePrevSelection);
            afterSelectionChange();
          }
          voicePrevSelection = null;
          if (globe) globe.endAcquire({ home: ok });
        },
        run: () => { startRun(); return state.streaming; },
        abort: () => { if (state.streaming) stopStream(); },
        showResult: () => $("#meter-panel").scrollIntoView({ behavior: REDUCE ? "auto" : "smooth", block: "start" }),
        tldr: () => (state.hasResult ? state.tldr : null),
      },
    });
  }

  /* ------------------------------------------------------------------ */
  /* run lifecycle                                                       */
  /* ------------------------------------------------------------------ */
  function setRunButton(streaming) {
    const btn = $("#run-btn");
    btn.dataset.streaming = streaming ? "true" : "false";
    $("#run-btn-label").textContent = streaming ? "Abort Run" : "Execute Diff";
    btn.title = streaming ? "Stop the active stream" : "Run the diff";
    document.body.dataset.streaming = streaming ? "true" : "false";
  }

  function setRunMeta(cls, text) {
    const meta = $("#run-meta");
    meta.className = `mono ${cls}`.trim();
    meta.textContent = text;
  }

  function stopStream({ silent = false } = {}) {
    if (state.es) { state.es.close(); state.es = null; }
    if (state.streaming && !silent) toast("Stream stopped — run cancelled.", "warn");
    const wasStreaming = state.streaming;
    state.streaming = false;
    setRunButton(false);
    setRunMeta("", "stopped");
    if (wasStreaming) {
      stopTimer();
      stopSynthSpin();
      if (!state.hasResult) {
        $("#meter-num").textContent = "––";
        $("#meter-value").className = "meter-value is-idle";
        setBand(null);
        $("#synth-busy").hidden = true;
        $("#synth-idle").hidden = false;
      }
      if (globe) globe.setRunning(false);
      if (meter) meter.setSynth(false);
      markInFlightAborted();
      setPhase("idle");
      wire("sys", "stream aborted by operator", "warn");
      if (!silent) banner("ABORT", "STREAM CUT", "red", 1300);
      if (voice) voice.runFinished({ aborted: true });
    }
  }

  function startRun(queryOverride) {
    const input = $("#query-input");
    const query = String(queryOverride ?? input.value).trim();
    if (!query) {
      const box = $("#searchbox");
      box.classList.remove("shake");
      void box.offsetWidth;
      box.classList.add("shake");
      toast("Type a query (or pick a preset chip) first.", "warn");
      input.focus();
      return;
    }
    const countries = orderedSelected();
    if (!countries.length) { toast("Select at least one country.", "warn"); return; }
    if (state.stage >= 1 && !state.demoMode && !state.oxylabsConfigured) {
      toast("Oxylabs key is not configured server-side. Switch to DEMO mode or set OXYLABS_WEB_API_KEY in .env.", "err", 6000);
      return;
    }

    // Replace any stale stream.
    if (state.es) { state.es.close(); state.es = null; }

    beginRun({ query, stage: state.stage, countries, demo: state.demoMode });

    const qs = new URLSearchParams({
      query,
      stage: String(state.stage),
      countries: countries.join(","),
      demo_mode: state.demoMode ? "true" : "false",
    });
    if (state.demoMode && state.demoAI) qs.set("mock_llm", "false");
    const es = new EventSource(`/api/diff/stream?${qs.toString()}`);
    state.es = es;
    for (const name of [
      "run_started", "region_status", "inspector_event", "api_counter",
      "screenshot_ready", "synthesis_started", "synthesis_complete",
      "run_complete", "run_error",
    ]) {
      es.addEventListener(name, (e) => {
        let data = {};
        try { data = JSON.parse(e.data); } catch { /* keep {} */ }
        handleEvent(name, data);
      });
    }
    es.onerror = () => {
      if (!state.streaming) return;              // we closed it ourselves
      if (es.readyState === EventSource.CLOSED) {
        state.streaming = false;
        setRunButton(false);
        state.es = null;
        setRunMeta("err", "stream rejected — check query / stage / country config");
        $("#synth-error").hidden = false;
        $("#synth-error").textContent = "The server rejected the stream (bad query, stage, or country configuration).";
        toast("Stream rejected by the server.", "err");
        stopTimer();
        if (globe) globe.setRunning(false);
        markInFlightAborted();
        setPhase("error");
        banner("UPLINK", "STREAM REJECTED", "red");
        wire("sys", "stream rejected by server", "err");
        if (voice) voice.runFinished({ ok: false, text: "The server rejected the stream." });
      }
      // readyState CONNECTING => browser auto-retry; nothing to do.
    };
  }

  // A cut stream leaves some tunnels mid-flight: stop animating them as live.
  function markInFlightAborted() {
    state.aborted = true;
    const codes = state.runStage === 0 ? ["LOCAL", ...state.runCountries] : state.runCountries;
    for (const cc of codes) {
      const r = state.regions.get(cc);
      const live = !r || ACTIVE_STATUSES.has(r.status) || r.status === "QUEUED";
      if (!live) continue;
      if (cc !== "LOCAL" && globe && state.runStage !== 0) globe.setRun(cc, { cls: "unreached", text: "ABORTED" });
      if (meter) meter.setNodeState(cc, "unreached", "ABORTED");
      paintNodeCard(cc);
    }
    if (state.runStage === 0) setOriginLabel("LOCAL BASELINE", "idle");
    updateTunnelCount();
  }

  function originText(stage) {
    return stage === 0 ? "LOCAL BASELINE · RUNNING…" : ORIGIN_IDLE;
  }

  function setOriginLabel(text, cls) {
    state.originLabel = text;
    if (globe) globe.setOrigin(text, cls);
  }

  function beginRun({ query, stage, countries, demo }) {
    state.streaming = true;
    runMarkers.runStart = performance.now();
    runMarkers.synthStart = null;
    runMarkers.synthComplete = null;
    runMarkers.runComplete = null;
    state.runQuery = query;
    state.runStage = stage;
    state.runId = null;
    state.runCountries = countries.slice();
    state.runView = true;
    state.aborted = false;
    state.tldr = null;
    state.regions.clear();
    state.tunnels.clear();
    state.visualComparison = null;
    // Inspector panels, SSE log, reasoning trace and gallery always reflect
    // ONLY the current run — zero cross-run clutter on camera.
    state.insp = { oxylabs: [], markdown: [], baseline: [], llm: [] };
    state.sseLog = [];
    state.reasoning = null;
    state.shots = [];
    state.inspFilter = null;
    setRunButton(true);
    closeSearch();

    // globe: fresh tunnels for this run
    if (globe) {
      globe.clearRun();
      globe.setSelected(state.selected);
      for (const cc of countries) {
        if (!state.meta.get(cc)) continue;
        if (stage === 0) globe.setRun(cc, { cls: "unreached", text: "NO GEO-PROXY" });
        else globe.setRun(cc, { cls: "armed", text: "QUEUED" });
      }
      globe.setRunning(true);
    }
    setOriginLabel(originText(stage), stage === 0 ? "active" : "idle");

    // reactor: one node per vantage point of this run
    resetMeter();
    const nodes = stage === 0 ? ["LOCAL"] : countries.slice();
    meter.setNodes(nodes);
    for (const code of nodes) meter.setNodeState(code, "pending", stage === 0 ? "FETCHING" : "QUEUED");
    state.latticeCodes = nodes;
    renderMatrix(nodes, null);
    renderDrift(nodes, null);

    // panels
    renderNodeList();
    clearGrid("Waiting for the model to compare results…");
    const proofEmpty = $("#proof-empty");
    if (proofEmpty) proofEmpty.textContent = stage === 3
      ? "Capturing full-resolution localized screenshots…"
      : "Stage 3 armed — full-resolution localized screenshots appear here after a Vision run.";

    setPhase("fetch");
    setHud({
      op: "OPENING…",
      query,
      proto: `STAGE ${stage} · ${(STAGE_LABELS[stage] || "").toUpperCase()}`,
      uplink: stage === 0 ? "LOCAL · NO PROXY" : `OXYLABS WEB API · ${demo ? "SIMULATED" : "LIVE"}`,
    });
    $("#hud-last").textContent = "—";
    updateTunnelCount();
    startTimer();
    scopeKick(1.2);
    banner(stage === 0 ? "LOCAL BASELINE" : `${countries.length} EXIT NODE${countries.length === 1 ? "" : "S"}`,
      stage === 0 ? "UNPROXIED FETCH" : "TUNNELS OPENING", "yellow", 1500);
    wire("sys", `diff --query "${query}" --stage ${stage} --nodes ${countries.join(",")} --${demo ? "demo" : "live"}`);

    setRunMeta("live", `${query} · STAGE ${stage} · ${countries.join(" ")} · ${demo ? "DEMO" : "LIVE"}`);
    $("#foot-run").textContent = `query "${query}" · stage ${stage} · ${countries.join(",")}`;
  }

  /* ------------------------------------------------------------------ */
  /* SSE event dispatch                                                  */
  /* ------------------------------------------------------------------ */
  function handleEvent(name, data) {
    if (data.run_id && state.runId && data.run_id !== state.runId) return; // stale run
    logSSE(name, data);
    switch (name) {
      case "run_started": return onRunStarted(data);
      case "region_status": return onRegionStatus(data);
      case "inspector_event": return onInspectorEvent(data);
      case "api_counter": return onApiCounter(data);
      case "screenshot_ready": return onScreenshotReady(data);
      case "synthesis_started": return onSynthesisStarted(data);
      case "synthesis_complete": return onSynthesisComplete(data);
      case "run_complete": return onRunComplete(data);
      case "run_error": return onRunError(data);
      default: return undefined;
    }
  }

  function onRunStarted(data) {
    state.runId = data.run_id;
    state.runStage = data.stage;
    $("#synth-model-name").textContent = data.model || "Qwen4";
    setRunMeta("live", `${data.query} · STAGE ${data.stage} · ${data.countries.join(" ")} · ${data.demo_mode ? "DEMO" : "LIVE"}`);
    setHud({ op: String(data.run_id || "—").toUpperCase() });
    // Origin caption is always reset cleanly at the start of every run.
    setOriginLabel(originText(data.stage), data.stage === 0 ? "active" : "idle");
  }

  function regionLabel(data) {
    const status = data.status;
    if (status === "SCRAPING_MD") return "SCRAPING MD";
    if (status === "CAPTURING_VISUAL") return "CAPTURING";
    if (status === "DONE") return `${data.http_status ?? 200} OK · ${fmtLatency(data.latency_ms)}`;
    if (status === "PARTIAL") return "SEARCH OK · PARTIAL";
    if (status === "BLOCKED") return `${data.http_status ?? 403} BLOCKED`;
    if (status === "ERROR") return `${data.http_status ? `${data.http_status} ` : ""}ERROR`;
    return status;
  }

  function onRegionStatus(data) {
    const cc = data.country;
    state.regions.set(cc, data);
    const status = data.status;
    const cls = statusCls(status);

    if (cc === "LOCAL") {
      const done = status === "DONE";
      setOriginLabel(done ? `LOCAL BASELINE ✓ ${data.result_count ?? ""} results` : "LOCAL BASELINE · RUNNING…",
        done ? "done" : cls === "blocked" ? "blocked" : "active");
      meter.setNodeState("LOCAL", cls === "armed" ? "pending" : cls, status === "DONE" ? "DONE" : status);
      paintNodeCard("LOCAL");
      updateRegionCard(cc, data);
      return;
    }

    if (globe) globe.setRun(cc, { cls, text: regionLabel(data) });
    meter.setNodeState(cc, cls === "armed" ? "pending" : cls,
      status === "DONE" ? "200 OK" : status === "SCRAPING_MD" ? "SCRAPING" : status === "CAPTURING_VISUAL" ? "CAPTURING" : status);
    paintNodeCard(cc);
    updateTunnelCount();
    updateRegionCard(cc, data);
  }

  function onApiCounter(data) {
    state.counter.real = data.oxylabs_real_calls ?? state.counter.real;
    state.counter.sim = data.oxylabs_simulated_calls ?? state.counter.sim;
    renderCounter();
    bumpCounter();
  }

  function onInspectorEvent(data) {
    const kind = data.kind || "other";
    if (kind === "oxylabs") state.insp.oxylabs.push(data);
    else if (kind === "markdown_stats" || kind === "raw_html_probe") state.insp.markdown.push(data);
    else if (kind === "baseline") state.insp.baseline.push(data);
    else if (kind === "llm") state.insp.llm.push(data);

    // live tunnel telemetry for the node cards + HUD
    const cc = (data.request && data.request.location) || data.country || (kind === "baseline" ? "LOCAL" : null);
    if (cc && (kind === "oxylabs" || kind === "baseline")) {
      const t = state.tunnels.get(cc) || { calls: 0 };
      t.calls += 1;
      if (data.endpoint) t.endpoint = data.endpoint;
      if (data.request_id) t.request_id = data.request_id;
      t.http_status = data.http_status;
      t.latency_ms = data.latency_ms;
      state.tunnels.set(cc, t);
      paintNodeCard(cc);
    }
    if (data.endpoint) {
      $("#hud-last").textContent = `${data.endpoint}${cc ? ` → ${cc}` : ""}${data.http_status ? ` · ${data.http_status}` : ""}`;
    }
    updateInspectBadge();
    renderInspectorTab(state.inspectTab);
  }

  function onScreenshotReady(data) {
    state.shots.push({ ...data, capturedAt: Date.now() });
    renderProofStrip();
    updateProofVisibility();
  }

  function onSynthesisStarted(data) {
    runMarkers.synthStart = performance.now();
    $("#synth-idle").hidden = true;
    $("#synth-busy").hidden = false;
    $("#synth-error").hidden = true;
    $("#synth-model-name").textContent = data.model || "Qwen4";
    const pill = $("#meter-band");
    pill.className = "meter-band band-synth";
    pill.textContent = "SYNTHESIZING…";
    $("#meter-mini").textContent = "SYNTHESIZING…";

    meter.setSynth(true);
    if (globe) globe.setSynth(true);
    setPhase("synth");
    // readout "computing" glyphs — deliberately not digits
    stopSynthSpin();
    $("#meter-value").className = "meter-value is-synth";
    $("#meter-num").textContent = "▚▞";
    if (!REDUCE) {
      const frames = ["▚▞", "▞▚", "▙▟", "▟▙"];
      let i = 0;
      synthSpin = setInterval(() => { $("#meter-num").textContent = frames[i++ % frames.length]; }, 110);
    }
    banner("PAYLOADS INBOUND", `SYNTHESIZING · ${String(data.model || "QWEN4").toUpperCase()}`, "violet", 1900);
    followToMeter();
  }

  function onSynthesisComplete(data) {
    runMarkers.synthComplete = performance.now();
    const diff = data.reality_diff || {};
    state.visualComparison = diff.visual_comparison || null;

    // meter + lattice
    stopSynthSpin();
    if (globe) globe.setSynth(false);
    const band = diff.divergence_band || "regional_shift";
    const score = clamp(Number(diff.divergence_score ?? 0), 0, 100);
    state.score = score;
    state.hasResult = true;
    meterLive = true;
    $("#meter-value").className = "meter-value";
    $("#meter-pct").hidden = false;

    // fold any off-list region code the model emitted back onto a lattice node
    const codes = meter.codes();
    const normalized = { ...diff, per_region: (diff.per_region || []).map((r) => ({ ...r, country_code: normalizeRegionCode(r) })) };
    const lattice = window.GRDMeter.computeLattice(normalized, codes);
    state.lattice = lattice;
    state.latticeCodes = codes;
    setBand(band);
    meter.setResult({ score, band, lattice });
    renderMatrix(codes, lattice);
    renderDrift(codes, lattice);
    state.tldr = window.GRDVoice ? window.GRDVoice.buildTldr({
      score, band, codes, lattice, diff,
      nameOf: (c) => (c === "LOCAL" ? "the local baseline" : (state.meta.get(c)?.name || c)),
      answered: codes.filter((c) => ["DONE", "PARTIAL"].includes(state.regions.get(c)?.status)).length,
      total: codes.length,
    }) : null;
    banner(`DIVERGENCE ${Math.round(score)}%`, BAND_LABELS[band] || "RESULT",
      band === "consensus" ? "green" : band === "major_split" ? "red" : "yellow", 2400);

    // synthesis state + summary
    $("#synth-busy").hidden = true;
    $("#synth-idle").hidden = true;
    const summary = $("#exec-summary");
    summary.hidden = false;
    summary.textContent = diff.executive_summary || "—";

    // meta chips
    const chips = $("#synth-meta");
    chips.hidden = false;
    chips.textContent = "";
    const chip = (label, value, cls = "") =>
      el("span", { class: `chip ${cls}` }, [el("span", { text: label + " " }), el("b", { text: String(value) })]);
    chips.append(
      chip("MODEL", data.model || "—", "chip-cyan"),
      chip("EFFORT", data.reasoning_effort || "—"),
      chip("SYNTH", fmtLatency(data.latency_ms), "chip-emerald"),
      chip("STAGE", state.runStage ?? "—"),
      chip("MODE", data.demo_mode_label || (state.demoMode ? "DEMO" : "LIVE"), state.demoMode ? "chip-amber" : "chip-emerald"),
      chip("RUN", state.runId || "—"),
    );
    if (data.mock) chips.append(chip("SYNTHESIS", "deterministic fixture", "chip-violet"));
    if (state.runStage === 3 && diff.visual_comparison) {
      const n = (diff.visual_comparison.per_region || []).length;
      chips.append(chip("VISION CALLOUTS", n, "chip-violet"));
    }

    // warnings
    const warnBox = $("#synth-warnings");
    warnBox.textContent = "";
    for (const w of data.warnings || diff.warnings || []) warnBox.append(el("div", { class: "warn-item", text: w }));

    // grid + proof
    renderGrid(diff);
    renderProofStrip();

    // reasoning trace
    if (data.reasoning_content) {
      state.reasoning = {
        content: data.reasoning_content,
        model: data.model, effort: data.reasoning_effort,
        latency_ms: data.latency_ms, run_id: state.runId,
      };
    }
    updateInspectBadge();
    renderInspectorTab(state.inspectTab);
  }

  function onRunComplete(data) {
    runMarkers.runComplete = performance.now();
    state.streaming = false;
    setRunButton(false);
    if (state.es) { state.es.close(); state.es = null; }
    setRunMeta("done", `RUN COMPLETE · ${fmtLatency(data.duration_ms)} · ${data.oxylabs_real_calls} real / ${data.oxylabs_simulated_calls} demo calls`);
    if (state.runStage === 0) {
      const local = state.regions.get("LOCAL");
      const ok = local && local.status === "DONE";
      setOriginLabel(ok ? `LOCAL BASELINE ✓ ${local.result_count ?? ""} results` : "LOCAL BASELINE", ok ? "done" : "idle");
    } else {
      setOriginLabel(ORIGIN_IDLE, "idle");
    }
    stopTimer(data.duration_ms);
    stopSynthSpin();
    if (globe) globe.setRunning(false);
    if (meter) meter.setSynth(false);
    setPhase("done");
    updateTunnelCount();
    toast(`Run complete in ${fmtLatency(data.duration_ms)} — ${data.oxylabs_real_calls} real / ${data.oxylabs_simulated_calls} simulated Oxylabs calls.`, "ok", 5200);
    if (voice) voice.runFinished({ ok: true, text: state.tldr || "Run complete, but no synthesis came back." });
  }

  function onRunError(data) {
    state.streaming = false;
    setRunButton(false);
    if (state.es) { state.es.close(); state.es = null; }
    setRunMeta("err", `RUN ERROR · ${data.error || "error"}`);
    const errBox = $("#synth-error");
    errBox.hidden = false;
    errBox.textContent = `Run failed: ${data.detail || data.error || "unknown error"}`;
    $("#synth-busy").hidden = true;
    stopTimer();
    stopSynthSpin();
    if (!state.hasResult) { $("#meter-num").textContent = "––"; $("#meter-value").className = "meter-value is-idle"; }
    if (globe) globe.setRunning(false);
    if (meter) meter.setSynth(false);
    markInFlightAborted();
    setPhase("error");
    banner("RUN ERROR", "SIGNAL LOST", "red", 2200);
    toast(`Run error: ${data.error || "unknown"}`, "err", 6000);
    if (voice) voice.runFinished({ ok: false, text: `The run failed. ${String(data.error || "").replace(/_/g, " ")}`.trim() });
  }

  /* ------------------------------------------------------------------ */
  /* SSE log (inspector tab 3 + wire log)                                */
  /* ------------------------------------------------------------------ */
  function eventBrief(name, data) {
    switch (name) {
      case "run_started": return `stage ${data.stage} · ${(data.countries || []).join(",")} · ${data.demo_mode ? "demo" : "live"}`;
      case "region_status": return `${data.country} → ${data.status}${data.http_status ? ` (${data.http_status})` : ""}${data.latency_ms != null ? ` · ${fmtLatency(data.latency_ms)}` : ""}`;
      case "inspector_event": return `${data.kind} · ${data.endpoint || ""}${data.request && data.request.location ? ` · ${data.request.location}` : ""}${data.http_status ? ` · ${data.http_status}` : ""}`;
      case "api_counter": return `real ${data.oxylabs_real_calls} · demo ${data.oxylabs_simulated_calls}`;
      case "screenshot_ready": return `${data.country} · ${data.width}×${data.height} · ${fmtBytes(data.bytes)}`;
      case "synthesis_started": return `${data.model}${data.images ? ` · ${data.images} images` : ""}`;
      case "synthesis_complete": return `divergence ${data.reality_diff?.divergence_score ?? "?"}% · ${fmtLatency(data.latency_ms)}`;
      case "run_complete": return `${fmtLatency(data.duration_ms)}`;
      case "run_error": return `${data.error}`;
      default: return "";
    }
  }

  function logSSE(name, data) {
    state.sseLog.push({ t: nowStamp(), name, data });
    if (state.sseLog.length > 500) state.sseLog.splice(0, state.sseLog.length - 500);
    const bad = name === "run_error" || (name === "region_status" && BAD_STATUSES.has(data.status));
    const good = name === "run_complete" || name === "synthesis_complete" || (name === "region_status" && data.status === "DONE");
    wire(name, eventBrief(name, data), bad ? "err" : good ? "ok" : "");
    scopeKick(name === "api_counter" ? 0.25 : 0.7);
    updateInspectBadge();
    if (state.inspectTab === "sse") renderSSETab(true);
    else updateTabCounts();
  }

  /* ------------------------------------------------------------------ */
  /* three-column grid                                                   */
  /* ------------------------------------------------------------------ */
  function clearGrid(pendingText) {
    for (const id of ["consensus-list", "blindspot-list", "region-list"]) {
      const box = $("#" + id);
      box.textContent = "";
      box.append(el("div", { class: "empty-state", text: pendingText }));
    }
    $("#count-consensus").textContent = "";
    $("#count-blindspots").textContent = "";
    $("#count-regions").textContent = "";
  }

  function badgeRow(codes, cls = "") {
    const wrap = el("div", { class: "card-foot" });
    for (const cc of codes || []) {
      wrap.append(el("span", {
        class: `cc-badge ${cls}`, text: cc === "LOCAL" ? "LOC" : cc,
        title: cc === "LOCAL" ? "Local unlocalized vantage point" : (state.meta.get(cc)?.name || cc),
      }));
    }
    return wrap;
  }

  function linkRow(urls) {
    const wrap = el("div", { class: "card-foot" });
    for (const u of (urls || []).slice(0, 4)) {
      wrap.append(el("a", {
        class: "src-link", href: u, target: "_blank", rel: "noopener noreferrer",
        text: safeDomain(u), title: u,
      }));
    }
    return wrap;
  }

  function renderGrid(diff) {
    /* -- global consensus -- */
    const consBox = $("#consensus-list");
    consBox.textContent = "";
    const consensus = diff.global_consensus || [];
    $("#count-consensus").textContent = consensus.length ? `${consensus.length} points` : "";
    if (!consensus.length) {
      consBox.append(el("div", { class: "empty-state", text: "No cross-region consensus points surfaced for this query." }));
    }
    for (const item of consensus) {
      consBox.append(el("div", { class: "intel-card" }, [
        el("p", { class: "card-point", text: item.point || "—" }),
        badgeRow(item.supporting_regions),
        linkRow(item.evidence_urls),
      ]));
    }

    /* -- regional blind spots -- */
    const bsBox = $("#blindspot-list");
    bsBox.textContent = "";
    const spots = diff.regional_blind_spots || [];
    $("#count-blindspots").textContent = spots.length ? `${spots.length} spots` : "";
    if (!spots.length) {
      bsBox.append(el("div", { class: "empty-state", text: "No regional blind spots detected — reality looks remarkably aligned here." }));
    }
    for (const spot of spots) {
      const card = el("div", { class: "intel-card" }, [
        el("p", { class: "card-point", text: spot.point || "—" }),
      ]);
      if (spot.why_it_matters) card.append(el("p", { class: "why-matters", text: spot.why_it_matters }));
      card.append(badgeRow(spot.regions, "amber"));
      card.append(linkRow(spot.source_urls));
      bsBox.append(card);
    }

    /* -- per-region breakdown -- */
    renderRegionCards(diff.per_region || [], diff);
  }

  function sentimentClass(s) {
    return ["positive", "mixed", "skeptical", "negative", "blocked"].includes(s) ? s : "pending";
  }

  // Defensive: some model runs emit a slightly-off code for the stage-0 local
  // vantage point (e.g. "LO"). Fold anything local-named back onto "LOCAL" so
  // the live status card and the synthesized analysis merge into one card.
  function normalizeRegionCode(region) {
    const code = String(region.country_code || "?").toUpperCase();
    if (code === "LOCAL") return code;
    if (!state.meta.has(code) && /local/i.test(region.country_name || "")) return "LOCAL";
    return code;
  }

  function ensureRegionCard(code) {
    const box = $("#region-list");
    const existing = box.querySelector(`[data-region="${code}"]`);
    if (existing) return existing;
    // drop the empty-state placeholder on first real card
    const ph = box.querySelector(".empty-state");
    if (ph) ph.remove();
    const meta = state.meta.get(code);
    const isLocal = code === "LOCAL";
    const card = el("div", { class: "region-card", dataset: { region: code } }, [
      (() => {
        const head = el("header", {});
        head.append(el("span", { class: `country-badge${isLocal ? " local" : ""}`, text: isLocal ? "LOC" : code }));
        head.append(el("span", { class: "r-name", text: isLocal ? "Local Baseline" : (meta?.name || code) }));
        if (!isLocal && meta) head.append(el("span", { class: "r-city", text: meta.city }));
        head.append(el("span", { class: "sentiment pending", text: "QUEUED" }));
        return head;
      })(),
      el("div", { class: "r-statusline mono" }),
    ]);
    box.append(card);
    $("#count-regions").textContent = `${box.querySelectorAll(".region-card").length} regions`;
    return card;
  }

  function updateRegionCard(code, statusData) {
    if (!state.streaming && !state.regions.has(code)) return;
    const card = ensureRegionCard(code);
    const head = card.querySelector("header");
    const sentiment = head.querySelector(".sentiment");
    const status = statusData.status;
    sentiment.className = "sentiment " + (
      status === "DONE" || status === "PARTIAL" ? "mixed"
        : BAD_STATUSES.has(status) ? "blocked" : "pending");
    sentiment.textContent = status === "DONE" ? "DONE" : status;

    const line = card.querySelector(".r-statusline");
    line.textContent = "";
    const phase = statusData.phase ? `[${statusData.phase}] ` : "";
    if (status === "DONE") {
      line.append(el("span", { class: "ok", text: `✓ ${statusData.http_status ?? 200} OK` }));
      line.append(document.createTextNode(` · ${fmtLatency(statusData.latency_ms)} · ${phase}${statusData.result_count != null ? `${statusData.result_count} results` : ""}`));
      if (statusData.detail) line.append(document.createTextNode(` · ${statusData.detail}`));
    } else if (status === "PARTIAL") {
      line.append(el("span", { class: "warn", text: `◐ PARTIAL${statusData.http_status ? ` (scrape ${statusData.http_status})` : ""}` }));
      if (statusData.detail) line.append(document.createTextNode(` · ${statusData.detail}`));
    } else if (BAD_STATUSES.has(status)) {
      line.append(el("span", { class: "bad", text: `✗ ${status}${statusData.http_status ? ` (${statusData.http_status})` : ""}` }));
      if (statusData.detail) line.append(document.createTextNode(` · ${statusData.detail}`));
    } else {
      line.textContent = `${phase}${status}${statusData.detail ? ` · ${String(statusData.detail).slice(0, 90)}` : ""}`;
    }
  }

  function renderRegionCards(perRegion, diff) {
    const box = $("#region-list");
    // live cards already exist for the run's countries; enrich or append.
    for (const region of perRegion) {
      const code = normalizeRegionCode(region);
      const card = ensureRegionCard(code);
      const head = card.querySelector("header");
      const sentiment = head.querySelector(".sentiment");
      sentiment.className = `sentiment ${sentimentClass(region.sentiment)}`;
      sentiment.textContent = String(region.sentiment || "mixed").toUpperCase();
      if (!head.querySelector(".r-name").textContent.trim() || head.querySelector(".r-name").textContent === code) {
        head.querySelector(".r-name").textContent = region.country_name || code;
      }

      // status line -> concise 1-line headline framing
      const line = card.querySelector(".r-statusline");
      line.textContent = "";
      line.append(el("span", {
        class: region.sentiment === "blocked" ? "bad" : "ok",
        text: region.headline_framing ? `“${region.headline_framing}”` : "—",
        title: region.headline_framing || "",
      }));

      // Compact scannable summary (always visible): 2 takeaway bullets +
      // key price/entity pills — keeps all 5 regions above the fold.
      let summary = card.querySelector(".r-summary");
      if (!summary) {
        summary = el("div", { class: "r-summary" });
        const existing = card.querySelector(".r-details");
        if (existing) card.insertBefore(summary, existing);
        else card.append(summary);
      }
      summary.textContent = "";
      const takes = region.translated_takeaways || [];
      if (takes.length) {
        const ul = el("ul", { class: "r-take" });
        for (const t of takes.slice(0, 2)) ul.append(el("li", { text: t, title: t }));
        summary.append(ul);
      }
      const pillWrap = el("div", { class: "r-pills" });
      for (const p of (region.prices_or_specs || []).slice(0, 3)) {
        pillWrap.append(el("span", { class: "r-pill price", text: p, title: p }));
      }
      for (const e of (region.key_entities || []).slice(0, 2)) {
        pillWrap.append(el("span", { class: "r-pill", text: e, title: e }));
      }
      if (pillWrap.children.length) summary.append(pillWrap);

      // Heavy structured data + links live behind a collapsed toggle.
      let details = card.querySelector(".r-details");
      if (!details) {
        details = el("details", { class: "r-details" });
        card.append(details);
      }
      details.textContent = "";
      details.append(el("summary", { text: "SHOW AI-PARSED JSON & SOURCES" }));
      details.open = false;

      const section = el("div", { class: "r-section" });
      if (takes.length) {
        section.append(el("h4", { text: "TRANSLATED TAKEAWAYS" }));
        const ul = el("ul", {});
        for (const t of takes) ul.append(el("li", { text: t }));
        section.append(ul);
      }
      if ((region.key_entities || []).length) {
        section.append(el("h4", { text: "KEY ENTITIES" }));
        const chips = el("div", { class: "r-chips" });
        for (const e of region.key_entities) chips.append(el("span", { class: "r-chip", text: e }));
        section.append(chips);
      }
      if ((region.prices_or_specs || []).length) {
        section.append(el("h4", { text: "PRICES / SPECS" }));
        const ul = el("ul", {});
        for (const p of region.prices_or_specs) ul.append(el("li", { class: "mono", text: p }));
        section.append(ul);
      }
      if (region.ai_parsed_fields && Object.keys(region.ai_parsed_fields).length) {
        section.append(el("h4", { text: "OXYLABS AI-PARSED JSON (STAGE 3)" }));
        section.append(jsonBlock(region.ai_parsed_fields));
      }
      if ((region.sources || []).length) {
        section.append(el("h4", { text: "SOURCES" }));
        const ul = el("ul", {});
        for (const s of region.sources.slice(0, 6)) {
          const url = s.url || s.link || "";
          const li = el("li", {});
          if (url) li.append(el("a", { class: "src-link", href: url, target: "_blank", rel: "noopener noreferrer", text: s.title || safeDomain(url), title: url }));
          else li.append(document.createTextNode(s.title || "—"));
          ul.append(li);
        }
        section.append(ul);
      }
      details.append(section);
    }

    // any run country that never made it into per_region keeps its live card.
    $("#count-regions").textContent = `${box.querySelectorAll(".region-card").length} regions`;
  }

  /* ------------------------------------------------------------------ */
  /* visual proof strip + lightbox                                       */
  /* ------------------------------------------------------------------ */
  function updateProofVisibility() {
    const show = state.stage === 3 || state.shots.length > 0;
    $("#proof-panel").hidden = !show;
  }

  function calloutFor(code) {
    const vc = state.visualComparison;
    if (vc && Array.isArray(vc.per_region)) {
      const hit = vc.per_region.find((c) => c.country_code === code);
      if (hit) {
        const parts = [hit.layout, hit.brands_products, hit.pricing_currency, hit.localization, hit.tone]
          .filter(Boolean);
        if (parts.length) return parts.join(" · ");
      }
    }
    const shot = state.shots.filter((s) => s.country === code).pop();
    if (shot && shot.ai_parsed && typeof shot.ai_parsed === "object") {
      return shot.ai_parsed.headline || shot.ai_parsed.core_claim || "";
    }
    return "";
  }

  // Deterministic tile order = selected country order (US, DE, JP, AU, BR…),
  // never the random SSE completion arrival order.
  function orderedShots() {
    const order = (state.config && state.config.supported_countries) || [];
    const rank = (c) => {
      const i = order.indexOf(c);
      return i < 0 ? 99 : i;
    };
    return [...state.shots].sort((a, b) => rank(a.country) - rank(b.country));
  }

  function renderProofStrip() {
    const track = $("#proof-track");
    track.textContent = "";
    const shots = orderedShots();
    $("#proof-count").textContent = shots.length ? `${shots.length} screenshots` : "";

    // overall banner
    const overallBox = $("#proof-overall");
    if (state.visualComparison && state.visualComparison.overall) {
      overallBox.hidden = false;
      $("#proof-overall-text").textContent = state.visualComparison.overall;
    } else {
      overallBox.hidden = true;
    }

    if (!shots.length) {
      track.append(el("div", { class: "empty-state", id: "proof-empty", text: "Stage 3 armed — full-resolution localized screenshots appear here after a Vision run." }));
      return;
    }

    shots.forEach((shot, idx) => {
      const meta = state.meta.get(shot.country) || {};
      const tile = el("figure", {
        class: "proof-tile", dataset: { idx: String(idx) },
        title: "Open full-resolution lightbox",
        onclick: () => openLightbox(idx),
      }, [
        (() => {
          const frame = el("div", { class: "shot-frame" });
          const img = el("img", { src: shot.image_url, alt: `Localized screenshot — ${shot.country_name || shot.country}`, loading: "lazy" });
          img.addEventListener("error", () => { img.alt = "screenshot unavailable"; });
          frame.append(img);
          return frame;
        })(),
        el("div", { class: "tile-meta" }, [
          // DEMO indicator lives in the card footer metadata bar — never over
          // the mockup's own top-left brand wordmark.
          el("div", { class: "tile-badges" }, [
            el("span", { class: "country-badge", text: shot.country }),
            shot.demo ? el("span", { class: "demo-chip", text: "DEMO" }) : null,
          ]),
          el("div", { class: "tile-line1" }, [
            el("span", { class: "tile-domain", text: `${meta.city ? meta.city + " · " : ""}${safeDomain(shot.url || shot.source_url || "")}` }),
            el("span", { class: "tile-res", text: `${shot.width}×${shot.height} ${(shot.content_type || "image/png").includes("jpeg") ? "JPEG" : "PNG"} · ${fmtBytes(shot.bytes)}` }),
          ]),
          el("div", { class: "tile-callout", text: calloutFor(shot.country) || "Awaiting visual analysis…" }),
        ]),
      ]);
      track.append(tile);
    });
  }

  function openLightbox(idx) {
    const shots = orderedShots();
    if (!shots.length) return;
    state.lbIndex = clamp(idx, 0, shots.length - 1);
    const shot = shots[state.lbIndex];
    const meta = state.meta.get(shot.country) || {};

    $("#lb-badge").textContent = shot.country;
    $("#lb-title").textContent = `${shot.country_name || meta.name || shot.country}${meta.city ? " · " + meta.city : ""} · ${safeDomain(shot.url || "")}`;
    const img = $("#lb-img");
    img.src = shot.image_url;
    $("#lb-meta").textContent =
      `${shot.width}×${shot.height} ${(shot.content_type || "").includes("jpeg") ? "JPEG" : "PNG"} · ${fmtBytes(shot.bytes)} · run ${shot.run_id} · ${shots.length ? state.lbIndex + 1 : 0}/${shots.length}`;
    const src = $("#lb-source");
    src.href = shot.url || "#";
    src.textContent = `Source: ${safeDomain(shot.url || "")} ↗`;
    src.style.display = shot.url ? "" : "none";

    // side panel: AI-parsed fields + visual callout
    const side = $("#lb-side");
    side.textContent = "";
    if (shot.ai_parsed && typeof shot.ai_parsed === "object" && Object.keys(shot.ai_parsed).length) {
      side.append(el("h4", { text: "OXYLABS AI-PARSED JSON" }));
      side.append(jsonBlock(shot.ai_parsed));
    }
    const vc = state.visualComparison;
    if (vc && Array.isArray(vc.per_region)) {
      const hit = vc.per_region.find((c) => c.country_code === shot.country);
      if (hit) {
        side.append(el("h4", { text: "QWEN4 VISUAL CALLOUT" }));
        const field = (label, value) => {
          if (!value) return null;
          return el("div", { class: "lb-field" }, [el("b", { text: label + ": " }), document.createTextNode(value)]);
        };
        for (const [label, val] of [
          ["Layout", hit.layout], ["Imagery", hit.imagery],
          ["Brands & products", hit.brands_products], ["Pricing / currency", hit.pricing_currency],
          ["Localization", hit.localization], ["Tone", hit.tone],
        ]) {
          const f = field(label, val);
          if (f) side.append(f);
        }
      }
    }

    setLightboxZoom(false);
    $("#lightbox").hidden = false;
    document.body.style.overflow = "hidden";
  }

  function closeLightbox() {
    $("#lightbox").hidden = true;
    document.body.style.overflow = "";
    state.lbIndex = -1;
  }

  function setLightboxZoom(zoomed) {
    state.lbZoomed = zoomed;
    $("#lb-stage").classList.toggle("zoomed", zoomed);
    $("#lb-zoom").textContent = zoomed ? "Zoom: 100%" : "Zoom: Fit";
  }

  function lightboxNav(delta) {
    if (state.lbIndex < 0) return;
    const n = orderedShots().length;
    openLightbox((state.lbIndex + delta + n) % n);
  }

  /* ------------------------------------------------------------------ */
  /* settings drawer                                                     */
  /* ------------------------------------------------------------------ */
  function syncSettingsFromServer(s) {
    if (!s) return;
    state.demoMode = !!s.demo_mode;
    state.oxylabsConfigured = !!s.oxylabs_configured;
    if (state.config) state.config.settings = s;
    const base = $("#set-baseurl");
    if (base) {
      base.value = s.local_llm_base_url || "";
      base.readOnly = !!s.local_llm_api_key_configured;
      base.title = base.readOnly ? "Edit LOCAL_LLM_BASE_URL in .env and restart to change this address." : "";
    }
    const model = $("#set-model");
    if (model) model.value = s.local_llm_model || "";
    const effort = $("#set-effort");
    if (effort) effort.value = s.local_llm_reasoning_effort || "low";
    updateSecretBadges();
    updateModeUI();
  }

  function updateSecretBadges() {
    const s = state.config?.settings || {};
    const ox = $("#secret-oxylabs");
    const llm = $("#secret-llm");
    if (ox) {
      ox.textContent = s.oxylabs_configured ? "configured (server-side)" : "not set";
      ox.className = `secret-state ${s.oxylabs_configured ? "configured" : "missing"}`;
    }
    if (llm) {
      llm.textContent = s.local_llm_api_key_configured ? "configured (server-side)" : "not set (optional)";
      llm.className = `secret-state ${s.local_llm_api_key_configured ? "configured" : "missing"}`;
    }
  }

  async function saveSettings() {
    const btn = $("#settings-save");
    btn.disabled = true;
    try {
      const body = {
        local_llm_base_url: $("#set-baseurl").value.trim(),
        local_llm_model: $("#set-model").value.trim(),
        local_llm_reasoning_effort: $("#set-effort").value,
        demo_mode: $("#set-demo").getAttribute("aria-checked") === "true",
      };
      const res = await fetch("/api/settings", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
      state.demoAI = body.demo_mode && $("#set-demo-ai").getAttribute("aria-checked") === "true";
      syncSettingsFromServer(data.settings);
      const ok = $("#settings-saved");
      ok.hidden = false;
      setTimeout(() => { ok.hidden = true; }, 2400);
      toast("Settings saved (secrets untouched — server-side only).", "ok");
    } catch (err) {
      toast(`Settings rejected: ${err.message}`, "err", 6000);
    } finally {
      btn.disabled = false;
    }
  }

  function renderTestCards(data) {
    const box = $("#test-cards");
    box.textContent = "";
    const llm = data.llm || {};
    const ox = data.oxylabs || {};

    const llmState = llm.status === "ok" ? "ok" : llm.status === "model_not_found" ? "warn" : "err";
    const llmCard = el("div", { class: "test-card" }, [
      el("div", { class: "tc-head" }, [
        el("span", { class: "tc-name", text: "Local LLM" }),
        el("span", { class: `tc-state ${llmState}`, text: String(llm.status || "error").toUpperCase() }),
      ]),
    ]);
    const rows = el("dl", { class: "tc-rows" });
    const row = (k, v) => { rows.append(el("dt", { text: k }), el("dd", { text: v == null ? "—" : String(v) })); };
    row("endpoint", llm.base_url);
    row("model", llm.model);
    row("model available", llm.model_available ? "yes" : "no");
    row("latency", llm.latency_ms != null ? `${llm.latency_ms} ms` : "—");
    row("models seen", llm.models_seen);
    if (llm.detail) row("detail", llm.detail);
    llmCard.append(rows);
    box.append(llmCard);

    const oxBadge = ox.status === "ok" ? "ok" : ox.status === "unconfigured" ? "warn" : "err";
    const oxCard = el("div", { class: "test-card" }, [
      el("div", { class: "tc-head" }, [
        el("span", { class: "tc-name", text: "Oxylabs Web API" }),
        el("span", { class: `tc-state ${oxBadge}`, text: String(ox.status || "error").toUpperCase() }),
      ]),
    ]);
    const oxRows = el("dl", { class: "tc-rows" });
    const orow = (k, v) => oxRows.append(el("dt", { text: k }), el("dd", { text: v == null ? "—" : String(v) }));
    orow("status", ox.status);
    if (ox.detail) orow("detail", ox.detail);
    oxCard.append(oxRows);
    box.append(oxCard);
  }

  async function resetCounter() {
    try {
      const res = await fetch("/api/session/reset-counter", { method: "POST" });
      const data = await res.json();
      state.counter.real = data.counter?.oxylabs_real_calls ?? 0;
      state.counter.sim = data.counter?.oxylabs_simulated_calls ?? 0;
      renderCounter();
      toast("Session Oxylabs counter reset.", "ok");
    } catch (err) {
      toast(`Reset failed: ${err.message}`, "err");
    }
  }

  /* ------------------------------------------------------------------ */
  /* drawers                                                             */
  /* ------------------------------------------------------------------ */
  let openDrawerName = null;

  function openDrawer(name) {
    closeDrawer(false);
    const drawer = $(name === "settings" ? "#drawer-settings" : "#drawer-inspector");
    const backdrop = $("#backdrop");
    backdrop.hidden = false;
    requestAnimationFrame(() => backdrop.classList.add("show"));
    drawer.style.display = "flex";
    requestAnimationFrame(() => requestAnimationFrame(() => drawer.classList.add("open")));
    drawer.setAttribute("aria-hidden", "false");
    openDrawerName = name;
    if (name === "inspector") renderInspectorTab(state.inspectTab);
  }

  function closeDrawer(hideBackdrop = true) {
    for (const d of [$("#drawer-settings"), $("#drawer-inspector")]) {
      if (!d.classList.contains("open")) continue;
      d.classList.remove("open");
      d.setAttribute("aria-hidden", "true");
      setTimeout(() => {
        if (!d.classList.contains("open")) d.style.display = "";
      }, 340);
    }
    if (hideBackdrop) {
      const backdrop = $("#backdrop");
      backdrop.classList.remove("show");
      setTimeout(() => { if (!openDrawerName) backdrop.hidden = true; }, 260);
    }
    openDrawerName = null;
  }

  /* ------------------------------------------------------------------ */
  /* inspector drawer                                                    */
  /* ------------------------------------------------------------------ */
  function updateInspectBadge() {
    const total = state.insp.oxylabs.length + state.insp.markdown.length +
      state.insp.baseline.length + state.insp.llm.length;
    const badge = $("#inspect-count");
    badge.hidden = total === 0;
    badge.textContent = String(total);
    updateTabCounts();
  }

  function updateTabCounts() {
    $("#tc-oxylabs").textContent = String(state.insp.oxylabs.length + state.insp.baseline.length + state.insp.llm.length);
    $("#tc-markdown").textContent = String(state.insp.markdown.length);
    $("#tc-sse").textContent = String(state.sseLog.length);
    $("#tc-reasoning").textContent = state.reasoning ? "1" : "";
  }

  function switchInspectTab(tab) {
    state.inspectTab = tab;
    document.querySelectorAll("#insp-tabs .tab").forEach((b) => {
      b.classList.toggle("active", b.dataset.tab === tab);
    });
    document.querySelectorAll(".insp-body .tab-panel").forEach((p) => {
      p.classList.toggle("active", p.id === `tab-${tab}`);
    });
    renderInspectorTab(tab);
  }

  function renderInspectorTab(tab) {
    if (tab === "oxylabs") renderOxylabsTab();
    else if (tab === "markdown") renderMarkdownTab();
    else if (tab === "sse") renderSSETab(false);
    else renderReasoningTab();
    updateTabCounts();
  }

  function statusPill(status) {
    if (status == null) return el("span", { class: "status-pill snone", text: "NO RESPONSE" });
    const s = Number(status);
    const cls = s >= 500 ? "s5xx" : s >= 400 ? "s4xx" : "s2xx";
    return el("span", { class: `status-pill ${cls}`, text: String(s) });
  }

  // Filter pills: Oxylabs | LLM | All. Defaults to "oxylabs" whenever the
  // current run produced Oxylabs calls, so clicking Inspect Payloads on camera
  // immediately shows the exact sanitized /v1/search + /v1/scrape requests.
  function effectiveInspFilter() {
    if (state.inspFilter) return state.inspFilter;
    return state.insp.oxylabs.length ? "oxylabs" : "all";
  }

  function updateInspFilterPills() {
    const active = effectiveInspFilter();
    document.querySelectorAll("#insp-filter .filter-pill").forEach((b) => {
      b.classList.toggle("active", b.dataset.filter === active);
    });
  }

  function renderOxylabsTab() {
    const box = $("#tab-oxylabs");
    box.textContent = "";
    updateInspFilterPills();
    const filter = effectiveInspFilter();
    let items;
    if (filter === "oxylabs") items = state.insp.oxylabs.slice();
    else if (filter === "llm") items = [...state.insp.llm, ...state.insp.baseline];
    else items = [...state.insp.oxylabs, ...state.insp.baseline, ...state.insp.llm];
    if (!items.length) {
      const hint = filter === "oxylabs"
        ? "No Oxylabs /v1/search or /v1/scrape payloads in the current run yet — fire a Stage 1–3 run and the sanitized Oxylabs requests appear here first."
        : "No API payloads captured yet — run a diff and watch sanitized requests stream in here.";
      box.append(el("div", { class: "empty-state", text: hint }));
      return;
    }
    for (const item of [...items].reverse()) {
      const country = item.request?.location || item.country || null;
      const card = el("div", { class: "payload-card" });
      const head = el("div", { class: "pc-head" }, [
        statusPill(item.http_status),
        el("span", { class: "pc-endpoint", text: item.endpoint || "—" }),
        country ? el("span", { class: "pc-tag country", text: country }) : null,
        el("span", { class: "pc-tag stage", text: `STAGE ${item.stage ?? "?"}` }),
        item.demo ? el("span", { class: "pc-tag demo", text: "DEMO" }) : null,
        item.fallback_attempt ? el("span", { class: "pc-tag fallback", text: `FALLBACK #${item.fallback_attempt}` }) : null,
        item.fallback_next ? el("span", { class: "pc-tag fallback", text: "TRYING NEXT URL" }) : null,
        item.skipped_top_reason ? el("span", { class: "pc-tag diverse", text: String(item.skipped_top_reason).replace(/_/g, " ").toUpperCase() }) : null,
        item.kind === "baseline" ? el("span", { class: "pc-tag", text: "LOCAL" }) : null,
        item.kind === "llm" ? el("span", { class: "pc-tag", text: "LLM" }) : null,
        el("span", { class: "pc-latency", text: item.latency_ms != null ? fmtLatency(item.latency_ms) : "" }),
      ]);
      card.append(head);

      const body = el("div", { class: "pc-body" });
      body.append(el("div", { class: "pc-authline" }, [
        document.createTextNode("Authorization: "),
        el("b", { text: "Bearer [REDACTED]" }),
        document.createTextNode("  ·  sanitized server-side"),
      ]));
      if (item.request) body.append(jsonBlock(item.request));
      if (item.error) body.append(jsonBlock(item.error));
      const metaBits = [];
      if (item.request_id) metaBits.push(`request_id: ${item.request_id}`);
      if (item.http_status != null) metaBits.push(`http: ${item.http_status}`);
      if (item.latency_ms != null) metaBits.push(`latency: ${item.latency_ms}ms`);
      if (item.cached) metaBits.push("cached");
      if (item.result_count != null) metaBits.push(`results: ${item.result_count}`);
      if (item.markdown_bytes != null) metaBits.push(`markdown: ${fmtBytes(item.markdown_bytes)}`);
      if (item.screenshot_bytes != null) metaBits.push(`screenshot: ${fmtBytes(item.screenshot_bytes)}`);
      if (item.blocked_fetches != null) metaBits.push(`blocked fetches: ${item.blocked_fetches}`);
      if (item.js_shell_fetches != null) metaBits.push(`js shells: ${item.js_shell_fetches}`);
      if (item.search_position != null) metaBits.push(`search rank: #${item.search_position}`);
      if (Array.isArray(item.selection_reasons) && item.selection_reasons.length) {
        metaBits.push(`pick: ${item.selection_reasons.join(", ")}`);
      }
      if (item.note) metaBits.push(item.note);
      if (metaBits.length) body.append(el("div", { class: "pc-meta", text: metaBits.join("  ·  ") }));
      card.append(body);
      box.append(card);
    }
  }

  function renderMarkdownTab() {
    const box = $("#tab-markdown");
    box.textContent = "";
    const stats = state.insp.markdown.filter((m) => m.kind === "markdown_stats");
    const probes = state.insp.markdown.filter((m) => m.kind === "raw_html_probe");
    if (!stats.length && !probes.length) {
      box.append(el("div", { class: "empty-state", text: "Stage 2 (Deep Markdown) not run yet — raw-HTML vs clean-Markdown byte savings will appear here." }));
      return;
    }
    for (const probe of probes) {
      const dom = safeDomain(probe.url);
      const s = probe.status;
      // Always print the ACTUAL HTTP status cleanly — never label a 404 as
      // "403 BLOCKED", never guess a status the probe did not return.
      let text;
      let ok = false;
      if (s === 403) text = `403 BLOCKED — direct HTML probe denied (403) for ${dom} — geo-proxy required`;
      else if (s === 429) text = `429 RATE LIMITED — direct HTML probe throttled (429) for ${dom}`;
      else if (s === 404) text = `404 NOT FOUND — direct HTML probe got 404 for ${dom}`;
      else if (s != null && s >= 500) text = `${s} SERVER ERROR — direct HTML probe denied (${s}) for ${dom}`;
      else if (s != null && s >= 400) text = `${s} ERROR — direct HTML probe denied (${s}) for ${dom}`;
      else if (s == null) text = `WAF / BOT-WALLED — direct HTML probe failed (${probe.error || "no response"}) for ${dom}`;
      else if (probe.blocked) text = `WAF / BOT-WALLED — direct HTML probe denied for ${dom} — geo-proxy required`;
      else { text = `direct probe ok · ${dom} · ${fmtBytes(probe.html_bytes)}`; ok = true; }
      box.append(el("div", { class: ok ? "md-ok" : "md-blocked", text }));
    }
    for (const stat of [...stats].reverse()) {
      const group = el("div", { class: "md-group" });
      group.append(el("div", { class: "md-group-title" }, [
        el("span", { class: "cc-badge amber", text: stat.country || "??" }),
        document.createTextNode(`HTML → Markdown savings · ${stat.documents?.length || 0} document(s)`),
      ]));
      const docs = stat.documents || [];
      const maxBytes = Math.max(1, ...docs.map((d) => Math.max(d.html_bytes || 0, d.markdown_bytes || 0)));
      for (const doc of docs) {
        const docEl = el("div", { class: "md-doc" }, [
          el("div", { class: "md-url", text: doc.url || "—", title: doc.url || "" }),
        ]);
        if (doc.html_bytes) {
          docEl.append(barRow("RAW HTML", doc.html_bytes, maxBytes, "html"));
        } else {
          docEl.append(el("div", { class: "md-blocked", text: "RAW HTML UNAVAILABLE — direct probe bot-walled / no bytes; Oxylabs markdown still delivered" }));
        }
        docEl.append(barRow("CLEAN MARKDOWN", doc.markdown_bytes, maxBytes, "md"));
        if (doc.reduction_pct != null) {
          docEl.append(el("div", { class: "md-reduction", text: `▼ ${doc.reduction_pct}% bytes removed → fewer tokens for the model` }));
        }
        group.append(docEl);
      }
      box.append(group);
    }
  }

  function barRow(label, bytes, maxBytes, cls) {
    const pct = clamp((bytes / maxBytes) * 100, 1.5, 100);
    return el("div", { class: "md-bar-row" }, [
      el("span", { class: "md-bar-label", text: label }),
      el("div", { class: "md-bar-track" }, [
        el("div", { class: `md-bar ${cls}`, style: `width:${pct}%` }),
      ]),
      el("span", { class: "md-bar-value", text: fmtBytes(bytes) }),
    ]);
  }

  function renderSSETab(autoScroll) {
    const box = $("#tab-sse");
    box.textContent = "";
    if (!state.sseLog.length) {
      box.append(el("div", { class: "empty-state", text: "No SSE events yet — every event of the run will stream here chronologically." }));
      return;
    }
    const log = el("div", { class: "sse-log" });
    for (const entry of state.sseLog) {
      const line = el("div", { class: "sse-line" }, [
        el("span", { class: "sse-time", text: entry.t }),
        el("span", { class: `sse-name ev-${entry.name}`, text: entry.name }),
      ]);
      const details = el("details", {});
      details.append(el("summary", { text: eventBrief(entry.name, entry.data) || "payload" }));
      details.append(el("pre", { text: JSON.stringify(entry.data, null, 2) }));
      line.append(details);
      log.append(line);
    }
    box.append(log);
    if (autoScroll) {
      const panel = $("#tab-sse");
      panel.scrollTop = panel.scrollHeight;
    }
  }

  function renderReasoningTab() {
    const box = $("#tab-reasoning");
    box.textContent = "";
    if (!state.reasoning) {
      box.append(el("div", { class: "empty-state", text: "No reasoning trace yet — run a synthesis with reasoning enabled and SGLang's raw reasoning_content will appear here, separated from the answer." }));
      return;
    }
    const r = state.reasoning;
    const head = el("div", { class: "reasoning-head" }, [
      el("span", { class: "chip chip-cyan" }, [el("span", { text: "MODEL " }), el("b", { text: String(r.model || "—") })]),
      el("span", { class: "chip" }, [el("span", { text: "EFFORT " }), el("b", { text: String(r.effort || "—") })]),
      el("span", { class: "chip chip-emerald" }, [el("span", { text: "SYNTH " }), el("b", { text: fmtLatency(r.latency_ms) })]),
      el("span", { class: "chip chip-violet" }, [el("span", { text: "RUN " }), el("b", { text: String(r.run_id || "—") })]),
    ]);
    box.append(head);
    box.append(el("div", { class: "reasoning-trace", text: r.content }));
  }

  /* ------------------------------------------------------------------ */
  /* config load + boot                                                  */
  /* ------------------------------------------------------------------ */
  async function loadConfig() {
    const res = await fetch("/api/config");
    if (!res.ok) throw new Error(`GET /api/config → ${res.status}`);
    const config = await res.json();
    state.config = config;
    state.meta = new Map((config.countries || []).map((c) => [c.code, c]));
    state.selected = new Set(config.default_countries || []);
    state.demoMode = !!(config.settings && config.settings.demo_mode);
    state.oxylabsConfigured = !!(config.settings && config.settings.oxylabs_configured);
    state.counter.real = config.counter?.oxylabs_real_calls ?? 0;
    state.counter.sim = config.counter?.oxylabs_simulated_calls ?? 0;

    renderPresets();
    renderStageBar();
    syncSettingsFromServer(config.settings);
    renderCounter();
    renderNodeList();
    updateLaunchFacts();
    updateProofVisibility();
    showIdleLattice();
    wire("sys", `pool online · ${(config.countries || []).length} exit nodes · ${state.selected.size} locked · v${config.version || "?"}`, "ok");
  }

  function bindStatic() {
    $("#run-btn").addEventListener("click", () => {
      if (state.streaming) stopStream();
      else startRun();
    });
    const query = $("#query-input");
    query.addEventListener("keydown", (e) => {
      if (e.key === "Enter") { e.preventDefault(); startRun(); }
    });
    query.addEventListener("input", () => {
      if (!state.streaming && !state.runView) {
        const q = query.value.trim();
        $("#hud-query").textContent = q ? (q.length > 34 ? `${q.slice(0, 33)}…` : q) : "—";
        $("#hud-query").dataset.final = $("#hud-query").textContent;
      }
    });
    $("#mode-pill").addEventListener("click", () => setMode(!state.demoMode));
    $("#conn-llm").addEventListener("click", () => refreshConnections());
    $("#conn-oxylabs").addEventListener("click", () => refreshConnections());
    $("#inspect-btn").addEventListener("click", () => openDrawer("inspector"));
    $("#settings-btn").addEventListener("click", () => { syncSettingsFromServer(state.config?.settings); openDrawer("settings"); });
    $("#backdrop").addEventListener("click", () => closeDrawer());
    document.querySelectorAll(".drawer-close").forEach((b) =>
      b.addEventListener("click", () => closeDrawer()));

    $("#settings-save").addEventListener("click", saveSettings);
    $("#settings-test").addEventListener("click", async () => {
      const btn = $("#settings-test");
      btn.disabled = true;
      await refreshConnections();
      btn.disabled = false;
      toast("Connection test refreshed.", "ok");
    });
    $("#settings-reset").addEventListener("click", resetCounter);
    for (const sw of [$("#set-demo"), $("#set-demo-ai")]) {
      sw.addEventListener("click", () => {
        sw.setAttribute("aria-checked", String(sw.getAttribute("aria-checked") !== "true"));
        updateDemoOptions();
      });
    }

    document.querySelectorAll("#insp-tabs .tab").forEach((b) =>
      b.addEventListener("click", () => switchInspectTab(b.dataset.tab)));

    // globe controls
    $("#zoom-in").addEventListener("click", () => globe && globe.zoomBy(1.45));
    $("#zoom-out").addEventListener("click", () => globe && globe.zoomBy(1 / 1.45));
    $("#zoom-reset").addEventListener("click", () => globe && globe.resetView());
    bindSearch();

    // lightbox
    $("#lb-close").addEventListener("click", closeLightbox);
    $("#lb-prev").addEventListener("click", () => lightboxNav(-1));
    $("#lb-next").addEventListener("click", () => lightboxNav(1));
    $("#lb-zoom").addEventListener("click", () => setLightboxZoom(!state.lbZoomed));
    $("#lb-img").addEventListener("click", () => setLightboxZoom(!state.lbZoomed));
    $("#lb-stage").addEventListener("click", (e) => {
      if (e.target === $("#lb-stage")) closeLightbox();
    });

    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape") {
        if (!$("#lightbox").hidden) closeLightbox();
        else if (openDrawerName) closeDrawer();
        return;
      }
      if (!$("#lightbox").hidden) {
        if (e.key === "ArrowLeft") lightboxNav(-1);
        else if (e.key === "ArrowRight") lightboxNav(1);
      }
    });

    document.querySelectorAll("#insp-filter .filter-pill").forEach((b) =>
      b.addEventListener("click", () => {
        state.inspFilter = b.dataset.filter;
        updateInspFilterPills();
        renderInspectorTab(state.inspectTab);
      }));
  }

  async function init() {
    buildMeter();
    bindStatic();
    try {
      await loadConfig();
    } catch (err) {
      toast(`Backend config unavailable: ${err.message}`, "err", 8000);
      wire("sys", `config unavailable · ${err.message}`, "err");
    }
    try {
      await buildGlobe();
    } catch (err) {
      toast(`Globe failed to initialise (${err.message}).`, "warn", 6000);
    }
    buildVoice();
    updateModeUI();
    if (state.config) setHudIdle();
    scopeFrame();
    if (!state.demoMode) refreshConnections();
    document.body.dataset.grdReady = "1";
  }

  // Tiny read-only debug surface used by the headless verification harness.
  window.__GRD__ = {
    snapshot: () => ({
      ready: document.body.dataset.grdReady === "1",
      streaming: state.streaming,
      runId: state.runId,
      stage: state.stage,
      demoMode: state.demoMode,
      shots: state.shots.length,
      sseEvents: state.sseLog.length,
      selected: [...state.selected],
      regions: [...state.regions.entries()].map(([k, v]) => [k, v.status]),
      insp: {
        oxylabs: state.insp.oxylabs.length,
        markdown: state.insp.markdown.length,
        baseline: state.insp.baseline.length,
        llm: state.insp.llm.length,
        filter: effectiveInspFilter(),
      },
      originLabel: state.originLabel,
      gauge: { value: Math.round(meter ? meter.value() : 0), band: $("#meter-band").textContent },
      proofOrder: orderedShots().map((s) => s.country),
      markers: { ...runMarkers },
      lattice: state.lattice ? {
        nodes: [...state.lattice.nodes.values()].map((n) => [n.code, Math.round(n.drift * 100), n.sentiment]),
        links: state.lattice.links.map((l) => [l.a, l.b, l.affinity == null ? null : Math.round(l.affinity * 100), l.cls]),
      } : null,
      globe: globe ? globe.debug() : null,
      tldr: state.tldr,
      voice: voice ? voice.snapshot() : null,
    }),
    // harness seam for the voice link: enable({mock:true}) then feed("computer") …
    voice: {
      enable: (opts) => voice && voice.enable(opts),
      disable: () => voice && voice.disable(),
      feed: (text) => voice && voice.feed(text),
    },
  };

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
