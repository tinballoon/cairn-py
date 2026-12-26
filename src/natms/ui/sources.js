// SPDX-License-Identifier: Apache-2.0
// Copyright 2026 Tin Balloon LLC
//
// Data sources. A session is one event log the UI can scrub through:
//   { key, title, description, events, steps, editable,
//     state(k) -> Promise<snapshot>, query(env, k) -> Promise<{result, via}>,
//     apply(kind, payload) -> Promise<void> (editable only) }
// LiveSource talks to the REST API; StaticSource reads snapshots the engine
// precomputed (scripts/build_ui_demo.py).

import { indexState, localQuery } from "./logic.js";

async function http(base, method, path, body) {
  const res = await fetch(base + path, {
    method,
    headers: body ? { "content-type": "application/json" } : {},
    body: body ? JSON.stringify(body) : undefined,
  });
  if (!res.ok) {
    let detail = `${res.status}`;
    try {
      const j = await res.json();
      detail = typeof j.detail === "string" ? j.detail : JSON.stringify(j.detail);
    } catch (_) {}
    throw new Error(detail);
  }
  return res.status === 204 ? null : res.json();
}

// Map a fixture event onto the public REST routes. Nodes are named by
// datum (contract v2), as the fixtures name them.
function routeFor(kind, payload) {
  switch (kind) {
    case "premise":
      return ["/premises", { datum: payload.datum, source: payload.source ?? null }];
    case "assumption":
      return ["/assumptions", { datum: payload.datum, source: payload.source ?? null }];
    case "assumption_pair":
      return ["/assumptions", { datum: payload.datum, negated: true, negated_datum: payload.negated_datum ?? null, source: payload.source ?? null }];
    case "node":
      return ["/nodes", { datum: payload.datum, source: payload.source ?? null }];
    case "justification":
      return ["/justifications", { consequent: payload.consequent, antecedents: payload.antecedents, informant: payload.informant ?? "" }];
    case "nogood":
      return ["/nogoods", { antecedents: payload.antecedents, informant: payload.informant ?? "" }];
    default:
      throw new Error(`unknown event kind ${kind}`);
  }
}

export class LiveSource {
  constructor(base = "") {
    this.base = base;
    this.kind = "live";
  }
  static async probe(base = "") {
    try {
      const h = await http(base, "GET", "/health");
      return h && h.status === "ok" ? h : null;
    } catch (_) {
      return null;
    }
  }
  instances() {
    return http(this.base, "GET", "/instances");
  }
  // scratch: a client may delete it. Any other stays for good under the default retention.
  async create(name, options = {}) {
    return (await http(this.base, "POST", "/instances", { name, scratch: true, ...options })).id;
  }
  async remove(id) {
    await http(this.base, "DELETE", `/instances/${id}`);
  }
  async replay(id, events) {
    for (const e of events) {
      const [path, body] = routeFor(e.kind, e.payload);
      await http(this.base, "POST", `/instances/${id}${path}`, body);
    }
  }
  async session(id, meta = {}) {
    const base = this.base;
    const { events } = await http(base, "GET", `/instances/${id}/events`);
    const cache = new Map();
    const s = {
      key: `live:${id}`,
      instanceId: id,
      title: meta.title || id,
      description: meta.description || "",
      events,
      steps: events.length,
      editable: true,
      async state(k) {
        // the numbered view: nodes numbered in the order the log names them,
        // the same in every process (the REST API itself names nodes by datum)
        if (!cache.has(k)) cache.set(k, http(base, "GET", `/instances/${id}/numbered?as_of=${k}`));
        return cache.get(k);
      },
      async query(env, k) {
        return { result: localQuery(indexState(await s.state(k)), env), via: "browser" };
      },
      async apply(kind, payload) {
        const [path, body] = routeFor(kind, payload);
        await http(base, "POST", `/instances/${id}${path}`, body);
        const fresh = await http(base, "GET", `/instances/${id}/events`);
        s.events = fresh.events;
        s.steps = fresh.events.length;
        cache.delete(s.steps);
      },
    };
    return s;
  }
}

export class StaticSource {
  constructor(data) {
    this.data = data;
    this.kind = "static";
  }
  static async load() {
    const inline = document.getElementById("cairn-demo-data");
    if (inline) return new StaticSource(JSON.parse(inline.textContent));
    const res = await fetch("demo.json");
    if (!res.ok) throw new Error("demo.json not found");
    return new StaticSource(await res.json());
  }
  scenarios() {
    return this.data.scenarios;
  }
  session(name) {
    const sc = this.data.scenarios.find((x) => x.name === name) || this.data.scenarios[0];
    return {
      key: `static:${sc.name}`,
      title: sc.name,
      description: sc.description || "",
      events: sc.events.map((e, i) => ({ seq: i + 1, ...e })),
      steps: sc.events.length,
      editable: false,
      async state(k) {
        return sc.steps[k];
      },
      async query(env, k) {
        const q = sc.queries[k];
        if (q) {
          let mask = 0;
          const pos = new Map(q.assumptions.map((a, i) => [a, i]));
          let ok = true;
          for (const a of env) {
            if (!pos.has(a)) ok = false;
            else mask |= 1 << pos.get(a);
          }
          if (ok) {
            const [c, holds] = q.results[mask];
            return { result: { environment: [...env].sort((a, b) => a - b), consistent: !!c, holds }, via: "precomputed" };
          }
        }
        return { result: localQuery(indexState(sc.steps[k]), env), via: "browser" };
      },
    };
  }
}
