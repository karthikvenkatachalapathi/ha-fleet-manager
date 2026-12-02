"""Regression: manual install routes must honour the hard-manual policy (Core/OS/Supervisor/Firmware,
excluded stacks): need approve permission AND explicit confirm; ordinary updates are unaffected."""
import pytest
from fastapi.testclient import TestClient

from fleet_manager.db import SessionLocal
from fleet_manager.models import Instance, Operation, Session as AppSession, UpdateRecord, User
from fleet_manager.services.auth import ph


@pytest.fixture
def ctx(monkeypatch):
    import fleet_manager.app as appmod
    appmod.startup_init()
    db = SessionLocal()
    calls = []

    class FakeOp:
        id = 1; status = 'succeeded'; state = 'verified'; details_json = '{}'; recovery_action = None
        error_code = None; error_message = None

    def fake_install(db_, inst, upd, **kw):
        calls.append(upd.id)
        return FakeOp()

    monkeypatch.setattr(appmod, 'install_update', fake_install)
    inst = Instance(friendly_name='mp-home', url='http://mp.invalid')
    db.add(inst); db.flush()
    mk = lambda eid, comp, cat: UpdateRecord(instance_id=inst.id, entity_id=eid, component=comp, category=cat,
                                             installed_version='1', available_version='2', installation_state='available')
    core = mk('update.home_assistant_core_update', 'Core', 'Core')
    sup = mk('update.home_assistant_supervisor_update', 'Supervisor', 'Supervisor')
    addon = mk('update.some_addon_update', 'Some add-on', 'Add-on')
    db.add_all([core, sup, addon])
    admin = User(email='mp-admin@example.local', username='mp-admin', password_hash=ph.hash('x' * 14), role='admin')
    maint = User(email='mp-maint@example.local', username='mp-maint', password_hash=ph.hash('x' * 14), role='maintainer')
    db.add_all([admin, maint]); db.flush()
    sessions = {}
    for name, u in (('admin', admin), ('maint', maint)):
        s = appmod.create_session(db, u)
        sessions[name] = {'cookies': {'hafm_session': s.id}, 'headers': {'x-csrf-token': s.csrf_token}}
    db.commit()
    yield TestClient(appmod.app), sessions, {'core': core.id, 'sup': sup.id, 'addon': addon.id}, calls
    db.query(AppSession).filter(AppSession.user_id.in_([admin.id, maint.id])).delete(synchronize_session=False)
    db.query(User).filter(User.id.in_([admin.id, maint.id])).delete(synchronize_session=False)
    db.query(UpdateRecord).filter_by(instance_id=inst.id).delete(); db.query(Instance).filter_by(id=inst.id).delete()
    db.commit(); db.close()


def _install(c, auth, uid, body=None):
    return c.post(f'/api/updates/{uid}/install', json=body, **auth) if body is not None else c.post(f'/api/updates/{uid}/install', **auth)


@pytest.mark.parametrize('key', ['core', 'sup'])
def test_hard_manual_install_without_confirm_is_refused_and_not_sent(ctx, key):
    c, auth, ids, calls = ctx
    r = _install(c, auth['admin'], ids[key])
    assert r.status_code == 409, r.text
    assert calls == []


@pytest.mark.parametrize('key', ['core', 'sup'])
def test_hard_manual_install_without_approve_permission_is_forbidden_even_with_confirm(ctx, key):
    c, auth, ids, calls = ctx
    r = _install(c, auth['maint'], ids[key], {'confirm': True})
    assert r.status_code == 403, r.text
    assert calls == []


@pytest.mark.parametrize('key', ['core', 'sup'])
def test_hard_manual_install_with_permission_and_confirm_proceeds(ctx, key):
    c, auth, ids, calls = ctx
    r = _install(c, auth['admin'], ids[key], {'confirm': True})
    assert r.status_code == 200, r.text
    assert calls == [ids[key]]


def test_ordinary_update_needs_no_confirm_for_maintainer(ctx):
    c, auth, ids, calls = ctx
    r = _install(c, auth['maint'], ids['addon'])
    assert r.status_code == 200, r.text
    assert calls == [ids['addon']]


def test_bulk_update_including_a_hard_manual_item_needs_confirm_and_permission(ctx, monkeypatch):
    c, auth, ids, calls = ctx
    import fleet_manager.services.bulk as bulk
    queued = []
    monkeypatch.setattr(bulk, 'enqueue', lambda db, **kw: queued.append(kw['update_ids']) or {'status': 'queued'})
    body = {'action': 'update', 'update_ids': [ids['addon'], ids['core']]}
    assert c.post('/api/updates/bulk', json=body, **auth['admin']).status_code == 409
    assert c.post('/api/updates/bulk', json={**body, 'confirm_hard_manual': True}, **auth['maint']).status_code == 403
    assert queued == []
    assert c.post('/api/updates/bulk', json={**body, 'confirm_hard_manual': True}, **auth['admin']).status_code == 202
    assert queued == [[ids['addon'], ids['core']]]


