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

HEAD_RECORDS = 256
HEAD_BYTES = 4 * 1024 * 1024
READ_STEP = 65536                      # small steps: an ordinary chat is ruled out within its first records
AFTER_BOUNDARY = 16                    # attachment records the app writes between the boundary and its summary
REFERENCE = 'read the full transcript at: '
CONTINUED = 'This chat has continued in a newer transcript. Nothing was sent.'
CONVERSATION = ('user', 'assistant', 'system', 'attachment')   # conversation records, with or without a uuid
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


class _Head:
    __slots__ = ('token', 'offset', 'carry', 'records', 'phase', 'after', 'boundary', 'result', 'predecessor', 'digest', 'eof')

    def __init__(self, token):
        self.token, self.offset, self.carry, self.records = token, 0, b'', 0
        self.phase, self.after, self.boundary = 'start', 0, None
        self.result, self.predecessor = 'pending', None
        self.digest, self.eof = hashlib.sha256(), False


def _classify(head, record, ident, folder):
    """Advance the head by one complete record; sets head.result once it is decided."""
    if not isinstance(record, dict) or record.get('isSidechain') is True:
        head.result = 'none'
        return
    if record.get('sessionId') is not None and record.get('sessionId') != ident:
        head.result = 'none'
        return
    if 'uuid' not in record and record.get('type') not in CONVERSATION:
        return                                         # the app's state, snapshot and queue records
    if head.phase == 'start':
        if (record.get('type') == 'system' and record.get('subtype') == 'compact_boundary'
                and record.get('parentUuid') is None and record.get('sessionId') == ident
                and isinstance(record.get('uuid'), str)):
            head.phase, head.boundary = 'boundary', record['uuid']
        else:
            head.result = 'none'                        # an ordinary chat: its first conversation record
        return
    if record.get('type') == 'user' and record.get('isCompactSummary') is True and record.get('sessionId') == ident:
        predecessor = summary_reference(record, folder, ident)
        head.result, head.predecessor = ('linked', predecessor) if predecessor else ('none', None)
    elif record.get('type') == 'attachment' and head.after < AFTER_BOUNDARY:
        head.after += 1
    else:
        head.result = 'none'


class Continuations:
    """Head results per transcript, shared by the directory's scan and everything that reads its snapshot."""

    def __init__(self, opener):
        self._open = opener                            # path -> (fd, stat): the directory's safe open
        self._heads = {}
        self._checks = {}
        self._lock = threading.Lock()

    def advance(self, path, ident, budget, more=lambda: True):
        """Read more of one transcript's head within ``budget`` bytes while ``more()`` (the scan's deadline) allows;
        returns the budget left."""
        with self._lock:
            head = self._heads.get(path)
        try:
            fd, st = self._open(path)
        except OSError:
            with self._lock:
                self._heads.pop(path, None)
            return budget
        try:
            token = (st.st_dev, st.st_ino)
            if (head is None or head.token != token or st.st_size < head.offset + len(head.carry)
                    or head.eof and st.st_size != head.offset):
                head = _Head(token)
            if head.result == 'pending':
                budget = self._read(fd, st, head, ident, os.path.dirname(path), budget, more)
        finally:
            os.close(fd)
        with self._lock:
            self._heads[path] = head
        return budget

    @staticmethod
    def _read(fd, st, head, ident, folder, budget, more):
        while head.result == 'pending' and budget > 0 and more():
            position = head.offset + len(head.carry)
            if head.records >= HEAD_RECORDS or position >= HEAD_BYTES:
                head.result = 'none'                   # no continuation within the head allowance
                break
            want = min(budget, READ_STEP, HEAD_BYTES - position, max(0, st.st_size - position))
            if want <= 0:
                break                                  # the writer has not finished the head yet: read again later
            os.lseek(fd, position, os.SEEK_SET)
            raw = os.read(fd, want)
            if not raw:
                break
            budget -= len(raw)
            data = head.carry + raw
            end = data.rfind(b'\n')
            if end < 0:
                head.carry = data                      # part of one record: only complete records count
                continue
            head.carry = data[end + 1:]
            for line in data[:end].split(b'\n'):
                head.offset += len(line) + 1
                head.digest.update(line + b'\n')
                head.records += 1
                try:
                    record = json.loads(line)
                except (ValueError, RecursionError):
                    head.result = 'none'
                    break
                _classify(head, record, ident, folder)
                if head.result != 'pending' or head.records >= HEAD_RECORDS:
                    break
        if head.result == 'pending' and head.phase == 'start' and not head.carry and head.offset == st.st_size:
            head.result, head.eof = 'none', True
        if head.result != 'pending':
            head.carry = b''
        return budget

    def proof(self, path):
        """The exact consumed prefix; only an undecided EOF also depends on the file ending there."""
        with self._lock:
            head = self._heads.get(path)
            if head is None or head.result == 'pending':
                return None
            return head.token, head.offset, head.digest.digest(), head.eof

    def verify(self, path, proof, budget, more=lambda: True):
        """Fresh bounded prefix validation. None means more budget is needed, False means changed/unreadable."""
        token, length, digest, eof = proof
        try:
            fd, st = self._open(path)
        except OSError:
            return budget, False
        try:
            if (st.st_dev, st.st_ino) != token or st.st_size < length or eof and st.st_size != length:
                self._checks.pop(path, None)
                return budget, False
            stamp = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
            previous = self._checks.get(path)
            offset, found = (previous[2], previous[3]) if previous and previous[:2] == (proof, stamp) else (0, hashlib.sha256())
            os.lseek(fd, offset, os.SEEK_SET)
            while offset < length and budget > 0 and more():
                raw = os.read(fd, min(READ_STEP, length - offset, budget))
                if not raw:
                    self._checks.pop(path, None)
                    return budget, False
                found.update(raw); offset += len(raw); budget -= len(raw)
            after = os.fstat(fd)
            if offset < length:
                after_stamp = (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns)
                if after_stamp == stamp:
                    self._checks[path] = (proof, stamp, offset, found)
                else:
                    self._checks.pop(path, None)
                return budget, None
            self._checks.pop(path, None)
            return budget, (found.digest() == digest and after.st_size >= length and (not eof or after.st_size == length))
        finally:
            os.close(fd)

    def retain(self, paths):
        with self._lock:
            for path in [p for p in self._heads if p not in paths]:
                del self._heads[path]

    def links(self):
        """{successor id: predecessor id} for linked heads whose predecessor file exists now."""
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
