"""Discovery from the providers' own records, so the bridge can find chats with Motet closed (D1.1).

Dormant: no product module imports this before switch-on. It produces the two inputs the bridge already takes:
the chat directory's live snapshot (which Codex chats can be reached directly, and the transports) and the Claude
service's chat facts (where each enrolled Claude chat is working now). Native records are the evidence, as ruled:
a root header or transcript proves the parent, and the latest record that states a folder proves the folder.

refresh() does all the reading, off any bridge lock or transaction. snapshot() and agents() only copy what the last
refresh published, so a send or a claim never waits on a file, a process check or a scan.
"""
from datetime import datetime
import json
import os
import threading
import time
import uuid

from duplum import codex_transcript
from duplum.readiness import readiness_reason

WINDOW_MINUTES = 20            # start following: the file and its last record both inside this window
RETAIN = 6                     # keep following while the file changed within RETAIN windows (120 minutes)
TAIL_BYTES = 4_000_000         # never more than this is read from one file's tail, as the host's reader
FIRST_CHUNK = 16384
READ_BUDGET = 32 * 1024 * 1024  # tail bytes one refresh may read; the rest resume at the next refresh
FOLLOW_MAX = 1000              # chats followed at once; beyond it the newest are kept
CLAUDE_MAX = 1000              # enrolled Claude chats read per refresh
WALK_MAX = 100_000             # directory entries one inventory walk may visit
PROBE_INTERVAL = 1.0           # the desktop process check runs at most once in this many seconds

TRANSPORT_REQUIRED = 'Codex desktop and verified queue transport are required.'
TRANSPORT_DOWN = 'Codex desktop or queue transport is unavailable.'
ANTIGRAVITY_OFF = 'Messaging is off in Antigravity'


def quiet_reason(window):
    """Today's sentence for a Codex chat not followed, its span from the keep-following clock."""
    minutes = window * RETAIN // 60
    hours = minutes // 60
    span = (('1 hour' if hours == 1 else '%d hours' % hours) if minutes and not minutes % 60
            else '1 minute' if minutes == 1 else '%d minutes' % minutes)
    return ('Motet has not seen this Codex chat active in the last %s, or has not found it yet. It can be messaged '
            'once it is active again.' % span)


def tail_value(root, path, key, limit=TAIL_BYTES):
    """(value, bytes read): the top-level string `key` of the file's last complete record that states one, read
    backwards from the tail through the no-link opener. A nested value never counts. None when no such record is
    found within `limit` bytes, or the file cannot be read: not evidence."""
    read = 0
    try:
        source, st = codex_transcript.open_regular(root, path)
    except (OSError, codex_transcript.Unavailable):
        return None, read
    with source:
        size, n = st.st_size, FIRST_CHUNK
        while True:
            n = min(n, size, limit)
            source.seek(size - n)
            data = source.read(n)
            read += len(data)
            pieces = data.split(b'\n')
            if n < size:
                pieces = pieces[1:]                       # the first piece may end a longer record
            for raw in reversed([piece for piece in pieces if piece.strip()]):
                try:
                    record = json.loads(raw)
                except ValueError:
                    continue
                value = record.get(key) if isinstance(record, dict) else None
                if isinstance(value, str):
                    return value, read
            if n >= size or n >= limit:
                return None, read
            n *= 4


def _uuid(value):
    try:
        return str(uuid.UUID(value)) == value
    except ValueError:
        return False


def record_time(value):
    try:
        return datetime.fromisoformat(value.replace('Z', '+00:00')).timestamp() if value else None
    except (TypeError, ValueError, OverflowError):
        return None


def claude_rows(readiness_cause, entries, agents):
    """The directory's Claude rows, as the host builds them, from enrollment records the caller read under its own
    lock and the native chat facts of agents()."""
    rows = {}
    for entry in entries:
        aid = entry['agent']
        cause = readiness_cause(aid, entry, agents.get(aid), peer=True)
        rows[aid] = dict(capability='reachable' if not cause else 'unavailable', readiness_cause=cause,
                         reason=readiness_reason(cause), supported_transport='claude_mod',
                         mod_enrollment=entry['id'], project=entry['project'])
    return rows


