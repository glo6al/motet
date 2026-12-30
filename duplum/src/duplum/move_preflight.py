"""Dormant, read-only checks for a future records move.

Only retained authority can be checked. Ordinary owner plugin work already
removed by today's retention has no independent claim ledger; its treatment
stays as today. Host/attachment-only uncertainty need not drain. The caller
excludes producers before taking the shared store lock for the snapshot.
Nothing here expires a record, reconciles a lifecycle, or authorizes delivery.
"""
from collections import Counter, namedtuple
from contextlib import contextmanager
import json
import sqlite3

from duplum import namespace, peer_lifecycle, peer_reply_delivery, row_classifier, storage
from duplum.move_records import MoveInspectionOperations

QuietResult = namedtuple('QuietResult', 'quiet reasons')
HostFacts = namedtuple('HostFacts',
    'memberships pending_intents admitting_copies retry_reservations protected_ids '
    'unreadable_intents stranded_retries record_reasons',
    defaults=(0, 0, None))
SourceRow = namedtuple('SourceRow', 'id kind row admission text verdict reason')
_issued = {}
_store_locks = {}
_OWNER = frozenset(('owner_codex', 'owner_claude', 'owner_antigravity'))
_MOVED = _OWNER | {'peer'}
_OPTIONAL_BRIDGE = frozenset(('owner_admissions', 'owner_refusals', 'owner_record_identity', 'owner_changes'))
REASONS = frozenset(('could_not_establish', 'could_not_read', 'classification_refused',
    'delivery_open', 'candidate_pending', 'lifecycle_open', 'receipt_owed', 'inbox_open',
    'plugin_open', 'antigravity_open', 'owner_intent_pending', 'owner_copy_admitting',
    'retry_reserved', 'cross_column_quarantine', 'intent_unreadable', 'retry_stranded', 'inbox_orphaned'))
_PUT_BACK_CARRIED = frozenset(('classification_refused', 'cross_column_quarantine'))
_PUT_BACK_RETENTION_STATES = frozenset(('unknown', 'expired'))
_NOTICE_STATES = frozenset(('waiting_reply', 'pending', 'dispatching', 'queued', 'failed', 'unknown'))


class PreflightUnavailable(ValueError):
    """Required facts are unavailable; no content is included in the error."""


class PreflightDamaged(PreflightUnavailable):
    """A read returned contents the inspection cannot accept."""


class _Unestablished(PreflightDamaged):
    """A retained state has no recognized completion interpretation."""


class _Window:
    __slots__ = ()


@contextmanager
def _registered_store(db, lock, current_pair):
    """Trusted store issuer only; ordinary start and schema are untouched.

The host adapter supplies its actual store's pair and live pair reader. This is
a dependency boundary, not isolation from Python's private attributes.
"""
    saved = _store_locks.get(db)
    if saved is not None and saved[0] is not lock:
        raise PreflightUnavailable('The store lock could not be established.')
    _store_locks[db] = (lock, 1 if saved is None else saved[1] + 1, current_pair)
    try:
        yield
    finally:
        current = _store_locks[db]
        if current[1] == 1:
            del _store_locks[db]
        else:
            _store_locks[db] = (lock, current[1] - 1, current[2])


@contextmanager
def inspection_window(db, lock, stopped_producers):
    """Issue evidence only while this thread holds the lock and exclusion scope.

stopped_producers is the host's producer-exclusion context, not a Boolean.
Its implementation must stop entry and drain crossings before yielding.
This build supplies no production caller or new producer protocol. The
evidence is tied to this connection, thread and live scope; it cannot be
reused after the lock is released. Lock implementations expose ownership.
"""
    registered = _store_locks.get(db)
    if registered is None or registered[0] is not lock:
        raise PreflightUnavailable('The store lock could not be established.')
    with stopped_producers:
        with lock:
            if not callable(getattr(lock, '_is_owned', None)) or not lock._is_owned():
                raise PreflightUnavailable('Store lock ownership could not be established.')
            token = _Window()
            _issued[token] = (db, lock)
            try:
                yield token
            finally:
                del _issued[token]