def test_bulk_ordinary_update_and_review_and_skip_are_unaffected(ctx, monkeypatch):
    c, auth, ids, calls = ctx
    import fleet_manager.services.bulk as bulk
    monkeypatch.setattr(bulk, 'enqueue', lambda db, **kw: {'status': 'queued'})
    assert c.post('/api/updates/bulk', json={'action': 'update', 'update_ids': [ids['addon']]}, **auth['maint']).status_code == 202
    assert c.post('/api/updates/bulk', json={'action': 'review', 'update_ids': [ids['core']]}, **auth['maint']).status_code == 202
    assert c.post('/api/updates/bulk', json={'action': 'skip', 'update_ids': [ids['core']]}, **auth['maint']).status_code == 202


def test_update_payload_tells_the_ui_which_updates_are_hard_manual(ctx):
    c, auth, ids, calls = ctx
    rows = {u['id']: u for u in c.get('/api/updates', **auth['admin']).json()}
    assert rows[ids['core']]['hard_manual'] is True
    assert rows[ids['addon']]['hard_manual'] is False


def test_retry_of_a_hard_manual_install_needs_confirm_before_any_ha_contact(ctx, monkeypatch):
    import json
    import fleet_manager.app as appmod
    c, auth, ids, calls = ctx
    touched = []
    monkeypatch.setattr(appmod, 'reconcile_operation', lambda *a, **k: touched.append('reconcile'))
    monkeypatch.setattr(appmod, 'HomeAssistantAdapter', lambda *a, **k: touched.append('adapter'))
    db = SessionLocal()
    upd = db.get(UpdateRecord, ids['core'])
    op = Operation(kind='update_install', instance_id=upd.instance_id, status='failed', state='failed',
                   details_json=json.dumps({'update_id': upd.id}))
    db.add(op); db.commit(); oid = op.id
    try:
        r = c.post(f'/api/operations/{oid}/retry', **auth['admin'])
        assert r.status_code == 409, r.text
        r = c.post(f'/api/operations/{oid}/retry', json={'confirm': True}, **auth['maint'])
        assert r.status_code == 403, r.text
        assert touched == [] and calls == [], touched
    finally:
        db.query(Operation).filter_by(id=oid).delete(); db.commit(); db.close()


# ---- API-token principals must meet the same gate as session users ----

def _bearer(db, role, instance_id):
    import json as _json, secrets as _secrets
    from datetime import timedelta
    from fleet_manager.models import ApiPrincipal, ApiToken, now
    from fleet_manager.services.api_auth import hash_token
    p = ApiPrincipal(name=f'mp-{role}', owner='tests', purpose='tests', role=role, instance_ids_json=_json.dumps([instance_id]),
                     all_instances=False, include_future_instances=False, enabled=True)
    db.add(p); db.flush()
    tid = _secrets.token_hex(6); raw = f'fleet.{tid}.{_secrets.token_urlsafe(32)}'
    db.add(ApiToken(id=tid, principal_id=p.id, verifier=hash_token(raw), created_by=1, expires_at=now() + timedelta(days=1)))
    db.commit()
    return {'headers': {'Authorization': f'Bearer {raw}'}}, p.id


@pytest.mark.parametrize('role', ['admin', 'read'])
def test_api_token_cannot_bulk_install_a_hard_manual_update_without_confirm(ctx, monkeypatch, role):
    c, auth, ids, calls = ctx
    import fleet_manager.services.bulk as bulk
    queued = []
    monkeypatch.setattr(bulk, 'enqueue', lambda db, **kw: queued.append(kw['update_ids']) or {'status': 'queued'})
    db = SessionLocal()
    try:
        inst_id = db.get(UpdateRecord, ids['core']).instance_id
        hdr, pid = _bearer(db, role, inst_id)
        body = {'action': 'update', 'update_ids': [ids['core']]}
        r = c.post('/api/updates/bulk', json=body, **hdr)
        assert r.status_code in (403, 409), f'{role} token got {r.status_code} without confirm: {r.text[:160]}'
        assert queued == [], 'a hard-manual update was queued by a token without confirmation'
        if role == 'read':
            r2 = c.post('/api/updates/bulk', json={**body, 'confirm_hard_manual': True}, **hdr)
            assert r2.status_code in (401, 403), f'read token got {r2.status_code} even with confirm'
            assert queued == []
    finally:
        from fleet_manager.models import ApiPrincipal, ApiToken
        db.query(ApiToken).filter(ApiToken.principal_id == pid).delete(); db.query(ApiPrincipal).filter_by(id=pid).delete(); db.commit(); db.close()
