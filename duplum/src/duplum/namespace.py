"""Permanent attachment IDs beside bridge records, before storage is split."""
import re


FOREIGN_TABLE = 'foreign_ids'
FOREIGN_SQL = 'CREATE TABLE foreign_ids (id TEXT PRIMARY KEY NOT NULL, class TEXT NOT NULL)'
TRIGGER_PREFIX = 'duplum_foreign_ids_'
BRIDGE_COLUMNS = (
    ('peer_requests', 'transport_id'), ('shared_bridge_requests', 'transport_id'),
    ('peer_execution', 'request_id'), ('peer_execution_events', 'request_id'),
    ('peer_reply_admissions', 'request_id'),
)
REQUEST_COLUMN = ('requests', 'id')
FUTURE_COLUMNS = (('owner_admissions', 'id'),)
CONFLICT = 'owner request storage protection conflict'
LOOKUP_BATCH = 64


class NamespaceError(ValueError):
    """A namespace collision or an unavailable canonical namespace schema."""
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def _normalized(sql):
    if not isinstance(sql, str):
        return ''
    parts = re.split(r"('(?:[^']|'')*')", sql)
    return ''.join(part if index % 2 else re.sub(r'\s+', '', part).lower()
                   for index, part in enumerate(parts))


def _tables(db):
    return {row[0] for row in db.execute("SELECT name FROM main.sqlite_master WHERE type='table'")}


def _columns(db):
    tables = _tables(db)
    return (REQUEST_COLUMN,) + BRIDGE_COLUMNS + tuple(pair for pair in FUTURE_COLUMNS if pair[0] in tables)


def trigger_definitions(request_exceptions=None, *, include_owner_admissions=False):
    """Build fixed-ID triggers; the host supplies its class-aware payload exception as SQL data."""
    exceptions = {'INSERT': '0', 'UPDATE': '0'} if request_exceptions is None else request_exceptions
    if (set(exceptions) != {'INSERT', 'UPDATE'}
            or any(not isinstance(value, str) or not value.strip() for value in exceptions.values())):
        raise NamespaceError('invalid_request_policy')
    columns = (REQUEST_COLUMN,) + BRIDGE_COLUMNS + (FUTURE_COLUMNS if include_owner_admissions else ())
    result = {}
    for table, column in columns:
        for event in ('INSERT', 'UPDATE'):
            name = f'{TRIGGER_PREFIX}{table}_{column}_{event.lower()}'
            condition = f'EXISTS (SELECT 1 FROM foreign_ids WHERE id=NEW.{column})'
            if table == 'requests':
                condition += ' AND NOT (' + exceptions[event] + ')'
            result[name] = (f'CREATE TRIGGER {name} BEFORE {event} ON {table} WHEN {condition} '
                            f"BEGIN SELECT RAISE(ROLLBACK, '{CONFLICT}'); END")
    return result


def schema(db, request_exceptions=None):
    """Install or validate in the caller's writer; only deny-all may upgrade to an explicit payload policy."""
    if not db.in_transaction:
        raise NamespaceError('writer_required')
    tables = _tables(db)
    before = db.execute("SELECT type,sql FROM main.sqlite_master WHERE name=?", (FOREIGN_TABLE,)).fetchone()
    fresh = before is None
    if before is not None and (before[0] != 'table' or _normalized(before[1]) != _normalized(FOREIGN_SQL)):
        raise NamespaceError('schema_unavailable')
    future = 'owner_admissions' in tables
    expected = trigger_definitions(request_exceptions, include_owner_admissions=future)
    denied = trigger_definitions(include_owner_admissions=future)
    actual = dict(db.execute("SELECT name,sql FROM main.sqlite_master WHERE type='trigger' "
                             'AND substr(name,1,?)=?', (len(TRIGGER_PREFIX), TRIGGER_PREFIX)))
    if set(actual) - set(expected):
        raise NamespaceError('schema_unavailable')
    if db.execute("SELECT 1 FROM main.sqlite_master WHERE type='trigger' AND tbl_name=? LIMIT 1",
                  (FOREIGN_TABLE,)).fetchone():
        raise NamespaceError('schema_unavailable')
    changes = []
    future_names = {name for name in expected if name.startswith(TRIGGER_PREFIX + 'owner_admissions_')}
    future_new = future_names and not (future_names & actual.keys())
    for name, statement in expected.items():
        old = actual.get(name)
        if old is None:
            if not fresh and not (future_new and name in future_names):
                raise NamespaceError('schema_unavailable')
            changes.append(statement)
        elif _normalized(old) != _normalized(statement):
            if _normalized(old) != _normalized(denied[name]):
                raise NamespaceError('schema_unavailable')
            changes.extend(('DROP TRIGGER ' + name, statement))
    if fresh:
        db.execute(FOREIGN_SQL)
    for statement in changes:
        db.execute(statement)


