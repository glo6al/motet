"""Private fault reports and replay-safe reservations; no provider or git effects.

SQLite uses the same checked-pathname policy as the self-change store. A process
under the same OS account can still perform an undetectable pathname ABA during
SQLite open; this is not a descriptor-bound SQLite VFS.
"""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import threading
import time

import private_storage

MAX_OPEN = 5
BACKGROUND_LABEL = 'background thread'
ACTIVE_STATES = frozenset(('starting', 'fixing', 'reviewing', 'ready', 'merging',
                           'merge_unknown', 'message_unknown'))
STATES = ACTIVE_STATES | frozenset(('open', 'stopped', 'merged', 'dismissed'))
STOP_STATES = frozenset(('starting', 'fixing', 'reviewing', 'ready', 'message_unknown'))
STOP_NOOP_STATES = frozenset(('merged', 'dismissed', 'stopped'))
# Section 2 permits Dismiss once the push is no longer running, including an
# uncertain result; dismissing the card does not assert that a push was undone.
DISMISS_STATES = STOP_STATES | frozenset(('open', 'merge_unknown', 'merged', 'stopped'))

# Only these literals, never captured pathname components, can enter a report.
_EXACT = {
    'GET': ('/', '/dictation-help', '/dictation-worklet.js', '/agent-messages',
            '/agent-capabilities', '/antigravity-open/status', '/officer/models',
            '/officer/model-selection', '/officer/engines', '/officer/self',
            '/officer/self/proposals', '/api/new-chat/context', '/api/new-chat/folders',
            '/history/status', '/history/search', '/history/day', '/history/chats',
            '/history/projects', '/history/officer/days', '/history/officer/day'),
    'POST': ('/setup', '/watch', '/keep', '/unlink', '/presence', '/open', '/ask', '/decide',
             '/agent-message', '/pair', '/claim', '/hook', '/permission',
             '/antigravity-open/setup', '/antigravity-open/disconnect',
             '/peer-reply-setup', '/peer-reply-status', '/peer-reply-revoke',
             '/claude-mod-setup', '/claude-mod-setup-status', '/claude-mod-revoke',
             '/claude-mod-pair', '/officer/validate', '/officer/evidence', '/officer/model',
             '/officer/engines/choice', '/officer/engines/retry', '/officer/engine-tool',
             '/officer/self/history', '/officer/self/proposal', '/officer/self/undo',
             '/officer/self/seen', '/history/settings', '/history/delete',
             '/api/new-chat/folders/choose', '/api/new-chat/intents', '/api/new-chat/attempts')}
# Wildcard segments are matched, discarded and replaced with literal placeholders.
_TEMPLATES = [
    ('GET', '/api/new-chat/folders/choose/<id>'),
    ('GET', '/api/new-chat/requests/<id>'), ('GET', '/api/new-chat/attempts/<id>'),
    ('POST', '/api/new-chat/folders/<id>/remove'),
    ('POST', '/api/new-chat/folders/choose/<id>/cancel'),
    ('POST', '/api/new-chat/folders/choose/<id>/accept'),
    ('POST', '/api/new-chat/attempts/<id>/observe'),
    ('GET', '/api/managed-claude/runs/<id>'),
    ('POST', '/api/managed-claude/runs/<id>/permissions/<id>'),
    ('POST', '/api/managed-claude/runs/<id>/stop'),
    ('GET', '/history/event/<id>'), ('GET', '/app-icon/<provider>'),
    ('GET', '/static/<file>'), ('GET', '/fs/preview/<file>'),
    ('GET', '/native/v1/agents/<id>'), ('POST', '/native/v1/read')]
for _action in ('status', 'install', 'start', 'stop', 'session', 'audio', 'reset', 'cancel', 'finish'):
    _TEMPLATES.append(('GET' if _action == 'status' else 'POST', '/api/dictation/' + _action))