def _valid(db, evidence):
    saved = _issued.get(evidence) if type(evidence) is _Window else None
    registered = _store_locks.get(db)
    if not saved or not registered:
        return False
    current_db, current_lock = registered[2]()
    return bool(saved and saved[0] is db and registered and registered[0] is saved[1]
                and current_db is db and current_lock is saved[1]
                and saved[1]._is_owned())


def _tables(db):
    names = {row[0] for row in MoveInspectionOperations(db).tables()}
    required = storage.BRIDGE_TABLES | {'requests'}
    if not required <= names:
        raise PreflightDamaged('Required records are unavailable.')
    for group in (_OPTIONAL_BRIDGE,):
        if names & group and not group <= names:
            raise PreflightDamaged('A record group is incomplete.')
    return names


def _json(raw):
    try:
        value = json.loads(raw)
    except (ValueError, TypeError, OverflowError, RecursionError):
        raise PreflightDamaged('A record could not be read.') from None
    if type(value) is not dict:
        raise PreflightDamaged('A record could not be read.')
    return value


def _rows(db, payload_sql):
    # The host supplies a typed, masked projection. Avoid decoding protected
    # payloads; never invent a second attachment predicate.
    out = []
    for ident, raw, verdict in MoveInspectionOperations(db).classified_payloads(payload_sql):
        meta = None
        if verdict == 0 and peer_lifecycle.has_admission(db, ident):
            meta = peer_lifecycle.exact_admission(db, ident)
            if meta is None:
                meta = ()
        kind = row_classifier.classify_row(ident, raw, payload_state=verdict, admission=meta)
        out.append(SourceRow(ident, kind.kind, _json(raw) if kind.kind in _MOVED else None,
                             meta, raw if verdict == 0 else None, verdict, kind.reason))
    return out


def _host_facts(host_reader, rows):
    if not callable(host_reader):
        raise PreflightUnavailable('Host facts could not be read.')
    try:
        facts = host_reader(tuple((source.id, source.kind) for source in rows))
    except PreflightDamaged:
        raise
    except BaseException:
        raise PreflightUnavailable('Host facts could not be read.') from None
    if (type(facts) is not HostFacts or type(facts.memberships) is not dict
            or any(type(number) is not int or number < 0 for number in (*facts[1:4], *facts[5:7]))
            or type(facts.protected_ids) is not frozenset
            or any(type(ident) is not str or not ident for ident in facts.protected_ids)
            or any(type(ident) is not str or not ident or type(sources) is not frozenset
                   or not sources or any(type(source) is not str or not source for source in sources)
                   for ident, sources in facts.memberships.items())):
        raise PreflightDamaged('Host facts could not be read.')
    return facts


def host_kept_ids(db, evidence, *, payload_sql, host_reader=None):
    """List H memberships under the issued window; not attachment ownership.

An ask, fulfilment request, intent or mirror may intentionally share the
delivery's ID. These are provenance, not a fresh admission. On a repeat the
existing attachment/ended checks retain first refusal, then the retained
delivery wins, then controls/other H-only data retain their current refusal.
The mover must carry these memberships to D and preserve that precedence.
"""
    if not _valid(db, evidence):
        raise PreflightUnavailable('The inspection window could not be established.')
    rows = _rows(db, payload_sql)
    if any(source.kind == 'refuse' for source in rows):
        raise PreflightUnavailable('A retained row could not be classified.')
    _tables(db)
    return dict(_host_facts(host_reader, rows).memberships)


