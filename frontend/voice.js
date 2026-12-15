/* ============================================================================
   GLOBAL REALITY DIFF — voice link.

   A hands-free loop on top of the browser's Web Speech API:

     "computer"                 -> "Yes, master."
     "search for <query>"       -> "Which locales?"
     "Japan, Germany, Brazil"   -> the globe acquires and locks each one, then
                                   the run launches
     (run completes)            -> the result is scrolled to and read out as a
                                   one-breath summary

   This file owns the speech I/O (recognition, synthesis, mic level meter), the
   conversation state machine and its HUD strip. Everything it does to the app
   goes through the `actions` object handed in by app.js.

   Speech recognition is the browser's own engine. In Chrome that means audio
   is streamed to the browser vendor's speech service unless the on-device
   model is installed; the HUD states which of the two is in use.

   Exposes window.GRDVoice = { create, parseLocales, parseCommand, buildLexicon,
   buildTldr }.
   ========================================================================== */

"use strict";

(() => {
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

  /* ---------------------------------------------------------------- text */
  const norm = (s) => String(s || "")
    .toLowerCase()
    .normalize("NFD").replace(/[̀-ͯ]/g, "")
    .replace(/[^a-z0-9]+/g, " ")
    .trim();

  // Spoken names people actually use, keyed by ISO code. Only applied to codes
  // the backend pool really has; the country's own name and city are always in.
  const ALIASES = {
    US: ["united states", "united states of america", "america", "the states", "usa", "u s a", "u s", "us", "new york"],
    GB: ["united kingdom", "uk", "u k", "britain", "great britain", "england", "london"],
    DE: ["germany", "deutschland", "berlin"],
    JP: ["japan", "tokyo"],
    AU: ["australia", "sydney"],
    BR: ["brazil", "brasil", "sao paulo"],
    SG: ["singapore"],
    MX: ["mexico", "mexico city"],
    IN: ["india", "mumbai"],
  };

  const FILLER = new Set(("and the then also plus please in from with to uh um lets let s go select add use pick " +
    "of locales locale countries country or for on at as well too just only search across regions region nodes node").split(" "));

  const ALL_WORDS = /^(?:all|all of them|everywhere|every node|all nodes|all locales|all countries|the whole pool|everything)$/;
  const KEEP_WORDS = /^(?:default|defaults|the defaults|the usual|same|same as before|current|current selection|as selected|those)$/;

  /* entries: [{code, name, city?, inPool, extra?: [names]}] -> phrase table */
  function buildLexicon(entries) {
    const byPhrase = new Map();
    const put = (phrase, entry) => {
      const p = norm(phrase);
      if (!p || p.length < 2) return;
      const prev = byPhrase.get(p);
      if (prev && (prev.inPool || !entry.inPool)) return;      // pool entries win a clash
      byPhrase.set(p, { phrase: p, code: entry.code, name: entry.name, inPool: !!entry.inPool });
    };
    for (const e of entries) {
      put(e.name, e);
      if (e.inPool) {
        if (e.city) put(e.city, e);
        for (const a of ALIASES[e.code] || []) put(a, e);
        for (const a of e.extra || []) put(a, e);
      }
    }
    return [...byPhrase.values()].sort((a, b) => b.phrase.length - a.phrase.length);
  }

  /* Pull country mentions out of a spoken phrase, in the order they were said. */
  function parseLocales(text, lexicon) {
    let hay = ` ${norm(text)} `;
    const hits = [];
    for (const item of lexicon) {
      const needle = ` ${item.phrase} `;
      let at = hay.indexOf(needle);
      while (at !== -1) {
        hits.push({ at, item });
        hay = `${hay.slice(0, at + 1)}${"_".repeat(item.phrase.length)}${hay.slice(at + 1 + item.phrase.length)}`;
        at = hay.indexOf(needle);
      }
    }
    hits.sort((a, b) => a.at - b.at);
    const codes = [], denied = [], seen = new Set();
    for (const { item } of hits) {
      if (seen.has(item.code)) continue;
      seen.add(item.code);
      (item.inPool ? codes : denied).push({ code: item.code, name: item.name });
    }
    const leftover = hay.replace(/_+/g, " ").trim().split(/\s+/).filter((w) => w && !FILLER.has(w));
    return { codes, denied, leftover };
  }

  const WAKE = /\b(?:hey\s+|ok\s+|okay\s+|yo\s+)?computers?\b[\s,.!?:;-]*/i;
  const SEARCH = /^(?:please\s+|can you\s+|could you\s+)?(?:search(?:\s+for)?|look\s+up|look\s+for|find(?:\s+me)?|query|diff|run(?:\s+a\s+search\s+for)?)\s+(.+)$/i;

  const cleanQuery = (q) => String(q)
    .replace(/^(?:the\s+(?:query|phrase|term)\s+)/i, "")
    .replace(/^["'“”‘’\s]+|["'“”‘’\s.!,;:]+$/g, "")
    .trim();

  /* raw transcript (wake word already stripped) -> intent */
  function parseCommand(raw, lexicon) {
    const text = String(raw || "").trim().replace(/[.!]+$/g, "").trim();
    const n = norm(text);
    if (!n) return { type: "empty" };
    if (/^(?:cancel|never mind|nevermind|nothing|forget it|stand down|stand by|dismissed|that s all)$/.test(n)) return { type: "cancel" };
    if (/^(?:abort|abort run|abort the run|stop|stop the run|kill it|cut the stream|cut it)$/.test(n)) return { type: "abort" };
    if (/^(?:repeat|repeat that|say that again|again|read it again|read the result|read result|read it|summary|summarize|tldr|what s the result|what is the result|result)$/.test(n)) return { type: "repeat" };
    if (/^(?:voice off|stop listening|go to sleep|sleep|disable voice|close voice link|goodbye|shut down)$/.test(n)) return { type: "off" };
    const m = SEARCH.exec(text);
    if (!m) return { type: "unknown" };
    let query = cleanQuery(m[1]);
    // one-shot form: "search for <query> across japan, germany and brazil".
    // Only "across" splits: "in"/"from" usually belong to the query itself.
    let locales = null;
    if (lexicon) {
      const re = /\s(?:across|in\s+the\s+locales|from\s+the\s+locales)\s/gi;
      let cut;
      while ((cut = re.exec(query)) !== null) {
        const tail = query.slice(cut.index + cut[0].length);
        const parsed = parseLocales(tail, lexicon);
        const whole = ALL_WORDS.test(norm(tail));
        if (whole || (parsed.codes.length && !parsed.leftover.length)) {
          locales = tail;
          query = cleanQuery(query.slice(0, cut.index));
          break;
        }
      }
    }
    return query ? { type: "search", query, locales } : { type: "unknown" };
  }

  /* ------------------------------------------------------------ the TL;DR */
  const listJoin = (xs) => xs.length <= 1 ? (xs[0] || "")
    : `${xs.slice(0, -1).join(", ")} and ${xs[xs.length - 1]}`;
  const spokenName = (name) => /^(united|netherlands|philippines|bahamas)/i.test(name) ? `the ${name}` : name;
  const BAND_SPOKEN = { consensus: "broad consensus", regional_shift: "a regional shift", major_split: "a major split" };
  const firstSentence = (s) => {
    const m = /^(.+?[.!?])(\s|$)/.exec(String(s || "").trim());
    return (m ? m[1] : String(s || "")).trim();
  };
  const cap = (s) => s ? s[0].toUpperCase() + s.slice(1) : s;

  /* Boil a synthesis down to what you would say out loud.
     { score, band, codes, nameOf(code), lattice, diff, answered, total } */
  function buildTldr({ score, band, codes, nameOf, lattice, diff, answered, total }) {
    const pct = Math.round(Number(score) || 0);
    const bandText = BAND_SPOKEN[band] || "a divergence";
    const names = codes.map((c) => spokenName(nameOf(c)));
    if (codes.length < 2) {
      const lead = `Baseline only. One unlocalized vantage point scores ${pct} percent, ${bandText}.`;
      const sum = firstSentence(diff && diff.executive_summary);
      return sum && sum.length < 220 ? `${lead} ${sum}` : lead;
    }
    const out = [`Result shows a ${pct} percent divergence, ${bandText}, across ${listJoin(names)}.`];
    if (lattice) {
      const live = lattice.links.filter((l) => l.affinity != null);
      if (live.length > 1) {
        const top = live.reduce((a, b) => (b.affinity > a.affinity ? b : a));
        const low = live.reduce((a, b) => (b.affinity < a.affinity ? b : a));
        if (top.affinity - low.affinity > 0.04) {
          out.push(`${cap(spokenName(nameOf(top.a)))} and ${spokenName(nameOf(top.b))} are the most aligned.`);
        }
      }
      const nodes = [...lattice.nodes.values()].filter((n) => !n.dead);
      const maxDrift = Math.max(0, ...nodes.map((n) => n.drift || 0));
      const far = nodes.filter((n) => maxDrift > 0.05 && (n.drift || 0) >= maxDrift - 0.01);
      if (far.length && far.length <= nodes.length / 2) {
        out.push(`${cap(listJoin(far.map((n) => spokenName(nameOf(n.code)))))} ${far.length > 1 ? "drift" : "drifts"} furthest from the shared picture.`);
      }
    }
    const spots = (diff && diff.regional_blind_spots) || [];
    const NUM = ["", "One", "Two", "Three", "Four", "Five", "Six", "Seven", "Eight", "Nine"];
    if (spots.length) out.push(`${NUM[spots.length] || spots.length} blind spot${spots.length === 1 ? "" : "s"} flagged.`);
    if (total && answered != null && answered < total) out.push(`Only ${answered} of ${total} locales answered.`);
    return out.join(" ");
  }

  /* ================================================================ engine */
  const STATE_LABEL = {
    off: "OFFLINE", standby: "STANDBY", awake: "LISTENING", locales: "LISTENING",
    targeting: "TARGETING", running: "RUN IN FLIGHT",
  };
  const STATE_HINT = {
    off: "",
    standby: "say “computer”",
    awake: "say “search for …”",
    locales: "name the locales — “Japan, Germany and Brazil”",
    targeting: "acquiring exit nodes",
    running: "“computer, abort” cuts the run",
  };

  function create({ els, actions }) {
    const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
    const synth = window.speechSynthesis;
    const S = {
      enabled: false, mock: false, state: "off",
      speaking: false, voiceRun: false, tries: 0, seq: 0, gen: 0, spokeAt: 0,
      timer: null,
      rec: null, recOn: false, netErrors: 0,
      stt: "", ttsOk: !!synth, ttsVoice: null,
      stream: null, ac: null, analyser: null, bins: null, raf: 0,
      said: [], heard: [],
      pendingQuery: "",
      sayChain: Promise.resolve(),
    };

    /* ------------------------------------------------------------- HUD */
    function setState(st) {
      S.state = st;
      els.root.dataset.state = st;
      els.btn.dataset.state = st;
      els.state.textContent = STATE_LABEL[st] || st.toUpperCase();
      els.hint.textContent = STATE_HINT[st] || "";
      clearTimeout(S.timer);
      if (st === "awake" || st === "locales") {
        const mine = S.seq;
        S.timer = setTimeout(() => {
          if (S.seq !== mine || S.state !== st || S.speaking) return;
          showSaid("— no reply, standing by —", true);
          setState("standby");
        }, st === "awake" ? 14000 : 26000);
      }
    }
    function showHeard(text, final) {
      els.heard.textContent = text || "…";
      els.heard.classList.toggle("interim", !final);
    }
    function showSaid(text, dim = false) {
      els.said.textContent = text || "…";
      els.said.classList.toggle("interim", dim);
    }
    function engineLabel() {
      const tts = !synth ? "NO TTS" : S.ttsOk ? "TTS OK" : "TTS SILENT · TEXT ONLY";
      els.engine.textContent = S.mock ? "SIMULATED INPUT" : `${S.stt} · ${tts}`;
    }

    /* Level meter: the real mic spectrum while listening; a synthetic pulse
       while the computer talks (speech synthesis exposes no audio to analyse). */
    function drawWave(now) {
      S.raf = requestAnimationFrame(drawWave);
      const c = els.wave, ctx = c.getContext("2d");
      const dpr = Math.min(window.devicePixelRatio || 1, 2);
      const w = c.clientWidth, h = c.clientHeight;
      if (c.width !== Math.round(w * dpr)) { c.width = Math.round(w * dpr); c.height = Math.round(h * dpr); }
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      ctx.clearRect(0, 0, w, h);
      const N = 28, gap = 2, bw = (w - gap * (N - 1)) / N;
      const speaking = S.speaking;
      const col = speaking ? "255,60,172" : S.state === "standby" || S.state === "running" ? "0,229,255" : "252,238,10";
      let have = false;
      if (!speaking && S.analyser) { S.analyser.getByteFrequencyData(S.bins); have = true; }
      for (let i = 0; i < N; i++) {
        let v;
        if (speaking) {
          v = 0.25 + 0.75 * Math.abs(Math.sin(now / 90 + i * 0.9) * Math.sin(now / 230 + i * 0.37));
        } else if (have) {
          v = S.bins[2 + Math.floor((i / N) * (S.bins.length * 0.55))] / 255;
        } else {
          v = 0.04;
        }
        const bh = Math.max(2, v * (h - 4));
        ctx.fillStyle = `rgba(${col},${0.35 + 0.65 * v})`;
        ctx.fillRect(i * (bw + gap), (h - bh) / 2, bw, bh);
      }
    }

    /* ---------------------------------------------------------- synthesis */
    function pickVoice() {
      if (!synth) return;
      const voices = synth.getVoices() || [];
      const en = voices.filter((v) => /^en[-_]/i.test(v.lang) || v.lang === "en");
      const want = [/google uk english male/i, /daniel|microsoft (?:ryan|guy|george|david|mark)|alex|fred/i, /male/i];
      S.ttsVoice = want.map((re) => en.find((v) => re.test(v.name))).find(Boolean)
        || en.find((v) => /en[-_]gb/i.test(v.lang)) || en[0] || voices[0] || null;
    }
    if (synth) {
      pickVoice();
      if (typeof synth.addEventListener === "function") synth.addEventListener("voiceschanged", pickVoice);
    }

    function speakChunk(chunk) {
      return new Promise((resolve) => {
        const u = new SpeechSynthesisUtterance(chunk);
        if (S.ttsVoice) { u.voice = S.ttsVoice; u.lang = S.ttsVoice.lang; } else u.lang = "en-US";
        u.rate = 0.98; u.pitch = 0.7; u.volume = 1;
        let done = false, started = false;
        const fin = (ok) => {
          if (done) return;
          done = true; clearTimeout(wd); S.utter = null; resolve(ok);
        };
        u.onstart = () => { started = true; };
        u.onend = () => fin(true);
        u.onerror = (e) => {
          if (e.error !== "interrupted" && e.error !== "canceled") { S.ttsOk = false; engineLabel(); }
          fin(false);
        };
        // Some builds never fire onend (or have no voice at all): never hang on it.
        const wd = setTimeout(() => {
          if (!started) { S.ttsOk = false; engineLabel(); }
          fin(false);
        }, Math.max(3200, chunk.length * 115 + 2200));
        S.utter = u;                      // keep a reference alive until it ends
        synth.speak(u);
      });
    }

    async function utter(text) {
      if (S.mock) return sleep(Math.min(700, 90 + text.length * 9));
      if (!synth || !S.ttsOk) return sleep(Math.min(4200, 500 + text.length * 45));   // time to read it instead
      const chunks = text.match(/[^.!?]+[.!?]*/g) || [text];
      for (const raw of chunks) {
        const chunk = raw.trim();
        if (!chunk || !S.enabled) continue;
        const ok = await speakChunk(chunk);
        if (!ok && !S.ttsOk) await sleep(Math.min(3000, 400 + chunk.length * 40));
      }
    }

    /* Say a line. Recognition is paused while speaking so the computer never
       hears itself. Lines queue; each call resolves when its line has ended. */
    function say(text) {
      const mine = S.gen;
      const run = async () => {
        if (!S.enabled || S.gen !== mine) return;
        S.said.push(text);
        showSaid(text);
        actions.log(`cpu › ${text}`, "vox");
        S.speaking = true;
        els.root.dataset.speaking = "true";
        recStop();
        try { await utter(text); } finally {
          S.speaking = false;
          S.spokeAt = performance.now();
          els.root.dataset.speaking = "false";
          if (S.enabled) setTimeout(recStart, 140);
        }
      };
      S.sayChain = S.sayChain.then(run, run);
      return S.sayChain;
    }

    /* -------------------------------------------------------- recognition */
    function recStart() {
      if (!S.rec || S.recOn || !S.enabled || S.speaking || S.mock) return;
      try { S.rec.start(); S.recOn = true; } catch { /* already starting */ }
    }
    function recStop() {
      if (S.rec && S.recOn) { try { S.rec.abort(); } catch { /* not running */ } }
    }

    async function buildRecognizer() {
      const rec = new SR();
      rec.lang = "en-US";
      rec.continuous = true;
      rec.interimResults = true;
      rec.maxAlternatives = 3;
      S.stt = "BROWSER SPEECH SERVICE";
      try {
        // Newer Chromium can recognise fully on-device when the language pack is present.
        if (typeof SR.available === "function") {
          const a = await SR.available({ langs: ["en-US"], processLocally: true });
          if (a === "available") { rec.processLocally = true; S.stt = "ON-DEVICE STT"; }
        }
      } catch { /* older engine: service-backed recognition */ }
      rec.onstart = () => { S.recOn = true; S.netErrors = 0; };
      rec.onend = () => {
        S.recOn = false;
        if (S.enabled && !S.speaking) setTimeout(recStart, 220);
      };
      rec.onerror = (e) => {
        if (e.error === "no-speech" || e.error === "aborted") return;
        if (e.error === "not-allowed" || e.error === "service-not-allowed") {
          actions.toast("Microphone access was refused — voice link closed.", "err", 6000);
          disable();
        } else if (e.error === "audio-capture") {
          actions.toast("No microphone found — voice link closed.", "err", 6000);
          disable();
        } else if (e.error === "network") {
          if (++S.netErrors >= 4) {
            actions.toast("The browser's speech service is unreachable — voice link closed.", "err", 6000);
            disable();
          }
        } else {
          actions.log(`recognition error · ${e.error}`, "warn");
        }
      };
      rec.onresult = (e) => {
        if (S.speaking) return;
        let interim = "";
        for (let i = e.resultIndex; i < e.results.length; i++) {
          const r = e.results[i];
          if (r.isFinal) {
            const alts = [];
            for (let k = 0; k < r.length; k++) alts.push(r[k].transcript);
            onFinal(alts[0], alts);
          } else {
            interim += r[0].transcript;
          }
        }
        if (interim) showHeard(interim.trim(), false);
      };
      return rec;
    }

    async function openMeter() {
      // Optional: a second tap on the mic purely to draw the level meter.
      try {
        const AC = window.AudioContext || window.webkitAudioContext;
        if (!AC || !navigator.mediaDevices) return "ok";
        S.stream = await navigator.mediaDevices.getUserMedia({ audio: true });
        if (!S.enabled) { S.stream.getTracks().forEach((t) => t.stop()); S.stream = null; return "ok"; }
        S.ac = new AC();
        S.analyser = S.ac.createAnalyser();
        S.analyser.fftSize = 256;
        S.analyser.smoothingTimeConstant = 0.72;
        S.bins = new Uint8Array(S.analyser.frequencyBinCount);
        S.ac.createMediaStreamSource(S.stream).connect(S.analyser);
      } catch (err) {
        if (err && (err.name === "NotAllowedError" || err.name === "SecurityError")) return "denied";
        if (err && err.name === "NotFoundError") return "nomic";
        /* anything else: the strip just shows a flat line */
      }
      return "ok";
    }

    /* ------------------------------------------------------- conversation */
    function onFinal(text, alts = [text]) {
      const raw = String(text || "").trim();
      if (!raw || !S.enabled || S.speaking) return;
      // The tail of the computer's own line can leak back in through the mic.
      const last = norm(S.said[S.said.length - 1]);
      if (!S.mock && performance.now() - S.spokeAt < 2500 && last && last.includes(norm(raw))) return;
      S.heard.push(raw);
      showHeard(raw, true);
      actions.log(`you › ${raw}`);

      if (S.state === "standby" || S.state === "running") {
        const hit = alts.find((a) => WAKE.test(a));
        if (!hit) return;
        const tail = hit.slice(hit.search(WAKE)).replace(WAKE, "").trim();
        S.seq++;
        setState("awake");
        say("Yes, master.");
        if (tail) handleCommand(tail);
        return;
      }
      const body = raw.replace(new RegExp(`^${WAKE.source}`, "i"), "").trim();
      if (S.state === "awake") { if (body) handleCommand(body); else say("Yes, master."); return; }
      if (S.state === "locales") handleLocales(body);
      // targeting: nothing to hear — the computer is doing the talking
    }

    async function handleCommand(text) {
      const lexicon = actions.lexicon();
      const cmd = parseCommand(text, lexicon);
      if (cmd.type === "empty") return;
      S.seq++;
      if (cmd.type === "cancel") { await say("Standing by."); return settle(); }
      if (cmd.type === "off") { await say("Voice link closed."); return disable(); }
      if (cmd.type === "abort") {
        if (!actions.busy()) { await say("Nothing is in flight."); return settle(); }
        S.voiceRun = false;
        actions.abort();
        await say("Run aborted.");
        return settle();
      }
      if (cmd.type === "repeat") {
        const t = actions.tldr();
        if (t) actions.showResult();
        await say(t || "There is no result on screen.");
        return settle();
      }
      if (cmd.type === "search") {
        if (actions.busy()) { await say("A run is already in flight. Say abort to cut it."); return settle(); }
        S.pendingQuery = cmd.query;
        actions.setQuery(cmd.query);
        S.tries = 0;
        if (cmd.locales) return handleLocales(cmd.locales);
        setState("locales");
        await say("Which locales?");
        if (S.state === "locales") setState("locales");       // restart the reply window after speaking
        return;
      }
      setState("awake");
      await say("Say, search for, then your query.");
      if (S.state === "awake") setState("awake");
    }

    function settle() { setState(actions.busy() ? "running" : "standby"); }

    async function handleLocales(text) {
      const n = norm(text);
      if (!n) return;
      S.seq++;
      if (/^(?:cancel|never mind|nevermind|forget it|stand down|abort|stop)$/.test(n)) {
        await say("Standing by.");
        return settle();
      }
      const lexicon = actions.lexicon();
      let targets, denied = [];
      if (ALL_WORDS.test(n)) targets = actions.poolAll();
      else if (KEEP_WORDS.test(n)) targets = actions.poolSelected();
      else ({ codes: targets, denied } = parseLocales(text, lexicon));

      if (!targets.length) {
        S.tries++;
        const why = denied.length ? `No exit node in ${listJoin(denied.map((d) => spokenName(d.name)))}. ` : "I did not catch a locale. ";
        if (S.tries >= 3) { await say(`${why}Standing by.`); return settle(); }
        setState("locales");
        await say(`${why}Choose from ${listJoin(actions.poolAll().map((p) => spokenName(p.name)))}.`);
        if (S.state === "locales") setState("locales");
        return;
      }
      await runTargeting(targets, denied);
    }

    async function runTargeting(targets, denied) {
      const mine = ++S.seq;
      const live = () => S.enabled && S.seq === mine;
      setState("targeting");
      actions.beginTargeting();
      await sleep(S.mock ? 60 : 420);
      for (const d of denied) {
        if (!live()) break;
        await Promise.all([actions.acquire(d, true), say(`${d.name}. No exit node.`)]);
        await sleep(S.mock ? 40 : 260);
      }
      const locked = [];
      for (const t of targets) {
        if (!live()) break;
        const speech = say(t.name);
        await actions.acquire(t, false);
        if (!live()) break;
        actions.lock(t.code);
        locked.push(t);
        await speech;
        await sleep(S.mock ? 60 : 520);
      }
      if (!live()) { actions.endTargeting(false); return; }
      actions.endTargeting(true);
      const COUNT = ["", "One locale", "Two locales", "Three locales", "Four locales", "Five locales", "Six locales", "Seven locales", "Eight locales", "Nine locales"];
      await say(`${COUNT[locked.length] || `${locked.length} locales`} locked. Executing.`);
      if (!live()) return;
      if (!actions.run()) {
        await say("Unable to launch. Check the console.");
        return settle();
      }
      S.voiceRun = true;
      setState("running");
    }

    /* app.js reports how the run on screen ended. Only runs launched by voice
       are read out. */
    async function runFinished({ ok = false, aborted = false, text = "" } = {}) {
      if (!S.enabled) return;
      const mine = S.voiceRun;
      S.voiceRun = false;
      if (S.state === "running") setState("standby");
      if (!mine || aborted) return;
      S.seq++;
      if (ok) actions.showResult();
      await sleep(S.mock ? 30 : 700);
      await say(text || (ok ? "Run complete." : "The run failed."));
    }

    /* ------------------------------------------------------------ on / off */
    async function enable({ mock = false } = {}) {
      if (S.enabled) return true;
      if (!mock) {
        if (!SR) {
          actions.toast("This browser has no speech recognition — use Chrome or Edge for the voice link.", "warn", 7000);
          return false;
        }
        if (!window.isSecureContext) {
          actions.toast("The microphone needs a secure page — open the app via http://localhost or HTTPS.", "warn", 7000);
          return false;
        }
      }
      S.mock = mock;
      S.enabled = true;
      S.seq++; S.gen++;
      S.ttsOk = !!synth;
      els.root.hidden = false;
      els.btn.setAttribute("aria-pressed", "true");
      showHeard("", true);
      showSaid("", true);
      setState("standby");
      if (!mock) {
        if (synth) { try { synth.cancel(); } catch { /* idle */ } pickVoice(); }
        // Ask for the microphone once, up front; the recogniser reuses the grant.
        const mic = await openMeter();
        if (mic !== "ok") {
          actions.toast(mic === "denied" ? "Microphone access was refused — voice link closed."
            : "No microphone found — voice link closed.", "err", 6000);
          disable();
          return false;
        }
        if (!S.enabled) return false;
        S.rec = await buildRecognizer();
      }
      engineLabel();
      if (!S.raf) S.raf = requestAnimationFrame(drawWave);
      actions.log(mock ? "voice link online · simulated input" : `voice link online · ${S.stt.toLowerCase()}`, "ok");
      say("Voice link online.");
      return true;
    }

    function disable() {
      if (!S.enabled) return;
      const wasTargeting = S.state === "targeting";
      S.enabled = false;
      S.seq++; S.gen++;
      S.voiceRun = false;
      clearTimeout(S.timer);
      recStop();
      if (S.rec) { S.rec.onend = null; S.rec.onresult = null; S.rec.onerror = null; S.rec = null; }
      S.recOn = false;
      if (synth && !S.mock) { try { synth.cancel(); } catch { /* idle */ } }
      S.speaking = false;
      if (S.stream) { S.stream.getTracks().forEach((t) => t.stop()); S.stream = null; }
      if (S.ac) { try { S.ac.close(); } catch { /* closed */ } S.ac = null; S.analyser = null; }
      cancelAnimationFrame(S.raf); S.raf = 0;
      if (wasTargeting) actions.endTargeting(false);
      setState("off");
      els.root.hidden = true;
      els.root.dataset.speaking = "false";
      els.btn.setAttribute("aria-pressed", "false");
      actions.log("voice link closed");
    }

    els.btn.addEventListener("click", () => { if (S.enabled) disable(); else enable(); });
    els.close.addEventListener("click", () => disable());
    setState("off");

    return {
      enable, disable, runFinished,
      enabled: () => S.enabled,
      // harness seam: push a transcript in as if it had been heard
      feed: (text) => onFinal(text, [text]),
      snapshot: () => ({
        enabled: S.enabled, state: S.state, speaking: S.speaking, voiceRun: S.voiceRun,
        stt: S.stt, ttsOk: S.ttsOk, said: [...S.said], heard: [...S.heard],
      }),
    };
  }

  window.GRDVoice = { create, parseLocales, parseCommand, buildLexicon, buildTldr, norm };
})();
