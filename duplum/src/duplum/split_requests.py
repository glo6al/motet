"""Request ownership selected only by explicitly split storage views.

Host protection remains a typed host operation. Bodies come only from its
masked observations. The host lock precedes the bridge lock; a participant
never owns its caller's transaction. No in-process lock excludes another
process, and these observations are not a two-file SQLite snapshot.
The host selects retention only in explicit split mode.
"""
from contextlib import contextmanager, nullcontext
import copy
import json
import sqlite3
import sys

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
        self._retention_damage_reported = False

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

    def _retention_one(self, ident):
        """Read current masked bytes; input copies never authorize a deletion."""
        snapshot = self._snapshot_one(ident)
        host, bridge, bodies = snapshot
        if not host and not bridge:
            return None
        body, verdict = bodies[ident]
        if ident in host and verdict != 0:
            return 'host', None
        if verdict != 0 or type(body) is not str:
            raise SplitNotReady()
        row = json.loads(body)
        owner = self._provenance(ident, row, snapshot)
        if (owner == 'refuse' or ident in host and owner != 'host'
                or ident in bridge and owner == 'host'):
            raise SplitNotReady()
        if owner == 'bridge-owner':
            binding = OwnerOperations(self.views.bridge.db).binding(ident).fetchone()
            owner_protocol._validate_row_in(self.views.bridge.db, ident, binding[0], row)
        elif owner == 'bridge-peer':
            admission = peer_lifecycle.exact_admission(self.views.bridge.db, ident)
            if row_classifier.classify_row(ident, body, payload_state=0, admission=admission).kind != 'peer':
                raise SplitNotReady()
        if owner != 'host' and not owner_protocol._timestamp(row.get('created')):
            raise SplitNotReady()
        return owner, row

    def _retention_shared_one(self, ident, now, *, legacy=False):
        """An admitted body can outlive the strict reader's accepted shape.

        Version1 follows shared enumeration and the body's age. Version2
        additionally has its existing admission-age cleanup.

        None as its payload is internal missing/skipped-body evidence, never
        a new row class or permission to recreate content. Protected bodies
        are excluded; ambiguous retained authority still refuses the batch.
        """
        db = self.views.bridge.db
        if (OwnerOperations(db).binding(ident).fetchone() is not None
                or OwnerOperations(db).historical_binding(ident).fetchone() is not None):
            raise SplitNotReady()
        host, bridge, bodies = self._snapshot_one(ident)
        if self._reserved(ident):
            return None
        if host:
            raise SplitNotReady()
        if bridge and bodies[ident][1] != 0:
            return None
        admission = peer_lifecycle.exact_admission(db, ident)
        if admission is None:
            raise SplitNotReady()
        target, created, launched, version = admission
        valid_key = owner_protocol._uuid(ident) and type(version) is int and version == (1 if legacy else 2)
        damaged = (type(target) is not str or target[:2] not in ('x:', 'c:', 'a:')
                   or not owner_protocol._uuid(target[2:]) or not owner_protocol._timestamp(created)
                   or launched is not None and not owner_protocol._timestamp(launched))
        if valid_key and damaged:
            # A successfully read peer's damaged cells are not an unavailable
            # database or ambiguous ownership. Leave only this record alone.
            if not self._retention_damage_reported:
                self._retention_damage_reported = True
                try:
                    sys.stderr.write('Peer retention metadata damaged; skipped.\n')
                except Exception:
                    pass  # Diagnostics cannot prevent unrelated delivery.
            return None
        if not valid_key or not legacy and now - created <= owner_protocol.RETENTION:
            raise SplitNotReady()
        if not bridge:
            return None if legacy else ('bridge-peer', None)
        body, verdict = bodies[ident]
        try:
            if type(body) is not str:
                raise ValueError()
            row = json.loads(body)
            # These are the shared store's enumeration checks. A readable
            # row it enumerates still reconciles before its ledger-age delete,
            # even when mutable fields disagree with the admission.
            if (not isinstance(row, dict) or row.get('request_id') != ident
                    or row.get('origin') != 'peer' or not legacy and row.get('bridge_version') != 2
                    or not owner_protocol._timestamp(row.get('created'))
                    or row.get('state') not in row_classifier.STATES
                    or not isinstance(row.get('agent'), str) or row['agent'][:2] not in ('x:', 'c:', 'a:')
                    or not owner_protocol._uuid(row['agent'][2:]) or type(row.get('launched')) is not bool):
                raise ValueError()
        except (ValueError, TypeError, UnicodeError, RecursionError):
            return None if legacy else ('bridge-peer', None)
        return 'bridge-peer', row

    def _retention_after_delete(self, ident, row, newly_pruned):
        db = self.views.bridge.db
        meta = peer_lifecycle.exact_admission(db, ident)
        retained = peer_lifecycle.get(db, ident)
        if (meta and retained and row.get('runtime') == 'codex' and retained['execution'] == 'running'
                and peer_lifecycle.valid_payload(ident, row, meta)):
            newly_pruned.add(ident)
        if (meta and meta[2] is None and retained and retained['execution'] == 'reserved'
                and not any(retained['evidence'].get(key) for key in ('launched', 'bound_turn', 'mod_turn'))
                and OwnerOperations(db).request_exists(ident).fetchone() is None):
            peer_lifecycle.reconcile(db, dict(request_id=ident, agent=meta[0]), meta, missing_payload=True)

    def _retention_holds(self, now, newly_pruned):
        db = self.views.bridge.db
        operations = DeliveryRecords(db, self.views.bridge.lock)
        records = operations.retention_codex_missing(now - owner_protocol.RETENTION).fetchall()
        for ident, agent, created, raw in records:
            if self._reserved(ident):
                continue
            meta = peer_lifecycle.exact_admission(db, ident)
            if (not meta or meta[:2] != (agent, created) or not owner_protocol._timestamp(meta[2])
                    or meta[2] < created or not owner_protocol._uuid(ident) or not owner_protocol._uuid(agent[2:])):
                continue
            try:
                evidence = json.loads(raw)
                turn = evidence.get('bound_turn') if isinstance(evidence, dict) else None
                if (not isinstance(turn, str) or not 0 < len(turn) <= 128 or any(ord(ch) < 32 for ch in turn)
                        or evidence.get('launched') is not True):
                    continue
                turn.encode('utf-8')
            except (ValueError, TypeError, RecursionError):
                continue
            evidence['codex_retention_hold'] = peer_lifecycle.CODEX_RETENTION_HOLD
            if ident in newly_pruned:
                peer_lifecycle.begin_hold_episode(evidence, created=created, launched=meta[2], now=now)
            operations.retention_hold_codex(json.dumps(evidence, sort_keys=True), ident)

    def prune_in(self, rows, now, *, ordinary_only=False):
        """Join an already ordered D writer; never settle either connection.

        Host rows are returned untouched. Historical bodies and past-only
        bindings expire together, without admission, revision or change rows.
        A complete read-only preflight precedes lifecycle or retention writes.
        This participant neither sweeps host fulfilments nor proves their age.
        """
        if not self.views.host.lock._is_owned() or not self.views.bridge.lock._is_owned():
            raise SplitNotReady()
        with self.views.host.lock, self.views.bridge.lock:
            if (OwnerOperations(self.views.host.db).transaction_active()
                    or not OwnerOperations(self.views.bridge.db).transaction_active()
                    or not owner_protocol._timestamp(now) or type(ordinary_only) is not bool
                    or type(rows) not in (list, tuple)):
                raise SplitNotReady()
            originals, prepared = {}, {}
            operations = DeliveryRecords(self.views.bridge.db, self.views.bridge.lock)
            try:
                shared = [] if ordinary_only else [item[0] for item in operations.retention_shared_before(
                    now - owner_protocol.RETENTION).fetchall()]
                legacy = [] if ordinary_only else [item[0] for item in operations.retention_legacy_ids().fetchall()]
                shared_ids, legacy_ids = set(shared), set(legacy)
                for row in rows:
                    ident = row.get('request_id') if type(row) is dict else None
                    if type(ident) is not str or not ident or ident in originals:
                        raise SplitNotReady()
                    originals[ident] = row
                    prepared[ident] = (self._retention_shared_one(ident, now, legacy=ident in legacy_ids)
                                       if ident in shared_ids | legacy_ids else self._retention_one(ident))
                for ident in shared + legacy:
                    if type(ident) is not str or not ident:
                        raise SplitNotReady()
                    if ident not in prepared:
                        prepared[ident] = self._retention_shared_one(ident, now, legacy=ident in legacy_ids)
            except Exception as error:
                _unavailable(error)
            # No lifecycle call or SQL write is made until current ownership
            # and every body selected for this pass have passed the preflight.
            db = self.views.bridge.db
            for value in prepared.values():
                if (value is not None and value[0] == 'bridge-peer' and value[1] is not None
                        and not ordinary_only):
                    peer_lifecycle.reconcile(db, value[1])
            removed, newly_pruned = set(), set()
            for ident, value in prepared.items():
                if value is None or value[0] == 'host':
                    continue
                owner, row = value
                if ordinary_only and owner == 'bridge-peer':
                    continue
                if ident not in shared_ids and now - row['created'] <= owner_protocol.RETENTION:
                    continue
                if owner == 'bridge-owner':
                    binding = OwnerOperations(db).binding(ident).fetchone()
                    owner_protocol.prune_in(db, ident, binding[0])
                    removed.add(ident)
                elif owner == 'bridge-historical':
                    deleted = operations.retention_delete_request(ident)
                    if not deleted.rowcount:
                        raise SplitNotReady()
                    OwnerOperations(db).delete_historical_binding(ident)
                    removed.add(ident)
                elif owner == 'bridge-peer':
                    deleted = operations.retention_delete_request(ident)
                    if deleted.rowcount:
                        removed.add(ident)
                        if row is not None:
                            self._retention_after_delete(ident, row, newly_pruned)
            if not ordinary_only:
                for ident in shared:
                    # Every ID was checked under these same H/D locks and D
                    # writer before any lifecycle or retention change.
                    if prepared[ident] is not None:
                        operations.retention_clear_shared_preview(ident, now - owner_protocol.RETENTION)
                self._retention_holds(now, newly_pruned)
            retained = []
            for ident, original in originals.items():
                value = prepared[ident]
                if value is None:
                    continue
                owner, row = value
                if owner == 'host':
                    retained.append(original if row is None else row)
                elif row is not None and ident not in removed and not (ordinary_only and owner == 'bridge-peer'):
                    retained.append(row)
            return retained

    def _retention_expired(self, rows, now, ordinary_only):
        """Capture present expired D bodies, never ages from detached copies."""
        if (not owner_protocol._timestamp(now) or type(ordinary_only) is not bool
                or type(rows) not in (list, tuple)):
            raise SplitNotReady()
        try:
            ids, seen = [], set()
            shared, legacy = [], []
            if not ordinary_only:
                operations = DeliveryRecords(self.views.bridge.db, self.views.bridge.lock)
                shared = [item[0] for item in operations.retention_shared_before(
                    now - owner_protocol.RETENTION).fetchall()]
                legacy = [item[0] for item in operations.retention_legacy_ids().fetchall()]
            shared_ids, legacy_ids = set(shared), set(legacy)
            for row in rows:
                ident = row.get('request_id') if type(row) is dict else None
                if type(ident) is not str or not ident or ident in seen:
                    raise SplitNotReady()
                ids.append(ident)
                seen.add(ident)
            for ident in shared + legacy:
                if type(ident) is not str or not ident:
                    raise SplitNotReady()
                if ident not in seen:
                    ids.append(ident)
                    seen.add(ident)
            expired = set()
            for ident in ids:
                value = (self._retention_shared_one(ident, now, legacy=ident in legacy_ids)
                         if ident in shared_ids | legacy_ids else self._retention_one(ident))
                if ident in shared_ids:
                    if (value is not None and OwnerOperations(self.views.bridge.db).request_exists(ident).fetchone()
                            is not None):
                        expired.add(ident)
                elif (value is not None and value[0] != 'host'
                        and not (ordinary_only and value[0] == 'bridge-peer')
                        and now - value[1]['created'] > owner_protocol.RETENTION):
                    expired.add(ident)
            return frozenset(expired)
        except Exception as error:
            _unavailable(error)

    def prune(self, rows, now, *, ordinary_only=False):
        """Own D retention and return its non-durable exact expired-ID receipt.

        The host may use that receipt only after this commit succeeds. A lost
        answer is repaired from durable host confirmation time and D absence,
        not by treating every missing body as newly expired.
        """
        with self.views.host.lock, self.views.bridge.lock:
            if (OwnerOperations(self.views.host.db).transaction_active()
                    or OwnerOperations(self.views.bridge.db).transaction_active()):
                raise SplitNotReady()
            operations = OwnerOperations(self.views.bridge.db)
            try:
                operations.begin_transaction(True)
                expired = self._retention_expired(rows, now, ordinary_only)
                retained = self.prune_in(rows, now, ordinary_only=ordinary_only)
                for ident in expired:
                    if operations.request_exists(ident).fetchone() is not None:
                        raise SplitNotReady()
                operations.commit_transaction()
                return retained, expired
            except BaseException:
                operations.rollback_transaction()
                raise
