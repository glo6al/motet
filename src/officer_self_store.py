"""Private owner suggestion metadata; no writer, provider or working-file access.

SQLite follows the project's checked-pathname policy. POSIX checks refuse an
observable moved parent or replaced filename before statements run. They do not
provide descriptor-bound SQLite VFS identity: an ABA swap during SQLite's open
by another process under the same OS user is not excluded by these checks.
"""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import sqlite3
import threading
import time
import uuid

import motet_self_history as history
import private_storage

MAX_OPEN = 5
MAX_STALE_VISIBLE = 5
STALE = 'That suggestion has changed; look at it again.'
UNCONFIRMED = "The change's outcome isn't confirmed yet; Motet will settle it before the next answer."


class StoreError(ValueError):
    def __init__(self, message, status=409, outcome=None):
        super().__init__(message)
        self.status, self.outcome = status, outcome


def _id(value):
    return isinstance(value, str) and 0 < len(value) <= 200 and not any(ord(c) < 32 for c in value)


def _copy(value):
    return json.loads(history.canonical(value))


def _hashes(snapshot):
    if getattr(snapshot, 'state', None) != 'active':
        raise StoreError('Install and activate Motet before proposing a self change.')
    texts = getattr(snapshot, 'texts', None)
    if texts is None:
        raise StoreError('The active self is unavailable.')
    bundle = getattr(snapshot, 'bundle', None)
    if bundle is None:
        raise StoreError('The active skill roster is unavailable.')
    eligible = set(history.CORE_FILES)
    eligible.update('skills/' + card.skill + '.md' for card in bundle.skills)
    return {history.check_name(name): history.sha256(text)
            for name, text in texts.items() if name in eligible}


