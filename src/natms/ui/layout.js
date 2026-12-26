// SPDX-License-Identifier: Apache-2.0
// Copyright 2026 Tin Balloon LLC
//
// Layered layout for the justification graph, hand-rolled: longest-path
// layering, barycentre ordering, simple position relaxation. Assumption
// pairs are kept side by side; ⊥ sits alone in the last layer.

import { FALSE_ID, isBridge } from "./logic.js";

const NODE_H = 34;
const PAD_X = 14;
const MIN_W = 56;
const MAX_W = 230;

let measureCtx = null;
export function textWidth(text, font) {
  if (!measureCtx) {
    try {
      measureCtx = document.createElement("canvas").getContext("2d");
    } catch (_) {
      measureCtx = null;
    }
  }
  if (!measureCtx) return text.length * 7.4;
  measureCtx.font = font;
  return measureCtx.measureText(text).width;
}

export function nodeSize(n, font) {
  if (n.id === FALSE_ID) return { w: 46, h: 46 };
  const w = textWidth(n.datum, font) + PAD_X * 2 + 22;
  return { w: Math.max(MIN_W, Math.min(MAX_W, Math.ceil(w))), h: NODE_H };
}

function assignLayers(ix, edges) {
  const incoming = new Map();
  for (const j of edges) {
    if (!incoming.has(j.consequent)) incoming.set(j.consequent, []);
    incoming.get(j.consequent).push(j);
  }
  const layer = new Map();
  const visiting = new Set();
  const visit = (id) => {
    if (layer.has(id)) return layer.get(id);
    if (visiting.has(id)) return -1; // cycle: ignore this back edge
    visiting.add(id);
    let L = 0;
    for (const j of incoming.get(id) || []) {
      for (const a of j.antecedents) L = Math.max(L, visit(a) + 1);
    }
    visiting.delete(id);
    layer.set(id, L);
    return L;
  };
  for (const n of ix.state.nodes) if (n.id !== FALSE_ID) visit(n.id);
  let max = 0;
  for (const [, L] of layer) max = Math.max(max, L);
  layer.set(FALSE_ID, max + 1);
  return layer;
}

// Units: an assumption pair is one unit of two nodes; everything else is one.
function buildUnits(ix, layer) {
  const unitOf = new Map();
  const units = [];
  for (const n of ix.state.nodes) {
    if (unitOf.has(n.id)) continue;
    const members = [n.id];
    if (n.complement != null && layer.get(n.complement) === layer.get(n.id) && !unitOf.has(n.complement)) {
      members.push(n.complement);
    }
    const u = { members, layer: layer.get(n.id), order: units.length };
    units.push(u);
    for (const m of members) unitOf.set(m, u);
  }
  return { units, unitOf };
}

