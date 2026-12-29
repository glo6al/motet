#!/usr/bin/env python3
"""The 2-second proof window on the relay path, measured (a report, not a pass/fail test).

Each run offers a file to a new fictional chat and lets the stand-in bridge poll for it. The claim call goes over a
real loopback HTTP connection, and the times are taken from the proof's issue to: the answer encoded, the answer
received by the bridge, the bridge's writer taken, and its final expiry check before the handout commits. A held
writer, taken only once the proof has been issued, stands for the bridge's own contention.

usage: python3 tests/claude_relay_window_measure.py <runs> <held seconds, comma separated, 0 for none>
"""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import http.client
import json
import statistics
import sys
import threading
import time
import unittest

import test_claude_relay_host as host_tests
from claude_relay_callback import handle_claim

RUNS, HELD = int(sys.argv[1]), [float(x) for x in sys.argv[2].split(',')]
PHASES = ('encoded', 'received', 'writer', 'check')


class Measure(host_tests.RelayHostTests):
    receipt = host_tests.base.ClaudeAttachmentAdapterTests.receipt

    def recorded_none(self):
        """The missed call's own recording learns "none" and lets go before the next poll is measured."""
        host_tests.wait_for(lambda: not self.adapter._asks, message='missed call settled')

    def complete(self, claim):
        """The owner ledger keeps at most 8 pending sends: finish each one through today's receipt path."""
        self.recorded(claim['request_id'])
        entry = dict(self.entry, last_seen=time.time())
        self.adapter.event(entry, self.receipt(claim, entry), recheck=lambda: entry)

    def test_measure(self):
        transport = host_tests.base.LedgerError.__module__
        owner = sys.modules[transport]
        for name, value in (('MAX_RATE', 10**6), ('MAX_HISTORY', 10**6), ('MAX_PENDING', 10**6)):   # admission limits, not the window
            patcher = host_tests.mock.patch.object(owner, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        adapter, stamps = self.adapter, {}

        class Callback(BaseHTTPRequestHandler):
            def do_POST(handler):
                raw = handler.rfile.read(int(handler.headers['Content-Length']))
                body = handle_claim(adapter, host_tests.CREDENTIAL, handler.headers['X-Credential'], raw)
                stamps['encoded'] = time.time()
                handler.send_response(200)
                handler.send_header('Content-Length', str(len(body)))
                handler.end_headers()
                handler.wfile.write(body)

            def log_message(self, *args):
                pass
        server = ThreadingHTTPServer(('127.0.0.1', 0), Callback)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        def call_host(host, credential, raw):
            connection = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=30)
            try:
                connection.request('POST', '/claim', raw, {'X-Credential': credential})
                return connection.getresponse().read()
            finally:
                connection.close()
        self.bridge.call_host, self.bridge.marks = call_host, []
        report = {}
        for held in HELD:
            rows = []
            for _ in range(RUNS):
                self.second_chat_offer()

                def contend(answer, held=held):
                    if held:                              # another writer takes the bridge's writer after the proof
                        taken = threading.Event()

                        def holder():
                            with self.bridge.writer:
                                taken.set()
                                time.sleep(held)
                        threading.Thread(target=holder, daemon=True).start()
                        taken.wait()
                claim = self.poll(after_answer=contend)
                mark = dict(self.bridge.marks[-1], encoded=stamps['encoded'])
                retried = None
                if claim is None:                         # 0.6.8: a missed window is claimable at the next poll
                    self.recorded_none()
                    retried = self.poll()
                    claim = retried
                if claim is not None:
                    self.complete(claim)
                issued = mark['expires'] - 2
                rows.append(dict({phase: mark[phase] - issued
                                  for phase in PHASES}, handed=retried is None and claim is not None,
                                 retried=retried is not None))
            report[str(held)] = dict(
                runs=len(rows), handed_out=sum(r['handed'] for r in rows),
                missed_then_handed_at_next_poll=sum(r['retried'] for r in rows),
                **{phase: dict(median=round(statistics.median(r[phase] for r in rows) * 1000, 1),
                               p95=round(sorted(r[phase] for r in rows)[max(0, int(len(rows) * .95) - 1)] * 1000, 1),
                               max=round(max(r[phase] for r in rows) * 1000, 1)) for phase in PHASES})
        print(json.dumps(report), flush=True)


if __name__ == '__main__':
    unittest.main(argv=[sys.argv[0], 'Measure.test_measure'])
