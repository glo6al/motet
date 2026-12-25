"""Short-lived, private conversation records independent of archive recording.

Callers supply server-redacted prose. It is bounded here, never archive-scrubbed.
"""
import hashlib
import hmac
import json
import math
import os
import secrets
import re
import sqlite3
import uuid
from officer_history import STATES, stamp, _action_parent, _merge_actions

def empty():
    return dict(entries=[], version=None, digest=None)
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
    @staticmethod
    def _window_hold_key(token):
        try:
            if (not isinstance(token, dict) or token.get('status') != 'recorded'
                    or type(token['generation']) is not int or token['generation'] < 0
                    or str(uuid.UUID(token['request_id'])) != token['request_id']
                    or token.get('id') != token['request_id']):
                return None
            return token['request_id'], token['generation']
        except (KeyError, ValueError, TypeError, AttributeError):
            return None

    def _window_open(self):
        self._unlinked_ancestors()
        self._private(self.root, True)
        if not os.path.lexists(self.window_path):
            if os.name == 'nt':
                from private_storage import windows_security
                windows_security(self.window_path, False, True)
            else:
                fd = os.open(self.window_path, os.O_RDWR | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0), 0o600)
                os.close(fd)
        self.window_identity = self._private(self.window_path)
        db = sqlite3.connect(self.window_path, timeout=.1, check_same_thread=False)
        try:
            db.row_factory = sqlite3.Row
            self.window_db = db
            self._window_verify()
            db.execute('PRAGMA journal_mode=DELETE')
            db.execute('PRAGMA secure_delete=ON')
            db.execute('PRAGMA temp_store=MEMORY')
            db.execute('PRAGMA max_page_count=2048')
            db.executescript("""
                CREATE TABLE IF NOT EXISTS window_settings(key TEXT PRIMARY KEY,value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS officer_window (
                  request_id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, place TEXT NOT NULL,
                  started REAL NOT NULL, updated REAL NOT NULL, generation INTEGER NOT NULL,
                  payload TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS officer_window_place ON officer_window(place,started);
            """)
            row = db.execute("SELECT value FROM window_settings WHERE key='identity'").fetchone()
            self.window_key = row[0] if row else secrets.token_hex(32)
            if not re.fullmatch(r'[0-9a-f]{64}', self.window_key):
                raise ValueError('Invalid conversation identity.')
            with db:
                db.execute("INSERT OR IGNORE INTO window_settings VALUES ('identity',?)", (self.window_key,))
                self._window_bind()
                self._window_purge()
                for row in db.execute('SELECT * FROM officer_window').fetchall():
                    data = self._window_payload(row)
                    if (data.get('held') is True and
                            ((row['request_id'], row['generation']) not in self._window_holds
                             or data['held_snapshot']['version'] != self._window_version())):
                        data.pop('held', None)
                        data.pop('held_snapshot', None)
                    for action in data['actions']:
                        action['observation_status'] = 'before_restart'
                    db.execute('UPDATE officer_window SET payload=? WHERE request_id=?', (json.dumps(data), row['request_id']))
                self._window_purge()
        except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, AttributeError, RecursionError):
            self.window_db = None
            db.close()
            raise

    def _window_verify(self):
        self._verify()
        if self._private(self.window_path) != self.window_identity:
            raise OSError('conversation storage replaced')
        for suffix in ('-journal', '-wal', '-shm'):
            if os.path.lexists(self.window_path + suffix):
                self._private(self.window_path + suffix)

    def _window_bind(self):
        binding = json.dumps([hmac.new(self.key, b'window-archive', hashlib.sha256).hexdigest(), self._window_generation()])
        old = self.window_db.execute("SELECT value FROM window_settings WHERE key='archive'").fetchone()
        if old is None or old[0] != binding:
            with self.window_db:
                self.window_db.execute('DELETE FROM officer_window')
                self.window_db.execute("INSERT OR REPLACE INTO window_settings VALUES ('archive',?)", (binding,))

    def _window_policy_prepare(self):
        generation = self._window_generation()
        try:
            if self.window_db is None and os.path.lexists(self.window_path):
                self._window_open()
        except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, AttributeError, RecursionError):
            pass
        return generation

    def _window_policy_changed(self, old_generation):
        try:
            if self.window_db is None:
                return
            self._window_verify()
            identity = hmac.new(self.key, b'window-archive', hashlib.sha256).hexdigest()
            old = self.window_db.execute("SELECT value FROM window_settings WHERE key='archive'").fetchone()
            if old is None or old[0] != json.dumps([identity, old_generation]):
                self._window_bind()  # Unknown or interrupted transitions never excuse old prose.
                return
            generation = self._window_generation()
            with self.window_db:
                for row in self.window_db.execute('SELECT * FROM officer_window').fetchall():
                    try:
                        data = self._window_payload(row)
                        keep = row['generation'] == old_generation and self._window_allowed(data['scope'], data.get('project_id'))
                    except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
                        keep = False
                    if keep:
                        self.window_db.execute('UPDATE officer_window SET generation=? WHERE request_id=?', (generation, row['request_id']))
                    else:
                        self.window_db.execute('DELETE FROM officer_window WHERE request_id=?', (row['request_id'],))
                self.window_db.execute("UPDATE window_settings SET value=? WHERE key='archive'", (json.dumps([identity, generation]),))
                self._window_purge()
        except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, AttributeError):
            pass  # Leaving the old binding makes the next access fail closed.

    def _window_maintenance(self):
        try:
            if (self.window_db is not None or os.path.lexists(self.window_path)) and self._window_available(initialize=True):
                with self.window_db:
                    self._window_purge()
        except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, AttributeError, RecursionError):
            pass  # A separate conversation-file failure never switches the archive off.

    def _window_payload(self, row):
        try:
            data = json.loads(row['payload'])
        except RecursionError:
            raise ValueError('Invalid conversation nesting.') from None
        if (str(uuid.UUID(row['request_id'])) != row['request_id']
                or scope_key(data['scope']) != row['place']
                or type(row['generation']) is not int or row['generation'] < 0
                or any(type(row[key]) not in (int, float) or not math.isfinite(row[key]) for key in ('started', 'updated'))
                or not isinstance(data['question'], str) or len(data['question'].encode('utf-8')) > 4096
                or data['state'] not in ('pending', 'answered', 'failed')
                or data['state'] != 'pending' and not isinstance(data['answer'], str)
                or isinstance(data['answer'], str) and len(data['answer'].encode('utf-8')) > 8192
                or not isinstance(data['actions'], list) or len(data['actions']) > 32):
            raise ValueError('Invalid conversation record.')
        for action in data['actions']:
            if (not isinstance(action, dict) or action.get('kind') not in ('message', 'control', 'screen_suggestion')
                    or any(not isinstance(value, str) or len(value.encode('utf-8')) >
                        (4096 if key == 'text' else 120 if key == 'name' else 500) for key, value in action.items())):
                raise ValueError('Invalid conversation action.')
        if 'completed_at' in data and (type(data['completed_at']) not in (int, float) or not math.isfinite(data['completed_at'])):
            raise ValueError('Invalid conversation completion.')
        if data.get('held') is True:
            self._window_snapshot(data['held_snapshot'])
        return data

    @staticmethod
    def _window_snapshot(snapshot):
        try:
            serialized = json.dumps(snapshot, ensure_ascii=False).encode('utf-8')
        except RecursionError:
            raise ValueError('Invalid held conversation nesting.') from None
        if (not isinstance(snapshot, dict) or not isinstance(snapshot['entries'], list)
                or len(snapshot['entries']) > MAX_EXCHANGES or not isinstance(snapshot['version'], dict)
                or len(serialized) > MAX_BYTES + 1024):
            raise ValueError('Invalid held conversation.')
        for entry in snapshot['entries']:
            if (str(uuid.UUID(entry['request_id'])) != entry['request_id']
                    or entry['id'] != entry['request_id']
                    or any(not isinstance(entry[key], str) or len(entry[key].encode('utf-8')) > limit
                           for key, limit in (('question', 4096), ('answer', 8192), ('started_at', 100)))
                    or not isinstance(entry['actions'], list) or len(entry['actions']) > 32):
                raise ValueError('Invalid held exchange.')
            for action in entry['actions']:
                if (not isinstance(action, dict) or action.get('kind') not in ('message', 'control', 'screen_suggestion')
                        or any(not isinstance(value, str) or len(value.encode('utf-8')) >
                            (4096 if key == 'text' else 120 if key == 'name' else 500) for key, value in action.items())):
                    raise ValueError('Invalid held action.')

    def _window_purge(self):
        if self.window_db is None:
            return
        for row in self.window_db.execute('SELECT * FROM officer_window').fetchall():
            try:
                data = self._window_payload(row)
                keep = (row['generation'] == self._window_generation()
                    and self._window_allowed(data['scope'], data.get('project_id'))
                    and (data.get('completed_at', row['started']) >= self.clock() - 86400
                         or data['state'] == 'pending' and data.get('held') is True))
            except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
                keep = False
            if not keep:
                self.window_db.execute('DELETE FROM officer_window WHERE request_id=?', (row['request_id'],))
        for place, in self.window_db.execute('SELECT DISTINCT place FROM officer_window').fetchall():
            rows = self.window_db.execute("SELECT request_id FROM officer_window WHERE place=? AND "
                "json_extract(payload,'$.state')<>'pending' ORDER BY COALESCE(json_extract(payload,'$.completed_at'),started) DESC,request_id DESC", (place,)).fetchall()
            self.window_db.executemany('DELETE FROM officer_window WHERE request_id=?', rows[MAX_EXCHANGES:])

    def _window_erase(self, *args):
        self._window_holds.clear()
        try:
            if self.window_db is not None:
                with self.window_db:
                    self._window_verify()
                    self.window_db.execute('DELETE FROM officer_window')
        except (OSError, sqlite3.Error, ValueError, TypeError, KeyError):
            pass  # The durable archive erasure generation also fences this file.

    def _window_available(self, initialize=False):
        if self.closed or not self.available or self.reason:
            return False
        if self.db is None and initialize:
            self._initialize()
        if self.db is None:
            return False
        if self.window_db is None:
            self._window_open()
        self._window_verify()
        self._window_bind()
        return True

    def window_hold(self, token, captured=None):
        with self.lock:
            try:
                if not self._window_available() or token.get('generation') != self._window_generation():
                    return False
                with self.window_db:
                    row = self.window_db.execute('SELECT * FROM officer_window WHERE request_id=? AND generation=?',
                        (token['request_id'], token['generation'])).fetchone()
                    if row is None:
                        return False
                    data = self._window_payload(row)
                    if data['state'] == 'pending':
                        if captured is None:
                            captured = self.window_read(data['scope'], request_id=token['request_id'])
                        self._window_snapshot(captured)
                        if (captured.get('version') != self._window_version()
                                or len(json.dumps(captured, ensure_ascii=False).encode('utf-8')) > MAX_BYTES + 1024):
                            return False
                        data['held'] = True
                        data['held_snapshot'] = captured
                        self.window_db.execute('UPDATE officer_window SET payload=? WHERE request_id=?', (json.dumps(data), token['request_id']))
                key = self._window_hold_key(token)
                if key is not None and data['state'] == 'pending':
                    self._window_holds.add(key)
                return True
            except (OSError, sqlite3.Error, ValueError, TypeError, KeyError):
                return False

    def _window_version(self):
        return dict(store=hmac.new(self.key, ('officer-window:' + self.window_key).encode(), hashlib.sha256).hexdigest(),
                    erasure=self._window_generation())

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
                with self.window_db:
                    self._window_purge()
                    if not self._window_allowed(scope, project_id):
                        self.window_db.execute('DELETE FROM officer_window WHERE place=?', (place,))
                        return dict(status='not_recorded')
                    fingerprint = hmac.new(self.key, json.dumps([original, place]).encode(), hashlib.sha256).hexdigest()
                    old = self.window_db.execute('SELECT * FROM officer_window WHERE request_id=?', (request_id,)).fetchone()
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
                    if self.window_db.execute("SELECT COUNT(*) FROM officer_window WHERE json_extract(payload,'$.state')='pending'").fetchone()[0] >= 32:
                        return dict(status='not_recorded')
                    now, generation = self.clock(), self._window_generation()
                    payload = dict(question=question, answer=None, actions=[], state='pending', scope=scope,
                                   selected_model=None, actual_model=None, project_id=project_id)
                    self.window_db.execute('INSERT INTO officer_window VALUES (?,?,?,?,?,?,?)',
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
                with self.window_db:
                    self._window_purge()
                    row = self.window_db.execute('SELECT * FROM officer_window WHERE request_id=? AND generation=?',
                                         (token['request_id'], token['generation'])).fetchone()
                    if row is None:
                        return False
                    data = json.loads(row['payload'])
                    if not self._window_allowed(data['scope'], data.get('project_id')):
                        return False
                    if data.get('held') is True and result.get('engine_state'):
                        return True  # A held error is not a completed resumed answer.
                    if data.pop('held', False):
                        data['completed_at'] = self.clock()
                    data.pop('held_snapshot', None)
                    self._window_holds.discard(self._window_hold_key(token))
                    data.update(answer=bounded(result.get('text') or result.get('error') or '', 8192),
                        state='failed' if result.get('error') else 'answered',
                        selected_model=bounded(result['model'], 120) if isinstance(result.get('model'), str) else None,
                        actual_model=bounded(actual_model, 120) if isinstance(actual_model, str) else None)
                    data['actions'] = _merge_actions(data['actions'], self._window_actions(result), preserve_outcomes=True)
                    self.window_db.execute('UPDATE officer_window SET updated=?,payload=? WHERE request_id=?',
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
                with self.window_db:
                    self._window_purge()
                    found = self.window_db.execute('SELECT * FROM officer_window WHERE request_id=? AND generation=?',
                        (_action_parent(row), self._window_generation())).fetchone()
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
                    actions = _merge_actions(data['actions'], actions)
                    if [{key: value for key, value in item.items() if key != 'observation_status'}
                            for item in actions] == previous:
                        return
                    data['actions'] = actions
                    self.window_db.execute('UPDATE officer_window SET updated=?,payload=? WHERE request_id=?',
                                    (self.clock(), json.dumps(data), found['request_id']))
            except (OSError, sqlite3.Error, ValueError, TypeError, KeyError):
                return

    def window_read(self, scope, *, request_id=None, captured=None):
        place = scope_key(scope)
        with self.lock:
            try:
                if not self._window_available():
                    return empty()
                with self.window_db:
                    self._window_purge()
                    if (not self.window_db.execute('SELECT 1 FROM officer_window WHERE place=? LIMIT 1', (place,)).fetchone()
                            and not self._window_allowed(scope)):
                        return empty()
                    end = self.clock()
                    if request_id is not None:
                        anchor = self.window_db.execute('SELECT * FROM officer_window WHERE request_id=? AND place=?',
                                                 (request_id, place)).fetchone()
                        if anchor is None:
                            return empty()
                        held = self._window_payload(anchor).get('held_snapshot')
                        if held is not None:
                            if held.get('version') != self._window_version():
                                return empty()
                            return json.loads(json.dumps(held))
                        end = anchor['started']
                    rows = self.window_db.execute('SELECT * FROM officer_window WHERE place=? AND started' +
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
                    version = self._window_version()
                    digest = hashlib.sha256(json.dumps(dict(scope=scope, entries=entries, version=version),
                        sort_keys=True, ensure_ascii=False).encode()).hexdigest()
                    return dict(entries=entries, version=version, digest=digest)
            except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, OverflowError):
                return empty()
