#!/usr/bin/env python3
"""The bridge's closed check (rulings 2 and ask-4) beside Motet's own listener class, on every hosted platform.

Loopback listeners and synthetic state folders only. The Motet start here is Motet's sequence (its main lock, the
presence lock tried every 50 ms, then the bind; stopping: the listener, messaging, the main lock, the presence lock
last) with its own Server class; the real start is cut A's, and the test that runs the two together belongs to
whichever cut lands second.
"""
from http.server import BaseHTTPRequestHandler
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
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


class Messaging:
    """A stand-in for Motet's messaging: a worker that runs until it is stopped, and is stopped for real."""

    def __init__(self):
        self.stopping = threading.Event()
        self.thread = threading.Thread(target=self.stopping.wait, daemon=True)
        self.thread.start()

    def stop(self):
        self.stopping.set()
        self.thread.join(5)
        if self.thread.is_alive():
            raise AssertionError('messaging did not stop')


def free_port():
    with socket.socket() as probe:
        probe.bind(('127.0.0.1', 0))
        return probe.getsockname()[1]


def time_wait_on(port):
    """Whether the system's socket listing shows a TIME_WAIT on this local port; None where there is no listing."""
    if sys.platform.startswith('linux'):
        try:
            with open('/proc/net/tcp') as table:
                rows = [line.split() for line in table.read().splitlines()[1:]]
        except OSError:
            return None
        return any(int(row[1].rsplit(':', 1)[1], 16) == port and row[3] == '06' for row in rows if len(row) > 3)
    if sys.platform == 'darwin':
        try:
            listing = subprocess.run(['netstat', '-an', '-p', 'tcp'], capture_output=True, text=True, timeout=10)
        except (OSError, subprocess.SubprocessError):
            return None
        rows = [line.split() for line in listing.stdout.splitlines()]
        return any(row[3] == '127.0.0.1.%d' % port and row[-1] == 'TIME_WAIT' for row in rows if len(row) >= 6)
    if os.name == 'nt':                                 # the same table read as the ladder's rung 2
        import ctypes
        from ctypes import wintypes

        class Row(ctypes.Structure):
            _fields_ = [(name, wintypes.DWORD) for name in ('state', 'local', 'port', 'remote', 'rport', 'pid')]
        size, get = wintypes.DWORD(0), ctypes.windll.iphlpapi.GetExtendedTcpTable
        get(None, ctypes.byref(size), False, socket.AF_INET, 5, 0)     # TCP_TABLE_OWNER_PID_ALL
        size = wintypes.DWORD(size.value + 64 * ctypes.sizeof(Row))
        table = ctypes.create_string_buffer(size.value)
        if get(table, ctypes.byref(size), False, socket.AF_INET, 5, 0) != 0:
            return None
        count = wintypes.DWORD.from_buffer(table).value
        rows = (Row * count).from_buffer(table, ctypes.sizeof(wintypes.DWORD))
        return any(row.state == 11 and socket.ntohs(row.port & 0xffff) == port for row in rows)   # TIME_WAIT
    return None


