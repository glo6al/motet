"""Dormant two-file owner intents; no daily send or retry caller uses this.

The direct client orders locks host then bridge, and ends local SQL before
calling the other side. Errors never stand in for a durable refusal.
"""
from contextlib import contextmanager, nullcontext
from collections import namedtuple
import copy
import hashlib
import json
import math
import re
import uuid
import sqlite3
import time

import _duplum_path
from officer_messaging import MessagingError, MessageNotSubmitted
from duplum.owner_protocol import Identity, ProtocolError, Refusal, ACTIVE
from attachments_owner_guards import OwnerCapacityUnavailable, OwnerGuardError
import officer_conversation
import officer_owner_mirror

UNCERTAIN = ('Question status could not be confirmed. Check its status before asking again; '
             'nothing was automatically resent.')
RETRY_GONE = 'That message is no longer available to retry. Nothing was sent.'
UNAPPLIED = 'The saved delivery record could not be applied. Nothing was resent.'
_SQL = ('CREATE TABLE IF NOT EXISTS owner_intents (id TEXT PRIMARY KEY, hash TEXT NOT NULL, '
        'phase TEXT NOT NULL, identity TEXT, decision TEXT, context TEXT, source_id TEXT, '
        'source_before TEXT, source_reserved TEXT, result TEXT)')


def _json(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=True, allow_nan=False)


ReceiptProjection = namedtuple('ReceiptProjection', 'result error')


def _finite(value):
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def _receipt_key(ident, digest):
    try:
        valid = type(ident) is str and str(uuid.UUID(ident)) == ident
    except ValueError:
        valid = False
    if not valid or type(digest) is not str or re.fullmatch('[0-9a-f]{64}', digest) is None:
        raise ProtocolError('Invalid owner receipt identity.')


def validate_receipt(value, ident, digest):
    """New dormant boundary validator; no receipt may authorize another intent."""
    _receipt_key(ident, digest)
    fields = {'request_id', 'hash', 'outcome', 'at', 'rev'}
    if (type(value) is not dict or any(type(key) is not str for key in value)
            or type(value.get('outcome')) is not str):
        raise ProtocolError('The owner admission receipt is unavailable.')
    outcome = value['outcome']
    if outcome == 'refused':
        fields.add('refusal')
    if (set(value) != fields or type(value.get('request_id')) is not str
            or type(value.get('hash')) is not str or value.get('request_id') != ident or value.get('hash') != digest
            or outcome not in ('accepted', 'admitted_but_pruned', 'refused')
            or not _finite(value.get('at')) or type(value.get('rev')) is not int
            or value['rev'] > 9223372036854775807
            or (value['rev'] != 0 if outcome == 'refused' else value['rev'] < 1)):
        raise ProtocolError('The owner admission receipt is unavailable.')
    if outcome == 'refused':
        profile = value['refusal']
        if (type(profile) is not dict or any(type(key) is not str for key in profile)
                or set(profile) != {'kind', 'status', 'message'} or type(profile.get('kind')) is not str):
            raise ProtocolError('The confirmed owner refusal is unavailable.')
        Refusal(profile['kind'], profile['status'], profile['message'])
    return copy.deepcopy(value)


def project_receipt(value, ident, digest, decision=None):
    """New explicit result/error projection; later ingress may raise its error.

    Settlement retains its existing mapping return. The refusal's exact status,
    class and words are also available without calling compensation a second time.
    """
    receipt = validate_receipt(value, ident, digest)
    if decision is not None and type(decision) is not dict:
        raise ProtocolError('The owner receipt context is unavailable.')
    if receipt['outcome'] != 'refused':
        return ReceiptProjection(receipt, None)
    decision = decision or {}
    profile = receipt['refusal']
    error_class = MessageNotSubmitted if profile['kind'] == 'not_submitted' else MessagingError
    error = error_class(profile['status'], profile['message'])
    result = dict(error=str(error))
    if profile['kind'] == 'not_submitted':
        result.update(delivery='not_submitted', request_id=ident)
        if decision.get('kind') == 'relay':
            result['agent'] = decision['agent']
    return ReceiptProjection(result, error)


def _witness(snapshot):
    """Use the existing comparison without keeping another transcript."""
    value = dict(version=copy.deepcopy(snapshot['version']), entries=[])
    digest = lambda text: hashlib.sha256(_json(text).encode('ascii')).hexdigest()
    fields = ('kind', 'request_id', 'agent', 'action', 'name', 'text')
    for old in snapshot['entries']:
        entry = dict(id=old['id'], request_id=old['request_id'], question=digest(old['question']),
                     answer=digest(old['answer']), actions=[])
        for saved in old['actions']:
            action = {field: saved.get(field) for field in fields}
            for field in ('text', 'name'):
                action[field] = digest(action.get(field))
            entry['actions'].append(action)
        value['entries'].append(entry)
    return value


