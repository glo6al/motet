"""Host-owned protection observations over explicit shared or split views.

The host's facts and the bridge's captured bytes have separate observation
points. Locks order in-process callers; they promise neither a two-file
snapshot nor freshness against another process. No read grants write authority.
"""
from contextlib import closing
from dataclasses import dataclass
from typing import NamedTuple

from duplum.protection import HostProtectionOperation, PayloadRecords
from duplum.storage_views import StorageViews
from attachments_owner_guards import OwnerGuardError, _fallback_payload_state
from attachments_owner_marker import CLEAR, UNCERTAIN, sqlite_payload_state


UNAVAILABLE = 'Owner attachment protection is unavailable.'


@dataclass(frozen=True)
class HostIdFacts:
    position: int
    key: object
    retained_link: bool
    retained_outcome: bool
    alias_present: bool
    verdict: int
    backend: str


class ClassifiedRow(NamedTuple):
    ident: object
    body: object
    verdict: int


class HostProtection(HostProtectionOperation):
    """Canonical host policy; the bridge receives masked results, never SQL."""

    def __init__(self, store, views=None):
        self.store = store
        self.views = store._storage_views if views is None else views
        if (type(self.views) is not StorageViews
                or self.views.host.db is not store.db
                or self.views.host.lock is not store.lock):
            raise OwnerGuardError(UNAVAILABLE)
        if self.views.mode == 'split':
            # Operational binding, not the passive StorageViews constructor.
            with self.views.host.lock:
                with self.views.bridge.lock:
                    if (PayloadRecords(self.views.host.db).encoding()
                            != PayloadRecords(self.views.bridge.db).encoding()):
                        raise OwnerGuardError(UNAVAILABLE)

    def _profile(self):
        if self.store._attachment_guard is not None:
            return sqlite_payload_state, 'sqlite'
        selected = self.store._uninstalled_payload_state
        if selected is not sqlite_payload_state and selected is not _fallback_payload_state:
            raise OwnerGuardError(UNAVAILABLE)
        return selected, 'sqlite' if selected is sqlite_payload_state else 'lexical'

    def _facts(self, key, position=0):
        _, backend = self._profile()
        state = self.store._attachment_reservation_sql('candidate.id')
        guarded = self.store._attachment_guard is not None
        link = ('EXISTS (SELECT 1 FROM owner_attachment_links WHERE owner_request_id=candidate.id)'
                if guarded else '0')
        outcome = ('EXISTS (SELECT 1 FROM owner_attachment_outcomes WHERE owner_request_id=candidate.id)'
                   if guarded else '0')
        query = ('WITH observed AS (SELECT candidate.id,' + state + ' AS verdict,'
                 + link + ' AS retained_link,' + outcome + ' AS retained_outcome,'
                 'EXISTS (SELECT 1 FROM requests WHERE requests.id=candidate.id) AS present '
                 'FROM (SELECT ? AS id) AS candidate) '
                 'SELECT retained_link,retained_outcome,present,verdict,'
                 'CASE WHEN verdict=0 THEN (SELECT data FROM requests '
                 'WHERE requests.id=observed.id) END FROM observed')
        linked, ended, present, verdict, body = self.views.host.db.execute(query, (key,)).fetchone()
        return HostIdFacts(position, key, bool(linked), bool(ended), bool(present), verdict, backend), body

    def classify_request_ids(self, ids):
        """Ordered fact-only observations; consume the input exactly once."""
        with self.views.host.lock:
            return tuple(self._facts(key, position)[0] for position, key in enumerate(ids))

    def _captured(self, cell):
        if (not isinstance(cell, tuple) or len(cell) != 2
                or type(cell[0]) is not int or cell[0] not in range(5)):
            raise OwnerGuardError(UNAVAILABLE)
        physical, raw = cell
        if physical != 1:
            return UNCERTAIN, None
        if not isinstance(raw, bytes):
            raise OwnerGuardError(UNAVAILABLE)
        selected, _ = self._profile()
        expression = selected('captured.body')
        query = ('WITH captured(body) AS (SELECT CAST(? AS TEXT)) '
                 'SELECT ' + expression + ',CASE WHEN ' + expression
                 + '=0 THEN body END FROM captured')
        # Only parameters are classified, on the host's selected backend.
        return self.views.host.db.execute(query, (raw,)).fetchone()

    @staticmethod
    def _result(verdict, body):
        if verdict == CLEAR:
            return 'clear', (body,) if body is not None else None
        return ('uncertain' if verdict == UNCERTAIN else 'conflict'), None

    def point(self, key):
        if self.views.mode == 'shared':
            return self.store._peer_payload(key)
        with self.views.host.lock:
            with self.views.bridge.lock:
                facts, host_body = self._facts(key)
                cell = PayloadRecords(self.views.bridge.db).cell(key)
                # The first read can discover the encoding of a newly created file.
                if (PayloadRecords(self.views.host.db).encoding()
                        != PayloadRecords(self.views.bridge.db).encoding()):
                    raise OwnerGuardError(UNAVAILABLE)
                if facts.alias_present and cell is not None:
                    return 'conflict', None
                if facts.verdict != CLEAR:
                    return self._result(facts.verdict, None)
                if cell is None:
                    return self._result(CLEAR, host_body)
                verdict, body = self._captured(cell)
                return self._result(verdict, body)

    def classified_rows(self, db):
        """Preserve the shared cursor, SQL, evaluation and caller transaction.

        Split inspection masks each physical partition. Its iteration order is
        not a reconstruction of the original shared ROWID order, and does not
        qualify a split fold-back enumerator.
        """
        if db is not self.views.host.db:
            raise OwnerGuardError(UNAVAILABLE)
        if self.views.mode == 'shared':
            selected, _ = self._profile()
            expression = selected('requests.data')
            query = ('SELECT id,CASE WHEN (' + expression + ')=0 THEN data END,('
                     + expression + ') FROM requests')
            return db.execute(query)
        with self.views.host.lock:
            with self.views.bridge.lock:
                selected, _ = self._profile()
                expression = selected('requests.data')
                query = ('SELECT id,CASE WHEN (' + expression + ')=0 THEN data END,('
                         + expression + ') FROM requests')
                host_rows = db.execute(query).fetchall()
                host = {key: (body, verdict) for key, body, verdict in host_rows if key is not None}
                with closing(PayloadRecords(self.views.bridge.db).cells()) as cells:
                    if (PayloadRecords(self.views.host.db).encoding()
                            != PayloadRecords(self.views.bridge.db).encoding()):
                        raise OwnerGuardError(UNAVAILABLE)
                    rows = []
                    for key, physical, raw in cells:
                        if key is not None and key in host:
                            raise OwnerGuardError(UNAVAILABLE)
                        verdict, body = self._captured((physical, raw))
                        rows.append(ClassifiedRow(key, body, verdict))
                rows.extend(ClassifiedRow(*row) for row in host_rows)
                return rows
