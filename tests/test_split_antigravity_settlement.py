"""Real split AG settlement and busy-file retries, without background work.

All files belong to existing disposable fixtures. Exclusive locks and the
refused COMMIT use independent SQLite handles on this thread, each with a
30 ms busy limit. The HTTP dispatcher is called synchronously with validated
headers and a bounded in-memory body: no socket, server, helper thread,
child process, provider program or production split startup is involved.
"""
from contextlib import closing, contextmanager
from email.message import Message
import json
from pathlib import Path
import sqlite3
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import test_split_antigravity_activation as activation
from duplum import antigravity_delivery


def filename(db):
    return next(item[2] for item in db.execute('PRAGMA database_list') if item[1] == 'main')


@contextmanager
def busy_snapshot(f, side, events=None):
    """Hold a real file lock only at the actual routed rows-read statement."""
    db = f.store.db if side == 'H' else f.db
    prior = db.execute('PRAGMA busy_timeout').fetchone()[0]
    db.execute('PRAGMA busy_timeout=30')
    entry, errors, calls = f.store._split_requests, [], []
    original = entry._snapshot
    with closing(sqlite3.connect(filename(db), timeout=0, isolation_level=None)) as other:
        def snapshot():
            if calls:
                return original()
            calls.append(True)
            if events is not None:
                events.append('locked-read')
            other.execute('BEGIN EXCLUSIVE')
            try:
                return original()
            except sqlite3.OperationalError as error:
                errors.append(error)
                raise
            finally:
                other.rollback()
        try:
            with patch.object(entry, '_snapshot', snapshot):
                yield errors, calls
        finally:
            if other.in_transaction:
                other.rollback()
            db.execute('PRAGMA busy_timeout=' + str(prior))


class SplitAntigravitySettlementTests(unittest.TestCase):
    idle = activation.SplitAntigravityActivationTests.idle
    assert_claim = activation.SplitAntigravityActivationTests.assert_claim
    peer = activation.SplitAntigravityActivationTests.peer

    def test_real_reader_refused_claim_commit_rolls_back_all_then_one_claim_and_a_new_peer_send_work(self):
        with activation.fixture() as (f, observer):
            host_before = activation.host_state(f)
            before = tuple(observer.iterdump())
            prior = f.db.execute('PRAGMA busy_timeout').fetchone()[0]
            f.db.execute('PRAGMA busy_timeout=30')
            observer.execute('BEGIN')
            observer.execute('SELECT data FROM requests WHERE id=?', (f.ident,)).fetchone()
            try:
                with self.assertRaisesRegex(sqlite3.OperationalError, 'locked|busy'):
                    f.service.poll()
                self.assertFalse(f.db.in_transaction, 'The refused claim COMMIT retained the D writer.')
                self.assertFalse(getattr(f.store._split_request_writer, 'active', False))
            finally:
                observer.rollback()
                f.db.execute('PRAGMA busy_timeout=' + str(prior))
            self.assertEqual(tuple(observer.iterdump()), before,
                             'The refused COMMIT kept a token, body update, revision or change entry.')
            self.idle(f, host_before)
            claim = f.service.poll()
            self.assert_claim(f, observer, f.ident, claim)
            self.assertIsNone(f.service.poll(), 'The recovered claim was handed out twice.')
            # Close the real attempt before a new real peer admission. This
            # uses the supported shared bridge writer, not 5c owner ingress.
            f.service.report(f.ident, claim['token'], 'failed')
            ident = self.peer(f)
            self.assert_claim(f, observer, ident, f.service.poll(), peer=True)
            self.assertIsNone(f.service.poll(), 'The subsequent peer send was handed out twice.')
            self.idle(f, host_before)

    def test_real_exclusive_host_and_delivery_locks_escape_poll_unchanged_then_retry_one_claim(self):
        for side in ('H', 'D'):
            with self.subTest(side=side), activation.fixture() as (f, observer):
                before, host_before = tuple(observer.iterdump()), activation.host_state(f)
                with busy_snapshot(f, side) as (errors, calls):
                    with self.assertRaisesRegex(sqlite3.OperationalError, 'locked|busy') as caught:
                        f.service.poll()
                self.assertEqual(calls, [True], 'The real routed poll read was not reached exactly once.')
                self.assertEqual(errors, [caught.exception], 'The service replaced or swallowed the real busy error.')
                self.assertEqual(tuple(observer.iterdump()), before)
                self.idle(f, host_before)
                self.assert_claim(f, observer, f.ident, f.service.poll())
                self.assertIsNone(f.service.poll(), 'The released file produced a second handout.')
                self.idle(f, host_before)

    def test_real_http_dispatch_maps_busy_to_503_after_detached_auth_and_body_then_recovers(self):
        for side in ('H', 'D'):
            with self.subTest(side=side), activation.fixture() as (f, observer):
                events, responses = [], []
                def detached():
                    self.assertEqual((f.h.depth, f.d.depth), (0, 0), 'HTTP preparation held a store lock.')
                class Body:
                    def read(body, count):
                        detached()
                        self.assertEqual(count, 2)
                        events.append('body')
                        return b'{}'
                def timeout(value):
                    detached()
                    self.assertEqual(value, 5)
                def send(status, body, content_type):
                    detached()
                    self.assertEqual(content_type, 'application/json')
                    responses.append((status, json.loads(body)))
                    return responses[-1]
                headers = Message()
                headers['Host'] = '127.0.0.1:19001'
                headers['Authorization'] = 'Bearer ' + 'a' * 64
                headers['Content-Length'] = '2'
                handler = SimpleNamespace(connection=SimpleNamespace(settimeout=timeout), headers=headers,
                    server=SimpleNamespace(server_address=('127.0.0.1', 19001)), rfile=Body(),
                    path='/antigravity-messages/poll', send=send)
                authenticate = f.service.authenticate
                def auth(key):
                    detached()
                    events.append('authenticate')
                    return authenticate(key)
                host_before, before = activation.host_state(f), tuple(observer.iterdump())
                with patch.object(f.service, 'authenticate', auth):
                    with busy_snapshot(f, side, events) as (errors, calls):
                        result = antigravity_delivery.handle_http(handler, f.service)
                    self.assertEqual(calls, [True])
                    self.assertEqual(len(errors), 1, 'The HTTP 503 did not come from the real busy file.')
                    self.assertEqual(result, (503, {'error': 'Antigravity messaging unavailable.'}))
                    self.assertEqual(events, ['authenticate', 'body', 'locked-read'])
                    self.assertEqual(tuple(observer.iterdump()), before)
                    self.idle(f, host_before)
                    result = antigravity_delivery.handle_http(handler, f.service)
                self.assertEqual(result[0], 200)
                self.assert_claim(f, observer, f.ident, result[1]['claim'])
                self.assertIsNone(f.service.poll())
                self.idle(f, host_before)


if __name__ == '__main__':
    unittest.main()
