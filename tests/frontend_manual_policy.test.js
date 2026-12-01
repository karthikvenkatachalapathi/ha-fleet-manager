const test = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const html = fs.readFileSync(require('node:path').join(__dirname, '..', 'fleet_manager', 'static', 'index.html'), 'utf8');

function fn(name) {
  const i = html.indexOf(`async function ${name}(`);
  assert.ok(i >= 0, `${name} not found`);
  return html.slice(i, html.indexOf('\nasync function ', i + 10) > 0 ? Math.min(...['\nasync function ', '\nfunction '].map(m => { const k = html.indexOf(m, i + 10); return k < 0 ? Infinity : k; })) : i + 3000);
}

test('single install sends confirm for hard-manual updates without a second dialog (admin just does it)', () => {
  const src = fn('installUpdate');
  assert.doesNotMatch(src, /hard-manual update/i);
  assert.match(src, /body:\{confirm:!!u\.hard_manual\}/);
});

test('bulk update sends confirm_hard_manual without a second dialog', () => {
  const src = fn('bulkActionAsync');
  assert.doesNotMatch(src, /Hard-manual updates/);
  assert.match(src, /hardManual=action==='update'&&ids\.some/);
  assert.match(src, /confirm_hard_manual:hardManual/);
});
