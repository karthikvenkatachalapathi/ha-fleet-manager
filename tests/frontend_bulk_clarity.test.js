const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const F = require('../fleet_manager/static/fleet-refresh.js');
const html = fs.readFileSync(path.join(__dirname, '..', 'fleet_manager', 'static', 'index.html'), 'utf8');

const updates = [{ id: 63, component: 'ESPHome Device Builder' }, { id: 109, component: 'Material You Theme' }, { id: 70, component: 'Music Assistant' }];
const homes = [{ id: 2, friendly_name: 'Richmond Home' }];
const view = (item, ops = [], action = 'update') => F.bulkRowView(item, updates, homes, action, ops);

test('an unconfirmed install says plainly what happened, what to check and that the home is held', () => {
  const v = view({ update: 63, instance: 2, operation: 153, status: 'outcome_unknown' });
  assert.equal(v.stage, 'needs_you'); assert.equal(v.label, 'Needs Attention'); assert.equal(v.needsYou, true); assert.equal(v.holdOperation, 153);
  assert.match(v.explain, /could not confirm it worked/); assert.match(v.explain, /ESPHome Device Builder in Home Assistant/); assert.match(v.explain, /Nothing else on this home will start/);
  assert.doesNotMatch(v.explain, /outcome unknown|inspect Home Assistant/i);
});

test('once the person records what they found, the row shows it as checked and stops asking', () => {
  const v = view({ update: 63, instance: 2, operation: 153, status: 'outcome_unknown' }, [{ id: 153, status: 'failed', state: 'Resolved by operator (verified_failed)' }]);
  assert.equal(v.stage, 'resolved'); assert.equal(v.needsYou, false); assert.match(v.explain, /verified_failed/);
});

test('every stage a batch item can be in has a plain label and a sentence', () => {
  const cases = [['queued', null, 'waiting', 'Waiting its turn'], ['waiting_verification', 'waiting_for_operation:9', 'waiting', 'Waiting its turn'], ['queued', 'waiting_for_restart:5', 'waiting', 'Waiting for restart'],
    ['dispatching', null, 'installing', 'Installing now'], ['running', null, 'installing', 'Installing now'], ['verification_pending', null, 'checking', 'Checking it worked'],
    ['queued', 'restarting_to_continue', 'checking', 'Restarting the home'], ['action_required', null, 'checking', 'Installed, restart pending'],
    ['queued', 'waiting_for_host_reboot_approval', 'needs_you', 'Needs Attention'], ['queued', 'restart_did_not_clear_hold', 'needs_you', 'Needs Attention'],
    ['succeeded', null, 'done', 'Done'], ['blocked', 'not_pending', 'blocked', 'Not started'], ['blocked', 'previous_outcome_unverified:153', 'needs_you', 'Held back'], ['failed', 'update_not_found', 'failed', 'Failed']];
  for (const [status, reason, stage, label] of cases) {
    const v = view({ update: 70, instance: 2, status, reason });
    assert.equal(v.stage, stage, `${status}/${reason}`); assert.equal(v.label, label, `${status}/${reason}`); assert.ok(v.explain.length > 20, `${status}/${reason} has an explanation`);
    assert.doesNotMatch(v.explain + v.label, /_/, `${status}/${reason} leaks an internal code`);
  }
  assert.equal(view({ update: 70, instance: 2, status: 'blocked', reason: 'previous_outcome_unverified:153' }).holdOperation, 153);
  assert.equal(view({ update: 70, instance: 2, status: 'succeeded' }, [], 'skip').label, 'Skipped');
});

test('the headline counts what is installing, waiting and needing the person, and says finished when it is', () => {
  const running = { action: 'update', results: [{ update: 109, instance: 2, status: 'succeeded' }, { update: 70, instance: 2, status: 'running' }, { update: 63, instance: 2, status: 'queued' }, { update: 5, instance: 2, status: 'queued' }] };
  const p = F.bulkProgress(running, []);
  assert.equal(p.total, 4); assert.equal(p.finished, 1); assert.equal(p.active, true); assert.equal(p.percent, 25);
  assert.equal(p.headline, '1 of 4 finished · 1 installing now · 2 waiting their turn');
  const mixed = F.bulkProgress({ action: 'update', results: [{ update: 109, status: 'succeeded' }, { update: 63, operation: 153, status: 'outcome_unknown' }] }, []);
  assert.equal(mixed.active, false); assert.equal(mixed.needsYou, 1); assert.equal(mixed.headline, 'Finished: 1 updated · 1 needs you');
  assert.equal(F.bulkProgress({ action: 'update', results: [{ status: 'succeeded' }, { status: 'succeeded' }] }, []).headline, 'Finished: 2 updated');
  assert.equal(F.bulkProgress({ action: 'update', results: [] }, []).headline, 'Waiting for the first update to start…');
  assert.equal(F.bulkProgress(null, []).total, 0);
});

test('a stored batch stays readable after the update leaves the list, using the names saved with it', () => {
  const v = F.bulkRowView({ update: 999, instance: 77, status: 'succeeded', component: 'Old Add-on', home: 'Tierwester' }, [], [], 'update', []);
  assert.equal(v.name, 'Old Add-on'); assert.equal(v.home, 'Tierwester');
  const bare = F.bulkRowView({ update: 999, instance: 77, status: 'succeeded' }, [], [], 'update', []);
  assert.equal(bare.name, 'Update #999');
});

test('the Updates page shows live progress rows, a Bulk updates history tab and a View progress link', () => {
  assert.match(html, /function bulkRowsHtml\(j\)/); assert.match(html, /aria-label="Bulk update progress"/); assert.match(html, /aria-live="polite"/);
  assert.match(html, /I checked: record what I found/); assert.match(html, /function bulkHistoryHtml\(\)/);
  assert.match(html, /if\(t==='Bulk updates'\)return bulkHistoryHtml\(\)/);
  assert.match(html, /bulkActive\?'View progress':'Monitor'/); assert.match(html, /route\(bulkActive\?'Updates':'Recent activity'\)/);
  assert.match(html, /This page updates by itself\. You can leave it; the work continues on the server\./);
});
