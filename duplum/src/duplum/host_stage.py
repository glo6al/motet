"""Dormant: the bridge asks Motet about its stage at the moment a decision reads it (D1.2, cut B).

Nothing in daily use builds a ``HostStage``: today's in-process providers (``InProcessStage``, the same shape) stay
the only ones daily code is handed. While Motet is open each read is a signed loopback call; while it is closed
(its presence lock free **and** its configured address free to bind) the answer is ``native`` and the site uses its
own facts.
Anything else is ``HostNotAnswering``: the decision is abandoned without effect and tried again at a later tick.
Every ``Exception`` in a call ends as that; an interruption that is not an ``Exception`` (KeyboardInterrupt,
SystemExit, a cancellation) goes on up once the call has let go of what it held. Nothing is kept between calls, one decision never mixes
two Motet starts, and a decision belongs to the thread that made it.
"""
import http.client
import io
import json
import os
import re
import secrets
import socket
import sys
import threading
import time

from duplum import private_storage as storage
from duplum.peer_bridge import digest, is_uuid, mac
from duplum.peer_inbox import strict_json
from duplum.service_owner import HEADERS, _matches, owner_credential

PRESENCE = 'officer-presence.lock'
PREFIX = '/motet/owner/v1/stage/'
AGENT_FIELDS = ('runtime', 'observed', 'sub', 'how', 'via', 'cwd', 'parent', 'soft')
READINESS_FIELDS = ('capability', 'reason', 'readiness_cause', 'supported_transport', 'mod_enrollment',
                    'instance_id', 'project', 'outside_room')
READS = {'agents': AGENT_FIELDS, 'readiness': READINESS_FIELDS}
PROTOCOL = 1
ANSWER_LIMIT = 16 * 1024 * 1024
CALL_SECONDS, DECISION_SECONDS, WRITER_SECONDS = 0.2, 1.0, 0.1
CLOSED_REUSE, OPEN_REUSE = 0.010, 1.0
LASTING = 60.0          # a streak of not answering this long, with the latest this recent, is lasting
DIGITS = 20             # the longest integer any stage field needs: a longer one is refused on every Python
LENGTH = re.compile(r'[0-9]{1,10}')
# Wording needed before the switch-on (dormant, so they cannot show yet).
OVER_LIMIT = "Motet's stage answer was over its size limit, so the bridge treated Motet as not answering."
THREAD_ERROR = 'Programming error: a stage decision at %s was used from a thread other than its own.'


class HostNotAnswering(Exception):
    """Motet is open but gave no clean answer. Never a refusal: every handler abandons and tries again later."""


class HostSwitched(HostNotAnswering):
    """One decision met a second Motet start, or closed after open, or open after closed."""


class DecisionThreadError(HostNotAnswering):
    """A decision used from a thread other than the one that made it: a programming error that must never occur."""


def signed(credential, domain, port, *parts):
    return mac(credential.key, 'motet-stage-%s-v1' % domain, port, credential.ident, *parts)


def _encode(value):
    return json.dumps(value, allow_nan=False, separators=(',', ':')).encode('utf-8')


def _decode(raw):
    value = strict_json(raw.decode('utf-8'), digits=DIGITS)
    _encode(value)                                      # refuses a non-finite number
    return value


def narrow(current, ids, fields):
    """The named rows only, each with the read's fields only; an ID with no row is absent."""
    rows = {}
    for item in dict.fromkeys(ids):
        row = current.get(item) if isinstance(current, dict) else None
        if isinstance(row, dict):
            rows[item] = {key: row[key] for key in fields if key in row}
    return rows


