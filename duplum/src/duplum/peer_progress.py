"""Additive server-observed times for existing shared peer executions.

This is not a provider proof verifier. Call record only for a new observation
from an already-verified exact source. Startup scans, historical receipt
replays, labels and timers cannot supply a new observation. Callers hold the
store lock and the normal owner-namespace write authorization. Writes require
an active caller-owned SQLite transaction. This module does not commit, change
execution or capture, retain payloads, or authorize a launch.

ProgressClockError means progress is unavailable for that observation. Future
callers must handle it separately from the already-verified provider event so a
clock failure does not roll back completion or restore an execution fence.
"""
import json
import math
import sys
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone

from duplum import peer_lifecycle
from duplum.delivery_records import DeliveryRecords
from duplum.joint_records import JointRecords


UNAVAILABLE_LINE = 'Peer progress namespace check unavailable; count=%d.'
UNAVAILABLE_COUNT_LIMIT = (1 << 63) - 1
_unavailable_count = 0
_unavailable_count_lock = threading.Lock()


def unavailable_count():
    """Process-local diagnostic count; no request IDs or retained event history."""
    with _unavailable_count_lock:
        return _unavailable_count


def _report_unavailable():
    global _unavailable_count
    with _unavailable_count_lock:
        _unavailable_count = min(_unavailable_count + 1, UNAVAILABLE_COUNT_LIMIT)
        count = _unavailable_count
    if count & (count - 1):
        return
    try:
        sys.stderr.write(UNAVAILABLE_LINE % count + '\n')
    except Exception:
        pass  # A failed diagnostic sink cannot change the guarded write outcome.


_VERSION = 1
_MAX_UTC_SECONDS = 253402300799  # 9999-12-31T23:59:59Z
_FIELDS = {'claim_issued': 'claim_issued_at', 'accepted': 'accepted_at', 'started': 'started_at',
           'checked': 'last_checked_at', 'ended': 'ended_at'}
_CLAUDE_ATTEMPT = ('mod_enrollment', 'mod_generation', 'mod_attempt_id')
_EXECUTION = ('reserved', 'submitted', 'running', 'uncertain', *peer_lifecycle.TERMINAL)
_CAPTURE = ('pending', 'captured', 'unusable', 'withheld')


class ProgressError(ValueError):
    """Progress cannot be safely read or added to this execution."""


class ProgressClockError(ProgressError):
    """The observation clock is invalid or moved backward; no progress was written."""


def _uuid(value):
    try:
        return isinstance(value, str) and str(uuid.UUID(value)) == value
    except ValueError:
        return False


def _timestamp(value):
    return type(value) in (int, float) and 0 < value <= _MAX_UTC_SECONDS and math.isfinite(value)


def _turn(value):
    if not isinstance(value, str) or not 0 < len(value) <= 128 or any(ord(char) < 32 for char in value):
        return False
    try:
        value.encode('utf-8')
    except UnicodeError:
        return False
    return True


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ProgressError('Peer progress evidence contains duplicate fields.')
    return result


def _evidence(raw):
    try:
        value = json.loads(raw, object_pairs_hook=_unique)
    except (ValueError, TypeError, RecursionError):
        raise ProgressError('Peer progress evidence is invalid.') from None
    if not isinstance(value, dict):
        raise ProgressError('Peer progress evidence is invalid.')
    return value


def _snapshot(db, transport_id):
    if not _uuid(transport_id):
        raise ProgressError('Invalid peer transport identifier.')
    admission = peer_lifecycle.exact_admission(db, transport_id)
    if admission is None or admission[3] != 2:
        raise ProgressError('Progress requires one exact shared v2 peer admission.')
    agent, created, launched, _ = admission
    row = DeliveryRecords._borrowed(db).progress_execution(transport_id)
    if (row is None or row[:2] != (agent, created) or not isinstance(agent, str)
            or agent[:2] not in ('c:', 'x:') or not _uuid(agent[2:]) or not _timestamp(created)
            or (launched is not None and not _timestamp(launched))):
        raise ProgressError('Progress requires a durable execution matching the immutable peer admission.')
    execution, capture, raw = row[2:]
    if execution not in _EXECUTION or capture not in _CAPTURE:
        raise ProgressError('Peer progress requires recognized durable lifecycle states.')
    evidence = _evidence(raw)
    if 'progress' in evidence:
        progress = evidence['progress']
        if (not isinstance(progress, dict) or set(progress) != {'version', *_FIELDS.values()}
                or type(progress['version']) is not int or progress['version'] != _VERSION):
            raise ProgressError('Unexpected peer progress schema.')
        populated = [value for key, value in progress.items() if key != 'version' and value is not None]
        lower_bound = max(created, launched) if launched is not None else created
        if (any(not _timestamp(value) or value < lower_bound for value in populated)
                or (populated and (launched is None or evidence.get('launched') is not True))
                or (progress['ended_at'] is not None and execution != 'completed')
                or (progress['claim_issued_at'] is not None and not agent.startswith('c:'))):
            raise ProgressError('Peer progress conflicts with its durable execution.')
        for observation, field in _FIELDS.items():
            if progress[field] is not None:
                keys = _binding_fields(agent, observation, evidence)
                _check_binding(keys, evidence, {key: evidence.get(key) for key in keys})
    else:
        progress = dict.fromkeys(_FIELDS.values()) | {'version': _VERSION}
    return admission, execution, capture, raw, evidence, progress


