"""A long Claude chat that continues into a new transcript file is one chat.

When the Claude app continues a chat into a new file, the new file's own head says which file it continues: first a
fresh compaction boundary (a ``system`` record, subtype ``compact_boundary``, with no parent), then the app's summary
(a ``user`` record with ``isCompactSummary``) whose app-added reference "read the full transcript at: <path>" names
the predecessor's transcript in the same folder. Only the new file's head is read: complete records only, bounded,
once per file, and the read stops at the first record that rules a continuation out. Nothing of the predecessor is
read; only its existence is checked, on every publish, so restoring an old file links it without the new one
changing.
"""
import json
import hashlib
import os
import re
import stat
import threading
from typing import NamedTuple

HEAD_RECORDS = 256
HEAD_BYTES = 4 * 1024 * 1024
READ_STEP = 65536                      # small steps: an ordinary chat is ruled out within its first records
AFTER_BOUNDARY = 16                    # attachment records the app writes between the boundary and its summary
REFERENCE = 'read the full transcript at: '
CONTINUED = 'This chat has continued in a newer transcript. Nothing was sent.'
CONVERSATION = ('user', 'assistant', 'system', 'attachment')   # conversation records, with or without a uuid
_HEAD_METADATA = ('custom-title', 'ai-title', 'session-owner', 'queue-operation', 'progress',
                  'agent-name', 'file-history-snapshot')
