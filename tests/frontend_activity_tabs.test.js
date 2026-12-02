const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const F = require('../fleet_manager/static/fleet-refresh.js');
const html = fs.readFileSync(path.join(__dirname, '..', 'fleet_manager/static/index.html'), 'utf8');
const line = (re) => { const m = html.match(re); assert.ok(m, 'not found: ' + re); return m[0]; };
const esc = (v) => String(v ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
const HOLD = ['outcome_unknown', 'action_required', 'manual_intervention_required'];
const NOW = Date.now();
const iso = (hoursAgo) => new Date(NOW - hoursAgo * 3600e3).toISOString();
const op = (id, status, extra = {}) => ({ id, kind: 'update_install', status, state: 'Installed — restart required', instance_id: 3, started_at: iso(1), ...extra });
const instances = [{ id: 3, name: 'Fisk', friendly_name: 'Fisk' }];
const att = (kind, extra = {}) => ({ id: kind + ':3', kind, severity: 'high', title: kind + ' title', detail: kind + ' detail', page: 'Settings', count: 1, instance_id: 3, ...extra });

function ui(user, ops, tab, extra = {}) {
  const names = ['const ACTIVITY_TABS=', 'const ATTN_TABS=', 'function setAttnTab\\(', 'function attnTabsBar\\(', 'function needsYouItems\\(\\)', 'function needsYouCount\\(\\)', 'function needSection\\(', 'function failedCard\\(', 'function homeIssueCard\\(', 'function reviewCard\\(', 'function needsYou\\(\\)',
    'function openHolds\\(\\)', 'function holdCard\\(o\\)', 'function bulkClearBar\\(\\)', 'function activityBody\\(t\\)', 'function activityTabsBar\\(\\)', 'function historyPage\\(\\)', 'function canClearHold\\(\\)'];
  const src = names.map((p) => line(new RegExp(p + '.*\\n'))).join('\n');
  const data = { user, operations: ops, instances, audit: [], notifications: [], backups: [], attention: extra.attention || [], repairs: extra.repairs || [] };
  const content = { innerHTML: '' };
  const state = { refreshed: 0 };
  const factory = new Function('data', 'esc', 'plainAction', 'shortDetails', 'HOLD_STATUSES', 'FleetRefresh', 'activityFeed', 'operationTable', 'notificationTable', 'auditTable', 'backupTable', 'bulkHistoryHtml',
    'content', 'activityTab', 'localStorage', 'repairsLoaded', 'repairsError', 'repairsLoading', 'refreshRepairs', 'renderRepairRows', 'fmtTime', '$',
    src + '; return {setAttnTab, needsYou, needsYouCount, needsYouItems, historyPage, activityBody, openHolds, ACTIVITY_TABS, ACTIVITY_HELP, activityTabsBar};');
  const api = factory(data, esc, (a) => esc(String(a).replaceAll('_', ' ')), () => '', HOLD, F,
    () => '<div class="activityFeed">FEED</div>', () => '<table>OPS</table>', () => '<table>NOTES</table>', () => '<table>AUDIT</table>', () => '<table>BACKUPS</table>', () => '<div>BULK</div>',
    content, tab, { getItem: () => '', setItem: () => {} }, extra.repairsLoaded !== false, extra.repairsError || null, false, () => { state.refreshed += 1; }, () => {}, (t) => String(t), () => null);
  return { api, content, state };
}
const admin = { role: 'admin', is_admin: true };

test('History tabs are exactly the agreed set and Needs Attention is not one of them', () => {
  const { api } = ui(admin, [], 'Bulk updates');
  assert.deepEqual(api.ACTIVITY_TABS, ['Bulk updates', 'Activity', 'Work log', 'Notifications', 'Audit log']);
  for (const t of api.ACTIVITY_TABS) assert.ok(api.ACTIVITY_HELP[t] && api.ACTIVITY_HELP[t].length > 20, 'every tab explains itself: ' + t);
});

test('Needs Attention shows a card per hold with a record-what-you-found button for admins, in plain words', () => {
  const { api, content } = ui(admin, [op(7, 'action_required'), op(8, 'succeeded')], 'Bulk updates');
  api.needsYou();
  assert.match(content.innerHTML, /Waiting on you/);
  assert.match(content.innerHTML, /class="holdCard[ "]/);
  assert.match(content.innerHTML, /clearHold\(7\)/);
  assert.doesNotMatch(content.innerHTML, /clearHold\(8\)/);
  assert.match(content.innerHTML, /Fisk/);
  assert.match(content.innerHTML, /check whether this action actually happened/i);
  assert.match(content.innerHTML, /I checked: record what I found/);
  assert.match(content.innerHTML, /never changes Home Assistant/i);
  assert.match(content.innerHTML, /1 thing needs attention/);
});

