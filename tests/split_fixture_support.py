"""Unused fixture helpers for the later split switch; no product imports these."""
from contextlib import contextmanager
import copy
import json
from types import SimpleNamespace
from unittest.mock import patch

from duplum import owner_protocol, peer_lifecycle, peer_progress, row_classifier
from attachments_owner_marker import sqlite_payload_state


def _tables(db):
    return {item[0] for item in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _proven_bridge(db, ident):
    tables = _tables(db)
    if ('owner_admissions' in tables and db.execute('SELECT 1 FROM owner_admissions WHERE id=?', (ident,)).fetchone()
            or 'owner_historical_bindings' in tables and db.execute('SELECT 1 FROM owner_historical_bindings WHERE id=?', (ident,)).fetchone()):
        return True
    return bool({'shared_bridge_requests', 'peer_requests'} <= tables
                and peer_lifecycle.exact_admission(db, ident) is not None)


def split_partition(h, d):
    """Partition a fixture copy by the real classifier; never infer permission.

    The fixture already owns both locks and connections. This helper writes
    only requests and does not admit, retire, settle, clean up or change ledgers.
    A malformed row raises before either file is changed.
    """
    if h.in_transaction or d.in_transaction:
        raise AssertionError('Partition requires two idle fixture files.')
    snapshots = [db.execute('SELECT id,data FROM requests').fetchall() for db in (h, d)]
    desired = ({}, {})
    for db, rows in zip((h, d), snapshots):
        for ident, raw in rows:
            if _proven_bridge(d, ident):
                side = 1
            else:
                state = db.execute('SELECT ' + sqlite_payload_state('data')
                                   + ' FROM requests WHERE id=?', (ident,)).fetchone()[0]
                answer = row_classifier.classify_row(ident, raw, payload_state=state)
                if answer.kind == 'refuse':
                    raise AssertionError('Partition could not classify a fixture row: ' + str(answer.reason))
                side = 0 if answer.kind in ('attachment', 'legacy', 'unsent') else 1
            previous = desired[side].get(ident)
            if previous is not None and previous != raw:
                raise AssertionError('Fixture copies differ before partition.')
            desired[side][ident] = raw
    for db, rows in zip((h, d), desired):
        with db:
            db.execute('DELETE FROM requests')
            db.executemany('INSERT INTO requests VALUES (?,?)', rows.items())


def committed_row(f, request_id):
    """Read a committed fixture row from its owning file via a new connection."""
    import sqlite3
    from contextlib import closing
    views = f.views
    side = views.bridge if _proven_bridge(views.bridge.db, request_id) else views.host
    filename = side.db.execute('PRAGMA database_list').fetchone()[2]
    if not filename:
        raise AssertionError('Committed-row proof requires a real fixture file.')
    with closing(sqlite3.connect(filename, timeout=.05)) as reader:
        found = reader.execute('SELECT data FROM requests WHERE id=?', (request_id,)).fetchone()
    return None if found is None else json.loads(found[0])


def admit_fixture_owner_row(f, row):
    """Use real admission, without copying an accepted row into H."""
    identity = owner_protocol.Identity(copy.deepcopy(row))
    bridge = owner_protocol.BridgeAdmissions(f.views.bridge.db, f.views.bridge.lock)
    result = bridge.admit(identity, now=getattr(f, 'now', identity.created))
    if result['outcome'] != 'accepted':
        raise AssertionError('The fixture owner admission was not accepted.')
    return identity


@contextmanager
def progress_entry_probe(f):
    """The real progress implementation runs, with an outer-D-writer pin."""
    old = peer_progress._store_observation
    calls = []
    def checked(store, row, observation=None):
        if not f.views.bridge.db.in_transaction:
            raise AssertionError('Split progress entered without its outer D writer.')
        if f.views.host.db.in_transaction:
            raise AssertionError('Split progress entered with an H transaction.')
        calls.append((row['request_id'], observation))
        return old(store, row, observation)
    with patch.object(peer_progress, '_store_observation', side_effect=checked):
        yield calls
