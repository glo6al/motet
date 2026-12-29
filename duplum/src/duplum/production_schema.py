"""Dormant split-file schema validation through named storage reads only."""
from collections.abc import Mapping
import sqlite3

from duplum import namespace
from duplum.owner_records import OwnerOperations


def _table_text(sql):
    return namespace._normalized(sql).replace('createtableifnotexists', 'createtable', 1)


def check_split_schema(db, schema='main', *, host_schema=None, expected_rebound=None):
    """Return None or a fixed refusal kind; rebound authority is caller-supplied code."""
    from duplum import storage
    if schema not in ('main', 'duplum', 'host') or host_schema not in (None, 'main', 'duplum', 'host'):
        return 'schema_unavailable'
    operations = storage.StorageOperations(db)
    try:
        rows = list(operations.schema_rows(schema))
        expected_tables = storage.SPLIT_BRIDGE_TABLES
        tables = {name: sql for kind, name, table, sql in rows if kind == 'table'}
        if set(tables) != expected_tables or any(kind == 'view' for kind, _, _, _ in rows):
            return 'schema_tables'
        born = {statement.split('(')[0].split()[-1]: statement for statement in OwnerOperations._SCHEMA_SQL
                if statement.split('(')[0].split()[-1] != 'requests'}
        born.update(duplum_meta=storage.META_SQL, owner_historical_bindings=namespace.HISTORICAL_SQL)
        if any(_table_text(tables[name]) != _table_text(sql) for name, sql in born.items()):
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
        rebound_names = {name for name, rule in trigger_rules.items() if rule.transfer.startswith('rebind_')}
        if not isinstance(expected_rebound, Mapping) or set(expected_rebound) != rebound_names:
            return 'schema_triggers'
        if any(not isinstance(sql, str) or not sql.strip() for sql in expected_rebound.values()):
            return 'schema_triggers'
        package = namespace.trigger_definitions(include_owner_admissions=True)
        package.update(namespace.NEW_BINDING_TRIGGERS)
        expected = {name: package[name] for name, rule in trigger_rules.items() if name not in rebound_names}
        expected.update(expected_rebound)
        if set(actual_triggers) != set(expected):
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
            host_rows = list(operations.schema_rows(host_schema))
            host_tables = {name: sql for kind, name, _, sql in host_rows if kind == 'table'}
            for name in expected_tables - set(born) - {'sqlite_sequence'}:
                if name not in host_tables or _table_text(tables[name]) != _table_text(host_tables[name]):
                    return 'schema_host_text'
            host_indexes = {name: sql for kind, name, _, sql in host_rows if kind == 'index'}
            for name, rule in expected_indexes.items():
                if rule.creation == 'explicit' and namespace._normalized(indexes[name][1]) != namespace._normalized(host_indexes.get(name)):
                    return 'schema_host_text'
        return None
    except (sqlite3.Error, ValueError, TypeError, KeyError, AttributeError):
        return 'schema_unavailable'
