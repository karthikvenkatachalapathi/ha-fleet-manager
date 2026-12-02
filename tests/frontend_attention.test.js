const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const html = fs.readFileSync(path.join(__dirname, '..', 'fleet_manager/static/index.html'), 'utf8');
const fn = (name, asyncFn = false) => { const m = html.match(new RegExp(`${asyncFn ? 'async ' : ''}function ${name}\\(.*\\n`)); assert.ok(m, `missing ${name}`); return m[0]; };
const esc = (v) => String(v ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

const item = (o) => ({ id: 'x:1', kind: 'offline', severity: 'high', title: 'Fisk is unreachable', detail: 'Check it.', page: 'Settings', count: 1, instance_id: 1, ...o });

test('the old attention banner is gone: no mount point, no drawing code, no polling into it', () => {
  assert.doesNotMatch(html, /id="attention"/);
  assert.doesNotMatch(html, /function attentionBanner|function drawAttention|attentionOpen/);
  assert.ok(html.match(/setInterval\(\s*loadAttention\s*,\s*(\d+)\s*\)/), 'nav badges still refresh on a timer');
});

test('loadAttention stores items and refreshes the nav badges only', async () => {
  const data = { attention: [] };
  let nav = 0;
  const f = new Function('api', 'data', 'renderNav', 'activePage', fn('loadAttention', true) + '; return loadAttention;')(
    async () => ({ items: [item({})] }), data, () => { nav++; }, 'Updates');
  await f();
  assert.equal(data.attention.length, 1);
  assert.equal(nav, 1);
});

test('loadAttention keeps the last good list when the request fails, and never throws', async () => {
  const data = { attention: [item({})] };
  let drew = 0;
  const f = new Function('api', 'data', 'renderNav', 'activePage', fn('loadAttention', true) + '; return loadAttention;')(
    async () => { throw new Error('offline'); }, data, () => {}, 'Updates');
  await f();
  assert.equal(data.attention.length, 1);
});

test('only the Needs Attention page and Updates carry a nav badge; History and Settings never do', () => {
  const f = new Function('data', 'visibleUpdates', 'updateIsPending', 'needsYouCount', fn('navBadge') + '; return navBadge;');
  const badge = f({ repairs: [], attention: [item({ page: 'Recent activity', severity: 'high', count: 2 })] }, () => [], () => false, () => 4);
  assert.match(badge('Repairs'), />4</);
  assert.equal(badge('Recent activity'), '');
  assert.equal(badge('Settings'), '');
});

test('the service worker cache version moves so phones pick up the new UI', () => {
  const sw = fs.readFileSync(path.join(__dirname, '..', 'fleet_manager/static/sw.js'), 'utf8');
  const v = Number(sw.match(/ha-fleet-manager-v(\d+)/)[1]);
  assert.ok(v >= 31);
});

