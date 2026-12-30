"""Claimed Antigravity delivery; only pinned native records can publish a reply."""
from contextlib import contextmanager, nullcontext
import hmac
import json
import math
import os
import re
import secrets
import sqlite3
import time

from duplum import antigravity
from duplum.delivery_records import DeliveryRecords
from duplum.host import RequestStorageError, REQUEST_LAYOUT_UNAVAILABLE
from duplum import peer_bridge
from duplum import private_storage

TRANSPORT = 'antigravity_messages'
OFF = 'Messaging is off in Antigravity'
LIMIT = 2097152
TABLE = 'antigravity_message_claims'
SCHEMA = 'CREATE TABLE antigravity_message_claims (id TEXT PRIMARY KEY, token TEXT NOT NULL, result TEXT)'

def schema(store):
    old = DeliveryRecords._borrowed(store.db).antigravity_claim_definition(TABLE)
    if (old is not None and old != ('table', SCHEMA)
            or DeliveryRecords._borrowed(store.db).antigravity_claim_shadow(TABLE)
            or DeliveryRecords._borrowed(store.db).antigravity_claim_triggers(TABLE)):
        raise ValueError('Antigravity claim storage is unavailable.')
    return old is not None


@contextmanager
def writer(store):
    with store.requests.writer() as proof:
        schema(store)
        yield proof


