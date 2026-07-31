/* fieldsync capture app — the client half of the sync protocol, in the browser.
 *
 * This file is the same design as `src/fieldsync/client.py`, in JS, because a PWA
 * cannot import Python. The parts that must agree exactly are:
 *
 *   1. the HLC encode format — `%015d.%06d.%s`, so a browser-issued timestamp sorts
 *      identically to a Python-issued one on the server
 *   2. the op id — sha256 over the same canonical field order, so an op created here
 *      and an op created by the CLI for the same edit are the *same op* and the
 *      server's primary key collapses them
 *   3. the outbox rule — clear by acked id, never "clear on 200"
 *
 * `tests/test_pwa_parity.py` asserts (1) and (2) against the Python implementation by
 * running this file's hashing logic in Node and comparing digests. Without that, the
 * two halves could drift and every retry from a browser would become a duplicate note
 * in the report — a silent divergence that no test of either half alone would catch.
 *
 * Storage is IndexedDB, not localStorage: localStorage is synchronous, size-capped
 * around 5 MB, and gets cleared under storage pressure on mobile Safari, which for a
 * field app means "the crew's afternoon disappeared when the OS needed room".
 */

'use strict';

const DB_NAME = 'fieldsync';
const DB_VERSION = 1;
// Which inspection this page is filling. Read from `?record=` so one deployment can
// serve a crew's whole worklist by URL — a real requirement, not a test hook: an
// inspector opens the asset they are standing at, and the link works offline because the
// shell is cached and the record's ops are already local.
const RECORD_ID = new URLSearchParams(location.search).get('record') || 'BR-1042';

// ---------------------------------------------------------------------------
// HLC — must match src/fieldsync/hlc.py exactly.
// ---------------------------------------------------------------------------

const clock = { physical: 0, logical: 0, deviceId: null };

function pad(n, width) { return String(n).padStart(width, '0'); }

function encodeHLC(physical, logical, deviceId) {
  // Fixed widths so the string form sorts like the tuple form. The server does
  // `ORDER BY hlc` and `MAX(hlc)` as string comparisons, so a different width here
  // would make the browser's ops sort into the wrong place in the log.
  return `${pad(physical, 15)}.${pad(logical, 6)}.${deviceId}`;
}

function tick() {
  const now = Date.now();
  if (now > clock.physical) { clock.physical = now; clock.logical = 0; }
  else { clock.logical += 1; }
  return encodeHLC(clock.physical, clock.logical, clock.deviceId);
}

function observe(hlcStr) {
  // The half that buys causality: after seeing a remote stamp, every stamp this
  // device issues is strictly greater, so an edit made in response to what another
  // inspector wrote cannot lose to it.
  const [p, l] = hlcStr.split('.');
  const rp = parseInt(p, 10), rl = parseInt(l, 10);
  const now = Date.now();
  const np = Math.max(clock.physical, rp, now);
  if (np === clock.physical && np === rp) clock.logical = Math.max(clock.logical, rl) + 1;
  else if (np === clock.physical) clock.logical += 1;
  else if (np === rp) clock.logical = rl + 1;
  else clock.logical = 0;
  clock.physical = np;
}

// ---------------------------------------------------------------------------
// Op identity — must match src/fieldsync/ops.py::op_id exactly.
// ---------------------------------------------------------------------------

function canonical(value) {
  // JSON with sorted object keys and no whitespace. `sort_keys` is what makes
  // {lat,lon} and {lon,lat} one value; without it the same GPS reading hashes two
  // ways and retransmission stops being idempotent for the field most likely to be
  // resent from a flaky device.
  if (value === null || typeof value !== 'object') return JSON.stringify(value);
  if (Array.isArray(value)) return '[' + value.map(canonical).join(',') + ']';
  const keys = Object.keys(value).sort();
  return '{' + keys.map((k) => JSON.stringify(k) + ':' + canonical(value[k])).join(',') + '}';
}

async function opId(op) {
  const payload = [
    op.record_id,
    op.field,
    op.kind,
    canonical(op.value),
    op.hlc,
    op.device_id,
    String(op.schema_version),
    canonical([...(op.deps || [])].sort()),
    canonical([...(op.removes || [])].sort()),
  ].join('|');
  const bytes = new TextEncoder().encode(payload);
  const digest = await crypto.subtle.digest('SHA-256', bytes);
  return [...new Uint8Array(digest)]
    .map((b) => b.toString(16).padStart(2, '0'))
    .join('')
    .slice(0, 32);
}

