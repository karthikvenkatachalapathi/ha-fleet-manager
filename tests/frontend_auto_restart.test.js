const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const html = fs.readFileSync(path.join(__dirname, '..', 'fleet_manager', 'static', 'index.html'), 'utf8');

test('the edit-home form has an automatic host-reboot switch that is sent with the save', () => {
  assert.match(html, /id="aahr" type="checkbox"/);
  assert.match(html, /i\.auto_host_reboot\?'checked'/);
  assert.match(html, /body\.auto_host_reboot=aahr\.checked/);
});

test('the switch explains that Core restarts are already automatic and that a host reboot takes the home offline', () => {
  assert.match(html, /Restarts of Home Assistant Core are always automatic/);
  assert.match(html, /takes the whole home offline/);
});

test('the batch banner says what is happening and when the user is needed', () => {
  for (const text of ['Restarting to continue your updates', 'Batch needs you: a host reboot is required', 'Batch needs you: a restart did not finish', 'Turn on automatic reboot for this home (Edit instance), or reboot it yourself.', 'Fleet Manager will not restart it again by itself.']) {
    assert.ok(html.includes(text), text);
  }
  for (const reason of ['restarting_to_continue', 'waiting_for_host_reboot_approval', 'restart_did_not_clear_hold', 'restart_outcome_unknown']) {
    assert.ok(html.includes(reason), reason);
  }
});

test('the instance page shows the latest backup Home Assistant itself reports, including add-on backups', () => {
  assert.match(html, /function lastHaBackupText\(i\)/);
  assert.match(html, /Latest backup in Home Assistant: /);
  assert.match(html, /Includes backups made by add-ons/);
  assert.match(html, /i\.last_ha_backup_at\?' '\+esc\(lastHaBackupText\(i\)\)/);
});
