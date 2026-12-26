// SPDX-License-Identifier: Apache-2.0
// Copyright 2026 Tin Balloon LLC
//
// Cairn ATMS explorer. Vanilla ES module, no dependencies.

import { FALSE_ID, envKey, indexState, isBridge, name, envNames, holdsIn, containedNogoods, support, nogoodOrigin, diffStates, describeEvent } from "./logic.js";
import { layoutGraph, curve, textWidth } from "./layout.js";
import { LiveSource, StaticSource } from "./sources.js";

const $ = (sel) => document.querySelector(sel);
const SVGNS = "http://www.w3.org/2000/svg";
const FONT = '550 13px ui-sans-serif, -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif';
const MAX_TEXT = 196;

const S = {
  live: null, // LiveSource when the API answers
  demo: null, // StaticSource (scenario list, static mode)
  session: null,
  k: 0,
  ix: null,
  prevIx: null,
  headIx: null,
  diff: null,
  layout: null,
  selected: null,
  lens: new Set(),
  lensOn: false,
  lensResult: null,
  hover: null, // {nodeId, env} trace from hovering an environment
  pinned: null, // same, from tapping (touch)
  hideBridges: true,
  zoom: null, // null = fit
  playing: null,
  animate: false,
  seq: 0,
};

// ------------------------------------------------------------------ helpers

function el(tag, attrs = {}, ...kids) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v == null || v === false) continue;
    if (k === "class") e.className = v;
    else if (k === "text") e.textContent = v;
    else if (k.startsWith("on")) e.addEventListener(k.slice(2), v);
    else e.setAttribute(k, v === true ? "" : v);
  }
  for (const kid of kids.flat()) if (kid != null) e.append(kid);
  return e;
}
function svg(tag, attrs = {}, ...kids) {
  const e = document.createElementNS(SVGNS, tag);
  for (const [k, v] of Object.entries(attrs)) if (v != null) e.setAttribute(k, v);
  for (const kid of kids.flat()) if (kid != null) e.append(kid);
  return e;
}
const isNeg = (n) => n && n.kind === "assumption" && n.complement != null && n.id > n.complement;
const TITLES = {
  sherlock: "Sherlock: eliminate the impossible",
  tweety_default: "Tweety: default reasoning",
  gde_series: "Diagnosis: two components in series",
  modus_tollens: "Modus tollens",
  xor_exactly_one: "Exactly one of three",
  triangle_colouring: "Triangle 3-colouring",
};
const pretty = (s) => TITLES[s] || s.replace(/_/g, " ").replace(/^\w/, (c) => c.toUpperCase());

function chip(ix, id) {
  const n = ix.byId.get(id);
  const cls = !n ? "chip plain" : n.kind === "assumption" ? (isNeg(n) ? "chip as neg" : "chip as") : n.kind === "premise" ? "chip premise" : "chip plain";
  return el("span", { class: cls, title: `#${id}` }, n ? n.datum : `#${id}`);
}
function envEl(ix, env, extra = "") {
  const box = el("span", { class: `env ${extra}`.trim() });
  if (!env.length) box.append(el("span", { class: "empty-env", title: "the empty environment: holds unconditionally" }, "∅"));
  for (const id of env) box.append(chip(ix, id));
  return box;
}
function ellipsize(text, max) {
  if (textWidth(text, FONT) <= max) return text;
  let t = text;
  while (t.length > 1 && textWidth(t + "…", FONT) > max) t = t.slice(0, -1);
  return t + "…";
}

// ------------------------------------------------------------------ startup

async function init() {
  initTheme();
  const params = new URLSearchParams(location.hash.slice(1));
  const forceStatic = params.get("mode") === "static" || document.getElementById("cairn-demo-data");
  if (!forceStatic && location.protocol.startsWith("http")) {
    const base = location.pathname.includes("/ui") ? location.pathname.slice(0, location.pathname.indexOf("/ui")) : "";
    const h = await LiveSource.probe(location.origin + base);
    if (h) S.live = new LiveSource(location.origin + base);
  }
  try {
    S.demo = await StaticSource.load();
  } catch (_) {
    S.demo = null;
  }
  if (!S.live && !S.demo) {
    $("#sc-title").textContent = "No data";
    $("#sc-desc").textContent = "Neither the REST API nor demo.json could be reached.";
    return;
  }
  const mode = $("#mode");
  if (S.live) {
    mode.replaceChildren("Live", el("span", { class: "long" }, " · REST API"));
    mode.title = "Every state and query below is served by the natms REST API";
  } else {
    mode.replaceChildren("Static", el("span", { class: "long" }, " demo"));
    mode.classList.add("static");
    mode.title = "Snapshots and query results precomputed by the natms engine (scripts/build_ui_demo.py)";
  }
  wireControls();
  await populateScenarios();
  const want = params.get("i") ? `inst:${params.get("i")}` : `sc:${params.get("s") || "sherlock"}`;
  const sel = $("#scenario");
  sel.value = [...sel.options].some((o) => o.value === want) ? want : sel.options[0].value;
  await openChoice(sel.value, params.has("k") ? Number(params.get("k")) : null);
}

function initTheme() {
  let t = "auto";
  try {
    t = localStorage.getItem("cairn-theme") || "auto";
  } catch (_) {}
  applyTheme(t);
  $("#theme-btn").addEventListener("click", () => {
    const cur = document.documentElement.dataset.theme || "auto";
    const next = cur === "auto" ? "dark" : cur === "dark" ? "light" : "auto";
    applyTheme(next);
    try {
      localStorage.setItem("cairn-theme", next);
    } catch (_) {}
  });
}
function applyTheme(t) {
  if (t === "auto") delete document.documentElement.dataset.theme;
  else document.documentElement.dataset.theme = t;
  $("#theme-btn").setAttribute("aria-label", `Colour theme: ${t === "auto" ? "automatic" : t}`);
  $("#theme-btn").title = `Colour theme: ${t === "auto" ? "automatic" : t}`;
}

async function populateScenarios(selectValue) {
  const sel = $("#scenario");
  sel.replaceChildren();
  const scen = S.demo ? S.demo.scenarios() : [];
  const g1 = el("optgroup", { label: S.live ? "Scenarios (load into a live instance)" : "Scenarios" });
  for (const sc of scen) g1.append(el("option", { value: `sc:${sc.name}` }, pretty(sc.name)));
  if (scen.length) sel.append(g1);
  if (S.live) {
    const list = await S.live.instances();
    if (list.length) {
      const g2 = el("optgroup", { label: "Instances on this server" });
      for (const i of list) g2.append(el("option", { value: `inst:${i.id}` }, i.name));
      sel.append(g2);
    }
    sel.append(el("option", { value: "new" }, "New empty instance"));
  }
  if (selectValue) sel.value = selectValue;
}

