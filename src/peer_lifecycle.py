"""Durable execution ownership, separate from expiring message content.

Verified completion/drop or explicit owner retirement releases ownership. Retirement
is policy only: it does not establish any provider outcome. Connection loss and
elapsed retention never imply that a provider discarded its native input. No I/O on import.
"""
import hashlib
import json
import math
import uuid
import time

TERMINAL = ('completed', 'dropped', 'retired')
OPEN = ('submitted', 'running', 'uncertain')
RETIRE_REASON = 'owner_requested_clear_unresolved_attempt'
RETIRE_MESSAGE = ('This attempt was retired by the owner. Provider outcome remains unknown; '
                  'late replies are withheld. Nothing was cancelled or resent.')
# An open delivery is released after 30 minutes without confirmation, counted from when Motet first saw it
# launched, moved forward by observed progress only (the first start; a Codex turn's transcript writes).
RELEASE_WAIT = 1800
AUTO_RELEASE_REASON = 'no_confirmation_after_deadline'
AUTO_RELEASE_SOURCE = 'automatic_release'
AUTO_RELEASE_MESSAGE = ('Motet released its reservation for this chat after no confirmation. The recipient may '
                        'still act on the request; a late reply stays in its chat.')
_RELEASE_VERSION = 1
RELEASED_WINDOW = 86400
DROP_MESSAGE = 'The native input was dropped before it started. Nothing was resubmitted.'
# A message queued for a quiet Codex chat waits for the owner to open the chat or dismiss it (never auto-released).
DISMISS_SOURCE = 'owner_dismissed_waiting'
WAIT_LIMIT = 86400
WAIT_RELEASE_REASON = 'waiting_message_not_opened_in_a_day'
DISMISS_MESSAGE = ('The owner dismissed this message before the chat was opened. Codex may still hold it; '
                   'nothing was resent.')
CODEX_RETENTION_HOLD = 'Content retention passed before an end was observed.'
HOLD_NOTICE_DELAY = 300
_HOLD_VERSION = 1
MAX_RESERVATIONS = 200000  # Both immutable ledgers are individually capped at 100000.
MAX_EVENTS, EVENT_RETENTION = 2048, 86400


def schema(db):
    db.execute('''CREATE TABLE IF NOT EXISTS peer_execution (
        request_id TEXT PRIMARY KEY, agent TEXT NOT NULL, created REAL NOT NULL,
        execution TEXT NOT NULL, capture TEXT NOT NULL, evidence TEXT NOT NULL)''')
    db.execute('CREATE INDEX IF NOT EXISTS peer_execution_agent ON peer_execution(agent,execution)')
    index = db.execute("SELECT sql FROM sqlite_master WHERE type='index' AND name='peer_execution_active_created'").fetchone()
    if index and "'retired'" not in index[0]:
        db.execute('DROP INDEX peer_execution_active_created')
    db.execute("CREATE INDEX IF NOT EXISTS peer_execution_active_created ON peer_execution(created) WHERE execution NOT IN ('completed','dropped','retired')")
    db.execute('''CREATE TABLE IF NOT EXISTS peer_execution_events (
        event_id TEXT PRIMARY KEY, request_id TEXT NOT NULL, kind TEXT NOT NULL,
        reason TEXT NOT NULL, received REAL NOT NULL, occurred REAL,
        before_state TEXT NOT NULL, after_state TEXT NOT NULL, fingerprint TEXT NOT NULL)''')


def metadata(db, request_id=None):
    result = {}
    suffix, params = (' WHERE transport_id=?', (request_id,)) if request_id is not None else ('', ())
    for tid, target, created, launched in db.execute('SELECT transport_id,target,created,launched FROM shared_bridge_requests' + suffix, params):
        result[tid] = (target, created, launched, 2)
    for tid, runtime, native, created, launched in db.execute('''SELECT r.transport_id,p.runtime,p.session,r.created,r.launched
            FROM peer_requests r LEFT JOIN peer_principals p ON p.id=r.target''' + (' WHERE r.transport_id=?' if request_id is not None else ''), params):
        result.setdefault(tid, ((('c:' if runtime == 'claude' else 'x:') + native) if native else '', created, launched, 1))
    return result


def exact_admission(db, request_id):
    admission = metadata(db, request_id).get(request_id)
    if admission is None:
        return None
    other = 'peer_requests' if admission[3] == 2 else 'shared_bridge_requests'
    if db.execute(f'SELECT 1 FROM {other} WHERE transport_id=?', (request_id,)).fetchone():
        return None
    return admission


