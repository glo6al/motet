"""Every adapter connection context settles its real maintenance writes."""
from pathlib import Path
from contextlib import nullcontext
import sqlite3
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from duplum import claude_delivery as adapter, delivery_records, peer_bridge

NOW = 1_700_000_000.25
NATIVE = '11111111-1111-4111-8111-111111111111'
CLIENT = '22222222-2222-4222-8222-222222222222'
AGENT = 'c:' + NATIVE
PROBE = adapter.digest('fictional-expiry-probe')
# Label, real entry point, maintenance call inside that lexical context.
CASES = (
    ('pair', 'pair', 1), ('setup_code', 'setup_code', 1), ('setup_status', 'setup_status', 1),
    ('revoke', 'revoke', 0), ('capability', 'capability', 1), ('peer_capability', 'peer_capability', 1),
    ('any_ready', 'any_ready', 1), ('poll_authenticate', 'poll', 1), ('poll_claim', 'poll', 2),
    ('decision', 'decision', 1), ('register_access', 'register', 1), ('register_write', 'register', 2),
    ('connect_authenticate', 'connect', 1), ('enroll_pair_check', 'enroll', 1), ('call_final', 'setup', 1),
)

class BodyStop(BaseException):
    pass


def count(db):
    cursor = db.execute('SELECT COUNT(*) FROM claude_mod_setup_codes WHERE code_hash=?', (PROBE,))
    try:
        return cursor.fetchone()[0]
    finally:
        cursor.close()


def fixture(db, project, action):
    peer_bridge.schema(db)
    peer_bridge.shared_schema(db)
    host = SimpleNamespace(db=db, lock=threading.RLock(), worker_failed=False,
        requests=SimpleNamespace(mode='shared', rows=lambda: []),
        attachments=SimpleNamespace(busy=lambda agent: False, bind=lambda value: None, mount=lambda: None),
        reservation=SimpleNamespace(host_scope=nullcontext))
    service = adapter.ClaudeMod(host)
    agents = {AGENT: dict(runtime='Claude', name='Fictional', cwd=project)}
    if action in ('connect', 'enroll'):
        pair = service.pair(AGENT, agents, 12345)
        data = dict(code=pair['pair_code'], native_id=NATIVE, project=project)
        if action == 'enroll':
            invoke = lambda: service.call('enroll', data, None, agents, 12345)
        else:
            enrolled = service.call('enroll', data, None, agents, 12345)
            invoke = lambda: service.call('connect', dict(native_id=NATIVE, project=project),
                                          enrolled['token'], agents, 12345)
    else:
        setup = service.setup_code(12345, True)
        grant = service.call('setup', dict(code=setup['pair_code']), None, agents, 12345)
        registration = dict(native_id=NATIVE, project=project, client_id=CLIENT, connection_seq=1,
                            peer_protocol=1, lifecycle_protocol=2)
        enrolled = service.call('register', registration, grant['grant'], agents, 12345)
        calls = {
            'pair': lambda: service.pair(AGENT, agents, 12345),
            'setup_code': lambda: service.setup_code(12345),
            'setup_status': lambda: service.setup_status(agents),
            'revoke': service.revoke,
            'capability': lambda: service.capability(AGENT, agents[AGENT]),
            'peer_capability': lambda: service.peer_capability(AGENT, agents[AGENT]),
            'any_ready': service.any_ready,
            'poll': lambda: service.poll_call(dict(generation=enrolled['generation'], native_id=NATIVE,
                project=project, accept=False, client_id=CLIENT), enrolled['token'], agents),
            'decision': lambda: service.call('decision', dict(native_id=NATIVE, query=True),
                                            enrolled['token'], agents, 12345),
            'register': lambda: service.call('register', dict(registration, connection_seq=2),
                                            grant['grant'], agents, 12345),
        }
        if action == 'setup':
            fresh = service.setup_code(12345, True)
            invoke = lambda: service.call('setup', dict(code=fresh['pair_code']), None, agents, 12345)
        else:
            invoke = calls[action]
    db.execute('INSERT INTO claude_mod_setup_codes (code_hash,expires,peer_receive) VALUES (?,?,0)',
               (PROBE, NOW + 1))
    db.commit()
    return service, invoke


