"""Dormant: the bridge asks Motet about its stage at the moment a decision reads it (D1.2, cut B).

Nothing in daily use builds a ``HostStage``: today's in-process providers (``InProcessStage``, the same shape) stay
the only ones daily code is handed. While Motet is open each read is a signed loopback call; while it is closed
(its presence lock free **and** its configured address free to bind) the answer is ``native`` and the site uses its
own facts.
Anything else is ``HostNotAnswering``: the decision is abandoned without effect and tried again at a later tick.
Nothing is kept between calls, and one decision never mixes two Motet starts.
"""
import http.client
import json
import os
import secrets
import socket
import sys
import threading
import time

from duplum import private_storage as storage
from duplum.peer_bridge import digest, is_uuid, mac
from duplum.service_owner import HEADERS, _decode, _matches, owner_credential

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
# Wording needed before the switch-on (dormant, so it cannot show yet).
OVER_LIMIT = "Motet's stage answer was over its size limit, so the bridge treated Motet as not answering."


class HostNotAnswering(Exception):
    """Motet is open but gave no clean answer. Never a refusal: every handler abandons and tries again later."""


class HostSwitched(HostNotAnswering):
    """One decision met a second Motet start, or closed after open, or open after closed."""


def signed(credential, domain, port, *parts):
    return mac(credential.key, 'motet-stage-%s-v1' % domain, port, credential.ident, *parts)


def _encode(value):
    return json.dumps(value, allow_nan=False, separators=(',', ':')).encode('utf-8')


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
    "Closed" is never reused beyond 10 ms and "open" for up to 1 s, so there is at most one check every 10 ms."""

    def __init__(self, state, port, *, clock=time.monotonic):
        self.path, self.port, self.clock = os.path.join(state, PRESENCE), port, clock
        self._lock, self._closed, self._at = threading.Lock(), None, None

    def closed(self):
        with self._lock:
            now = self.clock()
            if self._closed is None or now - self._at >= (CLOSED_REUSE if self._closed else OPEN_REUSE):
                self._closed, self._at = self._check(), now
            return self._closed

    def _check(self):
        try:
            fd = storage.open_lock_file(self.path)      # made privately if absent; never replaces anything
        except OSError:
            return False                                # an ambiguous outcome is open
        try:
            return storage.try_lock(fd) and self._address_free()
        except OSError:
            return False
        finally:
            storage.close_lock(fd)                      # after the test socket has closed

    def _address_free(self):
        test = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            if storage.WIN:     # never SO_REUSEADDR there: it would let one socket share or take another's port
                test.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            else:               # as Motet's own listener: a TIME_WAIT left by a closed Motet does not block it
                test.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            test.bind(('127.0.0.1', self.port))         # never listen()
            return True
        except OSError:
            return False
        finally:
            test.close()


_PRESENCES, _PRESENCES_LOCK = {}, threading.Lock()


def presence_for(state, port):
    """The one presence check for this process, folder and port."""
    with _PRESENCES_LOCK:
        return _PRESENCES.setdefault((os.path.abspath(state), port), Presence(state, port))


class HostDecision:
    """One decision's reads: one elapsed deadline on the monotonic clock, and the first answer's source and boot."""

    def __init__(self, *, clock=time.monotonic):
        self.clock, self.started = clock, clock()
        self.source = self.boot = None
        self.writer_calls = 0

    def budget(self, in_writer):
        left = DECISION_SECONDS - (self.clock() - self.started)
        if left <= 0:
            raise HostNotAnswering()
        if in_writer:
            if self.writer_calls:
                raise HostNotAnswering()        # at most one call inside an open write transaction
            self.writer_calls += 1
            return min(WRITER_SECONDS, left)
        return min(CALL_SECONDS, left)

    def record(self, source, boot, rows):
        if self.source is None:
            self.source, self.boot = source, boot
        elif (source, boot) != (self.source, self.boot):
            raise HostSwitched()
        return {'source': source, 'boot': boot, 'rows': rows}


class InProcessStage:
    """Today's providers in the client's shape: source 'host', and they never raise. They stay the daily ones."""

    def __init__(self, agents, readiness):
        self.reads = {'agents': agents, 'readiness': readiness}

    def _answer(self, read, ids):
        current = self.reads[read]()
        return {'source': 'host', 'boot': None, 'rows': narrow(current, ids, READS[read])}

    def stage_agents(self, decision, ids, in_writer=False):
        return self._answer('agents', ids)

    def stage_readiness(self, decision, ids, in_writer=False):
        return self._answer('readiness', ids)


class HostStage:
    def __init__(self, state, port, *, protocol=PROTOCOL, presence=None, connection=None,
                 wall=time.time, log=None):
        self.state, self.port, self.protocol = state, port, protocol
        self.presence = presence or presence_for(state, port)
        self.connection = connection or (lambda timeout: http.client.HTTPConnection('127.0.0.1', port,
                                                                                    timeout=timeout))
        self.wall = wall
        self.log = log or (lambda text: print(text, file=sys.stderr, flush=True))

    def stage_agents(self, decision, ids, in_writer=False):
        return self.call(decision, 'agents', ids, in_writer)

    def stage_readiness(self, decision, ids, in_writer=False):
        return self.call(decision, 'readiness', ids, in_writer)

    def call(self, decision, read, ids, in_writer=False):
        ids = list(ids)
        timeout = decision.budget(in_writer)
        deadline = decision.clock() + timeout
        connection = None
        try:
            if self.presence.closed():                  # a failure in the check itself is not answering too
                return decision.record('native', None, {})
            connection = self.connection(timeout)
            connection.connect()                        # open: a refusal here is not answering, like any error
            boot, rows = self._exchange(connection, decision, deadline, read, ids)
            return decision.record('host', boot, rows)
        except HostNotAnswering:
            raise
        except Exception:
            raise HostNotAnswering() from None
        finally:
            if connection is not None:
                try:
                    connection.close()
                except OSError:
                    pass                                # a failed close changes no answer

    def _credential(self):
        with storage.open_folder(os.path.join(self.state, 'duplum'), private=True) as folder:
            return owner_credential(folder)

    def _post(self, connection, decision, deadline, path, body, headers, limit):
        for step in (lambda: connection.request('POST', path, body, headers), connection.getresponse):
            left = deadline - decision.clock()
            if left <= 0:
                raise HostNotAnswering()
            connection.sock.settimeout(left)
            reply = step()
        raw = reply.read(limit + 1)
        if len(raw) > limit:
            if limit == ANSWER_LIMIT:
                self.log(OVER_LIMIT)
            raise HostNotAnswering()
        return reply.status, raw, reply.headers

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
