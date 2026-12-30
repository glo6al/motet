"""Permanent attachment and host IDs beside bridge records, before storage is split."""
import re
import sqlite3

from duplum.delivery_records import DeliveryRecords
from duplum.joint_records import JointRecords
from duplum.namespace_records import NamespaceOperations


FOREIGN_TABLE = 'foreign_ids'
FOREIGN_SQL = 'CREATE TABLE foreign_ids (id TEXT PRIMARY KEY NOT NULL, class TEXT NOT NULL)'
HISTORICAL_SQL = ('CREATE TABLE owner_historical_bindings '
                  '(id TEXT PRIMARY KEY NOT NULL, record TEXT NOT NULL)')
TRIGGER_PREFIX = 'duplum_foreign_ids_'
HISTORICAL_BINDING_COLUMN = ('owner_historical_bindings', 'id')
BRIDGE_COLUMNS = (
    ('peer_requests', 'transport_id'), ('shared_bridge_requests', 'transport_id'),
    ('peer_execution', 'request_id'), ('peer_execution_events', 'request_id'),
    ('peer_reply_admissions', 'request_id'),
)
REQUEST_COLUMN = ('requests', 'id')
FUTURE_COLUMNS = (('owner_admissions', 'id'),)
CONFLICT = 'owner request storage protection conflict'
LOOKUP_BATCH = 64
HOST_CLASSES = ('control', 'managed')     # IDs the host reserves before writing (5c0, dormant). An unsent ask
# never reserves: its ID is the one its retry later sends as a bridge delivery, which a reservation would refuse.
CLASSES = ('attachment',) + HOST_CLASSES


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
    return {row[0] for row in NamespaceOperations(db).tables()}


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



def new_binding_trigger_definitions():
    """The prepared file's new historical-binding namespace guards only."""
    table, column = HISTORICAL_BINDING_COLUMN
    return {
        f'{TRIGGER_PREFIX}{table}_{column}_{event.lower()}':
        (f'CREATE TRIGGER {TRIGGER_PREFIX}{table}_{column}_{event.lower()} BEFORE {event} ON {table} '
         f'WHEN EXISTS (SELECT 1 FROM foreign_ids WHERE id=NEW.{column}) '
         f"BEGIN SELECT RAISE(ROLLBACK, '{CONFLICT}'); END")
        for event in ('INSERT', 'UPDATE')
    }


NEW_BINDING_TRIGGERS = new_binding_trigger_definitions()


def schema(db, request_exceptions=None):
    """Install or validate in the caller's writer; only deny-all may upgrade to an explicit payload policy."""
    if not NamespaceOperations(db).transaction_active():
        raise NamespaceError('writer_required')
    tables = _tables(db)
    before = NamespaceOperations(db).schema_object(FOREIGN_TABLE).fetchone()
    fresh = before is None
    if before is not None and (before[0] != 'table' or _normalized(before[1]) != _normalized(FOREIGN_SQL)):
        raise NamespaceError('schema_unavailable')
    future = 'owner_admissions' in tables
    expected = trigger_definitions(request_exceptions, include_owner_admissions=future)
    denied = trigger_definitions(include_owner_admissions=future)
    actual = dict(NamespaceOperations(db).schema_triggers(TRIGGER_PREFIX))
    if set(actual) - set(expected):
        raise NamespaceError('schema_unavailable')
    if NamespaceOperations(db).foreign_triggers(FOREIGN_TABLE).fetchone():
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
        NamespaceOperations(db).create_foreign_table()
    for statement in changes:
        NamespaceOperations(db).install_trigger_change(statement)


def _ends_by_call(db):
    """True where Connection.commit() and rollback() end the transaction the namespace begins: the legacy
    transaction control, the only one before Python 3.12 and the default since. Under autocommit=True both do
    nothing; under autocommit=False a transaction is always open, so the namespace never begins its own."""
    return getattr(db, 'autocommit', None) is not True