test('non-admins see the card but no button, and are told to ask an administrator', () => {
  for (const user of [{ role: 'maintainer' }, { role: 'read_only' }, null]) {
    const { api, content } = ui(user, [op(7, 'outcome_unknown')], 'Bulk updates');
    api.needsYou();
    assert.match(content.innerHTML, /class="holdCard[ "]/);
    assert.doesNotMatch(content.innerHTML, /clearHold\(7\)/);
    assert.match(content.innerHTML, /Ask an administrator/);
  }
});

test('when nothing needs a person the page says so plainly', () => {
  const { api, content } = ui(admin, [op(8, 'succeeded')], 'Bulk updates');
  api.needsYou();
  assert.match(content.innerHTML, /Nothing needs attention right now/);
  assert.match(content.innerHTML, /All clear/);
  assert.doesNotMatch(content.innerHTML, /class="holdCard/);
  assert.equal(api.needsYouCount(), 0);
});

test('Needs Attention is five horizontal tabs in priority order, counts on each, one section shown at a time', () => {
  const ops = [op(7, 'outcome_unknown'), op(9, 'failed', { kind: 'backup_create', error_message: 'disk full' })];
  const { api, content } = ui(admin, ops, 'Bulk updates', { attention: [att('offline', { title: 'Fisk is unreachable' }), att('updates_review', { title: '2 updates need your decision on Fisk' }), att('updates_available', { title: 'ignored' })], repairs: [{ instance_id: 3, instance: 'Fisk', title: 'Hue problem', details: 'x', severity: 'warning', domain: 'hue' }] });
  api.needsYou();
  let h = content.innerHTML;
  const tabs = ['Waiting on you', 'Failed', 'Homes', 'Update reviews', 'Home Assistant'].map((l) => h.indexOf('>' + l));
  assert.ok(tabs.every((i) => i >= 0), 'all five tabs present: ' + tabs);
  assert.deepEqual([...tabs].sort((a, b) => a - b), tabs, 'tabs are in priority order');
  assert.match(h, /class="settingsTab active" data-tab="holds"/, 'opens on the first tab that has something');
  assert.doesNotMatch(h, /disk full/, 'only the open tab\'s cards are drawn');
  api.setAttnTab('failed'); h = content.innerHTML;
  assert.match(h, /disk full/); assert.match(h, /route\('Backups'\)/, 'a failed backup points to the Backups page'); assert.doesNotMatch(h, /retryOperation\(9\)/);
  api.setAttnTab('homes'); assert.match(content.innerHTML, /Why:/); assert.doesNotMatch(content.innerHTML, /ignored/);
  assert.equal(api.needsYouCount(), 5);
});

test('failed items drop off when already handled: older than 3 days, resolved by a person, or since succeeded', () => {
  const ops = [
    op(1, 'failed', { started_at: iso(100), state: 'Failed' }),
    op(2, 'failed', { state: 'Resolved by operator (verified_failed)' }),
    op(3, 'failed', { kind: 'backup_create', started_at: iso(5), state: 'Failed' }), op(4, 'succeeded', { kind: 'backup_create', started_at: iso(2) }),
    op(5, 'failed', { kind: 'update_install', instance_id: 3, started_at: iso(3), state: 'Failed' })];
  const { api } = ui(admin, ops, 'Bulk updates');
  assert.deepEqual(api.needsYouItems().failed.map((o) => o.id), [5]);
});

test('a Home Assistant problems load failure is said out loud and never shown as all clear', () => {
  const { api, content } = ui(admin, [], 'Bulk updates', { repairsLoaded: false, repairsError: 'HTTP 500' });
  api.needsYou();
  assert.match(content.innerHTML, /could not be loaded/); assert.match(content.innerHTML, /HTTP 500/);
  assert.doesNotMatch(content.innerHTML, /Nothing needs attention right now/);
});

test('each History tab renders only its own content and never the hold cards', () => {
  const want = { 'Bulk updates': 'BULK', 'Activity': 'FEED', 'Work log': 'OPS', 'Notifications': 'NOTES', 'Audit log': 'AUDIT' };
  for (const [tab, marker] of Object.entries(want)) {
    const { api, content } = ui(admin, [op(7, 'action_required')], tab);
    api.historyPage();
    assert.match(content.innerHTML, new RegExp(marker), tab);
    for (const other of Object.values(want).filter((m) => m !== marker)) assert.doesNotMatch(content.innerHTML, new RegExp(other), tab + ' leaked ' + other);
    assert.doesNotMatch(content.innerHTML, /class="holdCard[ "]/, tab);
    assert.match(content.innerHTML, new RegExp(esc(api.ACTIVITY_HELP[tab]).slice(0, 25)), tab + ' shows its one-line explanation');
  }
});

