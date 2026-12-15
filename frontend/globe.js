/* ============================================================================
   GLOBAL REALITY DIFF — targeting globe.
   Canvas-2D orthographic globe on top of the vendored d3-geo + world-110m
   atlas. Countries are picked by their real map boundary (point-in-polygon on
   the sphere), exit-node traffic is drawn as lifted great-circle arcs from the
   origin, and every colour on it mirrors a real run state pushed in by app.js.

   Exposes window.GRDGlobe.create({ canvas, wrap, onPick, onHover }).
   ========================================================================== */

"use strict";

(() => {
  const TAU = Math.PI * 2;
  const RAD = Math.PI / 180;
  const clamp = (v, lo, hi) => Math.max(lo, Math.min(hi, v));
  const wrap180 = (d) => ((((d + 180) % 360) + 360) % 360) - 180;
  const frac = (v) => ((v % 1) + 1) % 1;
  const easeInOut = (t) => (t < 0.5 ? 4 * t * t * t : 1 - Math.pow(-2 * t + 2, 3) / 2);

  /* ISO 3166-1 alpha-2 -> numeric (the atlas keys countries by numeric id). */
  const ISO_TABLE =
    "AD:20,AE:784,AF:4,AG:28,AI:660,AL:8,AM:51,AO:24,AQ:10,AR:32,AS:16,AT:40,AU:36,AW:533,AX:248," +
    "AZ:31,BA:70,BB:52,BD:50,BE:56,BF:854,BG:100,BH:48,BI:108,BJ:204,BL:652,BM:60,BN:96,BO:68," +
    "BQ:535,BR:76,BS:44,BT:64,BV:74,BW:72,BY:112,BZ:84,CA:124,CC:166,CD:180,CF:140,CG:178,CH:756," +
    "CI:384,CK:184,CL:152,CM:120,CN:156,CO:170,CR:188,CU:192,CV:132,CW:531,CX:162,CY:196,CZ:203," +
    "DE:276,DJ:262,DK:208,DM:212,DO:214,DZ:12,EC:218,EE:233,EG:818,EH:732,ER:232,ES:724,ET:231," +
    "FI:246,FJ:242,FK:238,FM:583,FO:234,FR:250,GA:266,GB:826,GD:308,GE:268,GF:254,GG:831,GH:288," +
    "GI:292,GL:304,GM:270,GN:324,GP:312,GQ:226,GR:300,GS:239,GT:320,GU:316,GW:624,GY:328,HK:344," +
    "HM:334,HN:340,HR:191,HT:332,HU:348,ID:360,IE:372,IL:376,IM:833,IN:356,IO:86,IQ:368,IR:364," +
    "IS:352,IT:380,JE:832,JM:388,JO:400,JP:392,KE:404,KG:417,KH:116,KI:296,KM:174,KN:659,KP:408," +
    "KR:410,KW:414,KY:136,KZ:398,LA:418,LB:422,LC:662,LI:438,LK:144,LR:430,LS:426,LT:440,LU:442," +
    "LV:428,LY:434,MA:504,MC:492,MD:498,ME:499,MF:663,MG:450,MH:584,MK:807,ML:466,MM:104,MN:496," +
    "MO:446,MP:580,MQ:474,MR:478,MS:500,MT:470,MU:480,MV:462,MW:454,MX:484,MY:458,MZ:508,NA:516," +
    "NC:540,NE:562,NF:574,NG:566,NI:558,NL:528,NO:578,NP:524,NR:520,NU:570,NZ:554,OM:512,PA:591," +
    "PE:604,PF:258,PG:598,PH:608,PK:586,PL:616,PM:666,PN:612,PR:630,PS:275,PT:620,PW:585,PY:600," +
    "QA:634,RE:638,RO:642,RS:688,RU:643,RW:646,SA:682,SB:90,SC:690,SD:729,SE:752,SG:702,SH:654," +
    "SI:705,SJ:744,SK:703,SL:694,SM:674,SN:686,SO:706,SR:740,SS:728,ST:678,SV:222,SX:534,SY:760," +
    "SZ:748,TC:796,TD:148,TF:260,TG:768,TH:764,TJ:762,TK:772,TL:626,TM:795,TN:788,TO:776,TR:792," +
    "TT:780,TV:798,TW:158,TZ:834,UA:804,UG:800,UM:581,US:840,UY:858,UZ:860,VA:336,VC:670,VE:862," +
    "VG:92,VI:850,VN:704,VU:548,WF:876,WS:882,YE:887,YT:175,ZA:710,ZM:894,ZW:716,";
  const A2_TO_NUM = new Map();
  const NUM_TO_A2 = new Map();
  for (const pair of ISO_TABLE.split(",")) {
    if (!pair) continue;
    const [a2, num] = pair.split(":");
    A2_TO_NUM.set(a2, Number(num));
    NUM_TO_A2.set(Number(num), a2);
  }

  /* State palette — one colour per run state, shared with the CSS tokens. */
  const C = {
    cyan: [0, 229, 255],
    ice: [170, 245, 255],
    yellow: [252, 238, 10],
    green: [57, 255, 136],
    amber: [255, 168, 40],
    red: [255, 43, 94],
    violet: [176, 112, 255],
    grey: [92, 110, 136],
    white: [255, 255, 255],
  };
  const rgba = (c, a) => `rgba(${c[0]},${c[1]},${c[2]},${a})`;
  const STATE_COLOR = {
    locked: C.cyan, armed: C.cyan, active: C.yellow, done: C.green,
    partial: C.amber, blocked: C.red, unreached: C.grey, idle: C.cyan,
  };

  const ARC_N = 56;

  function create(opts) {
    const canvas = opts.canvas;
    const wrap = opts.wrap;
    const ctx = canvas.getContext("2d");
    const reduceMotion = window.matchMedia("(prefers-reduced-motion: reduce)").matches;

    const projection = d3.geoOrthographic().clipAngle(90).precision(0.5);
    const path = d3.geoPath(projection, ctx);
    const graticule = d3.geoGraticule10();

    const G = {
      w: 0, h: 0, dpr: 1, cx: 0, cy: 0, baseR: 100, R: 100, zoom: 1, fontPx: 11,
      lon: -42, lat: 18, sinLat: 0, cosLat: 1,
      vLon: 0, vLat: 0,
      features: [],            // [{f, num, a2, name, bounds, centroid}]
      borders: null, coast: null,
      pool: new Map(),         // code -> {code, meta, rec, lon, lat}
      poolList: [],
      selected: new Set(),
      run: new Map(),          // code -> {cls, text, t0, arc, doneAt}
      origin: { lat: 38.8977, lon: -77.0365 },
      originText: "ORIGIN",
      originCls: "idle",
      hover: null, highlight: null,
      dots: null,              // {n, lam, cphi, sphi, owner}
      running: false, synth: false, runT0: 0,
      fly: null, tourNext: 0, tourIdx: 0,
      lastInteract: -1e9, pointerInside: false,
      drag: null,
      locks: new Map(),        // code -> t0 of the lock-on animation
      acq: null,               // voice targeting: {code, name, sub, lon, lat, t0, dur, deny, lockedAt}
      visible: true,
      t: 0,
    };

    /* ---------------------------------------------------------------- math */
    let px = 0, py = 0, pz = 0;
    function p3(lon, lat) {
      const l = (lon - G.lon) * RAD;
      const p = lat * RAD;
      const cp = Math.cos(p), sp = Math.sin(p), cl = Math.cos(l);
      px = cp * Math.sin(l);
      py = G.cosLat * sp - G.sinLat * cp * cl;
      pz = G.sinLat * sp + G.cosLat * cp * cl;
    }
    const sx = () => G.cx + G.R * px;
    const sy = () => G.cy - G.R * py;

    function inBounds(b, lon, lat) {
      if (lat < b[0][1] - 0.01 || lat > b[1][1] + 0.01) return false;
      const w = b[0][0], e = b[1][0];
      return w <= e ? (lon >= w && lon <= e) : (lon >= w || lon <= e);
    }

    /* ---------------------------------------------------------------- data */
    function setWorld(world) {
      const fc = topojson.feature(world, world.objects.countries);
      G.features = fc.features.map((f) => {
        const num = f.id != null ? Number(f.id) : null;
        return {
          f, num,
          a2: num != null ? (NUM_TO_A2.get(num) || null) : null,
          name: (f.properties && f.properties.name) || "Unknown",
          bounds: d3.geoBounds(f),
          centroid: d3.geoCentroid(f),
        };
      });
      G.borders = topojson.mesh(world, world.objects.countries, (a, b) => a !== b);
      G.coast = topojson.mesh(world, world.objects.countries, (a, b) => a === b);
      buildDots(world);
      linkPool();
    }

    /* Dot-matrix land: rasterise the land mask once on an equirectangular
       offscreen canvas, then sample it on a roughly equal-area lattice. */
    function buildDots(world) {
      const W = 1024, H = 512;
      const off = document.createElement("canvas");
      off.width = W; off.height = H;
      const octx = off.getContext("2d", { willReadFrequently: true });
      const eq = d3.geoEquirectangular().scale(W / TAU).translate([W / 2, H / 2]);
      const land = topojson.feature(world, world.objects.land);
      octx.fillStyle = "#fff";
      octx.beginPath();
      d3.geoPath(eq, octx)(land);
      octx.fill();
      const img = octx.getImageData(0, 0, W, H).data;
      const step = 1.5;
      const lam = [], cphi = [], sphi = [], lons = [], lats = [];
      let row = 0;
      for (let lat = -84; lat <= 84; lat += step, row++) {
        const c = Math.cos(lat * RAD);
        const n = Math.max(1, Math.round((360 / step) * c));
        const dl = 360 / n;
        const shift = (row % 2) * dl * 0.5;
        for (let i = 0; i < n; i++) {
          const lon = -180 + shift + i * dl;
          const x = Math.min(W - 1, Math.max(0, Math.round(((lon + 180) / 360) * W)));
          const y = Math.min(H - 1, Math.max(0, Math.round(((90 - lat) / 180) * H)));
          if (img[(y * W + x) * 4 + 3] > 127) {
            lam.push(lon * RAD); cphi.push(c); sphi.push(Math.sin(lat * RAD));
            lons.push(lon); lats.push(lat);
          }
        }
      }
      G.dots = {
        n: lam.length,
        lam: Float32Array.from(lam), cphi: Float32Array.from(cphi), sphi: Float32Array.from(sphi),
        lons, lats,
        owner: new Int16Array(lam.length).fill(-1),
        sx: new Float32Array(lam.length), sy: new Float32Array(lam.length), z: new Float32Array(lam.length),
      };
    }

    function setPool(countries, origin) {
      G.pool.clear();
      G.poolList = [];
      for (const meta of countries || []) {
        const entry = { code: meta.code, meta, rec: null, lon: meta.lon, lat: meta.lat };
        G.pool.set(meta.code, entry);
        G.poolList.push(entry);
      }
      if (origin && origin.lat != null) G.origin = origin;
      linkPool();
    }

    function linkPool() {
      if (!G.features.length) return;
      const byNum = new Map(G.features.filter((r) => r.num != null).map((r) => [r.num, r]));
      for (const entry of G.poolList) {
        entry.rec = byNum.get(A2_TO_NUM.get(entry.code)) || null;
      }
      // dot ownership: which exit-node territory (if any) each land dot sits in
      const d = G.dots;
      if (!d) return;
      d.owner.fill(-1);
      for (let i = 0; i < d.n; i++) {
        const lon = d.lons[i], lat = d.lats[i];
        for (let k = 0; k < G.poolList.length; k++) {
          const rec = G.poolList[k].rec;
          if (rec && inBounds(rec.bounds, lon, lat) && d3.geoContains(rec.f, [lon, lat])) {
            d.owner[i] = k;
            break;
          }
        }
      }
    }

    function stateOf(code) {
      const run = G.run.get(code);
      if (run) return run.cls;
      return G.selected.has(code) ? "locked" : null;
    }

    /* ----------------------------------------------------------- public api */
    function setSelected(set) {
      for (const code of set) {
        if (!G.selected.has(code)) G.locks.set(code, performance.now());
      }
      G.selected = new Set(set);
    }

    function buildArc(entry) {
      const from = [G.origin.lon, G.origin.lat];
      const to = [entry.lon, entry.lat];
      const dist = d3.geoDistance(from, to);
      const interp = d3.geoInterpolate(from, to);
      const hmax = 0.06 + 0.2 * (dist / Math.PI);
      const pts = new Float32Array(ARC_N * 3);
      for (let i = 0; i < ARC_N; i++) {
        const t = i / (ARC_N - 1);
        const p = interp(t);
        pts[i * 3] = p[0]; pts[i * 3 + 1] = p[1];
        pts[i * 3 + 2] = hmax * Math.sin(Math.PI * t);
      }
      return { pts, x: new Float32Array(ARC_N), y: new Float32Array(ARC_N), v: new Uint8Array(ARC_N) };
    }

    function setRun(code, { cls, text, arc = true }) {
      const entry = G.pool.get(code);
      if (!entry) return;
      const now = performance.now();
      let rec = G.run.get(code);
      if (!rec) {
        rec = { cls, text, t0: now, arc: null, doneAt: 0, changedAt: now };
        G.run.set(code, rec);
      }
      if (arc && !rec.arc) rec.arc = buildArc(entry);
      if (rec.cls !== cls) {
        rec.changedAt = now;
        if (cls === "done" || cls === "partial" || cls === "blocked") rec.doneAt = now;
      }
      rec.cls = cls;
      rec.text = text;
    }

    function clearRun() { G.run.clear(); G.synth = false; }

    function setRunning(on) {
      const now = performance.now();
      if (on && !G.running) {
        G.runT0 = now;
        G.tourIdx = 0;
        G.tourNext = now + 1500;
        if (now - G.lastInteract > 1500) {
          flyTo(G.origin.lon + 28, clamp(G.origin.lat - 14, -50, 50), 1, 900);
        }
      }
      G.running = on;
      if (!on) G.synth = false;
    }

    function setSynth(on) { G.synth = on; }
    function setOrigin(text, cls) { G.originText = text; G.originCls = cls || "idle"; }

    function flyTo(lon, lat, zoom, dur = 950, hop = 0) {
      G.vLon = 0; G.vLat = 0;
      G.fly = {
        t0: performance.now(), dur: reduceMotion ? 1 : dur,
        lon0: G.lon, dLon: wrap180(lon - G.lon),
        lat0: G.lat, lat1: clamp(lat, -78, 78),
        z0: G.zoom, z1: zoom == null ? G.zoom : zoom,
        hop,                   // pull back mid-flight, then push in on arrival
      };
    }

    /* Voice targeting: whip the camera onto a territory under a converging
       reticle. Resolves when the camera has arrived; the caller then locks the
       node (or, for `deny`, just lets the red reticle time out). */
    function acquire(code, { name = code, sub = "", deny = false, dur = 1250 } = {}) {
      const pt = locate(code);
      if (!pt) return Promise.resolve(false);
      const now = performance.now();
      const far = d3.geoDistance([G.lon, G.lat], pt) / Math.PI;       // 0..1 of a half-turn
      const d = reduceMotion ? 1 : Math.round(dur * (0.62 + 0.55 * far));
      G.lastInteract = now + d + 4000;                                 // hold the idle spin off
      G.highlight = code;
      G.acq = { code, name, sub, lon: pt[0], lat: pt[1], t0: now, dur: d, deny, lockedAt: 0 };
      flyTo(pt[0], clamp(pt[1], -58, 58), deny ? 1.25 : 1.55, d, 0.3 + 0.35 * far);
      return new Promise((resolve) => setTimeout(() => {
        if (G.acq && G.acq.code === code) G.acq.lockedAt = performance.now();
        resolve(true);
      }, d + 40));
    }

    function endAcquire({ home = false } = {}) {
      G.acq = null;
      G.highlight = null;
      G.lastInteract = performance.now() - (home ? 5000 : 0);
      if (home) flyTo(G.lon, clamp(G.lat, -30, 34), 1, 900);
    }

    function locate(code) {
      const entry = G.pool.get(code);
      if (entry) return [entry.lon, entry.lat];
      const rec = G.features.find((r) => r.a2 === code);
      return rec ? rec.centroid : null;
    }

    function flyToCode(code, { hold = true } = {}) {
      const pt = locate(code);
      if (!pt) return;
      if (hold) G.lastInteract = performance.now();
      flyTo(pt[0], clamp(pt[1], -60, 60), Math.max(G.zoom, 1));
    }

    function flyToPoint(lon, lat) {
      G.lastInteract = performance.now();
      flyTo(lon, clamp(lat, -60, 60), Math.max(G.zoom, 1));
    }

    function highlight(code) { G.highlight = code || null; }

    function zoomBy(f) {
      G.lastInteract = performance.now();
      flyTo(G.lon, G.lat, clamp(G.zoom * f, 1, 5), 320);
    }

    function resetView() {
      G.lastInteract = performance.now();
      flyTo(G.origin.lon + 28, 18, 1, 700);
    }

    /* Every atlas territory, for the search box (pool and non-pool alike). */
    function territories() {
      return G.features
        .filter((r) => r.name && r.name !== "Antarctica")
        .map((r) => ({ a2: r.a2, name: r.name, centroid: r.centroid, inPool: !!(r.a2 && G.pool.has(r.a2)) }));
    }

    /* -------------------------------------------------------------- sizing */
    function resize() {
      const rect = wrap.getBoundingClientRect();
      if (rect.width < 40 || rect.height < 40) return;
      G.dpr = Math.min(window.devicePixelRatio || 1, 2);
      G.w = rect.width; G.h = rect.height;
      canvas.width = Math.round(G.w * G.dpr);
      canvas.height = Math.round(G.h * G.dpr);
      G.cx = G.w / 2; G.cy = G.h / 2;
      const root = parseFloat(getComputedStyle(document.documentElement).fontSize) || 16;
      G.fontPx = clamp(root * 0.7, 10, 18);
      G.baseR = Math.max(60, Math.min(G.w, G.h) / 2 - root * 3.4);
    }

    /* ------------------------------------------------------------ picking */
    function pick(x, y) {
      // 1) exit-node beacons win (covers territories too small for the atlas)
      let best = null, bestD = 13 * 13;
      for (const entry of G.poolList) {
        p3(entry.lon, entry.lat);
        if (pz <= 0.02) continue;
        const dx = sx() - x, dy = sy() - y;
        const d2 = dx * dx + dy * dy;
        if (d2 < bestD) { bestD = d2; best = entry; }
      }
      if (best) return infoFor(best.rec, best);
      // 2) real boundary test on the sphere
      const dx = (x - G.cx) / G.R, dy = (y - G.cy) / G.R;
      if (dx * dx + dy * dy >= 1) return null;
      const ll = projection.invert([x, y]);
      if (!ll || Number.isNaN(ll[0])) return null;
      for (const rec of G.features) {
        if (inBounds(rec.bounds, ll[0], ll[1]) && d3.geoContains(rec.f, ll)) {
          return infoFor(rec, rec.a2 ? G.pool.get(rec.a2) : null);
        }
      }
      return null;
    }

    function infoFor(rec, entry) {
      return {
        code: entry ? entry.code : (rec ? rec.a2 : null),
        name: entry ? entry.meta.name : (rec ? rec.name : ""),
        inPool: !!entry,
        meta: entry ? entry.meta : null,
        rec: rec || null,
        selected: entry ? G.selected.has(entry.code) : false,
      };
    }

    function localXY(e) {
      const rect = canvas.getBoundingClientRect();
      return [e.clientX - rect.left, e.clientY - rect.top];
    }

    let hoverQueued = null;
    function queueHover(x, y) {
      const first = hoverQueued == null;
      hoverQueued = [x, y];
      if (!first) return;
      requestAnimationFrame(() => {
        const pt = hoverQueued; hoverQueued = null;
        if (!pt || G.drag) return;
        setHover(pick(pt[0], pt[1]));
      });
    }

    function setHover(info) {
      const prev = G.hover;
      G.hover = info;
      const same = (prev && info && prev.rec === info.rec && prev.code === info.code) || (!prev && !info);
      canvas.style.cursor = info ? (info.inPool ? "pointer" : "not-allowed") : "grab";
      if (!same && opts.onHover) opts.onHover(info);
    }

    canvas.addEventListener("pointerdown", (e) => {
      if (e.button !== 0) return;
      const [x, y] = localXY(e);
      G.drag = { x, y, x0: x, y0: y, moved: false, t: performance.now() };
      G.fly = null; G.vLon = 0; G.vLat = 0;
      G.lastInteract = performance.now();
      try { canvas.setPointerCapture(e.pointerId); } catch { /* synthetic event */ }
    });

    canvas.addEventListener("pointermove", (e) => {
      const [x, y] = localXY(e);
      G.pointerInside = true;
      const d = G.drag;
      if (!d) { queueHover(x, y); return; }
      const dx = x - d.x, dy = y - d.y;
      if (!d.moved && Math.hypot(x - d.x0, y - d.y0) > 4) {
        d.moved = true;
        canvas.style.cursor = "grabbing";
        setHover(null);
      }
      if (d.moved) {
        const k = 57.2958 / G.R;
        const now = performance.now();
        const dt = Math.max(0.008, (now - d.t) / 1000);
        G.lon = wrap180(G.lon - dx * k);
        G.lat = clamp(G.lat + dy * k, -80, 80);
        G.vLon = clamp((-dx * k) / dt, -240, 240);
        G.vLat = clamp((dy * k) / dt, -240, 240);
        d.t = now;
      }
      d.x = x; d.y = y;
      G.lastInteract = performance.now();
    });

    function endDrag(e, cancelled) {
      const d = G.drag;
      if (!d) return;
      G.drag = null;
      G.lastInteract = performance.now();
      if (!d.moved && !cancelled) {
        G.vLon = 0; G.vLat = 0;
        const [x, y] = localXY(e);
        const info = pick(x, y);
        if (info && opts.onPick) opts.onPick(info);
        setHover(pick(x, y));
      } else if (performance.now() - d.t > 90) {
        G.vLon = 0; G.vLat = 0;       // released after a pause: no fling
      }
      canvas.style.cursor = G.hover ? (G.hover.inPool ? "pointer" : "not-allowed") : "grab";
    }
    canvas.addEventListener("pointerup", (e) => endDrag(e, false));
    canvas.addEventListener("pointercancel", (e) => endDrag(e, true));
    canvas.addEventListener("pointerleave", () => {
      G.pointerInside = false;
      if (!G.drag) setHover(null);
    });
    canvas.addEventListener("dblclick", (e) => {
      const [x, y] = localXY(e);
      const ll = projection.invert([x, y]);
      if (!ll || Number.isNaN(ll[0])) return;
      G.lastInteract = performance.now();
      flyTo(ll[0], ll[1], clamp(G.zoom * 1.7, 1, 5), 520);
    });
    canvas.addEventListener("wheel", (e) => {
      if (!(e.shiftKey || e.ctrlKey || e.metaKey)) return;   // never trap page scroll
      e.preventDefault();
      const delta = e.deltaY || e.deltaX;
      G.fly = null;
      G.zoom = clamp(G.zoom * Math.exp(-delta * 0.0016), 1, 5);
      G.lastInteract = performance.now();
    }, { passive: false });

    /* -------------------------------------------------------------- camera */
    function tourStep(now) {
      const live = [];
      for (const entry of G.poolList) {
        const rec = G.run.get(entry.code);
        if (rec && rec.arc && (rec.cls === "active" || rec.cls === "armed")) live.push(entry);
      }
      if (!live.length) { G.tourNext = now + 1200; return; }
      const entry = live[G.tourIdx % live.length];
      G.tourIdx++;
      const mid = d3.geoInterpolate([G.origin.lon, G.origin.lat], [entry.lon, entry.lat])(0.72);
      flyTo(mid[0], clamp(mid[1], -48, 52), G.zoom, 1200);
      G.tourNext = now + 3000;
    }

    function step(now, dt) {
      if (G.fly) {
        const f = G.fly;
        const t = clamp((now - f.t0) / f.dur, 0, 1);
        const e = easeInOut(t);
        G.lon = wrap180(f.lon0 + f.dLon * e);
        G.lat = f.lat0 + (f.lat1 - f.lat0) * e;
        G.zoom = Math.max(0.72, f.z0 + (f.z1 - f.z0) * e - (f.hop || 0) * Math.sin(Math.PI * t));
        if (t >= 1) G.fly = null;
        return;
      }
      if (G.drag) return;
      if (Math.abs(G.vLon) > 0.6 || Math.abs(G.vLat) > 0.6) {
        G.lon = wrap180(G.lon + G.vLon * dt);
        G.lat = clamp(G.lat + G.vLat * dt, -80, 80);
        const k = Math.pow(0.02, dt);
        G.vLon *= k; G.vLat *= k;
        G.lastInteract = now;
        return;
      }
      const quiet = now - G.lastInteract;
      if (reduceMotion) return;
      if (G.running) {
        if (quiet > 3200 && now >= G.tourNext) tourStep(now);
        return;
      }
      if (!G.pointerInside && !G.highlight && quiet > 2400) {
        G.lon = wrap180(G.lon + 2.6 * dt);
        G.lat += (16 - G.lat) * Math.min(1, dt * 0.35);
      }
    }

    /* ------------------------------------------------------------ drawing */
    function drawShape(rec, fill, stroke, lw, glow) {
      ctx.beginPath();
      path(rec.f);
      if (fill) { ctx.fillStyle = fill; ctx.fill(); }
      if (stroke) {
        if (glow) { ctx.shadowColor = glow; ctx.shadowBlur = 16; }
        ctx.strokeStyle = stroke; ctx.lineWidth = lw;
        ctx.stroke();
        ctx.shadowBlur = 0;
      }
    }

    function drawDots(now) {
      const d = G.dots;
      if (!d) return;
      const R = G.R, cx = G.cx, cy = G.cy;
      const lam0 = G.lon * RAD;
      for (let i = 0; i < d.n; i++) {
        const l = d.lam[i] - lam0;
        const cl = Math.cos(l);
        const z = G.sinLat * d.sphi[i] + G.cosLat * d.cphi[i] * cl;
        d.z[i] = z;
        if (z <= 0.03) continue;
        d.sx[i] = cx + R * d.cphi[i] * Math.sin(l);
        d.sy[i] = cy - R * (G.cosLat * d.sphi[i] - G.sinLat * d.cphi[i] * cl);
      }
      const s = clamp(R * 0.0058, 1.1, 3.4);
      const h = s / 2;
      // plain land, three depth buckets (limb darkening)
      const buckets = [[0.03, 0.35, 0.16], [0.35, 0.7, 0.3], [0.7, 1.01, 0.46]];
      for (const [lo, hi, a] of buckets) {
        ctx.fillStyle = `rgba(86,150,190,${a})`;
        ctx.beginPath();
        for (let i = 0; i < d.n; i++) {
          const z = d.z[i];
          if (z > lo && z <= hi && d.owner[i] < 0) ctx.rect(d.sx[i] - h, d.sy[i] - h, s, s);
        }
        ctx.fill();
      }
      // exit-node territories: brighter matrix, coloured by live state
      for (let k = 0; k < G.poolList.length; k++) {
        const entry = G.poolList[k];
        if (!entry.rec) continue;
        const st = stateOf(entry.code);
        const col = st ? STATE_COLOR[st] : C.cyan;
        let a = st ? 0.85 : 0.34;
        if (st === "active") a = 0.6 + 0.4 * Math.sin(now / 160 + k);
        if (st === "unreached") a = 0.4;
        const big = st ? s * 1.25 : s;
        ctx.fillStyle = rgba(col, a);
        ctx.beginPath();
        for (let i = 0; i < d.n; i++) {
          if (d.owner[i] === k && d.z[i] > 0.03) ctx.rect(d.sx[i] - big / 2, d.sy[i] - big / 2, big, big);
        }
        ctx.fill();
      }
    }

    function projectArc(a) {
      for (let i = 0; i < ARC_N; i++) {
        p3(a.pts[i * 3], a.pts[i * 3 + 1]);
        const k = 1 + a.pts[i * 3 + 2];
        const x = px * k, y = py * k;
        a.x[i] = G.cx + G.R * x;
        a.y[i] = G.cy - G.R * y;
        a.v[i] = pz > 0 || x * x + y * y > 1.002 ? 1 : 0;
      }
    }

    function strokeArc(a, upto) {
      const last = Math.min(ARC_N - 1, Math.floor(upto * (ARC_N - 1)));
      let open = false;
      ctx.beginPath();
      for (let i = 0; i <= last; i++) {
        if (a.v[i]) {
          if (open) ctx.lineTo(a.x[i], a.y[i]);
          else { ctx.moveTo(a.x[i], a.y[i]); open = true; }
        } else open = false;
      }
      ctx.stroke();
    }

    function arcPoint(a, t) {
      const f = clamp(t, 0, 1) * (ARC_N - 1);
      const i = Math.min(ARC_N - 2, Math.floor(f));
      const k = f - i;
      if (!a.v[i] || !a.v[i + 1]) return null;
      return [a.x[i] + (a.x[i + 1] - a.x[i]) * k, a.y[i] + (a.y[i + 1] - a.y[i]) * k];
    }

    function drawPacket(a, t, col, dir) {
      // bright head + fading tail, travelling along the arc
      for (let j = 6; j >= 0; j--) {
        const pt = arcPoint(a, t - dir * j * 0.016);
        if (!pt) continue;
        const k = 1 - j / 7;
        ctx.fillStyle = rgba(j === 0 ? C.white : col, 0.15 + 0.85 * k);
        const r = (j === 0 ? 2.6 : 2.1 * k + 0.6) * (G.fontPx / 11);
        ctx.beginPath();
        ctx.arc(pt[0], pt[1], r, 0, TAU);
        ctx.fill();
      }
    }

    function drawArcs(now) {
      ctx.lineCap = "round";
      for (const entry of G.poolList) {
        const rec = G.run.get(entry.code);
        if (!rec || !rec.arc) continue;
        const a = rec.arc;
        projectArc(a);
        const age = now - rec.t0;
        const grow = reduceMotion ? 1 : clamp(age / 750, 0, 1);
        const col = STATE_COLOR[rec.cls] || C.cyan;
        const lwk = G.fontPx / 11;

        if (rec.cls === "unreached") {
          ctx.setLineDash([1, 7]);
          ctx.strokeStyle = rgba(C.grey, 0.5); ctx.lineWidth = 1.2 * lwk;
          strokeArc(a, grow);
          ctx.setLineDash([]);
          continue;
        }
        if (rec.cls === "blocked") {
          const flick = reduceMotion ? 1 : (Math.sin(now / 47) + Math.sin(now / 113) > 0.2 ? 1 : 0.35);
          ctx.setLineDash([3, 7]);
          ctx.strokeStyle = rgba(C.red, 0.85 * flick); ctx.lineWidth = 1.6 * lwk;
          ctx.shadowColor = rgba(C.red, 0.9); ctx.shadowBlur = 10;
          strokeArc(a, grow);
          ctx.shadowBlur = 0; ctx.setLineDash([]);
          const mid = arcPoint(a, 0.5);
          if (mid) {
            const s = 5 * lwk;
            ctx.strokeStyle = rgba(C.red, 1); ctx.lineWidth = 2 * lwk;
            ctx.beginPath();
            ctx.moveTo(mid[0] - s, mid[1] - s); ctx.lineTo(mid[0] + s, mid[1] + s);
            ctx.moveTo(mid[0] + s, mid[1] - s); ctx.lineTo(mid[0] - s, mid[1] + s);
            ctx.stroke();
          }
          continue;
        }

        // base trace
        ctx.strokeStyle = rgba(col, rec.cls === "armed" ? 0.3 : 0.26);
        ctx.lineWidth = (rec.cls === "armed" ? 1.1 : 3.2) * lwk;
        if (rec.cls === "armed") ctx.setLineDash([2, 6]);
        strokeArc(a, grow);
        ctx.setLineDash([]);
        if (rec.cls === "armed") continue;

        // hot core line
        ctx.strokeStyle = rgba(col, rec.cls === "active" ? 0.95 : 0.7);
        ctx.lineWidth = 1.2 * lwk;
        ctx.shadowColor = rgba(col, 0.9); ctx.shadowBlur = rec.cls === "active" ? 12 : 6;
        if (rec.cls === "active" && !reduceMotion) {
          ctx.setLineDash([10, 8]);
          ctx.lineDashOffset = -now / 22;
        }
        strokeArc(a, grow);
        ctx.setLineDash([]); ctx.lineDashOffset = 0; ctx.shadowBlur = 0;
        if (reduceMotion) continue;

        if (rec.cls === "active") {
          // request packets streaming origin -> exit node
          for (let k = 0; k < 3; k++) {
            const t = ((now / 1500) + k / 3) % 1;
            if (t <= grow) drawPacket(a, t, col, 1);
          }
        } else if (G.synth) {
          // payloads converging back on the origin for synthesis
          for (let k = 0; k < 2; k++) {
            const t = 1 - frac((now / 1900) + k / 2 + entry.lon / 360);
            drawPacket(a, t, C.violet, -1);
          }
        } else if (rec.doneAt && now - rec.doneAt < 1100) {
          // one-off response pulse riding home
          drawPacket(a, 1 - (now - rec.doneAt) / 1100, col, -1);
        }
      }
    }

    function drawDiamond(x, y, r, fill, stroke) {
      ctx.beginPath();
      ctx.moveTo(x, y - r); ctx.lineTo(x + r, y); ctx.lineTo(x, y + r); ctx.lineTo(x - r, y);
      ctx.closePath();
      if (fill) { ctx.fillStyle = fill; ctx.fill(); }
      if (stroke) { ctx.strokeStyle = stroke; ctx.lineWidth = 1.2; ctx.stroke(); }
    }

    function drawBrackets(x, y, r, col, alpha, rot) {
      ctx.save();
      ctx.translate(x, y);
      ctx.rotate(rot);
      ctx.strokeStyle = rgba(col, alpha);
      ctx.lineWidth = 1.6;
      const k = r * 0.45;
      ctx.beginPath();
      for (const [ax, ay] of [[-1, -1], [1, -1], [1, 1], [-1, 1]]) {
        ctx.moveTo(ax * r, ay * (r - k)); ctx.lineTo(ax * r, ay * r); ctx.lineTo(ax * (r - k), ay * r);
      }
      ctx.stroke();
      ctx.restore();
    }

    /* Voice-targeting reticle: full-bleed crosshair + converging rings that
       ride the target while the camera slews, then snap shut on arrival. */
    function drawAcquire(now) {
      const a = G.acq;
      const u = G.fontPx / 11;
      const k = clamp((now - a.t0) / a.dur, 0, 1);
      const e = easeInOut(k);
      const locked = a.lockedAt > 0;
      const j = locked ? clamp((now - a.lockedAt) / 520, 0, 1) : 0;
      p3(a.lon, a.lat);
      const front = pz > 0.05;
      const x = front ? sx() : G.cx, y = front ? sy() : G.cy;
      const col = a.deny ? C.red : locked ? C.cyan : C.yellow;
      const rr = (150 - 116 * e) * u;                      // reticle radius, closing in

      ctx.save();
      // full-bleed crosshair with a gap around the reticle
      ctx.strokeStyle = rgba(col, 0.42);
      ctx.lineWidth = 1;
      ctx.setLineDash([2 * u, 5 * u]);
      ctx.beginPath();
      ctx.moveTo(0, y); ctx.lineTo(x - rr * 1.25, y);
      ctx.moveTo(x + rr * 1.25, y); ctx.lineTo(G.w, y);
      ctx.moveTo(x, 0); ctx.lineTo(x, y - rr * 1.25);
      ctx.moveTo(x, y + rr * 1.25); ctx.lineTo(x, G.h);
      ctx.stroke();
      ctx.setLineDash([]);

      // edge rulers where the crosshair meets the frame
      ctx.fillStyle = rgba(col, 0.9);
      const m = 5 * u;
      ctx.beginPath();
      ctx.moveTo(x - m, 0); ctx.lineTo(x + m, 0); ctx.lineTo(x, m * 1.5);
      ctx.moveTo(x - m, G.h); ctx.lineTo(x + m, G.h); ctx.lineTo(x, G.h - m * 1.5);
      ctx.moveTo(0, y - m); ctx.lineTo(0, y + m); ctx.lineTo(m * 1.5, y);
      ctx.moveTo(G.w, y - m); ctx.lineTo(G.w, y + m); ctx.lineTo(G.w - m * 1.5, y);
      ctx.fill();

      // counter-rotating segmented rings
      const spin = reduceMotion ? 0 : now / 420;
      for (let i = 0; i < 3; i++) {
        const r = rr * (1 + i * 0.34);
        const segs = 4 + i * 2;
        const gap = 0.32 - i * 0.05;
        ctx.strokeStyle = rgba(col, (0.95 - i * 0.28) * (locked ? 1 - j * 0.5 : 1));
        ctx.lineWidth = (i === 0 ? 2 : 1.2) * u;
        ctx.beginPath();
        for (let q = 0; q < segs; q++) {
          const a0 = (i % 2 ? -spin : spin) * (1 - i * 0.2) + (q / segs) * TAU;
          ctx.moveTo(x + Math.cos(a0 + gap) * r, y + Math.sin(a0 + gap) * r);
          ctx.arc(x, y, r, a0 + gap, a0 + TAU / segs - gap);
        }
        ctx.stroke();
      }
      // cardinal ticks pointing in
      ctx.strokeStyle = rgba(col, 0.95);
      ctx.lineWidth = 1.6 * u;
      ctx.beginPath();
      for (let q = 0; q < 4; q++) {
        const ang = q * TAU / 4;
        ctx.moveTo(x + Math.cos(ang) * rr * 0.62, y + Math.sin(ang) * rr * 0.62);
        ctx.lineTo(x + Math.cos(ang) * rr * 0.9, y + Math.sin(ang) * rr * 0.9);
      }
      ctx.stroke();

      if (locked && !reduceMotion && j < 1) {
        // shutter flash on lock
        ctx.strokeStyle = rgba(C.white, 1 - j);
        ctx.lineWidth = 2.4 * u;
        ctx.beginPath(); ctx.arc(x, y, rr * (1 + 2.6 * j), 0, TAU); ctx.stroke();
        drawBrackets(x, y, rr * (1.5 - 0.5 * j), C.white, 1 - j * 0.6, 0);
      }

      // readout block beside the reticle (flips side near the right edge)
      const fs = G.fontPx;
      const off = rr * 1.68 + fs * 1.6;
      const left = x + off + fs * 22 > G.w;
      const tx = left ? x - off : x + off;
      let ty = y - fs * 2.6;
      ctx.textAlign = left ? "right" : "left";
      ctx.textBaseline = "middle";
      const km = Math.round(d3.geoDistance([G.lon, G.lat], [a.lon, a.lat]) * 6371);
      const head = a.deny ? "NO EXIT NODE" : locked ? "TARGET LOCKED" : "ACQUIRING";
      ctx.font = `700 ${fs * 0.95}px "JetBrains Mono", ui-monospace, monospace`;
      ctx.fillStyle = rgba(col, 1);
      ctx.fillText(`${head} // ${a.code}`, tx, ty);
      ty += fs * 2.3;
      ctx.font = `700 ${fs * 2.2}px "Oxanium", "JetBrains Mono", monospace`;
      ctx.shadowColor = rgba(col, 0.9); ctx.shadowBlur = 14;
      ctx.fillStyle = rgba(C.white, 0.96);
      ctx.fillText(String(a.name).toUpperCase(), tx, ty);
      ctx.shadowBlur = 0;
      ty += fs * 2.2;
      ctx.font = `500 ${fs * 0.95}px "JetBrains Mono", ui-monospace, monospace`;
      ctx.fillStyle = rgba(C.ice, 0.85);
      if (a.sub) { ctx.fillText(a.sub, tx, ty); ty += fs * 1.6; }
      ctx.fillStyle = rgba(col, 0.85);
      ctx.fillText(locked || a.deny && k >= 1 ? "SLEW COMPLETE" : `SLEW Δ ${km.toLocaleString("en-US")} KM`, tx, ty);
      ctx.restore();
    }

    const labels = [];
    function pushLabel(x, y, code, text, col, strong) {
      labels.push({ x, y, code, text, col, strong });
    }

    function drawBeacons(now) {
      const u = G.fontPx / 11;
      for (const entry of G.poolList) {
        p3(entry.lon, entry.lat);
        if (pz <= 0.03) continue;
        const x = sx(), y = sy();
        const st = stateOf(entry.code);
        const hot = G.highlight === entry.code || (G.hover && G.hover.code === entry.code);
        if (!st) {
          // available exit node, not locked: hollow marker
          drawDiamond(x, y, (hot ? 5 : 3.4) * u, null, rgba(C.cyan, hot ? 1 : 0.6));
          if (hot && !(G.acq && G.acq.code === entry.code)) pushLabel(x, y, entry.code, "AVAILABLE", C.cyan, false);
          continue;
        }
        const col = STATE_COLOR[st];
        const rec = G.run.get(entry.code);
        // radar pings
        if (!reduceMotion && st !== "unreached") {
          const rings = st === "active" ? 3 : 1;
          const period = st === "active" ? 1300 : 2600;
          for (let k = 0; k < rings; k++) {
            const ph = frac((now / period) + k / rings + entry.lon / 97);
            ctx.strokeStyle = rgba(col, (1 - ph) * (st === "active" ? 0.9 : 0.55));
            ctx.lineWidth = 1.3 * u;
            ctx.beginPath();
            ctx.arc(x, y, (5 + ph * (st === "active" ? 30 : 18)) * u, 0, TAU);
            ctx.stroke();
          }
        }
        if (st === "active" && !reduceMotion) drawBrackets(x, y, 13 * u, col, 0.95, now / 520);
        if (rec && rec.cls !== "active" && now - rec.changedAt < 700 && !reduceMotion) {
          const k = (now - rec.changedAt) / 700;        // state-change flash
          ctx.strokeStyle = rgba(col, 1 - k);
          ctx.lineWidth = 2 * u;
          ctx.beginPath(); ctx.arc(x, y, (8 + 46 * k) * u, 0, TAU); ctx.stroke();
        }
        ctx.shadowColor = rgba(col, 1); ctx.shadowBlur = 12;
        drawDiamond(x, y, 4.6 * u, rgba(col, 1), null);
        ctx.shadowBlur = 0;
        drawDiamond(x, y, 1.8 * u, "#04060b", null);

        // lock-on animation right after a territory is locked
        const lt = G.locks.get(entry.code);
        if (lt != null) {
          const k = (now - lt) / 650;
          if (k >= 1 || reduceMotion) G.locks.delete(entry.code);
          else drawBrackets(x, y, (58 - 44 * easeInOut(k)) * u, C.white, 1 - k * 0.4, (1 - k) * 0.9);
        }
        const text = rec ? rec.text : "LOCKED";
        if (!(G.acq && G.acq.code === entry.code)) pushLabel(x, y, entry.code, text, col, true);
      }

      // origin
      p3(G.origin.lon, G.origin.lat);
      if (pz > 0.03) {
        const x = sx(), y = sy();
        const col = G.synth ? C.violet : (STATE_COLOR[G.originCls] || C.ice);
        if (!reduceMotion) {
          const ph = (now / (G.running ? 900 : 2200)) % 1;
          ctx.strokeStyle = rgba(col, 1 - ph);
          ctx.lineWidth = 1.4 * u;
          ctx.beginPath(); ctx.arc(x, y, (4 + ph * (G.synth ? 34 : 20)) * u, 0, TAU); ctx.stroke();
        }
        ctx.strokeStyle = rgba(col, 0.95); ctx.lineWidth = 1.4 * u;
        const r = 7 * u;
        ctx.beginPath();
        ctx.moveTo(x - r * 1.7, y); ctx.lineTo(x - r * 0.6, y);
        ctx.moveTo(x + r * 0.6, y); ctx.lineTo(x + r * 1.7, y);
        ctx.moveTo(x, y - r * 1.7); ctx.lineTo(x, y - r * 0.6);
        ctx.moveTo(x, y + r * 0.6); ctx.lineTo(x, y + r * 1.7);
        ctx.stroke();
        ctx.beginPath(); ctx.arc(x, y, r, 0, TAU); ctx.stroke();
        ctx.fillStyle = rgba(col, 1);
        ctx.beginPath(); ctx.arc(x, y, 2.2 * u, 0, TAU); ctx.fill();
        pushLabel(x, y, "◎", G.originText, col, false);
      }
    }

    function drawLabels() {
      const fs = G.fontPx;
      const padX = fs * 0.55, bh = fs * 1.85;
      const placed = [];
      labels.sort((a, b) => a.y - b.y);
      ctx.textBaseline = "middle";
      for (const L of labels) {
        let ux = L.x - G.cx, uy = L.y - G.cy;
        const d = Math.hypot(ux, uy);
        if (d < G.R * 0.12) { ux = 0.7; uy = -0.7; } else { ux /= d; uy /= d; }
        const reach = fs * 2.6 + G.R * 0.04;
        ctx.font = `700 ${fs}px "JetBrains Mono", ui-monospace, monospace`;
        const wCode = ctx.measureText(L.code).width;
        ctx.font = `500 ${fs * 0.86}px "JetBrains Mono", ui-monospace, monospace`;
        const wText = L.text ? ctx.measureText(L.text).width : 0;
        const bw = padX * 2 + wCode + (L.text ? padX + wText : 0);
        const ax = L.x + ux * reach;
        let ay = L.y + uy * reach;
        let bx = ux >= 0 ? ax : ax - bw;
        bx = clamp(bx, 4, G.w - bw - 4);
        ay = clamp(ay, bh / 2 + 4, G.h - bh / 2 - 4);
        for (let tries = 0; tries < 8; tries++) {
          const hit = placed.find((p) => bx < p.x + p.w + 4 && bx + bw + 4 > p.x && ay - bh / 2 < p.y + p.h + 3 && ay + bh / 2 + 3 > p.y);
          if (!hit) break;
          ay = hit.y + hit.h + bh / 2 + 4;
        }
        const by = ay - bh / 2;
        placed.push({ x: bx, y: by, w: bw, h: bh });

        // leader
        ctx.strokeStyle = rgba(L.col, 0.55); ctx.lineWidth = 1;
        ctx.beginPath();
        ctx.moveTo(L.x + ux * fs * 0.7, L.y + uy * fs * 0.7);
        ctx.lineTo(ux >= 0 ? bx : bx + bw, ay);
        ctx.stroke();

        // chamfered tag
        const c = fs * 0.45;
        ctx.beginPath();
        ctx.moveTo(bx, by); ctx.lineTo(bx + bw - c, by); ctx.lineTo(bx + bw, by + c);
        ctx.lineTo(bx + bw, by + bh); ctx.lineTo(bx + c, by + bh); ctx.lineTo(bx, by + bh - c);
        ctx.closePath();
        ctx.fillStyle = "rgba(4,7,13,0.88)";
        ctx.fill();
        ctx.strokeStyle = rgba(L.col, L.strong ? 0.9 : 0.5); ctx.lineWidth = 1;
        ctx.stroke();
        ctx.fillStyle = rgba(L.col, 1);
        ctx.fillRect(bx, by, 2, bh - c);

        ctx.textAlign = "left";
        ctx.font = `700 ${fs}px "JetBrains Mono", ui-monospace, monospace`;
        ctx.fillStyle = rgba(L.col, 1);
        ctx.fillText(L.code, bx + padX, ay + 0.5);
        if (L.text) {
          ctx.font = `500 ${fs * 0.86}px "JetBrains Mono", ui-monospace, monospace`;
          ctx.fillStyle = "rgba(205,222,240,0.9)";
          ctx.fillText(L.text, bx + padX + wCode + padX, ay + 0.5);
        }
      }
      labels.length = 0;
    }

    function drawHud(now) {
      const R = G.R, u = G.fontPx / 11;
      const hot = G.running;
      const col = G.synth ? C.violet : hot ? C.yellow : C.cyan;
      ctx.save();
      ctx.translate(G.cx, G.cy);

      // bearing ring — geared to the globe's own rotation
      const rot = -G.lon * RAD;
      ctx.strokeStyle = rgba(C.cyan, 0.34);
      ctx.lineWidth = 1;
      ctx.beginPath();
      for (let i = 0; i < 72; i++) {
        const a = rot + i * 5 * RAD;
        const long = i % 6 === 0;
        const r0 = R + (long ? 7 : 11) * u, r1 = R + 15 * u;
        ctx.moveTo(Math.cos(a) * r0, Math.sin(a) * r0);
        ctx.lineTo(Math.cos(a) * r1, Math.sin(a) * r1);
      }
      ctx.stroke();
      ctx.font = `500 ${G.fontPx * 0.72}px "JetBrains Mono", ui-monospace, monospace`;
      ctx.fillStyle = rgba(C.cyan, 0.42);
      ctx.textAlign = "center"; ctx.textBaseline = "middle";
      for (let i = 0; i < 12; i++) {
        const a = rot + i * 30 * RAD;
        const r = R + 25 * u;
        ctx.fillText(String(i * 30).padStart(3, "0"), Math.cos(a) * r, Math.sin(a) * r);
      }

      // counter-rotating sweep arcs
      const spin = reduceMotion ? 0 : now / (hot ? 900 : 5200);
      ctx.lineWidth = 1.6 * u;
      ctx.strokeStyle = rgba(col, hot ? 0.9 : 0.5);
      const r2 = R + 36 * u;
      for (let k = 0; k < 3; k++) {
        const a0 = spin + (k * TAU) / 3;
        ctx.beginPath(); ctx.arc(0, 0, r2, a0, a0 + 0.62); ctx.stroke();
      }
      ctx.lineWidth = 1;
      ctx.strokeStyle = rgba(col, 0.3);
      ctx.setLineDash([2, 6]);
      ctx.beginPath(); ctx.arc(0, 0, R + 42 * u, 0, TAU); ctx.stroke();
      ctx.setLineDash([]);
      const r3 = R + 42 * u;
      ctx.strokeStyle = rgba(col, hot ? 0.8 : 0.4);
      ctx.lineWidth = 2.4 * u;
      for (let k = 0; k < 2; k++) {
        const a0 = -spin * 0.6 + k * Math.PI;
        ctx.beginPath(); ctx.arc(0, 0, r3, a0, a0 + 0.24); ctx.stroke();
      }
      ctx.restore();
    }

    function draw(now) {
      const R = G.R = G.baseR * G.zoom;
      G.sinLat = Math.sin(G.lat * RAD); G.cosLat = Math.cos(G.lat * RAD);
      projection.scale(R).translate([G.cx, G.cy]).rotate([-G.lon, -G.lat, 0]);

      ctx.setTransform(G.dpr, 0, 0, G.dpr, 0, 0);
      ctx.clearRect(0, 0, G.w, G.h);
      const cx = G.cx, cy = G.cy;

      // atmosphere
      const tint = G.synth ? C.violet : G.running ? C.yellow : C.cyan;
      let g = ctx.createRadialGradient(cx, cy, R * 0.92, cx, cy, R * 1.24);
      g.addColorStop(0, rgba(tint, 0));
      g.addColorStop(0.3, rgba(tint, G.running ? 0.3 : 0.22));
      g.addColorStop(1, rgba(tint, 0));
      ctx.fillStyle = g;
      ctx.beginPath(); ctx.arc(cx, cy, R * 1.24, 0, TAU); ctx.fill();

      // sphere body
      g = ctx.createRadialGradient(cx - R * 0.38, cy - R * 0.42, R * 0.05, cx, cy, R * 1.05);
      g.addColorStop(0, "#0d2233");
      g.addColorStop(0.55, "#06101c");
      g.addColorStop(1, "#02050b");
      ctx.fillStyle = g;
      ctx.beginPath(); ctx.arc(cx, cy, R, 0, TAU); ctx.fill();

      // graticule
      ctx.beginPath(); path(graticule);
      ctx.strokeStyle = "rgba(0,229,255,0.065)"; ctx.lineWidth = 1; ctx.stroke();

      drawDots(now);

      if (G.borders) {
        ctx.beginPath(); path(G.borders);
        ctx.strokeStyle = "rgba(120,200,255,0.13)"; ctx.lineWidth = 0.8; ctx.stroke();
        ctx.beginPath(); path(G.coast);
        ctx.strokeStyle = "rgba(0,229,255,0.36)"; ctx.lineWidth = 1; ctx.stroke();
      }

      // exit-node territories
      for (const entry of G.poolList) {
        if (!entry.rec) continue;
        const st = stateOf(entry.code);
        if (!st) {
          drawShape(entry.rec, rgba(C.cyan, 0.045), rgba(C.cyan, 0.4), 1, null);
          continue;
        }
        const col = STATE_COLOR[st];
        let fa = 0.17, sa = 0.95;
        if (st === "active" && !reduceMotion) fa = 0.16 + 0.12 * Math.sin(now / 170);
        if (st === "unreached") { fa = 0.06; sa = 0.5; }
        const lt = G.locks.get(entry.code);
        if (lt != null && !reduceMotion) fa += 0.5 * (1 - clamp((now - lt) / 650, 0, 1));
        drawShape(entry.rec, rgba(col, fa), rgba(col, sa), 1.5, st === "unreached" ? null : rgba(col, 0.9));
      }

      // hovered / search-highlighted territory outline
      const hov = G.hover;
      let hot = hov && hov.rec ? hov : null;
      if (!hot && G.highlight) {
        const entry = G.pool.get(G.highlight);
        const rec = entry ? entry.rec : G.features.find((r) => r.a2 === G.highlight);
        if (rec) hot = { rec, inPool: !!entry };
      }
      if (hot) {
        if (hot.inPool) drawShape(hot.rec, "rgba(255,255,255,0.13)", "rgba(255,255,255,0.95)", 1.6, "rgba(0,229,255,0.9)");
        else {
          ctx.setLineDash([4, 4]);
          drawShape(hot.rec, rgba(C.red, 0.1), rgba(C.red, 0.85), 1.2, null);
          ctx.setLineDash([]);
        }
      }

      // scan sweep across the disc while a run is in flight
      if ((G.running || G.synth) && !reduceMotion) {
        ctx.save();
        ctx.beginPath(); ctx.arc(cx, cy, R, 0, TAU); ctx.clip();
        ctx.globalCompositeOperation = "lighter";
        const band = R * 0.55;
        const xx = cx - R - band + ((now / 2600) % 1) * (2 * R + band);
        const sg = ctx.createLinearGradient(xx, 0, xx + band, 0);
        sg.addColorStop(0, rgba(tint, 0));
        sg.addColorStop(0.9, rgba(tint, 0.1));
        sg.addColorStop(0.99, rgba(tint, 0.3));
        sg.addColorStop(1, rgba(tint, 0));
        ctx.fillStyle = sg;
        ctx.fillRect(xx, cy - R, band, 2 * R);
        ctx.restore();
      }

      // limb
      ctx.beginPath(); ctx.arc(cx, cy, R, 0, TAU);
      ctx.strokeStyle = rgba(tint, 0.55); ctx.lineWidth = 1.2; ctx.stroke();

      drawArcs(now);
      drawBeacons(now);
      drawLabels();
      if (G.acq) drawAcquire(now);
      drawHud(now);
    }

    /* ---------------------------------------------------------------- loop */
    let last = performance.now();
    function frame(now) {
      requestAnimationFrame(frame);
      const dt = Math.min(0.05, (now - last) / 1000);
      last = now;
      if (!G.visible || document.hidden || G.w < 40) return;
      step(now, dt);
      draw(now);
    }

    if (typeof IntersectionObserver !== "undefined") {
      new IntersectionObserver((entries) => {
        for (const e of entries) G.visible = e.isIntersecting;
      }).observe(canvas);
    }
    // Resizing a canvas wipes it; repaint at once so an off-screen globe never sits blank.
    const resized = () => { resize(); if (G.w >= 40) draw(performance.now()); };
    if (typeof ResizeObserver !== "undefined") new ResizeObserver(resized).observe(wrap);
    window.addEventListener("resize", resized);
    resize();
    canvas.style.cursor = "grab";
    requestAnimationFrame(frame);

    return {
      setWorld, setPool, setSelected, setRun, clearRun, setRunning, setSynth, setOrigin,
      flyToCode, flyToPoint, highlight, zoomBy, resetView, territories, resize,
      acquire, endAcquire,
      hasShape: (code) => !!(G.pool.get(code) && G.pool.get(code).rec),
      debug: () => ({
        lon: G.lon, lat: G.lat, zoom: G.zoom, R: G.R, cx: G.cx, cy: G.cy,
        acquiring: G.acq ? G.acq.code : null,
        dots: G.dots ? G.dots.n : 0, features: G.features.length,
        run: [...G.run.entries()].map(([k, v]) => [k, v.cls]),
        screen: (code) => {
          const entry = G.pool.get(code);
          if (!entry) return null;
          p3(entry.lon, entry.lat);
          return { x: sx(), y: sy(), front: pz > 0.03 };
        },
      }),
    };
  }

  window.GRDGlobe = { create, A2_TO_NUM, NUM_TO_A2 };
})();
