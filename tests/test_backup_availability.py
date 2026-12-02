"""Each home records whether Home Assistant can create backups ('available' / 'not_configured' / 'unknown'),
refreshed by the read-only health check, and the UI says so plainly instead of offering a button that cannot work."""
import pytest

from fleet_manager.db import Base, SessionLocal, engine
from fleet_manager.models import Instance
from fleet_manager.services import ha_adapter
from fleet_manager.services.reliability import migrate_instance_columns


@pytest.fixture
def db():
    Base.metadata.create_all(engine); migrate_instance_columns(engine)
    d = SessionLocal()
    inst = Instance(friendly_name='BkAvail', url='http://bkavail.local')
    d.add(inst); d.commit()
    yield d, inst
    d.delete(d.get(Instance, inst.id)); d.commit(); d.close()


def _fake(monkeypatch, services=None, boom=None):
    class A:
        def __init__(self, *a, **k): pass
        def test_connection(self): return {'config': {'version': '2026.11.3', 'location_name': 'x'}, 'state_count': 1}
        def available_backup_services(self):
            if boom: raise boom
            return services
    monkeypatch.setattr(ha_adapter, 'HomeAssistantAdapter', A)


def test_new_instances_start_unknown(db):
    d, inst = db
    assert inst.backup_availability == 'unknown'


def test_health_check_marks_available_when_ha_advertises_a_backup_service(db, monkeypatch):
    d, inst = db; _fake(monkeypatch, ['/api/services/backup/create'])
    ha_adapter.persist_instance_health(d, inst, 't'); d.commit()
    assert inst.backup_availability == 'available'


def test_health_check_marks_not_configured_when_no_backup_service_is_advertised(db, monkeypatch):
    d, inst = db; _fake(monkeypatch, [])
    ha_adapter.persist_instance_health(d, inst, 't'); d.commit()
    assert inst.backup_availability == 'not_configured'


def test_a_failed_capability_lookup_never_flips_a_known_answer_and_never_fails_the_health_check(db, monkeypatch):
    d, inst = db; inst.backup_availability = 'available'; d.commit()
    _fake(monkeypatch, boom=TimeoutError('slow'))
    ha_adapter.persist_instance_health(d, inst, 't'); d.commit()
    assert inst.backup_availability == 'available' and inst.connectivity_state == 'online'


def test_serialized_instance_exposes_backup_availability(db):
    from fleet_manager.app import serialize_instance
    d, inst = db
    assert serialize_instance(inst)['backup_availability'] == 'unknown'


def test_migration_adds_the_column_to_an_existing_database():
    from sqlalchemy import create_engine, text
    e = create_engine('sqlite://')
    with e.begin() as c:
        c.execute(text('CREATE TABLE instances (id INTEGER PRIMARY KEY, sync_budget_seconds INTEGER)'))
    migrate_instance_columns(e)
    with e.begin() as c:
        cols = {r[1] for r in c.execute(text('PRAGMA table_info(instances)'))}
    assert 'backup_availability' in cols