async function openChoice(value, k = null) {
  stopPlay();
  const seq = ++S.seq;
  let session;
  if (value === "new") {
    const id = await S.live.create(`scratch ${new Date().toLocaleTimeString()}`);
    await populateScenarios(`inst:${id}`);
    value = `inst:${id}`;
  }
  if (value.startsWith("sc:")) {
    const nm = value.slice(3);
    const sc = S.demo.scenarios().find((x) => x.name === nm);
    if (S.live) {
      const instName = `${nm} (scenario)`;
      const existing = (await S.live.instances()).filter((i) => i.name === instName);
      let id = null;
      for (const i of existing) {
        const s = await S.live.session(i.id);
        if (s.steps === sc.events.length) {
          id = i.id;
          break;
        }
      }
      if (!id) {
        id = await S.live.create(instName, { contradiction_check: "off" }); // some scenarios contradict themselves
        await S.live.replay(id, sc.events);
      }
      session = await S.live.session(id, { title: pretty(nm), description: sc.description });
      session.scenario = nm;
    } else {
      session = S.demo.session(nm);
      session.title = pretty(nm);
    }
  } else {
    const id = value.slice(5);
    const list = await S.live.instances();
    const meta = list.find((i) => i.id === id);
    const scName = meta && meta.name.endsWith(" (scenario)") ? meta.name.slice(0, -11) : null;
    const sc = scName && S.demo ? S.demo.scenarios().find((x) => x.name === scName) : null;
    session = await S.live.session(id, { title: meta ? meta.name : id, description: sc ? sc.description : `Instance ${id}` });
  }
  if (seq !== S.seq) return;
  S.session = session;
  S.selected = null;
  S.lens = new Set();
  S.lensOn = false;
  S.hover = S.pinned = null;
  S.zoom = null;
  $("#sc-title").textContent = session.title;
  $("#sc-desc").textContent = session.description;
  $("#builder-card").hidden = !session.editable;
  await refreshHead();
  const target = k == null || Number.isNaN(k) ? session.steps : Math.max(0, Math.min(session.steps, k));
  await setStep(target, { animate: false });
}

async function refreshHead() {
  S.headIx = indexState(await S.session.state(S.session.steps));
  S.layoutCache = null;
  buildGraph();
  renderTicks();
}

// ------------------------------------------------------------------ stepping

async function setStep(k, { animate = false } = {}) {
  const seq = ++S.seq;
  const sess = S.session;
  const [cur, prev] = await Promise.all([sess.state(k), k > 0 ? sess.state(k - 1) : Promise.resolve(null)]);
  if (seq !== S.seq) return;
  S.k = k;
  S.ix = indexState(cur);
  S.prevIx = prev ? indexState(prev) : null;
  S.diff = diffStates(S.prevIx, S.ix);
  S.animate = animate;
  if (S.selected != null && !S.ix.byId.has(S.selected)) S.selected = null;
  for (const a of [...S.lens]) if (!S.ix.byId.has(a)) S.lens.delete(a);
  if (S.lensOn) await runQuery(seq);
  if (seq !== S.seq) return;
  S.hover = S.pinned = null;
  renderAll();
  writeHash();
}

function writeHash() {
  const p = new URLSearchParams();
  if (S.session.scenario || S.session.key.startsWith("static:")) p.set("s", S.session.scenario || S.session.key.slice(7));
  else if (S.session.instanceId) p.set("i", S.session.instanceId);
  if (S.k !== S.session.steps) p.set("k", String(S.k));
  try {
    history.replaceState(null, "", `#${p.toString()}`);
  } catch (_) {}
}

function stopPlay() {
  if (S.playing) clearInterval(S.playing);
  S.playing = null;
  $("#tl-play").setAttribute("aria-label", "Play");
  $("#play-glyph").setAttribute("d", "M7 4l9 6-9 6z");
}
function togglePlay() {
  if (S.playing) return stopPlay();
  if (S.k >= S.session.steps) setStep(0);
  $("#tl-play").setAttribute("aria-label", "Pause");
  $("#play-glyph").setAttribute("d", "M5 4h3.5v12H5zM11.5 4H15v12h-3.5z");
  S.playing = setInterval(() => {
    if (S.k >= S.session.steps) return stopPlay();
    setStep(S.k + 1, { animate: true });
  }, 1500);
}

// ------------------------------------------------------------------ lens

async function runQuery(seq) {
  const env = [...S.lens].sort((a, b) => a - b);
  const { result, via } = await S.session.query(env, S.k);
  if (seq != null && seq !== S.seq) return;
  S.lensResult = { ...result, via, holdsSet: new Set(result.holds) };
}
async function lensChanged() {
  S.lensOn = true;
  const seq = ++S.seq;
  await runQuery(seq);
  if (seq !== S.seq) return;
  S.hover = S.pinned = null;
  S.animate = false;
  renderAll();
}
function setLens(env) {
  S.lens = new Set(env);
  lensChanged();
}
function clearLens() {
  S.lens = new Set();
  S.lensOn = false;
  S.lensResult = null;
  S.animate = false;
  renderAll();
}

// ------------------------------------------------------------------ graph

function narrow() {
  return matchMedia("(max-width: 719px)").matches;
}
function chooseLayout() {
  const box = $("#graph-scroll");
  const availW = Math.max(240, box.clientWidth - 8);
  // on phones the box grows to fit the graph (up to most of the screen)
  const availH = narrow() ? Math.max(320, innerHeight * 0.78) : Math.max(240, box.clientHeight - 8);
  const opts = { font: FONT, hideBridges: S.hideBridges, compact: narrow() };
  const tb = layoutGraph(S.headIx, { ...opts, orientation: "TB" });
  const lr = layoutGraph(S.headIx, { ...opts, orientation: "LR" });
  const fit = (L) => Math.min(1.25, availW / L.width, availH / L.height);
  const chosen = fit(lr) > fit(tb) * 1.08 ? lr : tb;
  return { L: chosen, fit: fit(chosen) };
}

