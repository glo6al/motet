"""Request ownership selected only by explicitly split storage views.

Host protection remains a typed host operation. Bodies come only from its
masked observations. The host lock precedes the bridge lock; a participant
never owns its caller's transaction. No in-process lock excludes another
process, and these observations are not a two-file SQLite snapshot.
"""
from contextlib import contextmanager, nullcontext
import copy
import json
import sqlite3

from duplum import historical_binding, owner_protocol, peer_lifecycle, peer_progress, row_classifier
from duplum.delivery_records import DeliveryRecords
from duplum.host import REQUEST_LAYOUT_UNAVAILABLE
from duplum.namespace import Namespace
from duplum.owner_records import OwnerOperations
from duplum.protection import HostProtectionOperation
from duplum.storage_views import StorageViews


_MESSAGE = REQUEST_LAYOUT_UNAVAILABLE
_ENCODINGS = {'UTF-8': 'utf-8', 'UTF-16le': 'utf-16-le', 'UTF-16be': 'utf-16-be'}


def _unavailable(error):
    """Keep transient database failures in their existing retry category."""
    if isinstance(error, sqlite3.Error) and not (
            isinstance(error, sqlite3.OperationalError) and str(error).startswith('no such table:')):
        raise error
    raise SplitNotReady() from None


class SplitNotReady(ValueError):
    """Fixed internal unavailable result; this entry supplies no UI wording."""
    status = 503

    def __init__(self):
        super().__init__(_MESSAGE)


class _ProgressReservation:
    """Finite bridge progress adapter inside an already ordered write region."""
    def __init__(self, requests):
        self.requests = requests

    def host_scope(self):
        return nullcontext()

    def reserved(self, ident):
        return self.requests._reserved(ident)


class _ProgressStore:
    def __init__(self, requests):
        self.db = requests.views.bridge.db
        self.lock = requests.views.bridge.lock
        self.reservation = _ProgressReservation(requests)