def load(db, transport_id):
    """Read one exact shared v2 peer's versioned facts without writing."""
    return dict(_snapshot(db, transport_id)[-1])


def _iso(value):
    if value is None:
        return None
    return (datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=value)).isoformat(timespec='seconds')


def _elapsed(value, now):
    if not _timestamp(now) or now < value:
        return None
    seconds = int(now - value)
    for size, unit in ((86400, 'day'), (3600, 'hour'), (60, 'minute'), (1, 'second')):
        if seconds >= size:
            count = seconds // size
            return f"{count} {unit}{'s' if count != 1 else ''} ago"
    return 'just now'


def _when(value, now):
    stamp = _iso(value)
    elapsed = _elapsed(value, now)
    return f'{stamp} ({elapsed})' if elapsed else stamp


def busy_detail(progress, now):
    """Summarize validated open progress without ISO timestamps or other detail."""
    phase = progress['phase']
    field = {'started': 'started_at', 'accepted': 'accepted_at', 'claim_issued': 'claim_issued_at'}.get(phase)
    if field is None:
        return ''
    stamp = progress[field]
    elapsed = _elapsed(datetime.fromisoformat(stamp).timestamp(), now) if stamp is not None else None
    if phase == 'started':
        return (f'Start observed {elapsed}, no end observed.' if elapsed else
                'Start recorded, time unavailable, no end observed.')
    if not elapsed:
        return ''
    prefix = 'Handed to the Claude plugin' if phase == 'claim_issued' else 'Accepted'
    return f'{prefix} {elapsed}, start not observed.'