def initialize(store):
    """Explicit fixture opt-in; normal store opening creates no intent tables."""
    with store.lock:
        officer_owner_mirror.initialize(store.db)
        if store.db.in_transaction:
            raise ProtocolError('Owner intent initialization requires its own transaction.')
        try:
            store.db.execute('BEGIN IMMEDIATE')
            store.db.execute(_SQL)
            store.db.commit()
        except BaseException:
            store.db.rollback()
            raise


class HostAdmissions:
    """Host compensation; the bridge receives no runtime or host callbacks."""
    def __init__(self, runtime, scope, captured):
        self.runtime, self.store = runtime, runtime.MESSAGING
        self.history = runtime.HISTORY
        self.scope, self.captured = copy.deepcopy(scope), _witness(captured)
        self.fence = copy.deepcopy(runtime.officer_context_fence())
        self.mirror = officer_owner_mirror.HostMirror(self.store.db, self.store.lock, writer=self._writer)

    def _history_lock(self):
        return self.history.lock if self.history is not None else nullcontext()

    def _context(self):
        return dict(scope=self.scope, captured=self.captured, fence=self.fence)

    def _current(self, context):
        if (self.runtime.MESSAGING is not self.store or self.runtime.HISTORY is not self.history
                or self.runtime.officer_context_fence() != context['fence']):
            return False
        try:
            live = officer_conversation.read_snapshot(self.history, context['scope'])
            return officer_conversation.current(_witness(live), context['captured'])
        except (ValueError, KeyError, TypeError, AttributeError):
            return False

    def _execute(self, sql, parameters=(), proof=None):
        cursor = self.store.db.execute(sql, parameters)
        if proof is not None:
            proof.record(cursor)
        return cursor

    @contextmanager
    def _writer(self):
        with self.store.lock:
            if self.store.db.in_transaction:
                raise ProtocolError('Owner intents require their own transaction.')
            native = getattr(self.store, '_native_owner_runtime', None)
            if native is not None:
                with native.ledger.ordinary_writer() as proof:
                    yield proof
                return
            try:
                self.store.db.execute('BEGIN IMMEDIATE')
                yield None
                self.store.db.commit()
            except BaseException:
                self.store.db.rollback()
                raise

    def _intent(self, ident):
        row = self.store.db.execute('SELECT hash,phase,identity,decision,context,source_id,source_before,'
                                    'source_reserved,result FROM owner_intents WHERE id=?', (ident,)).fetchone()
        if row is None:
            return None
        return dict(zip(('hash', 'phase', 'identity', 'decision', 'context', 'source_id', 'source_before',
                         'source_reserved', 'result'), row))

    @staticmethod
    def _bound_identity(ident, meta):
        """Immutable intent authority is separate from its fallible display copy."""
        _receipt_key(ident, meta['hash'])
        if meta['phase'] not in ('pending', 'accepted', 'admitted_but_pruned', 'refused'):
            raise ProtocolError('The owner intent phase is unavailable.')
        if meta['phase'] != 'pending':
            return None
        try:
            identity = Identity.load(json.loads(meta['identity']))
        except (ValueError, TypeError, KeyError, UnicodeError, RecursionError):
            raise ProtocolError('The immutable owner intent is unavailable.') from None
        if identity.id != ident or identity.digest != meta['hash']:
            raise ProtocolError('The owner intent has another immutable identity.')
        return identity

    @staticmethod
    def _receipt_phase(meta, receipt):
        allowed = {'pending': ('accepted', 'admitted_but_pruned', 'refused'),
                   'accepted': ('accepted', 'admitted_but_pruned'),
                   'admitted_but_pruned': ('admitted_but_pruned',), 'refused': ('refused',)}
        if receipt['outcome'] not in allowed[meta['phase']]:
            raise ProtocolError('The receipt contradicts the settled owner intent.')

    def _admitting_copy(self, ident, digest, now, proof, *, report_rev=None):
        """A display failure is reportable; a metadata/hash error is not."""
        try:
            return self.mirror.admitting(ident, digest)
        except officer_owner_mirror.InvalidLocalCopy as error:
            descriptor = error.descriptor
            if report_rev is not None:
                descriptor['rev'] = report_rev
            self.mirror.report(descriptor, now, proof=proof)
            return False

    def _check_id(self, ident):
        self.store._reject_attachment_reservation(ident)
        self.store._reject_expired_control(ident)
        if self.store.db.execute('SELECT 1 FROM controls WHERE id=?', (ident,)).fetchone():
            raise MessagingError(409, 'That request identifier already belongs to a live control.')

    def _copies(self, now):
        rows = {row['request_id']: row for raw, in self.store.db.execute(
            'SELECT data FROM owner_copies WHERE expiry>=?', (now,))
            for row in (json.loads(raw),)}
        # A local display copy can expire while settlement is still pending.
        # Its immutable intent continues reserving capacity until settled.
        for ident, raw in self.store.db.execute("SELECT id,identity FROM owner_intents WHERE phase='pending'"):
            if ident not in rows:
                row = Identity.load(json.loads(raw)).row
                row['state'] = 'admitting'
                rows[ident] = row
        return list(rows.values())

    def prepare(self, build_row, decision, *, now=None, _hint=None):
        """Preserve guarded/plain preparation precedence, then reserve atomically.

        Target/name validation precedes this call. The callable is the final
        queue-row preparation, never a callback from bridge code.
        """
        now = time.time() if now is None else now
        with self.store.lock, self._history_lock():
            if self.store.db.in_transaction:
                raise ProtocolError('Owner intents cannot adopt a caller transaction.')
            guarded = self.store._attachment_guard is not None
            ordinary = [row for row in self.store._prune(self.store._rows(), now, ordinary_only=guarded)
                        if row.get('origin') != 'peer']
            self.mirror.prune(now)
            copies = self._copies(now)
            hint = _hint if _hint is not None else decision
            if any(row.get('agent') == hint.get('agent') and row.get('question') == hint.get('question')
                   and row['state'] in ACTIVE for row in ordinary + copies):
                raise MessagingError(409, 'This same message is still unresolved for that agent and may still run. '
                                     'Motet will not send it twice; no new message was sent.')
            prepared = build_row() if guarded else None
            try:
                with self.store.reservation.owner_slots(now) as (counts, proof):
                    total = (counts[0] + len(copies), counts[1] + sum(row['state'] in ACTIVE for row in copies),
                             counts[2] + sum(row['created'] > now - 60 for row in copies))
                    self.store._check_owner_slots(*total)
                    prepared = prepared if prepared is not None else build_row()
                    identity = Identity(prepared)
                    self._stage(identity, decision, proof)
            except OwnerCapacityUnavailable:
                if not guarded:
                    raise
                name = prepared.get('name') or prepared['agent']
                raise MessageNotSubmitted(503, f'Motet could not check the message queue for {name}, so nothing was sent.') from None
            except OwnerGuardError:
                if not guarded:
                    raise
                raise MessagingError(503, 'Owner attachment capacity is unavailable.') from None
            return identity

    def begin(self, identity, decision=None, *, now=None):
        """Reserve trusted prepared data; use prepare for fallible preparation."""
        if type(identity) is not Identity:
            raise ProtocolError('A frozen owner identity is required.')
        with self.store.lock:
            self._check_id(identity.id)
            old = self._intent(identity.id)
            if old is not None:
                if old['hash'] != identity.digest:
                    raise ProtocolError('That owner intent has another immutable identity.')
                return Identity.load(json.loads(old['identity'])) if old['identity'] else identity
            return self.prepare(lambda: identity.row, decision or {}, now=now, _hint=identity.row)

    def _stage(self, identity, decision, proof):
        store = self.store
        self._check_id(identity.id)
        if store.db.execute('SELECT 1 FROM requests WHERE id=?', (identity.id,)).fetchone():
            raise ProtocolError('An existing owner record needs its original admission binding.')
        if not self._current(self._context()):
            raise MessageNotSubmitted(409, self.runtime.OFFICER_CONTEXT_CHANGED)
        if not store.db.in_transaction:
            store.db.execute('BEGIN IMMEDIATE')
        source_id = before = reserved = None
        if decision.get('retry_from'):
            saved = self.runtime.officer_last_unsent(exclude=identity.id)
            if (not saved or saved['request_id'] != decision['retry_from'] or
                    saved['agent'] != identity.row['agent'] or saved['question'] != identity.row['question']):
                raise MessageNotSubmitted(409, RETRY_GONE)
            source_id, before = saved['request_id'], saved['raw']
            store._reject_attachment_reservation(source_id)
            source = saved['decision']
            source['unsent'].update(state='retrying', retrying_by=identity.id)
            reserved = _json(source)
            changed = self._execute('UPDATE asks SET decision=? WHERE id=? AND decision=?',
                                    (reserved, source_id, before), proof)
            if changed.rowcount != 1:
                raise MessageNotSubmitted(409, RETRY_GONE)
        self.mirror.stage(identity, identity.row, state='admitting', proof=proof)
        self._execute('INSERT INTO owner_intents VALUES (?,?,?,?,?,?,?,?,?,NULL)',
            (identity.id, identity.digest, 'pending', _json(identity.dump()), _json(decision), _json(self._context()),
             source_id, before, reserved), proof)

    def _restore(self, ident, meta, proof):
        """Probe the actual base selector, without exposing a tentative restore."""
        if not meta['source_id'] or not self._current(json.loads(meta['context'])):
            return False
        self.store._reject_attachment_reservation(meta['source_id'])
        changed = self._execute('UPDATE asks SET decision=? WHERE id=? AND decision=?',
            (meta['source_before'], meta['source_id'], meta['source_reserved']), proof)
        if changed.rowcount != 1:
            return False
        saved = self.runtime.officer_last_unsent(exclude=ident)
        if saved and saved['request_id'] == meta['source_id'] and saved['raw'] == meta['source_before']:
            return True
        self._execute('UPDATE asks SET decision=? WHERE id=? AND decision=?',
                      (meta['source_reserved'], meta['source_id'], meta['source_before']), proof)
        return False

    def _record_unsent(self, ident, decision, profile, proof, now, *, restore_source=True):
        """Base mutations inside this transaction's single commit owner.

        The public helper owns a commit, so cannot be nested here. Golden tests
        compare these statements and their final rows with the unchanged helper.
        """
        if decision.get('ordinary_send') is not True:
            return
        self.store._reject_attachment_reservation(ident)
        current = self.store.db.execute('SELECT decision FROM asks WHERE id=?', (ident,)).fetchone()
        if not current or current[0] is None or self.store.db.execute('SELECT 1 FROM requests WHERE id=?', (ident,)).fetchone():
            return
        persisted = json.loads(current[0])
        if decision.get('retry_from') and restore_source:
            saved = self.runtime.officer_last_unsent(exclude=ident)
            if saved and saved['request_id'] == decision['retry_from']:
                source = saved['decision']
                source['unsent'].update(time=now, reason=profile['message'][:500])
                self._execute('UPDATE asks SET decision=? WHERE id=? AND decision=?',
                              (_json(source), saved['request_id'], saved['raw']), proof)
        elif not decision.get('retry_from'):
            persisted['unsent'] = dict(agent=decision['agent'], name=decision['name'], question=decision['question'],
                time=now, state='unsent', reason=profile['message'][:500])
        persisted['refusal'] = dict(error=profile['message'], delivery='not_submitted', request_id=ident, agent=decision['agent'])
        self._execute('UPDATE asks SET decision=? WHERE id=?', (_json(persisted), ident), proof)

    def admission_record(self, ident, digest, bridge):
        """D receipt-body read under the caller's existing H-then-D region.

        This never substitutes for the passive protected_record used by Open.
        The sole protocol caller is settle, with H idle throughout the D read.
        """
        if self.store.db.in_transaction:
            raise ProtocolError('A receipt record cannot borrow a host transaction.')
        return bridge.record(ident, digest)

    def settle(self, ident, bridge, *, now=None):
        """Verify a durable receipt first; missing and failed reads cannot compensate."""
        now = time.time() if now is None else now
        with self.store.lock, bridge.lock:
            if self.store.db.in_transaction:
                raise ProtocolError('Settlement cannot wait on the bridge in a host transaction.')
            meta = self._intent(ident)
            if meta is None:
                raise ProtocolError('The owner intent is unavailable.')
            self._bound_identity(ident, meta)
            receipt = bridge.lookup(ident, meta['hash'])
            if receipt is None:
                return self.transport_failed(ident, now=now)
            receipt = validate_receipt(receipt, ident, meta['hash'])
            record = self.admission_record(ident, meta['hash'], bridge) if receipt['outcome'] != 'refused' else None
            if receipt['outcome'] != 'refused':
                if record is None:
                    raise ProtocolError('The accepted admission has no authoritative record.')
                self.mirror._record(record)
                if ((record['request_id'], record['hash']) != (ident, meta['hash'])
                        or record['rev'] < receipt['rev']
                        or receipt['outcome'] == 'admitted_but_pruned' and record['kind'] != 'delete'):
                    raise ProtocolError('The owner delivery record has another admission.')
                if record['kind'] == 'delete':
                    if record['row'] is not None:
                        raise ProtocolError('The pruned owner record has unexpected content.')
                    receipt = dict(receipt, outcome='admitted_but_pruned', rev=record['rev'])
            self._receipt_phase(meta, receipt)
            with self._history_lock(), self._writer() as proof:
                current = self._intent(ident)
                if current is None or current['hash'] != meta['hash']:
                    raise ProtocolError('The owner intent changed during settlement.')
                self._bound_identity(ident, current)
                self._receipt_phase(current, receipt)
                first = current['phase'] == 'pending'
                decision = json.loads(current['decision']) if current['decision'] else {}
                result = project_receipt(receipt, ident, meta['hash'], decision).result
                if receipt['outcome'] == 'refused':
                    profile = receipt['refusal']
                    if first:
                        restored = self._restore(ident, current, proof)
                        decision = json.loads(current['decision'])
                        if profile['kind'] == 'not_submitted' and self._current(json.loads(current['context'])):
                            self._record_unsent(ident, decision, profile, proof, now,
                                                restore_source=restored or not current['source_id'])
                        self.mirror.remove(ident, meta['hash'], proof=proof)
                else:
                    if first and current['source_id']:
                        source = json.loads(current['source_reserved'])
                        source['unsent'].pop('retrying_by', None)
                        source['unsent'].update(state='retried', retried_by=ident)
                        self._execute('UPDATE asks SET decision=? WHERE id=? AND decision=?',
                            (_json(source), current['source_id'], current['source_reserved']), proof)
                    if receipt['outcome'] == 'admitted_but_pruned':
                        if self._admitting_copy(ident, meta['hash'], now, proof, report_rev=record['rev']):
                            self.mirror.mark_unknown(ident, meta['hash'], UNCERTAIN, proof=proof)
                    try:
                        self.mirror.apply_record(record, now=now, proof=proof)
                    except officer_owner_mirror.InvalidMirrorRecord:
                        self.mirror.report(dict(request_id=ident, hash=meta['hash'], rev=record['rev'],
                                                reason='invalid_record'), now, proof=proof)
                if first:
                    self._execute('UPDATE owner_intents SET phase=?,identity=NULL,decision=NULL,context=NULL,'
                        'source_id=NULL,source_before=NULL,source_reserved=NULL,result=? WHERE id=? AND hash=?',
                        (receipt['outcome'], _json(result), ident, meta['hash']), proof)
                elif receipt['outcome'] == 'refused':
                    result = json.loads(current['result'])
            return result

    def transport_failed(self, ident, error=None, *, now=None):
        """No exception class or empty lookup authorizes a not-sent claim."""
        now = time.time() if now is None else now
        with self._writer() as proof:
            meta = self._intent(ident)
            if meta is None:
                raise ProtocolError('The owner intent is unavailable.')
            self._bound_identity(ident, meta)
            if meta['phase'] == 'pending':
                if self._admitting_copy(ident, meta['hash'], now, proof):
                    self.mirror.mark_unknown(ident, meta['hash'], UNCERTAIN, proof=proof)
        return dict(error=UNCERTAIN)

    def recover(self, bridge, *, now=None):
        """Resume the exact immutable identity; the bridge owns deadline decisions."""
        now = time.time() if now is None else now
        with self.store.lock:
            if self.store.db.in_transaction:
                raise ProtocolError('Recovery cannot borrow a host transaction.')
            pending = self.store.db.execute("SELECT id,hash,identity FROM owner_intents WHERE phase='pending' ORDER BY id LIMIT 257").fetchall()
        if len(pending) > 256:
            raise ProtocolError('Owner recovery exceeds its retained bound.')
        results = []
        for ident, digest, raw in pending:
            try:
                identity = self._bound_identity(ident, dict(hash=digest, phase='pending', identity=raw))
            except ProtocolError:
                # A damaged local identity is not an attempted bridge operation.
                results.append(dict(request_id=ident, error=UNAPPLIED))
                continue
            try:
                with self.store.lock, bridge.lock:
                    if self.store.db.in_transaction:
                        raise ProtocolError('Recovery cannot call the bridge in a host transaction.')
                    if bridge.lookup(ident, identity.digest) is None:
                        bridge.admit(identity, now=now)
                results.append(self.settle(ident, bridge, now=now))
            except officer_owner_mirror.MirrorError:
                results.append(dict(request_id=ident, error=UNAPPLIED))
            except (OSError, sqlite3.Error, ProtocolError):
                try:
                    results.append(self.transport_failed(ident, now=now))
                except officer_owner_mirror.MirrorError:
                    results.append(dict(request_id=ident, error=UNAPPLIED))
        return results