// ---------------------------------------------------------------------------
// IndexedDB: the local oplog and the outbox.
// ---------------------------------------------------------------------------

let db = null;

function openDB() {
  return new Promise((resolve, reject) => {
    const req = indexedDB.open(DB_NAME, DB_VERSION);
    req.onupgradeneeded = () => {
      const d = req.result;
      if (!d.objectStoreNames.contains('ops')) {
        const s = d.createObjectStore('ops', { keyPath: 'id' });
        s.createIndex('outbox', 'outbox');
      }
      if (!d.objectStoreNames.contains('meta')) d.createObjectStore('meta', { keyPath: 'k' });
    };
    req.onsuccess = () => resolve(req.result);
    req.onerror = () => reject(req.error);
  });
}

function tx(stores, mode, fn) {
  return new Promise((resolve, reject) => {
    const t = db.transaction(stores, mode);
    const out = fn(t);
    t.oncomplete = () => resolve(out);
    t.onerror = () => reject(t.error);
    t.onabort = () => reject(t.error);
  });
}

function all(storeName) {
  return new Promise((resolve, reject) => {
    const req = db.transaction(storeName, 'readonly').objectStore(storeName).getAll();
    req.onsuccess = () => resolve(req.result);
    req.onerror = () => reject(req.error);
  });
}

async function putOp(op, outbox) {
  // `add` rather than `put`, and a swallowed ConstraintError: an op id already present
  // means this exact edit is already stored, and overwriting it could clear an
  // `outbox: 1` flag that has not been acked yet — which would lose the edit.
  await tx(['ops'], 'readwrite', (t) => {
    const req = t.objectStore('ops').add({ ...op, outbox: outbox ? 1 : 0 });
    req.onerror = (e) => { e.preventDefault(); e.stopPropagation(); };
  });
}

async function getMeta(k, dflt) {
  return new Promise((resolve) => {
    const req = db.transaction('meta', 'readonly').objectStore('meta').get(k);
    req.onsuccess = () => resolve(req.result ? req.result.v : dflt);
    req.onerror = () => resolve(dflt);
  });
}

async function setMeta(k, v) {
  await tx(['meta'], 'readwrite', (t) => t.objectStore('meta').put({ k, v }));
}

async function outboxOps() {
  const ops = await all('ops');
  return ops.filter((o) => o.outbox === 1).sort((a, b) => (a.hlc < b.hlc ? -1 : 1));
}

async function ackIds(ids) {
  // Clear ONLY the ids the server named. "Clear the outbox after a 200" is how a
  // partial success turns into lost edits.
  const set = new Set(ids);
  const ops = await all('ops');
  await tx(['ops'], 'readwrite', (t) => {
    const store = t.objectStore('ops');
    for (const o of ops) if (o.outbox === 1 && set.has(o.id)) store.put({ ...o, outbox: 0 });
  });
}

// ---------------------------------------------------------------------------
// Merge — the same policies as src/fieldsync/policies.py.
// ---------------------------------------------------------------------------

let SCHEMA = { version: null, fields: [] };
const bySpec = () => Object.fromEntries(SCHEMA.fields.map((f) => [f.name, f]));

function frontier(ops) {
  const superseded = new Set();
  for (const o of ops) for (const d of o.deps || []) superseded.add(d);
  const live = ops.filter((o) => !superseded.has(o.id));
  return live.length ? live : ops.slice().sort(cmpHLC).slice(-1);
}

function cmpHLC(a, b) { return a.hlc < b.hlc ? -1 : a.hlc > b.hlc ? 1 : 0; }