test('the tab bar marks the active tab', () => {
  const { api } = ui(admin, [op(7, 'action_required')], 'Work log');
  assert.match(api.activityTabsBar(), /settingsTab active"[^>]*>Work log/);
});

test('the menu says Needs Attention and History while the old page ids and deep links keep working', () => {
  assert.match(html, /const basePages=\['Updates','Repairs','Backups','Recent activity','Settings'\];/);
  assert.match(html, /function pageLabel\(p\)\{return p==='Recent activity'\?'History':p==='Repairs'\?'Needs Attention':p\}/);
  assert.match(html, /navLabel">\$\{pageLabel\(p\)\}/);
  assert.match(html, /function pageTitle\(p\)\{return p==='Updates'\?'Fleet health':pageLabel\(p\)\}/);
  assert.match(html, /p==='Repairs'\?needsYouCount\(\)/, 'the menu badge counts everything waiting on a person');
  assert.match(html, /else if\(p==='Repairs'\)\{needsYou\(\)/, 'the Repairs page id now draws the Needs Attention page');
  assert.match(html, /metric\('Needs Attention',needsYouCount\(\),"route\('Repairs'\)"\)/);
});

test('Try again is only offered for updates; a failed install gets it, a failed backup does not', () => {
  const { api, content } = ui(admin, [op(5, 'failed', { kind: 'update_install', instance_id: 3, started_at: iso(3), state: 'Failed' }), op(6, 'failed', { kind: 'backup_create', instance_id: 3, started_at: iso(3), state: 'Failed' })], 'Bulk updates');
  api.needsYou();
  assert.match(content.innerHTML, /retryOperation\(5\)/); assert.doesNotMatch(content.innerHTML, /retryOperation\(6\)/);
});

test('Start fresh is admin-only and talks to the clear-errors endpoint without contacting homes', () => {
  assert.match(html, /\/api\/operations\/clear-errors/);
  const { api, content } = ui(admin, [], 'Bulk updates', { attention: [att('offline', { title: 'x' })] });
  api.needsYou(); assert.match(content.innerHTML, /clearAllErrors\(\)/);
});

test('Backups page: one card per home with last backup, a plain reason when it cannot run, history underneath', () => {
  const FR = { parseTime: (t) => Date.parse(t) };
  const src = html.slice(html.indexOf('function ago(t)'), html.indexOf('async function deleteInstance'));
  const content = { innerHTML: '' };
  const data = { user: { role: 'admin', is_admin: true },
    instances: [{ id: 1, friendly_name: 'Fisk', connectivity_state: 'restarting', last_successful_backup: null }, { id: 2, friendly_name: 'Dallas', connectivity_state: 'online', last_ha_backup_at: iso(5) }, { id: 3, friendly_name: 'Dawes', connectivity_state: 'online', backup_availability: 'not_configured' }],
    operations: [], backups: [{ id: 1, instance_id: 2, status: 'completed', backup_id: 'abc', started_at: iso(5) }, { id: 2, instance_id: 1, status: 'failed', started_at: iso(6), details: { error: { message: 'Home Assistant rejected the request (HTTP 500)' } } }] };
  const f = new Function('data', 'esc', 'content', 'FleetRefresh', 'fmtTime', 'confirmDialog', 'notify', 'api', 'load', 'refreshActivity', 'activePage', 'instanceById', 'localStorage', src + '; return {backupsPage, backupState, setBackupsTab};');
  const api = f(data, esc, content, FR, (t) => String(t), async () => true, () => {}, async () => ({}), async () => {}, async () => {}, 'Backups', (id) => data.instances.find((i) => i.id === id), { getItem: () => '', setItem: () => {} });
  api.backupsPage();
  const h = content.innerHTML;
  assert.match(h, /Fisk[\s\S]*restarting/); assert.match(h, /5 hours ago/); assert.match(h, /Backups not set up/);
  assert.equal((h.match(/Back up now<\/button>/g) || []).length, 3);
  assert.equal((h.match(/<button class="primary" disabled/g) || []).length, 2, 'only the reachable, configured home can be backed up');
  assert.doesNotMatch(h, /critical/); assert.match(h, /Latest attempt did not work/); assert.match(h, /HTTP 500/);
  api.setBackupsTab('History'); const hist = content.innerHTML; assert.match(hist, /HTTP 500/); assert.match(hist, /Backup abc/); assert.doesNotMatch(hist, /undefined|HTTPStatusError/);
});