class Messages:
    def __init__(self, store, home, *, delivery_scope=None):
        if delivery_scope is not None and not callable(delivery_scope):
            raise ValueError('Antigravity delivery scope must be callable.')
        self._delivery_scope = nullcontext if delivery_scope is None else delivery_scope
        self.store, self.home = store, os.path.realpath(home)
        self.shared = None
        self.seen, self.key, self.owner_pins = 0, None, {}
        self._configured_key = None
        with writer(store) as proof:
            if not schema(store):
                DeliveryRecords._borrowed(store.db).create_antigravity_claims()
                if proof is not None:
                    proof.eligible = False
        self.configuration()

    def configuration(self):
        from duplum import antigravity_messages_install
        try:
            config = antigravity_messages_install.configuration(self.home)
        except (OSError, ValueError):
            config = None
        with self.store.lock:
            self._configured_key = config['key'] if config else None
        return config

    def status(self):
        with self.store.lock:
            return dict(installed=self._configured_key is not None,
                        ready=bool(self._configured_key and self._configured_key == self.key
                                   and 0 <= time.monotonic() - self.seen < 30))

    def authenticate(self, key):
        config = self.configuration()
        if not config or not isinstance(key, str) or not hmac.compare_digest(config['key'], key):
            raise peer_bridge.PeerError(403, 'Invalid Antigravity helper authorization.')
        self.key, self.seen = key, time.monotonic()

    def owner_target(self, agent, revision=None):
        from duplum.chat_directory import _hash
        if not isinstance(agent, str) or not agent.startswith('a:') or not antigravity.UUID.fullmatch(agent[2:]):
            raise peer_bridge.PeerError(400, 'Select an exact Antigravity chat.')
        path = os.path.join(antigravity.roots(self.home)[0], 'brain', agent[2:], *antigravity.TRANSCRIPT)
        meta = antigravity.messaging_metadata(path, self.home)
        if not meta or meta.get('reason'):
            raise peer_bridge.PeerError(409, meta.get('reason') or 'The Antigravity chat could not be verified.')
        identity = {key: meta[key] for key in ('path', 'device', 'inode', 'project_id')}
        pin = _hash(['antigravity', agent[2:], meta['project'], identity])
        if revision is not None and revision != pin:
            raise peer_bridge.PeerError(409, 'The selected Antigravity chat changed; nothing was sent.')
        target = dict(agent_id=agent, native_id=agent[2:], provider='antigravity', name=meta['name'],
                      identity=identity, identity_revision=pin, project=meta['project'], capability='reachable')
        self.target(target)
        self.owner_pins[agent] = pin
        return target

    def target(self, target):
        if self.store.worker_failed:
            raise peer_bridge.PeerError(503, "Motet's delivery worker isn't running.")
        if not self.status()['ready']:
            raise peer_bridge.PeerError(409, OFF)
        path = target['identity']['path']
        meta = antigravity.messaging_metadata(path, self.home)
        identity = {key: meta.get(key) for key in ('path', 'device', 'inode', 'project_id')}
        if meta.get('reason') or identity != target['identity'] or meta.get('project') != target['project']:
            raise peer_bridge.PeerError(409, 'The selected Antigravity chat changed; nothing was sent.')
        return dict(runtime='antigravity', transport=TRANSPORT, path=path,
                    device=meta['device'], inode=meta['inode'], ag_identity=target['identity'])

    def _rows(self):
        return [r for r in self.store.requests.rows() if r.get('transport') == TRANSPORT]

    @staticmethod
    def _stamp(info):
        return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns

    def _quiet(self, row):
        revision = row.get('identity_revision') or row.get('directory_revision')
        if row.get('origin') == 'peer':
            self.shared.ensure_directory()
            directory = self.shared.directory
            if directory is None:
                return None
            target = directory.resolve(row['agent'], revision)
        else:
            target = self.owner_target(row['agent'], revision)
        self.target(target)
        fd = private_storage.open_no_links(row['path'], single_link=True)
        try:
            info = os.fstat(fd)
            meta = antigravity.messaging_metadata(row['path'], self.home)
            if meta.get('idle') is not True or time.time() - info.st_mtime < 10:
                os.close(fd); return None
            return fd, self._stamp(info)
        except BaseException:
            os.close(fd); raise

    def poll(self):
        from duplum.chat_directory import DirectoryError
        self.tick()
        with self._delivery_scope(), self.store.lock:
            pending = sorted(self._rows(), key=lambda r: (r['created'], r['request_id']))
        for row in pending:
            if row.get('launched') or row['state'] != 'sending':
                continue
            try:
                quiet = self._quiet(row)
            except (DirectoryError, peer_bridge.PeerError, OSError, ValueError):
                continue
            if quiet is None:
                continue
            fd, stamp = quiet
            try:
                with self._delivery_scope(), writer(self.store) as proof:
                    current = next((r for r in self._rows() if r['request_id'] == row['request_id']), None)
                    if current != row or any(r['agent'] == row['agent'] and r.get('launched') and not r.get('settled')
                            and r['state'] != 'expired' and not r.get('tracking_stopped') for r in self._rows()):
                        continue
                    # The lock wait may have admitted native writing or a replacement.
                    fresh = private_storage.open_no_links(row['path'], single_link=True)
                    try:
                        unchanged = stamp == self._stamp(os.fstat(fd)) == self._stamp(os.fstat(fresh))
                    finally:
                        os.close(fresh)
                    meta = antigravity.messaging_metadata(row['path'], self.home)
                    identity = {key: meta.get(key) for key in ('path', 'device', 'inode', 'project_id')}
                    if (not unchanged or meta.get('idle') is not True or meta.get('reason')
                            or identity != row.get('ag_identity') or meta.get('project') != row['target_project']):
                        continue
                    if time.time() >= row['created'] + 900:
                        row.update(state='failed', error='The message expired before delivery.', execution_outcome='dropped')
                        self.store.requests.save(row, commit=False, ordinary_proof=proof); continue
                    if self.store.requests.mode == 'split':
                        raise RequestStorageError(REQUEST_LAYOUT_UNAVAILABLE)
                    if row.get('origin') == 'peer':
                        ledger = DeliveryRecords._borrowed(self.store.db).antigravity_peer_claim(row['request_id'])
                        if not ledger or ledger[1] is not None:
                            continue
                        peer_bridge.service_credential(self.store.db, ledger[0])
                        DeliveryRecords._borrowed(self.store.db).antigravity_launch(time.time(), row['request_id'])
                    token = secrets.token_hex(32)
                    row.update(launched=True, state='queued', cursor=stamp[2],
                               ag_bound=None, ag_answer=None, bound_turn='')
                    DeliveryRecords._borrowed(self.store.db).antigravity_insert_claim(row['request_id'], token)
                    for older in self._rows():
                        if (older['agent'] == row['agent'] and older['request_id'] != row['request_id']
                                and older['created'] <= row['created'] and older['state'] == 'expired'
                                and not older.get('tracking_stopped') and not older.get('settled')):
                            older.update(tracking_stopped=True,
                                         error='A newer message was delivered; any later answer stays in the chat.')
                            self.store.requests.save(older, commit=False, ordinary_proof=proof)
                    self.store.requests.save(row, commit=False, ordinary_proof=proof)
                return dict(request_id=row['request_id'], chat_id=row['agent'][2:], envelope=row['envelope'], token=token)
            except (DirectoryError, peer_bridge.PeerError, OSError, ValueError):
                continue
            finally:
                os.close(fd)
        return None

    def report(self, request_id, token, result):
        if result not in ('accepted', 'failed', 'unknown'):
            raise peer_bridge.PeerError(400, 'Invalid Antigravity delivery result.')
        with self._delivery_scope(), writer(self.store) as proof:
            saved = DeliveryRecords._borrowed(self.store.db).antigravity_claim_result(request_id)
            if not saved or not isinstance(token, str) or not hmac.compare_digest(saved[0], token):
                raise peer_bridge.PeerError(403, 'Unknown Antigravity delivery claim.')
            if saved[1] is not None:
                if saved[1] != result:
                    raise peer_bridge.PeerError(409, 'The delivery result was already recorded.')
                return
            row = next((r for r in self._rows() if r['request_id'] == request_id), None)
            if row is None:
                raise peer_bridge.PeerError(409, 'The delivery is no longer retained.')
            if self.store.requests.mode == 'split':
                raise RequestStorageError(REQUEST_LAYOUT_UNAVAILABLE)
            DeliveryRecords._borrowed(self.store.db).antigravity_record_result(result, request_id)
            if not row.get('settled') and not row.get('tracking_stopped'):
                if result == 'failed':
                    row.update(state='failed', execution_outcome='dropped', settled=True,
                               error='Antigravity could not start the delivery; nothing was sent.')
                elif result == 'unknown':
                    row.update(state='unknown', error='Delivery could not be confirmed. Motet will not resend.')
                self.store.requests.save(row, commit=False, ordinary_proof=proof)

    @staticmethod
    def _withhold(row, reason):
        row.update(state='unknown', reply='', capture_disposition='withheld', tracking_stopped=True,
                   error=reason + ' The reply requires recovery.')

    def capture(self, row):
        original = dict(row)
        with self._delivery_scope(), self.store.lock:
            other_markers = {'WATCH_REPLY ' + other['request_id'] for other in self._rows()
                if other['request_id'] != row['request_id'] and other['agent'] == row['agent']
                and other.get('launched') and other.get('ag_identity') == row.get('ag_identity')
                and other.get('target_project') == row['target_project']
                and time.time() - other['created'] <= peer_bridge.RETENTION}
        fd = private_storage.open_no_links(row['path'], single_link=True)
        with os.fdopen(fd, 'rb') as source:
            before = os.fstat(source.fileno())
            if (before.st_dev, before.st_ino) != (row['device'], row['inode']) or before.st_size < row['cursor']:
                self._withhold(row, 'The Antigravity transcript changed.'); return
            source.seek(row['cursor']); raw = source.read(LIMIT + 1)
            more = len(raw) > LIMIT
            raw = raw[:LIMIT]
            complete = raw.rfind(b'\n') + 1
            if more and not complete:
                self._withhold(row, 'The Antigravity step exceeds the capture bound.'); return
            for line in raw[:complete].splitlines():
                step = json.loads(line)
                if not isinstance(step, dict):
                    self._withhold(row, 'The Antigravity step could not be verified.'); return
                index, kind, content = step.get('step_index'), step.get('type'), step.get('content')
                if type(index) is not int or not 0 <= index <= 9007199254740991:
                    self._withhold(row, 'The Antigravity step could not be verified.'); return
                if row.get('ag_bound') is None:
                    if kind == 'SYSTEM_MESSAGE' and step.get('source') == 'SYSTEM' and isinstance(content, str):
                        start = content.find('\n<SYSTEM_MESSAGE>\n[Message] ')
                        prefix, separator, body = content[start:].partition(' content=') if start >= 0 else ('', '', '')
                        if separator and body.endswith('\n</SYSTEM_MESSAGE>') and body[:-len('\n</SYSTEM_MESSAGE>')] == row['envelope']:
                            from datetime import datetime
                            if not isinstance(step.get('created_at'), str):
                                self._withhold(row, 'The Antigravity step time could not be verified.'); return
                            created = datetime.fromisoformat(step['created_at'].replace('Z', '+00:00'))
                            stamp = created.timestamp()
                            if created.tzinfo is None or not math.isfinite(stamp) or stamp <= 0:
                                self._withhold(row, 'The Antigravity step time could not be verified.'); return
                            row.update(ag_bound=index, bound_turn='step:' + str(index), ag_bound_at=stamp)
                            if row['state'] != 'expired':
                                row['state'] = 'awaiting_reply'
                    continue
                if index <= row['ag_bound']:
                    continue
                if kind == 'USER_INPUT':
                    self._withhold(row, 'Other input was mixed with this delivery.'); return
                if (kind == 'PLANNER_RESPONSE' and step.get('source') == 'MODEL' and isinstance(step.get('truncated_fields'), list)
                        and 'content' in step['truncated_fields']):
                    self._withhold(row, 'The Antigravity answer was truncated.'); return
                if kind == 'PLANNER_RESPONSE' and step.get('source') == 'MODEL' and step.get('status') == 'DONE' and isinstance(content, str):
                    markers = [line for line in content.splitlines()
                               if line.startswith('WATCH_REPLY') and line not in other_markers]
                    if markers and markers != ['WATCH_REPLY ' + row['request_id']]:
                        self._withhold(row, 'The Antigravity reply marker did not match.'); return
                    if markers:
                        answer = re.sub(r'^WATCH_REPLY \S+[ \t]*\n?', '', content, flags=re.M).strip()
                        if not answer or len(answer) > 16000 or '\x00' in answer:
                            self._withhold(row, 'The Antigravity answer could not be captured.'); return
                        row['ag_answer'] = answer
            meta = antigravity.messaging_metadata(row['path'], self.home)
            after = os.fstat(source.fileno())
            if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns):
                row.clear(); row.update(original); return
            identity = {key: meta.get(key) for key in ('path', 'device', 'inode', 'project_id')}
            if meta.get('reason') or identity != row.get('ag_identity') or meta.get('project') != row['target_project']:
                self._withhold(row, 'The Antigravity chat identity changed.'); return
            row['cursor'] += complete
            if (row.get('ag_answer') and meta.get('idle') is True and meta.get('last_modified') is not None
                    and meta['last_modified'] > row['ag_bound_at'] and not more and complete == len(raw)):
                row.update(state='answered', reply=row['ag_answer'], error='', settled=True,
                           execution_outcome='completed', capture_disposition='captured')

    def tick(self):
        with self._delivery_scope(), self.store.lock:
            rows = self._rows()
        for row in rows:
            if time.time() - row['created'] > peer_bridge.RETENTION:
                continue  # The ordinary ledger retention/pruning path owns old rows.
            if not row.get('launched') and row.get('state') == 'sending' and time.time() >= row['created'] + 900:
                with self._delivery_scope(), self.store.lock:
                    current = next((r for r in self._rows() if r['request_id'] == row['request_id']), None)
                    if current == row and not current.get('launched'):
                        row.update(state='failed', error='The message expired before delivery.', execution_outcome='dropped')
                        self.store.requests.save(row)
                continue
            if not row.get('launched') or row.get('settled') or row.get('tracking_stopped'):
                continue
            original = dict(row)
            try:
                self.capture(row)
            except (OSError, ValueError, KeyError, TypeError, RecursionError, OverflowError):
                self._withhold(row, 'The Antigravity record could not be read safely.')
            if (time.time() >= row['created'] + 900 and row['state'] != 'answered'
                    and not row.get('tracking_stopped')):
                row.update(state='expired', error='No matching reply yet. Motet will keep checking without resending.')
            with self._delivery_scope(), self.store.lock:
                current = next((r for r in self._rows() if r['request_id'] == row['request_id']), None)
                if current == original:
                    self.store.requests.save(row)