function mergeField(field, ops) {
  const spec = bySpec()[field];
  if (!spec) return { value: undefined, conflict: null, tips: [] };
  const sorted = ops.slice().sort(cmpHLC);
  switch (spec.policy) {
    case 'lww': {
      const w = sorted[sorted.length - 1];
      return { value: w.value, conflict: null, tips: [w.id] };
    }
    case 'max_wins': {
      const f = frontier(ops);
      const w = f.reduce((best, o) => (o.value > best.value ? o : best), f[0]);
      return { value: w.value, conflict: null, tips: f.map((o) => o.id).sort() };
    }
    case 'append':
      return {
        value: sorted.map((o) => ({ text: o.value, device_id: o.device_id })),
        conflict: null,
        tips: ops.map((o) => o.id).sort(),
      };
    case 'g_set':
      return {
        value: [...new Set(ops.map((o) => o.value))].sort(),
        conflict: null,
        tips: ops.map((o) => o.id).sort(),
      };
    case 'or_set': {
      // Observed-remove: a removal retracts exactly the additions its author saw, so
      // a tag re-added concurrently with a removal survives. Tracking removed
      // *values* instead would drop the second inspector's finding.
      const removed = new Set();
      for (const o of ops) if (o.kind === 'remove') for (const r of o.removes || []) removed.add(r);
      const live = ops.filter((o) => o.kind === 'add' && !removed.has(o.id));
      return {
        value: [...new Set(live.map((o) => o.value))].sort(),
        conflict: null,
        tips: ops.map((o) => o.id).sort(),
      };
    }
    case 'best_accuracy': {
      const f = frontier(ops);
      const acc = (o) => (o.value && o.value.accuracy_m != null ? o.value.accuracy_m : Infinity);
      const w = f.reduce((best, o) => (acc(o) < acc(best) ? o : best), f[0]);
      return { value: w.value, conflict: null, tips: f.map((o) => o.id).sort() };
    }
    case 'manual_review': {
      const f = frontier(ops).slice().sort(cmpHLC);
      const distinct = new Set(f.map((o) => canonical(o.value)));
      const shown = f[f.length - 1];
      if (distinct.size <= 1) return { value: shown.value, conflict: null, tips: f.map((o) => o.id) };
      return {
        value: shown.value,
        conflict: {
          field,
          reason: `${distinct.size} concurrent values on a manual-review field`,
          candidates: f.map((o) => ({ value: o.value, device_id: o.device_id, op_id: o.id })),
        },
        tips: f.map((o) => o.id).sort(),
      };
    }
    default:
      return { value: undefined, conflict: null, tips: [] };
  }
}

async function project() {
  const ops = (await all('ops')).filter((o) => o.record_id === RECORD_ID);
  const groups = {};
  for (const o of ops) (groups[o.field] ||= []).push(o);
  const values = {}, conflicts = [], tips = {};
  for (const [field, fops] of Object.entries(groups)) {
    const r = mergeField(field, fops);
    if (r.value === undefined) continue;   // a field this build does not know
    values[field] = r.value;
    tips[field] = r.tips;
    if (r.conflict) conflicts.push(r.conflict);
  }
  return { values, conflicts, tips, ops };
}

// ---------------------------------------------------------------------------
// Capture
// ---------------------------------------------------------------------------

const DEPS_POLICIES = new Set(['lww', 'max_wins', 'best_accuracy', 'manual_review']);

async function edit(field, value, kindOverride, removes) {
  const spec = bySpec()[field];
  const kind = kindOverride
    || ({ append: 'append', g_set: 'add', or_set: 'add' }[spec.policy] || 'set');
  // deps only on supersede-style fields. On an accumulating field nothing is ever
  // superseded, so citing deps would make the 200th note carry 199 dependency ids —
  // quadratic growth in the payload, on the worst possible connection.
  let deps = [];
  if (DEPS_POLICIES.has(spec.policy)) {
    const p = await project();
    deps = p.tips[field] || [];
  }
  const op = {
    record_id: RECORD_ID,
    field,
    kind,
    value,
    hlc: tick(),
    device_id: clock.deviceId,
    schema_version: SCHEMA.version,
    deps,
    removes: removes || [],
  };
  op.id = await opId(op);
  await putOp(op, true);
  await render();
  return op;
}

async function removeTag(field, value) {
  const p = await project();
  const removedAlready = new Set();
  for (const o of p.ops) {
    if (o.field === field && o.kind === 'remove') for (const r of o.removes || []) removedAlready.add(r);
  }
  const observed = p.ops
    .filter((o) => o.field === field && o.kind === 'add' && o.value === value && !removedAlready.has(o.id))
    .map((o) => o.id)
    .sort();
  if (!observed.length) return null;
  return edit(field, value, 'remove', observed);
}