function buildGraph() {
  const g = $("#graph");
  g.replaceChildren();
  if (!S.headIx) return;
  const { L, fit } = chooseLayout();
  S.layout = L;
  S.fit = fit;
  const TB = L.orientation === "TB";
  const defs = svg("defs", {},
    svg("pattern", { id: "hatch", width: 6, height: 6, patternUnits: "userSpaceOnUse", patternTransform: "rotate(45)" },
      svg("rect", { width: 6, height: 6, fill: "var(--surface)" }),
      svg("rect", { width: 2.2, height: 6, fill: "var(--as-bg-2)" })),
    ...["edge", "bot", "path", "ink", "ink-2"].map((c) =>
      svg("marker", { id: `arr-${c}`, viewBox: "0 0 10 10", refX: 9, refY: 5, markerWidth: 7, markerHeight: 7, orient: "auto-start-reverse" },
        svg("path", { d: "M0,1 L9,5 L0,9 z", fill: `var(--${c})` }))),
  );
  g.append(defs);
  g.classList.toggle("show-bridges", !S.hideBridges);
  const edgesG = svg("g", { class: "edges" });
  const pairsG = svg("g", { class: "pairs" });
  const nodesG = svg("g", { class: "nodes" });
  g.append(edgesG, pairsG, nodesG);

  S.edgeEls = new Map();
  for (const e of L.edges) {
    const grp = svg("g", { class: `edge${e.bottom ? " bottom" : ""}${e.bridge ? " bridge" : ""}`, "data-j": e.id });
    const segs = [];
    const marker = e.bottom ? "bot" : "edge";
    if (e.junction) {
      for (const s of e.srcs) segs.push(svg("path", { class: "seg", d: curve(s, e.junction, TB) }));
      segs.push(svg("path", { class: "seg tail", d: `M${e.junction.x},${e.junction.y} L${e.target.x},${e.target.y}`, "marker-end": `url(#arr-${marker})` }));
    } else {
      segs.push(svg("path", { class: "seg tail", d: curve(e.srcs[0], e.target, TB), "marker-end": `url(#arr-${marker})` }));
    }
    grp.append(...segs);
    if (e.junction) grp.append(svg("circle", { class: "jdot", cx: e.junction.x, cy: e.junction.y, r: 3.6 }));
    const hits = segs.map((p) => svg("path", { class: "hit", d: p.getAttribute("d") }));
    grp.append(...hits);
    grp.addEventListener("pointerenter", (ev) => edgeTip(ev, e, grp));
    grp.addEventListener("pointermove", (ev) => moveTip(ev));
    grp.addEventListener("pointerleave", () => hideTip(grp));
    grp.addEventListener("pointerdown", (ev) => {
      if (ev.pointerType !== "mouse") edgeTip(ev, e, grp, true);
    });
    edgesG.append(grp);
    S.edgeEls.set(e.id, { grp, segs });
  }

  for (const [a, b] of L.pairs) {
    const pa = L.place.get(a);
    const pb = L.place.get(b);
    const grp = svg("g", { class: "pair", "data-a": a, "data-b": b });
    let mid;
    if (pa.layer === pb.layer) {
      const x1 = TB ? pa.x + pa.w / 2 : pa.x;
      const y1 = TB ? pa.y : pa.y + pa.h / 2;
      const x2 = TB ? pb.x - pb.w / 2 : pb.x;
      const y2 = TB ? pb.y : pb.y - pb.h / 2;
      grp.append(svg("line", { x1, y1, x2, y2 }));
      mid = { x: (x1 + x2) / 2, y: (y1 + y2) / 2 };
    } else {
      const c = TB ? { x: (pa.x + pb.x) / 2 - 60, y: (pa.y + pb.y) / 2 } : { x: (pa.x + pb.x) / 2, y: (pa.y + pb.y) / 2 - 50 };
      grp.append(svg("path", { d: `M${pa.x},${pa.y} Q${c.x},${c.y} ${pb.x},${pb.y}` }));
      mid = { x: (pa.x + 2 * c.x + pb.x) / 4, y: (pa.y + 2 * c.y + pb.y) / 4 };
    }
    grp.append(svg("circle", { class: "neg-bg", cx: mid.x, cy: mid.y, r: 6.5 }), svg("text", { class: "neg-glyph", x: mid.x, y: mid.y + 4, "text-anchor": "middle" }, "¬"));
    grp.append(svg("title", {}, `${name(S.headIx, a)} and ${name(S.headIx, b)} are complements: no environment may contain both`));
    pairsG.append(grp);
  }

  S.nodeEls = new Map();
  for (const n of S.headIx.state.nodes) {
    const p = L.place.get(n.id);
    if (!p) continue;
    const kind = n.kind;
    const grp = svg("g", { class: `node k-${kind}${isNeg(n) ? " neg" : ""}`, "data-id": n.id, tabindex: 0, role: "button", transform: `translate(${p.x},${p.y})` });
    const w = p.w;
    const h = p.h;
    if (n.id === FALSE_ID) {
      grp.append(svg("circle", { class: "halo", r: h / 2 + 5 }), svg("circle", { class: "shape", r: h / 2 }), svg("circle", { class: "ring", r: h / 2 + 4 }));
      grp.append(svg("text", { class: "datum", "text-anchor": "middle", y: 8 }, "⊥"));
    } else {
      const rx = kind === "assumption" ? h / 2 : kind === "premise" ? 3 : 8;
      grp.append(
        svg("rect", { class: "halo", x: -w / 2 - 4, y: -h / 2 - 4, width: w + 8, height: h + 8, rx: rx + 4 }),
        svg("rect", { class: "shape", x: -w / 2, y: -h / 2, width: w, height: h, rx }),
        svg("rect", { class: "ring", x: -w / 2 - 3.5, y: -h / 2 - 3.5, width: w + 7, height: h + 7, rx: rx + 3.5 }),
      );
      grp.append(svg("text", { class: "datum", "text-anchor": "middle", x: -6, y: 4.5 }, ellipsize(n.datum, Math.min(MAX_TEXT, w - 40))));
      grp.append(svg("text", { class: "nid", "text-anchor": "end", x: w / 2 - 9, y: 4 }, String(n.id)));
      const hm = svg("g", { class: "holdmark", transform: `translate(${-w / 2 + 2},${-h / 2 + 2})` }, svg("circle", { r: 7 }), svg("path", { d: "M-3.2,0.2 L-0.8,2.6 L3.4,-2.4" }));
      grp.append(hm);
    }
    const badge = svg("g", { class: "badge", transform: n.id === FALSE_ID ? `translate(${h / 2 - 2},${-h / 2 + 2})` : `translate(${w / 2 - 1},${-h / 2})` },
      svg("circle", { r: 8.5 }), svg("text", { "text-anchor": "middle", y: 3.6 }, ""));
    grp.append(badge);
    grp.append(svg("title", {}, ""));
    grp.addEventListener("click", () => selectNode(n.id));
    grp.addEventListener("keydown", (ev) => {
      if (ev.key === "Enter" || ev.key === " ") {
        ev.preventDefault();
        selectNode(n.id);
      }
    });
    nodesG.append(grp);
    S.nodeEls.set(n.id, grp);
  }
  applyZoom();
}