def get(db, request_id):
    r = db.execute('SELECT agent,created,execution,capture,evidence FROM peer_execution WHERE request_id=?', (request_id,)).fetchone()
    return dict(request_id=request_id, agent=r[0], created=r[1], execution=r[2], capture=r[3], evidence=json.loads(r[4])) if r else None


def _hold_timestamp(value):
    return type(value) in (int, float) and 0 < value <= 253402300799


def _canonical_uuid(value):
    try:
        return isinstance(value, str) and len(value) == 36 and str(uuid.UUID(value)) == value
    except ValueError:
        return False


def hold_episode(record):
    """Return validated metadata for a current hold, including no message content."""
    if (not isinstance(record, dict) or record.get('execution') != 'uncertain'
            or record.get('capture') == 'captured'):
        return None
    evidence = record.get('evidence')
    if not isinstance(evidence, dict) or evidence.get('launched') is not True:
        return None
    hold = evidence.get('hold')
    if (not isinstance(hold, dict) or set(hold) != {'version', 'episode_id', 'since', 'due_at'}
            or type(hold['version']) is not int or hold['version'] != _HOLD_VERSION
            or not _canonical_uuid(hold['episode_id'])):
        return None
    since, due = hold['since'], hold['due_at']
    created = record.get('created')
    if (not all(_hold_timestamp(value) for value in (created, since, due))
            or since < created or due != since + HOLD_NOTICE_DELAY):
        return None
    return dict(episode_id=hold['episode_id'], since=since, due_at=due)


def begin_hold_episode(evidence, *, created, launched, now):
    """Record an observed transition in the caller's lifecycle write."""
    evidence.pop('hold', None)
    if all(_hold_timestamp(value) for value in (created, launched, now)) and created <= launched <= now:
        due = now + HOLD_NOTICE_DELAY
        if _hold_timestamp(due):
            evidence['hold'] = dict(version=_HOLD_VERSION, episode_id=str(uuid.uuid4()), since=now, due_at=due)


def release_clock(evidence):
    """The stored release clock of an open delivery, or None when absent or malformed."""
    clock = evidence.get('release') if isinstance(evidence, dict) else None
    if (not isinstance(clock, dict) or clock.get('version') != _RELEASE_VERSION
            or not all(_hold_timestamp(clock.get(key)) for key in ('seen_at', 'deadline'))
            or clock['deadline'] < clock['seen_at']):
        return None
    for key in ('start_seen_at', 'progress_at', 'receipt_wait_until'):
        if key in clock and not _hold_timestamp(clock[key]):
            return None
    return clock


def release_due(evidence):
    """When an open delivery may be released: its deadline, or a later reported receipt wait."""
    clock = release_clock(evidence)
    if clock is None:
        return None
    return max(clock['deadline'], clock.get('receipt_wait_until', 0))


def advance_release(evidence, execution, now, *, progress_at=None):
    """Set the clock once for an open launched delivery and move it forward on observed progress only.

    Returns True when the evidence changed. Restarts, state changes and repeated reports never move it.
    """
    if execution not in OPEN or evidence.get('launched') is not True or not _hold_timestamp(now):
        return False
    before = evidence.get('release')
    clock = release_clock(evidence)
    if clock is None:
        seen = now
        hold = evidence.get('hold')
        # A dated hold from the earlier version keeps the time Motet observed it; nothing is backdated further.
        if isinstance(hold, dict) and _hold_timestamp(hold.get('since')) and hold['since'] <= now:
            seen = hold['since']
        clock = dict(version=_RELEASE_VERSION, seen_at=seen, deadline=seen + RELEASE_WAIT)
    else:
        clock = dict(clock)
    if execution == 'running' and 'start_seen_at' not in clock:
        clock['start_seen_at'] = now
        clock['deadline'] = max(clock['deadline'], now + RELEASE_WAIT)
    if (execution == 'running' and _hold_timestamp(progress_at) and progress_at <= now
            and progress_at > clock.get('progress_at', 0)):
        clock['progress_at'] = progress_at
        clock['deadline'] = max(clock['deadline'], progress_at + RELEASE_WAIT)
    evidence['release'] = clock
    return clock != before


def note_receipt_wait(evidence):
    """A connected plugin reported a saved receipt: wait once, until the deadline plus one more period."""
    clock = release_clock(evidence)
    if clock is None or 'receipt_wait_until' in clock:
        return False
    evidence['release'] = dict(clock, receipt_wait_until=clock['deadline'] + RELEASE_WAIT)
    return True


