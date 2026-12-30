"""Discovery from the providers' own records, so the bridge can find chats with Motet closed (D1.1).

Dormant: no product module imports this before switch-on. It produces the two inputs the bridge already takes:
the chat directory's live snapshot (which Codex chats can be reached directly, and the transports) and the Claude
service's chat facts (where each enrolled Claude chat is working now). Native records are the evidence, as ruled:
a root header or transcript proves the parent, and the latest record that states a folder proves the folder.

Evidence is complete or it is not known. A failed inventory, a short read, an unterminated or malformed record at
the tail, or a file that changed between its checks gives "not known", never an earlier answer: a Codex chat is
then not offered for direct reach, and a Claude chat has no folder, which refuses.

refresh() does all the reading, off any bridge lock or transaction, within one byte budget and one time limit;
what it could not reach resumes first at the next refresh. snapshot() and agents() only copy what the last refresh
published, so a send or a claim never waits on a file, a process check or a scan.
"""
from datetime import datetime
import io
import json
import os
import threading
import time
import uuid

from duplum import codex_transcript
from duplum.readiness import readiness_reason

WINDOW_MINUTES = 20            # start following: the file and its last record both inside this window
RETAIN = 6                     # keep following while the file changed within RETAIN windows (120 minutes)
TAIL_BYTES = 4_000_000         # one file's tail is read back at most this far, as the host's reader
FIRST_CHUNK = 16384            # the first slice of a tail; each later slice is four times the last, never re-read
HEADER_CHUNK = 4096            # a Codex header is read in slices this large, up to codex_transcript.MAX_HEADER
SCAN_BUDGET = 32 * 1024 * 1024  # every byte one refresh reads, headers and tails together; never overshot
SCAN_SECONDS = 0.5             # the time one refresh may spend reading; the rest resumes at the next refresh
FOLLOW_MAX = 1000              # chats followed at once; beyond it the newest are kept
CLAUDE_MAX = 1000              # enrolled Claude chats read per refresh
WALK_MAX = 100_000             # directory entries, folders included, one inventory walk may visit
FOLDER_CAP = 2000              # a folder is kept as its first 2,000 characters, as the host's text_of
PROBE_INTERVAL = 1.0           # the desktop process check runs at most once in this many seconds

TRANSPORT_REQUIRED = 'Codex desktop and verified queue transport are required.'
TRANSPORT_DOWN = 'Codex desktop or queue transport is unavailable.'
ANTIGRAVITY_OFF = 'Messaging is off in Antigravity'
UNKNOWN, ABSENT, STOPPED = 'unknown', 'absent', 'stopped'


def quiet_reason(window):
    """Today's sentence for a Codex chat not followed, its span from the keep-following clock."""
    minutes = window * RETAIN // 60
    hours = minutes // 60
    span = (('1 hour' if hours == 1 else '%d hours' % hours) if minutes and not minutes % 60
            else '1 minute' if minutes == 1 else '%d minutes' % minutes)
    return ('Motet has not seen this Codex chat active in the last %s, or has not found it yet. It can be messaged '
            'once it is active again.' % span)


class Budget:
    """The bytes and the time one refresh may still spend. A read asks first and never takes more than is left."""

    def __init__(self, nbytes, seconds, monotonic):
        self.left, self.spent, self._end, self._monotonic = nbytes, 0, monotonic() + seconds, monotonic

    def out(self):
        return self.left <= 0 or self._monotonic() >= self._end

    def take(self, source, n, exact=True):
        """Read n bytes from the current position: exactly n, or None when they are not all there (a short read);
        with exact=False, as many as the file still has."""
        if n > self.left:
            raise _Stopped()
        data = source.read(n) or b''
        self.left -= len(data)
        self.spent += len(data)
        return data if not exact or len(data) == n else None


class _Stopped(Exception):
    """The budget ran out before the evidence was complete: read again at the next refresh."""


def _uuid(value):
    try:
        return str(uuid.UUID(value)) == value
    except (TypeError, ValueError):
        return False


def record_time(value):
    try:
        return datetime.fromisoformat(value.replace('Z', '+00:00')).timestamp() if value else None
    except (TypeError, ValueError, OverflowError):
        return None