function applyZoom() {
  const g = $("#graph");
  const L = S.layout;
  if (!L) return;
  const scale = S.zoom == null ? S.fit : S.zoom;
  g.setAttribute("viewBox", `0 0 ${L.width} ${L.height}`);
  g.setAttribute("width", Math.round(L.width * scale));
  g.setAttribute("height", Math.round(L.height * scale));
  const box = $("#graph-scroll");
  box.style.height = narrow() ? `${Math.round(Math.min(L.height * S.fit, innerHeight * 0.78) + 12)}px` : "";
  $("#zoom-fit").setAttribute("aria-pressed", String(S.zoom == null));
}

function currentTrace() {
  const t = S.hover || S.pinned;
  if (t) return { ...t, why: "hover" };
  if (S.lensOn && S.lensResult) {
    if (!S.lensResult.consistent) {
      const ng = containedNogoods(S.ix, S.lens)[0];
      if (ng) return { nodeId: FALSE_ID, env: ng, why: "lens-bad" };
    } else if (S.selected != null && S.selected !== FALSE_ID && S.lensResult.holdsSet.has(S.selected)) {
      return { nodeId: S.selected, env: [...S.lens], why: "lens" };
    }
  }
  return null;
}

function updateGraph() {
  const g = $("#graph");
  const ix = S.ix;
  const trace = currentTrace();
  const path = trace ? support(ix, trace.nodeId, new Set(trace.env)) : null;
  const traceEnv = trace ? new Set(trace.env) : null;
  const lens = S.lensOn && S.lensResult;
  g.classList.toggle("lens", !!lens && (!trace || trace.why === "lens"));
  g.classList.toggle("inconsistent", !!lens && !S.lensResult.consistent);
  g.classList.toggle("trace", !!trace);
  const d = S.diff;
  const gain = new Set();
  const loss = new Set();
  if (S.animate && d) for (const c of d.changes) {
    if (c.created) continue;
    if (c.removed.some((r) => r.reason === "nogood")) loss.add(c.id);
    else if (c.added.length) gain.add(c.id);
  }
  if (S.animate && d && d.nogoodsAdded.length) loss.add(FALSE_ID);
  const fresh = new Set(S.animate && d ? d.newNodes : []);
  const freshJ = new Set(S.animate && d ? d.newJusts : []);

  for (const [id, grp] of S.nodeEls) {
    const n = ix.byId.get(id);
    const exists = !!n;
    grp.classList.toggle("hidden", !exists);
    if (!exists) continue;
    const out = id !== FALSE_ID && n.label.length === 0;
    grp.classList.toggle("out", out);
    grp.classList.toggle("active", id === FALSE_ID && ix.nogoods.length > 0);
    grp.classList.toggle("selected", S.selected === id);
    const holds = lens ? (id === FALSE_ID ? !S.lensResult.consistent : S.lensResult.holdsSet.has(id)) : false;
    grp.classList.toggle("holds", holds);
    grp.classList.toggle("in-env", (lens && (!trace || trace.why === "lens") && S.lens.has(id)) || (!!traceEnv && traceEnv.has(id)));
    grp.classList.toggle("on-path", !!path && path.nodes.has(id));
    for (const [cls, set] of [["gain", gain], ["loss", loss], ["fresh", fresh]]) {
      grp.classList.remove(cls);
      if (set.has(id)) {
        void grp.getBoundingClientRect();
        grp.classList.add(cls);
      }
    }
    // badge: label size (⊥: nogood count); hidden when it says nothing new
    const badge = grp.querySelector(".badge");
    let count = null;
    if (id === FALSE_ID) count = ix.nogoods.length || null;
    else if (n.kind === "node" && n.label.length) count = n.label.length;
    else if (n.kind === "assumption" && !(n.label.length === 1 && n.label[0].length === 1 && n.label[0][0] === id) && n.label.length) count = n.label.length;
    badge.style.display = count ? "" : "none";
    badge.querySelector("text").textContent = count ? String(count) : "";
    const lbl = id === FALSE_ID
      ? `⊥ contradiction. ${ix.nogoods.length} nogood${ix.nogoods.length === 1 ? "" : "s"}.`
      : `${n.kind} ${n.datum}. ${out ? "Out: empty label." : `Label: ${n.label.map((e) => `{${envNames(ix, e)}}`).join(" or ")}.`}${lens ? (holds ? " Holds in the chosen context." : " Does not hold in the chosen context.") : ""}`;
    grp.setAttribute("aria-label", lbl);
    grp.querySelector("title").textContent = lbl;
  }
  for (const [jid, { grp, segs }] of S.edgeEls) {
    const j = ix.justById.get(jid);
    grp.classList.toggle("hidden", !j);
    if (!j) continue;
    const live = lens && S.lensResult.consistent && j.antecedents.every((a) => S.lensResult.holdsSet.has(a) || (ix.byId.get(a)?.kind === "premise" && S.lensResult.holdsSet.has(a)));
    grp.classList.toggle("live", !!live || (lens && !S.lensResult.consistent && j.consequent === FALSE_ID && j.antecedents.every((a) => holdsIn(ix, a, S.lens))));
    grp.classList.toggle("on-path", !!path && path.justs.has(jid));
    grp.classList.remove("fresh");
    if (freshJ.has(jid)) {
      void grp.getBoundingClientRect();
      grp.classList.add("fresh");
    }
    const tail = segs[segs.length - 1];
    const onPath = path && path.justs.has(jid);
    tail.setAttribute("marker-end", `url(#arr-${onPath ? "path" : j.consequent === FALSE_ID ? "bot" : "edge"})`);
  }
  for (const pg of $("#graph").querySelectorAll(".pair")) {
    const a = Number(pg.dataset.a);
    const b = Number(pg.dataset.b);
    pg.classList.toggle("hidden", !(ix.byId.has(a) && ix.byId.has(b)));
  }
  renderStatus(trace, path);
}

