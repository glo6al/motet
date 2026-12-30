"""Discovery from the providers' own records, so the bridge can find chats with Motet closed (D1.1).

Dormant: no product module imports this before switch-on. It produces the two inputs the bridge already takes:
the chat directory's live snapshot (which Codex chats can be reached directly, and the transports) and the Claude
service's chat facts (where each enrolled Claude chat is working now). Native records are the evidence, as ruled:
a root header or transcript proves the parent, and the latest record that states a folder proves the folder.

Only complete records count, as the host reads them: a record still being written (an unterminated last line)
and a malformed terminated line are skipped for the last complete record before them, which can make a chat look
older, never fresher. A file is read through one descriptor up to the size seen when it was opened, so appended bytes
are simply not read this time; the file is then checked to be the same file (device and inode) before anything read
from it is published. A short read (the file shrank), a read or seek error, JSON too deep to decode, or a file
replaced during the read is "not known": a Codex chat is not started and a Claude chat has no folder, which refuses.

A chat keeps the answer of its last complete observation while its file is still the same file, opened afresh with
no content read, and inside the ruled clocks: through a refresh that did not reach it, or an inventory that failed.
A chat a refresh found missing, replaced, unreadable or (by a complete inventory) archived or a child is dropped at
once; a chat never completely observed is never offered. Nothing uncertain creates reach.

refresh() does all the reading, off any bridge lock or transaction, within one byte budget and one time limit; what
it could not reach resumes first at the next refresh, and the two providers take turns at going first, so neither
can starve the other. The time limit is checked before each chat: an inventory, the opens that check identity, and
the reads within one chat (at most TAIL_BYTES plus a header) can run past it. How often refresh() runs is the
caller's: switch-on must refresh at least every 10 seconds (a stated requirement of that cut, not something this
module guarantees). snapshot() and agents() only copy what the last refresh published, so a send or a claim never
waits on a file, a process check or a scan.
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

    def take(self, source, n):
        """Read n bytes from the current position: exactly n, or None when they are not all there (a short read)."""
        if n > self.left:
            raise _Stopped()
        data = source.read(n) or b''
        self.left -= len(data)
        self.spent += len(data)
        return data if len(data) == n else None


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
    """(value, None) for the top-level string `key` of the last complete record within the file's first `size`
    bytes that states one and that `accept` takes, read backwards in slices that never overlap. As the host's reader
    (src/server.py:323-334), an unterminated last piece (a record still being written, even one that would parse)
    and a malformed terminated line are skipped. Otherwise (None, why): ABSENT when no such record is within `limit`
    bytes; UNKNOWN when the tail could not be read (a short read, a read or seek error, JSON too deep to decode). A
    budget that runs out raises _Stopped."""
    data, position, chunk = b'', size, FIRST_CHUNK
    try:
        while True:
            want = min(chunk, position, limit - len(data))
            if want <= 0:
                return None, ABSENT
            source.seek(position - want)
            got = budget.take(source, want)
            if got is None:
                return None, UNKNOWN                      # the file shrank under the read
            position -= want
            data = got + data
            lines = data.split(b'\n')[:-1]               # the last piece is unterminated (or empty): skipped
            if position > 0:
                lines = lines[1:]                         # the first piece may end a longer record: next slice
            for raw in reversed(lines):
                if not raw.strip():
                    continue
                try:
                    record = json.loads(raw)
                except ValueError:
                    continue                              # malformed or torn: skipped, as the host does
                except RecursionError:
                    return None, UNKNOWN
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
    """A Codex header: the first line, read in bounded slices never past the size seen at open. None (not known)
    when it is longer than the header bound, not terminated within that size, or a read comes back short: a short
    read is never taken for the end of the file."""
    line = b''
    while len(line) <= codex_transcript.MAX_HEADER and len(line) < size:
        got = budget.take(source, min(HEADER_CHUNK, size - len(line), codex_transcript.MAX_HEADER + 1 - len(line)))
        if got is None:
            return None
        line += got
        if b'\n' in line:
            return line[:line.index(b'\n') + 1]
    return None


def _same(path, st):
    """Whether `path` still names the file of `st` (device and inode): it was not replaced while it was read."""
    try:
        now = os.lstat(path)
    except OSError:
        return False
    return (now.st_dev, now.st_ino) == (st.st_dev, st.st_ino)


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
                 window_minutes=WINDOW_MINUTES, now=time.time, monotonic=time.monotonic, clock_tick=None):
        self._codex_root, self._sessions, self._claude_root = codex_root, sessions, claude_root
        self._transport_ready, self._desktop_running = transport_ready, desktop_running
        self._antigravity_ready = antigravity_ready
        self.window = int(window_minutes) * 60
        self._now, self._monotonic = now, monotonic
        self._tick = time.get_clock_info('time').resolution if clock_tick is None else float(clock_tick)
        self._follow = {}                                 # Codex native id -> (rollout path, st_dev, st_ino, size read)
        self._seen = {}                                   # Claude native id -> (path, st_dev, st_ino, size read, folder)
        self._codex_after = self._claude_after = None     # where the last refresh stopped
        self._adopt = frozenset()                         # Codex native ids a live host feed follows (ruled B2)
        self._barred = set()                              # refused by this rule: never adopted until it starts anew
        self._mtimes = {}                                 # Codex native id -> file time at its last check
        self._claude_first = True                         # the providers take turns at going first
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
            return frozenset(self._follow)

    def followed(self):
        """{Codex native id: ((path, device, inode, size read), file time at its last check)}: the verified
        rollout each followed chat is followed by, never an id alone."""
        with self._lock:
            return {ident: (identity, self._mtimes[ident]) for ident, identity in self._follow.items()}

    def kept(self, mtime):
        """Whether a file of this time is inside this rule's own keep-following clock now, read at call time."""
        age = self._age(mtime)
        return age is not None and age <= self.window * RETAIN

    def adopt(self, idents):
        """The Codex chats a live host feed follows, replacing the last call's (ruled B2). Each refresh takes in
        only those this rule's own checks accept: a root the inventory lists, whose header proves it a root,
        whose file is inside the 120-minute clock, read within the refresh's budget. A chat this rule refused
        (cut short, replaced, failing its proof) is not adopted until this rule starts it anew. An empty call ends
        it, as when the feed is gone."""
        self._adopt = frozenset(idents)

    # One refresh: every read, off any bridge lock --------------------------------------------------------------
    def refresh(self, claude_ids=(), still=lambda: True):
        """Read the native records once, within SCAN_BUDGET bytes and SCAN_SECONDS, and publish the result. True
        when every part was read in full; what was not reached is read first at the next refresh. Chats adopted in
        this refresh are discarded unless `still()` (the feed that asked for them is still live) at its end."""
        budget = Budget(SCAN_BUDGET, SCAN_SECONDS, self._monotonic)
        self._claude_first = first = not self._claude_first
        if first:
            agents, claude_complete = self._read_claude(claude_ids, budget)
        follow, mtimes, adopted, codex_complete = self._refresh_codex(budget)
        if not first:
            agents, claude_complete = self._read_claude(claude_ids, budget)
        if adopted and not still():
            for ident in adopted:
                follow.pop(ident, None)                   # begun under a feed that has since lapsed
        with self._lock:
            self._follow, self._mtimes = follow, {ident: mtimes[ident] for ident in follow}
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

    @staticmethod
    def _held(root, path, dev, ino, size):
        """The file's stat through a fresh open, reading no content, while `path` is still that plain regular file
        (device and inode), no shorter than at its last complete read, and can be opened for reading; None when it
        is missing, replaced, cut short, linked or unreadable. As the host's tail (server.py, Tail.poll), a file
        deleted and written again under a reused inode number and at least as long is not seen as replaced. A Claude
        folder carried so lasts until the next complete read of that chat; a followed Codex chat is not read again,
        so its follow lasts while the replacement's file clock stays inside the keep-following window."""
        try:
            source, st = codex_transcript.open_regular(root, path)
        except (OSError, codex_transcript.Unavailable):
            return None
        source.close()
        return st if (st.st_dev, st.st_ino) == (dev, ino) and st.st_size >= size else None

    def _age(self, stamp):
        """Seconds from `stamp` to the wall clock read now. A stamp ahead of it by no more than the clock's own
        stated resolution counts as now: on a coarse clock, something written in the current tick can read as
        slightly ahead. Anything further ahead is None, a veto, as ruled: a clock that stepped back."""
        age = self._now() - stamp
        if age >= 0:
            return age
        return 0.0 if -age <= self._tick else None

    def _refresh_codex(self, budget):
        """(follow, file times, ids adopted in this refresh, complete). Each file age is taken against the wall
        clock read after that file's stat, so an app writing during the refresh never dates its file ahead by more
        than one tick of that clock; only a clock that stepped back does, and that vetoes, as ruled."""
        try:
            rollouts = self._rollouts()
        except (OSError, codex_transcript.Unavailable):
            rollouts = None                               # not known: only what complete evidence gave is kept
        follow, ages, mtimes = {}, {}, {}
        for ident, (path, dev, ino, size) in self._follow.items():
            if rollouts is not None:
                if ident not in rollouts:
                    continue                              # archived, a child or removed: let go at once
                path = rollouts[ident][0]
            st = self._held(self._sessions, path, dev, ino, size)
            if st is None:
                self._barred.add(ident)                   # refused: not adopted until this rule starts it anew
                continue
            age = self._age(st.st_mtime)
            if age is not None and age <= self.window * RETAIN:
                follow[ident], ages[ident], mtimes[ident] = (path, dev, ino, size), age, st.st_mtime
        complete = rollouts is not None
        adopted = []
        for ident in sorted(self._adopt) if rollouts is not None else ():
            if ident in follow or ident in self._follow or ident in self._barred or ident not in rollouts:
                continue                                  # followed, refused this pass or before, or not a listed root
            if budget.out():
                complete = False
                break
            try:
                found = self._starts(*rollouts[ident], ident, budget, adopt=True)
            except _Stopped:
                complete = False
                break
            if found is None:
                self._barred.add(ident)                   # failing this rule's own proof: never adopted on its word
            else:
                (follow[ident], ages[ident]), mtimes[ident] = found[:2], found[2]
                adopted.append(ident)
        starts = []
        for ident, (path, project) in (rollouts or {}).items():
            if ident in self._follow or ident in follow:
                continue                                  # kept or let go above; a let-go chat may start afresh later
            try:
                st = os.lstat(path)
            except OSError:
                continue
            age = self._age(st.st_mtime)
            if age is not None and age < self.window:         # a candidate: the open's own stat decides
                starts.append(ident)
        for ident in _rotated(starts, self._codex_after):
            if budget.out():
                complete = False
                break
            try:
                started = self._starts(*rollouts[ident], ident, budget)
            except _Stopped:
                complete = False
                break
            self._codex_after = ident
            if started is not None:
                (follow[ident], ages[ident]), mtimes[ident] = started[:2], started[2]
                self._barred.discard(ident)               # this rule accepted it anew
        if complete:
            self._codex_after = None
        if len(follow) > FOLLOW_MAX:
            follow = dict(sorted(follow.items(), key=lambda item: ages[item[0]])[:FOLLOW_MAX])
        return follow, mtimes, [ident for ident in adopted if ident in follow], complete

    def _starts(self, path, project, ident, budget, adopt=False):
        """((path, device, inode, size read), file age, file time) when the rollout is a verified root whose file
        clock and last complete timestamped record are both inside the window, all read through one open, up to the
        size seen at that open, and the path still names that file afterwards; otherwise None. With `adopt`, for a
        chat a live host feed follows (ruled B2): the same open, root-header proof and identity check, with the file
        clock inside the keep-following window, and no record clock, the host's frame being the evidence of activity."""
        try:
            source, st = codex_transcript.open_regular(self._sessions, path)
        except (OSError, codex_transcript.Unavailable):
            return None
        with source:
            age = self._age(st.st_mtime)                  # the clock of the very file this open reads
            if age is None or not age < self.window and not (adopt and age <= self.window * RETAIN):
                return None
            raw = source.raw
            try:
                line = _first_line(raw, st.st_size, budget)
                codex_transcript.header(io.BytesIO(line or b''), ident, project)
            except (OSError, codex_transcript.Unavailable, RecursionError):
                return None
            if adopt:
                return ((path, st.st_dev, st.st_ino, st.st_size), age, st.st_mtime) if _same(path, st) else None
            stamp, _ = tail_value(raw, st.st_size, 'timestamp', budget)
        last = record_time(stamp)
        record = None if last is None else self._age(last)
        if record is None or not record < self.window or not _same(path, st):
            return None
        return (path, st.st_dev, st.st_ino, st.st_size), age, st.st_mtime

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
        """{'c:' + id: the chat's native facts} for enrolled chats. A chat read in full has its latest folder; a
        chat read and found without one, or not known (a tail that could not be read, a file replaced during the
        read, two files claiming it), is present without a folder, which refuses, as a stage row without one does
        today. A chat this refresh did not reach, or every chat when the inventory failed, keeps the folder of its
        last complete observation while its transcript is the same file; a chat never observed has none. A chat
        with no transcript is absent, as from the stage."""
        ids = list(dict.fromkeys(claude_ids))[:CLAUDE_MAX]
        agents = {'c:' + ident: {'runtime': 'Claude'} for ident in ids}
        seen = {ident: self._seen[ident] for ident in ids if ident in self._seen}
        try:
            paths = self._claude_paths() if ids else {}
        except OSError:
            paths = None                                  # not known: only carried answers for the same file
        reached, complete = set(), paths is not None
        for ident in ids if paths is not None else ():
            if ident not in paths:
                agents.pop('c:' + ident)                  # no transcript: absent, as from the stage
            if not paths.get(ident):
                seen.pop(ident, None)
        for ident in _rotated([i for i in ids if (paths or {}).get(i)], self._claude_after):
            if budget.out():
                complete = False
                break
            try:
                found = self._folder(paths[ident], budget)
            except _Stopped:
                complete = False
                break
            self._claude_after = ident
            reached.add(ident)
            if found is None:
                seen.pop(ident, None)                     # read and refused: nothing is carried past it
            else:
                seen[ident] = found
        if complete:
            self._claude_after = None
        for ident, (path, dev, ino, size, folder) in list(seen.items()):
            if ident in reached or ((paths is None or paths[ident] == path)
                                    and self._held(self._claude_root, path, dev, ino, size) is not None):
                agents['c:' + ident]['cwd'] = folder
            else:
                seen.pop(ident)                           # missing, moved, replaced or unreadable: dropped at once
        self._seen = seen
        return agents, complete

    def _folder(self, path, budget):
        """(path, device, inode, size read, folder) from the last complete record within the size seen at open, when the path
        still names that file afterwards; None when there is none or it is not known."""
        try:
            source, st = codex_transcript.open_regular(self._claude_root, path)
        except (OSError, codex_transcript.Unavailable):
            return None
        with source:
            folder, _ = tail_value(source.raw, st.st_size, 'cwd', budget, accept=claude_folder)
        if not folder or not _same(path, st):
            return None
        return path, st.st_dev, st.st_ino, st.st_size, folder[:FOLDER_CAP]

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
