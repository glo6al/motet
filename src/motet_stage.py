"""Dormant: Motet's answers to the bridge's reads of its stage, and its presence lock (D1.2, cut A).

Nothing in daily use enables either; only ``server.prepare_server(stage_route=True)`` does. The route answers the
owner credential's holder, over loopback, with a signed copy of the rows it names. It decides nothing, writes
nothing, opens no records file and takes the stage lock only inside the provider it is given.
"""
import json
import os
import re
import threading
import time
from uuid import uuid4

import private_storage as storage
from duplum.peer_bridge import HEX, digest, mac
from duplum.service_owner import AUTH, HEADERS, INVALID, NOT_FOUND, OTHER_KEYS, _decode, _matches, owner_credential

PRESENCE = 'officer-presence.lock'
PREFIX = '/motet/owner/v1/stage/'
# What each read answers: exactly the fields today's decisions read (pinned by the tests against their readers).
AGENT_FIELDS = ('runtime', 'observed', 'sub', 'how', 'via', 'cwd', 'parent', 'soft')
READINESS_FIELDS = ('capability', 'reason', 'readiness_cause', 'supported_transport', 'mod_enrollment',
                    'instance_id', 'project', 'outside_room')
PROTOCOL = 1
ANSWER_LIMIT = 16 * 1024 * 1024
BODY_LIMIT = 256 * 1024
MAX_IDS = 4096
WAIT_STEP, WAIT_LOG, WAIT_LIMIT = 0.05, 10, 60
LOCKED = 'Another Motet is running; stop it before starting this build'
# Wording needed before the switch-on: no owner sentence exists for this wait yet (it cannot show while dormant).
WAITING = 'Motet is waiting for another program to release its presence lock.'
JSON = 'application/json'


def signed(credential, domain, port, *parts):
    """A stage signature, in its own domains: it can never stand for an owner-interface one, or the reverse."""
    return mac(credential.key, 'motet-stage-%s-v1' % domain, port, credential.ident, *parts)


def encode(value):
    return json.dumps(value, allow_nan=False, separators=(',', ':')).encode('utf-8')


def take_presence(directory, *, clock=time.monotonic, sleep=time.sleep, log=print):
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
            waited = clock() - started
            if waited >= WAIT_LIMIT:
                raise OSError(LOCKED)
            if waited >= WAIT_LOG and not said:
                log(WAITING, flush=True)
                said = True
            sleep(WAIT_STEP)
    except BaseException:
        storage.close_lock(fd)
        raise


def close(listener, lock, presence):
    """The enabled start's way out: the listener, then the lifetime lock, and the presence lock last of all."""
    try:
        listener.server_close()
    finally:
        try:
            storage.close_lock(lock)
        finally:
            storage.close_lock(presence)


class StageRoute:
    def __init__(self, state, port, origin, agents, readiness, *, protocol=PROTOCOL,
                 clock=time.time, monotonic=time.monotonic):
        self.state, self.port, self.origin, self.protocol = state, port, origin, protocol
        self.reads = {'agents': (agents, AGENT_FIELDS), 'readiness': (readiness, READINESS_FIELDS)}
        self.boot = str(uuid4())                # this start's identity, in memory only
        self.clock, self.monotonic = clock, monotonic
        self._lock, self._nonces, self._credential = threading.Lock(), {}, None

    def credential(self):
        """The owner credential, read again after every failed proof, so a re-pointed one needs no restart."""
        with self._lock:
            if self._credential is None:
                try:
                    with storage.open_folder(os.path.join(self.state, 'duplum'), private=True) as folder:
                        self._credential = owner_credential(folder)
                except (OSError, ValueError):
                    pass
            return self._credential

    def forget(self):
        with self._lock:
            self._credential = None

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
        if (type(body) is not dict or set(body) != {'ids'} or type(body['ids']) is not list
                or len(body['ids']) > MAX_IDS
                or not all(type(item) is str and 0 < len(item) <= 256 for item in body['ids'])):
            return 400, {'error': INVALID}
        provider, fields = self.reads[read]
        current = provider()
        rows = {}
        for item in dict.fromkeys(body['ids']):
            row = current.get(item) if isinstance(current, dict) else None
            if isinstance(row, dict):           # an ID with no row is simply absent, never a denial
                rows[item] = {key: row[key] for key in fields if key in row}
        return 200, {'boot': self.boot, 'rows': rows}

    def handle(self, handler):
        def refuse(status, message):
            if status == 403:
                self.forget()
            handler.close_connection = True
            return handler.send(status, encode({'error': message}), JSON)

        route = handler.path[len(PREFIX):] if handler.path.startswith(PREFIX) else ''
        if handler.command != 'POST' or route not in ('challenge',) + tuple(self.reads):
            return refuse(404, NOT_FOUND)
        headers = handler.headers
        handler.connection.settimeout(10)
        handler.request_body_limit = 1024 if route == 'challenge' else BODY_LIMIT
        lengths = headers.get_all('Content-Length') or ()
        if (handler.client_address[0] != '127.0.0.1' or handler.server.server_address[:2] != ('127.0.0.1', self.port)
                or (headers.get_all('Host') or ()) != ['127.0.0.1:%d' % self.port]
                or any(headers.get_all(name) is not None for name in ('Origin', 'Transfer-Encoding', *OTHER_KEYS))):
            return refuse(403, AUTH)
        if len(lengths) != 1 or not re.fullmatch(r'[0-9]{1,10}', lengths[0]):
            return refuse(400, INVALID)
        if not 0 < int(lengths[0]) <= handler.request_body_limit:
            handler.request_body_rejected = True
            return refuse(413, INVALID)
        try:
            raw = handler.rfile.read(int(lengths[0]))
        except OSError:
            return refuse(400, INVALID)
        if len(raw) != int(lengths[0]):
            return refuse(400, INVALID)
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
            proof = signed(credential, 'server', self.port, nonce, self.boot, self.origin, self.protocol)
            return handler.send(200, encode(dict(boot=self.boot, origin=self.origin, protocol=self.protocol,
                                                 proof=proof)), JSON)
        nonce = self._authenticate(handler, raw, credential)
        if nonce is None:
            return refuse(403, AUTH)
        handler.close_connection = True
        try:
            status, answer = self._rows(route, _decode(raw))
            wire = encode(answer)
        except (ValueError, TypeError):
            status, wire = 400, encode({'error': INVALID})
        if len(wire) > ANSWER_LIMIT:
            return None                         # no answer at all: the bridge reads it as not answering
        signature = signed(credential, 'response', self.port, self.boot, nonce, status, digest(wire))
        return handler.send(status, wire, JSON, extra=((HEADERS[-1], signature),))