class Presence:
    """Whether Motet is closed: its presence lock free and, while this check holds it, its configured address free
    to bind. Proved by a bind, never by waiting for a refused connection, so it is the same on every platform.
    One per process (ruling 2): at most one check every 10 ms, whatever the folder, its spelling or the port. A
    "closed" answer is reused under 10 ms from its proof, an "open" one up to 1 s; a clock that goes back drops
    every answer kept, for every folder and port."""

    def __init__(self, *, clock=time.monotonic):
        self.clock, self._lock = clock, threading.Lock()
        self._answers, self._last, self._latest = {}, None, None

    def closed(self, state, port):
        """``(closed, at)``: ``at`` is a closed answer's proof time, taken while the lock was held."""
        key = (os.path.normcase(os.path.realpath(state)), port)
        with self._lock:
            now = self.clock()
            if self._latest is not None and now < self._latest:
                self._answers, self._last = {}, None    # the clock went back: no kept answer is trusted
            self._latest = now
            closed, at = self._answers.get(key, (None, None))
            if closed is not None and now - at < (CLOSED_REUSE if closed else OPEN_REUSE):
                return closed, at
            if self._last is not None and now - self._last < CLOSED_REUSE:
                raise HostNotAnswering()                # another check in this process, under 10 ms ago
            self._last = now
            answer = self._check(os.path.join(state, PRESENCE), port, now)
            self._answers[key] = answer
            return answer

    def _check(self, path, port, now):
        try:
            fd = storage.open_lock_file(path)           # made privately if absent; never replaces anything
        except OSError:
            return False, now                           # an ambiguous outcome is open
        try:
            proof = self._address_free(port) if storage.try_lock(fd) else None
            return (False, now) if proof is None else (True, proof)
        except OSError:
            return False, now
        finally:
            storage.close_lock(fd)                      # after the test socket has closed

    def _address_free(self, port):
        """The proof time if the address is free to bind, else None."""
        test = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            if storage.WIN:     # never SO_REUSEADDR there: it would let one socket share or take another's port
                test.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            else:               # as Motet's own listener: a TIME_WAIT left by a closed Motet does not block it
                test.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            test.bind(('127.0.0.1', port))              # never listen()
            return self.clock()                         # the lock held, the bind made, the socket not yet closed
        except OSError:
            return None
        finally:
            test.close()


PRESENCE_CHECK = Presence()


class HostDecision:
    """One decision's reads: one elapsed deadline on the monotonic clock, and the first answer's source and boot.
    Single-thread by contract, never shared: any use from another thread raises ``DecisionThreadError``."""

    def __init__(self, *, clock=time.monotonic, site=None, log=None):
        self.clock, self.started = clock, clock()
        self.thread, self.site = threading.get_ident(), site
        self.log = log or (lambda text: print(text, file=sys.stderr, flush=True))
        self.source = self.boot = None
        self.writer_calls = 0
        self.writer = {}        # read kind: (IDs asked, source, boot, rows, closed proof) of the writer's one call
        self._told = False

    def own(self):
        if threading.get_ident() != self.thread:
            if not self._told:
                self._told = True
                self.log(THREAD_ERROR % (self.site or 'an unnamed site'))
            raise DecisionThreadError()

    def left(self, deadline):
        left = deadline - self.clock()
        if left <= 0:
            raise HostNotAnswering()
        return left

    def budget(self, in_writer, now):
        """The call's budget at ``now``, the one clock read that starts the call."""
        self.own()
        left = DECISION_SECONDS - (now - self.started)
        if left <= 0:
            raise HostNotAnswering()
        if in_writer:
            if self.writer_calls:
                raise HostNotAnswering()        # at most one call inside an open write transaction
            self.writer_calls += 1
            return min(WRITER_SECONDS, left)
        return min(CALL_SECONDS, left)

    def record(self, source, boot, rows):
        self.own()
        if self.source is None:
            self.source, self.boot = source, boot
        elif (source, boot) != (self.source, self.boot):
            raise HostSwitched()
        return {'source': source, 'boot': boot, 'rows': rows}


class InProcessStage:
    """Today's providers in the client's shape: source 'host'. A pass-through (ruling cut-c-1, point 1): today's
    provider, at the same point, and any exception it raises passes out unchanged, exactly as today. Only the
    thread rule is added. They stay the daily ones."""

    def __init__(self, agents, readiness):
        self.reads = {'agents': agents, 'readiness': readiness}

    def _answer(self, decision, read, ids):
        decision.own()                                  # the same thread rule as the client
        return {'source': 'host', 'boot': None, 'rows': narrow(self.reads[read](), list(ids), READS[read])}

    def stage_agents(self, decision, ids, in_writer=False):
        return self._answer(decision, 'agents', ids)

    def stage_readiness(self, decision, ids, in_writer=False):
        return self._answer(decision, 'readiness', ids)