class Store:
    def __init__(self, path):
        self.path = private_storage.anchored(os.path.abspath(os.fspath(path)))
        self.lock = threading.RLock()
        self.db = self._fd = self._parent = None
        try:
            self._parent = private_storage.open_folder(os.path.dirname(self.path), private=True, writable=True, alone=True)
            self._fd = private_storage.open_private_rw(self.path, create=True)
            self._verify()
            self.db = sqlite3.connect(Path(self.path).as_uri() + '?mode=rw', uri=True,
                                      check_same_thread=False, isolation_level=None, timeout=5)
            self._verify()                 # Recheck the absolute path before any SQLite settings or DDL.
            self.db.row_factory = sqlite3.Row
            self.db.execute('PRAGMA journal_mode=DELETE')
            self.db.execute('PRAGMA synchronous=FULL')
            self.db.execute('PRAGMA secure_delete=ON')
            self.db.execute('PRAGMA temp_store=MEMORY')
            with self._transaction():
                self.db.execute('''CREATE TABLE IF NOT EXISTS activated (
                    file TEXT PRIMARY KEY, sha256 TEXT, revision INTEGER NOT NULL)''')
                self.db.execute('''CREATE TABLE IF NOT EXISTS cards (
                    id TEXT PRIMARY KEY, file TEXT NOT NULL, status TEXT NOT NULL,
                    text TEXT NOT NULL, sha256 TEXT NOT NULL, reason TEXT NOT NULL,
                    conflicts TEXT NOT NULL, base_digest TEXT NOT NULL, base_revision INTEGER NOT NULL,
                    op_id TEXT, generation INTEGER, created REAL NOT NULL, base_text TEXT)''')
                # Display-only history: old cards remain usable even when their
                # original base was not retained by the earlier schema.
                if 'base_text' not in {row['name'] for row in self.db.execute('PRAGMA table_info(cards)')}:
                    self.db.execute('ALTER TABLE cards ADD COLUMN base_text TEXT')
                self.db.execute('CREATE INDEX IF NOT EXISTS cards_status_created ON cards(status,created,id)')
                self.db.execute('''CREATE TABLE IF NOT EXISTS outcomes (
                    op_id TEXT PRIMARY KEY, data TEXT NOT NULL)''')
                self.db.execute('''CREATE TABLE IF NOT EXISTS admissions (
                    request_id TEXT PRIMARY KEY, data TEXT NOT NULL)''')
                self.db.execute('''CREATE TABLE IF NOT EXISTS unseen (
                    generation INTEGER PRIMARY KEY, data TEXT NOT NULL, seen INTEGER NOT NULL DEFAULT 0)''')
        except BaseException:
            self.close()
            raise

    def _verify(self):
        if self._parent is None or self._fd is None:
            raise StoreError('The self-change store is closed.', 503)
        private_storage.check_private_fd(self._fd, single_link=True)
        # Reopen by a fresh no-link walk: a held parent alone does not bind the
        # absolute pathname that SQLite uses on POSIX.
        with private_storage.open_folder(os.path.dirname(self.path), private=True) as current:
            if not os.path.samestat(current.stat(), self._parent.stat()):
                raise StoreError('The self-change store changed; restart Motet.', 503)
            descriptor = current.open(os.path.basename(self.path), private=True, single_link=True)
            try:
                if not os.path.samestat(os.fstat(descriptor), os.fstat(self._fd)):
                    raise StoreError('The self-change store changed; restart Motet.', 503)
            finally:
                os.close(descriptor)
        if not os.path.samestat(self._parent.child_stat(os.path.basename(self.path)), os.fstat(self._fd)):
            raise StoreError('The self-change store changed; restart Motet.', 503)
        if self.db is not None:
            databases = self.db.execute('PRAGMA database_list').fetchall()
            main = next((row[2] for row in databases if row[1] == 'main'), None)
            if main is None or os.path.normcase(os.path.abspath(main)) != os.path.normcase(self.path):
                raise StoreError('The self-change database pathname changed; restart Motet.', 503)
        if not private_storage.sqlite_companions_private(self.path, self._parent):
            raise StoreError('The self-change store cannot be opened safely.', 503)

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

    def _card(self, row):
        if row is None:
            return None
        card = dict(row)
        card['conflicts'] = json.loads(card['conflicts'])
        return card

    def _valid(self, card, hashes=None):
        current = self.db.execute('SELECT sha256,revision FROM activated WHERE file=?', (card['file'],)).fetchone()
        return (current is not None and current['sha256'] == card['base_digest']
                and current['revision'] == card['base_revision']
                and (hashes is None or hashes.get(card['file']) == card['base_digest']))

    def _pin(self, snapshot):
        hashes = _hashes(snapshot)
        # Recover the display base for pre-migration cards only while the
        # running snapshot still proves their exact original bytes.
        for name, digest in hashes.items():
            self.db.execute('UPDATE cards SET base_text=? WHERE file=? AND base_digest=? AND base_text IS NULL',
                            (snapshot.texts[name], name, digest))
        current = {row['file']: row for row in self.db.execute('SELECT * FROM activated')}
        for name in sorted(set(current) | set(hashes)):
            digest = hashes.get(name)
            old = current.get(name)
            if old is None:
                self.db.execute('INSERT INTO activated VALUES (?,?,?)', (name, digest, 1))
            elif old['sha256'] != digest:
                self.db.execute('UPDATE activated SET sha256=?,revision=revision+1 WHERE file=?', (digest, name))
        for row in self.db.execute("SELECT * FROM cards WHERE status='open'").fetchall():
            if not self._valid(row, hashes):
                self.db.execute("UPDATE cards SET status='stale' WHERE id=?", (row['id'],))
        return {row['file']: {'sha256': row['sha256'], 'revision': row['revision']}
                for row in self.db.execute('SELECT * FROM activated')}

    def pin(self, snapshot):
        with self._transaction():
            return self._pin(snapshot)

    def _admission(self, request_id):
        row = self.db.execute('SELECT data FROM admissions WHERE request_id=?', (request_id,)).fetchone()
        if row is None:
            return None
        outcome = json.loads(row[0])
        if outcome['status'] != 'admitted':
            return outcome
        ids = outcome['card_ids']
        placeholders = ','.join('?' for _ in ids)
        rows = self.db.execute('SELECT * FROM cards WHERE id IN (' + placeholders + ')', ids).fetchall()
        by_id = {row['id']: self._card(row) for row in rows}
        if set(by_id) != set(ids):
            return {'status': 'unavailable', 'card_ids': ids, 'cards': [],
                    'error': 'The earlier suggestions were recorded but are unavailable.'}
        return dict(outcome, cards=[by_id[card_id] for card_id in ids])

    def admission(self, request_id):
        """A saved admission, including closed cards or a durable capacity refusal."""
        if not _id(request_id):
            raise StoreError('The request identifier is invalid.')
        with self.lock:
            self._verify()
            return self._admission(request_id)

    def admit(self, items, snapshot, request_id=None):
        if request_id is not None and not _id(request_id):
            raise StoreError('The request identifier is invalid.')
        with self._transaction():
            # Lookup precedes even item and snapshot checks: a retry cannot become a new admission.
            outcome = self._admission(request_id) if request_id is not None else None
            if outcome is None:
                hashes = _hashes(snapshot)
                if not isinstance(items, (list, tuple)) or not items or len(items) > MAX_OPEN:
                    raise StoreError('Propose between one and five suggestions.')
                prepared = []
                for item in items:
                    if not isinstance(item, dict) or set(item) != {'file', 'text', 'reason', 'conflicts'}:
                        raise StoreError('A self-change suggestion is incomplete.')
                    name = history.check_name(item['file'])
                    text, reason, conflicts = item['text'], item['reason'], item['conflicts']
                    if (name not in hashes or not isinstance(text, str) or len(text.encode('utf-8')) > history.MAX_FILE_BYTES
                            or not isinstance(reason, str) or not reason.strip() or len(reason) > 2000
                            or not isinstance(conflicts, list)):
                        raise StoreError('A self-change suggestion is invalid.')
                    history.decode_text(text.encode('utf-8'))
                    prepared.append((name, text, reason, _copy(conflicts)))
                count = self.db.execute("SELECT COUNT(*) FROM cards WHERE status IN ('open','applying')").fetchone()[0]
                if count + len(prepared) > MAX_OPEN:
                    outcome = {'status': 'refused', 'http_status': 429,
                               'error': 'Five suggestions are already open; apply or dismiss one first.'}
                else:
                    admitted = []
                    for name, text, reason, conflicts in prepared:
                        active = self.db.execute('SELECT * FROM activated WHERE file=?', (name,)).fetchone()
                        if active is None or active['sha256'] != hashes[name]:
                            raise StoreError(STALE)
                        card_id = str(uuid.uuid4())
                        self.db.execute('INSERT INTO cards VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)',
                            (card_id, name, 'open', text, history.sha256(text), reason, history.canonical(conflicts).decode(),
                             active['sha256'], active['revision'], None, None, time.time(), snapshot.texts[name]))
                        admitted.append(card_id)
                    outcome = {'status': 'admitted', 'card_ids': admitted}
                if request_id is not None:
                    self.db.execute('INSERT INTO admissions VALUES (?,?)',
                                    (request_id, history.canonical(outcome).decode()))
                if outcome['status'] == 'admitted':
                    outcome = dict(outcome, cards=[self._card(self.db.execute('SELECT * FROM cards WHERE id=?',
                                               (card_id,)).fetchone()) for card_id in outcome['card_ids']])
        # A recorded refusal must commit before it is raised to the HTTP caller.
        if outcome['status'] == 'refused':
            raise StoreError(outcome['error'], outcome['http_status'], outcome=outcome)
        if outcome['status'] == 'unavailable':
            raise StoreError(outcome['error'], 503, outcome=outcome)
        return outcome['cards']

    def get(self, card_id):
        with self.lock:
            self._verify()
            return self._card(self.db.execute('SELECT * FROM cards WHERE id=?', (card_id,)).fetchone())

    def list_cards(self, status='open'):
        if status is not None and status not in ('open', 'applying', 'applied', 'dismissed', 'stale'):
            raise StoreError('Unknown suggestion status.')
        with self.lock:
            self._verify()
            rows = self.db.execute('SELECT * FROM cards' + (' WHERE status=?' if status is not None else '') +
                                   ' ORDER BY created,id', (() if status is None else (status,)))
            return [self._card(row) for row in rows]

    def active_cards(self):
        """Open/applying cards and a bounded window of stale cards still dismissible.

        Dismissing a visible stale card lets an older stale card enter the next
        reading. No suggestion history is removed to enforce the display bound.
        """
        with self.lock:
            self._verify()
            pending = self.db.execute(
                "SELECT * FROM cards WHERE status IN ('open','applying') ORDER BY created,id LIMIT ?", (MAX_OPEN,)).fetchall()
            stale = self.db.execute(
                "SELECT * FROM cards WHERE status='stale' ORDER BY created DESC,id DESC LIMIT ?", (MAX_STALE_VISIBLE,)).fetchall()
            return [self._card(row) for row in sorted(pending + stale, key=lambda row: (row['created'], row['id']))]

    cards = list_cards

    def _replay(self, op_id):
        row = self.db.execute('SELECT data FROM outcomes WHERE op_id=?', (op_id,)).fetchone()
        return json.loads(row[0]) if row else None

    def replay(self, op_id):
        if not _id(op_id):
            raise StoreError('The operation identifier is invalid.')
        with self.lock:
            self._verify()
            return self._replay(op_id)

    def _require_unreserved_operation(self, op_id):
        # The surrounding BEGIN IMMEDIATE serializes this claim across connections.
        if self.db.execute("SELECT 1 FROM cards WHERE status='applying' AND op_id=? LIMIT 1", (op_id,)).fetchone():
            raise StoreError('This operation is already applying a suggestion.')

    def dismiss(self, card_id, sha=None, op_id=None):
        if op_id is not None and not _id(op_id):
            raise StoreError('The operation identifier is invalid.')
        with self._transaction():
            if op_id is not None:
                previous = self._replay(op_id)
                if previous is not None:
                    return previous
                self._require_unreserved_operation(op_id)
            card = self._card(self.db.execute('SELECT * FROM cards WHERE id=?', (card_id,)).fetchone())
            if (card is None or card['status'] not in ('open', 'stale')
                    or card['status'] == 'stale' and sha is None
                    or sha is not None and sha != card['sha256']):
                raise StoreError(STALE)
            self.db.execute("UPDATE cards SET status='dismissed',op_id=? WHERE id=?", (op_id, card_id))
            result = dict(card, status='dismissed', op_id=op_id)
            if op_id is not None:
                self.db.execute('INSERT INTO outcomes VALUES (?,?)', (op_id, history.canonical(result).decode()))
            return result

    @contextmanager
    def reservation(self, card_id, sha, op_id, snapshot, expected_files, *, publication_absent=None):
        if not _id(op_id):
            raise StoreError('The operation identifier is invalid.')
        hashes = _hashes(snapshot)
        with self._transaction():
            previous = self._replay(op_id)
            if previous is not None:
                raise StoreError('This operation already has an outcome.', outcome=previous)
            self._require_unreserved_operation(op_id)
            card = self._card(self.db.execute('SELECT * FROM cards WHERE id=?', (card_id,)).fetchone())
            if (card is None or card['status'] != 'open' or card['sha256'] != sha
                    or expected_files != {card['file']: card['text']} or not self._valid(card, hashes)):
                raise StoreError(STALE)
            self.db.execute("UPDATE cards SET status='applying',op_id=? WHERE id=?", (op_id, card_id))
        try:
            yield True
        except (history.SelfError, ValueError, OSError, sqlite3.Error):
            # The callback runs under the caller's still-held activation writer
            # locks, before taking our database lock. Exception type alone does
            # not prove that a checkpoint or change record was never published.
            absent = False
            try:
                absent = callable(publication_absent) and publication_absent() is True
            except Exception:
                pass                         # An unreadable proof is an unknown outcome.
            if not absent:
                raise StoreError(UNCONFIRMED, 503) from None
            with self._transaction():
                current = self._card(self.db.execute('SELECT * FROM cards WHERE id=?', (card_id,)).fetchone())
                if current and current['status'] == 'applying' and current['op_id'] == op_id:
                    state = 'open' if self._valid(current) else 'stale'
                    self.db.execute('UPDATE cards SET status=?,op_id=NULL WHERE id=?', (state, card_id))
            raise

    def settle(self, records, snapshot=None):
        prepared = []
        for record in records:
            if (not isinstance(record, dict) or record.get('kind') not in ('change', 'apply', 'undo')
                    or type(record.get('generation')) is not int or record['generation'] < 1
                    or not _id(record.get('op_id')) or not _id(record.get('request_id'))
                    or not isinstance(record.get('files'), dict) or not record['files']):
                raise StoreError('A committed self-change outcome is invalid.')
            prepared.append(_copy(record))
        with self._transaction():
            if snapshot is not None:
                self._pin(snapshot)
            committed_ops = set()
            for record in prepared:
                op_id, generation = record['op_id'], record['generation']
                committed_ops.add(op_id)
                result = dict(record, durable=True, replay=True)
                old = self._replay(op_id)
                if old is not None and old != result:
                    raise StoreError('An operation identifier names different committed outcomes.')
                self.db.execute('INSERT OR IGNORE INTO outcomes VALUES (?,?)', (op_id, history.canonical(result).decode()))
                if record['kind'] == 'apply':
                    card = self._card(self.db.execute('SELECT * FROM cards WHERE id=?', (record.get('card_id'),)).fetchone())
                    if card is not None:
                        entry = record['files'].get(card['file'])
                        if not isinstance(entry, dict) or entry.get('to') != card['sha256']:
                            raise StoreError('The committed suggestion does not match its approved text.')
                        self.db.execute("UPDATE cards SET status='applied',op_id=?,generation=? WHERE id=?",
                                        (op_id, generation, card['id']))
                unseen = {'generation': generation, 'files': sorted(record['files']),
                          'kind': record['kind'], 'request_id': record['request_id'], 'op_id': op_id}
                existing = self.db.execute('SELECT data FROM unseen WHERE generation=?', (generation,)).fetchone()
                data = history.canonical(unseen).decode()
                if existing is not None and existing[0] != data:
                    raise StoreError('A generation names different committed outcomes.')
                self.db.execute('INSERT OR IGNORE INTO unseen(generation,data) VALUES (?,?)', (generation, data))
            for row in self.db.execute("SELECT * FROM cards WHERE status='applying'").fetchall():
                if row['op_id'] not in committed_ops and self._replay(row['op_id']) is None:
                    state = 'open' if self._valid(row) else 'stale'
                    self.db.execute('UPDATE cards SET status=?,op_id=NULL WHERE id=?', (state, row['id']))

    def unseen(self):
        with self.lock:
            self._verify()
            return [json.loads(row[0]) for row in self.db.execute(
                'SELECT data FROM unseen WHERE seen=0 ORDER BY generation DESC')]

    def seen(self, generation):
        if type(generation) is not int or generation < 1:
            raise StoreError('The generation is invalid.')
        with self._transaction():
            return self.db.execute('UPDATE unseen SET seen=1 WHERE generation=?', (generation,)).rowcount > 0