def tail_value(source, size, key, budget, accept=lambda record: True, limit=TAIL_BYTES):
    """(value, None) for the top-level string `key` of the file's last complete record that states one and that
    `accept` takes, read backwards in slices that never overlap; otherwise (None, why): ABSENT when no such record
    is within `limit` bytes, UNKNOWN when the tail cannot be trusted (an unterminated last record, a malformed or
    torn line before the one found, a short read, a read error). A budget that runs out raises _Stopped."""
    data, position, chunk = b'', size, FIRST_CHUNK
    try:
        while True:
            want = min(chunk, position, limit - len(data))
            if want <= 0:
                return None, ABSENT
            source.seek(position - want)
            got = budget.take(source, want)
            if got is None:
                return None, UNKNOWN
            position -= want
            data = got + data
            if not data.endswith(b'\n'):
                return None, UNKNOWN                      # the last record is still being written
            lines = data.split(b'\n')[:-1]
            if position > 0:
                lines = lines[1:]                         # the first piece may end a longer record: next slice
            for raw in reversed(lines):
                if not raw.strip():
                    continue
                try:
                    record = json.loads(raw)
                except (ValueError, RecursionError):
                    return None, UNKNOWN                  # a torn or malformed line is never skipped for an older one
                if not isinstance(record, dict) or not accept(record):
                    continue
                value = record.get(key)
                if isinstance(value, str):
                    return value, None
            if position == 0:
                return None, ABSENT
            chunk *= 4
    except OSError:
        return None, UNKNOWN


def _first_line(source, size, budget):
    """A Codex header: the first line, read in bounded slices never past the file's size, or None when it is longer
    than the header bound."""
    line = b''
    while len(line) <= codex_transcript.MAX_HEADER and len(line) < size:
        got = budget.take(source, min(HEADER_CHUNK, size - len(line), codex_transcript.MAX_HEADER + 1 - len(line)),
                          exact=False)
        line += got
        if b'\n' in line:
            return line[:line.index(b'\n') + 1]
        if not got:
            return None
    return None


def claude_folder(record):
    """The host's record filter for the folder (src/server.py:2432-2436): never a launch link's record, and only a
    non-empty string (the host's text_of drops anything else and keeps looking)."""
    return record.get('type') != 'derived-from' and isinstance(record.get('cwd'), str) and bool(record['cwd'])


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


def _rotated(keys, after):
    """Sorted keys, starting after the one a refresh stopped at, so later ones are never starved."""
    keys = sorted(keys)
    if after is None:
        return keys
    later = [key for key in keys if key > after]
    return later + [key for key in keys if key <= after]


