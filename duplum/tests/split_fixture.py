"""Already-split fictional pair; executable host DDL is confined to this test helper.

Rebound guards here are test authorities, not a product attachment policy. Build
8 must use the canonical policy supplied by namespace preparation instead.
"""
from contextlib import closing
import os
from pathlib import Path
import sqlite3

from duplum import namespace, storage, private_storage
from duplum.delivery_records import DeliveryRecords


def rebound_definitions():
    result = {}
    for name, rule in storage.TRIGGER_MAP.items():
        if 'bridge' in rule.owners and rule.transfer.startswith('rebind_'):
            event = name.rsplit('_', 1)[1].upper()
            result[name] = (f'CREATE TRIGGER {name} BEFORE {event} ON {rule.table} '
                            "WHEN 0 BEGIN SELECT RAISE(ROLLBACK, 'fictional rebound guard'); END")
    return result


def _synthetic_host(db):
    """Build source DDL from Duplum creators, with no application imports."""
    records = DeliveryRecords(db, None)
    methods = (
        'peer_create_payloads', 'peer_create_principals', 'peer_create_ledger',
        'peer_create_nonces', 'peer_create_reply_admissions', 'peer_create_target_index',
        'peer_create_created_index', 'peer_create_session_index', 'shared_create_service',
        'shared_create_credentials', 'shared_create_ledger', 'shared_create_nonces',
        'shared_create_target_index', 'shared_create_created_index', 'execution_create',
        'execution_events_create', 'execution_agent_index', 'execution_active_index',
        'inbox_schema', 'claude_create_pairs', 'claude_create_enrollments',
        'claude_create_agent_index', 'claude_create_active_agent_index',
        'claude_create_decisions', 'claude_create_counter', 'claude_create_reservations',
        'claude_create_reservation_index', 'claude_create_setup_codes', 'claude_create_grants',
        'reply_create_credentials', 'reply_create_nonces', 'reply_create_deliveries',
        'reply_create_live_index', 'create_antigravity_claims',
    )
    db.execute('BEGIN IMMEDIATE')
    for name in methods:
        getattr(records, name)()
    namespace.schema(db)
    db.commit()


def build_split_pair(host_state_dir):
    """Prepare, copy a synthetic host's DDL, and set test-only split markers."""
    host = Path(host_state_dir)
    private_storage.make_private_folder(str(host))
    host_lock = private_storage.open_private_rw(str(host / storage.HOST_LOCK), True)
    if not private_storage.try_lock(host_lock,record_ownership=True):
        raise AssertionError('Fictional host lock was not acquired')
    fd = private_storage.create_private_file(str(host / storage.HOST_DATABASE))
    os.close(fd)
    try:
        with closing(sqlite3.connect(str(host / storage.HOST_DATABASE))) as host_db:
            _synthetic_host(host_db)
            prepared = storage.prepare_production(str(host), host_lock_fd=host_lock)
            rows = list(host_db.execute('SELECT type,name,tbl_name,sql FROM sqlite_schema'))
            partner = host / 'duplum'
            rebound = rebound_definitions()
            with closing(sqlite3.connect(str(partner / prepared['database']))) as db, db:
                existing = {name for name, in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
                for kind, name, table, sql in rows:
                    if kind == 'table' and name in storage.SPLIT_BRIDGE_TABLES and name not in existing and name != 'sqlite_sequence':
                        db.execute(sql)
                for kind, name, table, sql in rows:
                    if kind == 'index' and sql is not None and table in storage.SPLIT_BRIDGE_TABLES:
                        db.execute(sql)
                triggers = namespace.trigger_definitions(include_owner_admissions=True)
                triggers.update(namespace.NEW_BINDING_TRIGGERS)
                triggers.update(rebound)
                current = {name for name, in db.execute("SELECT name FROM sqlite_schema WHERE type='trigger'")}
                for name, sql in triggers.items():
                    if name not in current:
                        db.execute(sql)
                db.execute("UPDATE duplum_meta SET state='split'")
            origin = prepared['origin']
            marker = storage.encode_host_marker(origin, storage.CURRENT_READER, 'split')
            host_db.execute('PRAGMA application_id=%d' % marker['application_id'])
            host_db.execute('PRAGMA user_version=%d' % marker['user_version'])
            host_db.commit()
    finally:
        private_storage.close_lock(host_lock)
    os.replace(partner / prepared['database'], partner / storage.DATABASE)
    os.replace(partner / prepared['origin_file'], partner / storage.ORIGIN_FILE)
    return dict(host=host / storage.HOST_DATABASE, partner=partner,
                database=partner / storage.DATABASE, origin=origin, expected_rebound=rebound)
