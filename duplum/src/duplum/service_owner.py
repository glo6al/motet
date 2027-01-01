"""Dormant owner-only transport for explicitly composed Duplum listeners."""
from dataclasses import dataclass, field
import hmac
import json
import os
import re
import secrets
import stat
from threading import Lock
import time
from uuid import uuid4

from duplum import private_storage as storage
from duplum.peer_bridge import HEX, MAX_SHARED_RPC, digest, is_uuid, mac
from duplum.peer_inbox import strict_json
from duplum.service_config import RELEASE_VERSION


CREDENTIAL = 'owner-credential.json'
PREFIX = '/duplum/owner/v1/'
AUTH = 'Duplum did not recognise this request. Nothing was changed.'
INVALID = 'Duplum did not understand this request. Nothing was changed.'
INCOMPATIBLE = 'This program and Duplum are on different versions. Nothing was changed.'
NOT_READY = 'Duplum is starting or stopping, so nothing was changed. Try again in a minute.'
NOT_FOUND = 'Not found.'
HEADERS = ('X-Duplum-Owner', 'X-Duplum-Time', 'X-Duplum-Nonce', 'X-Duplum-Run', 'X-Duplum-Signature')
OTHER_KEYS = ('Authorization', 'X-Watch-Bridge', 'X-Watch-Endpoint', 'X-Live-Room-Key')
REPLY_LIMIT = 278528 + len(b'{"result":}')  # Owner record pages plus their wire envelope.
STATUS_FIELDS = {'release', 'ready', 'state', 'format', 'min_reader', 'records', 'origin', 'protocol', 'boot', 'host'}
HOST_STATES = (None, 'not_answering')   # a lasting "Motet is not answering"; None until the switch-on
RECORD_FIELDS = {'state', 'origin_match', 'origin', 'reader', 'host_reader', 'duplum_reader'}


class OwnerUnavailable(OSError):
    pass


class OwnerIncompatible(ValueError):
    pass


@dataclass(frozen=True)
class Credential:
    ident: str
    key: str = field(repr=False)


def _encode(value):
    return json.dumps(value, allow_nan=False, separators=(',', ':')).encode('ascii')


def _decode(raw):
    value = strict_json(raw.decode('utf-8'))
    _encode(value)  # Reject nonfinite JSON numbers, including inside RPC arguments.
    return value


def _load_credential(folder):
    with os.fdopen(folder.open(CREDENTIAL, private=True, single_link=True, deny_writers=True), 'rb') as source:
        if not storage.WIN and stat.S_IMODE(os.fstat(source.fileno()).st_mode) != 0o600:
            raise OwnerUnavailable()
        raw = source.read(1025)
    value = _decode(raw)
    if (len(raw) > 1024 or type(value) is not dict or set(value) != {'version', 'id', 'key'}
            or type(value['version']) is not int or value['version'] != 1 or not is_uuid(value['id'])
            or type(value['key']) is not str or not HEX.fullmatch(value['key'])):
        raise OwnerUnavailable()
    return Credential(value['id'], value['key'])


def owner_credential(folder, *, create=False):
    """Read through an already-held private folder. Only first start may publish a key."""
    try:
        try:
            return _load_credential(folder)
        except FileNotFoundError:
            if not create:
                raise
        payload = _encode({'version': 1, 'id': str(uuid4()), 'key': secrets.token_hex(32)})
        fd, temporary = storage.create_temp(folder, '.owner-credential-')
        with os.fdopen(fd, 'wb') as destination:
            identity = storage.file_identity(fd)[:2]
            try:
                destination.write(payload)
                destination.flush()
                storage.sync_file(fd)
                destination.close()
                storage.publish_no_replace(folder, temporary, folder, CREDENTIAL)
                folder.sync()
            except FileExistsError:
                pass  # A writer that won publication supplies the only durable key.
            finally:
                destination.close()
                folder.remove(temporary, lambda other: storage.file_identity(other)[:2] == identity)
        return _load_credential(folder)
    except (OSError, ValueError):
        raise OwnerUnavailable() from None


def _one(headers, name):
    values = headers.get_all(name) or ()
    return values[0] if len(values) == 1 else ''


def _signed(credential, domain, port, *parts):
    return mac(credential.key, f'duplum-owner-{domain}-v1', port, credential.ident, *parts)


def _matches(signature, expected):
    return bool(HEX.fullmatch(signature)) and hmac.compare_digest(signature, expected)


