// SPDX-License-Identifier: Apache-2.0
// Copyright 2026 Tin Balloon LLC
//
// Pure helpers over a state snapshot ({nodes, nogoods} as served by
// GET /instances/{id}/state). No DOM. Everything here reads the labels and
// nogoods the engine computed; nothing re-derives labels.

export const FALSE_ID = 0;

export const envKey = (env) => env.join(",");

export function subsetOf(small, bigSet) {
  for (const x of small) if (!bigSet.has(x)) return false;
  return true;
}

// Index a snapshot for fast lookup.
export function indexState(state) {
  const byId = new Map();
  const justs = [];
  for (const n of state.nodes) {
    byId.set(n.id, n);
    for (const j of n.justifications) {
      justs.push({ id: j.id, consequent: n.id, antecedents: j.antecedents, informant: j.informant || "" });
    }
  }
  justs.sort((a, b) => a.id - b.id);
  const justById = new Map(justs.map((j) => [j.id, j]));
  const assumptions = state.nodes.filter((n) => n.kind === "assumption");
  const consequences = new Map();
  for (const j of justs) {
    for (const a of j.antecedents) {
      if (!consequences.has(a)) consequences.set(a, []);
      consequences.get(a).push(j);
    }
  }
  return {
    state,
    byId,
    justs,
    justById,
    consequences,
    assumptions,
    nogoods: state.nogoods,
    nodeCount: state.nodes.length,
    maxJust: justs.length ? justs[justs.length - 1].id : 0,
  };
}

export function isBridge(ix, j) {
  if (j.consequent !== FALSE_ID || j.antecedents.length !== 2) return false;
  const [a, b] = j.antecedents;
  const na = ix.byId.get(a);
  return !!na && na.complement === b;
}

export function name(ix, id) {
  if (typeof id === "string") return id; // contract v2's events name their nodes by datum
  const n = ix.byId.get(id);
  return n ? n.datum : `#${id}`;
}

export function envNames(ix, env) {
  return env.length ? env.map((id) => name(ix, id)).join(", ") : "∅";
}

// Does node hold in env? ⊥ "holds" exactly when env contains a nogood.
export function holdsIn(ix, nodeId, envSet) {
  if (nodeId === FALSE_ID) return ix.nogoods.some((ng) => subsetOf(ng, envSet));
  const n = ix.byId.get(nodeId);
  return !!n && n.label.some((e) => subsetOf(e, envSet));
}

export function containedNogoods(ix, envSet) {
  return ix.nogoods.filter((ng) => subsetOf(ng, envSet));
}

// Same semantics as POST /query, computed from the engine's labels: used only
// where no query result is available (static demo beyond 2^8 environments).
export function localQuery(ix, env) {
  const s = new Set(env);
  const consistent = containedNogoods(ix, s).length === 0;
  const holds = consistent
    ? ix.state.nodes.filter((n) => n.id !== FALSE_ID && n.label.some((e) => subsetOf(e, s))).map((n) => n.id)
    : [];
  return { environment: [...s].sort((a, b) => a - b), consistent, holds };
}

// Everything derivable from one environment: its assumptions, the premises,
// and whatever the justifications yield from them (⊥ included). For a
// consistent environment this agrees with the labels; for an inconsistent
// one it still shows how ⊥ is reached, which pruned labels no longer record.
export function closure(ix, envSet) {
  const c = new Set();
  for (const n of ix.state.nodes) {
    if (n.kind === "premise" || (n.kind === "assumption" && envSet.has(n.id))) c.add(n.id);
  }
  let grew = true;
  while (grew) {
    grew = false;
    for (const j of ix.justs) {
      if (!c.has(j.consequent) && j.antecedents.every((a) => c.has(a))) {
        c.add(j.consequent);
        grew = true;
      }
    }
  }
  return c;
}

// "Why does node hold in env?" The justifications whose antecedents are all
// derivable in env, followed back to assumptions and premises.
export function support(ix, nodeId, envSet) {
  const c = closure(ix, envSet);
  const nodes = new Set();
  const justs = new Set();
  const visit = (id) => {
    if (nodes.has(id) || !c.has(id)) return;
    nodes.add(id);
    const n = ix.byId.get(id);
    if (!n || n.kind === "premise") return;
    if (n.kind === "assumption" && envSet.has(id)) return;
    for (const j of n.justifications) {
      if (j.antecedents.every((a) => c.has(a))) {
        justs.add(j.id);
        for (const a of j.antecedents) visit(a);
      }
    }
  };
  visit(nodeId);
  return { nodes, justs };
}