class _TimedReads(socket.SocketIO):
    """A socket reader whose every read is given only what remains of the call."""

    def __init__(self, sock, remaining):
        super().__init__(sock, 'rb')
        self._remaining = remaining

    def readinto(self, buffer):
        self._sock.settimeout(self._remaining())
        return super().readinto(buffer)


class _Timed:
    """A connection's socket whose replies, headers and body alike, are read one read at a time under the call's
    deadline."""

    def __init__(self, sock, remaining):
        self._sock, self._remaining = sock, remaining

    def makefile(self, mode='rb', *args, **kwargs):
        if mode != 'rb':
            raise ValueError(mode)
        self._sock._io_refs += 1                        # as socket.makefile: the reader keeps a closed socket open
        return io.BufferedReader(_TimedReads(self._sock, self._remaining))

    def __getattr__(self, name):
        return getattr(self._sock, name)


class HostStage:
    def __init__(self, state, port, *, protocol=PROTOCOL, presence=None, connection=None,
                 wall=time.time, log=None, clock=time.monotonic):
        self.state, self.port, self.protocol = state, port, protocol
        self.clock, self._streak_lock, self._first, self._latest = clock, threading.Lock(), None, None
        self.presence = presence or PRESENCE_CHECK
        self.connection = connection or (lambda timeout: http.client.HTTPConnection('127.0.0.1', port,
                                                                                    timeout=timeout))
        self.wall = wall
        self.log = log or (lambda text: print(text, file=sys.stderr, flush=True))

    def stage_agents(self, decision, ids, in_writer=False):
        return self.call(decision, 'agents', ids, in_writer)

    def stage_readiness(self, decision, ids, in_writer=False):
        return self.call(decision, 'readiness', ids, in_writer)

    def lasting(self):
        """Not answering for a minute or more, the latest under a minute ago; read when the status is asked."""
        with self._streak_lock:
            now = self.clock()
            return self._first is not None and now - self._first >= LASTING and now - self._latest < LASTING

    def _streak(self, failed):
        with self._streak_lock:
            if not failed:
                self._first = self._latest = None
                return
            now = self.clock()
            if self._first is None or now - self._latest >= LASTING:
                self._first = now                       # after a quiet minute a failure starts a new streak
            self._latest = now

    def call(self, decision, read, ids, in_writer=False):
        """A call that asked Motet (its presence check said open) and did not answer extends the streak that
        ``lasting`` reads; a recorded answer, closed or open, and a switched Motet end it. Inside a writer a later
        read of the same kind is served from the writer's one answer, with no call (ruling cut-c-1, point 3)."""
        if in_writer and read in getattr(decision, 'writer', {}):
            return self._served(decision, read, ids)
        asked = []
        try:
            answer = self._call(decision, read, ids, in_writer, asked)
        except HostSwitched:
            self._streak(False)
            raise
        except HostNotAnswering:
            if asked:
                self._streak(True)
            raise
        self._streak(False)
        return answer

    def _served(self, decision, read, ids):
        """A read inside the writer, served from its one answer: an ID the writer did not ask for is not
        answering, and a closed answer only while its proof is under 10 ms old. Asked for and absent stays absent."""
        decision.own()
        ids = list(ids)
        asked, source, boot, rows, proof = decision.writer[read]
        if not set(ids) <= asked or source == 'native' and not 0 <= self.presence.clock() - proof < CLOSED_REUSE:
            raise HostNotAnswering()
        return {'source': source, 'boot': boot, 'rows': {item: rows[item] for item in dict.fromkeys(ids)
                                                          if item in rows}}

    def _call(self, decision, read, ids, in_writer, asked):
        """One deadline for the whole call, from its first step, closed or open. Every Exception, a failed close
        included, is not answering; the answer is recorded only once the connection is closed, the deadline still
        holds and a closed answer's proof is under 10 ms old."""
        connection = None
        try:
            try:
                decision.own()
                start = decision.clock()                # the one clock read that starts the call
                deadline = start + decision.budget(in_writer, start)
                ids = list(ids)
                closed, proof = self.presence.closed(self.state, self.port)
                if closed:
                    source, boot, rows = 'native', None, {}
                else:
                    asked.append(True)                  # from here a failure is Motet not answering
                    connection = self.connection(decision.left(deadline))
                    self._open(connection, decision, deadline)
                    boot, rows = self._exchange(connection, decision, deadline, read, ids)
                    source = 'host'
            finally:
                if connection is not None:
                    connection.close()
            decision.left(deadline)                     # a late answer, closed or open, is not answering
            if closed and not 0 <= self.presence.clock() - proof < CLOSED_REUSE:
                raise HostNotAnswering()                # never "closed" from a proof past its 10 ms
            answer = decision.record(source, boot, rows)
            if in_writer:                               # the union of IDs the writer will read, asked once
                decision.writer[read] = (frozenset(ids), source, boot, rows, proof if closed else None)
            return answer
        except HostNotAnswering:
            raise
        except Exception:
            raise HostNotAnswering() from None

    def _credential(self):
        with storage.open_folder(os.path.join(self.state, 'duplum'), private=True) as folder:
            return owner_credential(folder)

    @staticmethod
    def _open(connection, decision, deadline):
        connection.timeout = decision.left(deadline)
        connection.connect()                            # a refusal here is not answering, like any error
        connection.sock = _Timed(connection.sock, lambda: decision.left(deadline))

    def _post(self, connection, decision, deadline, path, body, headers, limit):
        """The declared length, read in full before the deadline, each read given only what remains."""
        if connection.sock is None:                     # Motet closed after the challenge: reopen with what remains
            self._open(connection, decision, deadline)
        connection.sock.settimeout(decision.left(deadline))
        connection.request('POST', path, body, headers)
        reply = connection.getresponse()                # every header read under what remains
        try:
            lengths = reply.headers.get_all('Content-Length') or ()
            if len(lengths) != 1 or not LENGTH.fullmatch(lengths[0]):
                raise HostNotAnswering()
            if int(lengths[0]) > limit:
                if limit == ANSWER_LIMIT:
                    self.log(OVER_LIMIT)
                raise HostNotAnswering()
            raw = bytearray()
            while len(raw) < int(lengths[0]):
                piece = reply.read1(int(lengths[0]) - len(raw))
                if not piece:
                    raise HostNotAnswering()            # shorter than declared
                raw += piece
            decision.left(deadline)                     # after the last read, before any verification
            return reply.status, bytes(raw), reply.headers
        finally:
            reply.close()

    def _exchange(self, connection, decision, deadline, read, ids):
        credential, nonce, port = self._credential(), secrets.token_hex(32), self.port
        status, raw, _ = self._post(connection, decision, deadline, PREFIX + 'challenge',
                                    _encode({'credential_id': credential.ident, 'nonce': nonce}), {}, 1024)
        proof = _decode(raw) if status == 200 else None
        # The server proof carries no records origin: the credential binds the installation.
        if (type(proof) is not dict or set(proof) != {'boot', 'protocol', 'proof'} or not is_uuid(proof['boot'])
                or type(proof['protocol']) is not int or proof['protocol'] != self.protocol
                or type(proof['proof']) is not str or not _matches(proof['proof'], signed(
                    credential, 'server', port, nonce, proof['boot'], proof['protocol']))):
            raise HostNotAnswering()
        boot, path, stamp, body = proof['boot'], PREFIX + read, str(int(self.wall())), _encode({'ids': ids})
        signature = signed(credential, 'request', port, path, stamp, nonce, boot, digest(body))
        status, raw, headers = self._post(connection, decision, deadline, path, body,
                                          dict(zip(HEADERS, (credential.ident, stamp, nonce, boot, signature))),
                                          ANSWER_LIMIT)
        answer = headers.get_all(HEADERS[-1]) or ()
        if status != 200 or len(answer) != 1 or not _matches(answer[0], signed(
                credential, 'response', port, boot, nonce, status, digest(raw))):
            raise HostNotAnswering()
        value, fields = _decode(raw), READS[read]
        if (type(value) is not dict or set(value) != {'boot', 'rows'} or value['boot'] != boot
                or type(value['rows']) is not dict or not set(value['rows']) <= set(ids)
                or not all(type(row) is dict and set(row) <= set(fields) for row in value['rows'].values())):
            raise HostNotAnswering()
        return boot, value['rows']