// ---------------------------------------------------------------------------
// Sync
// ---------------------------------------------------------------------------

let linkUp = true;   // the operator-controlled switch, for the demo
const logEl = () => document.getElementById('log');

function log(msg, cls) {
  const el = logEl();
  const line = document.createElement('div');
  if (cls) line.className = cls;
  line.textContent = `${new Date().toISOString().slice(11, 19)}  ${msg}`;
  el.prepend(line);
  while (el.children.length > 40) el.lastChild.remove();
}

async function sync() {
  if (!linkUp) { log('sync skipped — link is down', 'err'); return; }
  const outbox = await outboxOps();
  const cursor = await getMeta('cursor', 0);
  const body = {
    device_id: clock.deviceId,
    cursor,
    ops: outbox.map(({ outbox: _o, ...op }) => op),
  };
  let res;
  try {
    res = await fetch('/sync', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify(body),
    });
  } catch (e) {
    // The outbox is untouched. The next sync re-sends the same content hashes, which
    // the server collapses — so a dropped link costs a round trip, never an edit.
    log(`sync failed (${e.message}) — ${outbox.length} edit(s) still queued`, 'err');
    return;
  }
  if (!res.ok) { log(`sync rejected: HTTP ${res.status} — nothing cleared`, 'err'); return; }
  const b = await res.json();

  await ackIds([
    ...b.accepted,
    ...b.duplicates,
    ...(b.deferred || []).map((d) => d.op),
  ]);
  // Fold BEFORE advancing the cursor. The reverse order means a crash in between
  // skips those ops forever: the device never asks for them again.
  for (const op of b.ops) { await putOp(op, false); observe(op.hlc); }
  await setMeta('cursor', b.cursor);

  const parts = [`pushed ${outbox.length}`, `accepted ${b.accepted.length}`];
  if (b.duplicates.length) parts.push(`dup ${b.duplicates.length}`);
  if ((b.deferred || []).length) parts.push(`deferred ${b.deferred.length}`);
  if ((b.malformed || []).length) parts.push(`malformed ${b.malformed.length}`);
  parts.push(`received ${b.ops.length}`);
  log(parts.join(', '), 'ok');
  await render();
}

async function resolve(field, opId_) {
  const res = await fetch('/resolve', {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify({
      record_id: RECORD_ID, field, op_id: opId_, resolver: clock.deviceId,
    }),
  });
  log(res.ok ? `resolved ${field}` : `resolve failed: ${res.status}`, res.ok ? 'ok' : 'err');
  await sync();
}

// ---------------------------------------------------------------------------
// UI
// ---------------------------------------------------------------------------