def cross_column_ids(db, evidence, *, protected_ids=None, moving_ids=frozenset()):
    """Moving IDs still protected by the shared H link/outcome safeguard.

These contradictory records stay set aside. Do not replace their protection
with a new class or infer it from foreign_ids.
"""
    if not _valid(db, evidence):
        raise PreflightUnavailable('The inspection window could not be established.')
    if type(protected_ids) is not frozenset or any(type(ident) is not str or not ident for ident in protected_ids):
        raise PreflightUnavailable('Host protection facts could not be read.')
    if type(moving_ids) is not frozenset or any(type(ident) is not str or not ident for ident in moving_ids):
        raise PreflightUnavailable('Moving memberships could not be read.')
    names = _tables(db)
    found = set(moving_ids & protected_ids)
    for table, column in namespace.BRIDGE_COLUMNS:
        found.update(ident for ident, in MoveInspectionOperations(db).column_ids(table, column)
                     if ident in protected_ids)
    for table in ('owner_admissions',):
        if table in names:
            found.update(ident for ident, in MoveInspectionOperations(db).owner_admission_ids()
                         if ident in protected_ids)
    return frozenset(found)


def _record(db, ident):
    try:
        record = peer_lifecycle.get(db, ident)
    except (json.JSONDecodeError, UnicodeError) as error:
        raise PreflightDamaged('Lifecycle facts could not be read.') from error
    if record and type(record['evidence']) is not dict:
        raise PreflightDamaged('Lifecycle facts could not be read.')
    if record and (record['execution'] not in (*peer_lifecycle.TERMINAL, *peer_lifecycle.OPEN, 'reserved')
                   or record['capture'] not in ('pending', 'captured', 'withheld', 'unusable')):
        raise _Unestablished('Lifecycle state could not be established.')
    return record


def _awaiting_usable_plugin_reply(row, record=None):
    # A completed execution need not have its first usable capture yet. The
    # real receipt handler still accepts it while this body is retained.
    execution = record['execution'] if record else row.get('execution_outcome')
    capture = record['capture'] if record else row.get('capture_disposition')
    return (row.get('transport') == 'claude_mod' and row.get('launched')
            and execution == 'completed' and capture == 'unusable'
            and row.get('capture_disposition') != 'withheld')


def _finished(db, row, meta):
    if meta is not None:
        record = _record(db, row['request_id'])
        return bool(record and peer_lifecycle.is_terminal(db, row['request_id'])
                    and record['capture'] in ('captured', 'withheld', 'unusable')
                    and not _awaiting_usable_plugin_reply(row, record))
    # Owner branches of lifecycle.reconcile, without its writes.
    if _awaiting_usable_plugin_reply(row):
        return False
    return (row['state'] == 'answered' or row['state'] == 'failed' and row['launched'] is False
            or row.get('settled') is True or row.get('execution_outcome') in ('completed', 'dropped'))


def _notice_retention_can_repair(state, record, stored, attempted):
    if not stored:
        return False
    request_id, created, pruned = stored
    enrollment, attempt = record.get('mod_enrollment'), record.get('attempt_id')
    old_state = record.get('state')
    return (state in ('queued', 'failed', 'unknown') and type(old_state) is str and old_state in _NOTICE_STATES
            and pruned == 0 and record.get('request_id') == request_id
            and peer_reply_delivery.stamp(created)
            and (attempted is None or peer_reply_delivery.stamp(attempted))
            and (not (enrollment and attempt) or type(enrollment) is type(attempt) is str))


