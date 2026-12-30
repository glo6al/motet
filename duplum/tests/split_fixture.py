"""Already-split fictional pair; executable host DDL is confined to this test helper.

The bridge uses the real split guard declarations. The mover must validate
against the host before installing tombstones. The
returned host_text snapshot is test-only authority for later schema mutations;
the actual host path contains the post-move tombstones and host-owned tables.
"""
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import unittest

from duplum import namespace, private_storage, split_guards, storage
from duplum.delivery_records import DeliveryRecords
from duplum.owner_records import OwnerOperations


OWNER_CHANGE_FRONTIER = 314
# Host declarations are test data, never imports of application implementations.
HOST_TABLE_SQL = {
    'controls': 'CREATE TABLE controls (id TEXT PRIMARY KEY, data TEXT NOT NULL)',
    'expired_controls': 'CREATE TABLE expired_controls (id TEXT PRIMARY KEY)',
    'request_fulfillments': 'CREATE TABLE request_fulfillments (request_id TEXT PRIMARY KEY, control_request_id TEXT NOT NULL, confirmed_at REAL NOT NULL)',
    'asks': 'CREATE TABLE asks (id TEXT PRIMARY KEY, user_text TEXT NOT NULL, created REAL NOT NULL, decision TEXT)',
    'owner_intents': 'CREATE TABLE owner_intents (id TEXT PRIMARY KEY, hash TEXT NOT NULL, phase TEXT NOT NULL, identity TEXT, decision TEXT, context TEXT, source_id TEXT, source_before TEXT, source_reserved TEXT, result TEXT)',
    'owner_copies': 'CREATE TABLE owner_copies (id TEXT PRIMARY KEY, hash TEXT NOT NULL, created REAL NOT NULL, expiry REAL NOT NULL, rev INTEGER NOT NULL, data TEXT NOT NULL, annotations TEXT NOT NULL, local_unknown INTEGER NOT NULL CHECK(local_unknown IN (0,1)))',
    'owner_mirror_cursor': 'CREATE TABLE owner_mirror_cursor (singleton INTEGER PRIMARY KEY CHECK(singleton=1), cursor INTEGER NOT NULL)',
    'owner_mirror_reports': 'CREATE TABLE owner_mirror_reports (id TEXT NOT NULL, hash TEXT NOT NULL, '
        'rev INTEGER NOT NULL, reason TEXT NOT NULL, first_at REAL NOT NULL, expiry REAL NOT NULL, '
        'PRIMARY KEY(id,hash,rev,reason))',
    'owner_attachment_links': 'CREATE TABLE owner_attachment_links (owner_request_id TEXT PRIMARY KEY, record BLOB NOT NULL CHECK(length(record)=4096))',
    'owner_attachment_outcomes': 'CREATE TABLE owner_attachment_outcomes (owner_request_id TEXT PRIMARY KEY, record BLOB NOT NULL CHECK(length(record)=4096))',
    'owner_attachment_payload_permit': "CREATE TABLE owner_attachment_payload_permit (slot INTEGER PRIMARY KEY CHECK(slot=1), owner_request_id TEXT NOT NULL CHECK(length(owner_request_id)=36), verb TEXT NOT NULL CHECK(verb IN ('-', 'I', 'U', 'D')))",
    'owner_attachment_namespace_identity': 'CREATE TABLE owner_attachment_namespace_identity (slot INTEGER PRIMARY KEY CHECK(slot=1), nonce TEXT NOT NULL CHECK(length(nonce)=64))',
    'owner_claude_attachment_version': 'CREATE TABLE owner_claude_attachment_version (slot INTEGER PRIMARY KEY CHECK(slot=1), version INTEGER NOT NULL CHECK(version=1))',
    'owner_claude_attachment_claims': "CREATE TABLE owner_claude_attachment_claims (owner_request_id TEXT PRIMARY KEY REFERENCES owner_attachment_links(owner_request_id) ON DELETE RESTRICT, agent_id TEXT NOT NULL, busy INTEGER NOT NULL CHECK(busy IN (0,1)), record BLOB NOT NULL CHECK(typeof(record)='blob' AND length(record)=4096))",
    'motet_codex_opens': "CREATE TABLE motet_codex_opens (request_id TEXT PRIMARY KEY, chat TEXT NOT NULL, reserved_at REAL NOT NULL, outcome TEXT NOT NULL CHECK(outcome IN ('attempted','opened')))",
}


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
    for statement in OwnerOperations._SCHEMA_SQL:
        OwnerOperations(db).schema_statement(statement)
    for statement in HOST_TABLE_SQL.values():
        db.execute(statement)
    db.execute('CREATE UNIQUE INDEX owner_claude_attachment_busy ON owner_claude_attachment_claims(agent_id) WHERE busy=1')
    # An empty change log still has a frontier which must survive the move.
    db.execute("INSERT INTO owner_changes(seq,id,hash,rev,kind) VALUES (?, 'fictional-change', 'fictional-hash', 1, 'update')", (OWNER_CHANGE_FRONTIER,))
    db.execute('DELETE FROM owner_changes')
    db.execute("INSERT INTO controls VALUES ('fictional-host-control', 'fictional host data')")
    db.commit()