for _prefix in ('/bridge/v2/', '/peer/', '/peer-reply/v1/'):
    for _action in ('challenge', 'receipt' if _prefix == '/peer-reply/v1/' else 'rpc'):
        _TEMPLATES.append(('POST', _prefix + _action))
for _action in ('setup', 'register', 'enroll', 'connect', 'poll', 'event', 'disconnect', 'decision'):
    _TEMPLATES.append(('POST', '/claude-mod/' + _action))
for _action in ('inspect', 'retire', 'held', 'waiting', 'open-waiting', 'dismiss-waiting'):
    _TEMPLATES.append(('POST', '/bridge-admin/v1/' + _action))
# Attachment route templates are deliberately fixed here, not loaded from requests.
for _route, _methods in (
    ('capabilities', 'GET'), ('conversations', 'POST'), ('native/selection', 'GET'),
    ('native/receipts/<action>', 'GET'), ('native/drafts/<id>/send-intent', 'POST'),
    ('native/requests', 'GET'), ('native/requests/<id>', 'GET'),
    ('native/requests/<id>/send', 'POST'), ('conversations/current', 'GET POST'),
    ('drafts', 'GET POST'), ('storage', 'GET'), ('files', 'GET'), ('storage/files', 'GET'),
    ('files/<id>/preview', 'GET'), ('files/<id>/deletion-intent', 'POST'),
    ('deletions/<id>', 'GET'), ('deletions/<id>/confirm', 'POST'),
    ('conversations/<id>/management', 'GET'), ('requests/<id>/recover', 'POST'),
    ('requests/<id>', 'GET'), ('requests/<id>/send', 'POST'), ('requests/<id>/ask', 'POST'),
    ('requests/<id>/abandon', 'POST'), ('answers/<id>', 'GET'),
    ('conversations/<id>/ask', 'POST'), ('conversations/<id>/question-intent', 'POST'),
    ('conversations/<id>/requests/by-prepare', 'GET'), ('conversations/<id>/requests', 'GET'),
    ('drafts/<id>', 'GET PATCH DELETE'), ('drafts/<id>/recover', 'POST'),
    ('drafts/<id>/resume', 'POST'), ('drafts/<id>/upload-intents', 'POST'),
    ('drafts/<id>/send-intent', 'POST'), ('drafts/<id>/uploads/<id>', 'GET PUT'),
    ('drafts/<id>/files/<id>/retry', 'POST'), ('drafts/<id>/files/<id>', 'DELETE')):
    for _method in _methods.split():
        _TEMPLATES.append((_method, '/api/attachments/' + _route))
_ROUTE_TABLE = [(method, re.compile(re.sub(r'<[^>]+>', '[^/]+', re.escape(template)
                 .replace(r'\<', '<').replace(r'\>', '>'))), method + ' ' + template)
                for method, template in _TEMPLATES]
ROUTE_LABELS = frozenset([BACKGROUND_LABEL] + [m + ' other' for m in ('GET', 'POST', 'PATCH', 'PUT', 'DELETE', 'HEAD', 'OPTIONS')]
                        + [m + ' ' + p for m, paths in _EXACT.items() for p in paths]
                        + [label for _, _, label in _ROUTE_TABLE])


def route_label(method, path):
    method = method if method in ('GET', 'POST', 'PATCH', 'PUT', 'DELETE', 'HEAD', 'OPTIONS') else 'GET'
    if not isinstance(path, str):
        return method + ' other'
    path = path.partition('?')[0].partition('#')[0]
    if path in _EXACT.get(method, ()):
        return method + ' ' + path
    for verb, pattern, label in _ROUTE_TABLE:
        if method == verb and pattern.fullmatch(path):
            return label
    return method + ' other'


def valid_label(label):
    return isinstance(label, str) and label in ROUTE_LABELS


class StoreError(ValueError):
    def __init__(self, message, status=409):
        super().__init__(message)
        self.status = status


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False)