function renderStatus(trace, path) {
  const st = $("#graph-status");
  const ix = S.ix;
  const nodes = ix.state.nodes.filter((n) => n.id !== FALSE_ID);
  const inCount = nodes.filter((n) => n.label.length).length;
  st.replaceChildren();
  if (trace && trace.why !== "lens-bad") {
    st.append(`Tracing why `, el("strong", {}, name(ix, trace.nodeId)), ` holds in {${envNames(ix, trace.env)}}: ${path.justs.size} justification${path.justs.size === 1 ? "" : "s"} on the path.`);
  } else if (trace) {
    st.append(el("span", { class: "bad" }, "Inconsistent context. "), `It contains the nogood {${envNames(ix, trace.env)}}; the highlighted path derives ⊥.`);
  } else if (S.lensOn && S.lensResult) {
    const h = S.lensResult.holds.length;
    st.append(el("strong", {}, `${h} of ${nodes.length}`), ` nodes hold in {${envNames(ix, [...S.lens].sort((a, b) => a - b))}}.`);
  } else {
    st.append(el("strong", {}, `${nodes.length}`), ` nodes, `, el("strong", {}, `${inCount}`), ` with a non-empty label, `, el("strong", {}, `${ix.justs.length}`), ` justifications, `, el("strong", {}, `${ix.nogoods.length}`), ` nogoods. `, S.selected == null ? "Select a node to see its label." : "Hover or tap a label environment to trace it.");
  }
}

// tooltip for justification edges
function edgeTip(ev, e, grp, sticky = false) {
  const ix = S.ix;
  if (!ix.justById.has(e.id)) return;
  grp.classList.add("hover");
  const tip = $("#tooltip");
  const j = ix.justById.get(e.id);
  const bridge = isBridge(ix, j);
  tip.replaceChildren(
    el("span", { class: "tt-k" }, `justification ${j.id}${j.consequent === FALSE_ID ? " · nogood" : ""}`),
    `${name(ix, j.consequent)} ⇐ ${j.antecedents.map((a) => name(ix, a)).join(" ∧ ") || "nothing"}`,
    el("br"),
    el("em", {}, j.informant ? `informant: ${j.informant}` : bridge ? "complement bridge" : "no informant"),
  );
  tip.hidden = false;
  moveTip(ev);
  if (sticky) {
    clearTimeout(S.tipTimer);
    S.tipTimer = setTimeout(() => hideTip(grp), 2600);
  }
}
function moveTip(ev) {
  const tip = $("#tooltip");
  if (tip.hidden) return;
  const pad = 14;
  const w = tip.offsetWidth;
  const h = tip.offsetHeight;
  let x = ev.clientX + pad;
  let y = ev.clientY + pad;
  if (x + w > innerWidth - 8) x = ev.clientX - w - pad;
  if (y + h > innerHeight - 8) y = ev.clientY - h - pad;
  tip.style.left = `${Math.max(8, x)}px`;
  tip.style.top = `${Math.max(8, y)}px`;
}
function hideTip(grp) {
  grp.classList.remove("hover");
  $("#tooltip").hidden = true;
}

// ------------------------------------------------------------------ panels

function selectNode(id) {
  S.selected = S.selected === id ? null : id;
  S.hover = S.pinned = null;
  S.animate = false;
  renderAll();
  if (S.selected != null && matchMedia("(max-width: 1179px)").matches) {
    const card = $("#node-card");
    const r = card.getBoundingClientRect();
    if (r.top > innerHeight) card.scrollIntoView({ behavior: "smooth", block: "start" });
  }
}

function traceHandlers(btn, nodeId, env) {
  btn.addEventListener("pointerenter", (ev) => {
    if (ev.pointerType === "mouse") setHover({ nodeId, env });
  });
  btn.addEventListener("pointerleave", (ev) => {
    if (ev.pointerType === "mouse") setHover(null);
  });
  btn.addEventListener("focus", () => setHover({ nodeId, env }));
  btn.addEventListener("blur", () => setHover(null));
  btn.addEventListener("click", () => {
    const same = S.pinned && S.pinned.nodeId === nodeId && envKey(S.pinned.env) === envKey(env);
    S.pinned = same ? null : { nodeId, env };
    S.hover = null;
    markActiveEnv();
    updateGraph();
  });
}
function setHover(t) {
  S.hover = t;
  markActiveEnv();
  updateGraph();
}
function markActiveEnv() {
  const t = S.hover || S.pinned;
  for (const b of document.querySelectorAll(".env-btn")) {
    const on = !!t && Number(b.dataset.node) === t.nodeId && b.dataset.env === envKey(t.env);
    b.classList.toggle("active", on);
    b.setAttribute("aria-pressed", String(on));
  }
}
function envButton(ix, nodeId, env, extra = "") {
  const btn = el("button", { type: "button", class: `env-btn ${extra}`.trim(), "data-node": nodeId, "data-env": envKey(env), "aria-pressed": "false", "aria-label": `Trace why ${name(ix, nodeId)} holds in {${envNames(ix, env)}}` }, envEl(ix, env, nodeId === FALSE_ID ? "bad" : ""));
  traceHandlers(btn, nodeId, env);
  return btn;
}

function renderLens() {
  const ix = S.ix;
  const box = $("#lens-chips");
  box.replaceChildren();
  const seen = new Set();
  const as = ix.assumptions;
  if (!as.length) box.append(el("p", { class: "empty" }, "No assumptions yet at this step."));
  const toggle = (n) => {
    const b = el("button", { type: "button", class: `tg${isNeg(n) ? " neg" : ""}`, "aria-pressed": String(S.lens.has(n.id)), title: `#${n.id}` }, n.datum);
    b.addEventListener("click", () => {
      if (S.lens.has(n.id)) S.lens.delete(n.id);
      else S.lens.add(n.id);
      lensChanged();
    });
    return b;
  };
  for (const n of as) {
    if (seen.has(n.id)) continue;
    seen.add(n.id);
    const c = n.complement != null ? ix.byId.get(n.complement) : null;
    if (c) {
      seen.add(c.id);
      box.append(el("span", { class: "pairgrp", role: "group", "aria-label": `${n.datum} or its negation` }, toggle(n), toggle(c)));
    } else box.append(toggle(n));
  }
  $("#lens-clear").disabled = !S.lensOn;
  const res = $("#lens-result");
  res.className = "lens-result";
  res.replaceChildren();
  if (!S.lensOn || !S.lensResult) {
    res.append("No context chosen: the graph shows every node with its label.");
    return;
  }
  const r = S.lensResult;
  const viaText = { api: `POST /query${S.k < S.session.steps ? `?as_of=${S.k}` : ""}`, precomputed: "query result precomputed by the engine", browser: "computed in the browser from the engine's labels" }[r.via];
  if (r.consistent) {
    res.classList.add("ok");
    const names = r.holds.filter((id) => !S.lens.has(id));
    res.append(
      el("strong", {}, `Consistent: ${r.holds.length} node${r.holds.length === 1 ? "" : "s"} hold`),
      names.length ? "Beyond the chosen assumptions:" : "Nothing beyond the chosen assumptions holds.",
      names.length ? el("span", { class: "holds" }, names.map((id) => chip(ix, id))) : null,
    );
  } else {
    res.classList.add("bad");
    const ngs = containedNogoods(ix, S.lens);
    res.append(el("strong", {}, "Inconsistent: nothing holds"), `This context contains ${ngs.length === 1 ? "the nogood" : `${ngs.length} nogoods, first`}`, el("span", { class: "holds" }, envEl(ix, ngs[0] || [], "bad")));
    const o = ngs[0] ? nogoodOrigin(ix, ngs[0]) : null;
    if (o) res.append(el("span", { class: "why", style: "display:block;margin-top:6px" }, originText(ix, o)));
  }
  res.append(el("span", { class: "via" }, `answered by ${viaText}`));
}