def retired_message(record):
    evidence = record.get('evidence') if isinstance(record, dict) else None
    if isinstance(evidence, dict) and isinstance(evidence.get('automatic_release'), dict):
        return AUTO_RELEASE_MESSAGE
    owner = evidence.get('owner_retirement') if isinstance(evidence, dict) else None
    if isinstance(owner, dict) and owner.get('source') == DISMISS_SOURCE:
        return DISMISS_MESSAGE
    return RETIRE_MESSAGE


def held_for_owner(row, execution, capture, evidence):
    """A message queued for a quiet Codex chat that Codex accepted and that has not been seen to start. It is judged
    from the durable record, so it holds after the payload row is pruned too, and after an Open that started nothing.
    It stays the owner's to dismiss and keeps the chat reserved until WAIT_LIMIT after acceptance (held_until),
    because Codex may still hold it. A payload row, when there is one, must agree. Open needs waiting_for_owner."""
    progress = evidence.get('progress') if isinstance(evidence, dict) else None
    if not (isinstance(evidence, dict) and evidence.get('codex_quiet') is True and evidence.get('launched') is True
            and not evidence.get('bound_turn') and execution in ('submitted', 'uncertain') and capture != 'captured'
            and isinstance(progress, dict) and _hold_timestamp(progress.get('accepted_at'))
            and progress.get('started_at') is None):
        return False
    return row is None or (
        isinstance(row, dict) and row.get('origin') == 'peer' and row.get('bridge_version') == 2
        and isinstance(row.get('agent'), str) and row['agent'].startswith('x:')
        and isinstance(row.get('codex_quiet'), dict) and row.get('launched') is True
        and not row.get('bound_turn') and not row.get('settled') and not row.get('execution_outcome'))


def held_until(evidence):
    """When a held message is freed if the owner never clicked: a day after Codex accepted it (the owner's decision)."""
    return evidence['progress']['accepted_at'] + WAIT_LIMIT


def waiting_for_owner(row, execution, capture, evidence):
    """A held message whose chat Motet still follows, so the owner may open it: its row is kept, still queued, the
    log still tracked. Only Open uses it; the notice, the sender's wording, Dismiss and the release use the hold."""
    return (row is not None and held_for_owner(row, execution, capture, evidence) and row.get('state') == 'queued'
            and not row.get('tracking_stopped') and execution == 'submitted' and capture == 'pending')


def recent_releases(db, now, *, enrollment=None, automatic_only=False, limit=32):
    """Released attempts from the last day, newest first, as metadata only (no message content)."""
    out = []
    for tid, agent, raw in db.execute("SELECT request_id,agent,evidence FROM peer_execution "
                                      "WHERE execution='retired' ORDER BY created DESC LIMIT 512"):
        try:
            evidence = json.loads(raw)
        except (ValueError, TypeError, RecursionError):
            continue
        if not isinstance(evidence, dict):
            continue
        automatic = isinstance(evidence.get('automatic_release'), dict)
        if automatic_only and not automatic:
            continue
        decision = evidence.get('automatic_release') if automatic else evidence.get('owner_retirement')
        decided = decision.get('decided_at') if isinstance(decision, dict) else None
        if not _hold_timestamp(decided) or decided < now - RELEASED_WINDOW:
            continue
        if enrollment is not None and evidence.get('mod_enrollment') != enrollment:
            continue
        # A message that waited a day for the owner to open its quiet chat: the release recorded that reason.
        waited = automatic and decision.get('reason') == WAIT_RELEASE_REASON
        out.append(dict(transport_id=tid, agent=agent, decided_at=decided, automatic=automatic,
                        attempt_id=evidence.get('mod_attempt_id'), waited=waited))
        if len(out) == limit:
            break
    return out


def is_retired(db, request_id):
    row = get(db, request_id)
    return bool(row and row['execution'] == 'retired')


def is_terminal(db, request_id):
    row = get(db, request_id)
    return bool(row and row['execution'] in TERMINAL)


def withheld_message(*, gap, interrupted):
    if interrupted:
        if gap:
            return 'The identified Codex turn was interrupted, and transcript gaps prevent a trustworthy reply. Its reply is withheld.'
        return 'The identified Codex turn was interrupted. Its reply is withheld.'
    if gap:
        return 'The identified turn ended, but transcript gaps prevent a trustworthy reply; its reply is withheld.'
    return 'The identified turn ended, but its reply could not be safely captured and is withheld.'


