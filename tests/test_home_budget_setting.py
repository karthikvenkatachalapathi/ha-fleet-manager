"""Per-home discovery budget: default 120s, adjustable per home (10-900s), shown with a tooltip in the UI."""
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from fleet_manager.db import SessionLocal
from fleet_manager.models import Instance, User

HTML = (Path(__file__).resolve().parents[1] / 'fleet_manager/static/index.html').read_text()


@pytest.fixture
def ctx(monkeypatch):
    from fleet_manager.app import app, create_session, startup_init
    startup_init()
    db = SessionLocal()
    user = User(email='bud-admin@example.local', username='bud-admin', password_hash='x', role='admin')
    db.add(user)
    inst = Instance(friendly_name='zz-budget', url='http://budget.example.local:8123', tags='')
    db.add(inst); db.flush()
    sess = create_session(db, user); db.commit()
    iid = inst.id
    yield TestClient(app), iid, {'cookies': {'hafm_session': sess.id}, 'headers': {'x-csrf-token': sess.csrf_token}}, db
    db.query(Instance).filter_by(id=iid).delete(); db.query(User).filter_by(email='bud-admin@example.local').delete()
    db.commit(); db.close()


def _patch(ctx, body):
    c, iid, auth, db = ctx
    return c.patch(f'/api/instances/{iid}', json=body, **auth)


def test_default_is_120_and_reported_as_default(ctx):
    c, iid, auth, db = ctx
    row = next(i for i in c.get('/api/instances', **auth).json() if i['id'] == iid)
    assert row['sync_budget_seconds'] is None and row['sync_budget_effective'] == 120


def test_setting_is_saved_and_reported(ctx, monkeypatch):
    import fleet_manager.app as appmod
    monkeypatch.setattr(appmod, 'HomeAssistantAdapter', lambda *a, **k: type('A', (), {'test_connection': lambda s: {'config': {}}})())
    r = _patch(ctx, {'sync_budget_seconds': 300})
    assert r.status_code == 200, r.text
    assert r.json()['sync_budget_seconds'] == 300 and r.json()['sync_budget_effective'] == 300


@pytest.mark.parametrize('bad', [0, 5, 901, -1, 'abc'])
def test_out_of_range_is_rejected(ctx, bad):
    assert _patch(ctx, {'sync_budget_seconds': bad}).status_code == 422


def test_null_resets_to_default_and_omitting_leaves_it(ctx):
    assert _patch(ctx, {'sync_budget_seconds': 200}).status_code == 200
    assert _patch(ctx, {'location': 'x'}).json()['sync_budget_seconds'] == 200      # omitted: unchanged
    r = _patch(ctx, {'sync_budget_seconds': None}).json()                           # explicit null: reset
    assert r['sync_budget_seconds'] is None and r['sync_budget_effective'] == 120


def test_discovery_uses_the_per_home_budget(ctx, monkeypatch):
    import fleet_manager.app as appmod
    c, iid, auth, db = ctx
    seen = []
    from contextlib import contextmanager
    @contextmanager
    def fake_budget(seconds): seen.append(seconds); yield
    monkeypatch.setattr(appmod, 'home_budget', fake_budget)
    monkeypatch.setattr(appmod, 'persist_instance_health', lambda *a, **k: None)
    monkeypatch.setattr(appmod, 'sync_updates', lambda *a, **k: 0)
    monkeypatch.setattr(appmod.CredentialService, 'get_instance_token', lambda self, d, i: 't')
    db.query(Instance).filter(Instance.id != iid).update({'friendly_name': Instance.friendly_name})  # no-op, keep rows
    db.get(Instance, iid).sync_budget_seconds = 45; db.commit()
    only = db.query(Instance).filter(Instance.id != iid).all()
    for o in only: db.expunge(o)
    appmod.run_update_discovery(db, actor='test')
    assert seen.count(45) == 1


def test_existing_database_gets_the_column(tmp_path, monkeypatch):
    """An instances table created before this feature must gain the column at startup."""
    import sqlite3, importlib
    p = tmp_path / 'old.db'
    con = sqlite3.connect(p); con.execute('CREATE TABLE instances (id INTEGER PRIMARY KEY, friendly_name TEXT)'); con.commit(); con.close()
    from sqlalchemy import create_engine
    from fleet_manager.services.reliability import migrate_instance_columns
    eng = create_engine(f'sqlite:///{p}')
    migrate_instance_columns(eng); migrate_instance_columns(eng)   # idempotent
    con = sqlite3.connect(p)
    assert 'sync_budget_seconds' in {r[1] for r in con.execute('PRAGMA table_info(instances)')}


def test_ui_has_the_field_with_a_tooltip_on_edit_only():
    form = re.search(r'function instanceForm\(i\)\{.*?\n', HTML).group(0)
    assert 'id="abud"' in form and 'title="' in form.split('id="abud"')[0][-600:] + form.split('id="abud"')[1][:600]
    assert 'i?' in form and re.search(r'\$\{i\?`.*abud', form, re.S), 'budget field must show only when editing an existing home'
    payload = re.search(r'function instancePayload\(.*?\n', HTML).group(0)
    assert 'sync_budget_seconds' in payload
