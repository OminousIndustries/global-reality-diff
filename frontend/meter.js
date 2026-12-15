/* ============================================================================
   GLOBAL REALITY DIFF — divergence reactor.
   SVG gauge + "hyperlink lattice": a segmented 270° divergence ring around a
   core, with one node per region orbiting it. Node distance from the core and
   the links between nodes are computed from the synthesis itself (shared
   consensus points, exclusive blind spots, overlapping entities, sentiment) —
   see computeLattice(). Nothing here invents data; before a synthesis lands
   the lattice only mirrors live region status.

   Exposes window.GRDMeter.create({ svg, onValue, onHover }) and
   window.GRDMeter.computeLattice(diff, codes).
   ========================================================================== */

"use strict";

(() => {
  const NS = "http://www.w3.org/2000/svg";
  const RAD = Math.PI / 180;
  const clamp = (v, lo, hi) => Math.max(lo, Math.min(hi, v));
  const easeOutCubic = (t) => 1 - Math.pow(1 - t, 3);

  const CX = 360, CY = 360;
  const SEG_N = 60, A0 = 135, SWEEP = 270;
  const R_SEG = 150, SEG_W = 22;
  const R_DISC = 190, R_CLEAR = 206, R_TETHER = 193;
  const R_NODE_MIN = 232, R_NODE_MAX = 294, R_NODE_REST = 262, HEX = 24;

  function s(tag, attrs = {}, parent = null) {
    const node = document.createElementNS(NS, tag);
    for (const [k, v] of Object.entries(attrs)) node.setAttribute(k, v);
    if (parent) parent.append(node);
    return node;
  }
  const polar = (r, deg) => [CX + r * Math.cos(deg * RAD), CY + r * Math.sin(deg * RAD)];
  const f1 = (n) => n.toFixed(1);

  function arcD(r, a0, a1) {
    const [x0, y0] = polar(r, a0);
    const [x1, y1] = polar(r, a1);
    const large = Math.abs(a1 - a0) > 180 ? 1 : 0;
    return `M ${f1(x0)} ${f1(y0)} A ${r} ${r} 0 ${large} 1 ${f1(x1)} ${f1(y1)}`;
  }

  function hexPoints(r) {
    const pts = [];
    for (let i = 0; i < 6; i++) {
      const a = (60 * i - 90) * RAD;
      pts.push(`${f1(r * Math.cos(a))},${f1(r * Math.sin(a))}`);
    }
    return pts.join(" ");
  }

  const bandOfValue = (v) => (v <= 30 ? "consensus" : v <= 65 ? "regional_shift" : "major_split");

  /* ---------------------------------------------------------------------
     Lattice maths — everything is derived from the validated Reality Diff.
       align   share of consensus points a region supports
       drift   0 (inside shared reality) .. 1 (isolated / blocked)
       affinity (pair) weighted blend of: co-supported consensus points,
                absence of blind spots only one of the two sees, sentiment
                agreement and key-entity overlap.
     --------------------------------------------------------------------- */
  function computeLattice(diff, codes) {
    const regions = new Map();
    for (const r of diff.per_region || []) {
      const code = String(r.country_code || "").toUpperCase();
      if (code) regions.set(code, r);
    }
    const inRun = new Set(codes);
    const consensus = (diff.global_consensus || []).map((c) => {
      const set = new Set((c.supporting_regions || []).map((x) => String(x).toUpperCase()).filter((x) => inRun.has(x)));
      return set.size ? set : new Set(codes);
    });
    const spots = (diff.regional_blind_spots || [])
      .map((b) => new Set((b.regions || []).map((x) => String(x).toUpperCase()).filter((x) => inRun.has(x))))
      .filter((set) => set.size);
    const ents = new Map();
    for (const code of codes) {
      const r = regions.get(code);
      ents.set(code, new Set(((r && r.key_entities) || []).map((e) => String(e).toLowerCase().trim()).filter(Boolean)));
    }
    const lean = (sent) => (sent === "positive" ? 1 : sent === "mixed" ? 0.5 : sent === "skeptical" ? -0.5 : sent === "negative" ? -1 : null);

    const nodes = new Map();
    for (const code of codes) {
      const r = regions.get(code);
      const sentiment = r ? String(r.sentiment || "mixed") : "blocked";
      const dead = !r || sentiment === "blocked";
      const supported = consensus.filter((set) => set.has(code)).length;
      const align = consensus.length ? supported / consensus.length : null;
      const solo = spots.filter((set) => set.has(code)).length;
      const soloShare = spots.length ? solo / spots.length : 0;
      const drift = dead ? 1 : clamp(0.65 * (align == null ? 0.5 : 1 - align) + 0.35 * soloShare, 0, 1);
      nodes.set(code, { code, sentiment, dead, align, supported, solo, drift });
    }

    const links = [];
    for (let i = 0; i < codes.length; i++) {
      for (let j = i + 1; j < codes.length; j++) {
        const a = codes[i], b = codes[j];
        const na = nodes.get(a), nb = nodes.get(b);
        if (na.dead || nb.dead) { links.push({ a, b, affinity: null, cls: "dead", shared: 0, exclusive: 0, entities: 0 }); continue; }
        const shared = consensus.filter((set) => set.has(a) && set.has(b)).length;
        const exclusive = spots.filter((set) => set.has(a) !== set.has(b)).length;
        const ea = ents.get(a), eb = ents.get(b);
        let common = 0;
        for (const e of ea) if (eb.has(e)) common++;
        const union = ea.size + eb.size - common;
        const la = lean(na.sentiment), lb = lean(nb.sentiment);
        const parts = [];
        if (consensus.length) parts.push([shared / consensus.length, 0.45]);
        if (spots.length) parts.push([1 - exclusive / spots.length, 0.25]);
        if (la != null && lb != null) parts.push([1 - Math.abs(la - lb) / 2, 0.15]);
        if (union > 0) parts.push([common / union, 0.15]);
        const wsum = parts.reduce((acc, p) => acc + p[1], 0);
        const affinity = wsum ? parts.reduce((acc, p) => acc + p[0] * p[1], 0) / wsum : 0.5;
        const cls = affinity >= 0.66 ? "sync" : affinity >= 0.42 ? "drift" : "split";
        links.push({ a, b, affinity, cls, shared, exclusive, entities: common });
      }
    }
    return { nodes, links, consensus: consensus.length, spots: spots.length };
  }

  function create(opts) {
    const svg = opts.svg;
    const reduceMotion = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    svg.textContent = "";

    /* ------------------------------------------------------------ statics */
    const defs = s("defs", {}, svg);
    const glow = s("filter", { id: "rx-glow", filterUnits: "userSpaceOnUse", x: 0, y: 0, width: 720, height: 720 }, defs);
    s("feGaussianBlur", { stdDeviation: 7, result: "b" }, glow);
    const merge = s("feMerge", {}, glow);
    s("feMergeNode", { in: "b" }, merge);
    s("feMergeNode", { in: "b" }, merge);
    const core = s("radialGradient", { id: "rx-core", cx: "50%", cy: "42%", r: "62%" }, defs);
    s("stop", { offset: "0", "stop-color": "#0c1c2c" }, core);
    s("stop", { offset: "1", "stop-color": "#04070d" }, core);

    const gDeco = s("g", { class: "rx-deco" }, svg);
    s("circle", { class: "rx-outer", cx: CX, cy: CY, r: 346 }, gDeco);
    s("circle", { class: "rx-orbit", cx: CX, cy: CY, r: R_NODE_MIN }, gDeco);
    s("circle", { class: "rx-orbit", cx: CX, cy: CY, r: R_NODE_MAX }, gDeco);
    s("circle", { class: "rx-orbit rx-orbit-rest", cx: CX, cy: CY, r: R_NODE_REST }, gDeco);

    const gLinks = s("g", { class: "rx-links" }, svg);
    const gTethers = s("g", { class: "rx-tethers" }, svg);

    s("circle", { class: "rx-disc", cx: CX, cy: CY, r: R_DISC }, svg);
    const glowArc = s("path", { class: "rx-glowarc", filter: "url(#rx-glow)", d: "" }, svg);

    const gSeg = s("g", { class: "rx-segs" }, svg);
    const segs = [];
    const step = SWEEP / SEG_N;
    for (let i = 0; i < SEG_N; i++) {
      const v = ((i + 0.5) / SEG_N) * 100;
      const seg = s("path", {
        class: `seg seg-${bandOfValue(v)}`,
        d: arcD(R_SEG, A0 + i * step + 0.75, A0 + (i + 1) * step - 0.75),
        style: `--i:${i}`,
      }, gSeg);
      segs.push(seg);
    }

    // band zone rails + threshold ticks
    const gScale = s("g", { class: "rx-scale" }, svg);
    const ang = (v) => A0 + (SWEEP * v) / 100;
    s("path", { class: "zone zone-consensus", d: arcD(R_SEG + 17, ang(0), ang(30) - 0.8) }, gScale);
    s("path", { class: "zone zone-regional_shift", d: arcD(R_SEG + 17, ang(30) + 0.8, ang(65) - 0.8) }, gScale);
    s("path", { class: "zone zone-major_split", d: arcD(R_SEG + 17, ang(65) + 0.8, ang(100)) }, gScale);
    for (const v of [0, 30, 65, 100]) {
      const [x0, y0] = polar(R_SEG - 15, ang(v));
      const [x1, y1] = polar(R_SEG - 21, ang(v));
      s("line", { class: "rx-tick", x1: f1(x0), y1: f1(y0), x2: f1(x1), y2: f1(y1) }, gScale);
      const [tx, ty] = polar(R_SEG - 33, ang(v));
      const t = s("text", { class: "rx-ticklabel", x: f1(tx), y: f1(ty + 4), "text-anchor": "middle" }, gScale);
      t.textContent = String(v);
    }

    s("circle", { class: "rx-coredisc", cx: CX, cy: CY, r: 104, fill: "url(#rx-core)" }, svg);
    s("circle", { class: "rx-ring r1", cx: CX, cy: CY, r: 110 }, svg);
    s("circle", { class: "rx-ring r2", cx: CX, cy: CY, r: 118 }, svg);

    const pointer = s("g", { class: "rx-pointer", transform: `rotate(${A0} ${CX} ${CY})` }, svg);
    s("path", { d: `M ${CX + R_SEG + 14} ${CY} l 14 -7 v 14 z` }, pointer);

    const gNodes = s("g", { class: "rx-nodes" }, svg);

    /* ------------------------------------------------------------- state */
    const M = {
      codes: [],
      nodes: new Map(),   // code -> {code, ang, r, r0, r1, g, hex, sub, tether, cls}
      links: [],          // {a, b, g, base, flow, hit, mark, cls}
      value: 0,
      band: "",
      raf: null,
    };

    /* ------------------------------------------------------------ layout */
    function nodeXY(n) { return polar(n.r, n.ang); }

    function linkD(na, nb) {
      const [ax, ay] = nodeXY(na);
      const [bx, by] = nodeXY(nb);
      const mx = (ax + bx) / 2 - CX, my = (ay + by) / 2 - CY;
      const m = Math.hypot(mx, my);
      let ux, uy;
      if (m > 6) { ux = mx / m; uy = my / m; } else {
        const dx = bx - ax, dy = by - ay;
        const d = Math.hypot(dx, dy) || 1;
        ux = -dy / d; uy = dx / d;
      }
      // quadratic whose midpoint clears the gauge disc (links ride the annulus)
      const want = Math.max(m * 1.05, R_CLEAR);
      const cr = 2 * want - m;
      const cx = CX + ux * cr, cy = CY + uy * cr;
      return { d: `M ${f1(ax)} ${f1(ay)} Q ${f1(cx)} ${f1(cy)} ${f1(bx)} ${f1(by)}`, mid: [CX + ux * want, CY + uy * want] };
    }

    function layout() {
      for (const n of M.nodes.values()) {
        const [x, y] = nodeXY(n);
        n.g.setAttribute("transform", `translate(${f1(x)} ${f1(y)})`);
        const [tx, ty] = polar(R_TETHER, n.ang);
        const [ex, ey] = polar(n.r - HEX - 3, n.ang);
        n.tether.setAttribute("d", `M ${f1(tx)} ${f1(ty)} L ${f1(ex)} ${f1(ey)}`);
        n.tetherFlow.setAttribute("d", `M ${f1(ex)} ${f1(ey)} L ${f1(tx)} ${f1(ty)}`);
      }
      for (const L of M.links) {
        const { d, mid } = linkD(M.nodes.get(L.a), M.nodes.get(L.b));
        L.base.setAttribute("d", d);
        L.flow.setAttribute("d", d);
        L.hit.setAttribute("d", d);
        L.mark.setAttribute("transform", `translate(${f1(mid[0])} ${f1(mid[1])})`);
      }
    }

    function setNodes(codes) {
      const same = codes.length === M.codes.length && codes.every((c, i) => c === M.codes[i]);
      if (same) return;
      M.codes = codes.slice();
      gNodes.textContent = "";
      gLinks.textContent = "";
      gTethers.textContent = "";
      M.nodes.clear();
      M.links = [];
      const n = codes.length;
      codes.forEach((code, i) => {
        const a = -90 + (n ? (360 / n) * i : 0);
        const uy = Math.sin(a * RAD);
        const g = s("g", { class: "rnode st-dormant", "data-code": code }, gNodes);
        s("circle", { class: "rn-halo", r: HEX + 9 }, g);
        s("polygon", { class: "rn-hex", points: hexPoints(HEX) }, g);
        const label = s("text", { class: "rn-code", y: 5, "text-anchor": "middle" }, g);
        label.textContent = code === "LOCAL" ? "LOC" : code;
        // status caption: radially outward for top/bottom nodes, below otherwise
        const subY = Math.abs(uy) > 0.5 ? (uy < 0 ? -(HEX + 12) : HEX + 22) : HEX + 22;
        const sub = s("text", { class: "rn-sub", y: subY, "text-anchor": "middle" }, g);
        const tether = s("path", { class: "rx-tether" }, gTethers);
        const tetherFlow = s("path", { class: "rx-tether-flow" }, gTethers);
        const node = { code, ang: a, r: R_NODE_REST, r0: R_NODE_REST, r1: R_NODE_REST, g, sub, tether, tetherFlow, cls: "dormant" };
        g.addEventListener("pointerenter", () => opts.onHover && opts.onHover({ type: "node", code }));
        g.addEventListener("pointerleave", () => opts.onHover && opts.onHover(null));
        M.nodes.set(code, node);
      });
      for (let i = 0; i < n; i++) {
        for (let j = i + 1; j < n; j++) {
          const a = codes[i], b = codes[j];
          const g = s("g", { class: "rlink st-idle", "data-a": a, "data-b": b }, gLinks);
          const base = s("path", { class: "rl-base" }, g);
          const flow = s("path", { class: "rl-flow", style: `--k:${(i * 7 + j * 13) % 10}` }, g);
          const mark = s("g", { class: "rl-mark" }, g);
          s("path", { d: "M -5 -5 L 5 5 M 5 -5 L -5 5" }, mark);
          const hit = s("path", { class: "rl-hit" }, g);
          hit.addEventListener("pointerenter", () => opts.onHover && opts.onHover({ type: "link", a, b }));
          hit.addEventListener("pointerleave", () => opts.onHover && opts.onHover(null));
          M.links.push({ a, b, g, base, flow, hit, mark, cls: "idle" });
        }
      }
      svg.dataset.nodes = String(n);
      layout();
    }

    function setNodeState(code, cls, sub) {
      const n = M.nodes.get(code);
      if (!n) return;
      n.cls = cls;
      const k = cls.startsWith("sent-") ? cls : `st-${cls}`;
      n.g.setAttribute("class", `rnode ${k}`);
      n.tether.setAttribute("class", `rx-tether ${k}`);
      n.tetherFlow.setAttribute("class", `rx-tether-flow ${k}`);
      if (sub != null) n.sub.textContent = sub;
    }

    function setLinkClass(L, cls, strength) {
      L.cls = cls;
      L.g.setAttribute("class", `rlink st-${cls}`);
      L.g.style.setProperty("--w", String(strength == null ? 0.4 : strength));
    }

    /* ------------------------------------------------------------- gauge */
    function paintValue(v) {
      M.value = v;
      const lit = Math.round((v / 100) * SEG_N);
      for (let i = 0; i < SEG_N; i++) {
        const on = i < lit;
        if (segs[i].classList.contains("lit") !== on) segs[i].classList.toggle("lit", on);
        segs[i].classList.toggle("tip", on && i === lit - 1);
      }
      const a = A0 + (SWEEP * v) / 100;
      pointer.setAttribute("transform", `rotate(${f1(a)} ${CX} ${CY})`);
      glowArc.setAttribute("d", v > 0.5 ? arcD(R_SEG, A0, a) : "");
      if (opts.onValue) opts.onValue(v);
    }

    function tween(dur, apply, done) {
      if (M.raf) cancelAnimationFrame(M.raf);
      if (reduceMotion) dur = 1;
      const t0 = performance.now();
      const tick = (now) => {
        const t = clamp((now - t0) / dur, 0, 1);
        apply(easeOutCubic(t));
        if (t < 1) M.raf = requestAnimationFrame(tick);
        else { M.raf = null; if (done) done(); }
      };
      M.raf = requestAnimationFrame(tick);
    }

    function setBand(band) {
      M.band = band || "";
      svg.dataset.band = M.band;
    }

    function setSynth(on) { svg.classList.toggle("is-synth", !!on); }

    /* Apply a finished synthesis: sweep the ring to the score while nodes
       glide out to their drift orbit and links resolve. */
    function setResult({ score, band, lattice }) {
      setSynth(false);
      setBand(band);
      const spread = clamp(score / 100, 0, 1);
      for (const n of M.nodes.values()) {
        const info = lattice.nodes.get(n.code);
        n.r0 = n.r;
        const drift = info ? info.drift : 1;
        const k = info && info.dead ? 1 : clamp(0.55 * spread + 0.45 * drift, 0, 1);
        n.r1 = R_NODE_MIN + (R_NODE_MAX - R_NODE_MIN) * k;
        if (info) {
          const cls = info.dead ? "blocked" : `sent-${info.sentiment}`;
          setNodeState(n.code, cls, info.dead ? "NO SIGNAL" : info.sentiment.toUpperCase());
          n.g.classList.add("resolved");
          n.tether.style.setProperty("--w", String(info.dead ? 0.1 : 1 - info.drift));
        }
      }
      const byPair = new Map(lattice.links.map((l) => [`${l.a}|${l.b}`, l]));
      for (const L of M.links) {
        const info = byPair.get(`${L.a}|${L.b}`) || byPair.get(`${L.b}|${L.a}`);
        if (!info) { setLinkClass(L, "idle"); continue; }
        setLinkClass(L, info.cls, info.affinity == null ? 0.2 : Math.abs(info.affinity - 0.5) * 2);
      }
      const from = M.value;
      svg.classList.add("is-reveal");
      tween(1700, (e) => {
        paintValue(from + (score - from) * e);
        for (const n of M.nodes.values()) n.r = n.r0 + (n.r1 - n.r0) * e;
        layout();
      }, () => {
        svg.classList.remove("is-reveal");
        svg.classList.add("is-live");
      });
    }

    function reset() {
      if (M.raf) { cancelAnimationFrame(M.raf); M.raf = null; }
      setSynth(false);
      setBand("");
      svg.classList.remove("is-live", "is-reveal");
      paintValue(0);
      for (const n of M.nodes.values()) {
        n.r = n.r0 = n.r1 = R_NODE_REST;
        setNodeState(n.code, "dormant", "");
        n.g.classList.remove("resolved");
      }
      for (const L of M.links) setLinkClass(L, "idle");
      layout();
    }

    function focus(sel) {
      const on = !!sel;
      svg.classList.toggle("has-focus", on);
      for (const L of M.links) {
        const hit = on && (sel.type === "link"
          ? ((L.a === sel.a && L.b === sel.b) || (L.a === sel.b && L.b === sel.a))
          : (L.a === sel.code || L.b === sel.code));
        L.g.classList.toggle("focus", !!hit);
      }
      for (const n of M.nodes.values()) {
        const hit = on && (sel.type === "link" ? (n.code === sel.a || n.code === sel.b) : n.code === sel.code);
        n.g.classList.toggle("focus", !!hit);
      }
    }

    paintValue(0);

    return {
      setNodes, setNodeState, setSynth, setBand, setResult, reset, focus,
      value: () => M.value,
      codes: () => M.codes.slice(),
    };
  }

  window.GRDMeter = { create, computeLattice };
})();
