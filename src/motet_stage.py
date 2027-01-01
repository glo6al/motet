"""Dormant: Motet's answers to the bridge's reads of its stage, and its presence lock (D1.2, cut A).

Nothing in daily use enables either; only ``server.prepare_server(stage_route=True)`` does. The route answers the
owner credential's holder, over loopback, with a signed copy of the rows it names. It decides nothing, writes
nothing, opens no records file and takes the stage lock only inside the provider it is given.
"""
import json
import os
import re
import sys
import threading
import time
from uuid import uuid4
import weakref

import private_storage as storage
from duplum.peer_bridge import HEX, digest, mac
from duplum.service_owner import (AUTH, CREDENTIAL, HEADERS, INVALID, NOT_FOUND, OTHER_KEYS, _decode, _matches,
                                  owner_credential)

PRESENCE = 'officer-presence.lock'
PREFIX = '/motet/owner/v1/stage/'
# What each read answers: exactly the fields today's decisions read (pinned by the tests against their readers).
AGENT_FIELDS = ('runtime', 'observed', 'sub', 'how', 'via', 'cwd', 'parent', 'soft')
READINESS_FIELDS = ('capability', 'reason', 'readiness_cause', 'supported_transport', 'mod_enrollment',
                    'instance_id', 'project', 'outside_room')
FALLBACKS = ('__claude_transport__', '__codex_transport__', '__antigravity_transport__')
CHAT_ID = re.compile(r'[acx]:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}')
SCALARS = (str, int, float, bool, type(None))
PROTOCOL = 1
ANSWER_LIMIT = 16 * 1024 * 1024
BODY_LIMIT, CHALLENGE_LIMIT = 256 * 1024, 1024
MAX_IDS = 4096
REQUEST_SECONDS = 1.0               # from the accepted connection until the whole body has been read
WAIT_STEP, WAIT_LOG, WAIT_LIMIT = 0.05, 10, 60
LOCKED = 'Another Motet is running; stop it before starting this build'
# Wording needed before the switch-on: no owner sentence exists for these yet (they cannot show while dormant).
WAITING = 'Motet is waiting for another program to release its presence lock.'
WITHHELD = 'Motet did not send a stage answer that was over its size limit or held an unexpected value.'
JSON = 'application/json'


def signed(credential, domain, port, *parts):
    """A stage signature, in its own domains: it can never stand for an owner-interface one, or the reverse."""
    return mac(credential.key, 'motet-stage-%s-v1' % domain, port, credential.ident, *parts)


def encode(value):
    return json.dumps(value, allow_nan=False, separators=(',', ':')).encode('utf-8')


def log_line(text):
    print(text, file=sys.stderr, flush=True)


def take_presence(directory, *, clock=time.monotonic, sleep=time.sleep, log=log_line):
    """Hold the presence lock before Motet binds: try every 50 ms, say so at 10 s, give the lock failure at 60 s.

    Its descriptor is not inherited by any child. Any error opening or locking it is the same failure."""
    try:
        fd = storage.open_lock_file(os.path.join(directory, PRESENCE))
    except OSError:
        raise OSError(LOCKED) from None
    try:
        started, said = clock(), False
        while True:
            try:
                if storage.try_lock(fd):
                    return fd
            except OSError:
                raise OSError(LOCKED) from None
            sleep(WAIT_STEP)
            waited = clock() - started
            if waited >= WAIT_LIMIT:            # a wake-up past the limit never tries again
                raise OSError(LOCKED)
            if waited >= WAIT_LOG and not said:
                log(WAITING)
                said = True
    except BaseException:
        storage.close_lock(fd)
        raise


def close(listener, lock, presence, *, stop_messaging):
    """The enabled start's way out, on every path: the listener, then messaging, then the lifetime lock, and the
    presence lock last of all. If stopping messaging fails, both locks stay held for the caller's final clean-up (or
    the system's), so the bridge reads "open, not answering" meanwhile."""
    if not callable(stop_messaging):
        raise TypeError('The enabled start must stop messaging before it lets the presence lock go.')
    try:
        if listener is not None:
            listener.server_close()
    finally:
        stop_messaging()
        try:
            storage.close_lock(lock)
        finally:
            storage.close_lock(presence)