class OwnerChannel:
    def __init__(self, credential, port, origin, status, ready, operations=None, *, protocol=1,
                 clock=time.time, monotonic=time.monotonic, stop=None):
        self.credential, self.port, self.origin, self.protocol = credential, port, origin, protocol
        self.status, self.ready, self.boot = status, ready, str(uuid4())
        self.operations = dict(operations or {})
        self.stop = stop
        self.clock, self.monotonic = clock, monotonic
        self._lock, self._nonces = Lock(), {}

    @property
    def stop_requested(self):
        return self.stop is not None and self.stop.requested.is_set()

    def _authenticate(self, handler, raw):
        challenge = getattr(handler, 'owner_challenge', None)
        handler.owner_challenge = None
        ident, stamp, nonce, boot, signature = (_one(handler.headers, name) for name in HEADERS)
        if (challenge is None or challenge[0] != nonce or self.monotonic() >= challenge[1]
                or ident != self.credential.ident or boot != self.boot or not re.fullmatch(r'[0-9]{1,12}', stamp)
                or not _matches(signature, _signed(self.credential, 'request', self.port, 'POST', handler.path,
                                                   stamp, nonce, boot, digest(raw)))):
            return None
        with self._lock:
            now, ticks = self.clock(), self.monotonic()
            self._nonces = {used: deadline for used, deadline in self._nonces.items() if deadline > ticks}
            if abs(now - int(stamp)) > 30 or nonce in self._nonces or len(self._nonces) >= 4096:
                return None
            self._nonces[nonce] = ticks + 120
        return nonce

    def _dispatch(self, route, body):
        fields = {'origin', 'protocol'}
        if route == 'rpc':
            fields.update(('method', 'params'))
        if (type(body) is not dict or set(body) != fields or type(body['origin']) is not int
                or type(body['protocol']) is not int):
            return 400, {'error': INVALID}
        if (body['origin'], body['protocol']) != (self.origin, self.protocol):
            return 409, {'error': INCOMPATIBLE}
        if route == 'status':
            status = dict(self.status(), origin=self.origin, protocol=self.protocol, boot=self.boot)
            if self.stop_requested and status['state'] != 'failed':
                status.update(ready=False, state='stopping')
            return 200, {'result': status}
        method, params = body['method'], body['params']
        if method == 'service.stop':
            if self.stop is None or type(params) is not dict or params:
                return 400, {'error': INVALID}
            self.stop.requested.set()
            return 200, {'result': {'accepted': True}}
        if type(method) is not str or type(params) is not dict or method not in self.operations:
            return 400, {'error': INVALID}
        if self.stop_requested or not self.ready():
            return 503, {'error': NOT_READY}
        return 200, {'result': self.operations[method](params)}

    def handle(self, handler):
        def refuse(status, message):
            handler.close_connection = True
            return handler.send(status, _encode({'error': message}))

        route = handler.path.removeprefix(PREFIX)
        if handler.command != 'POST' or handler.path != PREFIX + route or route not in ('challenge', 'status', 'rpc'):
            return refuse(404, NOT_FOUND)
        headers = handler.headers
        handler.connection.settimeout(10)
        handler.request_body_limit = 1024 if route == 'challenge' else MAX_SHARED_RPC
        length = _one(headers, 'Content-Length')
        if (handler.server.server_address != ('127.0.0.1', self.port) or _one(headers, 'Host') != f'127.0.0.1:{self.port}'
                or any(headers.get_all(name) is not None for name in ('Origin', 'Transfer-Encoding', *OTHER_KEYS))):
            return refuse(403, AUTH)
        if not re.fullmatch(r'[0-9]{1,10}', length):
            return refuse(400, INVALID)
        if not 0 < int(length) <= handler.request_body_limit:
            handler.request_body_rejected = True
            return refuse(413, INVALID)
        try:
            raw = handler.rfile.read(int(length))
        except OSError:
            return refuse(400, INVALID)
        if len(raw) != int(length):
            return refuse(400, INVALID)
        if route == 'challenge':
            handler.owner_challenge = None
            try:
                body = _decode(raw)
            except ValueError:
                return refuse(400, INVALID)
            if (type(body) is not dict or set(body) != {'credential_id', 'nonce'}
                    or body['credential_id'] != self.credential.ident or type(body['nonce']) is not str
                    or not HEX.fullmatch(body['nonce']) or any(headers.get_all(name) is not None for name in HEADERS)):
                return refuse(403, AUTH)
            nonce = body['nonce']
            handler.owner_challenge = (nonce, self.monotonic() + 10)
            proof = _signed(self.credential, 'server', self.port, nonce, self.boot, self.origin, self.protocol)
            return handler.send(200, _encode(dict(boot=self.boot, origin=self.origin, protocol=self.protocol, proof=proof)))
        nonce = self._authenticate(handler, raw)
        if nonce is None:
            return refuse(403, AUTH)
        try:
            body = _decode(raw)
        except ValueError:
            status, response = 400, {'error': INVALID}
        else:
            status, response = self._dispatch(route, body)
        wire = _encode(response)
        if len(wire) > REPLY_LIMIT:
            handler.close_connection = True
            return  # An ambiguous RPC outcome must not become a false refusal.
        signature = _signed(self.credential, 'response', self.port, self.boot, nonce, status, digest(wire))
        handler.close_connection = True
        stopping = status == 200 and route == 'rpc' and body['method'] == 'service.stop'
        try:
            handler.send(status, wire, extra=((HEADERS[-1], signature),))
            if stopping:
                handler.wfile.flush()
        finally:
            if stopping:
                self.stop.acknowledged.set()


