const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const html = fs.readFileSync(path.join(__dirname, '..', 'fleet_manager/static/index.html'), 'utf8');
const fn = (name, asyncFn = false) => { const m = html.match(new RegExp(`${asyncFn ? 'async ' : ''}function ${name}\\(.*\\n`)); assert.ok(m, `missing ${name}`); return m[0]; };
const esc = (v) => String(v ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

const item = (o) => ({ id: 'x:1', kind: 'offline', severity: 'high', title: 'Fisk is unreachable', detail: 'Check it.', page: 'Settings', count: 1, instance_id: 1, ...o });

function banner(items, open = false) {
  const f = new Function('esc', 'data', 'attentionOpen', fn('attentionBanner') + '; return attentionBanner;');
  return f(esc, { attention: items }, open)();
}

test('no items: nothing is rendered, so a calm fleet stays calm', () => {
  assert.equal(banner([]).trim(), '');
  assert.equal(banner(null).trim(), '');
});

test('collapsed by default: one summary line with the count, no list', () => {
  const out = banner([item({}), item({ id: 'y:2', severity: 'low', kind: 'backup', title: 'B' })]);
  assert.match(out, /2 things need your attention/i);
  assert.doesNotMatch(out, /Fisk is unreachable/);
  assert.match(out, /toggleAttention\(\)/);
});

test('singular wording for one item', () => {
  assert.match(banner([item({})]), /1 thing needs your attention/i);
});

test('banner colour follows the worst severity', () => {
  assert.match(banner([item({ severity: 'low' }), item({ id: 'z', severity: 'high' })]), /attn-high/);
  assert.match(banner([item({ severity: 'low' }), item({ id: 'z', severity: 'medium' })]), /attn-medium/);
  assert.match(banner([item({ severity: 'low' })]), /attn-low/);
});

test('expanded: each item is a row with title, detail and a button to its page', () => {
  const out = banner([item({}), item({ id: 'u:1', kind: 'updates_review', page: 'Updates', title: '3 updates need your review on Fisk', count: 3 })], true);
  assert.match(out, /Fisk is unreachable/);
  assert.match(out, /3 updates need your review/);
  assert.match(out, /goAttention\('Settings'/);
  assert.match(out, /goAttention\('Updates'/);
});

test('titles from the server are escaped', () => {
  const out = banner([item({ title: '<img src=x onerror=alert(1)>', detail: '"><script>x</script>' })], true);
  assert.doesNotMatch(out, /<img src=x/);
  assert.doesNotMatch(out, /<script>x/);
  assert.match(out, /&lt;img/);
});

test('rows are ordered as given by the server (already most urgent first)', () => {
  const out = banner([item({ id: 'a', title: 'FIRST' }), item({ id: 'b', title: 'SECOND', severity: 'low' })], true);
  assert.ok(out.indexOf('FIRST') < out.indexOf('SECOND'));
});

test('the page has a mount point above the content, and polls without hammering', () => {
  assert.match(html, /<div id="attention"[^>]*><\/div>\s*<section id="content">/);
  const poll = html.match(/setInterval\(\s*loadAttention\s*,\s*(\d+)\s*\)/);
  assert.ok(poll, 'attention must be refreshed on a timer');
  assert.ok(Number(poll[1]) >= 30000, 'poll no faster than every 30s');
});

test('goAttention routes to the page and closes the list', () => {
  const calls = { route: [], draw: 0 };
  const f = new Function('route', 'drawAttention', 'attentionState', fn('goAttention') + '; return goAttention;')(
    (p) => calls.route.push(p), () => { calls.draw++; }, { open: true });
  f('Updates');
  assert.deepEqual(calls.route, ['Updates']);
  assert.equal(calls.draw, 1);
});

test('loadAttention keeps the last good list when the request fails, and never throws', async () => {
  const data = { attention: [item({})] };
  let drew = 0;
  const f = new Function('api', 'data', 'drawAttention', 'renderNav', fn('loadAttention', true) + '; return loadAttention;')(
    async () => { throw new Error('offline'); }, data, () => { drew++; }, () => {});
  await f();
  assert.equal(data.attention.length, 1);
});

test('loadAttention stores items and refreshes the banner and nav badges', async () => {
  const data = { attention: [] };
  const seen = { draw: 0, nav: 0 };
  const f = new Function('api', 'data', 'drawAttention', 'renderNav', fn('loadAttention', true) + '; return loadAttention;')(
    async () => ({ items: [item({})] }), data, () => { seen.draw++; }, () => { seen.nav++; });
  await f();
  assert.equal(data.attention.length, 1);
  assert.equal(seen.draw, 1);
  assert.equal(seen.nav, 1);
});

test('only the Needs you page and Updates carry a nav badge; History and Settings never do', () => {
  const f = new Function('data', 'visibleUpdates', 'updateIsPending', 'needsYouCount', fn('navBadge') + '; return navBadge;');
  const badge = f({ repairs: [], attention: [item({ page: 'Recent activity', severity: 'high', count: 2 })] }, () => [], () => false, () => 4);
  assert.match(badge('Repairs'), />4</);
  assert.equal(badge('Recent activity'), '');
  assert.equal(badge('Settings'), '');
});

test('the attention banner is hidden on the Needs you page (it would repeat the page) and held-action links go there', () => {
  assert.match(html, /function drawAttention\(\)\{let el=\$\('attention'\);if\(el\)el\.innerHTML=activePage==='Repairs'\?'':attentionBanner\(\)\}/);
  assert.match(html, /route\(p==='Recent activity'\?'Repairs':p\)/);
});

test('the service worker cache version moves so phones pick up the new UI', () => {
  const sw = fs.readFileSync(path.join(__dirname, '..', 'fleet_manager/static/sw.js'), 'utf8');
  const v = Number(sw.match(/ha-fleet-manager-v(\d+)/)[1]);
  assert.ok(v >= 31);
});