class Namespace:
    """Explicitly bootstrapped same-connection namespace; reads never invent an empty answer."""
    def __init__(self, db, lock):
        self.db, self.lock = db, lock

    def foreign_class(self, ident):
        """One indexed ownership read; absence is distinct from a failed query."""
        with self.lock:
            row = self.db.execute('SELECT class FROM main.foreign_ids WHERE id=?', (ident,)).fetchone()
            return row[0] if row is not None else None

    def lookup(self, ids):
        """Read fixed memberships in bounded batches, preserving SQLite's left-column affinities."""
        with self.lock:
            columns = _columns(self.db)
            values, out = tuple(ids), {}
            flags = ','.join(f'EXISTS (SELECT 1 FROM main.{table} AS found '
                             f'WHERE found.{column}=wanted.key)' for table, column in columns)
            for start in range(0, len(values), LOOKUP_BATCH):
                batch = values[start:start + LOOKUP_BATCH]
                parameters = tuple(value for number, ident in enumerate(batch) for value in (number, ident))
                query = ('WITH wanted(position,key) AS (VALUES ' + ','.join('(?,?)' for _ in batch)
                         + ') SELECT position,(SELECT class FROM main.foreign_ids WHERE id=wanted.key),'
                         + flags + ' FROM wanted ORDER BY position')
                for row in self.db.execute(query, parameters):
                    out[batch[row[0]]] = {'class': row[1], 'tables': frozenset(
                        table for (table, _), present in zip(columns, row[2:]) if present)}
            return out

    def _reserve(self, ident, category, *, backfill=False):
        old = self.db.execute('SELECT class FROM main.foreign_ids WHERE id=?', (ident,)).fetchone()
        if old is not None:
            if old[0] != category:
                raise NamespaceError('class_conflict')
            return False  # Recognize the same class before inspecting its own shared request payload.
        columns = _columns(self.db)
        if backfill:
            columns = tuple(pair for pair in columns if pair != REQUEST_COLUMN)
        conflict = ' UNION ALL '.join(f'SELECT 1 FROM main.{table} WHERE {column}=?'
                                      for table, column in columns)
        if self.db.execute(conflict + ' LIMIT 1', (ident,) * len(columns)).fetchone():
            raise NamespaceError('namespace_conflict')
        self.db.execute('INSERT INTO main.foreign_ids VALUES (?,?)', (ident, category))
        return True

    def reserve(self, ident, category='attachment'):
        """Commit before the host admission starts; no failed later host write can remove this ID."""
        if category != 'attachment':
            raise NamespaceError('invalid_class')
        with self.lock:
            if self.db.in_transaction:
                raise NamespaceError('transaction_active')
            self.db.execute('BEGIN IMMEDIATE')
            try:
                changed = self._reserve(ident, category)
                self.db.commit()
                return changed
            except BaseException:
                self.db.rollback()
                raise

    def backfill(self, ids):
        """Reserve proved attachment IDs in the caller's writer, allowing their existing payloads."""
        with self.lock:
            if not self.db.in_transaction:
                raise NamespaceError('writer_required')
            return sum(self._reserve(ident, 'attachment', backfill=True) for ident in ids)