function originText(ix, o) {
  if (o.kind === "complement") return "An assumption and its own negation.";
  const js = o.justs.map((id) => ix.justById.get(id)).filter(Boolean);
  const inf = js.map((j) => j.informant).filter(Boolean);
  const via = js.map((j) => j.antecedents.map((a) => name(ix, a)).join(" ∧ "));
  if (o.kind === "declared") return `Declared directly${inf.length ? `: ${inf[0]}` : ""}.`;
  return `Derived: ⊥ ⇐ ${via[0] || "…"}${inf.length ? ` (${inf[0]})` : ""}.`;
}

function renderNode() {
  const ix = S.ix;
  const body = $("#node-body");
  const kind = $("#node-kind");
  body.replaceChildren();
  kind.replaceChildren();
  if (S.selected == null) {
    body.append(el("p", { class: "empty" }, "Select a node in the graph to see its label: the minimal sets of assumptions under which it holds, all worlds at once."));
    const showcase = ix.state.nodes.filter((n) => n.kind === "node" && n.label.length).sort((a, b) => b.label.length - a.label.length)[0];
    if (showcase) {
      const b = el("button", { type: "button", class: "btn sm", style: "margin-top:8px" }, `Show ${showcase.datum}`);
      b.addEventListener("click", () => selectNode(showcase.id));
      body.append(b);
    }
    return;
  }
  const n = ix.byId.get(S.selected);
  kind.append(el("span", { class: `kind-pill ${n.kind}` }, n.id === FALSE_ID ? "contradiction" : isNeg(n) ? "negation" : n.kind));
  body.append(el("div", { class: "node-title" }, el("h3", {}, n.datum), el("span", { class: "nid" }, `node ${n.id}`)));
  if (n.complement != null) {
    const c = ix.byId.get(n.complement);
    const link = el("button", { type: "button", class: "link" }, c.datum);
    link.addEventListener("click", () => selectNode(c.id));
    body.append(el("p", { class: "summary" }, "Complement of ", link, ": no environment may contain both."));
  }
  if (n.source) body.append(el("p", { class: "summary" }, "Source: ", el("strong", {}, n.source)));

  const change = S.diff && S.diff.changes.find((c) => c.id === n.id && !c.created);
  if (n.id === FALSE_ID) {
    body.append(el("p", { class: "summary" }, "⊥ never holds in a consistent environment. The environments that would derive it are the ", el("strong", {}, `${ix.nogoods.length} nogood${ix.nogoods.length === 1 ? "" : "s"}`), ". Focus one to trace the contradiction."));
    const ul = el("ul", { class: "env-list" });
    for (const ng of ix.nogoods) ul.append(el("li", { class: "env-row" }, envButton(ix, FALSE_ID, ng, "bad-row")));
    body.append(ul);
  } else {
    let sum;
    if (!n.label.length) sum = [el("strong", {}, "Out. "), "No consistent environment supports this node."];
    else if (n.label.length === 1 && n.label[0].length === 0) sum = [el("strong", {}, "Holds in every context"), " (label {∅})."];
    else sum = ["Holds in ", el("strong", {}, `${n.label.length} minimal environment${n.label.length === 1 ? "" : "s"}`), ", and in every context that contains one of them."];
    body.append(el("p", { class: "summary" }, ...sum));
    if (n.label.length) {
      const ul = el("ul", { class: "env-list", "aria-label": `Label of ${n.datum}` });
      for (const env of n.label) {
        const isNew = change && change.added.some((e) => envKey(e) === envKey(env));
        const use = el("button", { type: "button", class: "btn mini ghost", title: "Use as the context lens", "aria-label": `Use {${envNames(ix, env)}} as the context` }, "Lens");
        use.addEventListener("click", () => setLens(env));
        const row = el("li", { class: "env-row" }, envButton(ix, n.id, env), isNew ? el("span", { class: "env-meta" }, el("span", { class: "tag" }, "new")) : null, use);
        if (isNew && S.animate) row.querySelector(".env").classList.add("flash-as");
        ul.append(row);
      }
      body.append(ul);
      body.append(el("p", { class: "hint", style: "margin:8px 0 0" }, "Hover, focus or tap an environment to trace why the node holds there."));
    }
    if (change && change.removed.length) {
      body.append(el("p", { class: "sub" }, "Removed at this step"));
      const ul = el("ul", { class: "env-list" });
      for (const r of change.removed) {
        ul.append(el("li", { class: "env-row pruned stack" }, envEl(ix, r.env), el("span", { class: "why" }, r.reason === "nogood" ? ["contains nogood ", envEl(ix, r.by, "bad inline")] : ["subsumed by ", envEl(ix, r.by, "inline")])));
      }
      body.append(ul);
    }
  }
  const t = currentTrace();
  if (t && t.why === "lens") body.append(el("p", { class: "trace-note" }, `Holds in the chosen context. The amber path shows the derivation.`));
  if (S.lensOn && S.lensResult && S.lensResult.consistent && n.id !== FALSE_ID && !S.lensResult.holdsSet.has(n.id)) {
    body.append(el("p", { class: "trace-note" }, "Does not hold in the chosen context: no label environment is inside it."));
  }

  const js = n.justifications;
  if (js.length) {
    body.append(el("p", { class: "sub" }, n.id === FALSE_ID ? "Justifications of ⊥" : "Justifications"));
    const ul = el("ul", { class: "just-list" });
    for (const j of js) {
      const li = el("li", {}, el("span", { class: "jid" }, `j${j.id}`), "⇐ ", ...j.antecedents.flatMap((a, i) => [i ? " ∧ " : null, nodeLink(ix, a)]), j.informant ? el("span", { class: "inf" }, j.informant) : null);
      li.addEventListener("pointerenter", () => S.edgeEls.get(j.id)?.grp.classList.add("hover"));
      li.addEventListener("pointerleave", () => S.edgeEls.get(j.id)?.grp.classList.remove("hover"));
      ul.append(li);
    }
    body.append(ul);
  }
  const cons = (ix.consequences.get(n.id) || []);
  if (cons.length && n.id !== FALSE_ID) {
    body.append(el("p", { class: "sub" }, "Supports"));
    const ul = el("ul", { class: "just-list" });
    for (const j of cons) ul.append(el("li", {}, el("span", { class: "jid" }, `j${j.id}`), nodeLink(ix, j.consequent), j.informant ? el("span", { class: "inf" }, j.informant) : null));
    body.append(ul);
  }
}
function nodeLink(ix, id) {
  const b = el("button", { type: "button", class: "link" }, name(ix, id));
  b.addEventListener("click", () => selectNode(id));
  return b;
}