def project_terminal(db, request_id, row):
    """A stale transport copy cannot revive released, permanently withheld input."""
    record = get(db, request_id)
    if record and record['execution'] == 'completed' and record['capture'] == 'withheld':
        gap = record['evidence'].get('codex_gap_seen') is True
        interrupted = record['evidence'].get('codex_abort_seen') is True
        row.update(state='unknown', reply='', candidate_reply='', final='', final_turn='', tracking_stopped=True,
                   execution_outcome='completed', settled=True, capture_disposition='withheld',
                   error=withheld_message(gap=gap, interrupted=interrupted))
        if gap:
            row.update(codex_gap_seen=True, codex_gap_needs_envelope=True)
        return True
    if record and record['execution'] == 'dropped':
        # A row that already failed before dispatch keeps its own reason; the general wording is for rows without one.
        reason = row['error'] if row.get('state') == 'failed' and isinstance(row.get('error'), str) and row['error'] else DROP_MESSAGE
        row.update(state='failed', reply='', candidate_reply='', final='', final_turn='', tracking_stopped=True,
                   execution_outcome='dropped', settled=True,
                   capture_disposition='withheld', error=reason)
        return True
    return project_retired(db, request_id, row)


def project_retired(db, request_id, row):
    """Suppress mutable payload state without asserting provider completion."""
    record = get(db, request_id)
    if not record or record['execution'] != 'retired':
        return False
    row.update(state='unknown', reply='', candidate_reply='', final='', final_turn='', tracking_stopped=True,
               capture_disposition='withheld', error=retired_message(record))
    row.pop('settled', None)
    row.pop('execution_outcome', None)
    return True


def retire(db, transport_id, owner_reason, *, expected_agent=None, source='offline_owner_decision', deadline=None):
    """Owner action, or Motet's automatic release; caller holds the service lock and an exclusive transaction.

    Preserve immutable admission/launch and attempt receipts. No native I/O and
    no completion claim. The explicit reason is a metadata code, never user text.
    """
    automatic = source == AUTO_RELEASE_SOURCE
    if owner_reason not in ((AUTO_RELEASE_REASON, WAIT_RELEASE_REASON) if automatic else (RETIRE_REASON,)):
        raise ValueError('Retirement requires the explicit decision code.')
    if source not in ('offline_owner_decision', 'online_owner_decision', DISMISS_SOURCE, AUTO_RELEASE_SOURCE):
        raise ValueError('Retirement requires a fixed decision source.')
    if automatic and not _hold_timestamp(deadline):
        raise ValueError('Automatic release requires its stored deadline.')
    identities = db.execute('SELECT target,created,launched FROM shared_bridge_requests WHERE transport_id=?',
                            (transport_id,)).fetchall()
    legacy = db.execute('SELECT transport_id FROM peer_requests WHERE transport_id=?', (transport_id,)).fetchall()
    if len(identities) + len(legacy) != 1:
        raise ValueError('Retirement requires one exact immutable admission.')
    meta = metadata(db, transport_id).get(transport_id)
    if (not meta or not meta[0] or meta[2] is None
            or expected_agent is not None and meta[0] != expected_agent):
        raise ValueError('Retirement requires the original launched recipient identity.')
    schema(db)
    old = get(db, transport_id)
    if old and (old['agent'] != meta[0] or old['created'] != meta[1]):
        raise ValueError('Retirement identity conflicts with its immutable admission.')
    if old and old['execution'] == 'retired':
        # Either decision already released this attempt; a second one changes nothing.
        if not (isinstance(old['evidence'].get('owner_retirement'), dict)
                or isinstance(old['evidence'].get('automatic_release'), dict)):
            raise ValueError('Retirement conflicts with its original decision.')
        return old
    if old and old['execution'] in TERMINAL:
        raise ValueError('A verified terminal attempt cannot be retired.')
    raw = db.execute('SELECT data FROM requests WHERE id=?', (transport_id,)).fetchone()
    try:
        row = json.loads(raw[0]) if raw else None
    except (ValueError, TypeError):
        row = None
    if not valid_payload(transport_id, row, meta):
        row = dict(request_id=transport_id, agent=meta[0], state='unknown')
    reconcile(db, row, meta)
    old = get(db, transport_id)
    if old['execution'] in TERMINAL or old['capture'] == 'captured':
        raise ValueError('A verified terminal attempt cannot be retired.')
    evidence = dict(old['evidence'])
    evidence.pop('hold', None)
    if automatic:
        # Re-checked inside this transaction: an end or a receipt wait recorded first wins.
        due = release_due(evidence)
        if old['execution'] not in OPEN or due is None or due != deadline or time.time() < due:
            raise ValueError('The delivery is no longer due for automatic release.')
        evidence['automatic_release'] = dict(reason=owner_reason, decided_at=time.time(), deadline=deadline,
                                             provider_outcome='unknown')
    else:
        evidence['owner_retirement'] = dict(reason=owner_reason, decided_at=time.time(),
                                            source=source, provider_outcome='unknown')
    db.execute("UPDATE peer_execution SET execution='retired',capture='withheld',evidence=? WHERE request_id=?",
               (json.dumps(evidence, sort_keys=True), transport_id))
    if raw:
        project_retired(db, transport_id, row)
        db.execute('UPDATE requests SET data=? WHERE id=?', (json.dumps(row), transport_id))
    record_event(db, transport_id, 'automatic_release' if automatic else 'owner_retirement', owner_reason,
                 old['execution'], 'retired')
    return get(db, transport_id)


