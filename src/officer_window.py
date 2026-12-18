"""Short-lived, private conversation records independent of archive recording.

Callers supply server-redacted prose. It is bounded here, never archive-scrubbed.
"""
import hashlib
import hmac
import json
import math
import re
import sqlite3
import uuid
from officer_history import STATES, stamp

EMPTY = dict(entries=[], version=None, digest=None)
MAX_EXCHANGES, MAX_BYTES = 12, 32768


def bounded(value, limit):
    if not isinstance(value, str):
        raise ValueError('Invalid conversation text.')
    return value.encode('utf-8')[:limit].decode('utf-8', errors='ignore')


def scope_key(scope):
    if not isinstance(scope, dict) or scope.get('scope') not in ('room', 'station'):
        raise ValueError('Invalid conversation scope.')
    if set(scope) != ({'scope'} if scope['scope'] == 'room' else {'scope', 'agent'}):
        raise ValueError('Invalid conversation scope.')
    if scope['scope'] == 'station' and (not isinstance(scope['agent'], str) or not
            re.fullmatch(r'[xckaep]:[A-Za-z0-9_.:-]{1,196}', scope['agent'])):
        raise ValueError('Invalid conversation station.')
    return json.dumps(scope, sort_keys=True, separators=(',', ':'))


class OfficerWindowMixin:
    def _window_schema(self):
        self.db.executescript('''
        CREATE TABLE IF NOT EXISTS officer_window (
          request_id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, place TEXT NOT NULL,
          started REAL NOT NULL, updated REAL NOT NULL, generation INTEGER NOT NULL,
          payload TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS officer_window_place ON officer_window(place,started);
        ''')
        for row in self.db.execute('SELECT request_id,payload FROM officer_window').fetchall():
            data = json.loads(row['payload'])
            changed = False
            for action in data.get('actions', []):
                if action.get('observation_status') != 'before_restart':
                    action['observation_status'] = 'before_restart'
                    changed = True
            if changed:
                self.db.execute('UPDATE officer_window SET payload=? WHERE request_id=?',
                                (json.dumps(data), row['request_id']))

    def _window_purge(self):
        if self.db is None:
            return
        self.db.execute('DELETE FROM officer_window WHERE started<?', (self.clock() - 86400,))
        for row in self.db.execute('SELECT request_id,payload FROM officer_window').fetchall():
            data = json.loads(row['payload'])
            if not self._window_allowed(data['scope'], data.get('project_id')):
                self.db.execute('DELETE FROM officer_window WHERE request_id=?', (row['request_id'],))
        for place, in self.db.execute('SELECT DISTINCT place FROM officer_window').fetchall():
            for completed in (True, False):
                rows = self.db.execute("SELECT request_id FROM officer_window WHERE place=? AND "
                    "(json_extract(payload,'$.state')<>'pending')=? ORDER BY started DESC,request_id DESC",
                    (place, completed)).fetchall()
                self.db.executemany('DELETE FROM officer_window WHERE request_id=?', rows[MAX_EXCHANGES if completed else 32:])

    def _window_erase(self, *args):
        self.db.execute('DELETE FROM officer_window')

    def _window_available(self, initialize=False):
        if self.closed or not self.available or self.reason:
            return False
        if self.db is None and initialize:
            self._initialize()
        if self.db is None:
            return False
        self._verify()
        return True

    def _window_generation(self):
        row = self.db.execute("SELECT value FROM settings WHERE key='erasure_generation'").fetchone()
        value = json.loads(row[0]) if row else 0
        if type(value) is not int or value < 0:
            raise ValueError('Invalid conversation generation.')
        return value

    def _window_allowed(self, scope, project_id=None):
        if scope['scope'] == 'room':
            return True
        agent = scope['agent']
        if agent in self.settings['excluded_chats']:
            return False
        excluded = self.settings['excluded_projects']
        if excluded:
            if project_id is not None:
                return project_id not in excluded
            projects = {row[0] for row in self.db.execute(
                'SELECT DISTINCT project_id FROM source_records WHERE chat_id=? UNION '
                'SELECT DISTINCT project_id FROM events WHERE chat_id=?', (agent, agent)) if row[0]}
            if not projects or projects.intersection(excluded):
                return False
        return True

    def window_begin(self, request_id, question, scope, *, project_id=None, fingerprint_text=None):
        if not isinstance(request_id, str) or str(uuid.UUID(request_id)) != request_id:
            raise ValueError('Invalid conversation request identifier.')
        place = scope_key(scope)
        if project_id is not None and (not isinstance(project_id, str) or not re.fullmatch(r'[0-9a-f]{64}', project_id)):
            raise ValueError('Invalid conversation project.')
        original = question if fingerprint_text is None else fingerprint_text
        if not isinstance(original, str):
            raise ValueError('Invalid conversation fingerprint text.')
        question = bounded(question, 4096)
        if not question:
            raise ValueError('Invalid conversation question.')
        with self.lock:
            try:
                if not self._window_available(initialize=True):
                    return dict(status='not_recorded')
                with self.db:
                    self._window_purge()
                    if not self._window_allowed(scope, project_id):
                        self.db.execute('DELETE FROM officer_window WHERE place=?', (place,))
                        return dict(status='not_recorded')
                    fingerprint = hmac.new(self.key, json.dumps([original, place]).encode(), hashlib.sha256).hexdigest()
                    old = self.db.execute('SELECT * FROM officer_window WHERE request_id=?', (request_id,)).fetchone()
                    if old:
                        if old['fingerprint'] != fingerprint:
                            return dict(status='conflict', request_id=request_id)
                        data = json.loads(old['payload'])
                        entry = None
                        if data.get('state') in ('answered', 'failed') and isinstance(data.get('answer'), str):
                            entry = dict(data, id=request_id, request_id=request_id,
                                         started_at=stamp(old['started']), updated_at=stamp(old['updated']),
                                         historical=True, read_only=True)
                        return dict(status='duplicate', request_id=request_id, entry=entry)
                    now, generation = self.clock(), self._window_generation()
                    payload = dict(question=question, answer=None, actions=[], state='pending', scope=scope,
                                   selected_model=None, actual_model=None, project_id=project_id)
                    self.db.execute('INSERT INTO officer_window VALUES (?,?,?,?,?,?,?)',
                        (request_id, fingerprint, place, now, now, generation, json.dumps(payload)))
                    self._window_purge()
                return dict(status='recorded', id=request_id, request_id=request_id, generation=generation)
            except (OSError, sqlite3.Error, ValueError, TypeError, KeyError):
                return dict(status='not_recorded')

    @staticmethod
    def _window_actions(result):
        out = []
        for kind, field in (('message', 'messages'), ('control', 'controls'), ('screen_suggestion', 'actions')):
            rows = result.get(field, [])
            for row in rows[:32] if isinstance(rows, list) else []:
                if not isinstance(row, dict):
                    continue
                action = dict(kind=kind)
                for name in ('request_id', 'agent', 'action', 'state'):
                    if isinstance(row.get(name), str):
                        action['outcome' if name == 'state' else name] = bounded(row[name], 500)
                state = action.get('outcome', 'suggested' if kind == 'screen_suggestion' else 'delivery_unknown')
                state = {'sending': 'delivery_unknown', 'unknown': 'delivery_unknown',
                         'quarantined': 'delivery_unknown'}.get(state, state)
                action['outcome'] = state if state in STATES else 'delivery_unknown'
                for name, value, limit in (('name', row.get('name'), 120),
                        ('text', row.get('question' if kind == 'message' else 'instruction'), 4096)):
                    if isinstance(value, str):
                        action[name] = bounded(value, limit)
                out.append(action)
        return out[:32]

    def window_finish(self, token, result, actual_model=None):
        if not isinstance(token, dict) or token.get('status') != 'recorded' or not isinstance(result, dict):
            return False
        with self.lock:
            try:
                if not self._window_available() or self._window_generation() != token['generation']:
                    return False
                with self.db:
                    self._window_purge()
                    row = self.db.execute('SELECT * FROM officer_window WHERE request_id=? AND generation=?',
                                         (token['request_id'], token['generation'])).fetchone()
                    if row is None:
                        return False
                    data = json.loads(row['payload'])
                    if not self._window_allowed(data['scope'], data.get('project_id')):
                        return False
                    data.update(answer=bounded(result.get('text') or result.get('error') or '', 8192),
                        state='failed' if result.get('error') else 'answered',
                        selected_model=bounded(result['model'], 120) if isinstance(result.get('model'), str) else None,
                        actual_model=bounded(actual_model, 120) if isinstance(actual_model, str) else None)
                    if not data['actions']:
                        data['actions'] = self._window_actions(result)
                    self.db.execute('UPDATE officer_window SET updated=?,payload=? WHERE request_id=?',
                                    (self.clock(), json.dumps(data), token['request_id']))
                    self._window_purge()
                return True
            except (OSError, sqlite3.Error, ValueError, TypeError, KeyError):
                return False

    def window_outcome(self, row, kind='message'):
        if not isinstance(row, dict) or row.get('origin') == 'peer':
            return
        with self.lock:
            try:
                if not self._window_available():
                    return
                with self.db:
                    self._window_purge()
                    found = self.db.execute('SELECT * FROM officer_window WHERE request_id=? AND generation=?',
                        (row.get('request_id'), self._window_generation())).fetchone()
                    if found is None:
                        return
                    data = json.loads(found['payload'])
                    if not self._window_allowed(data['scope'], data.get('project_id')):
                        return
                    actions = self._window_actions({'controls' if kind == 'control' else 'messages': [row]})
                    for action in actions:
                        old = next((item for item in data['actions'] if item.get('request_id') == action.get('request_id')
                                    and item.get('kind') == action['kind']), {})
                        for key in ('text', 'name', 'agent', 'action'):
                            if key not in action and key in old:
                                action[key] = old[key]
                    previous = [{key: value for key, value in item.items() if key != 'observation_status'}
                                for item in data['actions']]
                    if actions == previous:
                        return
                    data['actions'] = actions
                    self.db.execute('UPDATE officer_window SET updated=?,payload=? WHERE request_id=?',
                                    (self.clock(), json.dumps(data), found['request_id']))
            except (OSError, sqlite3.Error, ValueError, TypeError, KeyError):
                return

    def window_read(self, scope, *, request_id=None, captured=None):
        place = scope_key(scope)
        with self.lock:
            try:
                if not self._window_available():
                    return dict(EMPTY)
                with self.db:
                    self._window_purge()
                    if (not self.db.execute('SELECT 1 FROM officer_window WHERE place=? LIMIT 1', (place,)).fetchone()
                            and not self._window_allowed(scope)):
                        return dict(EMPTY)
                    end = self.clock()
                    if request_id is not None:
                        anchor = self.db.execute('SELECT started FROM officer_window WHERE request_id=? AND place=?',
                                                 (request_id, place)).fetchone()
                        if anchor is None:
                            return dict(EMPTY)
                        end = anchor[0]
                    rows = self.db.execute('SELECT * FROM officer_window WHERE place=? AND started' +
                        ('<' if request_id is not None else '<=') + '? ORDER BY started DESC,request_id DESC', (place, end)).fetchall()
                    if captured is not None:
                        ids = {entry['request_id'] for entry in captured['entries']}
                        rows = [row for row in rows if row['request_id'] in ids]
                    entries = []
                    for row in rows:
                        data = json.loads(row['payload'])
                        if (str(uuid.UUID(row['request_id'])) != row['request_id'] or type(row['generation']) is not int
                                or row['generation'] < 0):
                            raise ValueError('Invalid conversation identity.')
                        if data['state'] == 'pending':
                            continue
                        if data['state'] not in ('answered', 'failed') or data['scope'] != scope:
                            raise ValueError('Invalid conversation record.')
                        if (not isinstance(data['question'], str) or not isinstance(data['answer'], str)
                                or len(data['question'].encode('utf-8')) > 4096 or len(data['answer'].encode('utf-8')) > 8192
                                or not isinstance(data['actions'], list) or len(data['actions']) > 32
                                or any(type(row[key]) not in (int, float) or not math.isfinite(row[key]) for key in ('started', 'updated'))):
                            raise ValueError('Invalid conversation record.')
                        for action in data['actions']:
                            if (not isinstance(action, dict) or action.get('kind') not in ('message', 'control', 'screen_suggestion')
                                    or any(not isinstance(value, str) or len(value.encode('utf-8')) >
                                        (4096 if key == 'text' else 120 if key == 'name' else 500) for key, value in action.items())):
                                raise ValueError('Invalid conversation action.')
                        if data['answer']:
                            entries.append(dict(id=row['request_id'], request_id=row['request_id'], started_at=stamp(row['started']),
                                updated_at=stamp(row['updated']), question=data['question'], answer=data['answer'],
                                state=data['state'], actions=data['actions'], historical=True, redacted=False))
                        if len(entries) == MAX_EXCHANGES:
                            break
                    entries.reverse()
                    while captured is None and entries and len(json.dumps(entries, ensure_ascii=False).encode('utf-8')) > MAX_BYTES:
                        entries.pop(0)
                    version = dict(store=hmac.new(self.key, b'officer-window', hashlib.sha256).hexdigest(),
                                   erasure=self._window_generation())
                    digest = hashlib.sha256(json.dumps(dict(scope=scope, entries=entries, version=version),
                        sort_keys=True, ensure_ascii=False).encode()).hexdigest()
                    return dict(entries=entries, version=version, digest=digest)
            except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, OverflowError):
                return dict(EMPTY)
