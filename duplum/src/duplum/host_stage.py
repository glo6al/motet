"""Dormant: the bridge asks Motet about its stage at the moment a decision reads it (D1.2, cut B).

Nothing in daily use builds a ``HostStage``: today's in-process providers (``InProcessStage``, the same shape) stay
the only ones daily code is handed. While Motet is open each read is a signed loopback call; while it is closed
(a refused connection **and** a free presence lock) the answer is ``native`` and the site uses its own facts.
Anything else is ``HostNotAnswering``: the decision is abandoned without effect and tried again at a later tick.
Nothing is kept between calls, and one decision never mixes two Motet starts.
"""
import http.client
import json
import os
import random
import secrets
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
PROBE_SECONDS, PROBE_JITTER = 1.0, 0.1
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


class PresenceProbe:
    """Whether Motet's presence lock is free: at most once a second per process (with 0-100 ms of jitter), reusing
    the last answer in between. The lock is taken without waiting and let go at once, with nothing in between."""

    def __init__(self, state, *, clock=time.monotonic, jitter=random.random):
        self.path, self.clock, self.jitter = os.path.join(state, PRESENCE), clock, jitter
        self._lock, self._next, self._last = threading.Lock(), None, None

    def free(self):
        with self._lock:
            now = self.clock()
            if self._next is None or now >= self._next:
                self._last = self._probe()
                self._next = now + PROBE_SECONDS + PROBE_JITTER * self.jitter()
            if self._last is None:
                raise HostNotAnswering()
            return self._last

    def _probe(self):
        try:
            fd = storage.open_lock_file(self.path)      # made privately if absent; never replaces anything
        except OSError:
            return None
        try:
            return storage.try_lock(fd)
        except OSError:
            return None
        finally:
            storage.close_lock(fd)


_PROBES, _PROBES_LOCK = {}, threading.Lock()


def presence_probe(state):
    """The one probe for this process and folder."""
    with _PROBES_LOCK:
        return _PROBES.setdefault(os.path.abspath(state), PresenceProbe(state))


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
    def __init__(self, state, port, origin, *, protocol=PROTOCOL, probe=None, connection=None,
                 wall=time.time, log=None):
        self.state, self.port, self.origin, self.protocol = state, port, origin, protocol
        self.probe = probe or presence_probe(state)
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
        connection = self.connection(timeout)
        try:
            try:
                connection.connect()
            except ConnectionRefusedError:
                if self.probe.free():
                    return decision.record('native', None, {})
                raise HostNotAnswering() from None      # refused while the presence lock is held
            boot, rows = self._exchange(connection, decision, deadline, read, ids)
            return decision.record('host', boot, rows)
        except HostNotAnswering:
            raise
        except Exception:
            raise HostNotAnswering() from None
        finally:
            connection.close()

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
        if (type(proof) is not dict or set(proof) != {'boot', 'origin', 'protocol', 'proof'}
                or not is_uuid(proof['boot']) or (proof['origin'], proof['protocol']) != (self.origin, self.protocol)
                or type(proof['origin']) is not int or type(proof['protocol']) is not int
                or type(proof['proof']) is not str or not _matches(proof['proof'], signed(
                    credential, 'server', port, nonce, proof['boot'], proof['origin'], proof['protocol']))):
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