def _identifier(value):
    if not isinstance(value, str) or not 0 < len(value) <= 200 or any(ord(c) < 32 for c in value):
        raise StoreError('The report request is invalid.', 400)
    return value


class Store:
    def __init__(self, path, *, code_folder=None, clock=time.time):
        self.path = private_storage.anchored(os.path.abspath(os.fspath(path)))
        self.code_folder, self.clock = code_folder, clock
        self.lock = threading.RLock()
        self.db = self._fd = self._parent = None
        try:
            self._parent = private_storage.open_folder(os.path.dirname(self.path), private=True, writable=True, alone=True)
            self._fd = private_storage.open_private_rw(self.path, create=True)
            self._verify()
            self.db = sqlite3.connect(Path(self.path).as_uri() + '?mode=rw', uri=True,
                                      check_same_thread=False, isolation_level=None, timeout=5)
            self._verify()
            self.db.row_factory = sqlite3.Row
            self.db.execute('PRAGMA journal_mode=DELETE')
            self.db.execute('PRAGMA synchronous=FULL')
            self.db.execute('PRAGMA secure_delete=ON')
            self.db.execute('PRAGMA temp_store=MEMORY')
            with self._transaction():
                self.db.execute('''CREATE TABLE IF NOT EXISTS reports (
                    id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, kind TEXT NOT NULL,
                    first_seen REAL NOT NULL, last_seen REAL NOT NULL, count INTEGER NOT NULL,
                    version TEXT NOT NULL, what TEXT NOT NULL, evidence TEXT NOT NULL,
                    state TEXT NOT NULL, fix TEXT NOT NULL, other_faults_since INTEGER NOT NULL DEFAULT 0)''')
                self.db.execute('CREATE INDEX IF NOT EXISTS report_fingerprint ON reports(fingerprint,version,state)')
                self.db.execute('CREATE TABLE IF NOT EXISTS quiet (fingerprint TEXT, version TEXT, PRIMARY KEY(fingerprint,version))')
                self.db.execute('CREATE TABLE IF NOT EXISTS overflow (fingerprint TEXT, version TEXT, PRIMARY KEY(fingerprint,version))')
                self.db.execute('CREATE TABLE IF NOT EXISTS admissions (request_id TEXT PRIMARY KEY, data TEXT NOT NULL)')
                self.db.execute('CREATE TABLE IF NOT EXISTS outcomes (op_id TEXT PRIMARY KEY, data TEXT NOT NULL)')
                self.db.execute('CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, data TEXT NOT NULL)')
                self.db.execute('CREATE TABLE IF NOT EXISTS loop_events (kind TEXT, event_key TEXT, report_id TEXT, PRIMARY KEY(kind,event_key))')
                self.db.execute('CREATE TABLE IF NOT EXISTS loop_effects (id TEXT PRIMARY KEY, report_id TEXT, kind TEXT, data TEXT NOT NULL)')
        except BaseException:
            self.close()
            raise

    def _verify(self):
        if self._parent is None or self._fd is None:
            raise StoreError('The fault report store is closed.', 503)
        private_storage.check_private_fd(self._fd, single_link=True)
        with private_storage.open_folder(os.path.dirname(self.path), private=True) as current:
            if not os.path.samestat(current.stat(), self._parent.stat()):
                raise StoreError('The fault report store changed; restart Motet.', 503)
            fd = current.open(os.path.basename(self.path), private=True, single_link=True)
            try:
                if not os.path.samestat(os.fstat(fd), os.fstat(self._fd)):
                    raise StoreError('The fault report store changed; restart Motet.', 503)
            finally:
                os.close(fd)
        if not os.path.samestat(self._parent.child_stat(os.path.basename(self.path)), os.fstat(self._fd)):
            raise StoreError('The fault report store changed; restart Motet.', 503)
        if self.db is not None:
            main = next((r[2] for r in self.db.execute('PRAGMA database_list') if r[1] == 'main'), None)
            if main is None or os.path.normcase(os.path.abspath(main)) != os.path.normcase(self.path):
                raise StoreError('The fault report store changed; restart Motet.', 503)
        if not private_storage.sqlite_companions_private(self.path, self._parent):
            raise StoreError('The fault report store cannot be opened safely.', 503)

    @contextmanager
    def _transaction(self):
        with self.lock:
            self._verify()
            try:
                self.db.execute('BEGIN IMMEDIATE')
                yield
                self.db.execute('COMMIT')
            except BaseException:
                if self.db.in_transaction:
                    self.db.execute('ROLLBACK')
                raise

    def close(self):
        with self.lock:
            if self.db is not None:
                self.db.close()
                self.db = None
            if self._fd is not None:
                os.close(self._fd)
                self._fd = None
            if self._parent is not None:
                self._parent.close()
                self._parent = None

    def _enabled(self):
        return bool(self.code_folder() if callable(self.code_folder) else self.code_folder)

    def _report(self, row):
        if row is None:
            return None
        result = dict(row)
        for name in ('evidence', 'fix'):
            result[name] = json.loads(result[name])
        return result

    def _get(self, report_id):
        return self._report(self.db.execute('SELECT * FROM reports WHERE id=?', (report_id,)).fetchone())

    def list_reports(self):
        with self._transaction():
            if not self._enabled():
                return []
            return [self._report(r) for r in self.db.execute("SELECT * FROM reports WHERE state!='dismissed' ORDER BY first_seen,id")]

    def get(self, report_id):
        with self._transaction():
            return self._get(report_id) if self._enabled() else None

    def _admit(self, fingerprint, kind, what, evidence, version):
        if not self._enabled():
            return None, 'disabled'
        if self.db.execute('SELECT 1 FROM quiet WHERE fingerprint=? AND version=?', (fingerprint, version)).fetchone():
            return None, 'quiet'
        old = self.db.execute("SELECT * FROM reports WHERE fingerprint=? AND version=? AND state!='dismissed'",
                              (fingerprint, version)).fetchone()
        now = self.clock()
        if old is not None:
            old = self._report(old)
            if kind == 'F1':
                evidence = dict(evidence, occurrences=(old['evidence']['occurrences'] + evidence['occurrences'])[-3:])
            self.db.execute('UPDATE reports SET count=count+1,last_seen=?,evidence=? WHERE id=?',
                            (now, _json(evidence), old['id']))
            return self._get(old['id']), 'admitted'
        open_rows = self.db.execute("SELECT id FROM reports WHERE state!='dismissed' ORDER BY first_seen,id").fetchall()
        if len(open_rows) >= MAX_OPEN:
            inserted = self.db.execute('INSERT OR IGNORE INTO overflow VALUES (?,?)', (fingerprint, version))
            if inserted.rowcount:
                self.db.execute('UPDATE reports SET other_faults_since=other_faults_since+1 WHERE id=?', (open_rows[0]['id'],))
            return None, 'capacity'
        for _ in range(100):
            report_id = secrets.token_hex(4)
            if not self.db.execute('SELECT 1 FROM reports WHERE id=?', (report_id,)).fetchone():
                break
        else:
            raise StoreError('A report number could not be allocated.', 503)
        self.db.execute('INSERT INTO reports VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
                        (report_id, fingerprint, kind, now, now, 1, version, what,
                         _json(evidence), 'open', '{}', 0))
        return self._get(report_id), 'admitted'

    def record_fault(self, fault, *, version):
        """Record only the fixed structured fields produced by the F1 collector."""
        if not valid_label(fault['label']) or not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,199}', fault['exception']):
            raise StoreError('The fault evidence is invalid.', 400)
        frames = []
        for frame in fault['frames']:
            if (set(frame) != {'file', 'function', 'line'} or not isinstance(frame['file'], str)
                    or not re.fullmatch(r'(?:src|duplum/src)/(?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+\.py', frame['file'])
                    or '..' in frame['file'].split('/') or not isinstance(frame['function'], str)
                    or not re.fullmatch(r'[A-Za-z0-9_<>.-]{1,200}', frame['function'])
                    or type(frame['line']) is not int or frame['line'] < 1):
                raise StoreError('The fault evidence is invalid.', 400)
            frames.append(dict(frame))
        if not frames or len(frames) > 1000 or type(fault['outside_frames']) is not bool:
            raise StoreError('The fault evidence is invalid.', 400)
        last = frames[-1]
        fingerprint = hashlib.sha256(_json([fault['exception'], last['file'], last['function'], fault['label']]).encode()).hexdigest()
        evidence = {'exception': fault['exception'], 'label': fault['label'],
                    'occurrences': [{'frames': frames, 'outside_frames': fault['outside_frames']}]}
        with self._transaction():
            return self._admit(fingerprint, 'F1', fault['exception'] + ' in ' + fault['label'] + '.', evidence,
                               _identifier(version))[0]

    def admission(self, request_id):
        with self._transaction():
            if not self._enabled():
                return None
            row = self.db.execute('SELECT data FROM admissions WHERE request_id=?', (_identifier(request_id),)).fetchone()
            return json.loads(row[0]) if row else None

    def admit_owner(self, request_id, fields, *, version):
        """Fields must already have passed the code-folder privacy checks at staging."""
        request_id = _identifier(request_id)
        if set(fields) != {'what', 'steps', 'area'} or any(not isinstance(v, str) or not v.strip() or len(v) > 8000 for v in fields.values()):
            raise StoreError('The report fields are invalid.', 400)
        # Copy before entering the transaction; caller mutation never changes durable data.
        fields = json.loads(_json(fields))
        with self._transaction():
            if not self._enabled():
                return {'status': 'disabled', 'report': None}
            old = self.db.execute('SELECT data FROM admissions WHERE request_id=?', (request_id,)).fetchone()
            if old:
                return json.loads(old[0])
            report, status = self._admit('owner:' + request_id, 'F2', fields['what'],
                                         dict(fields, answer_id=request_id), _identifier(version))
            result = {'status': status, 'report': report}
            # With no code folder, nothing is admitted. A later checked answer may retry.
            if status != 'disabled':
                self.db.execute('INSERT INTO admissions VALUES (?,?)', (request_id, _json(result)))
            return result

    def outcome(self, op_id):
        with self._transaction():
            row = self.db.execute('SELECT data FROM outcomes WHERE op_id=?', (_identifier(op_id),)).fetchone()
            return json.loads(row[0]) if row else None

    def _save_outcome(self, op_id, value):
        self.db.execute('INSERT OR REPLACE INTO outcomes VALUES (?,?)', (op_id, _json(value)))
        return value

    def reserve(self, report_id, op_id, *, state='starting', expected_state='open', fix=None, guards=None):
        """Durably reserve an outside effect. The caller does that effect only once.

        Replays return the original reservation/outcome. A settle after Dismiss or
        Stop cannot revive a report. No external effect is performed here.
        """
        op_id = _identifier(op_id)
        if state not in ACTIVE_STATES:
            raise StoreError('The fix state is invalid.', 400)
        fix = json.loads(_json(fix or {}))
        with self._transaction():
            prior = self.db.execute('SELECT data FROM outcomes WHERE op_id=?', (op_id,)).fetchone()
            if prior:
                value = json.loads(prior[0])
                if value['report_id'] != report_id or value.get('action') != 'reserve':
                    raise StoreError('That operation belongs to another report action.')
                return value
            if state == 'starting' and not self._enabled():
                raise StoreError('Choose a code folder before starting a fix.')
            report = self._get(report_id)
            if (report is None or report['state'] != expected_state
                    or any(report['fix'].get(k) != v for k, v in (guards or {}).items())):
                raise StoreError('That report has changed; look at it again.')
            if state == 'starting':
                if self.db.execute("SELECT 1 FROM reports WHERE state IN (%s)" % ','.join('?' for _ in ACTIVE_STATES), tuple(ACTIVE_STATES)).fetchone():
                    raise StoreError('Another fix is already running.')
            merged = dict(report['fix'], **fix, operation_id=op_id)
            self.db.execute('UPDATE reports SET state=?,fix=? WHERE id=?', (state, _json(merged), report_id))
            return self._save_outcome(op_id, {'status': 'reserved', 'action': 'reserve', 'report_id': report_id, 'state': state, 'fix': merged})

    def settle(self, op_id, state, *, fix=None):
        if state not in STATES or state == 'dismissed':
            raise StoreError('The fix state is invalid.', 400)
        with self._transaction():
            prior = self.db.execute('SELECT data FROM outcomes WHERE op_id=?', (_identifier(op_id),)).fetchone()
            if prior is None:
                raise StoreError('The fix operation is unavailable.')
            outcome = json.loads(prior[0])
            if outcome['status'] != 'reserved':
                return outcome
            report = self._get(outcome['report_id'])
            if (report['state'] in ('dismissed', 'stopped') or report['fix'].get('operation_id') != op_id):
                return self._save_outcome(op_id, dict(outcome, status='cancelled'))
            merged = dict(report['fix'], **(fix or {}))
            self.db.execute('UPDATE reports SET state=?,fix=? WHERE id=?', (state, _json(merged), report['id']))
            return self._save_outcome(op_id, dict(outcome, status='settled', state=state, fix=merged))

    def dismiss(self, report_id, op_id, *, version):
        # The report may predate an upgrade. Quiet the running version that
        # accepted Dismiss, never the first-seen version stored on the card.
        version = _identifier(version)
        return self._close_report(report_id, op_id, dismissed=True, version=version)

    def stop(self, report_id, op_id):
        return self._close_report(report_id, op_id, dismissed=False)

    def _close_report(self, report_id, op_id, *, dismissed, version=None):
        op_id = _identifier(op_id)
        with self._transaction():
            prior = self.db.execute('SELECT data FROM outcomes WHERE op_id=?', (op_id,)).fetchone()
            if prior:
                value = json.loads(prior[0])
                if value['report_id'] != report_id or value.get('action') != ('dismiss' if dismissed else 'stop'):
                    raise StoreError('That operation belongs to another report action.')
                return value
            report = self._get(report_id)
            if report is None:
                raise StoreError('That report is unavailable.')
            current = report['state']
            if current == 'merging':
                raise StoreError('The merge is running; wait until it finishes.')
            if dismissed:
                if current == 'dismissed':
                    state = current
                elif current in DISMISS_STATES:
                    state = 'dismissed'
                else:
                    raise StoreError('That report cannot be dismissed right now.')
            elif current in STOP_NOOP_STATES:
                # Motet ends the fix chat after a merge or stop. Its resulting
                # stop record cannot rewrite the completed result or revive a
                # dismissed card.
                state = current
            elif current in STOP_STATES:
                state = 'stopped'
            else:
                raise StoreError('That fix cannot be stopped right now.')
            if state != current:
                self.db.execute('UPDATE reports SET state=? WHERE id=?', (state, report_id))
                if dismissed:
                    self.db.execute('INSERT OR IGNORE INTO quiet VALUES (?,?)', (report['fingerprint'], version))
            return self._save_outcome(op_id, {'status': state, 'action': 'dismiss' if dismissed else 'stop', 'report_id': report_id})

    def setting(self, key, default=None):
        # The admission gate reads this setting inside its writer transaction.
        # A checked read under the same reentrant lock must not BEGIN again.
        with self.lock:
            self._verify()
            row = self.db.execute('SELECT data FROM settings WHERE key=?', (_identifier(key),)).fetchone()
            return json.loads(row[0]) if row else default

    def save_setting(self, key, value):
        data = _json(value)
        with self._transaction():
            self.db.execute('INSERT OR REPLACE INTO settings VALUES (?,?)', (_identifier(key), data))

    def records(self):
        """Internal recovery only; owner card reads must use gated list_reports."""
        with self._transaction():
            return [self._report(r) for r in self.db.execute('SELECT * FROM reports ORDER BY first_seen,id')]

    @staticmethod
    def _matches(report, states, guards):
        return (report is not None and (states is None or report['state'] in states)
                and all(report['fix'].get(k) == v for k, v in (guards or {}).items()))

    def _amend(self, report, state=None, patch=None):
        if state is not None and state not in STATES:
            raise StoreError('The fix state is invalid.', 400)
        fix = dict(report['fix'], **json.loads(_json(patch or {})))
        self.db.execute('UPDATE reports SET state=?,fix=? WHERE id=?',
                        (state or report['state'], _json(fix), report['id']))
        return self._get(report['id'])

    def amend(self, report_id, *, states=None, guards=None, state=None, patch=None, event=None):
        with self._transaction():
            report = self._get(report_id)
            if not self._matches(report, states, guards):
                return None
            if event is not None:
                if self.db.execute('SELECT 1 FROM loop_events WHERE kind=? AND event_key=?', event).fetchone():
                    return None
                self.db.execute('INSERT INTO loop_events VALUES (?,?,?)', (*event, report_id))
            return self._amend(report, state, patch)

    def event_seen(self, kind, key):
        with self._transaction():
            return bool(self.db.execute('SELECT 1 FROM loop_events WHERE kind=? AND event_key=?', (kind, key)).fetchone())

    def effect(self, effect_id):
        with self._transaction():
            row = self.db.execute('SELECT data FROM loop_effects WHERE id=?', (effect_id,)).fetchone()
            return json.loads(row[0]) if row else None

    def reserve_effect(self, report_id, effect_id, kind, payload, *, states=None, guards=None, state=None, patch=None):
        """Reserve before an effect; only the returned fresh=True permits dispatch.

        A recovered reservation is uncertainty, never permission to repeat a
        non-idempotent effect. Read-only review reruns are explicitly allowed by
        its controller; messages require fresh runner evidence.
        """
        payload = json.loads(_json(payload))
        with self._transaction():
            report = self._get(report_id)
            if not self._matches(report, states, guards):
                return None, False
            prior = self.db.execute('SELECT data FROM loop_effects WHERE id=?', (effect_id,)).fetchone()
            if prior:
                value = json.loads(prior[0])
                if (value['report_id'], value['kind'], value['payload']) != (report_id, kind, payload):
                    raise StoreError('That fix operation has changed.')
                return value, False
            value = {'id': effect_id, 'report_id': report_id, 'kind': kind, 'payload': payload, 'status': 'reserved', 'result': None}
            self.db.execute('INSERT INTO loop_effects VALUES (?,?,?,?)', (effect_id, report_id, kind, _json(value)))
            self._amend(report, state, patch)
            return value, True

    def finish_effect(self, effect_id, status, result=None, *, states=None, guards=None, state=None, patch=None):
        with self._transaction():
            row = self.db.execute('SELECT data FROM loop_effects WHERE id=?', (effect_id,)).fetchone()
            if not row:
                raise StoreError('That fix operation is unavailable.')
            effect = json.loads(row[0]); report = self._get(effect['report_id'])
            if not self._matches(report, states, guards):
                return None
            effect.update(status=status, result=json.loads(_json(result)))
            self.db.execute('UPDATE loop_effects SET data=? WHERE id=?', (_json(effect), effect_id))
            return self._amend(report, state, patch)