def _scan(db, evidence, payload_sql, host_reader, snapshot=None, *, collect_all=False):
    counts, names = Counter(), _tables(db)
    if collect_all and 'foreign_ids' not in names:
        raise PreflightDamaged('Required records are unavailable.')
    MoveInspectionOperations(db).require_foreign_ids()
    inbox_open, orphaned = MoveInspectionOperations(db).inbox_open_counts().fetchone()
    rows = _rows(db, payload_sql)
    facts = _host_facts(host_reader, rows)
    counts['intent_unreadable'] = facts.unreadable_intents
    counts['retry_stranded'] = facts.stranded_retries
    counts['inbox_orphaned'] = orphaned
    if snapshot is not None:
        snapshot.append((names, rows, facts))
    cross = cross_column_ids(db, evidence, protected_ids=facts.protected_ids,
        moving_ids=frozenset(source.id for source in rows if source.kind in _MOVED))
    if cross:
        counts['cross_column_quarantine'] = len(cross)
        if not collect_all:
            return QuietResult(False, tuple(sorted((code, n) for code, n in counts.items() if n)))
    excluded = set()
    if collect_all:
        # Admission conflicts are damage in their own right, even with no payload.
        conflicts = {ident for ident, in MoveInspectionOperations(db).admission_conflict_ids()}
        counts['admission_conflict'] = len(conflicts)
        excluded = cross | conflicts | {source.id for source in rows if source.kind == 'refuse'}
        if excluded:
            inbox_open = counts['inbox_orphaned'] = 0
            for ident, missing in MoveInspectionOperations(db).put_back_inbox_entries():
                if ident not in excluded:
                    inbox_open += not missing
                    counts['inbox_orphaned'] += missing
    unknown_lifecycle = set()
    for source in rows:
        if source.id in excluded:
            continue
        kind, row, meta = source.kind, source.row, source.admission
        if kind == 'refuse':
            counts['classification_refused'] += 1
        elif kind in _MOVED:
            try:
                finished = _finished(db, row, meta)
            except _Unestablished:
                if not collect_all:
                    raise
                unknown_lifecycle.add(source.id)
                counts['damaged'] += 1
                continue
            if not finished:
                if collect_all and row['state'] in _PUT_BACK_RETENTION_STATES:
                    counts['delivery_retained'] += 1
                else:
                    counts['delivery_open'] += 1
            if (row.get('candidate_reply') and not finished) or row.get('capture_disposition') == 'pending':
                counts['candidate_pending'] += 1
            if row.get('transport') == 'claude_mod' and row.get('launched') and not finished:
                counts['plugin_open'] += 1
    # Independent authorities remain significant after payload retention.
    retained = {source.id: source.row for source in rows if source.kind in _MOVED}
    for ident, in MoveInspectionOperations(db).execution_ids():
        if ident in excluded or ident in unknown_lifecycle:
            continue  # This execution was already counted alongside its request.
        try:
            record = _record(db, ident)
        except _Unestablished:
            if not collect_all:
                raise
            counts['damaged'] += 1
            continue
        terminal = peer_lifecycle.is_terminal(db, ident)
        # A completed turn's pruned candidate has no remaining capture caller.
        if not terminal or (ident in retained and (record['capture'] not in ('captured', 'withheld', 'unusable')
                or _awaiting_usable_plugin_reply(retained[ident], record))):
            counts['lifecycle_open'] += 1
        if not terminal and record['evidence'].get('release', {}).get('receipt_wait_until'):
            counts['receipt_owed'] += 1
    for ident in peer_lifecycle.metadata(db):
        if ident in excluded:
            continue
        if peer_lifecycle.exact_admission(db, ident) is None or peer_lifecycle.get(db, ident) is None:
            counts['lifecycle_open'] += 1
    counts['inbox_open'] += inbox_open
    native_rows = {ident for ident, row in retained.items() if row.get('transport') == 'antigravity_messages'}
    for ident, result in MoveInspectionOperations(db).native_claim_results():
        if ident in excluded:
            continue
        if result is None:
            # report() requires a retained row in this adapter's own row view.
            if ident in native_rows:
                counts['antigravity_open'] += 1
        elif result not in ('accepted', 'failed', 'unknown'):
            if not collect_all:
                raise _Unestablished('Delivery result could not be established.')
            counts['damaged'] += 1
    operations = MoveInspectionOperations(db)
    notices = operations.put_back_notices() if collect_all else operations.notice_payloads()
    for state, raw, *stored in notices:
        if stored and stored[0] in excluded:
            continue
        record = _json(raw)
        attempted = record.get('attempted_at')
        if state not in _NOTICE_STATES or 'state' in record and record['state'] != state:
            if not collect_all:
                raise _Unestablished('Notice state could not be established.')
            reason = ('delivery_retained' if _notice_retention_can_repair(state, record, stored, attempted)
                      else 'damaged')
            counts[reason] += 1
            continue
        if attempted is not None and not peer_reply_delivery.stamp(attempted):
            if not collect_all:
                raise _Unestablished('Notice attempt could not be established.')
            counts['damaged'] += 1
            continue
        can_acknowledge = bool(record.get('mod_enrollment') and record.get('attempt_id'))
        # queued is the acknowledgement itself, before retention's ack_binding.
        if state in (*peer_reply_delivery.LIVE, 'dispatching') or (state != 'queued' and attempted is not None and can_acknowledge and not record.get('ack_binding')):
            counts['receipt_owed'] += 1
    counts['owner_intent_pending'] += facts.pending_intents
    counts['owner_copy_admitting'] += facts.admitting_copies
    counts['retry_reserved'] += facts.retry_reservations
    if excluded and facts.record_reasons:
        for ident in excluded:
            counts.subtract(facts.record_reasons.get(ident, ()))
    return QuietResult(not any(counts.values()), tuple(sorted((code, n) for code, n in counts.items() if n)))