_UUID = re.compile(r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$')
# Through the predecessor's file name (its session ID), so a folder name with spaces is read whole.
_PATH = re.compile(r'([^\n]*?[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\.jsonl)(?=\s|$)')


def _same_folder(path, folder):
    a, b = os.path.normpath(os.path.dirname(path)), os.path.normpath(folder)
    if a == b:
        return True
    try:
        return os.path.realpath(a) == os.path.realpath(b)
    except (OSError, ValueError):
        return False


def summary_reference(record, folder, ident):
    """The predecessor's session ID named by the app-added reference in a summary record, or None."""
    message = record.get('message')
    content = message.get('content') if isinstance(message, dict) else None
    if isinstance(content, str):
        texts = [content]
    elif isinstance(content, list):
        texts = [part.get('text') for part in content
                 if isinstance(part, dict) and part.get('type') == 'text' and isinstance(part.get('text'), str)]
    else:
        return None
    text = '\n'.join(texts)
    if text.count(REFERENCE) != 1:
        return None
    found = _PATH.match(text[text.index(REFERENCE) + len(REFERENCE):])
    if not found:
        return None
    path = found.group(1)
    stem = os.path.basename(path)[:-len('.jsonl')]
    if not os.path.isabs(path) or not _UUID.match(stem) or stem == ident or not _same_folder(path, folder):
        return None
    return stem


def file_stamp(st):
    """One descriptor version; inode identity alone is never a content version."""
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


class HeadSnapshot(NamedTuple):
    generation: int
    token: tuple
    offset: int
    digest: bytes
    eof: bool
    result: str
    predecessor: str
    boundary: str
    clean_stamp: tuple
    reason: str
    dependencies: tuple = ()


class _Head:
    __slots__ = ('token', 'offset', 'carry', 'records', 'phase', 'after', 'boundary', 'result',
                 'predecessor', 'digest', 'eof', 'first_stamp', 'dirty', 'generation', 'reason', 'dependencies')

    def __init__(self, token):
        self.token, self.offset, self.carry, self.records = token, 0, b'', 0
        self.phase, self.after, self.boundary = 'start', 0, None
        self.result, self.predecessor = 'pending', None
        self.digest, self.eof = hashlib.sha256(), False
        self.first_stamp, self.dirty, self.generation, self.reason = None, False, 0, None
        self.dependencies = ()

    def clone(self):
        other = object.__new__(_Head)
        for name in self.__slots__:
            value = getattr(self, name)
            setattr(other, name, value.copy() if name == 'digest' and not isinstance(value, bytes) else value)
        return other

    def digest_bytes(self):
        return self.digest if isinstance(self.digest, bytes) else self.digest.digest()

    def unknown(self, reason):
        self.result, self.reason, self.carry = 'unknown', reason, b''


def _classify(head, record, ident, folder):
    """Advance the head by one complete record; sets head.result once it is decided."""
    if not isinstance(record, dict):
        head.unknown('malformed')
        return
    kind = record.get('type')
    # These bookkeeping records stay nondecisive between a boundary and its
    # summary too. Their session IDs are not conversation identity evidence.
    if kind not in CONVERSATION and ('uuid' not in record or kind in _HEAD_METADATA):
        return
    # Before the first actual conversation, attachments and app bookkeeping can
    # carry UUIDs or another session's ID. Neither is a conversation decision.
    # Skipping remains bounded; a later real compaction boundary must be read.
    if head.phase == 'start' and kind not in ('user', 'assistant', 'system'):
        return
    native = record.get('sessionId')
    if kind in CONVERSATION:
        if native is None:
            if kind in ('user', 'assistant', 'system'):
                head.unknown('identity')
                return
        elif not isinstance(native, str) or _UUID.fullmatch(native) is None:
            head.unknown('identity')
            return
        elif native != ident:
            if head.phase != 'start':
                head.unknown('identity')
                return
            if kind in ('user', 'assistant', 'system'):
                # The first complete conversation record decides this head,
                # just as an ordinary own-file record does. A foreign boundary
                # is not this file's own fresh continuation marker. Its named
                # session stays a dependency; later records cannot change it.
                head.dependencies = (native,)
                head.result = 'none'
                return
    if record.get('isSidechain') is True:
        head.result = 'none'
        return
    if kind not in CONVERSATION:
        head.unknown('unsupported')
        return
    if head.phase == 'start':
        if (kind == 'system' and record.get('subtype') == 'compact_boundary'
                and record.get('parentUuid') is None and record.get('sessionId') == ident
                and isinstance(record.get('uuid'), str)):
            head.phase, head.boundary = 'boundary', record['uuid']
        else:
            head.result = 'none'                        # an ordinary chat: its first conversation record
        return
    if kind == 'user' and record.get('isCompactSummary') is True and record.get('sessionId') == ident:
        predecessor = summary_reference(record, folder, ident)
        head.result, head.predecessor = ('linked', predecessor) if predecessor else ('none', None)
    elif kind == 'attachment' and head.after < AFTER_BOUNDARY:
        head.after += 1
    else:
        head.result = 'none'


class Continuations:
    """Bounded head parsing, published as immutable generations for other readers."""

    def __init__(self, opener):
        self._open = opener
        self._heads, self._checks, self._verified = {}, {}, {}
        self._lock = threading.Lock()
        self._generation, self._epoch = 0, 0

    def _publish(self, path, source, epoch, head):
        # A concurrent advance, retain or invalidation must win over stale I/O.
        with self._lock:
            if self._epoch == epoch and self._heads.get(path) is source:
                self._generation += 1
                head.generation = self._generation
                self._heads[path] = head

    def advance(self, path, ident, budget, more=lambda: True):
        """Advance private work, then atomically publish it; never mutate a published head."""
        with self._lock:
            source, epoch = self._heads.get(path), self._epoch
            head = source.clone() if source is not None else None
        fd = None
        try:
            fd, st = self._open(path)
            stamp = file_stamp(st)
            token = stamp[:2]
            if (head is None or head.token != token or st.st_size < head.offset + len(head.carry)
                    or head.eof and st.st_size != head.offset
                    or head.result == 'unknown' and head.first_stamp != stamp):
                head = _Head(token)
            if head.result == 'pending':
                if head.first_stamp is None:
                    head.first_stamp = stamp
                elif head.first_stamp != stamp:
                    head.dirty = True
                budget = self._read(fd, st, head, ident, os.path.dirname(path), budget, more)
                if file_stamp(os.fstat(fd)) != head.first_stamp:
                    head.dirty = True
        except OSError:
            head = _Head(None)
            head.unknown('unreadable')
        finally:
            if fd is not None:
                os.close(fd)
        self._publish(path, source, epoch, head)
        return budget

    @staticmethod
    def _read(fd, st, head, ident, folder, budget, more):
        while head.result == 'pending' and budget > 0 and more():
            position = head.offset + len(head.carry)
            if head.records >= HEAD_RECORDS or position >= HEAD_BYTES:
                head.unknown('head_limit')
                break
            want = min(budget, READ_STEP, HEAD_BYTES - position, max(0, st.st_size - position))
            if want <= 0:
                break
            try:
                if file_stamp(os.fstat(fd)) != head.first_stamp:
                    head.dirty = True
                os.lseek(fd, position, os.SEEK_SET)
                raw = os.read(fd, want)
                budget -= len(raw)
                if file_stamp(os.fstat(fd)) != head.first_stamp:
                    head.dirty = True
            except OSError:
                head.unknown('unreadable')
                return budget
            if not raw:
                break
            data = head.carry + raw
            end = data.rfind(b'\n')
            if end < 0:
                head.carry = data
                continue
            head.carry = data[end + 1:]
            for line in data[:end].split(b'\n'):
                head.offset += len(line) + 1
                head.digest.update(line + b'\n')
                head.records += 1
                try:
                    record = json.loads(line)
                except (ValueError, RecursionError):
                    head.unknown('malformed')
                    break
                _classify(head, record, ident, folder)
                if head.result != 'pending':
                    break
                if head.records >= HEAD_RECORDS:
                    head.unknown('head_limit')
                    break
        if head.result == 'pending' and head.offset + len(head.carry) >= HEAD_BYTES:
            head.unknown('head_limit')
        if head.result == 'pending' and head.phase == 'start' and not head.carry and head.offset == st.st_size:
            head.result, head.eof = 'none', True
        if head.result != 'pending':
            head.carry = b''
        return budget

    def snapshot(self, path):
        """One decided generation, with digest bytes, never a live head/hash object."""
        with self._lock:
            head = self._heads.get(path)
            if head is None or head.result == 'pending':
                return None
            return HeadSnapshot(head.generation, head.token, head.offset, head.digest_bytes(), head.eof,
                                head.result, head.predecessor, head.boundary,
                                None if head.dirty else head.first_stamp, head.reason, head.dependencies)

    def seed(self, path, snapshot):
        """Seed private gate state from a coherent decided snapshot; no shared mutables."""
        if not isinstance(snapshot, HeadSnapshot) or snapshot.result not in ('none', 'linked', 'unknown'):
            return False
        dependencies = snapshot.dependencies
        if (not isinstance(dependencies, tuple) or len(dependencies) > HEAD_RECORDS
                or any(not isinstance(ident, str) or _UUID.fullmatch(ident) is None for ident in dependencies)
                or dependencies != tuple(sorted(set(dependencies)))):
            return False
        head = _Head(snapshot.token)
        head.offset, head.digest, head.eof = snapshot.offset, snapshot.digest, snapshot.eof
        head.result, head.predecessor, head.boundary = snapshot.result, snapshot.predecessor, snapshot.boundary
        head.first_stamp, head.reason = snapshot.clean_stamp, snapshot.reason
        head.dependencies = dependencies
        head.dirty = snapshot.clean_stamp is None
        with self._lock:
            self._generation += 1
            head.generation = self._generation
            self._heads[path] = head
            self._checks.pop(path, None)
            self._verified.pop(path, None)
        return True

    def mark_unknown(self, path, reason='unreadable'):
        """Record a failed fresh gate open without reopening or retaining old authority."""
        head = _Head(None)
        head.unknown(reason)
        with self._lock:
            self._generation += 1
            head.generation = self._generation
            self._heads[path] = head
            self._checks.pop(path, None)
            self._verified.pop(path, None)

    def proof(self, path):
        """Read immutable proof fields without allocating a full head snapshot."""
        with self._lock:
            head = self._heads.get(path)
            if head is None or head.result in ('pending', 'unknown'):
                return None
            return head.token, head.offset, head.digest_bytes(), head.eof

    def clean_stamp(self, path):
        """Read only the cached provenance stamp, including a decided unknown head."""
        with self._lock:
            head = self._heads.get(path)
            if head is None or head.result == 'pending' or head.dirty:
                return None
            return head.first_stamp

    def _decision(self, path, expected_proof):
        # Caller holds _lock. A decision is usable only with this exact prefix.
        head = self._heads.get(path)
        if head is None or head.result not in ('none', 'linked'):
            return None
        proof = head.token, head.offset, head.digest_bytes(), head.eof
        if proof != expected_proof:
            return None
        return head.result, head.predecessor, head.boundary, head.dependencies

    def decision(self, path, expected_proof):
        """One immutable, decided classification bound to the expected byte proof.

        Pending/unknown heads never expose a scope that could excuse another
        target. This does not itself establish current filesystem freshness.
        """
        with self._lock:
            return self._decision(path, expected_proof)

    def verified_stamp(self, path, proof):
        with self._lock:
            decision = self._decision(path, proof)
            found = self._verified.get(path)
            return found[1] if decision is not None and found and found[0] == (proof, decision) else None

    def verify(self, path, proof, budget, more=lambda: True, *, allow_partial=True):
        """Validate the whole prefix against one version, including its final read.

        On unsupported timestamp filesystems, allow_partial=False prevents a
        multi-pass digest from being mistaken for one observed immutable version.
        """
        token, length, digest, eof = proof
        fd, valid, stamp = None, False, None
        with self._lock:
            source, epoch = self._heads.get(path), self._epoch
            decision = self._decision(path, proof)
            if decision is None:
                return budget, False
            binding = proof, decision
        try:
            fd, st = self._open(path)
            stamp = file_stamp(st)
            if stamp[:2] != token or st.st_size < length or eof and st.st_size != length:
                return budget, False
            with self._lock:
                previous = self._checks.get(path) if allow_partial else None
                offset, found = ((previous[2], previous[3].copy())
                                 if previous and previous[:2] == (binding, stamp) else (0, hashlib.sha256()))
            os.lseek(fd, offset, os.SEEK_SET)
            while offset < length and budget > 0 and more():
                if file_stamp(os.fstat(fd)) != stamp:
                    return budget, False
                raw = os.read(fd, min(READ_STEP, length - offset, budget))
                budget -= len(raw)
                if not raw or file_stamp(os.fstat(fd)) != stamp:
                    return budget, False
                found.update(raw)
                offset += len(raw)
            if file_stamp(os.fstat(fd)) != stamp:
                return budget, False
            with self._lock:
                if self._epoch != epoch or self._heads.get(path) is not source:
                    return budget, False
                if offset < length:
                    valid = None
                    if allow_partial:
                        self._checks[path] = (binding, stamp, offset, found)
                    return budget, None
            valid = found.digest() == digest
            return budget, valid
        except OSError:
            self.mark_unknown(path, 'unreadable')
            return budget, False
        finally:
            if fd is not None:
                os.close(fd)
            with self._lock:
                if self._epoch == epoch and self._heads.get(path) is source:
                    if valid is not None:
                        self._checks.pop(path, None)
                    if valid is True:
                        self._verified[path] = (binding, stamp)
                    else:
                        self._verified.pop(path, None)

    def retain(self, paths):
        with self._lock:
            self._epoch += 1
            for cache in (self._heads, self._checks, self._verified):
                for path in list(cache):
                    if path not in paths:
                        del cache[path]

    def links(self):
        with self._lock:
            heads = [(path, head.predecessor) for path, head in self._heads.items() if head.result == 'linked']
        out = {}
        for path, predecessor in heads:
            other = os.path.join(os.path.dirname(path), predecessor + '.jsonl')
            try:
                if not stat.S_ISREG(os.lstat(other).st_mode):
                    continue
            except OSError:
                continue
            out[os.path.basename(path)[:-len('.jsonl')]] = predecessor
        return out

    def state(self, path):
        with self._lock:
            head = self._heads.get(path)
            return None if head is None else (head.result, head.predecessor, head.boundary)


def resolve_chains(links, selectable):
    """{predecessor agent: newest agent} for continuations with a selectable newer file.

    ``links`` maps successor IDs to predecessor IDs. A predecessor with two successors is left unresolved, and so is
    a cycle. Each earlier file maps to the furthest selectable file along its chain, so a newer file that is not
    selectable yet (no title, say) leaves the chain as it was until it is.
    """
    successors = {}
    for successor, predecessor in links.items():
        successors.setdefault(predecessor, []).append(successor)
    following = {p: s[0] for p, s in successors.items() if len(s) == 1}
    result = {}
    for predecessor in following:
        current, seen, furthest = predecessor, {predecessor}, None
        while current in following:
            current = following[current]
            if current in seen:
                furthest = None                        # a cycle: unresolved
                break
            seen.add(current)
            if selectable('c:' + current):
                furthest = current
        if furthest is not None:
            result['c:' + predecessor] = 'c:' + furthest
    return result
