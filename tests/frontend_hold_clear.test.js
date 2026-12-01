const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const html = fs.readFileSync(path.join(__dirname, '..', 'fleet_manager/static/index.html'), 'utf8');
const line = (re) => { const m = html.match(re); assert.ok(m, 'not found: ' + re); return m[0]; };
const esc = (v) => String(v ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

function table(rows, user) {
  const src = line(/function operationTable\(rows\)\{.*\n/);
  const fn = new Function('esc', 'shortDetails', 'data', 'canClearHold', 'HOLD_STATUSES', src + '; return operationTable;');
  const canClearHold = new Function('data', line(/function canClearHold\(\)\{.*\n/) + '; return canClearHold;')({ user });
  return fn(esc, () => '', { user }, canClearHold, ['outcome_unknown', 'action_required', 'manual_intervention_required'])(rows);
}
const op = (id, status) => ({ id, kind: 'update_install', status, state: 's', started_at: 't' });

test('admin sees Clear hold on every unresolved status and nowhere else', () => {
  const admin = { role: 'admin', is_admin: true };
  for (const s of ['outcome_unknown', 'action_required', 'manual_intervention_required'])
    assert.match(table([op(7, s)], admin), /clearHold\(7\)/, s);
  for (const s of ['succeeded', 'failed', 'completed', 'blocked', 'accepted'])
    assert.doesNotMatch(table([op(7, s)], admin), /clearHold\(7\)/, s);
});

test('non-admin roles never get the button', () => {
  for (const user of [{ role: 'maintainer' }, { role: 'read_only' }, null, {}])
    assert.doesNotMatch(table([op(7, 'outcome_unknown')], user), /clearHold/);
});

test('retry button for outcome_unknown is unchanged', () => {
  assert.match(table([op(7, 'outcome_unknown')], { role: 'admin' }), /retryOperation\(7\)/);
});

function runClear(opts) {
  const src = line(/async function submitClearHold\(id\)\{.*\n/);
  const calls = { api: [], notify: [], loads: 0 };
  const el = { ...opts.fields };
  const fn = new Function('api', 'notify', 'load', 'historyPage', 'drawer', 'holdResolution', 'holdNote', 'holdErr', 'activePage', 'route',
    src + '; return submitClearHold;');
  const f = fn(async (u, o) => { calls.api.push([u, o.body]); if (opts.fail) throw new Error(opts.fail); return { ok: true }; },
    (m, k) => calls.notify.push([m, k]), async () => { calls.loads++; }, () => {}, { classList: { remove() {} } },
    el.resolution, el.note, el.err, 'Recent activity', () => {});
  return { run: () => f(5), calls, err: el.err };
}

test('submit posts resolution+note, refreshes, and needs a note', async () => {
  const ok = runClear({ fields: { resolution: { value: 'verified_failed' }, note: { value: '  checked HA, update not applied ' }, err: { textContent: '' } } });
  await ok.run();
  assert.deepEqual(ok.calls.api, [['/api/operations/5/resolve', { resolution: 'verified_failed', note: 'checked HA, update not applied' }]]);
  assert.equal(typeof ok.calls.api[0][1], 'object', 'api() stringifies objects itself; passing a string would double-encode');
  assert.equal(ok.calls.loads, 1);
  const empty = runClear({ fields: { resolution: { value: 'dismissed' }, note: { value: '   ' }, err: { textContent: '' } } });
  await empty.run();
  assert.equal(empty.calls.api.length, 0);
  assert.match(empty.err.textContent, /note/i);
});

test('a server error is shown in the form and the form stays open', async () => {
  const bad = runClear({ fail: 'Only unresolved operations can be cleared', fields: { resolution: { value: 'dismissed' }, note: { value: 'x' }, err: { textContent: '' } } });
  await bad.run();
  assert.match(bad.err.textContent, /Only unresolved/);
  assert.equal(bad.calls.loads, 0);
});

test('the form explains that nothing is sent to Home Assistant', () => {
  const src = line(/function clearHold\(id\)\{.*\n/);
  assert.match(src, /does not (contact|send)/i);
  assert.match(src, /verified_succeeded/); assert.match(src, /verified_failed/); assert.match(src, /dismissed/);
});
