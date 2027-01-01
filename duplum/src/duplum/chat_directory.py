"""Bounded, metadata-only discovery of existing native chats.

No import-time I/O, transcript output, transport calls, or server dependency.
Refreshes advance an incremental scan outside the messaging store's lock.
Transport readiness is supplied by the caller and never inferred from log age.
"""
import base64
import copy
import hashlib
import json
import math
import os
import re
import stat
import threading
import time
import uuid
from duplum import codex_transcript
from duplum.stage_reads import HostDecision, HostNotAnswering, InProcessStage
from duplum import antigravity
from duplum import continued_chats
from duplum import continuation_storage
from duplum import private_storage

MAX_LINE = 262144
_SKIP_STRING = re.compile(rb'["\\\n]')
MAX_TITLE = 240
# The readiness rows a read names: each chat's own, and its provider's transport row as the fallback.
AGENT_PREFIX = {'codex': 'x:', 'claude': 'c:', 'antigravity': 'a:'}
TRANSPORT_KEYS = {provider: '__%s_transport__' % provider for provider in AGENT_PREFIX}
MAX_TIMESTAMP = 253402300799
# A recently modified incomplete EOF may still belong to an active writer.
PARTIAL_TAIL_SECONDS = 30
_TAIL_PENDING = 'Chat metadata has a recently written incomplete record; retry later.'
DISCOVERY_PENDING = 'Motet is still finding chats, so nothing was sent.'
NAME_DISCOVERY_INCOMPLETE = "Motet couldn't check every chat, so it can't confirm the name is unique."
_WALK_PENDING = 'Metadata discovery is still in progress; retry later without polling.'
_CLAUDE_WALK_PENDING = 'Claude metadata discovery is still in progress; retry later without polling.'
_INDEX_PENDING = 'Codex title metadata is still incomplete; retry later without polling.'
_INDEX_CONFIRMING = 'Chat titles changed during discovery; a confirmation pass is pending. Retry later without polling.'
_EMPTY_CHAT_CHANGED = 'An empty Claude transcript changed during discovery; retry later.'
_DISCOVERY_PROGRESS = frozenset((_WALK_PENDING, _CLAUDE_WALK_PENDING, _INDEX_PENDING,
                                _INDEX_CONFIRMING, _EMPTY_CHAT_CHANGED, _TAIL_PENDING))
PUBLIC = ('agent_id', 'native_id', 'provider', 'name', 'project_id', 'project_label',
          'last_seen', 'capability', 'reason', 'identity_revision', 'supported_transport', 'readiness_cause')


def validate_policy(policy):
    """Return the normalized, JSON-safe one-service discovery policy."""
    if not isinstance(policy, dict):
        raise ValueError('Invalid directory eligibility policy')
    result = ChatDirectory._policy(policy)
    return {k: list(v) if isinstance(v, tuple) else v for k, v in result.items()}


class DirectoryError(Exception):
    def __init__(self, status, message):
        self.status = status
        super().__init__(message)


class ContinuationCheckDeferred(DirectoryError):
    """The current pass could not decide the pin and may be retried."""


def name_discovery_refusal(status):
    reasons = status.get('reasons', ())
    if reasons and all(reason in _DISCOVERY_PROGRESS for reason in reasons):
        return DISCOVERY_PENDING
    return NAME_DISCOVERY_INCOMPLETE


def _uuid(value):
    try:
        return isinstance(value, str) and str(uuid.UUID(value)) == value
    except (ValueError, AttributeError):
        return False


def _text(value, limit):
    return isinstance(value, str) and bool(value.strip()) and len(value) <= limit and not any(ord(c) < 32 or ord(c) == 127 for c in value)


def _checkpoint_copy(broad):
    """An independent copy of discovery's reader state for the selected cache.

    dict.copy() takes one consistent view even while publication adds its
    caches without the file lock; those caches are left for the selected path
    to rebuild. The copy has not itself seen the file change underneath it.
    """
    snapshot = broad.copy()
    snapshot.pop('project_cache', None)
    snapshot.pop('base_cache', None)
    copied = copy.deepcopy(snapshot)
    copied['reset'] = False
    return copied


def _timestamp(value):
    return type(value) in (int, float) and math.isfinite(value) and 0 < value <= MAX_TIMESTAMP