def require_marker_json(db):
    """Skip only for absent SQLite functions, never a failing marker probe."""
    try:
        db.execute("""SELECT json_valid('{}'), json_type('{}'),
                      (SELECT key FROM json_each('{"x":1}'))""").fetchone()
    except sqlite3.OperationalError as error:
        if str(error) not in ('no such function: json_valid', 'no such function: json_type',
                              'no such table: json_each'):
            raise
        raise unittest.SkipTest('SQLite does not provide the JSON functions.') from None


def build_split_pair(host_state_dir):
    """Validate copied DDL before tombstoning, then return a realistic split pair."""
    host = Path(host_state_dir)
    host = host.parent.resolve() / host.name
    private_storage.make_private_folder(str(host))
    host_lock = private_storage.open_private_rw(str(host / storage.HOST_LOCK), True)
    if not private_storage.try_lock(host_lock,record_ownership=True):
        raise AssertionError('Fictional host lock was not acquired')
    fd = private_storage.create_private_file(str(host / storage.HOST_DATABASE))
    os.close(fd)
    try:
        with closing(sqlite3.connect(str(host / storage.HOST_DATABASE))) as host_db:
            _synthetic_host(host_db)
            host_text = host.with_name(host.name + '-host-schema.sqlite3')
            os.close(private_storage.create_private_file(str(host_text)))
            with closing(sqlite3.connect(str(host_text))) as snapshot:
                host_db.backup(snapshot)
            prepared = storage.prepare_production(str(host), host_lock_fd=host_lock)
            rows = list(host_db.execute('SELECT type,name,tbl_name,sql FROM sqlite_schema'))
            partner = host / 'duplum'
            with closing(sqlite3.connect(str(partner / prepared['database']))) as db, db:
                require_marker_json(db)
                triggers = split_guards.bridge_trigger_definitions(db)
                existing = {name for name, in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
                for kind, name, table, sql in rows:
                    if kind == 'table' and name in storage.SPLIT_BRIDGE_TABLES and name not in existing and name != 'sqlite_sequence':
                        db.execute(sql)
                for kind, name, table, sql in rows:
                    if kind == 'index' and sql is not None and table in storage.SPLIT_BRIDGE_TABLES:
                        db.execute(sql)
                current = {name for name, in db.execute("SELECT name FROM sqlite_schema WHERE type='trigger'")}
                for name, sql in triggers.items():
                    if name not in current:
                        db.execute(sql)
                counter = host_db.execute('SELECT seq FROM sqlite_sequence WHERE name=?',
                                          (storage.CHANGE_COUNTER['name'],)).fetchone()
                db.execute('INSERT INTO sqlite_sequence(name,seq) VALUES (?,?)',
                           (storage.CHANGE_COUNTER['name'], counter[0]))
                db.execute('ATTACH DATABASE ? AS host', (str(host / storage.HOST_DATABASE),))
                refusal = storage.check_split_schema(db, host_schema='host')
                if refusal is not None:
                    raise AssertionError('Fictional copied schema refused before tombstones: ' + refusal)
                db.execute("UPDATE duplum_meta SET state='split'")
            for event in ('insert', 'update'):
                host_db.execute('DROP TRIGGER duplum_foreign_ids_requests_id_' + event)
            for name, sql in storage.TOMBSTONES.items():
                host_db.execute('DROP TABLE ' + name)
                host_db.execute(sql)
            for name in storage._OWNER_PROTOCOL_TABLES:
                host_db.execute('DROP TABLE ' + name)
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
                database=partner / storage.DATABASE, host_text=host_text,
                origin=origin)