def _update_payload(db, request_id, row):
    data = json.dumps(row)
    db.execute('UPDATE requests SET data=? WHERE id=? AND data IS NOT ?', (data, request_id, data))


def reconcile(db, row, meta=None, *, missing_payload=False, write_payload=True, hold_observed=False):
    """Persist a lifecycle update in the caller's transaction. Only live writers opt in to dating holds."""
    payload = row
    tid = row.get('request_id')
    if not write_payload and (meta is None or missing_payload or not isinstance(tid, str)
                              or exact_admission(db, tid) != meta
                              or row != dict(request_id=tid, agent=meta[0], state='unknown')):
        raise ValueError('Metadata-only recovery requires an exact uncertain peer admission.')
    if not isinstance(tid, str):
        return
    old = get(db, tid)
    if meta is None:
        meta = metadata(db, tid).get(tid)
    if meta is None:
        return  # Owner requests have a separate lifecycle.
    target, created, launched, version = meta
    if not target or row.get('agent', target) != target:
        raise ValueError('Peer execution identity requires owner recovery before migration.')
    if old and (old['agent'] != target or not write_payload and old['created'] != created):
        raise ValueError('Peer execution identity conflicts with its immutable admission.')
    if not write_payload and old and old['execution'] in TERMINAL:
        return  # Held bodies cannot revise an already terminal lifecycle.
    if old and old['execution'] in ('retired', 'dropped'):
        project_terminal(db, tid, row)
        # Some callers persist JSON before reconciliation; overwrite that retained
        # copy too. Never recreate an expired payload merely to project retirement.
        _update_payload(db, tid, row)
        if old['execution'] == 'dropped' and old['capture'] != 'withheld':
            db.execute("UPDATE peer_execution SET capture='withheld' WHERE request_id=?", (tid,))
        return
    if old and old['execution'] == 'uncertain' and old['evidence'].get('codex_retention_hold') == CODEX_RETENTION_HOLD:
        return  # A detached tracker cannot revise a retention hold. The owner can still retire it.
    valid_body = write_payload and not missing_payload and valid_payload(tid, row, meta)
    if write_payload and not missing_payload and not valid_body:
        row = dict(request_id=tid, agent=target, state='unknown')
    if row.get('execution_outcome') == 'dropped' and old and (
            old['execution'] in ('running', 'completed')
            or old['evidence'].get('mod_turn') or old['evidence'].get('bound_turn')):
        raise ValueError('A dropped submission contradicts recorded execution evidence.')

    if not old and db.execute('SELECT COUNT(*) FROM peer_execution').fetchone()[0] >= MAX_RESERVATIONS:
        raise ValueError('Peer execution history is full; owner maintenance is required.')
    evidence = dict(old['evidence']) if old else {}
    if row.get('runtime') == 'codex' and (row.get('codex_gap_seen') is True or row.get('codex_gap_needs_envelope') is True):
        evidence['codex_gap_seen'] = True
    if row.get('codex_abort_seen') is True:
        evidence['codex_abort_seen'] = True
    if isinstance(row.get('codex_quiet'), dict):
        evidence['codex_quiet'] = True      # durable: the row (and its quiet evidence) is pruned after a day
    for key in ('mod_enrollment', 'mod_attempt_id', 'mod_generation', 'mod_turn', 'bound_turn', 'lifecycle_protocol',
                'completion_event_id', 'completion_fingerprint', 'answer_event_id', 'answer_fingerprint'):
        value = row.get(key)
        if value is not None and value != '':
            if key in evidence and evidence[key] not in ('', None) and evidence[key] != value:
                raise ValueError('Peer execution receipt conflicts with its original attempt.')
            evidence[key] = value
    if row.get('mod_project'):
        evidence['project_digest'] = hashlib.sha256(row['mod_project'].encode()).hexdigest()
    if launched is not None:
        evidence['launched'] = True
    if row.get('reply') and row.get('state') == 'answered':
        value = hashlib.sha256(row['reply'].encode()).hexdigest()
        if evidence.get('answer_digest') not in (None, value):
            raise ValueError('Peer execution answer conflicts with its original reply.')
        evidence['answer_digest'] = value
    execution = old['execution'] if old else ('uncertain' if launched is not None else 'reserved')
    capture = old['capture'] if old else 'pending'
    if execution not in TERMINAL:
        if row.get('execution_outcome') == 'dropped' or row.get('state') == 'failed' and launched is None:
            execution = 'dropped'
        elif row.get('settled') is True or row.get('execution_outcome') == 'completed' or row.get('state') == 'answered':
            execution = 'completed'
        elif not row.get('state') and launched is None:
            execution = 'dropped'  # Immutable ledger proves dispatch was never authorized.
        elif row.get('state') in ('unknown', 'expired') or not row.get('state'):
            execution = 'uncertain'
        elif row.get('bound_turn') or row.get('mod_turn') or row.get('state') == 'awaiting_reply':
            execution = 'running'
        elif launched is not None:
            execution = 'submitted'
    if execution == 'dropped':
        capture = 'withheld'
    elif capture != 'withheld':
        if row.get('capture_disposition') == 'withheld' or row.get('peer_mixed_input') is True or row.get('peer_context_overflow') is True:
            capture = 'withheld'
        elif row.get('state') == 'answered':
            capture = 'captured'
        elif capture != 'captured' and row.get('capture_disposition') == 'unusable':
            capture = 'unusable'
    progress = row.get('codex_progress_at') if row.get('runtime') == 'codex' and valid_body else None
    advance_release(evidence, execution, time.time(), progress_at=progress)
    if execution != 'uncertain':
        evidence.pop('hold', None)
    elif (hold_observed and valid_body and row['state'] == 'unknown' and capture != 'captured' and old
          and old['execution'] in ('reserved', 'submitted', 'running') and old['created'] == created
          and launched is not None and target[:2] in ('x:', 'c:') and _canonical_uuid(target[2:])
          and _canonical_uuid(tid) and exact_admission(db, tid) == meta):
        begin_hold_episode(evidence, created=created, launched=launched, now=time.time())
    values = (tid, target, created, execution, capture, json.dumps(evidence, sort_keys=True))
    db.execute('''INSERT OR REPLACE INTO peer_execution SELECT ?,?,?,?,?,?
        WHERE NOT EXISTS (SELECT 1 FROM peer_execution
            WHERE request_id=? AND agent=? AND created=? AND execution=? AND capture=? AND evidence=?)''',
               values + values)
    if write_payload and execution == 'completed' and capture == 'withheld':
        # Merge and validate later protocol receipts above before suppressing the
        # public payload. Unlike retirement, completion can gain native receipts.
        project_terminal(db, tid, payload)
        _update_payload(db, tid, payload)