function renderChanges() {
  const ix = S.ix;
  const d = S.diff;
  const body = $("#change-body");
  body.replaceChildren();
  const ev = S.k > 0 ? S.session.events[S.k - 1] : null;
  const desc = describeEvent(ev, ix);
  $("#change-count").textContent = `${S.k} / ${S.session.steps}`;
  const items = [];
  for (const ng of d.nogoodsAdded) {
    const o = nogoodOrigin(ix, ng);
    const row = el("li", {}, el("span", { class: "delta minus" }, "⊥"), envEl(ix, ng, `bad${S.animate ? " flash" : ""}`), el("span", { class: "why" }, `new nogood · ${originText(ix, o)}`));
    items.push(row);
  }
  for (const c of d.changes) {
    const n = ix.byId.get(c.id);
    if (c.id === FALSE_ID) continue;
    if (c.created && !c.added.length) continue;
    for (const e of c.added) {
      items.push(el("li", {}, el("span", { class: "delta plus" }, "+"), nodeLink(ix, c.id), envEl(ix, e, S.animate ? "flash-as" : ""), c.created ? el("span", { class: "why" }, "new node") : null));
    }
    for (const r of c.removed) {
      items.push(el("li", { class: "pruned" }, el("span", { class: "delta minus" }, "−"), nodeLink(ix, c.id), envEl(ix, r.env), el("span", { class: "why" }, r.reason === "nogood" ? ["pruned: contains ", envEl(ix, r.by, "bad inline")] : ["subsumed by ", envEl(ix, r.by, "inline")])));
    }
    void n;
  }
  body.append(el("p", { class: "tl-event", style: "margin-bottom:10px" }, el("span", { class: `kind-badge ${desc.kind}` }, desc.kind.replace("_", " ")), desc.text));
  if (!items.length) body.append(el("p", { class: "empty" }, S.k === 0 ? "Nothing yet. Step forward to watch labels form." : "No label or nogood changed."));
  else {
    const MAX = 10;
    const ul = el("ul", { class: "change-list" }, items.slice(0, MAX));
    body.append(ul);
    if (items.length > MAX) body.append(el("p", { class: "muted", style: "margin:8px 0 0;font-size:13px" }, `and ${items.length - MAX} more changes`));
  }
}

function renderNogoods() {
  const ix = S.ix;
  const list = $("#nogood-list");
  list.replaceChildren();
  $("#nogood-count").textContent = ix.nogoods.length ? String(ix.nogoods.length) : "";
  if (!ix.nogoods.length) {
    list.append(el("li", { class: "empty" }, "None yet: every combination of assumptions is consistent."));
    return;
  }
  const fresh = new Set(S.diff.nogoodsAdded.map(envKey));
  for (const ng of ix.nogoods) {
    const o = nogoodOrigin(ix, ng);
    const btn = envButton(ix, FALSE_ID, ng, "bad-row");
    if (fresh.has(envKey(ng)) && S.animate) btn.querySelector(".env").classList.add("flash");
    const use = el("button", { type: "button", class: "btn mini ghost", "aria-label": `Use {${envNames(ix, ng)}} as the context` }, "Lens");
    use.addEventListener("click", () => setLens(ng));
    list.append(el("li", {}, el("div", { class: "env-row" }, btn, use), el("div", { class: "env-meta" }, fresh.has(envKey(ng)) ? el("span", { class: "tag new" }, "new") : null, el("span", { class: "tag" }, o.kind), originText(ix, o))));
  }
}

function renderTimeline() {
  const r = $("#tl-range");
  r.max = String(S.session.steps);
  r.value = String(S.k);
  r.setAttribute("aria-valuetext", `Step ${S.k} of ${S.session.steps}`);
  $("#tl-step").textContent = `${S.k} / ${S.session.steps}`;
  const ev = S.k > 0 ? S.session.events[S.k - 1] : null;
  const desc = describeEvent(ev, S.ix);
  const p = $("#tl-event");
  p.replaceChildren(el("span", { class: `kind-badge ${desc.kind}` }, desc.kind.replace("_", " ")), el("span", {}, desc.text));
  $("#tl-first").disabled = $("#tl-prev").disabled = S.k === 0;
  $("#tl-next").disabled = $("#tl-last").disabled = S.k >= S.session.steps;
  const ticks = $("#tl-ticks").children;
  for (let i = 0; i < ticks.length; i++) {
    ticks[i].classList.toggle("future", i + 1 > S.k);
  }
}
function renderTicks() {
  const box = $("#tl-ticks");
  box.replaceChildren();
  const n = S.session.steps;
  S.session.events.forEach((e, i) => {
    const t = el("i", { class: e.kind });
    t.style.left = `${n ? ((i + 1) / n) * 100 : 0}%`;
    box.append(t);
  });
}