def _hash(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def _open(root, path):
    """Open a regular file with one name beneath a canonical root without following a link anywhere in its path."""
    if os.path.commonpath((root, path)) != root or os.path.abspath(path) != path:
        raise OSError('Nonlocal metadata path')
    fd = private_storage.open_no_links(path, single_link=True)
    try:
        return fd, os.fstat(fd)
    except BaseException:
        os.close(fd)
        raise


def _link(item):
    """A listed entry that is a link, junction or other reparse point. Listing only proposes names: each file is
    still opened through the no-link walk, so this skips them early rather than relying on it for safety."""
    if item.is_symlink():
        return True
    # Windows reads the attributes with the listing itself (no extra call); a junction is not a symlink there.
    return private_storage.WIN and bool(getattr(item.stat(follow_symlinks=False), 'st_file_attributes', 0)
                                        & private_storage.REPARSE_POINT)


class _MetadataRecord:
    """Stream a JSONL object's top-level scalar metadata, skipping content values.

    Native messages can contain megabytes of text in one record. Keeping only
    selected scalars avoids retaining or decoding that text, while still finding
    metadata after it. A malformed/oversized metadata value fails closed.
    """
    fields = frozenset(('type', 'cwd', 'sessionId', 'customTitle', 'isSidechain', 'isSubagent'))

    def __init__(self):
        self.depth, self.phase = 0, 'start'
        self.string = self.escape = self.error = False
        self.kind, self.key, self.buffer = None, None, bytearray()
        self.values = {}
        self.active = False

    def _capture(self, byte):
        if self.kind is not None:
            if len(self.buffer) < 16384:
                self.buffer.append(byte)
            else:
                self.error = True

    def _value(self):
        if self.kind == 'value':
            try:
                self.values[self.key] = json.loads(self.buffer)
            except (ValueError, TypeError, UnicodeError):
                self.error = True
        self.kind, self.buffer = None, bytearray()

    def feed(self, raw, consume):
        position = 0
        while position < len(raw):
            if self.string and self.kind is None and not self.escape:
                # Unretained string text cannot change the parser until a quote,
                # escape or record boundary. Find those bytes without a Python
                # iteration for every byte of transcript content.
                match = _SKIP_STRING.search(raw, position)
                if match is None:
                    break
                position = match.start()
            byte = raw[position]
            position += 1
            if byte == 10:
                if self.active:
                    consume(self.values if self.phase == 'closed' and not self.error and not self.string else None)
                self.__init__()
                continue
            if not self.active and byte in (9, 13, 32):
                continue
            self.active = True
            if self.string:
                self._capture(byte)
                if self.escape:
                    self.escape = False
                elif byte == 92:
                    self.escape = True
                elif byte == 34:
                    self.string = False
                    if self.depth == 1 and self.kind == 'key':
                        try:
                            self.key = json.loads(self.buffer)
                        except (ValueError, TypeError, UnicodeError):
                            self.error, self.key = True, None
                        self.kind, self.buffer, self.phase = None, bytearray(), 'colon'
                    elif self.depth == 1 and self.phase == 'value':
                        self._value()
                        self.phase = 'after'
                continue
            if byte in (9, 13, 32):
                if self.depth == 1 and self.phase == 'scalar':
                    self._capture(byte)
                continue
            if self.phase == 'start':
                if byte == 123:
                    self.depth, self.phase = 1, 'key'
                else:
                    self.error = True
                continue
            if self.phase == 'closed':
                self.error = True
                continue
            if self.depth > 1:
                if byte == 34:
                    self.string, self.kind = True, None
                elif byte in (123, 91):
                    self.depth += 1
                elif byte in (125, 93):
                    self.depth -= 1
                continue
            if byte == 34:
                self.string, self.escape = True, False
                if self.phase == 'key':
                    self.kind = 'key'
                elif self.phase == 'value':
                    self.kind = 'value' if self.key in self.fields else None
                else:
                    self.error = True
                    self.kind = None
                self.buffer = bytearray()
                self._capture(byte)
            elif byte == 58 and self.phase == 'colon':
                self.phase = 'value'
            elif byte in (123, 91) and self.phase == 'value':
                if self.key in self.fields:
                    self.error = True
                self.depth += 1
                self.phase = 'after'
            elif byte in (44, 125):
                if self.phase == 'scalar':
                    self._value()
                    self.phase = 'after'
                if byte == 44 and self.phase == 'after':
                    self.phase = 'key'
                elif byte == 125 and self.phase in ('key', 'after'):
                    self.phase, self.depth = 'closed', 0
                else:
                    self.error = True
            elif self.phase == 'value':
                self.phase = 'scalar'
                self.kind = 'value' if self.key in self.fields else None
                self.buffer = bytearray()
                self._capture(byte)
            elif self.phase == 'scalar':
                self._capture(byte)
            else:
                self.error = True


class ChatDirectory:
    def __init__(self, codex_root, claude_root, *, policy=None, live_snapshot=None, stage=None,
                 codex_sessions=None, codex_index=None, antigravity_home=None, now=time.time,
                 cache_seconds=5, max_files=256, max_bytes=2097152,
                 max_scan_seconds=0.05, max_entries=100000):
        self.codex_root = os.path.realpath(os.fspath(codex_root))
        self.codex_sessions = os.path.realpath(codex_sessions or os.path.join(self.codex_root, 'sessions'))
        self.codex_index = os.path.abspath(codex_index or os.path.join(self.codex_root, 'session_index.jsonl'))
        self.claude_root = os.path.realpath(os.fspath(claude_root))
        self.antigravity_home = os.path.realpath(os.fspath(antigravity_home)) if antigravity_home is not None else None
        self.policy = self._policy(policy or {})
        self.live_snapshot = live_snapshot or (lambda: {})
        # Today's readiness provider in the stage shape; only a real stage client (not handed in daily use) can
        # answer "not answering".
        self.stage = stage or InProcessStage(None, lambda: self.live_snapshot())
        self.now, self.cache_seconds = now, cache_seconds
        if (type(max_files) is not int or max_files < 1 or type(max_bytes) is not int or max_bytes < 1
                or max_scan_seconds <= 0 or type(max_entries) is not int or max_entries < 1):
            raise ValueError('Directory scan bounds must be positive')
        self.max_files, self.max_bytes = max_files, max_bytes
        self.max_scan_seconds, self.max_entries = max_scan_seconds, max_entries
        self.lock, self.refresh_lock = threading.RLock(), threading.Lock()
        self.index_lock = threading.Lock()
        self.file_locks = tuple(threading.RLock() for _ in range(64))
        self._index_generation = self._completed_index_generation = 0
        self._pass_dirty = False
        self._files, self._titles, self._entries = {}, {}, {}
        # A continued Claude chat is one chat: its earlier transcripts are history, never a second chat to choose.
        self.continuations = continued_chats.Continuations(lambda path: _open(self.claude_root, path))
        self._continued = {}
        self._index = None
        self._walk = None
        self._claude_walk = None
        self._claude_paths, self._claude_next, self._claude_selected = {}, {}, {}
        self._claude_canonical = {}
        self._claude_pinned_passes = {}
        self._claude_pinned_lock = threading.Lock()
        self._claude_errors = set()
        self._claude_covered = False
        self._walk_errors = set()
        self._claude_name_errors = set()
        self._claude_pass_dirty = False
        self._claude_complete = False
        self._claude_reasons = []
        self._seen = set()
        self._pending = None
        self._complete = False
        self.work_pending = True
        self._refreshed = self.now()
        self._last_attempt = None
        self._reasons = [_WALK_PENDING]
        self._published_status = {'complete': False, 'reasons': list(self._reasons), 'refreshed_at': self._refreshed}
        self._published_claude_status = dict(self._published_status)

    @staticmethod
    def _policy(policy):
        providers = policy.get('providers', ['codex', 'claude'])
        days = policy.get('history_days', 14)
        if (not isinstance(providers, (list, tuple)) or not providers
                or any(p not in ('codex', 'claude', 'antigravity') for p in providers) or len(set(providers)) != len(providers)
                or not (days == 'all' or type(days) is int and 1 <= days <= 36500)):
            raise ValueError('Invalid directory eligibility policy')
        result = {'providers': tuple(providers), 'history_days': days}
        for key in ('project_allow', 'project_deny'):
            values = policy.get(key, [])
            if not isinstance(values, (list, tuple)) or len(values) > 1000 or any(not _text(p, 4096) or not os.path.isabs(p) for p in values):
                raise ValueError('Invalid directory project policy')
            result[key] = tuple(os.path.realpath(p) for p in values)
        return result

    @staticmethod
    def _within(project, root):
        try:
            return os.path.commonpath((project, root)) == root
        except ValueError:
            return False

    def _eligible(self, project, last_seen):
        p = self.policy
        return (not p['project_allow'] or any(self._within(project, root) for root in p['project_allow'])) and not any(
            self._within(project, root) for root in p['project_deny']) and (
            p['history_days'] == 'all' or _timestamp(last_seen) and last_seen >= self.now() - p['history_days'] * 86400)

    def _paths(self):
        return self._provider_paths()

    def _provider_paths(self, providers=None, errors=None, include_old=False):
        broad = errors is None
        errors = self._walk_errors if broad else errors
        if (self.antigravity_home is not None and 'antigravity' in self.policy['providers']
                and (providers is None or 'antigravity' in providers)):
            for root in antigravity.roots(self.antigravity_home):
                folder = os.path.join(root, 'brain')
                try:
                    with os.scandir(folder) as items:
                        for item in items:
                            candidate = None
                            if _uuid(item.name) and item.is_dir(follow_symlinks=False) and not _link(item):
                                path = os.path.join(item.path, *antigravity.TRANSCRIPT)
                                if antigravity.identity(path, self.antigravity_home):
                                    candidate = 'antigravity', path, item.name
                            yield candidate
                except OSError:
                    if os.path.lexists(folder):
                        errors.add('Some Antigravity metadata directories could not be read.')
        for provider, root in (('codex', self.codex_sessions), ('claude', self.claude_root)):
            if provider not in self.policy['providers'] or providers is not None and provider not in providers:
                continue
            stack = [(root, 0)]
            while stack:
                folder, depth = stack.pop()
                try:
                    with os.scandir(folder) as items:
                        for item in items:
                            candidate = None
                            if not item.name.startswith('.') and not _link(item):
                                if item.is_dir(follow_symlinks=False):
                                    if item.name not in ('subagents', 'archived_sessions', 'archived', 'exec', 'review') and depth < (3 if provider == 'codex' else 1):
                                        stack.append((item.path, depth + 1))
                                elif item.is_file(follow_symlinks=False) and item.name.endswith('.jsonl'):
                                    ident = item.name[:-6] if provider == 'claude' else codex_transcript.filename_id(item.name)
                                    recent = (self.policy['history_days'] == 'all' or item.stat(follow_symlinks=False).st_mtime >=
                                              self.now() - self.policy['history_days'] * 86400)
                                    if (recent or include_old) and _uuid(ident) and (provider != 'claude' or depth == 1):
                                        candidate = provider, item.path, ident
                            # Traversal steps have their own bound, not a double file charge.
                            yield candidate
                except OSError:
                    if os.path.lexists(folder):
                        reason = 'Some metadata directories could not be read.'
                        errors.add(reason)
                        if broad and provider == 'claude':
                            self._claude_name_errors.add(reason)

    def _advance_claude_coverage(self):
        """Bounded filename coverage, independent of transcript/title parsing."""
        if self._claude_walk is None:
            self._claude_errors, self._claude_next = set(), {}
            self._claude_steps = 0
            self._claude_walk = self._provider_paths(('claude',), self._claude_errors, include_old=True)
        deadline = time.monotonic() + self.max_scan_seconds / 2
        for _ in range(self.max_files * 4):
            if time.monotonic() >= deadline:
                break
            try:
                candidate = next(self._claude_walk)
            except StopIteration:
                with self.lock:
                    self._claude_paths = self._claude_next
                    self._claude_covered = not self._claude_errors
                    self._claude_walk = None
                break
            self._claude_steps += 1
            if self._claude_steps > self.max_entries * 4:
                self._claude_errors.add('Claude traversal exceeds safe bounds.')
                self._claude_covered = False
                self._claude_walk.close()
                self._claude_walk = None
                break
            if candidate is not None:
                _, path, ident = candidate
                with self.lock:
                    self._claude_next.setdefault(ident, set()).add(path)

    def _claude_candidates(self, ident):
        with self.lock:
            if not self._claude_covered or self._claude_errors:
                return set()
            return set(self._claude_paths.get(ident, ())) | set(self._claude_next.get(ident, ()))

    def _observe_claude_project(self, path, canonical):
        # Only an actual realpath read advances this observation, never a reused project_cache.
        observed = time.monotonic()
        with self.lock:
            previous = self._claude_canonical.get(path)
            if (previous is None and len(self._claude_canonical) < self.max_entries
                    or previous is not None and observed >= previous[1]):
                self._claude_canonical[path] = canonical, observed
        return observed

    def claude_metadata(self, agent_id, project):
        """Fresh exact parent identity proof; never calls live transport or enumerates."""
        if not isinstance(agent_id, str) or not agent_id.startswith('c:') or not _uuid(agent_id[2:]):
            raise DirectoryError(409, 'Claude metadata identity is not verified.')
        ident = agent_id[2:]
        with self.lock:
            if self._claude_errors:
                raise DirectoryError(409, "Motet couldn't verify the selected chat's identity, so nothing was sent.")
            if not self._claude_covered:
                raise DirectoryError(409, DISCOVERY_PENDING)
            paths = self._claude_candidates(ident)
        if not paths:
            raise DirectoryError(409, "Motet couldn't find the selected chat, so nothing was sent.")
        if len(paths) > 1:
            raise DirectoryError(409, 'The selected chat identity is ambiguous, so nothing was sent.')
        path = next(iter(paths))
        with self._file_lock(path):
            # A broad parser checkpoint is progress, not permission to send.
            # Copy its partial record and any known contradictions unchanged;
            # the fresh selected read and completion checks still decide.
            broad = self._files.get(path)
            if (path not in self._claude_selected and len(self._claude_selected) < self.max_entries
                    and broad and broad.get('provider') == 'claude' and broad.get('ident') == ident):
                self._claude_selected[path] = _checkpoint_copy(broad)
            selected = self._claude_selected.get(path)
            # An early lookup can leave this cache far behind discovery. Catch up
            # only from the same file version, never after this cache itself saw
            # the file change underneath it, and only from a reader that has seen
            # at least as much of the file, at least as recently.
            if (selected is not None and not selected.get('reset')
                    and broad and broad.get('provider') == 'claude' and broad.get('ident') == ident
                    and broad.get('token') == selected.get('token')
                    and broad.get('offset', 0) > selected.get('offset', 0)
                    and broad.get('size', 0) >= selected.get('size', float('inf'))
                    and broad.get('checked_at', 0) >= selected.get('checked_at', float('inf'))):
                adopted = _checkpoint_copy(broad)
                # Keep problems this cache found in the same file version. A broad
                # reader that restarted after this cache began has read a newer
                # version, so older problems no longer describe the file.
                newer = broad.get('reset') and broad.get('lineage_at', 0) > selected.get('lineage_at', float('inf'))
                if not newer:
                    for flag in ('invalid', 'uncertain', 'skip'):
                        adopted[flag] = bool(broad.get(flag) or selected.get(flag))
                self._claude_selected[path] = adopted
            # Progress for this selected path cannot depend on broad provider traversal.
            deadline = time.monotonic() + self.max_scan_seconds
            _, done = self._read_chat_locked('claude', path, ident, self.max_bytes, self._claude_selected, True,
                                             selected_deadline=deadline)
            state = self._claude_selected.get(path)
            if (state and broad and broad.get('stamp') == state.get('stamp')
                    and any(broad.get(k) for k in ('invalid', 'uncertain', 'skip'))):
                raise DirectoryError(409, 'Claude parent metadata is unverified; this chat is unavailable.')
            if state and not any(state.get(k) for k in ('invalid', 'uncertain', 'skip')) and (
                    not done or not state.get('done') or self._fresh_partial_tail(state)):
                raise DirectoryError(409, DISCOVERY_PENDING)
            if (not done or not state or not state.get('done') or state.get('invalid') or state.get('uncertain')
                    or state.get('partial') or state.get('pending') or state.get('skip') or not state.get('native_id_verified')):
                raise DirectoryError(409, 'Claude parent metadata is incomplete or unverified.')
            raw = state['meta'].get('project')
            if not _text(raw, 4096) or not os.path.isabs(raw):
                raise DirectoryError(409, 'Claude project metadata is not verified.')
            canonical = os.path.realpath(raw)
            # Keep newly observed project identity even when the caller expected another one.
            canonical_at = self._observe_claude_project(path, canonical)
            if (project is not None and (canonical != project or os.path.realpath(project) != project)
                    or not self._eligible(canonical, state['last_seen'])):
                raise DirectoryError(409, 'Claude project is outside the selected identity or eligibility policy.')
            if self._claude_candidates(ident) != {path}:
                raise DirectoryError(409, 'Claude identity coverage changed.')
            return dict(agent=agent_id, project=canonical, name=state['meta'].get('name') or 'Claude',
                        identity=dict(path=path, device=state['token'][0], inode=state['token'][1]), metadata_project=raw, checked_at=state['checked_at'], canonical_at=canonical_at)

    def claude_proof_current(self, proof):
        """Pure cached check usable at final DB gates; no filesystem or transport."""
        if not isinstance(proof, dict) or self._claude_candidates(proof['agent'][2:]) != {proof['identity']['path']}:
            return False
        path = proof['identity']['path']
        selected = self._claude_selected.get(path)
        canonical = self._claude_canonical.get(path)
        if selected is None or canonical is None or canonical[0] != proof['project'] or canonical[1] < proof['canonical_at']:
            return False
        for state in (selected, self._files.get(path)):
            if state is None or state.get('checked_at', 0) < proof['checked_at']:
                continue  # An older broad snapshot is not a veto on a fresher selected read.
            if (state['token'] != (proof['identity']['device'], proof['identity']['inode'])
                    or not state.get('done') or not state.get('native_id_verified')
                    or any(state.get(k) for k in ('invalid', 'uncertain', 'partial', 'pending', 'skip'))
                    or state['meta'].get('project') != proof['metadata_project']):
                return False
        return True

    def _fresh_partial_tail(self, state):
        # Never turn malformed/over-limit data into a temporary refusal. File
        # age, not refresh age, ensures repeated reads cannot renew this window.
        return bool(not state.get('uncertain') and not state.get('skip')
                    and (state.get('partial') or state.get('pending'))
                    and 0 <= self.now() - state.get('mtime', 0) / 1e9 <= PARTIAL_TAIL_SECONDS)

    def _file_lock(self, path):
        return self.file_locks[hash(path) % len(self.file_locks)]

    def _state(self, root, path, states=None, *, claude=False):
        states = self._files if states is None else states
        fd, st = _open(root, path)
        state = states.get(path)
        if state is None and len(states) >= self.max_entries:
            os.close(fd)
            raise OSError('Metadata cache entry limit reached')
        token = (st.st_dev, st.st_ino)
        stamp = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
        # A Claude checkpoint can lag an unread suffix. Detect shrink/rewrite
        # against its observed size before either cache can reuse that prefix.
        if (not state or state['token'] != token or st.st_size < state['offset']
                or (st.st_size == state['offset'] and st.st_mtime_ns != state['mtime'])
                or (claude
                    and (st.st_size < state['size']
                         or st.st_size == state['size'] and st.st_mtime_ns != state['mtime']))):
            state = {'token': token, 'offset': 0, 'pending': b'', 'skip': False,
                     'uncertain': False, 'meta': {}, 'invalid': False, 'done': False,
                     'reset': state is not None, 'lineage_at': time.monotonic()}
            states[path] = state
        state['changed'] = state.get('stamp') != stamp
        state.update(size=st.st_size, mtime=st.st_mtime_ns, last_seen=st.st_mtime, stamp=stamp, checked_at=time.monotonic())
        return fd, st, state

    @staticmethod
    def _lines(state, raw, consume):
        for chunk in raw.splitlines(keepends=True):
            if state['skip']:
                if chunk.endswith(b'\n'):
                    state['skip'] = False
                continue
            state['pending'] += chunk
            if len(state['pending']) > MAX_LINE:
                state['uncertain'] = True
                state['pending'] = b''
                state['skip'] = not chunk.endswith(b'\n')
                continue
            if chunk.endswith(b'\n'):
                line, state['pending'] = state['pending'], b''
                consume(line)

    def _read_index(self, budget):
        with self.index_lock:
            return self._read_index_locked(budget)

    def _read_index_locked(self, budget):
        self._index_changed = False
        if 'codex' not in self.policy['providers']:
            return budget, True
        try:
            fd, st = _open(self.codex_root, self.codex_index)
        except FileNotFoundError:
            self._index_changed = self._index is not None
            self._index_generation += int(self._index_changed)
            self._titles = {}
            self._index = None
            return budget, True
        except OSError:
            self._scan_errors.add('Codex title index could not be read.')
            return budget, False
        try:
            token = (st.st_dev, st.st_ino)
            s = self._index
            self._index_changed = not s or s['token'] != token or s['observed_size'] != st.st_size or s['mtime'] != st.st_mtime_ns
            self._index_generation += int(self._index_changed)
            if (not s or s['token'] != token or st.st_size < s['observed_size']
                    or st.st_mtime_ns != s['mtime'] and st.st_size <= s['observed_size']):
                s = self._index = {'token': token, 'offset': 0, 'pending': b'', 'skip': False, 'uncertain': False}
                self._titles = {}
            s['mtime'] = st.st_mtime_ns
            s['observed_size'] = st.st_size
            os.lseek(fd, s['offset'], os.SEEK_SET)
            raw = os.read(fd, min(budget, max(0, st.st_size - s['offset'])))
            s['offset'] += len(raw)
            def consume(line):
                try:
                    d = json.loads(line)
                    if isinstance(d, dict) and _uuid(d.get('id')):
                        title = d.get('thread_name')
                        if _text(title, MAX_TITLE):
                            if d['id'] in self._titles or len(self._titles) < self.max_entries:
                                self._titles[d['id']] = title.strip()
                            else:
                                s['uncertain'] = True
                        else:
                            self._titles.pop(d['id'], None)
                except (ValueError, TypeError):
                    s['uncertain'] = True
            self._lines(s, raw, consume)
            done = s['offset'] >= st.st_size and not s['pending'] and not s['skip'] and not s['uncertain']
            return budget - len(raw), done
        finally:
            os.close(fd)

    def _read_chat(self, provider, path, ident, budget):
        with self._file_lock(path):
            return self._read_chat_locked(provider, path, ident, budget)

    def _read_chat_locked(self, provider, path, ident, budget, states=None, force_head=False,
                          selected_deadline=None):
        states = self._files if states is None else states
        if provider == 'antigravity':
            meta = antigravity.messaging_metadata(path, self.antigravity_home)
            if not meta:
                states.pop(path, None)
                return budget, True
            states[path] = dict(token=(meta['device'], meta['inode']), meta=meta, last_seen=meta['last_seen'],
                                invalid=False, uncertain=False, done=True, pending=b'', skip=False)
            return max(0, budget - 16384), True
        root = self.codex_sessions if provider == 'codex' else self.claude_root
        try:
            fd, st, s = self._state(root, path, states, claude=provider == 'claude')
        except OSError:
            states.pop(path, None)
            if os.path.lexists(path):
                reason = 'Some chat metadata files could not be read safely.'
                self._walk_errors.add(reason)
                if provider == 'claude' and states is self._files:
                    self._claude_name_errors.add(reason)
            return budget, True
        try:
            if provider == 'codex':
                # Native identity is exclusively the first record, never a later transcript assertion.
                if s['done'] and not s.get('partial') and not s['changed'] and not force_head:
                    return budget, True
                if s['done'] and not s.get('partial'):
                    s['head'] = b''
                s['uncertain'] = False
                head = s.get('head', b'')
                os.lseek(fd, len(head), os.SEEK_SET)
                with os.fdopen(os.dup(fd), 'rb') as source:
                    part = source.readline(min(MAX_LINE + 1 - len(head), budget))
                raw = head + part
                budget -= len(part)
                if not raw.endswith(b'\n') and len(raw) <= MAX_LINE:
                    at_eof = len(raw) >= st.st_size
                    s.update(head=raw, offset=len(raw), done=at_eof, partial=at_eof, invalid=False)
                    return budget, at_eof
                s['partial'] = False
                try:
                    d = json.loads(raw)
                    meta = d.get('payload') if isinstance(d, dict) else None
                    source = meta.get('source') if isinstance(meta, dict) else None
                    valid = (raw.endswith(b'\n') and len(raw) <= MAX_LINE and d.get('type') == 'session_meta'
                             and isinstance(meta, dict) and meta.get('id') == ident
                             and meta.get('thread_source') != 'guardian_review' and meta.get('originator') != 'codex_exec'
                             and not isinstance(source, dict) and source not in ('exec', 'review', 'subagent')
                             and not meta.get('parent_thread_id') and meta.get('agent_path', '') in ('', '/root')
                             and not meta.get('is_subagent') and not meta.get('is_archived'))
                    s['invalid'] = not valid
                    if not raw.endswith(b'\n') or len(raw) > MAX_LINE:
                        s['uncertain'] = True
                    s['meta'] = {'project': meta.get('cwd')} if valid else {}
                except (ValueError, TypeError, AttributeError):
                    s['invalid'] = True
                    s['uncertain'] = True
                s['offset'], s['done'] = st.st_size, True
                s.pop('head', None)
                return budget, True
            os.lseek(fd, s['offset'], os.SEEK_SET)
            def consume(d):
                if d is None:
                    s['uncertain'] = True
                    return
                if d.get('isSidechain') or d.get('isSubagent'):
                    s['invalid'] = True
                if d.get('sessionId') is not None and d['sessionId'] != ident:
                    s['invalid'] = True
                elif d.get('sessionId') == ident:
                    s['native_id_verified'] = True
                if d.get('type') == 'custom-title':
                    title = d.get('customTitle')
                    s['meta']['name'] = title.strip() if _text(title, MAX_TITLE) else None
                if isinstance(d.get('cwd'), str) and 'project' not in s['meta']:
                    s['meta']['project'] = d['cwd']
            parser = s.setdefault('parser', _MetadataRecord())
            while True:
                raw = os.read(fd, min(budget, 524288, max(0, st.st_size - s['offset'])))
                s['offset'] += len(raw)
                budget -= len(raw)
                parser.feed(raw, consume)
                s['done'] = s['offset'] >= st.st_size
                s['partial'] = s['done'] and parser.active
                # Broad discovery keeps its one-chunk scheduling. Only the
                # selected call may spend the remaining budget on this snapshot.
                # Read once even if its deadline expired while opening the file.
                if (selected_deadline is None or not raw or s['done'] or budget <= 0
                        or time.monotonic() >= selected_deadline):
                    return budget, s['done']
        finally:
            os.close(fd)

    def _live(self, ids=None, site='directory refresh'):
        """The readiness rows this read names (by default, the refresh's: every known chat and the transport
        rows). Today's provider failing gives {} as ever; "not answering", which only the real stage client gives,
        passes up instead."""
        try:
            ids = list(dict.fromkeys(self._readiness_ids() if ids is None else ids))   # the transport rows first
            decision, limit = HostDecision(site=site), getattr(self.stage, 'limit', None)
            # More IDs than one call carries: calls of at most ``limit`` under one decision, whose one answer
            # (same source and boot, else HostSwitched) is joined (ruling cut-c-3, point 1).
            chunks = [ids[at:at + limit] for at in range(0, len(ids), limit)] if limit and len(ids) > limit else [ids]
            live, native = {}, False
            for chunk in chunks:
                answer = self.stage.stage_readiness(decision, chunk)
                native = native or answer['source'] == 'native'
                live.update(answer['rows'] if isinstance(answer['rows'], dict) else {})
            if native:
                live = self.live_snapshot()             # a clean "Motet is closed": the bridge's own facts
            return live if isinstance(live, dict) else {}
        except HostNotAnswering:
            raise
        except Exception:
            return {}

    def _readiness_ids(self):
        ids = list(TRANSPORT_KEYS.values())
        for s in self._files.values():
            provider = s.get('provider')
            native = (s.get('meta') or {}).get('native_id') if provider == 'antigravity' else s.get('ident')
            if provider in AGENT_PREFIX and isinstance(native, str):
                ids.append(AGENT_PREFIX[provider] + native)
        return ids

    def _entry(self, provider, path, ident, s, live, fresh_project=False):
        if provider == 'antigravity':
            return self._antigravity_entry(s['meta'], live)
        meta = s['meta']
        title = self._titles.get(ident) if provider == 'codex' else meta.get('name')
        project = meta.get('project')
        if (s['invalid'] or not _text(title, MAX_TITLE) or not _text(project, 4096) or not os.path.isabs(project)):
            return None
        project_cache = s.get('project_cache')
        if fresh_project or not project_cache or project_cache[0] != project:
            project_cache = s['project_cache'] = (project, os.path.realpath(project))
            if provider == 'claude':
                self._observe_claude_project(path, project_cache[1])
        project = project_cache[1]
        if not self._eligible(project, s['last_seen']):
            return None
        aid = ('x:' if provider == 'codex' else 'c:') + ident
        fallback = '__codex_transport__' if provider == 'codex' else '__claude_transport__'
        facts = live.get(aid, live.get(fallback, {}))
        facts = facts if isinstance(facts, dict) else {}
        readiness_cause = facts.get('readiness_cause', 'unverified')
        capability = facts.get('capability')
        if capability not in ('reachable', 'unverified', 'unavailable'):
            capability = 'unverified' if provider == 'codex' else 'unavailable'
        reason = facts.get('reason')
        if not _text(reason, 300) and not (capability == 'reachable' and reason == ''):
            reason = ('Native transport has not been verified for this chat.' if provider == 'codex'
                      else 'No compatible live Claude channel is connected.')
        if s['uncertain']:
            readiness_cause = 'identity_unverified'
            capability, reason = 'unavailable', 'Chat contains unverifiable metadata; identity and exact name cannot be confirmed.'
        elif not s['done'] or s['pending'] or s['skip'] or s.get('partial'):
            readiness_cause = 'identity_unverified'
            capability, reason = 'unavailable', 'Chat metadata scan is incomplete; identity is not verified.'
        if provider == 'codex' and self._index and self._index['uncertain']:
            capability, reason = 'unavailable', 'Codex title metadata is unverifiable; exact name and revision cannot be confirmed.'
        mod_transport = provider == 'claude' and facts.get('supported_transport') == 'claude_mod'
        if mod_transport and (not s.get('native_id_verified') or self._claude_candidates(ident) != {path}):
            readiness_cause = 'identity_unverified'
            capability, reason = 'unavailable', 'Claude parent metadata identity or uniqueness is not verified.'
        enrollment = facts.get('mod_enrollment') if mod_transport else None
        instance = facts.get('instance_id') if provider == 'claude' and not mod_transport else None
        if mod_transport and not _uuid(enrollment):
            readiness_cause = 'identity_unverified'
            capability, reason = 'unavailable', 'Claude official plugin enrollment is not verified.'
        if provider == 'claude' and not mod_transport and capability == 'reachable' and not _uuid(instance):
            readiness_cause = 'identity_unverified'
            capability, reason = 'unavailable', 'Claude channel instance identity is not verified.'
        if provider == 'claude' and (capability == 'reachable' or mod_transport) and facts.get('project') != project:
            readiness_cause = 'identity_unverified'
            capability, reason = 'unavailable', 'Claude channel project does not match the selected chat.'
        identity = {'path': path, 'device': s['token'][0], 'inode': s['token'][1]}
        if _uuid(instance):
            identity['instance_id'] = instance
        if _uuid(enrollment):
            identity['mod_enrollment'] = enrollment
        transport = 'codex_queue' if provider == 'codex' else 'claude_mod' if mod_transport else 'claude_channel'
        base_key = (provider, ident, project, title, s['token'], instance, enrollment, transport, path)
        base_cache = s.get('base_cache')
        if not base_cache or base_cache[0] != base_key:
            base = {'agent_id': aid, 'native_id': ident, 'provider': provider, 'name': title,
                         'project_id': _hash(['watch-project-v1', project]), 'project_label': os.path.basename(project) or project,
                         'project': project, 'identity': identity,
                         'supported_transport': transport,
                         'identity_revision': _hash([provider, ident, project, title, identity] + ([transport] if mod_transport else []))}
            base_cache = s['base_cache'] = (base_key, base)
        result = dict(base_cache[1], capability=capability, reason=reason)
        # Codex's outside-room fallback, untouched by any downgrade above: the bridge may queue a message for the owner
        # to open (codex_quiet), after its own fresh check of the chat's age. Not published (not in PUBLIC).
        if (provider == 'codex' and aid not in live and facts.get('outside_room') is True
                and capability == 'unverified' and reason == facts.get('reason')):
            result['outside_room'] = True
        if provider == 'claude':
            result['readiness_cause'] = readiness_cause
        if _timestamp(s['last_seen']):
            result['last_seen'] = s['last_seen']
        return result

    def _antigravity_entry(self, meta, live):
        project, last_seen = meta['project'], meta['last_seen']
        if not self._eligible(project, last_seen):
            return None
        aid = 'a:' + meta['native_id']
        identity = {key: meta[key] for key in ('path', 'device', 'inode', 'project_id')}
        facts = live.get(aid, live.get('__antigravity_transport__', {}))
        facts = facts if isinstance(facts, dict) else {}
        reason = meta['reason']
        ready = not reason and facts.get('capability') == 'reachable'
        reason = reason or ('' if ready else 'Messaging is off in Antigravity')
        return dict(agent_id=aid, native_id=meta['native_id'], provider='antigravity', name=meta['name'],
                    project=project, project_id=_hash(['watch-project-v1', project]),
                    project_label=os.path.basename(project) if project else 'Unknown project',
                    last_seen=last_seen, identity=identity, supported_transport='antigravity_messages',
                    identity_revision=_hash(['antigravity', meta['native_id'], project, identity]),
                    capability='reachable' if ready else 'unavailable', reason=reason)

    def _publish(self, live):
        entries, duplicates = {}, set()
        native_error = False
        try:
            native = (codex_transcript.index(self.codex_root, limit=self.max_entries)
                      if 'codex' in self.policy['providers'] else None)
        except codex_transcript.Unavailable:
            native, native_error = {}, True
        for number, (path, s) in enumerate(self._files.items()):
            if number and number % 128 == 0:
                # Let pinned validation complete its short filesystem syscalls
                # even while a large first publish fills its metadata caches.
                time.sleep(0.001)
            provider, ident = s.get('provider'), s.get('ident')
            if not provider:
                continue
            selection_problem = None
            if provider == 'codex' and native is not None and not native_error:
                try:
                    chosen = codex_transcript.selected(native.get(ident))
                    if chosen != path:
                        if chosen in self._files:
                            continue
                        selection_problem = 'This chat’s active native rollout is unavailable or has not been verified yet.'
                    elif native[ident]['cwd'] != s['meta'].get('project'):
                        selection_problem = 'This chat’s native rollout project does not match its selected identity.'
                except codex_transcript.Unavailable:
                    continue
            entry = self._entry(provider, path, ident, s, live)
            if entry:
                if selection_problem:
                    entry.update(capability='unavailable', reason=selection_problem)
                if entry['agent_id'] in entries:
                    duplicates.add(entry['agent_id'])
                else:
                    entries[entry['agent_id']] = entry
        for aid in duplicates:
            entries[aid]['capability'] = 'unavailable'
            entries[aid]['reason'] = 'Multiple local metadata files claim this native chat identity.'
            if entries[aid]['provider'] == 'claude':
                entries[aid]['readiness_cause'] = 'identity_unverified'

        def selectable(aid):
            # The newest file of a continued chat must be a verified, published entry with its title.
            entry = entries.get(aid)
            if not entry or entry['provider'] != 'claude' or not entry.get('name') or aid in duplicates:
                return False
            state = self._files.get(entry['identity']['path'])
            return bool(state and state.get('done') and state.get('native_id_verified') and not state.get('invalid')
                        and not state.get('uncertain') and not state.get('partial'))
        continued = continued_chats.resolve_chains(self.continuations.links(), selectable)
        for predecessor in continued:
            entries.pop(predecessor, None)
        try:
            if 'codex' in self.policy['providers']:
                native_error |= native != codex_transcript.index(self.codex_root, limit=self.max_entries)
        except codex_transcript.Unavailable:
            native_error = True
        if native_error:
            self._complete = False
            self.work_pending = True
            self._reasons = ['Codex native rollout metadata changed or cannot be verified; discovery is incomplete.']
            for entry in entries.values():
                if entry['provider'] == 'codex':
                    entry.update(capability='unavailable', reason=self._reasons[0])
        labels = {}
        for e in entries.values():
            labels.setdefault(e['project_label'], set()).add(e['project_id'])
        for e in entries.values():
            if len(labels[e['project_label']]) > 1:
                e['project_label'] += ' [' + e['project_id'][:8] + ']'
        with self.lock:
            self._entries = entries
            self._continued = continued
            self._published_status = {'complete': self._complete, 'reasons': list(self._reasons), 'refreshed_at': self._refreshed}
            self._published_claude_status = {
                'complete': self._claude_complete,
                'reasons': list(self._claude_reasons),
                'refreshed_at': self._refreshed,
            }

    @staticmethod
    def _fingerprint(state):
        if state is None:
            return None
        return (state['token'], tuple(sorted(state['meta'].items())), state['invalid'],
                state['uncertain'], state.get('partial', False))

    def refresh(self, force=False):
        """Advance at most one bounded batch. Repeated incomplete calls make progress."""
        with self.refresh_lock:
            self._advance_claude_coverage()
            now = self.now()
            if not force and not self.work_pending and self._last_attempt is not None and now - self._last_attempt < self.cache_seconds:
                return self.status()
            self._last_attempt = now
            self._scan_errors = set()
            deadline, budget = time.monotonic() + self.max_scan_seconds, self.max_bytes
            index_budget = max(1, budget // 2)
            index_left, index_done = self._read_index(index_budget)
            budget -= index_budget - index_left
            if self._walk is None:
                self._walk, self._seen = self._paths(), set()
                self._walk_errors = set()
                self._claude_name_errors = set()
                self._walk_count = 0
                self._pass_dirty = False
                self._claude_pass_dirty = False
                self._pass_index_generation = self._index_generation
            self._pass_dirty |= self._index_generation != self._completed_index_generation
            finished = False
            visited = set()
            while len(visited) < self.max_files or self._pending is not None and self._pending[1] in visited:
                if budget <= 0 or time.monotonic() >= deadline:
                    break
                if self._pending is None:
                    try:
                        candidate = next(self._walk)
                        self._walk_count += 1
                    except StopIteration:
                        finished = True
                        self._walk = None
                        break
                    if self._walk_count > self.max_entries * 4:
                        reason = 'Directory traversal limit reached; narrow the eligibility policy.'
                        self._scan_errors.add(reason)
                        self._claude_name_errors.add(reason)
                        self._walk.close()
                        self._walk = None
                        break
                    if candidate is None:
                        continue
                    self._pending = candidate
                provider, path, ident = self._pending
                self._seen.add(path)
                if len(self._seen) > self.max_entries:
                    reason = 'Directory entry limit reached; narrow the eligibility policy.'
                    self._scan_errors.add(reason)
                    self._claude_name_errors.add(reason)
                    self._walk.close()
                    self._walk = None
                    self._pending = None
                    break
                before = self._files.get(path)
                fingerprint = self._fingerprint(before)
                visited.add(path)
                budget, done = self._read_chat(provider, path, ident, budget)
                if provider == 'claude' and budget > 0:
                    # The new file's own head says which transcript it continues; read within the same budget.
                    budget = self.continuations.advance(path, ident, budget, lambda: time.monotonic() < deadline)
                after = self._files.get(path)
                dirty = fingerprint != self._fingerprint(after) or not done
                self._pass_dirty |= dirty
                if provider == 'claude':
                    self._claude_pass_dirty |= dirty
                if path in self._files:
                    self._files[path].update(provider=provider, ident=ident)
                if done:
                    self._pending = None
                # A pending file may consume the remaining batch budget. The
                # next iteration checks both the byte and monotonic deadlines.
            confirmation_pending = False
            if finished:
                # A native title may have arrived after its folder was visited,
                # including while the iterator was finishing this very batch.
                # Check the index stamp without spending another parse budget.
                _, final_index_done = self._read_index(0)
                index_done = index_done and final_index_done
                confirmation_pending = self._index_generation != self._pass_index_generation
                self._pass_dirty |= any(p not in self._seen for p in self._files)
                self._files = {p: s for p, s in self._files.items() if p in self._seen}
                self.continuations.retain(self._seen)
            metadata_complete = all(s['done'] and not s['uncertain'] and not s['pending'] and not s['skip'] and not s.get('partial')
                                    for s in self._files.values())
            reasons = sorted(self._scan_errors)
            reasons.extend(sorted(self._walk_errors))
            if not index_done:
                if self._index and self._index['uncertain']:
                    reasons.append('1 Codex title index contains unverifiable records; exact names and revisions cannot be confirmed.')
                elif self._index and (self._index['offset'] < self._index['observed_size']
                                      or self._fresh_partial_tail(self._index)):
                    reasons.append(_INDEX_PENDING)
                elif not self._scan_errors:
                    reasons.append('Codex title metadata could not be verified.')
            if not finished and (not self._complete or self._pass_dirty):
                reasons.append(_WALK_PENDING)
            unverifiable = sum(bool(s['uncertain']) for s in self._files.values())
            if unverifiable:
                # A later valid title cannot establish what an unreadable record
                # said about another title, native identity or initial project.
                reasons.append(str(unverifiable) + ' chat metadata file(s) contain unverifiable records or exceed safe parsing bounds; name uniqueness cannot be confirmed.')
            else:
                tails = [s for s in self._files.values()
                         if s['done'] and (s['pending'] or s['skip'] or s.get('partial'))]
                if any(not self._fresh_partial_tail(s) for s in tails):
                    reasons.append('Some chat metadata could not be verified.')
                elif tails:
                    reasons.append(_TAIL_PENDING)
            if confirmation_pending:
                reasons.append(_INDEX_CONFIRMING)
            self._update_claude_completeness(finished)
            safe = index_done and metadata_complete and not self._scan_errors and not self._walk_errors
            if 'claude' in self.policy['providers'] and not self._claude_complete:
                safe = False
                reasons.extend(reason for reason in self._claude_reasons if reason not in reasons)
            self._complete = safe and not confirmation_pending and (finished or self._complete and not self._pass_dirty)
            if self._complete:
                reasons = []
                if finished:
                    self._completed_index_generation = self._index_generation
            self.work_pending = (self._walk is not None or self._pending is not None or
                                 bool(self._index and self._index['offset'] < self._index['observed_size']) or confirmation_pending)
            self._reasons, self._refreshed = reasons, now
            try:
                live = self._live()
            except HostNotAnswering:
                self._last_attempt = None               # nothing published: the previous listing stays
                raise
            self._publish(live)
            return self.status()

    def _update_claude_completeness(self, finished):
        # Name matching needs every Claude candidate, including unavailable ones.
        # The Codex title index and Codex parser errors cannot affect that set.
        reasons = sorted(self._claude_name_errors)
        for path, state in self._files.items():
            if state.get('provider') != 'claude':
                continue
            if state['size'] == 0:
                try:
                    fd, current = _open(self.claude_root, path)
                    os.close(fd)
                    unchanged = current.st_size == 0 and (current.st_dev, current.st_ino) == state['token']
                except OSError:
                    reasons.append('Some Claude metadata files could not be read safely.')
                    break
                if not unchanged:
                    if _EMPTY_CHAT_CHANGED not in reasons:
                        reasons.append(_EMPTY_CHAT_CHANGED)
            if state['uncertain'] or state['done'] and (state['pending'] or state['skip'] or state.get('partial')):
                if self._fresh_partial_tail(state):
                    if _TAIL_PENDING not in reasons:
                        reasons.append(_TAIL_PENDING)
                else:
                    reasons.append('Some Claude metadata is unverifiable; name uniqueness cannot be confirmed.')
                    break
            if not state['invalid'] and state['done']:
                metadata = state['meta']
                project = metadata.get('project')
                # A named chat with no usable project cannot be placed in or out
                # of this search. A fully read, untitled history has no name match.
                if (_text(metadata.get('name'), MAX_TITLE)
                        and (not _text(project, 4096) or not os.path.isabs(project))):
                    reasons.append('Some Claude chats cannot yet be placed in a name search.')
                    break
        if not finished and (not self._claude_complete or self._claude_pass_dirty):
            reasons.append(_CLAUDE_WALK_PENDING)
        self._claude_complete = not reasons
        self._claude_reasons = reasons

    def status(self):
        with self.lock:
            return copy.deepcopy(self._published_status)

    def continued(self, agent_id):
        """The newest chat that this earlier transcript continued into, or None."""
        with self.lock:
            return self._continued.get(agent_id)

    def continuations_published(self):
        """One snapshot: {earlier transcript's agent id: newest agent id}, published with the entries."""
        with self.lock:
            return dict(self._continued)

    def list_agents(self, query=None, provider=None, project_id=None, cursor=None, limit=50):
        if (query is not None and (not isinstance(query, str) or len(query) > MAX_TITLE)
                or provider is not None and provider not in ('codex', 'claude', 'antigravity')
                or project_id is not None and (not isinstance(project_id, str) or len(project_id) != 64)
                or type(limit) is not int or not 1 <= limit <= 50):
            raise DirectoryError(400, 'Invalid directory filter or page size.')
        self.refresh()
        with self.lock:
            snapshot = list(self._entries.values())
            status = self._published_claude_status if provider == 'claude' else self._published_status
            directory_status = copy.deepcopy(status)
        entries = [e for e in snapshot if (not query or query.casefold() in e['name'].casefold())
                   and (not provider or e['provider'] == provider) and (not project_id or e['project_id'] == project_id)]
        entries.sort(key=lambda e: (e['name'].casefold(), e['provider'], e['project_id'], e['agent_id']))
        signature = _hash([query, provider, project_id, [(e['agent_id'], e['identity_revision']) for e in entries]])
        offset = 0
        if cursor is not None:
            try:
                if not isinstance(cursor, str) or len(cursor) > 256:
                    raise ValueError()
                d = json.loads(base64.urlsafe_b64decode(cursor.encode() + b'=' * (-len(cursor) % 4)))
                if not isinstance(d, list) or len(d) != 2 or d[0] != signature or type(d[1]) is not int or not 0 <= d[1] <= len(entries):
                    raise ValueError()
                offset = d[1]
            except (ValueError, TypeError, UnicodeError):
                raise DirectoryError(409, 'Directory page changed; restart discovery.') from None
        page, wire_size = [], 0
        for e in entries[offset:offset + limit]:
            public = {k: copy.deepcopy(e[k]) for k in PUBLIC if k in e}
            # Reserve room for status/cursor and the outer RPC wrapper. ASCII escaping
            # also bounds the server's default json.dumps wire representation.
            item_size = len(json.dumps(public).encode()) + 2
            if page and wire_size + item_size > 46000:
                break
            page.append(public)
            wire_size += item_size
        end = offset + len(page)
        next_cursor = base64.urlsafe_b64encode(json.dumps([signature, end], separators=(',', ':')).encode()).decode().rstrip('=') if end < len(entries) else None
        return {'agents': page, 'next_cursor': next_cursor, 'directory': directory_status}

    def _claude_folder_heads(self, path, ident):
        """Prove current sibling heads, borrowing immutable discovery work when its version is still current."""
        def refuse(reason, deferred=True):
            message = ("Motet is checking whether this chat has continued, so nothing was sent."
                       if deferred else "Motet couldn't read a nearby chat's history safely, so nothing was sent.")
            error = (ContinuationCheckDeferred if deferred else DirectoryError)(
                409, message + ' [continuation: ' + reason + ']')
            error.reason_code = reason
            raise error

        if not self._claude_pinned_lock.acquire(timeout=self.max_scan_seconds):
            refuse('lock_timeout')
        held, opened_heads = None, set()
        active = False

        def cold_open(filename):
            return _open(self.claude_root, filename)

        try:
            folder = os.path.dirname(path)
            deadline = time.monotonic() + self.max_scan_seconds

            def check_time():
                if time.monotonic() >= deadline:
                    refuse('deadline')

            try:
                if (os.path.commonpath((self.claude_root, folder)) != self.claude_root
                        or os.path.abspath(folder) != folder):
                    refuse('head_unknown', False)
                held = private_storage.open_folder(folder, listing=True)
            except FileNotFoundError:
                refuse('inventory_changed')
            except (OSError, ValueError):
                refuse('head_unknown', False)
            try:
                folder_info = held.stat()
            except OSError:
                refuse('head_unknown', False)
            folder_identity = folder_info.st_dev, folder_info.st_ino
            active = True
            filesystem_policy = {}
            parsed_names, validated_paths = {}, {}

            def open_sibling(filename):
                # Open children through the working folder hold, never walking
                # their ancestors. Cached parsers are bound only to this hold.
                # Only names already validated in this held inventory may be
                # opened. Reuse that decision instead of reparsing each ID.
                name = validated_paths.get(filename) if active else None
                if name is None:
                    raise OSError('Continuation check folder is unavailable')
                return held.open_stat(name, single_link=True)

            def new_heads():
                heads = continued_chats.Continuations(open_sibling)
                opened_heads.add(heads)
                return heads

            def siblings(fresh=False):
                found = {}
                try:
                    # Both names and file proofs are bound to the same held
                    # folder, even while another process renames its path.
                    with held.iter_names() as names:
                        for count, name in enumerate(names, 1):
                            check_time()
                            if count > self.max_entries:
                                raise DirectoryError(409, 'Selected chat folder exceeds the continuation verification work limit.')
                            if name not in parsed_names:
                                native = name[:-6] if name.endswith('.jsonl') else None
                                item = ((os.path.join(folder, name), native)
                                        if native is not None and _uuid(native) else None)
                                parsed_names[name] = item
                                if item is not None:
                                    validated_paths[item[0]] = name
                            item = parsed_names[name]
                            if item is None:
                                continue
                            filename, native = item
                            if filename == path:
                                continue
                            try:
                                if fresh:
                                    fd, st = open_sibling(filename)
                                    try:
                                        if st.st_dev not in filesystem_policy:
                                            filesystem_policy[st.st_dev] = continuation_storage.supports_stamp_reuse(fd)
                                    finally:
                                        os.close(fd)
                                else:
                                    # Only names here: the final descriptor pass
                                    # below obtains authoritative identity/stamp.
                                    found[filename] = (native, None)
                                    continue
                                stamp = (continued_chats.file_stamp(st)
                                         if stat.S_ISREG(st.st_mode) and st.st_nlink == 1 else None)
                                found[filename] = (native, stamp)
                            except OSError:
                                found[filename] = (native, None)
                except FileNotFoundError:
                    refuse('inventory_changed')
                except OSError:
                    refuse('head_unknown', False)
                return found

            with self.lock:
                if not self._claude_covered or self._claude_errors:
                    if self._claude_errors:
                        raise DirectoryError(409, "Motet couldn't verify the selected chat's identity, so nothing was sent.")
                    raise DirectoryError(409, DISCOVERY_PENDING)
            paths = siblings(fresh=True)
            if len(self._claude_pinned_passes) + sum(p not in self._claude_pinned_passes for p in paths) > self.max_entries:
                self._claude_pinned_passes.clear()
            budget, reads, pending, unknown = self.max_bytes, 0, None, False
            checks = []
            linked, dependent = False, False
            for sibling, (native, inventory_stamp) in sorted(paths.items()):
                check_time()
                cached = self._claude_pinned_passes.get(sibling)
                identity = inventory_stamp[:2] if inventory_stamp else None
                if cached is None or cached['identity'] != identity:
                    cached = dict(identity=identity,
                                  heads=new_heads(),
                                  parsed_stamp=None, borrowed_generation=None, rejected_generation=None,
                                  borrowed_proof=None, rejected_proof=None)
                    self._claude_pinned_passes[sibling] = cached
                heads = cached['heads']
                heads._open = open_sibling
                opened_heads.add(heads)
                stamp = inventory_stamp
                if stamp is None:
                    heads.mark_unknown(sibling)
                    unknown = True
                    continue
                reusable = filesystem_policy.get(stamp[0], False)
                snapshot = heads.snapshot(sibling)
                if (snapshot and snapshot.result == 'unknown'
                        and (snapshot.reason == 'unreadable' or cached['parsed_stamp'] != stamp)):
                    heads = cached['heads'] = new_heads()
                    snapshot = None
                if snapshot is None:
                    borrowed = self.continuations.snapshot(sibling)
                    if (borrowed is not None and borrowed.result in ('none', 'linked')
                            and borrowed.token == stamp[:2]
                            and borrowed.generation not in (cached['borrowed_generation'], cached['rejected_generation'])
                            and borrowed._replace(generation=0) != cached['rejected_proof']):
                        heads.seed(sibling, borrowed)
                        cached['borrowed_generation'] = borrowed.generation
                        cached['borrowed_proof'] = borrowed._replace(generation=0)
                proof = heads.proof(sibling)
                # Pending parsing cannot mix file versions, even when growth is
                # ordinary; stable work still advances across bounded calls.
                if proof is None and cached['parsed_stamp'] is not None and cached['parsed_stamp'] != stamp:
                    heads = cached['heads'] = new_heads()
                state = heads.state(sibling)
                advanced = False
                if (state is None or state[0] == 'pending' or proof and proof[3] and proof[1] != stamp[2]):
                    if reads < self.max_files and budget > 0:
                        budget = heads.advance(sibling, native, budget, lambda: time.monotonic() < deadline)
                        cached['parsed_stamp'] = stamp
                        reads += 1
                        advanced = True
                state, proof = heads.state(sibling), heads.proof(sibling)
                if state and state[0] == 'unknown':
                    cached['parsed_stamp'] = stamp
                    unknown = True
                    continue
                if proof is None:
                    pending = pending or 'head_pending'
                    continue
                if advanced:
                    try:
                        fd, st = open_sibling(sibling)
                        try:
                            stamp = continued_chats.file_stamp(st)
                        finally:
                            os.close(fd)
                    except OSError:
                        heads.mark_unknown(sibling)
                        unknown = True
                        continue
                if proof[0] != stamp[:2]:
                    valid = False
                elif (heads.verified_stamp(sibling, proof) == stamp
                      or reusable and heads.clean_stamp(sibling) == stamp):
                    valid = True
                else:
                    budget, valid = heads.verify(sibling, proof, budget,
                                                 lambda: time.monotonic() < deadline,
                                                 allow_partial=reusable)
                if valid is False:
                    if heads.state(sibling) and heads.state(sibling)[0] == 'unknown':
                        unknown = True
                        cached['parsed_stamp'] = stamp
                    else:
                        cached['rejected_generation'] = cached['borrowed_generation']
                        cached['rejected_proof'] = cached['borrowed_proof']
                        cached['heads'] = new_heads()
                        cached['parsed_stamp'] = stamp
                        pending = 'verify_changed'
                elif valid is None:
                    pending = pending or 'verify_pending'
                else:
                    verified = heads.verified_stamp(sibling, proof) if not (
                        reusable and heads.clean_stamp(sibling) == stamp) else stamp
                    # A successful verify may have opened a newer version. Its
                    # own full before/after stamp, not inventory metadata, binds it.
                    decision = heads.decision(sibling, proof)
                    if verified is None or decision is None:
                        pending = 'verify_changed'
                    else:
                        checks.append((sibling, verified, decision))
            current = siblings()
            if ({p: v[0] for p, v in current.items()} != {p: v[0] for p, v in paths.items()}):
                refuse('inventory_changed')
            proved = {sibling: (stamp, state) for sibling, stamp, state in checks}
            # Exactly one final relative descriptor per sibling, including those
            # pending or unknown. Names/stat caches cannot grant admission.
            for sibling in current:
                check_time()
                try:
                    fd, st = open_sibling(sibling)
                    try:
                        # The safe opener just read this descriptor's full
                        # stamp; another fstat here repeats that same check.
                        final_stamp = continued_chats.file_stamp(st)
                    finally:
                        os.close(fd)
                except FileNotFoundError:
                    pending = 'inventory_changed'
                    continue
                except OSError:
                    unknown = True
                    continue
                initial = paths[sibling][1]
                if initial is None or final_stamp[:2] != initial[:2]:
                    pending = 'inventory_changed'
                    continue
                if sibling not in proved:
                    continue
                stamp, state = proved[sibling]
                if final_stamp != stamp:
                    pending = 'verify_changed'
                elif state[0] == 'linked' and state[1] == ident:
                    linked = True
                elif ident in state[3]:
                    # A copied foreign history is relevant only to its named
                    # session, and only after its full current proof matched.
                    dependent = True
            # The held descriptor survives a POSIX rename. Recheck its original
            # no-link path once, not once per sibling, before trusting that work.
            try:
                with private_storage.open_folder(folder) as current_folder:
                    final_folder = current_folder.stat()
                    if (final_folder.st_dev, final_folder.st_ino) != folder_identity:
                        refuse('inventory_changed')
            except FileNotFoundError:
                refuse('inventory_changed')
            except OSError:
                refuse('head_unknown', False)
            if linked:
                error = DirectoryError(409, continued_chats.CONTINUED)
                error.reason_code = 'continued'
                raise error
            if unknown or dependent:
                refuse('head_unknown', False)
            if pending:
                refuse(pending)
        finally:
            active = False
            try:
                for heads in opened_heads:
                    heads._open = cold_open
                if held is not None:
                    held.close()
            finally:
                self._claude_pinned_lock.release()

    def _resolve_claude(self, agent_id, identity_revision, require_reachable):
        # Filename coverage and a selected read, independent of broad publication and the Codex title index.
        proof = self.claude_metadata(agent_id, None)
        path = proof['identity']['path']
        self._claude_folder_heads(path, agent_id[2:])
        with self.lock:
            if agent_id in self._continued:
                raise DirectoryError(409, continued_chats.CONTINUED)
        proof = self.claude_metadata(agent_id, proof['project'])
        with self._file_lock(path):
            state = self._claude_selected.get(path)
            live = self._live((agent_id, '__claude_transport__'), 'Claude resolution') if state else None
            fresh = self._entry('claude', path, agent_id[2:], state, live, fresh_project=True) if state else None
            if not fresh or fresh['identity_revision'] != identity_revision or not self.claude_proof_current(proof):
                raise DirectoryError(409, 'Selected chat identity changed; discover and select it again.')
            if require_reachable and fresh['capability'] != 'reachable':
                from duplum import readiness
                reason = (fresh['reason'].rstrip('.') + ', so nothing was sent.' if fresh['readiness_cause'] == 'identity_unverified'
                          else readiness.readiness_refusal(fresh['readiness_cause'], fresh['name']))
                raise DirectoryError(409, reason)
            with self.lock:
                old = self._entries.get(agent_id)
                if old and old['identity_revision'] == identity_revision:
                    fresh['project_label'] = old['project_label']
            return copy.deepcopy(fresh)

    def resolve(self, agent_id, identity_revision, require_reachable=True):
        """Freshly validate a pin; Claude also verifies only its own folder's continuation heads."""
        if (not isinstance(agent_id, str) or agent_id[:2] not in ('x:', 'c:', 'a:') or not _uuid(agent_id[2:])
                or not isinstance(identity_revision, str) or len(identity_revision) != 64):
            raise DirectoryError(400, 'Invalid selected chat identity.')
        if agent_id.startswith('c:'):
            return self._resolve_claude(agent_id, identity_revision, require_reachable)
        if agent_id.startswith('a:'):
            with self.lock:
                old = copy.deepcopy(self._entries.get(agent_id))
            if not old or old['identity_revision'] != identity_revision or self.antigravity_home is None:
                raise DirectoryError(409, 'Selected chat identity changed; discover and select it again.')
            meta = antigravity.messaging_metadata(old['identity']['path'], self.antigravity_home)
            live = self._live(('a:' + meta['native_id'], '__antigravity_transport__'), 'Antigravity resolution') if meta else None
            fresh = self._antigravity_entry(meta, live) if meta else None
            if not fresh or fresh['identity_revision'] != identity_revision:
                raise DirectoryError(409, 'Selected chat identity changed; discover and select it again.')
            if meta['reason'] or require_reachable and fresh['capability'] != 'reachable':
                raise DirectoryError(409, 'Selected chat is unavailable: ' + fresh['reason'])
            return copy.deepcopy(fresh)
        with self.lock:
            if agent_id in self._continued:
                raise DirectoryError(409, continued_chats.CONTINUED)
            old = copy.deepcopy(self._entries.get(agent_id))
        if not old or old['identity_revision'] != identity_revision:
            raise DirectoryError(409, 'Selected chat identity changed; discover and select it again.')
        _, index_done = self._read_index(self.max_bytes)
        path = old['identity']['path']
        if old['reason'].startswith('Multiple local metadata'):
            raise DirectoryError(409, old['reason'])
        if old['provider'] == 'codex':
            try:
                current_path, source, st, _ = codex_transcript.open_pinned(self.codex_sessions, path, old['native_id'], old['project'])
                source.close()
                if (current_path != path or (st.st_dev, st.st_ino) !=
                        (old['identity']['device'], old['identity']['inode'])):
                    raise codex_transcript.Unavailable('Selected native rollout changed.')
            except (OSError, codex_transcript.Unavailable):
                with self.lock:
                    self._last_attempt = None
                    self._complete = False
                    self.work_pending = True
                    self._published_status = {'complete': False, 'reasons': ['Selected native rollout changed; discover and select it again.'], 'refreshed_at': self._refreshed}
                raise DirectoryError(409, 'Selected native rollout identity changed; discover and select it again.') from None
        with self._file_lock(path):
            # Local validation cannot wait behind a whole-directory publish, nor
            # mutate the scanner's parser/offset snapshot midway through a record.
            local = {path: copy.deepcopy(self._files[path])} if path in self._files else {}
            _, done = self._read_chat_locked(old['provider'], path, old['native_id'], self.max_bytes, local, True)
            state = local.get(path)
            live = (self._live((AGENT_PREFIX[old['provider']] + old['native_id'], TRANSPORT_KEYS[old['provider']]),
                               'Codex resolution') if state else None)
            fresh = self._entry(old['provider'], path, old['native_id'], state, live, fresh_project=True) if state else None
            if not index_done or not done or not fresh or fresh['identity_revision'] != identity_revision:
                with self.lock:
                    self._complete = False
                    self._reasons = ['Selected chat metadata changed; refresh discovery before selecting it again.']
                    self._last_attempt = None
                    self._published_status = {'complete': False, 'reasons': list(self._reasons), 'refreshed_at': self._refreshed}
                if path in self._files:
                    self._files[path].pop('project_cache', None)
                raise DirectoryError(409, 'Selected chat identity changed or is not verified; discover and select it again.')
            if old['reason'].startswith('Multiple local metadata'):
                raise DirectoryError(409, old['reason'])
            if old['provider'] == 'codex':
                try:
                    _, source, st, _ = codex_transcript.open_pinned(self.codex_sessions, path, old['native_id'], old['project'])
                    source.close()
                    if (st.st_dev, st.st_ino) != (fresh['identity']['device'], fresh['identity']['inode']):
                        raise codex_transcript.Unavailable('Codex transcript was replaced.')
                except (OSError, codex_transcript.Unavailable):
                    raise DirectoryError(409, 'Selected native rollout identity changed during validation.') from None
            if fresh['project_id'] == old['project_id']:
                fresh['project_label'] = old['project_label']
            if require_reachable and fresh['capability'] != 'reachable':
                raise DirectoryError(409, 'Selected chat is ' + fresh['capability'] + ': ' + fresh['reason'])
            return copy.deepcopy(fresh)

    def revalidate(self, target):
        return self.resolve(target['agent_id'], target['identity_revision'])


def refresh_delay(elapsed, work_pending):
    """Bound background scan duty near half a core; uncertain idle scans back off."""
    return max(0.01, elapsed) if work_pending else 1.0