def valid_payload(tid, row, meta):
    """A mutable JSON blob is not proof merely because a field is truthy."""
    target, created, launched, version = meta
    if (not isinstance(row, dict) or row.get('request_id') != tid or row.get('agent') != target
            or row.get('origin') != 'peer' or type(row.get('bridge_version', 1)) is not int
            or row.get('bridge_version', 1) != version
            or type(row.get('created')) not in (int, float) or not math.isfinite(row['created'])
            or row['created'] != created or type(row.get('launched')) is not bool
            or row['launched'] != (launched is not None)
            or row.get('state') not in ('sending', 'queued', 'awaiting_reply', 'quarantined', 'unknown', 'expired', 'failed', 'answered')
            or row.get('runtime') != ('claude' if target.startswith('c:') else 'codex')):
        return False
    for flag in ('settled', 'peer_mixed_input', 'peer_context_overflow', 'tracking_stopped', 'codex_gap_seen', 'codex_abort_seen'):
        if flag in row and type(row[flag]) is not bool:
            return False
    if row.get('codex_abort_seen') is True and (row['runtime'] != 'codex' or row.get('settled') is not True
                                                or row.get('capture_disposition') != 'withheld'):
        return False
    if (row.get('execution_outcome', '') not in ('', 'completed', 'dropped')
            or row.get('capture_disposition', '') not in ('', 'pending', 'captured', 'unusable', 'withheld')
            or type(row.get('lifecycle_protocol', 0)) is not int or row.get('lifecycle_protocol', 0) not in (0, 2)):
        return False
    for name in ('mod_enrollment', 'mod_attempt_id', 'mod_generation', 'completion_event_id', 'answer_event_id'):
        if name in row:
            try:
                if not isinstance(row[name], str) or str(uuid.UUID(row[name])) != row[name]: return False
            except (ValueError, AttributeError):
                return False
    for name in ('mod_project', 'target_project'):
        if name in row and (not isinstance(row[name], str) or not 0 < len(row[name]) <= 4096 or '\x00' in row[name]):
            return False
    if 'mod_project' in row and row.get('mod_project') != row.get('target_project'):
        return False
    for name in ('mod_project', 'target_project', 'mod_turn', 'bound_turn', 'reply'):
        value = row.get(name)
        if isinstance(value, str):
            try:
                value.encode('utf-8')
            except UnicodeError:
                return False
    for name in ('mod_turn', 'bound_turn'):
        if name in row and (not isinstance(row[name], str) or len(row[name]) > 128 or any(ord(c) < 32 for c in row[name])):
            return False
    for name in ('completion_fingerprint', 'answer_fingerprint'):
        if name in row and (not isinstance(row[name], str) or len(row[name]) != 64 or any(c not in '0123456789abcdef' for c in row[name])):
            return False
    if launched is not None and row['runtime'] == 'claude':
        if (row.get('transport') != 'claude_mod'
                or not all(row.get(k) for k in ('mod_enrollment', 'mod_attempt_id', 'mod_generation'))
                or not isinstance(row.get('mod_project'), str) or not row['mod_project']
                or row['mod_project'] != row.get('target_project')):
            return False
    if row.get('execution_outcome') == 'dropped':
        return row['state'] == 'failed' and not row.get('mod_turn') and not row.get('bound_turn')
    if row['state'] == 'failed' and launched is None:
        return True  # Immutable ledger proves no native dispatch was authorized.
    completed = row.get('settled') is True or row.get('execution_outcome') == 'completed' or row['state'] in ('answered', 'quarantined')
    if completed:
        if launched is None or not row['launched']:
            return False
        if row['runtime'] == 'claude':
            if (row.get('transport') != 'claude_mod' or not row.get('mod_turn')
                    or not all(row.get(k) for k in ('mod_enrollment', 'mod_attempt_id', 'mod_generation'))
                    or not isinstance(row.get('mod_project'), str) or not row['mod_project']
                    or row['mod_project'] != row.get('target_project')):
                return False
        elif not row.get('bound_turn'):
            return False
    if row['state'] == 'answered' and (not isinstance(row.get('reply'), str) or len(row['reply']) > 16000 or '\x00' in row['reply']):
        return False
    return True