def import_snapshot(db, evidence, *, payload_sql, host_reader):
    """Reuse the quiet predicate on the coordinator's existing attached snapshot."""
    if not _valid(db, evidence):
        raise PreflightUnavailable('The inspection window could not be established.')
    snapshot = []
    result = _scan(db, evidence, payload_sql, host_reader, snapshot)
    return result, snapshot[0]


def quiet_check(db, evidence=None, *, payload_sql, host_reader=None, _collect_all=False):
    """Return fixed codes/counts from one read-only snapshot, never content.

A missing fact refuses the move, never daily messaging. A burned attachment
reservation alone is not unfinished work in the issued exclusion window.
The caller must have no SQL transaction; no caller work is committed.
"""
    if not _valid(db, evidence):
        reason = 'check_failed' if _collect_all else 'could_not_establish'
        return QuietResult(False, ((reason, 1),))
    started = False
    try:
        MoveInspectionOperations(db).begin_snapshot()  # Deferred read snapshot; no writer reservation.
        started = True
        result = _scan(db, evidence, payload_sql, host_reader, collect_all=_collect_all)
    except _Unestablished:
        reason = 'damaged' if _collect_all else 'could_not_establish'
        result = QuietResult(False, ((reason, 1),))
    except PreflightDamaged:
        reason = 'damaged' if _collect_all else 'could_not_read'
        result = QuietResult(False, ((reason, 1),))
    except (sqlite3.Error, ValueError, TypeError, KeyError, AttributeError, RecursionError, OverflowError):
        reason = 'check_failed' if _collect_all else 'could_not_read'
        result = QuietResult(False, ((reason, 1),))
    finally:
        if started:
            try:
                MoveInspectionOperations(db).rollback_snapshot()
            except sqlite3.Error:
                reason = 'check_failed' if _collect_all else 'could_not_read'
                result = QuietResult(False, ((reason, 1),))
    return result



def put_back_quiet_check(db, evidence=None, *, payload_sql, host_reader=None):
    """Count other live work even when a row will be carried back unchanged."""
    try:
        result = quiet_check(db, evidence, payload_sql=payload_sql, host_reader=host_reader, _collect_all=True)
    except Exception:
        return QuietResult(False, (('check_failed', 1),))
    reasons = tuple((code, count) for code, count in result.reasons if code not in _PUT_BACK_CARRIED)
    return QuietResult(not reasons, reasons)
