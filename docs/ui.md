<!-- SPDX-License-Identifier: Apache-2.0 -->
<!-- Copyright 2026 Tin Balloon LLC -->

# The Cairn explorer (web UI)

A browser view of what the engine maintains: the justification graph, every
node's label as a set of worlds, the nogoods, and how each event changes
them. It is plain HTML, CSS and ES modules in `src/natms/ui/`, with no
build step, no dependencies and no network requests beyond the API it is
served from.

## Run it

```sh
pip install -e ".[dev]"
natms-api                       # then open http://127.0.0.1:8000/ui/
```

`/` redirects to `/ui/`. With `NATMS_DSN` set the explorer works against
the Postgres event log like any other client.

Opening it writes: the scenario it shows is loaded into an instance of its own, and "New
empty instance" makes one. Both are made `scratch`, so `DELETE /instances/{id}` can remove
them under the default retention, with the delete credential set (`NATMS_DELETE_CREDENTIAL`), and a scenario's with `contradiction_check` `off`,
since some of them contradict themselves on purpose.

Without a server, open **`dist/cairn-demo.html`** (about 340 KB): the same
UI with every scenario's states and query results inlined. It makes no
requests at all, so it can be mailed, hosted as a static page or opened from
disk. Regenerate it, and `src/natms/ui/demo.json`, after changing the UI,
the engine or the fixtures:

```sh
python scripts/build_ui_demo.py
```

The script runs each conformance scenario in `tests/fixtures/` through
`natms.service.Instances` and records, for every step of its event log, the
full state (nodes with labels and justifications, ⊥ included, and the
nogoods) and the query result for every environment over that step's
assumptions when there are at most 8 of them (2^8 environments). It checks
the final labels against the fixture's `expected` block before writing.

## Two data sources

| | Live (`/ui/` on a running API) | Static (`dist/cairn-demo.html`, or `/ui/#mode=static`) |
|---|---|---|
| states | `GET /instances/{id}/numbered?as_of=k` | precomputed snapshots |
| context queries | evaluated in the browser from the engine's labels at step k | precomputed results; beyond 2^8 environments, evaluated in the browser from the engine's labels (the panel says which) |
| scenarios | replayed into a live instance named `<scenario> (scenario)` through the public routes, reused on later visits | read from the inlined data |
| builder | available | hidden |

`sources.js` holds both behind one session interface, so the rest of the UI
does not know which it is talking to.

## What is on screen

**Timeline.** Step through the event log: first, previous, play, next,
latest, or drag the slider (ticks are coloured by event kind; arrow keys
step too). Node positions are computed once from the final state, so
scrubbing never moves the graph; nodes and justifications simply appear.

**Justification graph.** Hand-rolled layered layout in SVG (longest-path
layers, barycentre ordering, light relaxation), top-to-bottom or
left-to-right, whichever fits the space better. Shapes and colour carry the
model:

- premise: grey square-cornered box
- assumption: blue pill; its negation: the same hue, hatched with a dashed
  outline, and the pair joined by a dotted bar with a `¬` marker
- derived node: plain box; a node whose label is empty ("out") is dotted
  and struck through
- ⊥: red circle; red is used only for ⊥ and nogoods
- justification: an arrow; with several antecedents the lines meet at a
  junction dot first. Hover (or tap) an edge for its informant
- the badge on a node is the size of its label (on ⊥, the nogood count)

Complement bridges (`⊥ ⇐ A ∧ ¬A`) are hidden unless the checkbox is on, or
a trace passes through one.

**Label.** Select a node to list its label environments as chips. Hover,
focus or tap an environment and the graph shows *why the node holds
there*: the assumptions of that environment, and every justification whose
antecedents hold in it, traced back to assumptions and premises, in amber.
"Lens" applies that environment as the context. If the step just removed
environments from this node they are listed, struck through, with the
nogood that pruned them (or the smaller environment that subsumed them).

**Context lens.** Toggle assumptions (pairs sit side by side) to choose one
world. The graph keeps lit only what holds in it, with a check mark, and
the panel lists what follows beyond the chosen assumptions. If the context
is inconsistent the panel names the nogood it contains and where that
nogood came from, and the graph traces the derivation of ⊥. Selecting a
node that holds draws its derivation within the context.

**This step.** The event in plain words and its effect: new nogoods, label
environments added (blue `+`) and removed (red `−`, struck through, with
the reason). Stepping forward animates the change in the graph: a blue halo
on nodes that gained environments, a red one on nodes that lost one to a
nogood.

**Nogoods.** The minimal nogoods, each tagged `complement` (A with ¬A),
`declared` (a nogood event over exactly these assumptions) or `derived`
(reached through ⊥'s justifications, such as modus tollens through a
complement bridge). Hover to trace the contradiction; "Lens" applies it.

**Builder** (live only). Add a premise, assumption, assumption pair, node,
justification or nogood to the current instance, or start an empty one.
Rejected events show the server's reason; accepted ones jump to the new
step and animate what changed.

