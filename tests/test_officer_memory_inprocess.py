"""Memory route regressions without listeners; the socket suite remains intact.

Runs the same request/response assertions through the real handler, body parser,
authentication, dispatcher and exchange. Only transport and response encoding
are replaced, so this does not establish HTTP socket behavior.
"""
import io
import json
from unittest.mock import Mock, patch

import test_officer_memory as fixtures
import server


class MemoryInProcessTests(fixtures.OfficerMemoryTests):
    def setUp(self):
        transport = Mock(server_address=('127.0.0.1', 0))
        with patch.object(server, 'Server', return_value=transport):
            super().setUp()

    def request(self, path='/ask', body=None, authenticated=True):
        handler = object.__new__(server.H)
        handler.path = path
        raw = json.dumps(body).encode() if body is not None else b''
        handler.headers = {'Host': '127.0.0.1:' + str(server.PORT),
                           'Content-Type': 'application/json', 'Content-Length': str(len(raw))}
        if authenticated:
            handler.headers['X-Live-Room-Key'] = server.KEY
        handler.rfile = io.BytesIO(raw)
        def send(code, data, ctype='', *args):
            if isinstance(data, bytes):
                data = json.loads(data) if ctype.startswith('application/json') else data.decode()
            return code, data
        handler.send = send
        return handler.do_POST() if body is not None else handler.do_GET()


if __name__ == '__main__':
    import unittest
    unittest.main()