class ProviderFacts:
    def __init__(self, codex_root, sessions, claude_root, *, transport_ready, desktop_running, antigravity_ready,
                 window_minutes=WINDOW_MINUTES, now=time.time, monotonic=time.monotonic):
        self._codex_root, self._sessions, self._claude_root = codex_root, sessions, claude_root
        self._transport_ready, self._desktop_running = transport_ready, desktop_running
        self._antigravity_ready = antigravity_ready
        self.window = int(window_minutes) * 60
        self._now, self._monotonic = now, monotonic
        self._follow = {}                                 # Codex native id -> (st_dev, st_ino) of its rollout
        self._codex_known = False                         # the last inventory was read in full
        self._codex_after = self._claude_after = None     # where the last refresh stopped
        self._sampled, self._desktop = None, False
        self._lock = threading.Lock()                     # guards only the published copies
        self._view, self._agents = {}, {}
        self.last_spent = 0

    # The readers: copies, no reading ----------------------------------------------------------------------------
    def snapshot(self):
        with self._lock:
            return {key: dict(value) for key, value in self._view.items()}

    def agents(self):
        with self._lock:
            return {key: dict(value) for key, value in self._agents.items()}

    def following(self):
        with self._lock:
            return frozenset(self._follow) if self._codex_known else frozenset()

    # One refresh: every read, off any bridge lock --------------------------------------------------------------
    def refresh(self, claude_ids=()):
        """Read the native records once, within SCAN_BUDGET bytes and SCAN_SECONDS, and publish the result. True
        when every part was read in full; what was not reached is read first at the next refresh."""
        now, budget = self._now(), Budget(SCAN_BUDGET, SCAN_SECONDS, self._monotonic)
        codex_complete = self._refresh_codex(now, budget)
        agents, claude_complete = self._read_claude(claude_ids, budget)
        view = self._view_of(self._sample())
        with self._lock:
            self._view, self._agents = view, agents
        self.last_spent = budget.spent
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

    def _refresh_codex(self, now, budget):
        try:
            rollouts = self._rollouts()
        except (OSError, codex_transcript.Unavailable):
            with self._lock:
                self._codex_known = False                 # not known: no Codex chat is offered for direct reach
            return False
        follow, ages, starts = {}, {}, []
        for ident, (path, project) in rollouts.items():
            try:
                st = os.lstat(path)
            except OSError:
                continue                                  # removed: no longer followed
            age = now - st.st_mtime
            ages[ident] = age
            if ident in self._follow:                     # kept by the file clock alone, the same file, either
                if 0 <= age <= self.window * RETAIN and self._follow[ident] == (st.st_dev, st.st_ino):
                    follow[ident] = self._follow[ident]   # clock able to veto (a backward step dates it ahead)
            elif 0 <= age < self.window:
                starts.append(ident)
        complete = True
        for ident in _rotated(starts, self._codex_after):
            if budget.out():
                complete = False
                break
            try:
                started = self._starts(*rollouts[ident], ident, now, budget)
            except _Stopped:
                complete = False
                break
            self._codex_after = ident
            if started is not None:
                follow[ident] = started
        if complete:
            self._codex_after = None
        if len(follow) > FOLLOW_MAX:
            follow = dict(sorted(follow.items(), key=lambda item: ages[item[0]])[:FOLLOW_MAX])
        with self._lock:
            self._follow, self._codex_known = follow, True
        return complete

    def _starts(self, path, project, ident, now, budget):
        """The rollout's identity when it is a verified root whose last complete timestamped record is inside the
        window, read through one open whose file is the one the clock was taken from; otherwise None."""
        try:
            source, st = codex_transcript.open_regular(self._sessions, path)
        except (OSError, codex_transcript.Unavailable):
            return None
        with source:
            try:
                now_st = os.lstat(path)
            except OSError:
                return None
            if (now_st.st_dev, now_st.st_ino, now_st.st_mtime) != (st.st_dev, st.st_ino, st.st_mtime):
                return None                               # changed between the clock and the open: not known
            raw = source.raw
            try:
                line = _first_line(raw, st.st_size, budget)
                codex_transcript.header(io.BytesIO(line or b''), ident, project)
            except (OSError, codex_transcript.Unavailable):
                return None
            stamp, _ = tail_value(raw, st.st_size, 'timestamp', budget)
        last = record_time(stamp)
        return (st.st_dev, st.st_ino) if last is not None and 0 <= now - last < self.window else None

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
                visited += 1
                if visited > WALK_MAX:
                    raise OSError('Claude transcript inventory exceeds its safe bound.')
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

    def _read_claude(self, claude_ids, budget):
        """{'c:' + id: the chat's native facts} for enrolled chats. A chat whose folder is not known (an inventory
        or read that failed, a tail that cannot be trusted, two files claiming it, or a refresh that ran out before
        reaching it) is present without a folder, which refuses, as a stage row without one does today. A chat
        with no transcript is absent, as from the stage."""
        ids = list(dict.fromkeys(claude_ids))[:CLAUDE_MAX]
        agents = {'c:' + ident: {'runtime': 'Claude'} for ident in ids}
        if not ids:
            return agents, True
        try:
            paths = self._claude_paths()
        except OSError:
            return agents, False                          # not known: every enrolled chat refuses this time
        for ident in ids:
            if ident not in paths:
                agents.pop('c:' + ident)                  # no transcript: absent, as from the stage
        complete = True
        for ident in _rotated([i for i in ids if paths.get(i)], self._claude_after):
            if budget.out():
                complete = False
                break
            try:
                folder = self._folder(paths[ident], budget)
            except _Stopped:
                complete = False
                break
            self._claude_after = ident
            if folder:                                    # two files claiming it never reach here: no folder
                agents['c:' + ident]['cwd'] = folder[:FOLDER_CAP]
        if complete:
            self._claude_after = None
        return agents, complete

    def _folder(self, path, budget):
        try:
            source, st = codex_transcript.open_regular(self._claude_root, path)
        except (OSError, codex_transcript.Unavailable):
            return None
        with source:
            folder, _ = tail_value(source.raw, st.st_size, 'cwd', budget, accept=claude_folder)
        return folder

    def _view_of(self, desktop):
        ready = bool(self._transport_ready())
        direct = ready and desktop
        view = {'__codex_transport__': dict(capability='unverified', reason=quiet_reason(self.window),
                                            outside_room=True) if direct else
                dict(capability='unavailable', reason=TRANSPORT_REQUIRED)}
        for ident in (self._follow if self._codex_known else ()):
            view['x:' + ident] = dict(capability='reachable', reason='') if direct else \
                dict(capability='unavailable', reason=TRANSPORT_DOWN)
        receiving = bool(self._antigravity_ready())
        view['__antigravity_transport__'] = dict(capability='reachable' if receiving else 'unavailable',
                                                 reason='' if receiving else ANTIGRAVITY_OFF,
                                                 supported_transport='antigravity_messages')
        view['__claude_transport__'] = dict(capability='unavailable', reason=readiness_reason('unverified'),
                                            readiness_cause='unverified')
        return view