function fieldControl(f, values) {
  const wrap = document.createElement('label');
  const head = document.createElement('div');
  head.className = 'lbl';
  const name = document.createElement('span');
  name.textContent = f.name;
  const pol = document.createElement('em');
  pol.className = 'policy';
  pol.textContent = f.policy;
  pol.title = f.rationale;     // the reason is one hover away, in the field
  head.append(name, pol);
  wrap.append(head);

  const cur = values[f.name];

  if (f.policy === 'append') {
    const ta = document.createElement('textarea');
    ta.placeholder = 'add an observation…';
    ta.dataset.field = f.name;   // lets render() preserve an uncommitted draft
    const btn = document.createElement('button');
    btn.className = 'ghost';
    btn.textContent = 'add note';
    btn.onclick = async () => {
      if (!ta.value.trim()) return;
      await edit(f.name, ta.value.trim());
      ta.value = '';
    };
    wrap.append(ta, btn);
    if (Array.isArray(cur) && cur.length) {
      const ul = document.createElement('ul');
      for (const e of cur) {
        const li = document.createElement('li');
        li.textContent = e.text + ' ';
        const who = document.createElement('span');
        who.className = 'who';
        who.textContent = `— ${e.device_id}`;
        li.append(who);
        ul.append(li);
      }
      wrap.append(ul);
    }
    return wrap;
  }

  if (f.policy === 'or_set' || f.policy === 'g_set') {
    const pool = f.name === 'photo_ids'
      ? ['IMG_0912', 'IMG_0913', 'IMG_0914']
      : ['spalling', 'corrosion', 'scour', 'cracking', 'delamination'];
    const box = document.createElement('div');
    box.className = 'tags';
    const on = new Set(Array.isArray(cur) ? cur : []);
    for (const t of pool) {
      const b = document.createElement('button');
      b.className = 'tag' + (on.has(t) ? ' on' : '');
      b.textContent = t;
      b.onclick = async () => {
        if (on.has(t)) {
          // g_set has no removal by design: a photo that was taken was taken, so no
          // concurrent edit can orphan an uploaded attachment.
          if (f.policy === 'g_set') { log(`${f.name} is grow-only — cannot un-add`, 'err'); return; }
          await removeTag(f.name, t);
        } else {
          await edit(f.name, t);
        }
      };
      box.append(b);
    }
    wrap.append(box);
    return wrap;
  }

  if (f.kind === 'enum') {
    const sel = document.createElement('select');
    sel.dataset.field = f.name;
    for (const o of ['', ...f.enum]) {
      const opt = document.createElement('option');
      opt.value = o; opt.textContent = o || '—';
      sel.append(opt);
    }
    if (cur) sel.value = cur;
    sel.onchange = () => sel.value && edit(f.name, sel.value);
    wrap.append(sel);
    return wrap;
  }

  if (f.name === 'gps') {
    const btn = document.createElement('button');
    btn.className = 'ghost';
    btn.textContent = cur
      ? `re-fix (current ±${cur.accuracy_m == null ? '?' : cur.accuracy_m} m)`
      : 'take a GPS fix';
    btn.onclick = async () => {
      // A synthetic fix with a random radius, so the best-accuracy policy is visible
      // without needing a real GPS in a browser tab.
      const accuracy = Math.round((3 + Math.random() * 70) * 10) / 10;
      await edit(f.name, {
        lat: Math.round((37.81 + Math.random() * 0.002) * 1e6) / 1e6,
        lon: Math.round((-122.478 + Math.random() * 0.002) * 1e6) / 1e6,
        accuracy_m: accuracy,
      });
      log(`GPS fix ±${accuracy} m`);
    };
    wrap.append(btn);
    return wrap;
  }

  const inp = document.createElement('input');
  inp.dataset.field = f.name;
  inp.type = f.kind === 'int' || f.kind === 'float' ? 'number' : 'text';
  if (f.lo != null) inp.min = f.lo;
  if (f.hi != null) inp.max = f.hi;
  if (f.kind === 'float') inp.step = '0.1';
  if (cur != null) inp.value = cur;
  inp.onchange = () => {
    if (inp.value === '') return;
    const v = f.kind === 'int' ? parseInt(inp.value, 10)
      : f.kind === 'float' ? parseFloat(inp.value) : inp.value;
    if (f.kind === 'int' && (f.lo != null && (v < f.lo || v > f.hi))) {
      log(`${f.name} must be ${f.lo}–${f.hi}`, 'err');
      inp.value = cur ?? '';
      return;
    }
    edit(f.name, v);
  };
  wrap.append(inp);
  return wrap;
}

