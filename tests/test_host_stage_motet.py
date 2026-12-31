#!/usr/bin/env python3
"""The bridge's closed check (ruling 2) beside Motet's own listener class, on every hosted platform.

Loopback listeners and synthetic state folders only. The Motet start here is Motet's sequence (presence lock,
retried every 50 ms, then the bind) with its own Server class; the real start is cut A's, and the test that runs
the two together belongs to whichever cut lands second.
"""
from http.server import BaseHTTPRequestHandler
import http.client
import os
from pathlib import Path
import socket
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'src')]
import server
from duplum import host_stage as stage
from duplum import private_storage as storage


class Answer(BaseHTTPRequestHandler):
    """Answers and closes first, as Motet's stage route does, so the closed connections wait on Motet's port."""
    protocol_version = 'HTTP/1.1'

    def do_GET(self):
        self.close_connection = True
        self.send_response(200)
        self.send_header('Content-Length', '2')
        self.end_headers()
        self.wfile.write(b'ok')

    def log_message(self, *args):
        pass


def free_port():
    with socket.socket() as probe:
        probe.bind(('127.0.0.1', 0))
        return probe.getsockname()[1]


class BesideMotet(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state = os.path.realpath(temp.name)
        self.presence = os.path.join(self.state, stage.PRESENCE)

    def closed(self, port):
        return stage.Presence(self.state, port).closed()

    def start(self, port, events=None):
        """Motet's start: the presence lock, tried every 50 ms, then its listener."""
        fd, started = storage.open_lock_file(self.presence), time.monotonic()
        while not storage.try_lock(fd):
            self.assertLess(time.monotonic() - started, 10, 'Motet never got its presence lock')
            time.sleep(0.05)
        if events is not None:
            events.append('motet lock')
        listener = server.Server(('127.0.0.1', port), Answer)
        if events is not None:
            events.append('motet bind')
        return listener, fd, time.monotonic() - started

    def stop(self, listener, fd):
        listener.server_close()
        storage.close_lock(fd)

    def test_motet_s_own_listener_is_open(self):
        listener = server.Server(('127.0.0.1', 0), server.H)
        self.addCleanup(listener.server_close)
        self.assertFalse(self.closed(listener.server_address[1]))

    def test_a_motet_that_served_and_closed_reads_closed_within_50_ms(self):
        listener = server.Server(('127.0.0.1', 0), Answer)
        port = listener.server_address[1]
        thread = threading.Thread(target=listener.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True)
        thread.start()
        for _ in range(5):
            connection = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
            connection.request('GET', '/')
            self.assertEqual(connection.getresponse().read(), b'ok')
            connection.close()
        listener.shutdown()
        thread.join(5)
        listener.server_close()
        stopped, deadline = time.monotonic(), time.monotonic() + 0.05
        while not self.closed(port) and time.monotonic() < deadline:
            time.sleep(0.005)
        self.assertTrue(self.closed(port), 'not closed %.3f s after Motet closed' % (time.monotonic() - stopped))

    def test_fifty_motet_starts_beside_a_bridge_checking_at_its_highest_rate(self):
        port, done, checks = free_port(), threading.Event(), []
        presence = stage.Presence(self.state, port)

        def bridge():
            while not done.is_set():
                checks.append(presence._check())      # a fresh check every 10 ms: the most the rule allows
                time.sleep(stage.CLOSED_REUSE)
        thread = threading.Thread(target=bridge, daemon=True)
        thread.start()
        waits = []

        def checked():
            # Let the bridge check at least once in this phase (bounded), so its checks meet every start and stop.
            seen = len(checks)
            for _ in range(200):
                if len(checks) > seen:
                    return
                time.sleep(0.005)
            self.fail('the bridge stopped checking')
        try:
            for _ in range(50):
                listener, fd, waited = self.start(port)
                waits.append(waited)
                checked()
                self.stop(listener, fd)
                checked()
        finally:
            done.set()
            thread.join(5)
        self.assertEqual(len(waits), 50)
        self.assertLess(max(waits), 1.0, waits)
        self.assertIn(True, checks)              # the bridge saw Motet closed between starts
        self.assertIn(False, checks)             # and open while it ran

    def test_a_motet_starting_during_a_check_binds_only_after_the_bridge_lets_go(self):
        port, events, binding = free_port(), [], threading.Event()
        real_close = storage.close_lock

        class Slow(stage.Presence):
            def _address_free(self):
                free = super()._address_free()
                events.append('bridge bind')
                binding.set()
                time.sleep(0.2)                       # still holding the presence lock
                return free

        def close_lock(fd):
            if threading.current_thread().name == 'bridge':
                events.append('bridge release')      # recorded before the lock is let go
            return real_close(fd)
        result = []
        bridge = threading.Thread(target=lambda: result.append(Slow(self.state, port).closed()), name='bridge')
        with patch.object(storage, 'close_lock', close_lock):
            bridge.start()
            self.assertTrue(binding.wait(5))
            listener, fd, _ = self.start(port, events)
            bridge.join(5)
        self.stop(listener, fd)
        self.assertEqual(result, [True])
        self.assertEqual(events, ['bridge bind', 'bridge release', 'motet lock', 'motet bind'])


if __name__ == '__main__':
    unittest.main()
