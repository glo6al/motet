"""Dormant split-file schema validation through named storage reads only."""
import sqlite3

from duplum import namespace, split_guards


def check_split_schema(db, schema='main', *, host_schema=None, host_rows=None):
    """Return None or a fixed refusal kind from the canonical split declarations.

    Host-text comparison runs before the mover installs host tombstones. Pass
    either the same connection's host schema or rows from a separate snapshot.
    Both prepared and split states are valid here; build 8 must require split at open.
    """
    from duplum import storage
    if schema not in ('main', 'duplum', 'host') or host_schema not in (None, 'main', 'duplum', 'host'):
        return 'schema_unavailable'
    if host_schema is not None and host_rows is not None:
        return 'schema_unavailable'
    operations = storage.StorageOperations(db)
    try:
        rows = list(operations.schema_rows(schema))
        expected_tables = storage.SPLIT_BRIDGE_TABLES
        tables = {name: sql for kind, name, table, sql in rows if kind == 'table'}
        if set(tables) != expected_tables or any(kind == 'view' for kind, _, _, _ in rows):
            return 'schema_tables'
        born = storage.BORN_TABLE_SQL
        if any(tables[name] != sql for name, sql in born.items()):
            return 'schema_tables'
        indexes = {name: (table, sql) for kind, name, table, sql in rows if kind == 'index'}
        expected_indexes = {name: rule for name, rule in storage.INDEX_MAP.items() if rule.table in expected_tables}
        if set(indexes) != set(expected_indexes):
            return 'schema_indexes'
        if any(indexes[name][0] != rule.table or (indexes[name][1] is None) != (rule.creation == 'table_declaration')
               for name, rule in expected_indexes.items()):
            return 'schema_indexes'
        actual_triggers = {name: (table, sql) for kind, name, table, sql in rows if kind == 'trigger'}
        trigger_rules = {name: rule for name, rule in storage.TRIGGER_MAP.items() if 'bridge' in rule.owners}
        expected = split_guards.bridge_trigger_definitions(db)
        if set(actual_triggers) != set(expected) or set(expected) != set(trigger_rules):
            return 'schema_triggers'
        if any(namespace._normalized(actual_triggers[name][1]) != namespace._normalized(sql)
               or actual_triggers[name][0] != trigger_rules[name].table for name, sql in expected.items()):
            return 'schema_triggers'
        meta = operations.metadata(schema).fetchmany(2)
        if len(meta) != 1:
            return 'schema_meta'
        try:
            marker = storage._marker(dict(zip(('id', 'version', 'origin', 'min_reader', 'state'), meta[0])), storage.CURRENT_READER)
        except (ValueError, TypeError, storage.StorageError):
            return 'schema_meta'
        if marker['origin'] != operations.application_id_schema(schema).fetchone()[0]:
            return 'schema_origin'
        if host_schema is not None:
            host_rows = operations.schema_rows(host_schema)
        if host_rows is not None:
            host_rows = list(host_rows)
            host_tables = {name: sql for kind, name, _, sql in host_rows if kind == 'table'}
            for name in expected_tables - set(born) - {'sqlite_sequence'}:
                if name not in host_tables or tables[name] != host_tables[name]:
                    return 'schema_host_text'
            host_indexes = {name: sql for kind, name, _, sql in host_rows if kind == 'index'}
            for name, rule in expected_indexes.items():
                if rule.creation == 'explicit' and indexes[name][1] != host_indexes.get(name):
                    return 'schema_host_text'
        return None
    except split_guards.SplitGuardError:
        return 'schema_marker_unavailable'
    except (sqlite3.Error, ValueError, TypeError, KeyError, AttributeError):
        return 'schema_unavailable'