async function render() {
  const p = await project();
  const form = document.getElementById('form');

  // Preserve whatever the inspector has typed but not yet committed, and restore it after
  // the rebuild. `replaceChildren` destroys the live inputs, so a background sync landing
  // mid-sentence would otherwise wipe a half-written note — the user is typing, another
  // device's ops arrive, `render()` fires, and the text is gone. That is data loss in the
  // field, from a UI decision rather than from the sync protocol, and it is exactly the
  // class of failure this project exists to prevent.
  //
  // It also broke a test in a way worth recording: the rebuild detaches the element
  // Playwright is about to click, so an edit silently did not register. A real inspector
  // would have experienced that as "the app ate my note".
  const drafts = new Map();
  for (const el of form.querySelectorAll('textarea, input[type=text], input[type=number]')) {
    if (el.value !== '' && el.dataset.field) drafts.set(el.dataset.field, el.value);
  }
  const focusedField = document.activeElement?.dataset?.field ?? null;
  const caret = document.activeElement?.selectionStart ?? null;

  form.replaceChildren(...SCHEMA.fields.map((f) => fieldControl(f, p.values)));

  for (const [field, value] of drafts) {
    const el = form.querySelector(`[data-field="${field}"]`);
    if (el && el.value === '') el.value = value;
  }
  if (focusedField) {
    const el = form.querySelector(`[data-field="${focusedField}"]`);
    if (el) {
      el.focus();
      if (caret != null && el.setSelectionRange) {
        try { el.setSelectionRange(caret, caret); } catch { /* not a text input */ }
      }
    }
  }

  const pending = (await outboxOps()).length;
  setPill('p-pending', 'unsynced', pending, pending ? 'warn' : '');
  setPill('p-conf', 'conflicts', p.conflicts.length, p.conflicts.length ? 'bad' : '');
  setPill('p-dev', 'device', clock.deviceId, '');
  const net = document.getElementById('p-net');
  net.className = 'pill' + (linkUp ? '' : ' off');
  net.innerHTML = `link <b>${linkUp ? 'up' : 'down'}</b>`;

  const panel = document.getElementById('conflicts-panel');
  const box = document.getElementById('conflicts');
  panel.hidden = p.conflicts.length === 0;
  box.replaceChildren();
  for (const c of p.conflicts) {
    const d = document.createElement('div');
    d.className = 'conflict';
    const h = document.createElement('h3');
    h.textContent = c.field;
    const why = document.createElement('p');
    why.textContent = c.reason + ' — a person decides, not a clock.';
    d.append(h, why);
    for (const cand of c.candidates) {
      const row = document.createElement('div');
      row.className = 'cand';
      const b = document.createElement('button');
      b.textContent = 'keep';
      b.onclick = () => resolve(c.field, cand.op_id);
      const t = document.createElement('span');
      t.textContent = `${JSON.stringify(cand.value)} — ${cand.device_id}`;
      row.append(b, t);
      d.append(row);
    }
    box.append(d);
  }

  document.getElementById('state').textContent = JSON.stringify(p.values, null, 2);
}

function setPill(id, label, value, cls) {
  const el = document.getElementById(id);
  el.className = 'pill' + (cls ? ' ' + cls : '');
  el.innerHTML = `${label} <b>${value}</b>`;
}

// ---------------------------------------------------------------------------
// Boot
// ---------------------------------------------------------------------------

async function boot() {
  db = await openDB();
  let deviceId = await getMeta('device_id', null);
  if (!deviceId) {
    deviceId = 'pwa-' + Math.random().toString(36).slice(2, 8);
    await setMeta('device_id', deviceId);
  }
  clock.deviceId = deviceId;
  // Restore the clock from the local log so a reload cannot re-issue a timestamp this
  // device already used — which would make its own later edits sort before earlier ones.
  const ops = await all('ops');
  for (const o of ops) if (o.device_id === deviceId) observe(o.hlc);

  document.getElementById('rec').textContent = RECORD_ID;

  try {
    SCHEMA = await (await fetch('/schema')).json();
    document.getElementById('schema-v').textContent = `schema v${SCHEMA.version}`;
  } catch {
    // Truly no schema: offline on the very first load, before the service worker ever
    // precached it. There is nothing to render a form from, so say that plainly rather
    // than presenting an empty page that looks like a broken app. The local oplog is
    // still intact and shown, and the next successful load fills the form back in.
    log('no schema cached yet — open this once with a connection to enable capture', 'err');
    const banner = document.getElementById('form');
    banner.textContent =
      'The form definition has not been cached on this device yet. Connect once and '
      + 'reload; after that this app works fully offline. Nothing already captured is '
      + 'lost — it is listed below and will sync when the link returns.';
    banner.style.color = 'var(--warn)';
  }

  document.getElementById('toggle-net').onclick = (e) => {
    linkUp = !linkUp;
    e.target.textContent = linkUp ? 'go offline' : 'go online';
    log(linkUp ? 'link up' : 'link down — edits will queue');
    render();
    if (linkUp) sync();
  };
  document.getElementById('sync-now').onclick = () => sync();

  await render();
  if (linkUp) await sync();
  // Opportunistic: the browser tells us when connectivity returns.
  window.addEventListener('online', () => { if (linkUp) sync(); });

  if ('serviceWorker' in navigator) {
    navigator.serviceWorker.register('/sw.js').catch(() => {});
  }
}

boot();