**Concepts.** A short plain-language glossary in a dialog.

Theme follows the system (light or dark) and can be cycled with the
header button. Layout adapts from desktop (graph beside the panels) to
iPad portrait (graph above two columns of panels) to phone (one column).
Nodes and environments are keyboard focusable; Escape clears the trace,
then the selection, then the lens.

## The shared reasoning vocabulary (`reasoning.css`, `reasoning.js`)

Cairn's colours are the reference for every surface that shows ATMS
reasoning, so they live in a layer another project can take
unmodified:

- `src/natms/ui/reasoning.css` holds the `--r-*` tokens (light and dark,
  following `prefers-color-scheme` and `:root[data-theme]`) and the
  components. Hue carries logic, ink density carries magnitude, chrome
  carries brand: `--r-as` (blue) is an assumption, an environment, an
  unsigned term, "at risk"; `--r-bot` (red) is ⊥, a nogood, an empty
  label, blocked, and nothing else; `--r-path` (amber) is the derivation
  being traced; `--r-ok` (sage) holds outright. Magnitudes use the neutral
  `--r-mag-*` ramp, sources and provenance use neutral tags.
- Components: the assumption chip (`.r-chip`, states `is-signed`,
  `is-neg`, `is-nogood`, `is-pruned`, `is-traced`, `is-fold`, with an
  `@source` tag), the environment tray (`.r-env`, chips joined by ∧) and
  label stack (`.r-label`), the nogood card (`.r-nogood`: ⊥, the
  red-ringed environment, a kind tag, the asserting source, the clause),
  the status scale (`.r-status`, `.r-verdict`: ready ✓, at risk ◐,
  exception ◆, blocked ⊥), meters (`.r-meter`), provenance tags (`.r-tag`)
  and the Why card in a side or bottom sheet (`.r-why`, `.r-sheet`).
- `src/natms/ui/reasoning.js` is a classic script (no modules, works from
  `file://`) that defines `window.Reasoning`: DOM builders for each
  component (text is written with `textContent` only), the sheet
  controller (opened by tap or click, never hover; Esc and × close it and
  return focus), and the label logic: `labelStatus(envs, {signed,
  exception})` is the verdict a label implies (empty → blocked; an
  environment with nothing open → ready; one whose open terms are all
  accepted exceptions → exception; otherwise at risk). The pure functions
  are tested under node in `tests/test_reasoning_js.py`.
- `src/natms/ui/reasoning.html` (served at `/ui/reasoning.html`) draws
  every token and component on Cairn's grey ground or a parchment one, in
  either theme, including a working Why card.

Cairn itself loads `reasoning.css` before `styles.css`, whose `--as`,
`--bot`, `--path` and `--premise-bg` are aliases of the `--r-*`
tokens; the static demo inlines both.

**Taking a copy.** Copy both files byte for byte, note the cairn-py version
they came from, and do not edit them there: a change is made here and
copied again.

## Read-only routes behind it

These are cairn-py extensions, not part of [CONTRACT.md](../CONTRACT.md);
they read only, and they go through `natms.service.Instances` like every
other route:

| method and path | result |
|---|---|
| `GET /instances/{id}/events` | `{"events": [{"seq", "kind", "payload", "key"}]}` |
| `GET /instances/{id}/numbered?as_of=k` | `{"id", "step", "nodes" (⊥ included), "nogoods"}` after the first `k` events (all if omitted), nodes numbered in the order the log names them (contract version 1's shapes; no write takes the numbers) |

The contract's own reads (`GET …/state`, `POST …/query`, every `GET` below
an instance) take `as_of=k` too, and name nodes by datum.

A past step is replayed into a fresh ATMS and never cached; the live
instance is not touched.

## Screenshots

`docs/ui/`:

- `ipad-light-tweety-lens.png`: context {tweety_is_penguin} with
  tweety_is_bird selected; the default is defeated
- `ipad-dark-gde-inconsistent.png`: context {ok_A, ok_B} is the GDE
  conflict; the path to ⊥ through the prediction
- `desktop-light-sherlock-pruning.png`: static demo, the step that rules
  out the butler, with the pruned environment struck through
- `desktop-dark-xor-label-trace.png`: some_chosen's three worlds, tracing {b}
- `desktop-light-modus-tollens-nogood.png`: the derived nogood {p, ¬q}
  traced through the complement bridge
- `desktop-dark-gde.png`, `phone-light-sherlock-lens.png`,
  `phone-dark-triangle.png`, `phone-dark-tweety-static.png`

## Deferred

- Pan and pinch-zoom on the graph (zoom buttons and an inner scroll area
  for now).
- Listing the maximal consistent contexts ("all the worlds") and jumping
  between them.
- A side-by-side diff of two arbitrary steps rather than one step and its
  predecessor.
- Edge routing around nodes for long, layer-skipping justifications.