def handle_http(handler, service):
    try:
        handler.connection.settimeout(5)
        headers = handler.headers
        if (headers.get_all('Host') != ['127.0.0.1:' + str(handler.server.server_address[1])]
                or headers.get('Origin') is not None or headers.get('Transfer-Encoding') is not None
                or len(headers.get_all('Authorization') or []) != 1):
            raise peer_bridge.PeerError(403, 'Invalid Antigravity helper request.')
        authorization = headers['Authorization']
        if not authorization.startswith('Bearer '):
            raise peer_bridge.PeerError(403, 'Invalid Antigravity helper authorization.')
        service.authenticate(authorization[len('Bearer '):])
        length = headers.get_all('Content-Length') or []
        if len(length) != 1 or not length[0].isdigit() or not 0 < int(length[0]) <= 1024:
            raise peer_bridge.PeerError(400, 'Invalid Antigravity helper body.')
        from duplum.peer_inbox import strict_json
        body = strict_json(handler.rfile.read(int(length[0])))
        if handler.path == '/antigravity-messages/poll' and body == {}:
            result = {'claim': service.poll()}
        elif handler.path == '/antigravity-messages/report' and isinstance(body, dict) and set(body) == {'request_id', 'token', 'result'}:
            service.report(**body); result = {'ok': True}
        else:
            raise peer_bridge.PeerError(400, 'Invalid Antigravity helper route.')
        return handler.send(200, json.dumps(result).encode(), 'application/json')
    except peer_bridge.PeerError as error:
        return handler.send(error.status, json.dumps({'error': str(error)}).encode(), 'application/json')
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error):
        return handler.send(503, b'{"error":"Antigravity messaging unavailable."}', 'application/json')
