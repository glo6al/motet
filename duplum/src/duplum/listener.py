"""Loopback HTTP framing for Duplum's two shared bridge routes."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
import re
import socket
from socketserver import TCPServer
import threading
import time

from duplum.peer_bridge import MAX_SHARED_RPC, handle_shared_http


_WINDOWS = os.name == 'nt'
_ROUTES = frozenset({'/bridge/v2/challenge', '/bridge/v2/rpc'})


class _RequestBody:
    def __init__(self, reader, headers, connection):
        self.reader, self.connection = reader, connection
        self.deadline, self.interrupted = None, False
        lengths = headers.get_all('Content-Length', [])
        if headers.get_all('Transfer-Encoding') or len(lengths) > 1:
            self.remaining = None
        elif not lengths:
            self.remaining = 0
        elif re.fullmatch(r'[0-9]{1,10}', lengths[0]):
            self.remaining = int(lengths[0])
        else:
            self.remaining = None

    def _read(self, read, count):
        try:
            chunk = read(count)
        except OSError:
            self.interrupted = True
            raise
        if count and not chunk:
            self.interrupted = True
        if self.remaining is not None:
            self.remaining -= len(chunk)
        return chunk

    def read(self, count):
        return self._read(self.reader.read, count)

    def read1(self, count):
        if self.deadline is None:
            timeout = self.connection.gettimeout()
            if timeout is not None:
                self.deadline = time.monotonic() + timeout
        return self._read(self.reader.read1, count)


class _Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'
    timeout = 15
    refusal_drain_limit = MAX_SHARED_RPC

    def handle_one_request(self):
        reader = self.rfile
        self.request_body_rejected = False
        self.request_body_limit = MAX_SHARED_RPC
        try:
            super().handle_one_request()
        finally:
            body = getattr(self, '_request_body', None)
            if body is not None and body.remaining != 0:
                self.close_connection = True
            self.rfile = reader
            self._request_body = None

    def parse_request(self):
        if not super().parse_request():
            return False
        self._request_body = self.rfile = _RequestBody(self.rfile, self.headers, self.connection)
        return True

    def _drain_refused_body(self, body):
        remaining = body.remaining
        if remaining == 0:
            return
        limit = min(self.request_body_limit, self.refusal_drain_limit)
        if body.interrupted or remaining is None or not 0 < remaining <= limit:
            self.close_connection = True
            return
        previous_timeout = self.connection.gettimeout()
        budget = self.timeout if previous_timeout is None else min(self.timeout, previous_timeout)
        deadline = time.monotonic() + budget
        if body.deadline is not None:
            deadline = min(deadline, body.deadline)
        try:
            while body.remaining:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise TimeoutError
                self.connection.settimeout(left)
                if not body.read1(min(body.remaining, 65536)):
                    self.close_connection = True
                    break
        except OSError:
            self.close_connection = True
        finally:
            self.connection.settimeout(previous_timeout)

    def send_response(self, code, message=None):
        body = getattr(self, '_request_body', None)
        if body is not None:
            if code >= 400 and not self.request_body_rejected and self.command in ('POST', 'PUT', 'PATCH', 'DELETE', 'OPTIONS'):
                self._drain_refused_body(body)
            if body.remaining != 0 or self.request_body_rejected:
                self.close_connection = True
        super().send_response(code, message)

    def send(self, code, body, ctype='application/json', extra=()):
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Referrer-Policy', 'no-referrer')
        must_close = self.close_connection
        for key, value in extra:
            if must_close and key.lower() == 'connection':
                continue
            self.send_header(key, value)
        if must_close:
            self.send_header('Connection', 'close')
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(body)

    def _not_found(self):
        self.close_connection = True
        self.send(404, b'{"error":"Not found."}')

    def do_POST(self):
        if self.path not in _ROUTES:
            return self._not_found()
        if self.server.admission_stopped.is_set():
            self.close_connection = True
            return self.send(503, b'{"error":"Duplum is stopping."}')
        return handle_shared_http(self, self.server.bridge)

    def __getattr__(self, name):
        if name.startswith('do_'):
            return self._not_found
        raise AttributeError(name)

    def log_message(self, *args):
        pass


class Listener(ThreadingHTTPServer):
    daemon_threads = False
    block_on_close = True
    allow_reuse_address = not _WINDOWS
    connection_limit = 64
    handler_class = _Handler
    stop_connections_on_admission_stop = True

    def __init__(self, address, bridge):
        if (not isinstance(address, tuple) or len(address) != 2 or address[0] != '127.0.0.1'
                or type(address[1]) is not int or not 0 <= address[1] <= 65535):
            raise ValueError('Duplum listens only on a numeric loopback address.')
        self.bridge = bridge
        self.admission_stopped = threading.Event()
        self._connections, self._connections_lock = set(), threading.Lock()
        super().__init__(address, self.handler_class)

    def server_bind(self):
        if _WINDOWS:
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]

    def process_request(self, request, client_address):
        with self._connections_lock:
            stopped = self.stop_connections_on_admission_stop and self.admission_stopped.is_set()
            if stopped or len(self._connections) >= self.connection_limit:
                self.shutdown_request(request)
                return
            self._connections.add(request)
        try:
            super().process_request(request, client_address)
        except BaseException:
            with self._connections_lock:
                self._connections.discard(request)
            self.shutdown_request(request)
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            with self._connections_lock:
                self._connections.discard(request)

    def stop_admission(self):
        self.admission_stopped.set()

    def close_handlers(self):
        with self._connections_lock:
            active = tuple(self._connections)
        for connection in active:
            try:
                connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            connection.close()

    def handle_error(self, request, client_address):
        # Handler failure closes only this connection and never prints request data.
        pass