def public_progress(db, transport_id, *, target, created, row, expired, now):
    """Project exact shared evidence into a bounded, metadata-only public view."""
    admission, execution, capture, _, evidence, dates = _snapshot(db, transport_id)
    agent, admission_created, launched, _ = admission
    provider = 'codex' if agent.startswith('x:') else 'claude'
    if (agent, admission_created, provider) != (target.get('agent_id'), created, target.get('provider')):
        raise ProgressError('Peer progress target does not match its admission.')
    if row is not None and row.get('identity_revision') != target.get('identity_revision'):
        raise ProgressError('Peer progress target revision does not match its transport.')
    turn = 'bound_turn' if provider == 'codex' else 'mod_turn'
    if execution in ('running', 'completed') or evidence.get(turn) not in (None, ''):
        keys = _binding_fields(agent, 'started', evidence)
        _check_binding(keys, evidence, {key: evidence.get(key) for key in keys})
        if row is not None and any(row.get(key) != evidence.get(key) for key in keys):
            raise ProgressError('Peer progress turn does not match its transport.')
    if execution in ('submitted', 'running', 'completed', 'retired') and (launched is None or evidence.get('launched') is not True):
        raise ProgressError('Peer progress requires the original dispatch evidence.')

    dates = {key: dates[key] for key in _FIELDS.values()}
    if provider == 'claude':
        dates['last_checked_at'] = None
    started = dates['started_at']
    ended = dates['ended_at']
    reason, waiting = None, False
    if execution == 'retired':
        phase = 'retired'
        dismissed = (isinstance(evidence.get('owner_retirement'), dict)
                     and evidence['owner_retirement'].get('source') == peer_lifecycle.DISMISS_SOURCE)
        summary = ('Motet released its reservation for this chat after no confirmation. The recipient may still act '
                   'on the request; a late reply stays in its chat.'
                   if isinstance(evidence.get('automatic_release'), dict) else
                   peer_lifecycle.DISMISS_MESSAGE if dismissed else
                   'The owner cleared this request. What the recipient did with it is unknown.')
    elif execution == 'dropped':
        phase = 'not_sent'
        summary = ('The Claude plugin reported that the request did not start.' if provider == 'claude' and launched is not None
                   else 'Not sent.')
    elif execution == 'completed':
        phase = 'ended'
        summary = f'End observed at {_when(ended, now)}.' if ended is not None else 'End recorded; end time unavailable.'
        if capture == 'withheld':
            summary = 'Finished; reply withheld. ' + summary
        elif capture == 'unusable':
            summary = 'Finished; reply unavailable. ' + summary
        elif expired or row is None or row.get('state') == 'unknown' and row.get('tracking_stopped'):
            summary += ' Reply unavailable.'
        elif capture == 'pending':
            summary += ' Reply not verified yet.'
    elif peer_lifecycle.waiting_for_owner(admission, row, execution, capture, evidence, now):
        phase, waiting = 'accepted', True
        name = target.get('name')
        name = name.strip()[:120] if isinstance(name, str) and name.strip() else 'this chat'
        summary = f"Codex accepted the message for {name}. Motet hasn't seen it start."
    elif execution == 'uncertain' or row is not None and (row.get('state') in ('unknown', 'expired') or row.get('tracking_stopped')):
        phase = 'held'
        retained_hold = evidence.get('codex_retention_hold') == peer_lifecycle.CODEX_RETENTION_HOLD
        reason = ('Motet stopped tracking this request at the 24-hour limit before an end was observed.'
                  if retained_hold else 'Delivery or completion could not be verified.')
        summary = reason
    elif execution == 'running':
        phase = 'started'
        summary = (f'Start observed at {_when(started, now)}.' if started is not None else
                   'Start recorded; start time unavailable.')
        summary += ' No end observed.'
    elif execution == 'submitted' and dates['accepted_at'] is not None:
        phase = 'accepted'
        summary = f'Accepted by the app at {_when(dates["accepted_at"], now)}. Start not observed.'
    elif execution == 'submitted' and provider == 'claude' and (row is not None or dates['claim_issued_at'] is not None):
        keys = _binding_fields(agent, 'claim_issued', evidence)
        receipt = row if row is not None else evidence
        _check_binding(keys, evidence, {key: receipt.get(key) for key in keys})
        phase = 'claim_issued'
        issued = dates['claim_issued_at']
        summary = (f'Handed to the Claude plugin at {_when(issued, now)}.' if issued is not None else
                   'Handed to the Claude plugin.')
        summary += ' Not confirmed as submitted.'
    elif expired or row is None:
        phase = 'unavailable'
        summary = ('This request is older than 24 hours and its text is no longer kept. No end was verified.' if expired else
                   "This request's record is unavailable. No end was verified.")
    elif execution == 'reserved' and launched is None:
        phase, summary = 'waiting_dispatch', 'Waiting to be sent.'
    else:
        phase, summary = 'unavailable', 'Sent. Not confirmed as accepted by the app.'
    if phase in ('started', 'accepted', 'claim_issued') and not waiting and _timestamp(now) and now - created > 900:
        summary += ' If that turn has stopped, the owner can clear this request.'
    return {'version': _VERSION, 'provider': provider, 'phase': phase,
            **{key: _iso(value) for key, value in dates.items()}, 'summary': summary, 'held_reason': reason}


def _require_transaction(db):
    if not db.in_transaction:
        raise ProgressError('A caller-owned transaction is required for peer progress writes.')


def _write(db, transport_id, snapshot, progress):
    admission, execution, capture, raw, evidence, _ = snapshot
    agent, created, _, _ = admission
    try:
        updated = json.dumps(dict(evidence, progress=progress), sort_keys=True, allow_nan=False)
    except (ValueError, RecursionError):
        raise ProgressError('Peer progress cannot preserve the existing evidence.') from None
    result = DeliveryRecords._borrowed(db).replace_progress_evidence(updated, transport_id, agent, created, execution, capture, raw)
    if result.rowcount != 1:
        raise ProgressError('Peer execution changed before progress could be written.')


def migrate(db, transport_id):
    """Initialize one exact row idempotently without inventing historical dates."""
    _require_transaction(db)
    snapshot = _snapshot(db, transport_id)
    evidence, progress = snapshot[-2:]
    if 'progress' not in evidence:
        _write(db, transport_id, snapshot, progress)
    return dict(progress)


def _binding_fields(agent, observation, evidence):
    preturn = observation == 'accepted'
    if agent.startswith('c:'):
        keys = _CLAUDE_ATTEMPT
        if observation != 'claim_issued' and (not preturn or evidence.get('mod_turn') not in ('', None)):
            keys += ('mod_turn',)
    else:
        if observation == 'claim_issued':
            raise ProgressError('Only Claude has a dispatch claim observation.')
        keys = () if preturn and evidence.get('bound_turn') in ('', None) else ('bound_turn',)
    return keys


def _check_binding(keys, evidence, binding):
    if (not isinstance(binding, dict) or set(binding) != set(keys)
            or any(not (_uuid(binding[key]) if key in _CLAUDE_ATTEMPT else _turn(binding[key]))
                   or evidence.get(key) != binding[key] for key in keys)):
        raise ProgressError('Progress does not match the original durable provider binding.')


