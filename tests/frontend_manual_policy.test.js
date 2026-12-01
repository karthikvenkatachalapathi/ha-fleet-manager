const test = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const html = fs.readFileSync(require('node:path').join(__dirname, '..', 'fleet_manager', 'static', 'index.html'), 'utf8');

function fn(name) {
  const i = html.indexOf(`async function ${name}(`);
  assert.ok(i >= 0, `${name} not found`);
  return html.slice(i, html.indexOf('\nasync function ', i + 10) > 0 ? Math.min(...['\nasync function ', '\nfunction '].map(m => { const k = html.indexOf(m, i + 10); return k < 0 ? Infinity : k; })) : i + 3000);
}

test('single install asks a second confirmation for hard-manual updates and sends confirm', () => {
  const src = fn('installUpdate');
  assert.match(src, /u\.hard_manual&&!await confirmDialog/);
  assert.match(src, /body:\{confirm:!!u\.hard_manual\}/);
});

test('bulk update asks a second confirmation and sends confirm_hard_manual', () => {
  const src = fn('bulkActionAsync');
  assert.match(src, /hardManual=action==='update'&&ids\.some/);
  assert.match(src, /confirm_hard_manual:hardManual/);
});

test('ordinary updates keep the single confirmation (second dialog is conditional)', () => {
  assert.match(fn('installUpdate'), /if\(u\.hard_manual&&!await confirmDialog/);
});