class Namespace:
    """Explicitly bootstrapped same-connection namespace; reads never invent an empty answer."""
    def __init__(self, db, lock):
        self.db, self.lock = db, lock

    def foreign_class(self, ident):
        """One indexed ownership read; absence is distinct from a failed query."""
        lock = self.lock
        with lock:
            return DeliveryRecords(self.db, lock).foreign_class(ident)

    def lookup(self, ids):
        """Read fixed memberships in bounded batches, preserving SQLite's left-column affinities."""
        with self.lock:
            return JointRecords(self.db).namespace_membership(ids)

    def delivery_membership(self, ids):
        """Delivery facts only; host provenance is not a blanket refusal policy."""
        with self.lock:
            return DeliveryRecords(self.db, self.lock).delivery_membership(ids)

    def _reserve(self, ident, category, *, backfill=False):
        old = NamespaceOperations(self.db).existing_class(ident).fetchone()
        if old is not None:
            if old[0] != category:
                raise NamespaceError('class_conflict')
            return False  # Recognize the same class before inspecting its own shared request payload.
        columns = _columns(self.db)
        if backfill:
            columns = tuple(pair for pair in columns if pair != REQUEST_COLUMN)
        if NamespaceOperations(self.db).conflict(ident, columns).fetchone():
            raise NamespaceError('namespace_conflict')
        NamespaceOperations(self.db).insert_foreign(ident, category)
        return True

    def reserve(self, ident, category='attachment'):
        """Commit before the host admission starts; no failed later host write can remove this ID. An attachment
        or a host class (control, managed): the same class again is idempotent, another class refuses."""
        if category not in CLASSES:
            raise NamespaceError('invalid_class')
        if category != 'attachment' and not _ends_by_call(self.db):
            raise NamespaceError('unavailable')            # its commit would not make the reservation durable
        with self.lock:
            if NamespaceOperations(self.db).transaction_active():
                raise NamespaceError('transaction_active')
            NamespaceOperations(self.db).begin_reservation()
            try:
                changed = self._reserve(ident, category)
                NamespaceOperations(self.db).commit_reservation()
                return changed
            except BaseException:
                NamespaceOperations(self.db).rollback_reservation()
                raise

    def host_id_status(self, ident):
        """What the host may do with an ID, read before its own write, true of one moment: 'free' only where a
        reservation of any class would succeed; 'delivery' where a row a reservation refuses already has it (a
        request, a bridge delivery, or an owner admission, accepted or refused); 'reserved:<class>' where it is
        reserved, which is what the bridge's triggers refuse. Both facts come from one snapshot: without the
        caller's own transaction, the read takes the namespace's reservation transaction, so no other connection
        commits between them. A read that fails, or finds the file busy, raises unavailable and never answers
        'free'. IDs are compared exactly as stored, with no case or form folding: the host passes them as it stores
        them.

        The connection is left exactly as it was found. A connection whose commit() and rollback() do nothing
        (Python's autocommit=True) is refused with unavailable before any statement, since its own transaction
        could not be ended. A caller's open transaction is used and left open. This relies on the DELETE journal
        mode the bridge's storage requires (storage._delete_mode): there a caller's open transaction holds a shared
        lock that keeps every other commit out, so its view is current. Under WAL, a caller's older snapshot could
        still say 'free'."""
        if type(ident) is not str or not ident:
            raise NamespaceError('invalid_id')
        with self.lock:
            operations = NamespaceOperations(self.db)
            try:
                if not _ends_by_call(self.db):             # before any statement: nothing to leave behind
                    raise NamespaceError('unavailable')
                own = not operations.transaction_active()
                if own:
                    operations.begin_reservation()
                try:
                    old = operations.existing_class(ident).fetchone()
                    taken = old is None and operations.conflict(ident, _columns(self.db)).fetchone() is not None
                finally:
                    if own:
                        operations.rollback_reservation()
            except sqlite3.Error:
                raise NamespaceError('unavailable') from None
            return 'reserved:' + old[0] if old is not None else 'delivery' if taken else 'free'

    def backfill(self, ids):
        """Reserve proved attachment IDs in the caller's writer, allowing their existing payloads."""
        with self.lock:
            if not NamespaceOperations(self.db).transaction_active():
                raise NamespaceError('writer_required')
            return sum(self._reserve(ident, 'attachment', backfill=True) for ident in ids)
