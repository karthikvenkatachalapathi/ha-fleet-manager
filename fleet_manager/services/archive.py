"""30-day archive of what happened to a home that was deleted."""
from __future__ import annotations

import json
from datetime import timedelta

from sqlalchemy.orm import Session

from ..models import BackupRecord, DeletedInstanceArchive, Instance, Operation, now

RETENTION = timedelta(days=30)


def _ts(value) -> str | None:
    return value.strftime('%Y-%m-%dT%H:%MZ') if value else None


def archive_instance(db: Session, inst: Instance, *, deleted_by_user_id: int | None) -> DeletedInstanceArchive:
    """Copy a secret-free summary of every operation and backup, uncapped. Call BEFORE the rows are deleted."""
    ops = db.query(Operation).filter_by(instance_id=inst.id).order_by(Operation.id.desc()).all()
    backups = db.query(BackupRecord).filter_by(instance_id=inst.id).order_by(BackupRecord.id.desc()).all()
    deleted_at = now()
    row = DeletedInstanceArchive(
        original_instance_id=inst.id, friendly_name=inst.friendly_name,
        url_host=inst.url.split('//')[-1].split('/')[0], deleted_by_user_id=deleted_by_user_id,
        deleted_at=deleted_at, expires_at=deleted_at + RETENTION,
        operations_total=len(ops), backups_total=len(backups),
        operations_json=json.dumps([{'id': o.id, 'kind': o.kind, 'status': o.status, 'state': o.state,
                                     'error_code': o.error_code, 'started_at': _ts(o.started_at),
                                     'ended_at': _ts(o.ended_at)} for o in ops]),
        backups_json=json.dumps([{'id': b.id, 'backup_id': b.backup_id, 'status': b.status,
                                   'completed_at': _ts(b.completed_at)} for b in backups]))
    db.add(row)
    return row


def purge_expired_archives(db: Session) -> int:
    n = db.query(DeletedInstanceArchive).filter(DeletedInstanceArchive.expires_at <= now()).delete(synchronize_session=False)
    return n


def serialize_archive(row: DeletedInstanceArchive) -> dict:
    return {'id': row.id, 'original_instance_id': row.original_instance_id, 'friendly_name': row.friendly_name,
            'url_host': row.url_host, 'deleted_at': row.deleted_at.isoformat(), 'expires_at': row.expires_at.isoformat(),
            'operations_total': row.operations_total, 'backups_total': row.backups_total,
            'operations': json.loads(row.operations_json), 'backups': json.loads(row.backups_json)}