class OwnerClient:
    """Verify status over a caller-provided connection; no production connector yet."""

    def __init__(self, credential, port, origin, connect, *, protocol=1, format_version, reader, clock=time.time):
        self.credential, self.port, self.origin, self.protocol = credential, port, origin, protocol
        self.connect, self.format_version, self.reader, self.clock = connect, format_version, reader, clock

    def _call(self, exchange, nonce, operation, payload):
        ident, port = self.credential.ident, self.port
        status, raw, _ = exchange(PREFIX + 'challenge', _encode({'credential_id': ident, 'nonce': nonce}), {})
        if status != 200 or len(raw) > 1024:
            raise OwnerUnavailable()
        proof = _decode(raw)
        if (type(proof) is not dict or set(proof) != {'boot', 'origin', 'protocol', 'proof'} or not is_uuid(proof['boot'])
                or type(proof['origin']) is not int or type(proof['protocol']) is not int
                or type(proof['proof']) is not str or not _matches(proof['proof'], _signed(
                    self.credential, 'server', port, nonce, proof['boot'], proof['origin'], proof['protocol']))):
            raise OwnerUnavailable()
        if operation == 'rpc' and (proof['origin'], proof['protocol']) != (self.origin, self.protocol):
            raise OwnerIncompatible(INCOMPATIBLE)
        boot, route, stamp = proof['boot'], PREFIX + operation, str(int(self.clock()))
        body = _encode(dict(payload, origin=self.origin, protocol=self.protocol))
        signature = _signed(self.credential, 'request', port, 'POST', route, stamp, nonce, boot, digest(body))
        status, raw, headers = exchange(route, body, dict(zip(HEADERS, (ident, stamp, nonce, boot, signature))))
        if len(raw) > REPLY_LIMIT or not _matches(_one(headers, HEADERS[-1]), _signed(
                self.credential, 'response', port, boot, nonce, status, digest(raw))):
            raise OwnerUnavailable()
        value = _decode(raw)
        if status == 409 and value == {'error': INCOMPATIBLE}:
            raise OwnerIncompatible(INCOMPATIBLE)
        if status != 200 or type(value) is not dict or set(value) != {'result'}:
            raise OwnerUnavailable()
        return boot, value['result']

    def _request(self, operation, payload):
        try:
            with self.connect() as exchange:
                return self._call(exchange, secrets.token_hex(32), operation, payload)
        except OwnerIncompatible:
            raise
        except (OSError, ValueError, TypeError):
            raise OwnerUnavailable() from None

    def request_stop(self):
        """A verified acknowledgement confirms the request, not service exit."""
        _, result = self._request('rpc', {'method': 'service.stop', 'params': {}})
        if type(result) is not dict or set(result) != {'accepted'} or result['accepted'] is not True:
            raise OwnerUnavailable()
        return True

    def status(self):
        boot, result = self._request('status', {})
        if (type(result) is not dict or set(result) != STATUS_FIELDS or type(result['ready']) is not bool
                or type(result['origin']) is not int or type(result['protocol']) is not int
                or type(result['format']) is not int or type(result['min_reader']) is not int
                or not 1 <= result['min_reader'] <= 255 or type(result['records']) is not dict
                or type(result['release']) is not str or not RELEASE_VERSION.fullmatch(result['release'])
                or result['state'] not in ('starting', 'ready', 'stopping', 'failed')
                or result['ready'] != (result['state'] == 'ready') or result['host'] not in HOST_STATES):
            raise OwnerUnavailable()
        if ((result['origin'], result['protocol'], result['boot'], result['format'])
                != (self.origin, self.protocol, boot, self.format_version) or result['min_reader'] > self.reader):
            raise OwnerIncompatible(INCOMPATIBLE)
        records = result['records']
        if (set(records) != RECORD_FIELDS or records['state'] != 'split' or type(records['origin']) is not int
                or records['origin'] != self.origin or records['origin_match'] is not None
                or records['host_reader'] is not None or type(records['reader']) is not int
                or type(records['duplum_reader']) is not int or records['duplum_reader'] != result['min_reader']
                or records['reader'] < records['duplum_reader']):
            raise OwnerUnavailable()
        return result
