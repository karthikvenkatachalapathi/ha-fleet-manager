const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const html = fs.readFileSync(path.join(__dirname, '..', 'fleet_manager/static/index.html'), 'utf8');
const line = (re) => { const m = html.match(re); assert.ok(m, 'not found: ' + re); return m[0]; };
const esc = (v) => String(v ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
const HOLD = ['outcome_unknown', 'action_required', 'manual_intervention_required'];
const op = (id, status, extra = {}) => ({ id, kind: 'update_install', status, state: 'Installed — restart required', instance_id: 3, started_at: 't', ...extra });
const instances = [{ id: 3, name: 'Fisk' }];

function ui(user, ops, tab) {
  const src = ['const ACTIVITY_TABS=', 'function openHolds\\(\\)', 'function holdCard\\(o\\)', 'function bulkClearBar\\(\\)', 'function activityHelp\\(\\)', 'function activityBody\\(t\\)',
    'function activityTabsBar\\(\\)', 'function historyPage\\(\\)', 'function canClearHold\\(\\)'].map((p) => line(new RegExp(p + '.*\\n'))).join('\n');
  const data = { user, operations: ops, instances, audit: [], notifications: [], backups: [] };
  const content = { innerHTML: '' };
  const factory = new Function('data', 'esc', 'plainAction', 'shortDetails', 'HOLD_STATUSES', 'FleetRefresh', 'activityFeed', 'operationTable', 'notificationTable',
    'auditTable', 'backupTable', 'content', 'activityTab', src + '; return {historyPage, activityBody, openHolds, ACTIVITY_TABS, activityTabsBar};');
  const api = factory(data, esc, (a) => esc(String(a).replaceAll('_', ' ')), () => '', HOLD,
    { operationRecoveryHtml: (rows) => rows.map((r) => `<div class="operationRecovery">${r.id}</div>`).join('') },
    () => '<div class="activityFeed">FEED</div>', () => '<table>OPS</table>', () => '<table>NOTES</table>', () => '<table>AUDIT</table>', () => '<table>BACKUPS</table>',
    content, tab);
  return { api, content };
}

test('tabs are exactly the agreed set, Needs attention first', () => {
  const { api } = ui({ role: 'admin', is_admin: true }, [], 'Needs attention');
  assert.deepEqual(api.ACTIVITY_TABS, ['Needs attention', 'Bulk updates', 'Activity', 'Operations', 'Backups', 'Notifications', 'Audit log']);
});

test('Needs attention shows a card per hold with a Clear hold button for admins, in plain words', () => {
  const { api, content } = ui({ role: 'admin', is_admin: true }, [op(7, 'action_required'), op(8, 'succeeded')], 'Needs attention');
  api.historyPage();
  assert.match(content.innerHTML, /class="holdCard[ "]/);
  assert.match(content.innerHTML, /clearHold\(7\)/);
  assert.doesNotMatch(content.innerHTML, /clearHold\(8\)/);
  assert.match(content.innerHTML, /Fisk/);
  assert.match(content.innerHTML, /check whether this action actually happened/i);
  assert.match(content.innerHTML, /When does an administrator need to act/i);
});

test('non-admins see the card but no button, and are told to ask an administrator', () => {
  for (const user of [{ role: 'maintainer' }, { role: 'read_only' }, null]) {
    const { api, content } = ui(user, [op(7, 'outcome_unknown')], 'Needs attention');
    api.historyPage();
    assert.match(content.innerHTML, /class="holdCard[ "]/);
    assert.doesNotMatch(content.innerHTML, /clearHold\(7\)/);
    assert.match(content.innerHTML, /Ask an administrator/);
  }
});

test('empty state says nothing is on hold', () => {
  const { api, content } = ui({ role: 'admin', is_admin: true }, [op(8, 'succeeded')], 'Needs attention');
  api.historyPage();
  assert.match(content.innerHTML, /Nothing is on hold/);
});

test('each tab renders only its own content (no long scroll)', () => {
  const want = { 'Activity': 'FEED', 'Operations': 'OPS', 'Backups': 'BACKUPS', 'Notifications': 'NOTES', 'Audit log': 'AUDIT' };
  for (const [tab, marker] of Object.entries(want)) {
    const { api, content } = ui({ role: 'admin', is_admin: true }, [op(7, 'action_required')], tab);
    api.historyPage();
    assert.match(content.innerHTML, new RegExp(marker), tab);
    for (const other of Object.values(want).filter((m) => m !== marker)) assert.doesNotMatch(content.innerHTML, new RegExp(other), tab + ' leaked ' + other);
    assert.doesNotMatch(content.innerHTML, /class="holdCard[ "]/, tab);
  }
});

test('tab bar badges the open hold count and marks the active tab', () => {
  const { api } = ui({ role: 'admin', is_admin: true }, [op(7, 'action_required'), op(9, 'manual_intervention_required')], 'Operations');
  const bar = api.activityTabsBar();
  assert.match(bar, /Needs attention <b class="navBadge">2<\/b>/);
  assert.match(bar, /settingsTab active"[^>]*>Operations/);
});

test('the sidebar says Activity but the internal page id and old deep link stay', () => {
  assert.match(html, /const basePages=\['Updates','Repairs','Recent activity','Settings'\];/);
  assert.match(html, /function pageLabel\(p\)\{return p==='Recent activity'\?'Activity':p\}/);
  assert.match(html, /navLabel">\$\{pageLabel\(p\)\}/);
  assert.match(html, /function pageTitle\(p\)\{return p==='Updates'\?'Fleet health':pageLabel\(p\)\}/);
});

test('opening the page with holds lands on Needs attention', () => {
  assert.match(html, /p==='Recent activity'&&openHolds\(\)\.length\)activityTab='Needs attention'/);
});