def migrate(db, *, peer_payload_readable=None):
    for tid, meta in metadata(db).items():
        if peer_payload_readable is not None and not peer_payload_readable(tid):
            reconcile(db, dict(request_id=tid, agent=meta[0], state='unknown'), meta, write_payload=False)
            continue
        raw = db.execute('SELECT data FROM requests WHERE id=?', (tid,)).fetchone()
        try:
            row = json.loads(raw[0]) if raw else None
        except (ValueError, TypeError):
            row = None
        if raw is not None and not valid_payload(tid, row, meta):
            # Bind uncertainty to the immutable ledger ID; never trust an ID or
            # terminal assertion supplied by malformed mutable request JSON.
            row = dict(request_id=tid, agent=meta[0], state='unknown')
        elif raw is None:
            row = dict(request_id=tid)  # Only an absent never-launched row is provably unsubmitted.
        reconcile(db, row, meta, missing_payload=raw is None)


def blockers(db, agent, *, excluding=None):
    rows = db.execute("SELECT request_id,execution,created FROM peer_execution WHERE agent=? AND execution NOT IN ('completed','dropped','retired')", (agent,)).fetchall()
    return [r for r in rows if r[0] != excluding]


def capacity_message(db, request_id, state, now, *, public_id=None, detail='', releasable=True, held=False):
    """One refusal sentence stating when the earlier delivery can be released. It always ends with the
    adapter's required "The new request was not accepted." and names only an ID get_reply can read."""
    tail = ' The new request was not accepted.'
    named = f' (request {public_id})' if public_id else ''
    record = get(db, request_id)
    evidence = record['evidence'] if record else {}
    launched = isinstance(evidence, dict) and evidence.get('launched') is True
    if state in OPEN and launched and exact_admission(db, request_id) is None:
        return "Busy: Motet can't match an earlier message to this chat, so it can't release it by itself." + tail
    if state in ('submitted', 'uncertain') and launched and held:
        # A message held for the owner for its quiet Codex chat (held_for_owner), its log still tracked or not.
        return (f"Busy: an earlier message{named} is waiting; the owner can dismiss it in Motet, or it's freed 24 hours "
                'after Codex accepted it.' + tail)
    if state == 'uncertain' and launched and not releasable:
        # Only a hold the automatic release can verify gets a countdown.
        return f'Busy: an earlier message to this chat is unconfirmed{named}, and Motet can\'t release it by itself.' + tail
    if state == 'uncertain' and launched:
        clock = release_clock(evidence)
        due = release_due(evidence) if clock else now + RELEASE_WAIT
        count = max(1, math.ceil((due - now) / 60))
        minutes = f'{count} minute' + ('' if count == 1 else 's')
        if clock and 'receipt_wait_until' in clock and now >= clock['deadline']:
            return (f'Busy: a reply to an earlier message is still being delivered{named}. '
                    f'Motet can free it within {minutes}.' + tail)
        return (f'Busy: an earlier message to this chat is unconfirmed{named}. '
                f'Motet can free it in about {minutes}.' + tail)
    if public_id:
        return f'Busy with request ({public_id})' + (f'. {detail}' if detail else '') + '.' + tail
    return 'This recipient has an active request.' + tail


