"""Reviewed entity upsert and JSON snapshot; no access to shared project data."""
import argparse
import hashlib
import json
import sqlite3
import os
import tempfile
import unicodedata
import uuid
from datetime import datetime, timezone


def norm(value):
    from huaxia.entity_resolution import normalize_entity_name
    return normalize_entity_name(value)


class MasterData:
    def __init__(self, path):
        self.db = sqlite3.connect(path)
        self.db.execute('PRAGMA foreign_keys=ON')
        self.db.executescript('\n        CREATE TABLE IF NOT EXISTS entity (\n          entity_id TEXT PRIMARY KEY, entity_type TEXT NOT NULL, name TEXT NOT NULL,\n          version INTEGER NOT NULL, payload TEXT NOT NULL, updated_at TEXT NOT NULL);\n        CREATE TABLE IF NOT EXISTS alias (\n          entity_type TEXT NOT NULL, label TEXT NOT NULL, entity_id TEXT NOT NULL REFERENCES entity(entity_id),\n          PRIMARY KEY(entity_type,label,entity_id));\n        CREATE TABLE IF NOT EXISTS revision (\n          entity_id TEXT NOT NULL, version INTEGER NOT NULL, payload TEXT NOT NULL,\n          PRIMARY KEY(entity_id,version));\n        CREATE TABLE IF NOT EXISTS alias_proposal (\n          proposal_id TEXT PRIMARY KEY,entity_id TEXT NOT NULL REFERENCES entity(entity_id),\n          label TEXT NOT NULL,proposed_by TEXT NOT NULL,source_message_id TEXT NOT NULL,\n          base_version INTEGER NOT NULL,status TEXT NOT NULL,reviewed_by TEXT,reviewed_at TEXT);\n        ')
        
        columns = self.db.execute('PRAGMA table_info(alias)').fetchall()
        primary = [r[1] for r in sorted(columns, key=lambda r: r[5]) if r[5]]
        if primary == ['entity_type', 'label']:
            with self.db:
                self.db.execute('SAVEPOINT alias_multivalue')
                try:
                    self.db.execute('ALTER TABLE alias RENAME TO alias_single_owner')
                    self.db.execute('CREATE TABLE alias (entity_type TEXT NOT NULL, label TEXT NOT NULL, entity_id TEXT NOT NULL REFERENCES entity(entity_id), PRIMARY KEY(entity_type,label,entity_id))')
                    self.db.execute('INSERT INTO alias SELECT entity_type,label,entity_id FROM alias_single_owner')
                    self.db.execute('DROP TABLE alias_single_owner')
                    self.db.execute('RELEASE alias_multivalue')
                except Exception:
                    self.db.execute('ROLLBACK TO alias_multivalue')
                    self.db.execute('RELEASE alias_multivalue')
                    raise

    def close(self):
        self.db.close()

    def upsert_many(self, records, reviewed=False):
        if not reviewed:
            raise ValueError('REVIEW_REQUIRED')
        if not isinstance(records, list):
            raise ValueError('RECORDS_ARRAY_REQUIRED')
        saved = []
        batch_payloads = {}
        with self.db:
            for record in records:
                if not isinstance(record, dict):
                    raise ValueError('RECORD_INVALID')
                kind, name = (record.get('entity_type'), record.get('name'))
                if kind not in ('account', 'institution', 'product', 'trader', 'bond') or not isinstance(name, str) or (not name.strip()):
                    raise ValueError('ENTITY_TYPE_OR_NAME_INVALID')
                aliases = record.get('aliases', [])
                if not isinstance(aliases, list) or any((not isinstance(a, str) or not a.strip() for a in aliases)):
                    raise ValueError('ALIASES_INVALID')
                if not isinstance(record.get('metadata', {}), dict):
                    raise ValueError('METADATA_INVALID')
                if 'active' in record and (not isinstance(record['active'], bool)):
                    raise ValueError('ACTIVE_FLAG_INVALID')
                if record.get('status', 'active') not in ('active', 'inactive', 'disabled', 'deleted', 'retired'):
                    raise ValueError('ENTITY_STATUS_INVALID')
                eid = record.get('entity_id')
                if eid is not None and (not isinstance(eid, str) or not eid.strip()):
                    raise ValueError('ENTITY_ID_INVALID')
                if eid is None:
                    owners = self.db.execute('SELECT e.entity_id,e.payload FROM alias a JOIN entity e ON e.entity_id=a.entity_id WHERE a.entity_type=? AND a.label=?', (kind, norm(name))).fetchall()
                    equivalent = []
                    for owner_id, encoded in owners:
                        old = json.loads(encoded)
                        if old['name'] == name.strip() and old.get('aliases', []) == sorted(set(aliases)) and (old.get('metadata', {}) == record.get('metadata', {})) and (old.get('active', True) == record.get('active', True)) and (old.get('status', 'active') == record.get('status', 'active')):
                            equivalent.append(owner_id)
                    if owners and (len(owners) != 1 or len(equivalent) != 1):
                        raise ValueError('ENTITY_ID_REQUIRED_ON_NAME_COLLISION')
                    eid = equivalent[0] if equivalent else str(uuid.uuid4())
                previous = self.db.execute('SELECT entity_type, version, payload FROM entity WHERE entity_id=?', (eid,)).fetchone()
                if previous and previous[0] != kind:
                    raise ValueError('ENTITY_TYPE_IMMUTABLE')
                labels = {norm(a) for a in [name, *aliases]}
                if record.get('entity_id') is None:
                    for label in labels:
                        owners = self.db.execute('SELECT entity_id FROM alias WHERE entity_type=? AND label=?', (kind, label)).fetchall()
                        if any(owner[0] != eid for owner in owners):
                            raise ValueError('ENTITY_ID_REQUIRED_ON_ALIAS_COLLISION')
                payload = {'entity_id': eid, 'entity_type': kind, 'name': name.strip(), 'aliases': sorted(set(aliases)), 'metadata': record.get('metadata', {}), 'reviewed': True, 'active': record.get('active', True), 'status': record.get('status', 'active')}
                if eid in batch_payloads and batch_payloads[eid] != payload:
                    raise ValueError('ENTITY_BATCH_ID_CONFLICT')
                batch_payloads[eid] = json.loads(json.dumps(payload, ensure_ascii=False, sort_keys=True))
                if previous:
                    old = json.loads(previous[2])
                    old.pop('version', None)
                    if old == payload:
                        saved.append(dict(payload, version=previous[1]))
                        continue
                version = previous[1] + 1 if previous else 1
                payload['version'] = version
                encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True)
                self.db.execute('INSERT INTO entity VALUES(?,?,?,?,?,?) ON CONFLICT(entity_id) DO UPDATE SET name=excluded.name, version=excluded.version, payload=excluded.payload, updated_at=excluded.updated_at', (eid, kind, name.strip(), version, encoded, datetime.now(timezone.utc).isoformat()))
                self.db.execute('DELETE FROM alias WHERE entity_id=?', (eid,))
                self.db.executemany('INSERT INTO alias VALUES(?,?,?)', [(kind, a, eid) for a in labels])
                self.db.execute('INSERT INTO revision VALUES(?,?,?)', (eid, version, encoded))
                saved.append(payload)
        return saved

    def snapshot(self):
        rows = [json.loads(r[0]) for r in self.db.execute('SELECT payload FROM entity ORDER BY entity_id')]
        content = json.dumps(rows, ensure_ascii=False, sort_keys=True).encode()
        return {'version': hashlib.sha256(content).hexdigest(), 'records': rows}

    def export_snapshot(self,path):
        from pathlib import Path
        target=Path(path);target.parent.mkdir(parents=True,exist_ok=True)
        snapshot=self.snapshot()
        with tempfile.NamedTemporaryFile(mode='w',encoding='utf-8',dir=target.parent,prefix=target.name+'.',delete=False) as stream:
            temporary=stream.name
            try:
                json.dump(snapshot,stream,ensure_ascii=False,indent=2);stream.flush();os.fsync(stream.fileno())
            except Exception:
                stream.close();os.unlink(temporary);raise
        try:os.replace(temporary,target)
        except Exception:os.unlink(temporary);raise
        return snapshot

    def propose_alias(self,entity_id,label,proposed_by,source_message_id):
        if any(not isinstance(v,str) or not v.strip() for v in (entity_id,label,proposed_by,source_message_id)) or len(label)>512:
            raise ValueError('ALIAS_PROPOSAL_INVALID')
        with self.db:
            row=self.db.execute('SELECT version,payload FROM entity WHERE entity_id=?',(entity_id,)).fetchone()
            if not row:raise ValueError('ENTITY_NOT_FOUND')
            from huaxia.entity_resolution import _active
            if not _active(json.loads(row[1])):raise ValueError('ENTITY_NOT_ACTIVE')
            pid=str(uuid.uuid4())
            self.db.execute('INSERT INTO alias_proposal VALUES(?,?,?,?,?,?,?,NULL,NULL)',(pid,entity_id,label.strip(),proposed_by,source_message_id,row[0],'pending'))
        return {'proposal_id':pid,'entity_id':entity_id,'base_version':row[0],'status':'pending'}

    def review_alias(self, proposal_id, reviewer_id, approve, expected_version):
        if not isinstance(reviewer_id, str) or not reviewer_id.strip() or (not isinstance(approve, bool)) or isinstance(expected_version, bool) or (not isinstance(expected_version, int)):
            raise ValueError('ALIAS_REVIEW_INVALID')
        self.db.execute('BEGIN IMMEDIATE')
        try:
            row = self.db.execute('SELECT entity_id,label,proposed_by,base_version,status FROM alias_proposal WHERE proposal_id=?', (proposal_id,)).fetchone()
            if not row:
                raise ValueError('ALIAS_PROPOSAL_NOT_FOUND')
            eid, label, maker, base, status = row
            if status != 'pending':
                raise ValueError('ALIAS_PROPOSAL_ALREADY_REVIEWED')
            if reviewer_id == maker:
                raise ValueError('MAKER_CHECKER_REQUIRED')
            current = self.db.execute('SELECT entity_type,version,payload FROM entity WHERE entity_id=?', (eid,)).fetchone()
            if current is None or current[1] != base or expected_version != base:
                raise ValueError('ENTITY_VERSION_CONFLICT')
            payload = json.loads(current[2])
            from huaxia.entity_resolution import _active
            if not _active(payload):
                raise ValueError('ENTITY_NOT_ACTIVE')
            now = datetime.now(timezone.utc).isoformat()
            if approve:
                if label not in payload['aliases'] and norm(label) != norm(payload['name']):
                    payload['aliases'] = sorted([*payload['aliases'], label])
                payload['version'] = base + 1
                encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True)
                self.db.execute('UPDATE entity SET version=?,payload=?,updated_at=? WHERE entity_id=? AND version=?', (base + 1, encoded, now, eid, base))
                self.db.execute('INSERT OR IGNORE INTO alias VALUES(?,?,?)', (current[0], norm(label), eid))
                self.db.execute('INSERT INTO revision VALUES(?,?,?)', (eid, base + 1, encoded))
            self.db.execute('UPDATE alias_proposal SET status=?,reviewed_by=?,reviewed_at=? WHERE proposal_id=?', ('approved' if approve else 'rejected', reviewer_id, now, proposal_id))
            self.db.commit()
            return {'proposal_id': proposal_id, 'entity_id': eid, 'status': 'approved' if approve else 'rejected', 'entity_version': base + 1 if approve else base, 'reviewed_by': reviewer_id}
        except Exception:
            self.db.rollback()
            raise


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--db', required=True)
    parser.add_argument('--import-json')
    parser.add_argument('--reviewed', action='store_true')
    parser.add_argument('--export-json')
    args = parser.parse_args()
    from pathlib import Path
    store = MasterData(args.db)
    try:
        if args.import_json:
            records = json.loads(Path(args.import_json).read_text(encoding='utf-8-sig'))
            store.upsert_many(records, reviewed=args.reviewed)
        snapshot = store.snapshot()
        if args.export_json:
            store.export_snapshot(args.export_json)
        print(json.dumps({'entities': len(snapshot['records']), 'version': snapshot['version']}, ensure_ascii=False))
    finally:
        store.close()


if __name__ == '__main__':
    main()
