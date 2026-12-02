const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const read = (f) => fs.readFileSync(path.join(__dirname, '..', 'fleet_manager/static', f), 'utf8');
const html = read('index.html');
const mobile = read('fleet-mobile.js');

test('Activity tab bar tells the mobile dropdown which setter and label to use', () => {
  assert.match(html, /function activityTabsBar\(\)\{[^\n]*class=\\?"settingsTabs\\?" data-tab-setter=\\?"setActivityTab\\?" data-tab-label=\\?"Activity section\\?"/);
});

test('mobile dropdown calls the setter named on the bar, defaulting to Settings', () => {
  assert.match(mobile, /const setter=tabs\.dataset\.tabSetter;/);
  assert.match(mobile, /setter\?window\[setter\]\(chooser\.value\):window\.setSettingsTab\(chooser\.value\)/);
  assert.match(mobile, /setAttribute\('aria-label',tabs\.dataset\.tabLabel\|\|'Settings section'\)/);
});

test('setActivityTab is reachable as a global from an inline handler', () => {
  assert.match(html, /\nfunction setActivityTab\(t\)\{/);
});