class SplitRequestStore:
    def __init__(self, views, host_protection):
        if (type(views) is not StorageViews or views.mode != 'split'
                or not isinstance(host_protection, HostProtectionOperation)
                or getattr(host_protection, 'views', None) is not views
                or not callable(getattr(host_protection, 'classify_request_ids', None))):
            raise SplitNotReady()
        self.views = views
        self.protection = host_protection
        self.namespace = Namespace(views.bridge.db, views.bridge.lock)
        self.progress = _ProgressStore(self)
        self._unreadable_peer_rows = 0

    @contextmanager
    def _held(self, nonblocking=False):
        h, d = self.views.host.lock, self.views.bridge.lock
        first = h.acquire(blocking=not nonblocking)
        if not first:
            yield False
            return
        try:
            second = d.acquire(blocking=not nonblocking)
            if not second:
                yield False
                return
            try:
                yield True
            finally:
                d.release()
        finally:
            h.release()

    def _facts(self, ident):
        facts = tuple(self.protection.classify_request_ids((ident,)))
        if len(facts) != 1 or facts[0].key != ident or facts[0].position != 0:
            raise SplitNotReady()
        fact = facts[0]
        if type(fact.verdict) is not int or fact.verdict not in (0, 1, 2):
            raise SplitNotReady()
        return fact

    def _reserved(self, ident):
        fact = self._facts(ident)
        return bool(fact.retained_link or fact.retained_outcome or fact.verdict != 0
                    or self.namespace.foreign_class(ident) is not None)

    def _snapshot(self):
        host = {item[0] for item in OwnerOperations(self.views.host.db).request_ids()}
        bridge = {item[0] for item in OwnerOperations(self.views.bridge.db).request_ids()}
        if host & bridge or any(type(ident) is not str or not ident for ident in host | bridge):
            raise SplitNotReady()
        values = {}
        for ident, body, verdict in self.protection.classified_rows(self.views.host.db):
            if ident in values or ident not in host | bridge:
                raise SplitNotReady()
            if type(verdict) is not int or verdict not in (0, 1, 2):
                raise SplitNotReady()
            values[ident] = (body, verdict)
        if set(values) != host | bridge:
            raise SplitNotReady()
        return host, bridge, values

    def _snapshot_one(self, ident):
        """Observe only this ID through the canonical masked point read.

        This is not a two-file transaction snapshot. The caller holds H then
        D, and the host operation classifies the exact body it returns.
        """
        host = {ident} if OwnerOperations(self.views.host.db).request_exists(ident).fetchone() else set()
        bridge = {ident} if OwnerOperations(self.views.bridge.db).request_exists(ident).fetchone() else set()
        if host & bridge:
            raise SplitNotReady()
        status, body = self.protection.point(ident)
        if status not in ('clear', 'uncertain', 'conflict'):
            raise SplitNotReady()
        if body is not None and (status != 'clear' or type(body) is not tuple
                                 or len(body) != 1 or type(body[0]) is not str):
            raise SplitNotReady()
        values = {}
        if host or bridge:
            if status == 'clear' and body is None:
                raise SplitNotReady()
            values[ident] = (body[0] if body is not None else None,
                             {'clear': 0, 'uncertain': 2, 'conflict': 1}[status])
        return host, bridge, values

    def _historical(self, ident):
        found = OwnerOperations(self.views.bridge.db).historical_binding(ident).fetchone()
        if found is None:
            return None
        value = json.loads(found[0])
        if not historical_binding.is_canonical(ident, value):
            raise SplitNotReady()
        return value

    def _provenance(self, ident, row, snapshot):
        if type(ident) is not str or type(row) is not dict or row.get('request_id') != ident:
            return 'refuse'
        host, bridge, bodies = snapshot
        facts = self._facts(ident)
        if ident in bridge and bodies[ident][1] != 0:
            return 'refuse'
        foreign = self.namespace.foreign_class(ident)
        binding = OwnerOperations(self.views.bridge.db).binding(ident).fetchone()
        historical = self._historical(ident)
        admission = peer_lifecycle.exact_admission(self.views.bridge.db, ident)
        if sum(item is not None for item in (binding, historical, admission)) > 1:
            return 'refuse'
        if binding is not None or historical is not None or admission is not None:
            if ident in host or facts.retained_link or facts.retained_outcome or facts.verdict != 0 or foreign is not None:
                return 'refuse'
        if binding is not None:
            digest, outcome, at, rev = binding
            owner_protocol._key((ident, digest))
            if (outcome != 'accepted' or not owner_protocol._timestamp(at)
                    or type(rev) is not int or not 1 <= rev <= 9223372036854775807):
                return 'refuse'
            if ident in bridge:
                original = OwnerOperations(self.views.bridge.db).identity_blob(ident).fetchone()
                if original is None:
                    return 'refuse'
                identity = owner_protocol.Identity.load(json.loads(original[0]))
                if identity.id != ident or identity.digest != digest:
                    return 'refuse'
            return 'bridge-owner'
        if historical is not None:
            if ident in bridge:
                raw = OwnerOperations(self.views.bridge.db).request_text(ident).fetchone()
                if raw is None or raw[0] != historical['stored_text']:
                    return 'refuse'
            return 'bridge-historical'
        if admission is not None:
            target, created, launched, version = admission
            if (type(target) is not str or not target or not owner_protocol._timestamp(created)
                    or launched is not None and not owner_protocol._timestamp(launched)
                    or type(version) is not int or version not in (1, 2)):
                return 'refuse'
            return 'bridge-peer'
        if facts.retained_link or facts.retained_outcome or foreign is not None:
            return 'host'
        if ident not in host or not facts.alias_present:
            return 'refuse'
        body, verdict = bodies[ident]
        answer = row_classifier.classify_row(ident, body, payload_state=verdict)
        if answer.kind in ('attachment', 'legacy', 'unsent'):
            return 'host'
        return 'refuse'

    def owner(self, request_id, row):
        with self.views.host.lock, self.views.bridge.lock:
            try:
                return self._provenance(request_id, row, self._snapshot())
            except Exception as error:
                _unavailable(error)

    def rows(self, *, nonblocking=False):
        if type(nonblocking) is not bool:
            raise SplitNotReady()
        if nonblocking:
            with self._held(True) as acquired:
                return self._read_rows() if acquired else False
        with self.views.host.lock, self.views.bridge.lock:
            return self._read_rows()

    def _read_rows(self):
        try:
            snapshot = self._snapshot()
            host, bridge, bodies = snapshot
            result = []
            for ident in sorted(host | bridge):
                body, verdict = bodies[ident]
                if ident in host and verdict == 1:
                    continue
                peer = ident in bridge and self._skippable_peer(ident)
                try:
                    if verdict != 0 or type(body) is not str:
                        raise ValueError()
                    row = json.loads(body)
                    if type(row) is not dict or row.get('request_id') != ident:
                        raise ValueError()
                except (ValueError, TypeError, UnicodeError, RecursionError):
                    if not peer:
                        raise
                    self._unreadable_peer_rows += 1
                    continue
                # Database and host-protection failures remain availability
                # failures; only this proven peer's bad payload is skipped.
                owner = self._provenance(ident, row, snapshot)
                if owner == 'refuse' or ident in host and owner != 'host' or ident in bridge and owner == 'host':
                    if peer:
                        self._unreadable_peer_rows += 1
                        continue
                    raise SplitNotReady()
                if owner == 'bridge-owner':
                    binding = OwnerOperations(self.views.bridge.db).binding(ident).fetchone()
                    owner_protocol._validate_row_in(self.views.bridge.db, ident, binding[0], row)
                if owner == 'bridge-peer':
                    admission = peer_lifecycle.exact_admission(self.views.bridge.db, ident)
                    if row_classifier.classify_row(ident, body, payload_state=verdict, admission=admission).kind != 'peer':
                        self._unreadable_peer_rows += 1
                        continue
                result.append(row)
            return result
        except Exception as error:
            _unavailable(error)

    def _skippable_peer(self, ident):
        """A corrupt peer body cannot erase another kind of retained authority."""
        db = self.views.bridge.db
        if (OwnerOperations(db).binding(ident).fetchone() is not None
                or OwnerOperations(db).historical_binding(ident).fetchone() is not None
                or peer_lifecycle.exact_admission(db, ident) is None):
            return False
        return not self._reserved(ident)

    def _payload(self, row, *, compact=False):
        try:
            payload = owner_protocol._json(row) if compact else json.dumps(row, allow_nan=False)
        except (TypeError, ValueError, OverflowError, RecursionError, UnicodeError):
            return None
        try:
            h_encoding = OwnerOperations(self.views.host.db).encoding().fetchone()[0]
            d_encoding = OwnerOperations(self.views.bridge.db).encoding().fetchone()[0]
            if h_encoding != d_encoding:
                raise SplitNotReady()
            verdict, captured = self.protection._captured((1, payload.encode(_ENCODINGS[h_encoding])))
            if verdict != 0 or captured != payload:
                return None
            return payload
        except Exception as error:
            _unavailable(error)

    def write_in(self, row, *, observations=(), hold_observed=False):
        # Ownership does not prove acquisition history. The routed Claude
        # parents enter reservation.host_scope (H) before their D region;
        # _Requests.write_in/put preserve that parent, and save takes H then D.
        # The exact caller and parent census pins those entrances separately.
        if not self.views.host.lock._is_owned() or not self.views.bridge.lock._is_owned():
            raise SplitNotReady()
        with self.views.host.lock, self.views.bridge.lock:
            if (OwnerOperations(self.views.host.db).transaction_active()
                    or not OwnerOperations(self.views.bridge.db).transaction_active()):
                raise SplitNotReady()
            payload = self._payload(row)
            if payload is None:
                return 'refused'
            ident = row.get('request_id') if type(row) is dict else None
            if (OwnerOperations(self.views.host.db).request_exists(ident).fetchone()
                    and OwnerOperations(self.views.bridge.db).request_exists(ident).fetchone()):
                return 'refused'
            try:
                snapshot = self._snapshot_one(ident)
                owner = self._provenance(ident, row, snapshot)
            except Exception as error:
                _unavailable(error)
            if owner in ('host', 'refuse'):
                return 'refused'
            db = self.views.bridge.db
            if owner == 'bridge-historical':
                if (ident in snapshot[1] and owner_protocol._json(json.loads(payload))
                        == owner_protocol._json(json.loads(snapshot[2][ident][0]))):
                    return 'unchanged'
                return 'not_saved'
            retained = OwnerOperations(db).request_exists(ident).fetchone() is not None
            value = copy.deepcopy(row)
            if retained:
                previous_body = snapshot[2][ident][0]
                previous_row = json.loads(previous_body)
                accepted = previous_row.get('codex_accepted_at')
                if (previous_row.get('agent') == value.get('agent')
                        and previous_row.get('question') == value.get('question')
                        and owner_protocol._timestamp(accepted) and accepted > 0):
                    value['codex_accepted_at'] = accepted
            if owner == 'bridge-owner':
                if not retained:
                    return 'pruned'
                if self._payload(value, compact=True) is None:
                    return 'refused'
                binding = OwnerOperations(db).binding(ident).fetchone()
                try:
                    owner_protocol._validate_row_in(db, ident, binding[0], value)
                except owner_protocol.RecordError:
                    return 'refused'
                if owner_protocol._json(value) == owner_protocol._json(previous_row):
                    row.clear()
                    row.update(value)
                    return 'saved'
                owner_protocol.save_in(db, ident, binding[0], value)
                row.clear()
                row.update(value)
                return 'saved'
            if not retained:
                return 'pruned'
            admission = peer_lifecycle.exact_admission(db, ident)
            if row_classifier.classify_row(ident, payload, payload_state=0, admission=admission).kind != 'peer':
                return 'refused'
            previous = peer_lifecycle.get(db, ident)
            if (value.get('runtime') == 'codex' and previous
                    and previous['evidence'].get('codex_retention_hold') == peer_lifecycle.CODEX_RETENTION_HOLD):
                return 'not_saved'
            peer_lifecycle.project_terminal(db, ident, dict(value))
            peer_lifecycle.reconcile(db, value, hold_observed=hold_observed)
            peer_lifecycle.project_terminal(db, ident, value)
            payload = self._payload(value)
            if (payload is None
                    or row_classifier.classify_row(ident, payload, payload_state=0, admission=admission).kind != 'peer'):
                raise SplitNotReady()
            DeliveryRecords(db, self.views.bridge.lock).replace_request(ident, payload)
            if value.get('bridge_version') == 2:
                peer_progress.ensure(self.progress, value)
                for observation in observations:
                    peer_progress.observe(self.progress, value, observation)
            row.clear()
            row.update(value)
            return 'saved'

    def save(self, row, *, observations=(), hold_observed=False):
        with self.views.host.lock, self.views.bridge.lock:
            if (OwnerOperations(self.views.host.db).transaction_active()
                    or OwnerOperations(self.views.bridge.db).transaction_active()):
                raise SplitNotReady()
            operations = OwnerOperations(self.views.bridge.db)
            try:
                operations.begin_transaction(True)
                result = self.write_in(row, observations=observations, hold_observed=hold_observed)
                operations.commit_transaction()
                return result
            except BaseException:
                operations.rollback_transaction()
                raise