function renderBuilder() {
  if (!S.session.editable) return;
  const ix = S.headIx;
  const kind = $("#b-kind").value;
  for (const f of document.querySelectorAll("#builder [data-for]")) f.hidden = !f.dataset.for.split(" ").includes(kind);
  const cons = $("#b-consequent");
  const prev = cons.value;
  cons.replaceChildren(...ix.state.nodes.filter((n) => n.id !== FALSE_ID && n.kind !== "premise").map((n) => el("option", { value: n.id }, `${n.datum} (${n.id})`)));
  if ([...cons.options].some((o) => o.value === prev)) cons.value = prev;
  const pick = $("#b-antecedents");
  const chosen = new Set([...pick.querySelectorAll("[aria-pressed=true]")].map((b) => Number(b.dataset.id)));
  pick.replaceChildren();
  for (const n of ix.state.nodes) {
    if (n.id === FALSE_ID) continue;
    if (kind === "justification" && String(n.id) === cons.value) continue;
    const cls = n.kind === "assumption" ? `tg${isNeg(n) ? " neg" : ""}` : n.kind === "premise" ? "tg premise" : "tg plain";
    const b = el("button", { type: "button", class: cls, "data-id": n.id, "aria-pressed": String(chosen.has(n.id)) }, n.datum);
    b.addEventListener("click", () => b.setAttribute("aria-pressed", String(b.getAttribute("aria-pressed") !== "true")));
    pick.append(b);
  }
  if (!pick.children.length) pick.append(el("span", { class: "muted" }, "Add some nodes first."));
}

async function submitBuilder(ev) {
  ev.preventDefault();
  const kind = $("#b-kind").value;
  const msg = $("#b-msg");
  msg.className = "b-msg";
  const datum = $("#b-datum").value.trim();
  const informant = $("#b-informant").value.trim();
  // the REST API names nodes by datum (contract v2): the picker's numbers map to datums
  const datumOf = (id) => S.ix.byId.get(id).datum;
  const ante = [...$("#b-antecedents").querySelectorAll("[aria-pressed=true]")].map((b) => datumOf(Number(b.dataset.id)));
  let payload;
  if (["premise", "assumption", "node", "assumption_pair"].includes(kind)) {
    if (!datum) return fail("Give the datum a name.");
    payload = { datum };
    if (kind === "assumption_pair" && $("#b-neg").value.trim()) payload.negated_datum = $("#b-neg").value.trim();
  } else if (kind === "justification") {
    payload = { consequent: datumOf(Number($("#b-consequent").value)), antecedents: ante, informant };
  } else {
    if (!ante.length) return fail("Choose at least one antecedent.");
    payload = { antecedents: ante, informant };
  }
  $("#b-submit").disabled = true;
  try {
    await S.session.apply(kind, payload);
    $("#b-datum").value = "";
    $("#b-neg").value = "";
    $("#b-informant").value = "";
    for (const b of $("#b-antecedents").querySelectorAll("[aria-pressed=true]")) b.setAttribute("aria-pressed", "false");
    await refreshHead();
    await setStep(S.session.steps, { animate: true });
    msg.textContent = `Recorded as event ${S.session.steps}.`;
  } catch (e) {
    fail(`Rejected: ${e.message}`);
  } finally {
    $("#b-submit").disabled = false;
  }
  function fail(t) {
    msg.textContent = t;
    msg.className = "b-msg err";
  }
}

function renderAll() {
  if (!S.ix) return;
  renderTimeline();
  updateGraph();
  renderLens();
  renderNode();
  renderChanges();
  renderNogoods();
  renderBuilder();
  markActiveEnv();
}

// ------------------------------------------------------------------ wiring

function wireControls() {
  $("#scenario").addEventListener("change", (e) => openChoice(e.target.value));
  $("#tl-first").addEventListener("click", () => { stopPlay(); setStep(0); });
  $("#tl-prev").addEventListener("click", () => { stopPlay(); setStep(Math.max(0, S.k - 1)); });
  $("#tl-next").addEventListener("click", () => { stopPlay(); setStep(Math.min(S.session.steps, S.k + 1), { animate: true }); });
  $("#tl-last").addEventListener("click", () => { stopPlay(); setStep(S.session.steps); });
  $("#tl-play").addEventListener("click", togglePlay);
  $("#tl-range").addEventListener("input", (e) => {
    stopPlay();
    const k = Number(e.target.value);
    setStep(k, { animate: k === S.k + 1 });
  });
  $("#lens-clear").addEventListener("click", clearLens);
  $("#bridges").addEventListener("change", (e) => {
    S.hideBridges = !e.target.checked;
    buildGraph();
    renderAll();
  });
  $("#zoom-fit").addEventListener("click", () => { S.zoom = null; applyZoom(); });
  $("#zoom-in").addEventListener("click", () => { S.zoom = Math.min(2.5, (S.zoom ?? S.fit) * 1.25); applyZoom(); });
  $("#zoom-out").addEventListener("click", () => { S.zoom = Math.max(0.3, (S.zoom ?? S.fit) / 1.25); applyZoom(); });
  $("#concepts-btn").addEventListener("click", () => $("#concepts").showModal());
  $("#b-kind").addEventListener("change", renderBuilder);
  $("#b-consequent").addEventListener("change", renderBuilder);
  $("#builder").addEventListener("submit", submitBuilder);
  $("#new-instance").addEventListener("click", () => openChoice("new"));
  document.addEventListener("keydown", (e) => {
    const tag = (e.target.tagName || "").toLowerCase();
    if (["input", "select", "textarea"].includes(tag) || e.metaKey || e.ctrlKey || e.altKey) return;
    if (e.key === "Escape") {
      if (S.pinned || S.hover) { S.pinned = S.hover = null; markActiveEnv(); updateGraph(); }
      else if (S.selected != null) selectNode(S.selected);
      else if (S.lensOn) clearLens();
    } else if (e.key === "ArrowRight" && tag !== "button" && S.session) {
      stopPlay();
      setStep(Math.min(S.session.steps, S.k + 1), { animate: true });
    } else if (e.key === "ArrowLeft" && tag !== "button" && S.session) {
      stopPlay();
      setStep(Math.max(0, S.k - 1));
    }
  });
  let rt;
  const ro = new ResizeObserver(() => {
    clearTimeout(rt);
    rt = setTimeout(() => {
      if (!S.headIx) return;
      const before = S.layout && S.layout.orientation;
      const { L, fit } = chooseLayout();
      if (L.orientation !== before) {
        buildGraph();
        updateGraph();
      } else {
        S.fit = fit;
        applyZoom();
      }
    }, 120);
  });
  ro.observe($("#graph-scroll"));
}

init().catch((e) => {
  console.error(e);
  $("#sc-title").textContent = "Something went wrong";
  $("#sc-desc").textContent = String(e.message || e);
});
