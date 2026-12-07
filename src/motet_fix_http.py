"""Strict owner-only HTTP entry points for the self-fix loop; no page code."""
import json
import math
import re
import socket
import time
import urllib.parse

from motet_fix_settings import _selection as folder_selection

MAX_BODY = 16384
_ID = re.compile(r'[0-9a-f]{8}\Z')
_COMMIT = re.compile(r'[0-9a-f]{40}\Z')
_ERROR_CODE = re.compile(r'[a-z][a-z0-9_]{0,63}\Z')
_SAFE_MODULES = frozenset(('motet_fix_control', 'motet_fix_settings', 'motet_fix_git',
                           'motet_fix_agents'))


class RequestError(ValueError):
    def __init__(self, code, message, status=400):
        super().__init__(message)
        self.code, self.message, self.status = code, message, status


def _json_body(handler):
    lengths = handler.headers.get_all('Content-Length', [])
    types = handler.headers.get_all('Content-Type', [])
    if (handler.headers.get_all('Transfer-Encoding', []) or len(lengths) != 1
            or not re.fullmatch(r'[0-9]{1,6}', lengths[0]) or int(lengths[0]) < 2):
        handler.request_body_rejected = True
        raise RequestError('invalid_request', 'A bounded JSON body is required.')
    count = int(lengths[0])
    if count > MAX_BODY:
        handler.request_body_rejected = True
        raise RequestError('body_too_large', 'The fix request is too large.', 413)
    if len(types) != 1 or types[0].lower().replace(' ', '') not in ('application/json', 'application/json;charset=utf-8'):
        raise RequestError('invalid_request', 'Use an application/json request body.')
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError()
            result[key] = value
        return result
    def constant(_):
        raise ValueError()
    def finite(value):
        result = float(value)
        if not math.isfinite(result):
            raise ValueError()
        return result
    try:
        remaining, parts, deadline = count, [], time.monotonic() + 2
        while remaining:
            timeout = deadline - time.monotonic()
            if timeout <= 0:
                raise TimeoutError()
            handler.connection.settimeout(timeout)
            chunk = handler.rfile.read1(remaining)
            if not chunk:
                raise ValueError()
            if len(chunk) > remaining:
                raise ValueError()
            parts.append(chunk)
            remaining -= len(chunk)
        value = json.loads(b''.join(parts).decode('utf-8'), object_pairs_hook=pairs,
                           parse_constant=constant, parse_float=finite)
        if type(value) is not dict:
            raise ValueError()
        return value
    except (OSError, ValueError, UnicodeError, RecursionError):
        raise RequestError('invalid_request', 'Invalid JSON request body.') from None


def _action(data):
    action = data.get('action')
    keys = {'action', 'id', 'op_id'} | ({'commit'} if action == 'merge' else set())
    if (action not in ('fix', 'merge', 'dismiss') or set(data) != keys
            or type(data.get('id')) is not str or not _ID.fullmatch(data['id'])
            or type(data.get('op_id')) is not str or not 0 < len(data['op_id']) <= 200
            or any(ord(c) < 32 for c in data['op_id'])
            or action == 'merge' and (type(data['commit']) is not str or not _COMMIT.fullmatch(data['commit']))):
        raise RequestError('invalid_request', 'Invalid fix action.')
    return action


def handle_http(handler, service, method):
    handler.close_connection = True
    handler.request_body_limit = MAX_BODY
    def reply(status, value):
        try:
            handler.connection.settimeout(2)
            return handler.send(status, json.dumps({**value, 'schemaVersion': 1}, allow_nan=False).encode('utf-8'),
                                'application/json; charset=utf-8')
        except (BrokenPipeError, ConnectionResetError, TimeoutError, socket.timeout):
            return None
    def error(status, code, message):
        return reply(status, {'error': {'code': code, 'message': message}})
    # Authenticate before consulting the service, settings, or request body.
    if not handler.host_ok() or not handler.owner_keyed():
        return error(403, 'forbidden', 'Owner authentication is required.')
    try:
        raw = handler.path
        parsed = urllib.parse.urlsplit(raw)
        if (parsed.query or parsed.fragment or '?' in raw or '#' in raw or parsed.scheme or parsed.netloc
                or '%' in parsed.path or parsed.path != raw or method != handler.command):
            raise RequestError('invalid_request', 'Invalid fix route.')
        if method == 'GET':
            if (handler.headers.get_all('Transfer-Encoding', [])
                    or len(handler.headers.get_all('Content-Length', [])) > 1
                    or any(value != '0' for value in handler.headers.get_all('Content-Length', []))):
                raise RequestError('invalid_request', 'GET requests cannot contain a body.')
            if parsed.path != '/officer/fixes':
                raise RequestError('unknown_route', 'Unknown fix route.', 404)
            if service is None:
                raise RequestError('unavailable', 'Self fixes are unavailable.', 503)
            return reply(200, service.status())
        if method != 'POST' or parsed.path not in ('/officer/fixes/folder', '/officer/fixes/action'):
            raise RequestError('unknown_route', 'Unknown fix route.', 404)
        if service is None:
            raise RequestError('unavailable', 'Self fixes are unavailable.', 503)
        data = _json_body(handler)
        if parsed.path == '/officer/fixes/folder':
            folder_selection(data)
            return reply(200, service.choose_folder(data))
        action = _action(data)
        if action == 'fix':
            return reply(200, service.fix(data['id'], data['op_id']))
        if action == 'merge':
            return reply(200, service.merge(data['id'], data['commit'], data['op_id']))
        return reply(200, service.dismiss(data['id'], data['op_id']))
    except RequestError as exc:
        return error(exc.status, exc.code, exc.message)
    except Exception as exc:
        code, message, status = (getattr(exc, key, None) for key in ('code', 'message', 'status'))
        if (type(exc).__module__ in _SAFE_MODULES and type(code) is str and _ERROR_CODE.fullmatch(code)
                and type(message) is str and 0 < len(message) <= 500 and type(status) is int and 400 <= status <= 599):
            return error(status, code, message)
        return error(503, 'unavailable', 'Self fixes are unavailable.')
