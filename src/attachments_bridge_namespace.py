"""Host-side composition of the bridge's permanent attachment ID reservations."""
import sqlite3
from contextlib import nullcontext

import _duplum_path
from duplum import namespace, peer_lifecycle
from attachments_owner_guards import LINKS, OUTCOMES
from attachments_owner_marker import CLEAR, MARKER, sqlite_payload_state


def request_policy(db, payload_state=sqlite_payload_state):
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not {LINKS, OUTCOMES} <= tables:
        return None
    retained = (f'EXISTS (SELECT 1 FROM {LINKS} WHERE owner_request_id=NEW.id) '
                f'AND EXISTS (SELECT 1 FROM {OUTCOMES} WHERE owner_request_id=NEW.id)')
    # The existing installed guard independently requires its exact physical permit.
    # Retained identity owns an UPDATE even when an offline repair quarantines its body.
    return {'INSERT': f'({retained} AND {payload_state("NEW.data")}={MARKER})',
            'UPDATE': f'(OLD.rowid=NEW.rowid AND OLD.id=NEW.id AND {retained})'}


def bootstrap(db, lock, *, payload_state=sqlite_payload_state, protected_payloads=False):
    """Run inside the existing startup/schema writer; never commit a caller's transaction."""
    namespace.schema(db, request_exceptions=request_policy(db, payload_state))
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    ids = set()
    for table in (LINKS, OUTCOMES):
        if table in tables:
            ids.update(row[0] for row in db.execute(
                f'SELECT owner_request_id FROM {table} WHERE owner_request_id IS NOT NULL'))
    if protected_payloads:
        ids.update(row[0] for row in db.execute(
            f'SELECT id FROM requests WHERE id IS NOT NULL AND {payload_state("data")}<>{CLEAR}'))
    # Admission owns agent rows even when their body is uncertain. Protective
    # quarantine is not authority to adopt them as attachment requests.
    ids = tuple(ident for ident in ids if not peer_lifecycle.has_admission(db, ident))
    reservations = namespace.Namespace(db, lock if lock is not None else nullcontext())
    memberships = reservations.lookup(ids)
    # A contradictory legacy record stays quarantined by the existing guard;
    # it cannot establish attachment ownership of a bridge-column identity.
    ids = (ident for ident in ids if not memberships[ident]['tables'] - {'requests'})
    return reservations.backfill(ids)


def reserve(ledger, owner_id):
    """Commit the prefix; retain a lost acknowledgement for the admission caller."""
    directory = ledger.directory
    before = directory.epoch()
    existed = ledger.namespace.foreign_class(owner_id) is not None
    acknowledgement_error = None
    try:
        ledger.namespace.reserve(owner_id, 'attachment')
    except (sqlite3.Error, OSError) as error:
        # A lost acknowledgement can follow a durable namespace commit. Resolve
        # that exact class before continuing; an unreadable result is not absence.
        if ledger.db.in_transaction:
            ledger.db.rollback()
        try:
            found = ledger.namespace.lookup((owner_id,))[owner_id]
        except BaseException:
            directory.abandon()
            raise
        if found['class'] != 'attachment':
            directory.abandon()
            raise
        acknowledgement_error = error
    directory.rebase_namespace(before, directory.epoch(), 0 if existed else 1)
    return acknowledgement_error


def bridge_tables(ledger, ids):
    return ledger.namespace.lookup(ids)


def ordinary_history(ledger, limit, payload_state=None):
    """Apply peer-admission exclusion before the original ordinary-history limit."""
    body = 'data' if payload_state is None else f'CASE WHEN {payload_state("data")}={CLEAR} THEN data END'
    after = None
    rows = []
    while len(rows) < limit:
        suffix = '' if after is None else ' AND r.rowid>?'
        parameters = (64,) if after is None else (after, 64)
        keys = ledger.db.execute(
            f'SELECT r.rowid,r.id FROM requests r WHERE '
            f'NOT EXISTS (SELECT 1 FROM {LINKS} l WHERE l.owner_request_id=r.id) '
            f'AND NOT EXISTS (SELECT 1 FROM {OUTCOMES} o WHERE o.owner_request_id=r.id)'
            + suffix + ' ORDER BY r.rowid LIMIT ?', parameters).fetchall()
        if not keys:
            break
        memberships = bridge_tables(ledger, (ident for _, ident in keys))
        selected = [rowid for rowid, ident in keys
                    if not memberships[ident]['tables'] & {'peer_requests', 'shared_bridge_requests'}]
        selected = selected[:limit - len(rows)]
        if selected:
            marks = ','.join('?' for _ in selected)
            rows.extend(ledger.db.execute('SELECT id,' + body + ' FROM requests WHERE rowid IN ('
                                          + marks + ') ORDER BY rowid', selected).fetchall())
        after = keys[-1][0]
    return rows
