const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const html = fs.readFileSync(path.join(__dirname, '..', 'fleet_manager/static/index.html'), 'utf8');

// Run the real hashchange handler from index.html against a stub browser.
function runHashchange(hash, activePage) {
  const m = html.match(/window\.addEventListener\('hashchange',\(\)=>\{let p=location\.hash[^\n]*?route\(p\)\}\)/);
  assert.ok(m, 'navigation hashchange handler not found');
  const routed = [];
  const fn = new Function('window', 'location', 'activePage', 'route', 'decodeURIComponent', m[0]);
  let handler;
  fn({ addEventListener: (_n, h) => { handler = h; } }, { hash }, activePage, (p) => routed.push(p), decodeURIComponent);
  handler();
  return routed;
}

test('a page name with a space survives the browser URL-encoding the hash', () => {
  // Browsers store location.hash = "Recent activity" as "#Recent%20activity".
  // Before the fix the handler routed "Recent%20activity", which is not a page, so the app fell back to Updates.
  assert.deepEqual(runHashchange('#Recent%20activity', 'Updates'), ['Recent activity']);
});

test('no re-route when the hash already matches the active page (no loop)', () => {
  assert.deepEqual(runHashchange('#Recent%20activity', 'Recent activity'), []);
  assert.deepEqual(runHashchange('#Updates', 'Updates'), []);
});

test('plain hashes still route, and a malformed escape does not throw', () => {
  assert.deepEqual(runHashchange('#Repairs', 'Updates'), ['Repairs']);
  assert.doesNotThrow(() => runHashchange('#%E0%A4%A', 'Updates'));
});