// Where a minimal nogood came from: a complement pair, a nogood declared
// directly over these assumptions, or propagation through ⊥'s justifications.
export function nogoodOrigin(ix, ng) {
  const s = new Set(ng);
  if (ng.length === 2) {
    const a = ix.byId.get(ng[0]);
    if (a && a.complement === ng[1]) return { kind: "complement", justs: [] };
  }
  const bottom = ix.byId.get(FALSE_ID);
  const direct = bottom.justifications.filter(
    (j) => j.antecedents.length === ng.length && j.antecedents.every((a) => s.has(a)),
  );
  if (direct.length) return { kind: "declared", justs: direct.map((j) => j.id) };
  const c = closure(ix, s);
  const via = bottom.justifications.filter((j) => j.antecedents.every((a) => c.has(a)));
  return { kind: "derived", justs: via.map((j) => j.id) };
}

// Effect of one step: what appeared, which label environments were added and
// which were removed (pruned by a nogood, or subsumed by a smaller one).
export function diffStates(prev, next) {
  const changes = [];
  for (const n of next.state.nodes) {
    const before = prev ? prev.byId.get(n.id) : null;
    const was = new Set((before ? before.label : []).map(envKey));
    const now = new Set(n.label.map(envKey));
    const added = n.label.filter((e) => !was.has(envKey(e)));
    const removed = (before ? before.label : []).filter((e) => !now.has(envKey(e)));
    if (added.length || removed.length || !before) {
      changes.push({
        id: n.id,
        created: !before,
        added,
        removed: removed.map((e) => {
          const es = new Set(e);
          const by = next.nogoods.filter((ng) => subsetOf(ng, es));
          if (by.length) return { env: e, reason: "nogood", by: by[0] };
          const sub = n.label.find((m) => m.length < e.length && subsetOf(m, es));
          return { env: e, reason: "subsumed", by: sub || [] };
        }),
      });
    }
  }
  const prevNg = new Set((prev ? prev.nogoods : []).map(envKey));
  const nextNg = new Set(next.nogoods.map(envKey));
  return {
    changes,
    nogoodsAdded: next.nogoods.filter((ng) => !prevNg.has(envKey(ng))),
    nogoodsRemoved: (prev ? prev.nogoods : []).filter((ng) => !nextNg.has(envKey(ng))),
    newNodes: next.state.nodes.filter((n) => !prev || !prev.byId.has(n.id)).map((n) => n.id),
    newJusts: next.justs.filter((j) => !prev || !prev.justById.has(j.id)).map((j) => j.id),
  };
}

// One-line plain description of an event, using names from the state after it.
export function describeEvent(ev, ix) {
  if (!ev) return { kind: "start", text: "Empty instance: only ⊥, the contradiction node." };
  const p = ev.payload;
  const names = (ids) => ids.map((id) => name(ix, id));
  switch (ev.kind) {
    case "premise":
      return { kind: ev.kind, text: `Premise ${p.datum}: holds in every context.` };
    case "assumption":
      return { kind: ev.kind, text: `Assumption ${p.datum}: holds wherever it is assumed.` };
    case "assumption_pair":
      return {
        kind: ev.kind,
        text: `Assumption pair ${p.datum} / ${p.negated_datum || "¬" + p.datum}: never both in one context.`,
      };
    case "node":
      return { kind: ev.kind, text: `Node ${p.datum}: no support yet.` };
    case "justification": {
      const inf = p.informant ? ` (${p.informant})` : "";
      const ante = p.antecedents.length ? names(p.antecedents).join(" ∧ ") : "nothing";
      return { kind: ev.kind, text: `Justify ${name(ix, p.consequent)} ⇐ ${ante}${inf}.` };
    }
    case "nogood": {
      const inf = p.informant ? ` (${p.informant})` : "";
      return { kind: ev.kind, text: `Nogood: ${names(p.antecedents).join(" ∧ ")} cannot hold together${inf}.` };
    }
    default:
      return { kind: ev.kind, text: ev.kind };
  }
}