def record(db, transport_id, observation, *, agent, created, binding, fresh, clock=time.time):
    """Record a newly verified fact. Supply a server clock, never provider time.

    For a pre-turn Codex accept, binding is empty. A Claude claim or pre-turn
    accept supplies its original enrollment, generation and attempt. Bound
    observations also supply the exact native turn. An accept requires its own
    verified source observation. Claim issuance never fills accepted_at.
    """
    _require_transaction(db)
    if fresh is not True or not isinstance(observation, str) or observation not in _FIELDS:
        raise ProgressError('A new verified provider observation is required.')
    snapshot = _snapshot(db, transport_id)
    admission, execution, _, _, evidence, progress = snapshot
    target, admission_created, launched, _ = admission
    if not _timestamp(created) or (agent, created) != (target, admission_created):
        raise ProgressError('Observation identity does not match the immutable peer admission.')
    if launched is None or evidence.get('launched') is not True or execution in ('reserved', 'dropped', 'retired'):
        raise ProgressError('Progress requires a dispatched execution eligible for this observation.')
    if observation == 'ended' and execution != 'completed':
        raise ProgressError('An end observation requires exact durable completion.')
    _check_binding(_binding_fields(target, observation, evidence), evidence, binding)
    field = _FIELDS[observation]
    if field != 'last_checked_at' and progress[field] is not None:
        return dict(progress)
    if observation == 'claim_issued' and (execution != 'submitted' or evidence.get('mod_turn')):
        raise ProgressError('A new claim observation requires a submitted attempt without a native turn.')
    try:
        now = clock()
    except Exception:
        raise ProgressClockError('Peer progress observation clock is unavailable.') from None
    lower_bound = max([admission_created, launched] + [value for key, value in progress.items()
                                                      if key != 'version' and value is not None])
    if not _timestamp(now) or now < lower_bound:
        raise ProgressClockError('Peer progress observation clock is invalid or moved backward.')
    if progress[field] == now:
        return dict(progress)
    updated = dict(progress, **{field: now})
    _write(db, transport_id, snapshot, updated)
    return updated


def _store_observation(store, row, observation=None):
    """Optional metadata savepoint; callers supply already verified source facts.

    The store's normal namespace classifier remains authoritative. A progress
    failure is isolated from an outer lifecycle transaction where SQLite permits
    that; if SQLite aborted that entire transaction, never conceal the failure.
    """
    if (row.get('origin') != 'peer' or row.get('bridge_version') != 2
            or not isinstance(row.get('request_id'), str)):
        return False
    import sqlite3
    with store.reservation.host_scope(), store.lock:
        db = store.db
        outer = db.in_transaction
        try:
            if JointRecords(db).reserved(row['request_id'], lambda ident: store.reservation.reserved(ident)):
                return False
        except Exception:
            _report_unavailable()
            if outer and not db.in_transaction:
                raise
            return False  # Optional metadata cannot weaken an unavailable fence.
        point = 'peer_progress_' + uuid.uuid4().hex
        try:
            DeliveryRecords._borrowed(db).progress_savepoint(point)
        except sqlite3.Error:
            if outer and not db.in_transaction:
                raise
            return False
        try:
            current = _snapshot(db, row['request_id'])
            admission = current[0]
            if (row.get('agent'), row.get('created')) != admission[:2]:
                raise ProgressError('The progress caller does not match the exact admission.')
            if observation is None:
                migrate(db, row['request_id'])
            else:
                keys = _binding_fields(admission[0], observation, current[-2])
                binding = {key: row.get(key) for key in keys}
                record(db, row['request_id'], observation, agent=row['agent'], created=row['created'],
                       binding=binding, fresh=True,
                       clock=getattr(store, '_peer_progress_clock', None) or time.time)
            DeliveryRecords._borrowed(db).progress_release(point)
            return True
        except (ProgressError, sqlite3.Error):
            if not db.in_transaction:
                if outer:
                    raise  # The surrounding lifecycle commit must not claim success.
                return False
            DeliveryRecords._borrowed(db).progress_rollback(point)
            DeliveryRecords._borrowed(db).progress_release(point)
            return False
        except BaseException:
            if db.in_transaction:
                DeliveryRecords._borrowed(db).progress_rollback(point)
                DeliveryRecords._borrowed(db).progress_release(point)
            raise


def ensure(store, row):
    """Initialize nulls only, within the guarded store write boundary."""
    return _store_observation(store, row)


def observe(store, row, observation):
    """Called only by fresh verified provider callbacks, never reads or replay."""
    if observation not in _FIELDS:
        return False
    return _store_observation(store, row, observation)