class ProviderFacts:
    def __init__(self, codex_root, sessions, claude_root, *, transport_ready, desktop_running, antigravity_ready,
                 window_minutes=WINDOW_MINUTES, now=time.time, monotonic=time.monotonic):
        self._codex_root, self._sessions, self._claude_root = codex_root, sessions, claude_root
        self._transport_ready, self._desktop_running = transport_ready, desktop_running
        self._antigravity_ready = antigravity_ready
        self.window = int(window_minutes) * 60
        self._now, self._monotonic = now, monotonic
        self._follow = {}                                 # Codex native id -> (st_dev, st_ino) of its rollout
        self._sampled, self._desktop = None, False
        self._lock = threading.Lock()                     # guards only the published copies
        self._view, self._agents = {}, {}

    # The readers: copies, no reading ----------------------------------------------------------------------------
    def snapshot(self):
        with self._lock:
            return {key: dict(value) for key, value in self._view.items()}

    def agents(self):
        with self._lock:
            return {key: dict(value) for key, value in self._agents.items()}

    def following(self):
        with self._lock:
            return frozenset(self._follow)

    # One refresh: every read, off any bridge lock --------------------------------------------------------------
    def refresh(self, claude_ids=()):
        """Read the native records once and publish the result. True when every part was read in full; a part
        that stopped at a bound or could not be read keeps its earlier answer and is read again next time."""
        now = self._now()
        codex_complete = self._refresh_codex(now)
        desktop = self._sample()
        agents, claude_complete = self._read_claude(claude_ids)
        view = self._view_of(desktop)
        with self._lock:
            self._view, self._agents = view, agents
        return codex_complete and claude_complete

    def _rollouts(self):
        """{native id: (rollout path, project or None)}: the index's eligible roots, or without an index today's
        header-only inventory of the session folders."""
        entries = codex_transcript.index(self._codex_root)
        if entries is not None:
            found = {}
            for ident, entry in entries.items():
                try:
                    found[ident] = (codex_transcript.selected(entry), entry['cwd'])
                except codex_transcript.Unavailable:
                    continue                              # archived, a child, or not a root: never followed
            return found
        found, pending, visited = {}, [(self._sessions, 0)], 0
        while pending:
            folder, depth = pending.pop()
            with os.scandir(folder) as listing:
                for item in listing:
                    visited += 1
                    if visited > WALK_MAX:
                        raise codex_transcript.Unavailable('Codex transcript inventory exceeds its safe bound.')
                    if item.is_symlink() or item.name.startswith('.'):
                        continue
                    if item.is_dir(follow_symlinks=False) and depth < 3:
                        pending.append((item.path, depth + 1))
                    elif depth == 3 and codex_transcript.filename_id(item.name):
                        found[codex_transcript.filename_id(item.name)] = (item.path, None)
        return found

    def _refresh_codex(self, now):
        try:
            rollouts = self._rollouts()
        except (OSError, codex_transcript.Unavailable):
            return False                                  # nothing is started or ended on an unreadable inventory
        follow, ages, budget, complete = {}, {}, READ_BUDGET, True
        for ident, (path, project) in rollouts.items():
            try:
                st = os.lstat(path)
            except OSError:
                continue                                  # removed: no longer followed
            age = now - st.st_mtime
            ages[ident] = age
            if ident in self._follow:
                if age <= self.window * RETAIN and self._follow[ident] == (st.st_dev, st.st_ino):
                    follow[ident] = self._follow[ident]   # kept by the file clock alone, the same file
                continue
            if not 0 <= age < self.window:
                continue
            if budget <= 0:
                complete = False                          # read at the next refresh
                continue
            started, read = self._starts(path, ident, project, now)
            budget -= read
            if started:
                follow[ident] = (st.st_dev, st.st_ino)
        if len(follow) > FOLLOW_MAX:
            follow = dict(sorted(follow.items(), key=lambda item: ages[item[0]])[:FOLLOW_MAX])
        with self._lock:
            self._follow = follow
        return complete

    def _starts(self, path, ident, project, now):
        """A verified root whose last complete timestamped record is inside the window: (start, bytes read)."""
        try:
            source, _ = codex_transcript.open_regular(self._sessions, path)
            with source:
                codex_transcript.header(source, ident, project)
        except (OSError, codex_transcript.Unavailable):
            return False, 0
        stamp, read = tail_value(self._sessions, path, 'timestamp')
        last = record_time(stamp)
        return last is not None and 0 <= now - last < self.window, read

    def _sample(self):
        """The desktop process check, at most once in PROBE_INTERVAL seconds; never run by a reader."""
        tick = self._monotonic()
        if self._sampled is None or not 0 <= tick - self._sampled < PROBE_INTERVAL:
            try:
                self._desktop = bool(self._desktop_running())
            except Exception:
                self._desktop = False
            self._sampled = tick
        return self._desktop

    def _claude_paths(self):
        """{native id: transcript path, or None when two files claim it}: root transcripts only, one folder down
        from the projects root, so a sub-agent's file is never one of them."""
        found, visited = {}, 0
        with os.scandir(self._claude_root) as projects:
            for folder in projects:
                if folder.is_symlink() or folder.name.startswith('.') or not folder.is_dir(follow_symlinks=False):
                    continue
                with os.scandir(folder.path) as files:
                    for item in files:
                        visited += 1
                        if visited > WALK_MAX:
                            raise OSError('Claude transcript inventory exceeds its safe bound.')
                        stem, dot, suffix = item.name.rpartition('.')
                        if dot and suffix == 'jsonl' and not item.is_symlink() and _uuid(stem):
                            found[stem] = None if stem in found else item.path
        return found

    def _read_claude(self, claude_ids):
        """{'c:' + id: the chat's native facts} for enrolled chats. A transcript whose folder cannot be read, or
        that two files claim, is present without a folder, which refuses, as a stage row without one does today."""
        ids = list(dict.fromkeys(claude_ids))[:CLAUDE_MAX]
        if not ids:
            return {}, True
        try:
            paths = self._claude_paths()
        except OSError:
            return self.agents(), False
        agents, budget, complete = {}, READ_BUDGET, True
        for ident in ids:
            if ident not in paths:
                continue                                  # no transcript: absent, as from the stage
            item = {'runtime': 'Claude'}
            if paths[ident] is not None and budget > 0:
                folder, read = tail_value(self._claude_root, paths[ident], 'cwd')
                budget -= read
                if folder:
                    item['cwd'] = folder
            elif budget <= 0:
                complete = False
            agents['c:' + ident] = item
        return agents, complete

    def _view_of(self, desktop):
        ready = bool(self._transport_ready())
        direct = ready and desktop
        view = {'__codex_transport__': dict(capability='unverified', reason=quiet_reason(self.window),
                                            outside_room=True) if direct else
                dict(capability='unavailable', reason=TRANSPORT_REQUIRED)}
        for ident in self._follow:
            view['x:' + ident] = dict(capability='reachable', reason='') if direct else \
                dict(capability='unavailable', reason=TRANSPORT_DOWN)
        receiving = bool(self._antigravity_ready())
        view['__antigravity_transport__'] = dict(capability='reachable' if receiving else 'unavailable',
                                                 reason='' if receiving else ANTIGRAVITY_OFF,
                                                 supported_transport='antigravity_messages')
        view['__claude_transport__'] = dict(capability='unavailable', reason=readiness_reason('unverified'),
                                            readiness_cause='unverified')
        return view
