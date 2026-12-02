const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const html = fs.readFileSync(path.join(__dirname, '..', 'fleet_manager/static/index.html'), 'utf8');
const line = (re) => { const m = html.match(re); assert.ok(m, 'not found: ' + re); return m[0]; };
const esc = (v) => String(v ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

const admin = { id: 1, role: 'admin', is_admin: true };
const users = [
  { id: 1, email: 'me@x.io', username: 'me', display_name: 'Me', role: 'admin', is_active: true },
  { id: 2, email: 'm@x.io', username: '', display_name: '', role: 'maintainer', is_active: true },
  { id: 3, email: '<b>r</b>@x.io', username: '', display_name: '', role: 'read_only', is_active: false },
];

function render(user, list = users) {
  const src = line(/function usersSettings\(\)\{.*\n/);
  return new Function('esc', 'data', src + '; return usersSettings;')(esc, { user, users: list })();
}

test('Users tab exists for admins only', () => {
  const tabs = (user) => new Function('data', 'settingsTab', '$', line(/function settingsTabs\(\)\{.*\n/) + '; return settingsTabs;')({ user }, 'Account', () => null)();
  assert.match(tabs(admin), /setSettingsTab\('Users'\)/);
  for (const u of [{ role: 'maintainer' }, { role: 'read_only' }, null]) assert.doesNotMatch(tabs(u), /'Users'/);
});

test('lists every user with a role dropdown and an active toggle', () => {
  const out = render(admin);
  assert.match(out, /m@x\.io/);
  assert.match(out, /changeUserRole\(2/);
  assert.match(out, /toggleUserActive\(2/);
  for (const r of ['admin', 'maintainer', 'read_only']) assert.match(out, new RegExp(`value="${r}"`));
});

test('your own row is read-only so you cannot lock yourself out', () => {
  const out = render(admin);
  assert.doesNotMatch(out, /changeUserRole\(1/);
  assert.doesNotMatch(out, /toggleUserActive\(1/);
  assert.match(out, /\(you\)/);
});

test('emails are escaped and inactive users are labelled', () => {
  const out = render(admin);
  assert.doesNotMatch(out, /<b>r<\/b>/);
  assert.match(out, /&lt;b&gt;r&lt;\/b&gt;@x\.io/);
  assert.match(out, /Inactive/);
});

test('each role is explained in plain words', () => {
  const out = render(admin);
  assert.match(out, /Read-only/i); assert.match(out, /Maintainer/i); assert.match(out, /Admin/i);
  assert.match(out, /Core, OS, Supervisor/i);
});

function run(fnName, args, opts) {
  const src = line(new RegExp(`async function ${fnName}\\(.*\\n`));
  const calls = { api: [], notify: [], loads: 0, confirms: [] };
  const f = new Function('api', 'notify', 'loadUsers', 'confirmDialog', 'esc', 'data', 'settings', src + `; return ${fnName};`)(
    async (u, o) => { calls.api.push([u, o.body]); if (opts.fail) throw new Error(opts.fail); return {}; },
    (m, k) => calls.notify.push([m, k]), async () => { calls.loads++; }, async (m) => { calls.confirms.push(m); return opts.confirm !== false; },
    esc, { users }, () => {});
  return { go: () => f(...args), calls };
}

test('changing a role asks to confirm, then PATCHes only the role', async () => {
  const t = run('changeUserRole', [2, 'admin'], {});
  await t.go();
  assert.equal(t.calls.confirms.length, 1);
  assert.deepEqual(t.calls.api, [['/api/users/2', { role: 'admin' }]]);
  assert.equal(t.calls.loads, 1);
});

test('uses the app confirmation dialog, never the browser confirm()', () => {
  assert.doesNotMatch(line(/async function changeUserRole\(.*\n/) + line(/async function toggleUserActive\(.*\n/), /[^a-zA-Z]confirm\(/);
});

test('declining the confirmation sends nothing and reloads the list to undo the dropdown', async () => {
  const t = run('changeUserRole', [2, 'admin'], { confirm: false });
  await t.go();
  assert.equal(t.calls.api.length, 0);
  assert.equal(t.calls.loads, 1);
});

test('deactivating warns that sessions end; reactivating needs no warning', async () => {
  const off = run('toggleUserActive', [2, false], {});
  await off.go();
  assert.match(off.calls.confirms[0], /signed out/i);
  assert.deepEqual(off.calls.api, [['/api/users/2', { is_active: false }]]);
  const on = run('toggleUserActive', [3, true], {});
  await on.go();
  assert.equal(on.calls.confirms.length, 0);
  assert.deepEqual(on.calls.api, [['/api/users/3', { is_active: true }]]);
});

test('a server refusal is shown to the user and the list is reloaded', async () => {
  const t = run('changeUserRole', [2, 'admin'], { fail: 'This would leave no active administrator.' });
  await t.go();
  assert.match(t.calls.notify[0][0], /no active administrator/);
  assert.equal(t.calls.notify[0][1], 'err');
  assert.equal(t.calls.loads, 1);
});

test('Users tab has an Add user button and a Reset password action per other user', () => {
  const out = render(admin);
  assert.match(out, /onclick="addUserForm\(\)"[^>]*>Add user/);
  assert.match(out, /resetPasswordForm\(2\)/);
  assert.match(out, /resetPasswordForm\(3\)/);
  assert.doesNotMatch(out, /resetPasswordForm\(1\)/);
});

test('Add user form asks for email, role, and an optional password, and says SSO-only when blank', () => {
  const src = line(/function addUserForm\(\)\{.*\n/);
  const drawer = { classList: { add() {} }, innerHTML: '' };
  new Function('drawer', src + '; addUserForm();')(drawer);
  for (const id of ['newUserEmail', 'newUserName', 'newUserRole', 'newUserPassword']) assert.match(drawer.innerHTML, new RegExp(`id="${id}"`));
  assert.match(drawer.innerHTML, /sign in with SSO only/i);
  assert.match(drawer.innerHTML, /submitAddUser\(\)/);
});

test('submitAddUser posts the form to /api/users and omits an empty password', async () => {
  const src = line(/async function submitAddUser\(\)\{.*\n/);
  const el = (v) => ({ value: v, textContent: '' });
  const calls = [];
  const run = new Function('api', 'notify', 'loadUsers', 'drawer', 'newUserEmail', 'newUserName', 'newUserRole', 'newUserPassword', 'userErr',
    src + '; return submitAddUser;');
  const mk = (pw) => run(async (u, o) => { calls.push([u, o]); return {}; }, () => {}, async () => {}, { classList: { remove() {} } },
    el('A@x.io'), el('Ann'), el('maintainer'), el(pw), el(''));
  await mk('')();
  assert.equal(calls[0][0], '/api/users');
  assert.deepEqual(calls[0][1].body, { email: 'A@x.io', display_name: 'Ann', role: 'maintainer' });
  await mk('a-long-enough-pw')();
  assert.equal(calls[1][1].body.password, 'a-long-enough-pw');
});

test('reset password form posts to the per-user password route', async () => {
  const src = line(/async function submitResetPassword\(id\)\{.*\n/);
  const calls = [];
  const fn = new Function('api', 'notify', 'drawer', 'resetPw', 'userErr', src + '; return submitResetPassword;')(
    async (u, o) => { calls.push([u, o]); return {}; }, () => {}, { classList: { remove() {} } }, { value: 'brand-new-password-1' }, { textContent: '' });
  await fn(7);
  assert.equal(calls[0][0], '/api/users/7/password');
  assert.equal(calls[0][1].body.password, 'brand-new-password-1');
});

test('SSO settings have a trust-email checkbox that is saved with the form', () => {
  const html = require('node:fs').readFileSync(require('node:path').join(__dirname, '..', 'fleet_manager/static/index.html'), 'utf8');
  assert.ok(html.includes('id="oidcTrustEmail" type="checkbox"'));
  assert.match(html, /Trust email from this provider/);
  assert.match(html, /trust_unverified_email:oidcTrustEmail\.checked/);
});

test('instance table: Backup button works when available, says not configured when not, and checks live when unknown', () => {
  const src = line(/function backupCell\(i\)\{.*\n/);
  const f = new Function('esc', src + '; return backupCell;')(esc);
  assert.match(f({ id: 5, backup_availability: 'available' }), /onclick="backupOne\(5\)"/);
  const none = f({ id: 5, backup_availability: 'not_configured' });
  assert.doesNotMatch(none, /backupOne\(5\)/);
  assert.match(none, /disabled/);
  assert.match(none, /Backups are not configured in Home Assistant/);
  assert.match(f({ id: 5, backup_availability: 'unknown' }), /onclick="backupOne\(5\)"/);
  assert.match(f({ id: 5 }), /onclick="backupOne\(5\)"/);
});

test('instance table uses backupCell and detail view states the backup status in words', () => {
  assert.ok(html.includes('${backupCell(i)}'));
  assert.match(html, /Backups are not configured in Home Assistant/);
  assert.match(html, /function backupStatusText\(i\)/);
});