class ContextDurabilityTests(unittest.TestCase):
    def exercise(self, label):
        _, action, target = next(item for item in CASES if item[0] == label)
        for failure in (None, sqlite3.OperationalError('Fictional body failure.'), BodyStop('Fictional stop.')):
            with self.subTest(context=label, exception=type(failure).__name__):
                with tempfile.TemporaryDirectory() as temp, patch.object(adapter.time, 'time', return_value=NOW):
                    root = Path(temp).resolve()
                    project = root / 'project'
                    project.mkdir()
                    db = sqlite3.connect(str(root / 'records.sqlite3'), timeout=.05)
                    observer = None
                    try:
                        service, invoke = fixture(db, str(project), action)
                        observer = sqlite3.connect(str(root / 'records.sqlite3'), timeout=.05, isolation_level=None)
                        self.assertEqual(count(observer), 1)
                        real_maintain, real_revoke = service.maintain, service._revoke
                        real_context = delivery_records.DeliveryRecords.claude_connection_context
                        visits, writes, checked = [], [], []
                        pending = [False]

                        def committed():
                            if pending[0]:
                                # Inspect before a later context can commit the earlier one's work.
                                self.assertEqual(count(observer), 0, 'The target context did not commit its write.')
                                self.assertFalse(db.in_transaction)
                                checked.append(label)
                                pending[0] = False

                        def context(view, mode='shared'):
                            committed()
                            return real_context(view, mode)

                        def after_write():
                            self.assertTrue(db.in_transaction)
                            self.assertEqual(count(db), 0)
                            self.assertEqual(count(observer), 1, 'The write must still be private inside the context.')
                            writes.append(label)
                            pending[0] = True
                            if failure is not None:
                                raise failure

                        def maintain():
                            visits.append('maintain')
                            if len(visits) == target:
                                # Earlier phases see a future code; only this real call expires it.
                                with patch.object(adapter.time, 'time', return_value=NOW + 2):
                                    real_maintain()
                                after_write()
                            else:
                                real_maintain()

                        def revoke():
                            real_revoke()
                            after_write()

                        with patch.object(service, 'maintain', maintain), \
                                patch.object(service, '_revoke', revoke if target == 0 else real_revoke), \
                                patch.object(delivery_records.DeliveryRecords, 'claude_connection_context', context):
                            if failure is None:
                                invoke()
                                committed()
                                self.assertEqual(checked, [label])
                                self.assertEqual(count(observer), 0)
                            else:
                                with self.assertRaises(type(failure)) as caught:
                                    invoke()
                                self.assertIs(caught.exception, failure)
                                self.assertEqual(count(db), 1, 'The target context did not undo its write.')
                                self.assertEqual(count(observer), 1)
                                self.assertFalse(db.in_transaction)
                                # A second writer can proceed immediately after the rollback.
                                write_error = None
                                try:
                                    observer.execute('UPDATE claude_mod_setup_codes SET expires=expires WHERE code_hash=?',
                                                     (PROBE,))
                                except sqlite3.Error as error:
                                    write_error = type(error).__name__
                                self.assertIsNone(write_error, 'The target context left its writer transaction open.')
                        self.assertEqual(writes, [label])
                        self.assertFalse(db.in_transaction)
                    finally:
                        if observer is not None:
                            observer.close()
                        db.close()

    def test_pair(self):
        self.exercise('pair')

    def test_setup_code(self):
        self.exercise('setup_code')

    def test_setup_status(self):
        self.exercise('setup_status')

    def test_revoke(self):
        self.exercise('revoke')

    def test_capability(self):
        self.exercise('capability')

    def test_peer_capability(self):
        self.exercise('peer_capability')

    def test_any_ready(self):
        self.exercise('any_ready')

    def test_poll_authenticate(self):
        self.exercise('poll_authenticate')

    def test_poll_claim(self):
        self.exercise('poll_claim')

    def test_decision(self):
        self.exercise('decision')

    def test_register_access(self):
        self.exercise('register_access')

    def test_register_write(self):
        self.exercise('register_write')

    def test_connect_authenticate(self):
        self.exercise('connect_authenticate')

    def test_enroll_pair_check(self):
        self.exercise('enroll_pair_check')

    def test_call_final(self):
        self.exercise('call_final')


if __name__ == '__main__':
    unittest.main()