class _Withheld(Exception):
    pass


class StageRoute:
    def __init__(self, state, port, agents, readiness, *, protocol=PROTOCOL,
                 clock=time.time, monotonic=time.monotonic, log=log_line):
        self.state, self.port, self.protocol = state, port, protocol
        self.reads = {'agents': (agents, AGENT_FIELDS), 'readiness': (readiness, READINESS_FIELDS)}
        self.boot = str(uuid4())                # this start's identity, in memory only
        self.clock, self.monotonic, self.log = clock, monotonic, log
        self._lock, self._nonces = threading.Lock(), {}
        self._credential = self._seen = None
        self.accepted, self.cut = weakref.WeakKeyDictionary(), 0

    def watch(self, listener):
        """Note when each connection is accepted, for the request deadline."""
        accept = listener.get_request

        def get_request():
            connection, address = accept()
            self.accepted[connection] = self.monotonic()
            return connection, address
        listener.get_request = get_request

    def credential(self):
        """Look at the file on every call; the cache serves only the very file it was filled from, untouched."""
        with self._lock:
            try:
                with storage.open_folder(os.path.join(self.state, 'duplum'), private=True) as folder:
                    fd = folder.open(CREDENTIAL, private=True, single_link=True, deny_writers=True)
                    try:
                        info = os.fstat(fd)             # the private open has refused a non-private file
                        # A mode change moves none of the others, and a fresh read refuses any mode but 0600.
                        seen = (storage.file_identity(fd)[:2], info.st_size, info.st_mtime_ns, info.st_mode)
                    finally:
                        os.close(fd)
                    if self._credential is None or seen != self._seen:
                        self._credential, self._seen = owner_credential(folder), seen
            except (OSError, ValueError):
                self._credential = self._seen = None
            return self._credential

    def forget(self):
        with self._lock:
            self._credential = self._seen = None

    def _authenticate(self, handler, raw, credential):
        challenge = getattr(handler, 'stage_challenge', None)
        handler.stage_challenge = None
        values = [handler.headers.get_all(name) or () for name in HEADERS]
        ident, stamp, nonce, boot, signature = (value[0] if len(value) == 1 else '' for value in values)
        if (challenge is None or challenge[0] != nonce or self.monotonic() >= challenge[1]
                or ident != credential.ident or boot != self.boot or not re.fullmatch(r'[0-9]{1,12}', stamp)
                or not _matches(signature, signed(credential, 'request', self.port, handler.path, stamp, nonce,
                                                  boot, digest(raw)))):
            return None
        with self._lock:
            now, ticks = self.clock(), self.monotonic()
            self._nonces = {used: until for used, until in self._nonces.items() if until > ticks}
            if abs(now - int(stamp)) > 30 or nonce in self._nonces or len(self._nonces) >= 4096:
                return None
            self._nonces[nonce] = ticks + 120
        return nonce

    def _rows(self, read, body):
        ids = body.get('ids') if type(body) is dict and set(body) == {'ids'} else None
        if (type(ids) is not list or len(ids) > MAX_IDS or len(set(map(str, ids))) != len(ids)
                or not all(type(item) is str and (CHAT_ID.fullmatch(item) or read == 'readiness'
                                                  and item in FALLBACKS) for item in ids)):
            return 400, {'error': INVALID}      # refused before any copy of the stage is taken
        provider, fields = self.reads[read]
        current = provider()
        rows = {}
        for item in ids:
            row = current.get(item) if isinstance(current, dict) else None
            if isinstance(row, dict):           # an ID with no row is simply absent, never a denial
                rows[item] = {key: row[key] for key in fields if key in row}
                if not all(type(value) in SCALARS for value in rows[item].values()):
                    raise _Withheld()           # these fields are scalars: anything else is not sent
        return 200, {'boot': self.boot, 'rows': rows}

    def _body(self, handler, length):
        """The whole body by the request deadline, or None (the connection is then closed with no answer)."""
        try:
            accepted = self.accepted.get(handler.connection)
        except TypeError:                       # not a real socket: counted from now
            accepted = None
        deadline = (self.monotonic() if accepted is None else accepted) + REQUEST_SECONDS
        raw = bytearray()
        while len(raw) < length:
            left = deadline - self.monotonic()
            if left <= 0:
                return None
            handler.connection.settimeout(left)
            try:
                part = handler.rfile.read1(length - len(raw))
            except OSError:
                return None
            if not part:
                return None
            raw.extend(part)
        return bytes(raw)

    def handle(self, handler):
        """The stage dispatch runs outside Motet's fault capture: a failed write here records nothing anywhere."""
        try:
            return self._handle(handler)
        except Exception:
            handler.close_connection = True
            return None

    def _handle(self, handler):
        def refuse(status, message):
            if status == 403:
                self.forget()
            handler.close_connection = True
            return handler.send(status, encode({'error': message}), JSON)

        def drop():
            handler.close_connection = True
            handler.request_body_rejected = True
            return None

        route = handler.path[len(PREFIX):] if handler.path.startswith(PREFIX) else ''
        if handler.command != 'POST' or route not in ('challenge',) + tuple(self.reads):
            return refuse(404, NOT_FOUND)
        headers = handler.headers
        limit = CHALLENGE_LIMIT if route == 'challenge' else BODY_LIMIT
        handler.request_body_limit = limit
        lengths = headers.get_all('Content-Length') or ()
        if (handler.client_address[0] != '127.0.0.1' or handler.server.server_address[:2] != ('127.0.0.1', self.port)
                or (headers.get_all('Host') or ()) != ['127.0.0.1:%d' % self.port]
                or any(headers.get_all(name) is not None for name in ('Origin', 'Transfer-Encoding', *OTHER_KEYS))):
            return refuse(403, AUTH)
        if len(lengths) != 1 or not re.fullmatch(r'[0-9]{1,10}', lengths[0]) or not 0 < int(lengths[0]) <= limit:
            return drop()                       # closed before any body is read
        raw = self._body(handler, int(lengths[0]))
        if raw is None:
            self.cut += 1
            return drop()
        credential = self.credential()
        if credential is None:
            return refuse(403, AUTH)
        if route == 'challenge':
            handler.stage_challenge = None
            try:
                body = _decode(raw)
            except ValueError:
                return refuse(400, INVALID)
            if (type(body) is not dict or set(body) != {'credential_id', 'nonce'}
                    or body['credential_id'] != credential.ident or type(body['nonce']) is not str
                    or not HEX.fullmatch(body['nonce']) or any(headers.get_all(name) is not None for name in HEADERS)):
                return refuse(403, AUTH)
            nonce = body['nonce']
            handler.stage_challenge = (nonce, self.monotonic() + 10)
            # No records origin: the credential binds the installation, and the handler never opens records.
            proof = signed(credential, 'server', self.port, nonce, self.boot, self.protocol)
            return handler.send(200, encode(dict(boot=self.boot, protocol=self.protocol, proof=proof)), JSON)
        nonce = self._authenticate(handler, raw, credential)
        if nonce is None:
            return refuse(403, AUTH)
        handler.close_connection = True
        try:
            status, answer = self._rows(route, _decode(raw))
            wire = encode(answer)
        except _Withheld:
            wire = None
        except (ValueError, TypeError):
            status, wire = 400, encode({'error': INVALID})
        if wire is None or len(wire) > ANSWER_LIMIT:
            self.log(WITHHELD)                  # no row, field or credential in it
            return None                         # no answer at all: the bridge reads it as not answering
        signature = signed(credential, 'response', self.port, self.boot, nonce, status, digest(wire))
        return handler.send(status, wire, JSON, extra=((HEADERS[-1], signature),))
