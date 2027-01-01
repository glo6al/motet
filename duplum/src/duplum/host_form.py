"""Read-only validation of Motet's half of the split records layout."""
import re
import sqlite3

from duplum import namespace, storage


_KEPT = {name for name, rule in storage.TABLE_MAP.items() if rule.owner in ('host', 'both')}
_ATTACHMENTS = {'owner_attachment_links', 'owner_attachment_outcomes', 'owner_attachment_payload_permit'}
_CLAUDE = {'owner_claude_attachment_claims', 'owner_claude_attachment_version'}
_REQUIRED = {'requests', storage.PARTNER_DIGEST_TABLE, 'owner_copies', 'owner_mirror_cursor',
             'owner_mirror_reports'} | {
                 name for name, rule in storage.TABLE_MAP.items()
                 if rule.owner == 'host' and rule.group == 'ordinary'
             }


# Shape of the retained declarations. Tables of optional host features may
# be absent, but the ones present must still have their host columns.
_HOST_COLUMNS = {
    'requests': 'id data',
    'controls': 'id data',
    'expired_controls': 'id',
    'asks': 'id user_text created decision',
    'request_fulfillments': 'request_id control_request_id confirmed_at',
    'owner_intents': 'id hash phase identity decision context source_id source_before source_reserved result',
    'owner_copies': 'id hash created expiry rev data annotations local_unknown',
    'owner_mirror_cursor': 'singleton cursor',
    'owner_mirror_reports': 'id hash rev reason first_at expiry',
    'owner_attachment_links': 'owner_request_id record',
    'owner_attachment_outcomes': 'owner_request_id record',
    'owner_attachment_payload_permit': 'slot owner_request_id verb',
    'owner_attachment_namespace_identity': 'slot nonce',
    'owner_claude_attachment_claims': 'owner_request_id agent_id busy record',
    'owner_claude_attachment_version': 'slot version',
    'motet_codex_opens': 'request_id chat reserved_at outcome',
}
_CLAUDE_BUSY_SQL = ('CREATE UNIQUE INDEX owner_claude_attachment_busy '
                    'ON owner_claude_attachment_claims(agent_id) WHERE busy=1')


def check_split_host(db, reader):
    """Return a fixed refusal reason or None. Never write to the host connection."""
    try:
        marker = storage.read_host_marker(db, reader)
        if marker is None or marker['state'] != 'split':
            return 'schema_marker'
        operations = storage.StorageOperations(db)
        rows = list(operations.schema_rows())
        if any(kind not in ('table', 'index', 'trigger') for kind, _, _, _ in rows):
            return 'schema_objects'
        tables = {name: sql for kind, name, _, sql in rows if kind == 'table'}
        if not (_REQUIRED | storage.TOMBSTONES.keys() <= tables.keys()
                <= _KEPT | storage.TOMBSTONES.keys() | {'sqlite_sequence'}):
            return 'schema_tables'
        for group in (_ATTACHMENTS, _CLAUDE):
            if tables.keys() & group and not group <= tables.keys():
                return 'schema_tables'
        if any(tables[name] != sql for name, sql in storage.TOMBSTONES.items()):
            return 'schema_tombstones'
        for name in tables.keys() & _HOST_COLUMNS.keys():
            columns = db.execute('PRAGMA main.table_info(' + name + ')')
            if [column[1] for column in columns] != _HOST_COLUMNS[name].split():
                return 'schema_tables'
        if tables[storage.PARTNER_DIGEST_TABLE] != storage.PARTNER_DIGEST_SQL:
            return 'schema_digest'
        digest = db.execute('SELECT digest,tables,rows FROM main.duplum_partner_digest').fetchmany(2)
        if len(digest) != 1:
            return 'schema_digest'
        value, table_count, row_count = digest[0]
        if (not isinstance(value, str) or not re.fullmatch('[0-9a-f]{64}', value)
                or type(table_count) is not int or table_count <= 0
                or type(row_count) is not int or row_count < 0):
            return 'schema_digest'
        indexes = {name: (table, sql) for kind, name, table, sql in rows if kind == 'index'}
        if {name: (table, sql is None) for name, (table, sql) in indexes.items()} != {
                           name: (rule.table, rule.creation == 'table_declaration')
                       for name, rule in storage.INDEX_MAP.items() if rule.table in tables.keys() & _KEPT}:
            return 'schema_indexes'
        busy = indexes.get('owner_claude_attachment_busy')
        if busy and namespace._normalized(busy[1]) != namespace._normalized(_CLAUDE_BUSY_SQL):
            return 'schema_indexes'
        triggers = {name: table for kind, name, table, _ in rows if kind == 'trigger'}
        expected_triggers = {name: rule.table for name, rule in storage.TRIGGER_MAP.items()
                             if 'host' in rule.owners and _ATTACHMENTS <= tables.keys()}
        if triggers != expected_triggers:
            return 'schema_triggers'
    except storage.StorageError as error:
        return error.kind
    except (sqlite3.Error, ValueError, TypeError):
        return 'schema_unavailable'
    return None
