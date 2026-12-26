// SPDX-License-Identifier: Apache-2.0
// Copyright 2026 Tin Balloon LLC
//
// reasoning.js — DOM builders for the components in reasoning.css, plus the label logic they share.
// A classic script (no modules, no dependencies) so a page opened from file:// can load it; it defines
// window.Reasoning, and module.exports under node, where the pure functions are tested.
//
//   labelStatus(envs, opts)   the verdict a label implies: ready, exception, risk (at risk) or blocked
//   orderEnv(items)           unsigned first, then negations, then signed terms
//   foldEnv(items, max)       more than `max` chips fold by source ("@team:web ×5")
//   chip / env / label        component 1 and 2: the assumption chip, environment tray, label stack
//   nogood / clause           component 3: the nogood card; the clause (a sentence + its document) behind a term
//   glyph / status / verdict  the status scale (◐ is drawn, so it reads the same in every font)
//   meter / tag               magnitudes and provenance tags
//   why(spec)                 component 4: the Why card, five questions in a fixed order
//   sheet(opts)               the side or bottom sheet the Why card opens in (tap or click, never hover)
//
// Every builder writes text with textContent only: the data is untrusted.
(function (root, factory) {
  'use strict';
  const api = factory();
  if (typeof module === 'object' && module.exports) module.exports = api;
  if (root) root.Reasoning = api;
})(typeof window !== 'undefined' ? window : (typeof globalThis !== 'undefined' ? globalThis : null), function () {
  'use strict';

  const VERDICTS = {
    ready:     { glyph: '✓', text: 'ready',     means: 'holds outright: only signed terms and premises, nothing open' },
    risk:      { glyph: '◐', text: 'at risk',   means: 'holds only under unsigned assumptions' },
    exception: { glyph: '◆', text: 'exception', means: 'holds under an accepted assumption that expires' },
    blocked:   { glyph: '⊥', text: 'blocked',   means: 'the label is empty: a nogood rules out every environment' },
    neutral:   { glyph: '·', text: '',          means: '' },
  };
  const STATES = ['unsigned', 'signed', 'neg', 'nogood', 'pruned', 'traced', 'fold'];

  // ---------- pure ----------
  const nameOf = it => (it && typeof it === 'object') ? String(it.name) : String(it);
  const isSigned = it => !!(it && typeof it === 'object' && (it.state === 'signed' || (it.states || []).includes('signed')));
  const isNeg = it => !!(it && typeof it === 'object' && (it.state === 'neg' || (it.states || []).includes('neg')));

  // envs: array of environments, each an array of names or chip specs.
  // opts.signed(name) -> true when the term is signed (a premise to the reader);
  // opts.exception(name) -> true when the term is open but accepted under an expiring exception.
  // Empty label -> blocked. Some environment with nothing open -> ready. Some environment whose open terms are
  // all exceptions -> exception. Otherwise every environment needs an unsigned assumption -> risk.
  function labelStatus(envs, opts) {
    opts = opts || {};
    const signed = opts.signed || ((n, it) => isSigned(it));
    const exception = opts.exception || (() => false);
    if (!envs || !envs.length) return 'blocked';
    let best = 'risk';
    for (const env of envs) {
      const open = (env || []).filter(it => !signed(typeof it === 'object' ? it.name : it, it));
      if (!open.length) return 'ready';
      if (open.every(it => exception(typeof it === 'object' ? it.name : it, it))) best = 'exception';
    }
    return best;
  }

  function rank(it) { return isSigned(it) ? 2 : isNeg(it) ? 1 : 0; }
  function orderEnv(items) {
    return (items || []).map((it, i) => [it, i]).sort((a, b) => (rank(a[0]) - rank(b[0])) || (a[1] - b[1])).map(p => p[0]);
  }

  // More than `max` chips: chips that share a source with at least one other fold into one chip per source
  // (kept in first-seen order, with the members kept for a tap to expand); lone chips stay as they are.
  function foldEnv(items, max) {
    max = max == null ? 6 : max;
    items = items || [];
    if (items.length <= max) return items.slice();
    const bySrc = new Map();
    for (const it of items) {
      const src = (it && typeof it === 'object' && it.source) || '';
      if (!bySrc.has(src)) bySrc.set(src, []);
      bySrc.get(src).push(it);
    }
    const out = [], done = new Set();
    for (const it of items) {
      const src = (it && typeof it === 'object' && it.source) || '';
      const grp = bySrc.get(src);
      if (!src || grp.length < 2) { out.push(it); continue; }
      if (done.has(src)) continue;
      done.add(src);
      const signedAll = grp.every(isSigned);
      out.push({ fold: true, source: src, count: grp.length, items: grp, state: signedAll ? 'signed' : 'unsigned' });
    }
    return out;
  }

  // ---------- DOM ----------
  function h(tag, props) {
    const e = document.createElement(tag);
    if (props) for (const k of Object.keys(props)) {
      const v = props[k];
      if (v == null || v === false) continue;
      if (k === 'class') e.className = v;
      else if (k === 'text') e.textContent = v;
      else if (k.slice(0, 2) === 'on' && typeof v === 'function') e.addEventListener(k.slice(2), v);
      else e.setAttribute(k, v === true ? '' : v);
    }
    for (let i = 2; i < arguments.length; i++) append(e, arguments[i]);
    return e;
  }
  function append(e, c) {
    if (c == null || c === false) return;
    if (Array.isArray(c)) { for (const x of c) append(e, x); return; }
    e.append(c && c.nodeType ? c : document.createTextNode(String(c)));
  }

  function stateClasses(spec) {
    const st = [].concat(spec.state ? [spec.state] : [], spec.states || []);
    return st.filter(s => STATES.includes(s) && s !== 'unsigned').map(s => ' is-' + s).join('');
  }

  // spec: {name, source?, state?|states?, title?, onClick?, glyph?} or a plain name
  function chip(spec) {
    if (spec == null || typeof spec !== 'object') spec = { name: spec };
    if (spec.fold) return foldChip(spec);
    const cls = 'r-chip' + stateClasses(spec);
    const kids = [];
    if (spec.glyph) kids.push(h('span', { class: 'r-glyph', 'aria-hidden': 'true' }, spec.glyph));
    kids.push(h('span', { class: 'r-chip__name' }, spec.label != null ? spec.label : spec.name));
    if (spec.source) kids.push(h('span', { class: 'r-src' }, '@' + spec.source));
    const title = spec.title || (String(spec.name) + (spec.source ? ' @' + spec.source : '') + describeState(spec));
    if (spec.onClick) return h('button', { type: 'button', class: cls, title, onclick: spec.onClick, 'data-name': spec.name }, kids);
    return h('span', { class: cls, title, 'data-name': spec.name }, kids);
  }
  function describeState(spec) {
    const st = [].concat(spec.state ? [spec.state] : [], spec.states || []);
    const words = { signed: 'signed', neg: 'denied / negated', nogood: 'in a nogood', pruned: 'pruned', traced: 'on the traced path' };
    const w = st.map(s => words[s]).filter(Boolean);
    return w.length ? ' — ' + w.join(', ') : (st.includes('unsigned') || !st.length ? ' — unsigned' : '');
  }
  function foldChip(spec) {
    const names = spec.items.map(nameOf);
    const el = h('button', { type: 'button', class: 'r-chip is-fold' + (spec.state === 'signed' ? ' is-signed' : ''),
      title: names.join(', '), 'aria-expanded': 'false' },
      h('span', { class: 'r-src' }, '@' + spec.source), h('span', { class: 'r-chip__name' }, '×' + spec.count));
    el.addEventListener('click', () => {
      const frag = document.createDocumentFragment();
      spec.items.forEach((it, i) => { if (i) frag.append(and()); frag.append(chip(it)); });
      el.replaceWith(frag);
    });
    return el;
  }
  function and() { return h('span', { class: 'r-and', 'aria-hidden': 'true' }, '∧'); }

  // items: chip specs; opts: {bad?, traced?, fold? (max before folding; 0 = never), order? (default true)}
  function env(items, opts) {
    opts = opts || {};
    items = items || [];
    if (!items.length) return h('span', { class: 'r-env is-empty', title: 'the empty environment: holds with nothing assumed' }, '∅');
    const ordered = opts.order === false ? items : orderEnv(items);
    const shown = opts.fold === 0 ? ordered : foldEnv(ordered, opts.fold == null ? 6 : opts.fold);
    const box = h('span', { class: 'r-env' + (opts.bad ? ' is-bad' : '') + (opts.traced ? ' is-traced' : ''),
      role: 'group', 'aria-label': (opts.bad ? 'nogood: ' : 'environment: ') + ordered.map(nameOf).join(' and ') });
    shown.forEach((it, i) => { if (i) box.append(and()); box.append(chip(it)); });
    return box;
  }

  // envs: array of environments (arrays of chip specs). opts: {max? (trays shown before "+n more"), fold?, title?, empty?}
  function label(envs, opts) {
    opts = opts || {};
    envs = envs || [];
    const max = opts.max == null ? 4 : opts.max;
    const box = h('div', { class: 'r-label' });
    const head = h('div', { class: 'r-label__head' },
      h('span', { class: 'r-count' + (envs.length ? ' is-as' : ' is-bad') }, envs.length + ' environment' + (envs.length === 1 ? '' : 's')),
      opts.title ? h('span', null, opts.title) : null);
    box.append(head);
    if (!envs.length) {
      box.append(h('div', { class: 'r-label__row' }, h('span', { class: 'r-env is-bad' }, h('span', { class: 'r-chip__name' }, opts.empty || 'empty label: no environment'))));
      return box;
    }
    const row = (e, i) => h('div', { class: 'r-label__row' }, h('span', { class: 'r-label__n', 'aria-hidden': 'true' }, String(i + 1)), env(e, { fold: opts.fold }));
    envs.slice(0, max).forEach((e, i) => box.append(row(e, i)));
    if (envs.length > max) {
      const rest = envs.slice(max);
      const more = h('button', { type: 'button', class: 'r-chip is-fold', 'aria-expanded': 'false' }, '+' + rest.length + ' more environment' + (rest.length === 1 ? '' : 's'));
      more.addEventListener('click', () => { const frag = document.createDocumentFragment(); rest.forEach((e, i) => frag.append(row(e, max + i))); more.replaceWith(frag); });
      box.append(h('div', { class: 'r-label__more' }, more));
    }
    return box;
  }

  // spec: {id?, ace? (a controlled-language sentence), text? (any other), doc?: {title, url?, detail?}, note?}
  function clause(spec) {
    spec = spec || {};
    const doc = spec.doc;
    return h('blockquote', { class: 'r-clause' },
      spec.id ? h('span', { class: 'r-clause__id' }, spec.id) : null,
      h('span', { class: 'r-clause__ace' }, spec.ace || spec.text || '—'),
      doc ? h('span', { class: 'r-clause__doc' }, '— ', doc.url ? h('a', { href: doc.url, target: '_blank', rel: 'noopener' }, doc.title || doc.url) : (doc.title || ''), doc.detail ? ' · ' + doc.detail : '') : null,
      spec.note ? h('span', { class: 'r-clause__doc' }, spec.note) : null);
  }

  // spec: {kind, source?, title?, env?: chip specs (shown red-ringed), note?, clause?: clause spec | [..], repair?}
  function nogood(spec) {
    spec = spec || {};
    const members = (spec.env || []).map(it => {
      const s = typeof it === 'object' ? Object.assign({}, it) : { name: it };
      s.states = [].concat(s.states || [], 'nogood');
      return s;
    });
    const clauses = [].concat(spec.clause || []).filter(Boolean);
    return h('div', { class: 'r-nogood', role: 'group', 'aria-label': 'nogood' + (spec.kind ? ' (' + spec.kind + ')' : '') },
      h('span', { class: 'r-nogood__bot', 'aria-hidden': 'true' }, '⊥'),
      h('div', { class: 'r-nogood__head' },
        spec.kind ? h('span', { class: 'r-kind' }, spec.kind) : null,
        spec.title ? h('b', null, spec.title) : null,
        spec.source ? h('span', { class: 'r-src is-tag' }, '@' + spec.source) : null),
      h('div', { class: 'r-nogood__body' },
        members.length ? env(members, { bad: true, fold: 0, order: false }) : null,
        spec.note ? h('p', { class: 'r-nogood__note' }, spec.note) : null,
        clauses.map(clause),
        spec.repair ? h('p', { class: 'r-nogood__note' }, h('b', null, 'repair: '), spec.repair) : null));
  }

  // the glyph element: ◐ is drawn (.r-half), the others are text
  function glyph(kind, override) {
    if (override) return h('i', { 'aria-hidden': 'true' }, override);
    if (kind === 'risk') return h('i', { 'aria-hidden': 'true' }, h('span', { class: 'r-half' }));
    return h('i', { 'aria-hidden': 'true' }, (VERDICTS[kind] || VERDICTS.neutral).glyph);
  }
  function status(kind, text, opts) {
    const v = VERDICTS[kind] || VERDICTS.neutral;
    return h('span', { class: 'r-status is-' + (VERDICTS[kind] ? kind : 'neutral'), title: (opts && opts.title) || v.means || null },
      glyph(kind, opts && opts.glyph), ' ' + (text != null ? text : v.text));
  }
  function verdict(kind, text, opts) {
    const v = VERDICTS[kind] || VERDICTS.neutral;
    return h('span', { class: 'r-verdict is-' + (VERDICTS[kind] ? kind : 'neutral'), title: (opts && opts.title) || v.means || null },
      glyph(kind, opts && opts.glyph), text != null ? text : v.text);
  }
  function meter(frac, labelText, opts) {
    const f = Math.max(0, Math.min(1, Number(frac) || 0));
    return h('span', { class: 'r-meter' + (opts && opts.big ? ' is-big' : ''), role: 'img', 'aria-label': labelText || '', title: labelText || null },
      h('span', { style: 'width:' + (f * 100).toFixed(1) + '%' }));
  }
  function tag(kind, text) { return h('span', { class: 'r-tag' + (kind ? ' is-' + kind : '') }, text != null ? text : kind); }

  // ---------- the Why card ----------
  // spec: {
  //   title, sub?,
  //   verdict: {kind, text?, lead?},                       1. does it hold, and how firmly
  //   facts?: [[k, v], ...],                                 (numbers under the verdict)
  //   label: {envs, note?, max?, fold?, empty?},             2. the environments it holds under
  //   nogoods?: [nogood spec, ...], nogoodNote?,             3. which nogood emptied the label, if blocked
  //   clauses?: [{name, source?, state?, items: [clause spec], note?}], clauseNote?, clauseMax? (6),  4. the clause per term
  //   next: {lead, facts?, note?}                            5. the action that would change the verdict
  // }
  // Chips in the label are buttons when the term has a clause entry: a tap opens and focuses that entry.
  function why(spec) {
    spec = spec || {};
    const root = h('div', { class: 'r-why' });
    const titleId = 'r-why-t-' + Math.random().toString(36).slice(2, 8);
    root.append(h('div', { class: 'r-why__title' }, h('h2', { id: titleId, tabindex: '-1' }, spec.title || ''), spec.sub ? h('span', { class: 'r-why__sub' }, spec.sub) : null));
    root.dataset.titleId = titleId;
    const q = (n, title, ...kids) => h('section', { class: 'r-why__q', 'aria-label': title }, h('h3', null, h('span', { class: 'r-why__n' }, String(n)), title), kids);

    const vd = spec.verdict || {};
    root.append(q(1, 'Verdict',
      h('p', { class: 'r-why__lead' }, verdict(vd.kind, vd.text), vd.lead ? [' ', vd.lead] : null),
      spec.facts && spec.facts.length ? h('dl', { class: 'r-why__facts' }, spec.facts.filter(p => p && p[1] != null).map(p => [h('dt', null, p[0]), h('dd', null, p[1])])) : null));

    // the Clause list shows `clauseMax` entries (default 6) and folds the rest behind a button, so Next action stays
    // in reach; a chip tap on a folded term unfolds it first
    const clauseEntries = new Map();
    const clauseBox = h('ul', { class: 'r-why__list' });
    const cmax = spec.clauseMax == null ? 6 : spec.clauseMax;
    const folded = [];
    (spec.clauses || []).forEach((c, i) => {
      const d = h('details', { class: 'r-why__clause' },
        h('summary', null, chip({ name: c.name, source: c.source, state: c.state }), c.note ? [' ', h('span', { class: 'r-why__muted' }, c.note)] : null),
        (c.items || []).length ? c.items.map(clause) : h('p', { class: 'r-why__muted' }, c.empty || 'no clause text recorded for this term'));
      clauseEntries.set(String(c.name), d);
      const li = h('li', i < cmax ? null : { hidden: true }, d);
      if (i >= cmax) folded.push(li);
      clauseBox.append(li);
    });
    let unfold = null;
    if (folded.length) {
      unfold = h('button', { type: 'button', class: 'r-chip is-fold', 'aria-expanded': 'false' }, '+' + folded.length + ' more term' + (folded.length === 1 ? '' : 's'));
      unfold.addEventListener('click', () => { folded.forEach(li => { li.hidden = false; }); unfold.parentNode && unfold.parentNode.remove(); });
      clauseBox.append(h('li', null, unfold));
    }
    const openClause = name => () => {
      const d = clauseEntries.get(String(name)); if (!d) return;
      if (d.parentNode && d.parentNode.hidden && unfold) unfold.click();
      d.open = true;
      const s = d.querySelector('summary'); if (s) s.focus();
      if (d.scrollIntoView) d.scrollIntoView({ block: 'nearest', behavior: 'smooth' });
    };
    const withTap = it => {
      const s = typeof it === 'object' ? Object.assign({}, it) : { name: it };
      if (clauseEntries.has(String(s.name)) && !s.onClick) s.onClick = openClause(s.name);
      return s;
    };

    const lb = spec.label || {};
    root.append(q(2, 'Label',
      lb.note ? h('p', { class: 'r-why__muted' }, lb.note) : null,
      label((lb.envs || []).map(e => e.map(withTap)), { max: lb.max, fold: lb.fold, empty: lb.empty })));

    const ngs = spec.nogoods || [];
    root.append(q(3, 'Nogood',
      ngs.length ? h('div', { class: 'r-why__list' }, ngs.map(ng => nogood(Object.assign({}, ng, { env: (ng.env || []).map(withTap) })))) :
        h('p', { class: 'r-why__muted' }, spec.nogoodNote || 'none: no nogood touches this label')));

    root.append(q(4, 'Clause',
      spec.clauseNote ? h('p', { class: 'r-why__muted' }, spec.clauseNote) : null,
      (spec.clauses || []).length ? clauseBox : h('p', { class: 'r-why__muted' }, 'no clause behind these terms')));

    const nx = spec.next || {};
    root.append(q(5, 'Next action',
      h('div', { class: 'r-why__next' },
        h('p', { class: 'r-why__lead' }, nx.lead || 'nothing would change the verdict'),
        nx.facts && nx.facts.length ? h('dl', { class: 'r-why__facts', style: 'margin-top:6px' }, nx.facts.filter(p => p && p[1] != null).map(p => [h('dt', null, p[0]), h('dd', null, p[1])])) : null,
        nx.note ? h('p', { class: 'r-why__muted', style: 'margin-top:6px' }, nx.note) : null)));
    return root;
  }

  // ---------- the sheet ----------
  // opts: {label?: 'Why', onClose?}. open(content, opener) shows `content` and moves focus to its heading;
  // close() hides it and returns focus to the opener. Esc closes; on a narrow screen the backdrop closes too.
  // A side sheet (wide screens) is non-modal: the page stays usable and a second tap just replaces the content.
  function sheet(opts) {
    opts = opts || {};
    const backdrop = h('div', { class: 'r-sheet-backdrop', hidden: true });
    const body = h('div', { class: 'r-sheet__body', tabindex: '-1' });
    const close = h('button', { type: 'button', class: 'r-sheet__close', 'aria-label': 'Close' }, '×');
    const el = h('aside', { class: 'r-sheet', hidden: true, role: 'dialog', 'aria-modal': 'false', 'aria-label': opts.label || 'Why' },
      h('div', { class: 'r-sheet__bar' }, h('span', { class: 'r-sheet__grip', 'aria-hidden': 'true' }), h('span', { class: 'r-sheet__label' }, opts.label || 'Why'), close),
      body);
    document.body.append(backdrop, el);
    let opener = null;
    function open(content, from) {
      if (from) opener = from;
      body.replaceChildren(content);
      body.scrollTop = 0;
      const tid = content && content.dataset && content.dataset.titleId;
      if (tid) el.setAttribute('aria-labelledby', tid);
      el.hidden = false; backdrop.hidden = false;
      document.body.classList.add('r-sheet-open');
      const t = tid && document.getElementById(tid);
      (t || body).focus({ preventScroll: true });
    }
    function hide() {
      if (el.hidden) return;
      el.hidden = true; backdrop.hidden = true;
      document.body.classList.remove('r-sheet-open');
      if (opener && opener.isConnected && opener.focus) opener.focus({ preventScroll: true });
      opener = null;
      if (opts.onClose) opts.onClose();
    }
    close.addEventListener('click', hide);
    backdrop.addEventListener('click', hide);
    document.addEventListener('keydown', e => { if (e.key === 'Escape' && !el.hidden) { e.stopPropagation(); hide(); } }, true);
    return { el, body, open, close: hide, isOpen: () => !el.hidden };
  }

  return { version: '1', VERDICTS, labelStatus, orderEnv, foldEnv, chip, env, label, clause, nogood, glyph, status, verdict, meter, tag, why, sheet, h };
});
