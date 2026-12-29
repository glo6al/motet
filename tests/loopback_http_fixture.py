"""HTTP listeners for offline tests, independent of reverse DNS."""
from http.server import ThreadingHTTPServer
from socketserver import TCPServer
import time


class LoopbackHTTPServer(ThreadingHTTPServer):
    def server_bind(self):
        # The validated fixture address is numeric. HTTPServer otherwise
        # does a synchronous reverse lookup just to name the listener.
        TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


def read_request_body(handler, limit=64 * 1024, seconds=2):
    """Read a fixture request's whole framed body before the fixture answers.

    A server that answers and closes while request bytes are still unread ends the connection with a reset, and a
    Windows client then loses the answer (WinError 10053). Returns the body, or None when the request has no single
    numeric Content-Length, announces more than ``limit`` bytes (those are left unread) or ends before its declared
    length. A body that has not arrived within ``seconds`` raises TimeoutError."""
    lengths = handler.headers.get_all('Content-Length', [])
    if (handler.headers.get_all('Transfer-Encoding', []) or len(lengths) > 1
            or lengths and not (lengths[0].isascii() and lengths[0].isdigit())
            or lengths and len(lengths[0].lstrip('0')) > len(str(limit))):
        return None
    count = int(lengths[0]) if lengths else 0
    if count > limit:
        return None
    raw = bytearray()
    previous = handler.connection.gettimeout()
    deadline = time.monotonic() + seconds
    try:
        while len(raw) < count:
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError('The fixture request body did not arrive within %s s.' % seconds)
            handler.connection.settimeout(left)
            chunk = handler.rfile.read1(count - len(raw))
            if not chunk:
                return None  # The client ended before its declared length.
            raw.extend(chunk)
    finally:
        handler.connection.settimeout(previous)
    return bytes(raw)