export function layoutGraph(ix, { orientation = "TB", font, hideBridges = true, compact = false } = {}) {
  // complement bridges (⊥ ⇐ A ∧ ¬A) do not shape the layout when hidden, but
  // their geometry is always produced so a trace can show them
  const edges = ix.justs.filter((j) => !(hideBridges && isBridge(ix, j)));
  const layer = assignLayers(ix, edges);
  const { units, unitOf } = buildUnits(ix, layer);
  const nLayers = Math.max(...units.map((u) => u.layer)) + 1;
  const layers = Array.from({ length: nLayers }, () => []);
  for (const u of units) layers[u.layer].push(u);

  // neighbours for barycentre (undirected, unit level)
  const nbr = new Map(units.map((u) => [u, []]));
  for (const j of edges) {
    const cu = unitOf.get(j.consequent);
    for (const a of j.antecedents) {
      const au = unitOf.get(a);
      if (au && cu && au !== cu) {
        nbr.get(cu).push(au);
        nbr.get(au).push(cu);
      }
    }
  }
  const pos = new Map();
  layers.forEach((l) => l.forEach((u, i) => pos.set(u, l.length > 1 ? i / (l.length - 1) : 0.5)));
  for (let iter = 0; iter < 8; iter++) {
    const down = iter % 2 === 0;
    const seq = down ? layers.map((_, i) => i) : layers.map((_, i) => nLayers - 1 - i);
    for (const li of seq) {
      const l = layers[li];
      const bary = new Map();
      for (const u of l) {
        const ns = nbr.get(u).filter((v) => (down ? v.layer < li : v.layer > li));
        const all = ns.length ? ns : nbr.get(u);
        bary.set(u, all.length ? all.reduce((s, v) => s + pos.get(v), 0) / all.length : pos.get(u));
      }
      l.sort((a, b) => bary.get(a) - bary.get(b) || a.order - b.order);
      l.forEach((u, i) => pos.set(u, l.length > 1 ? i / (l.length - 1) : 0.5));
    }
  }

  // sizes
  const size = new Map();
  for (const n of ix.state.nodes) size.set(n.id, nodeSize(n, font));
  const TB = orientation === "TB";
  const unitSpan = (u) => {
    // extent along the within-layer axis
    if (TB) return u.members.reduce((s, m) => s + size.get(m).w, 0) + (u.members.length - 1) * 16;
    return u.members.reduce((s, m) => s + size.get(m).h, 0) + (u.members.length - 1) * 10;
  };
  const GAP = TB ? 22 : 16;
  const layerDepth = layers.map((l) =>
    Math.max(...l.map((u) => Math.max(...u.members.map((m) => (TB ? size.get(m).h : size.get(m).w))))),
  );
  const LAYER_GAP = compact ? (TB ? 64 : 58) : TB ? 96 : 110;

  // within-layer coordinate (centre of each unit); start packed and centred
  const c = new Map();
  const widths = layers.map((l) => l.reduce((s, u) => s + unitSpan(u), 0) + GAP * (l.length - 1));
  const span = Math.max(...widths);
  layers.forEach((l, li) => {
    let x = (span - widths[li]) / 2;
    for (const u of l) {
      c.set(u, x + unitSpan(u) / 2);
      x += unitSpan(u) + GAP;
    }
  });
  // relax toward neighbours while keeping order and spacing
  for (let iter = 0; iter < 12; iter++) {
    for (const l of layers) {
      const want = l.map((u) => {
        const ns = nbr.get(u);
        return ns.length ? 0.5 * c.get(u) + 0.5 * (ns.reduce((s, v) => s + c.get(v), 0) / ns.length) : c.get(u);
      });
      // forward pass enforces min spacing, backward pass pulls back
      const out = want.slice();
      for (let i = 1; i < l.length; i++) {
        const min = out[i - 1] + unitSpan(l[i - 1]) / 2 + GAP + unitSpan(l[i]) / 2;
        if (out[i] < min) out[i] = min;
      }
      for (let i = l.length - 2; i >= 0; i--) {
        const max = out[i + 1] - unitSpan(l[i + 1]) / 2 - GAP - unitSpan(l[i]) / 2;
        if (out[i] > max) out[i] = max;
      }
      l.forEach((u, i) => c.set(u, out[i]));
    }
  }
  // ⊥ alone in its layer: centre it under whatever feeds it, else mid-graph
  const botUnit = unitOf.get(FALSE_ID);
  if (botUnit && layers[botUnit.layer].length === 1) {
    const ns = nbr.get(botUnit);
    let mn = Infinity;
    let mx = -Infinity;
    for (const l of layers) for (const u of l) if (u !== botUnit) {
      mn = Math.min(mn, c.get(u));
      mx = Math.max(mx, c.get(u));
    }
    const mid = Number.isFinite(mn) ? (mn + mx) / 2 : c.get(botUnit);
    c.set(botUnit, ns.length ? 0.5 * mid + 0.5 * (ns.reduce((s, v) => s + c.get(v), 0) / ns.length) : mid);
  }
  // normalise to start at 0
  let lo = Infinity;
  let hi = -Infinity;
  for (const l of layers) for (const u of l) {
    lo = Math.min(lo, c.get(u) - unitSpan(u) / 2);
    hi = Math.max(hi, c.get(u) + unitSpan(u) / 2);
  }

  const MARGIN = 28;
  const place = new Map();
  let depth = MARGIN;
  const layerStart = [];
  layers.forEach((l, li) => {
    layerStart.push(depth);
    for (const u of l) {
      let a = c.get(u) - lo - unitSpan(u) / 2 + MARGIN;
      for (const m of u.members) {
        const s = size.get(m);
        const along = TB ? s.w : s.h;
        const centreAlong = a + along / 2;
        const centreDepth = depth + layerDepth[li] / 2;
        place.set(m, {
          x: TB ? centreAlong : centreDepth,
          y: TB ? centreDepth : centreAlong,
          w: s.w,
          h: s.h,
          layer: li,
        });
        a += along + (TB ? 16 : 10);
      }
    }
    depth += layerDepth[li] + LAYER_GAP;
  });
  const extentAlong = hi - lo + MARGIN * 2;
  const extentDepth = depth - LAYER_GAP + MARGIN;
  const width = TB ? extentAlong : extentDepth;
  const height = TB ? extentDepth : extentAlong;

  // edges: one per justification; junction for 2+ antecedents
  const out = (p) => (TB ? { x: p.x, y: p.y + p.h / 2 } : { x: p.x + p.w / 2, y: p.y });
  const inn = (p) => (TB ? { x: p.x, y: p.y - p.h / 2 } : { x: p.x - p.w / 2, y: p.y });
  const used = new Map();
  const edgeList = ix.justs.map((j) => {
    const cp = place.get(j.consequent);
    const target = inn(cp);
    // a justification with no antecedents holds unconditionally: a short stub
    const srcs = j.antecedents.length
      ? j.antecedents.map((a) => out(place.get(a)))
      : [TB ? { x: target.x, y: target.y - 30 } : { x: target.x - 30, y: target.y }];
    let junction = null;
    if (srcs.length >= 2) {
      const avgA = srcs.reduce((s, p) => s + (TB ? p.x : p.y), 0) / srcs.length;
      const maxD = Math.max(...srcs.map((p) => (TB ? p.y : p.x)));
      const tD = TB ? target.y : target.x;
      const along = 0.55 * avgA + 0.45 * (TB ? target.x : target.y);
      const d = maxD < tD ? tD - Math.max(26, 0.38 * (tD - maxD)) : tD - 30;
      let key = `${Math.round(along / 14)}:${Math.round(d / 14)}`;
      let k = 0;
      while (used.has(key)) {
        k++;
        key = `${Math.round(along / 14) + k}:${Math.round(d / 14)}`;
      }
      used.set(key, true);
      const al = along + k * 14;
      junction = TB ? { x: al, y: d } : { x: d, y: al };
    }
    return { id: j.id, consequent: j.consequent, antecedents: j.antecedents, informant: j.informant, srcs, target, junction, bottom: j.consequent === FALSE_ID, bridge: isBridge(ix, j) };
  });

  const pairs = [];
  for (const n of ix.state.nodes) {
    if (n.complement != null && n.id < n.complement && place.has(n.complement)) pairs.push([n.id, n.complement]);
  }
  return { width, height, place, edges: edgeList, pairs, orientation };
}

export function curve(a, b, TB) {
  if (TB) {
    const dy = Math.max(24, Math.abs(b.y - a.y) / 2);
    return `M${a.x},${a.y} C${a.x},${a.y + dy} ${b.x},${b.y - dy} ${b.x},${b.y}`;
  }
  const dx = Math.max(24, Math.abs(b.x - a.x) / 2);
  return `M${a.x},${a.y} C${a.x + dx},${a.y} ${b.x - dx},${b.y} ${b.x},${b.y}`;
}