class BesideMotet(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state = os.path.realpath(temp.name)
        self.presence = os.path.join(self.state, stage.PRESENCE)
        self.events = []

    def closed(self, port):
        return stage.Presence().closed(self.state, port)[0]

    def start(self, port, events=None):
        """Motet's start: its main lock, the presence lock tried every 50 ms, then its listener."""
        main = storage.open_lock_file(os.path.join(self.state, 'motet.lock'))
        self.assertTrue(storage.try_lock(main), 'the main lock was held')
        fd, started = storage.open_lock_file(self.presence), time.monotonic()
        while not storage.try_lock(fd):
            self.assertLess(time.monotonic() - started, 10, 'Motet never got its presence lock')
            time.sleep(0.05)
        if events is not None:
            events.append('motet lock')
        listener = server.Server(('127.0.0.1', port), Answer)
        if events is not None:
            events.append('motet bind')
        return (listener, main, fd, Messaging()), time.monotonic() - started

    def stop(self, motet, during=None):
        """Motet's stop, in ruling 3's order: the listener, messaging, the main lock, the presence lock last."""
        listener, main, fd, messaging = motet
        listener.server_close()
        messaging.stop()
        self.events.append('messaging stopped' if not messaging.thread.is_alive() else 'messaging running')
        if during is not None:
            during()
        self.assertFalse(messaging.thread.is_alive())       # stopped before either lock is let go
        storage.close_lock(main)
        storage.close_lock(fd)

    def exchange(self, port, wait_for_end=True):
        """Ask and read the declared answer; then, unless told not to, read on to end-of-file before closing,
        so Motet's side closes first. True when end-of-file came first."""
        with socket.create_connection(('127.0.0.1', port), timeout=5) as client:
            client.sendall(b'GET / HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n')
            received = b''
            while not received.endswith(b'\r\n\r\nok'):
                piece = client.recv(4096)
                self.assertTrue(piece, 'Motet closed before its answer')
                received += piece
            return wait_for_end and client.recv(1) == b''

    def test_motet_s_own_listener_is_open(self):
        listener = server.Server(('127.0.0.1', 0), server.H)
        self.addCleanup(listener.server_close)
        self.assertFalse(self.closed(listener.server_address[1]))

    def test_right_after_motet_closes_first_the_check_reads_closed(self):
        """Ruling ask-4 on proof 4: Motet's side closes first, the TIME_WAIT is there when the check runs, and the
        answer is closed within 50 ms on macOS and Linux, as the ladder's rung gives on Windows, and closed or not
        answering during the teardown itself."""
        port = free_port()
        motet, _ = self.start(port)
        thread = threading.Thread(target=motet[0].serve_forever, kwargs={'poll_interval': 0.05}, daemon=True)
        thread.start()
        self.assertEqual([self.exchange(port) for _ in range(5)], [True] * 5)   # 1. end-of-file came first
        motet[0].shutdown()
        thread.join(5)
        during = []

        def ask():
            try:
                during.append(stage.HostStage(self.state, port, presence=stage.Presence()).stage_agents(
                    stage.HostDecision(), ['c:' + str(uuid.UUID(int=0xabc1))])['source'])
            except stage.HostNotAnswering:
                during.append('not answering')
        self.stop(motet, during=ask)
        stopped = time.monotonic()                      # 3. measured from the shutdown, before any listing is read
        self.assertIn(during[0], ('native', 'not answering'))                  # never an answer from Motet
        limit = 2.0 if os.name == 'nt' else 0.05
        closed = self.closed(port)
        while not closed and time.monotonic() - stopped < limit:
            time.sleep(0.005)
            closed = self.closed(port)
        took = time.monotonic() - stopped
        # 2. A TIME_WAIT only ends, it never starts later: one still there now was there when the check ran.
        lingering = time_wait_on(port)
        if os.name == 'nt':
            if lingering is None:
                self.skipTest('not shown: the TCP table could not be read on this runner')
            self.assertTrue(lingering, 'no TIME_WAIT on Motet\'s port when the check ran')
            print('\nWindows, exclusive bind: %s %.3f s after Motet closed' % ('closed' if closed else 'open', took),
                  flush=True)                                                   # the hosted run decides the rung
            return
        if lingering is None:
            print('\nno socket listing on %s: end-of-file first alone counts here' % sys.platform, flush=True)
        else:
            self.assertTrue(lingering, 'no TIME_WAIT on Motet\'s port when the check ran')
        self.assertTrue(closed, 'not closed %.3f s after Motet closed' % took)

    def test_fifty_motet_starts_beside_a_bridge_checking_at_its_highest_rate(self):
        port, done, checks, fresh = free_port(), threading.Event(), [], []
        real = stage.PRESENCE_CHECK._check

        def check(path, at, now):
            answer = real(path, at, now)
            fresh.append(answer[0])
            return answer

        def bridge():
            while not done.is_set():
                try:                                    # the process-wide check itself, at the most it allows
                    checks.append(stage.PRESENCE_CHECK.closed(self.state, port)[0])
                except stage.HostNotAnswering:
                    checks.append(None)
                time.sleep(0.010)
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
        # "Open" is reused for up to 1 s, so fresh checks are fewer than calls: after 50 starts, go on (at most 10 s)
        # until the bridge has checked afresh both while Motet ran and while it was closed.
        started = time.monotonic()
        with patch.object(stage.PRESENCE_CHECK, '_check', check):
            try:
                while len(waits) < 50 or not (True in fresh and False in fresh):
                    self.assertLess(time.monotonic() - started, 10, 'the bridge never checked both states')
                    motet, waited = self.start(port)
                    waits.append(waited)
                    checked()
                    self.stop(motet)
                    checked()
            finally:
                done.set()
                thread.join(5)
        self.assertGreaterEqual(len(waits), 50)
        self.assertLess(max(waits), 1.0, waits)
        self.assertIn(True, fresh)               # the bridge saw Motet closed between starts
        self.assertIn(False, fresh)              # and open while it ran
        self.assertEqual(self.events, ['messaging stopped'] * len(waits))

    def test_a_motet_starting_during_a_check_binds_only_after_the_bridge_lets_go(self):
        port, events, binding = free_port(), [], threading.Event()
        real_close = storage.close_lock

        class Slow(stage.Presence):
            def _address_free(self, port):
                free = super()._address_free(port)
                events.append('bridge bind')
                binding.set()
                time.sleep(0.2)                       # still holding the presence lock
                return free

        def close_lock(fd):
            if threading.current_thread().name == 'bridge':
                events.append('bridge release')      # recorded before the lock is let go
            return real_close(fd)
        result = []
        bridge = threading.Thread(target=lambda: result.append(Slow().closed(self.state, port)[0]), name='bridge')
        with patch.object(storage, 'close_lock', close_lock):
            bridge.start()
            self.assertTrue(binding.wait(5))
            motet, _ = self.start(port, events)
            bridge.join(5)
        self.stop(motet)
        self.assertEqual(result, [True])
        self.assertEqual(events, ['bridge bind', 'bridge release', 'motet lock', 'motet bind'])


if __name__ == '__main__':
    unittest.main()
