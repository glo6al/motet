"""Owner-page authentication, notices and application opening; bridge policy stays separate."""
from room_auth import header_key
import json
import math
import re
import socket
import sqlite3
import time
import urllib.parse

import peer_admin as admin
import peer_bridge
from duplum.storage_views import _crossing_scope


def waiting_public(items, store=None):
    import officer_wake
    out = []
    for item in items:
        row = dict(item_id=item['item_id'], provider='codex', name=item['name'],
                   accepted_at=item['accepted_at'], can_open=item['can_open'])
        notice = officer_wake.owner_warning(store, dict(request_id=item['transport_id'], agent=item['agent'], name=item['name'])) if store is not None else ''
        if notice:
            row['open_notice'] = notice
        out.append(row)
    return out


def held(store, data):
    out = admin.held_state(store.bridge_host, data)
    out['waiting'] = admin._waiting_public(out['waiting'], store)
    return out


def waiting(store, data):
    out = admin.waiting_state(store.bridge_host, data)
    out['waiting'] = admin._waiting_public(out['waiting'], store)
    return out


def protected_record(store, transport_id):
    """Read protected delivery content through the stable bridge endpoint."""
    return admin.record(store.bridge_host, transport_id)


def caught_up(store, row, name):
    return admin.caught_up(store, row, name, store._consume, admin._pinned_log)


def release_overdue(store, now=None):
    return admin.release_due(store.bridge_host, store._owner_release_clock, now)


def open_waiting(store, data):
    """The owner's Open keeps the original lock across every check, launch and journal."""
    with _crossing_scope(store._storage_views), store.lock:
        endpoint = store.bridge_host
        def verifier(_endpoint, row, name):
            return admin._caught_up(store, row, name)
        prepared = admin.prepare_open(endpoint, data, verifier)
        if isinstance(prepared, dict):
            return prepared
        name, row = prepared.item['name'], prepared.item['row']
        running = getattr(store, 'codex_app_running', None)
        launch = getattr(store, 'codex_open', None)
        if not callable(running) or not callable(launch):
            return dict(status='not_opened', message=f"Codex isn't running, so {name} wasn't opened.")
        try:
            ready = running() is True
        except Exception:
            ready = False
        if not ready:
            return dict(status='not_opened', message=f"Codex isn't running, so {name} wasn't opened.")
        refusal = admin.verify_open(endpoint, prepared, verifier)
        if refusal:
            return dict(status='not_opened', message=refusal)
        try:
            launch('codex://threads/' + row['agent'][2:])
        except Exception:
            return dict(status='not_opened', message=f"Motet couldn't open {name} in Codex.")
        try:
            admin.record_opened(endpoint, prepared)
        except (sqlite3.Error, RuntimeError, ValueError):
            pass      # the journal line is only a record; the open has already happened
        return dict(status='opened', message='')


def handle_http(handler, store, owner_key, port):
    handler.close_connection = True
    handler.request_body_limit = admin.MAX_BODY

    def reply(status, value):
        handler.connection.settimeout(2)
        try:
            return handler.send(status, json.dumps(value, allow_nan=False).encode(), 'application/json; charset=utf-8')
        except (BrokenPipeError, ConnectionResetError, TimeoutError, socket.timeout):
            return None

    def headers(name):
        return handler.headers.get_all(name, [])

    hosts, origins = headers('Host'), headers('Origin')
    local = ['127.0.0.1:%d' % port, 'localhost:%d' % port]
    if (len(hosts) != 1 or hosts[0] not in local or len(origins) > 1
            or origins and origins[0] not in ['http://' + x for x in local]
            or not header_key(handler.headers, owner_key)):
        return reply(403, {'error': 'Owner authentication is required.'})
    try:
        parsed = urllib.parse.urlsplit(handler.path)
        bridge_operations = {'/bridge-admin/v1/inspect': admin.inspect, '/bridge-admin/v1/retire': admin.retire,
                             '/bridge-admin/v1/dismiss-waiting': admin.dismiss_waiting}
        host_operations = {'/bridge-admin/v1/held': admin.held, '/bridge-admin/v1/waiting': admin.waiting,
                           '/bridge-admin/v1/open-waiting': admin.open_waiting}
        if (handler.command != 'POST' or handler.path not in bridge_operations and handler.path not in host_operations
                or parsed.query or parsed.fragment or parsed.scheme or parsed.netloc):
            raise peer_bridge.PeerError(400, 'Invalid owner bridge route.')
        if store is None:
            raise peer_bridge.PeerError(503, 'Owner bridge administration is unavailable.')
        lengths = headers('Content-Length')
        if (headers('Transfer-Encoding') or headers('Content-Encoding') or len(lengths) != 1
                or not re.fullmatch(r'[0-9]+', lengths[0]) or len(lengths[0]) > 6
                or int(lengths[0]) < 1):
            handler.request_body_rejected = True
            raise peer_bridge.PeerError(400, 'A bounded JSON body is required.')
        if int(lengths[0]) > admin.MAX_BODY:
            handler.request_body_rejected = True
            raise peer_bridge.PeerError(413, 'Owner bridge request is too large.')
        types = headers('Content-Type')
        if len(types) != 1 or types[0].lower().replace(' ', '') not in ('application/json', 'application/json;charset=utf-8'):
            raise peer_bridge.PeerError(400, 'Use an application/json body.')

        def pairs(items):
            out = {}
            for key, value in items:
                if key in out:
                    raise ValueError()
                out[key] = value
            return out

        def constant(_):
            raise ValueError()

        def finite(value):
            number = float(value)
            if not math.isfinite(number):
                raise ValueError()
            return number

        try:
            deadline, raw = time.monotonic() + 2, bytearray()
            while len(raw) < int(lengths[0]):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError()
                handler.connection.settimeout(remaining)
                chunk = handler.rfile.read1(int(lengths[0]) - len(raw))
                if not chunk:
                    raise ValueError()
                raw.extend(chunk)
            data = json.loads(raw.decode('utf-8'), object_pairs_hook=pairs,
                              parse_constant=constant, parse_float=finite)
            if type(data) is not dict:
                raise ValueError()
        except (ValueError, UnicodeError, OSError, RecursionError):
            raise peer_bridge.PeerError(400, 'Invalid JSON request body.') from None
        if handler.path in bridge_operations:
            out = bridge_operations[handler.path](store.bridge_host, data)
        else:
            out = host_operations[handler.path](store, data)
        return reply(200, out)
    except peer_bridge.PeerError as error:
        return reply(error.status, {'error': str(error)})
    except (sqlite3.Error, OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError):
        return reply(503, {'error': 'Owner bridge administration is unavailable.'})