def capacity_error(db, agent, now, ttl, *, describe_recipient=None):
    # Dispatch deadlines are applied by the worker. Capacity comes only from
    # durable reservations and their verified terminal states for this recipient.
    # Only recent admissions consume the shared four-slot dispatch window.
    blocked = db.execute("SELECT request_id,execution FROM peer_execution WHERE agent=? AND execution NOT IN ('completed','dropped','retired') ORDER BY created LIMIT 1", (agent,)).fetchone()
    if blocked:
        tid, state = blocked
        if describe_recipient is not None:
            return describe_recipient(tid, state)
        # The transport ID is internal: get_reply cannot read it, so the sentence names no ID here.
        return capacity_message(db, tid, state, now)
    count = db.execute("SELECT COUNT(*) FROM (SELECT 1 FROM peer_execution WHERE execution NOT IN ('completed','dropped','retired') AND created>? LIMIT 4)", (now - ttl,)).fetchone()[0]
    if count >= 4:
        return 'Four peer deliveries from the last 15 minutes are still open. Try again shortly. The new request was not accepted.'
    return None


def record_event(db, request_id, kind, reason, before, after, *, event_id=None, occurred=None, fingerprint=''):
    now = time.time()
    db.execute('DELETE FROM peer_execution_events WHERE received<?', (now - EVENT_RETENTION,))
    if event_id is None:
        # Duplicate legacy reports do not fill the local metadata journal.
        event_id = hashlib.sha256(json.dumps([request_id, kind, reason, before, after]).encode()).hexdigest()
    db.execute('INSERT OR IGNORE INTO peer_execution_events VALUES (?,?,?,?,?,?,?,?,?)',
               (event_id, request_id, kind, reason, now, occurred, before, after, fingerprint))
    db.execute('''DELETE FROM peer_execution_events WHERE event_id IN
        (SELECT event_id FROM peer_execution_events ORDER BY received DESC LIMIT -1 OFFSET ?)''', (MAX_EVENTS,))


def downgrade_ready(db):
    """Administrative preflight: preserve unresolved v2 and owner policy evidence."""
    # Earlier lifecycle implementations do not recognize this terminal policy and
    # can resurrect its reservation or publish a late answer on migration.
    if db.execute("SELECT 1 FROM peer_execution WHERE execution='retired' LIMIT 1").fetchone():
        return False
    if any(json.loads(evidence).get('lifecycle_protocol') == 2 for (evidence,) in db.execute(
            "SELECT evidence FROM peer_execution WHERE execution NOT IN ('completed','dropped','retired')")):
        return False
    for (raw,) in db.execute('SELECT data FROM requests'):
        try:
            row = json.loads(raw)
        except (ValueError, TypeError):
            continue
        if isinstance(row, dict) and row.get('lifecycle_protocol') == 2 and row.get('launched') and not row.get('settled'):
            return False
    return True
