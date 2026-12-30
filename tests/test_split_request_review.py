"""Real-file regressions for the 5b2 review, with no background work.

Busy reads and commits use second SQLite handles on this thread. H's test
busy timeout is 275 ms; D's existing fixture timeout is 50 ms. No provider,
thread, child process, live state or production split startup is involved.
"""
from contextlib import closing, contextmanager
import copy
import json
from pathlib import Path
import sqlite3
import sys
import threading
import time
import unittest
from unittest.mock import patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import officer_messaging as messaging
import server
import test_antigravity_ordered_regions as ag
import test_split_claude_delivery as claude
import test_split_request_storage as storage_fixture
import test_worker_wake_ordered_regions as worker
from duplum import peer_bridge
from duplum.host import RequestStorageError


def filename(db):
    return next(item[2] for item in db.execute('PRAGMA database_list') if item[1] == 'main')


def state(db):
    return tuple(db.iterdump()), db.total_changes, db.in_transaction


class SplitRequestReviewTests(unittest.TestCase):
    def idle(self, f):
        self.assertFalse(f.store.db.in_transaction, 'Review regression left H in a transaction.')
        self.assertFalse(f.db.in_transaction, 'Review regression left D in a transaction.')
        self.assertFalse(f.store.worker_failed, 'A transient storage condition stopped the worker.')

    def healthy_claim_and_send(self, f, ident):
        claim = claude.poll(f)['claim']
        self.assertIsNotNone(claim, 'The next real poll did not recover after the file was released.')
        self.assertEqual(claim['request_id'], ident)
        self.assertIsNone(claude.poll(f)['claim'], 'The recovered request was handed out twice.')
        # Real completion releases this chat's capacity before a distinct send.
        claude.event(f, claim, 'started', turn_id='fictional-turn')
        claude.complete(f, claim, 'answered')
        sent = claude.send(f, 'A different fictional question after the file became available.')
        self.assertTrue(claude.committed(f, 'SELECT transport_id FROM shared_bridge_requests WHERE transport_id=?',
                                         (sent.ident,)))
        self.idle(f)

    def test_real_host_busy_read_during_peer_authorization_and_owner_pin_is_retried_without_failing_the_row(self):
        for at in ('authorize', 'pin'):
            with self.subTest(at=at), claude.peer_fixture() as f:
                if at == 'authorize':
                    request = claude.send(f)
                    target, name = f.store.shared, 'authorize_mod_claim_in_transaction'
                else:
                    original_queue = f.store._queue_row
                    def pinned(*args, **kwargs):
                        row = original_queue(*args, **kwargs)
                        row['directory_revision'] = f.target['identity_revision']
                        return row
                    with patch.object(f.store, '_queue_row', pinned):
                        request = worker.plugin_request(f)
                    target, name = f.store, 'directory_owner_target'
                # The prepared finite directory is sound. This seam models its
                # already-checked owner pin, not storage or authorization.
                f.store.shared.directory.lock = threading.RLock()
                original_rows = f.store.mods.rows
                original_region = getattr(target, name)
                inside, locked_for = [], []
                previous_timeout = f.store.db.execute('PRAGMA busy_timeout').fetchone()[0]
                f.store.db.execute('PRAGMA busy_timeout=275')
                def rows():
                    if not inside or locked_for:
                        return original_rows()
                    with closing(sqlite3.connect(filename(f.store.db), timeout=.05, isolation_level=None)) as other:
                        other.execute('BEGIN EXCLUSIVE')
                        began = time.monotonic()
                        try:
                            return original_rows()
                        finally:
                            locked_for.append(time.monotonic() - began)
                            other.rollback()
                def region(*args, **kwargs):
                    inside.append(True)
                    try:
                        return original_region(*args, **kwargs)
                    finally:
                        inside.pop()
                try:
                    with patch.object(f.store, '_check_directory_owner', return_value=None), \
                            patch.object(f.store.mods, 'rows', rows), patch.object(target, name, region):
                        if at == 'authorize':
                            with self.assertRaisesRegex(sqlite3.OperationalError, 'locked|busy'):
                                claude.poll(f)
                        else:
                            # Owner pin preparation intentionally catches a
                            # transient OperationalError and retries next poll.
                            self.assertIsNone(claude.poll(f)['claim'])
                finally:
                    f.store.db.execute('PRAGMA busy_timeout=' + str(previous_timeout))
                self.assertEqual(len(locked_for), 1, 'The real busy read was not reached exactly once.')
                self.assertGreaterEqual(locked_for[0], .25, 'The host file was not held beyond the product busy limit.')
                saved = claude.row(f, request.ident)
                self.assertEqual((saved['state'], saved['launched'], saved['error']), ('sending', False, ''))
                self.idle(f)
                with patch.object(f.store, '_check_directory_owner', return_value=None):
                    self.healthy_claim_and_send(f, request.ident)

    def test_real_host_busy_read_inside_peer_preparation_leaves_the_request_waiting_for_one_later_claim(self):
        with claude.peer_fixture() as f:
            request = claude.send(f)
            before = claude.row(f, request.ident)
            self.assertEqual((before['state'], before['launched'], before['error']), ('sending', False, ''))
            original_prepare = f.store.shared.prepare_mod_claim
            original_rows = f.store.mods.rows
            inside, locked_for, read_errors = [], [], []
            previous_timeout = f.store.db.execute('PRAGMA busy_timeout').fetchone()[0]
            f.store.db.execute('PRAGMA busy_timeout=250')

            def rows():
                if not inside or locked_for:
                    return original_rows()
                with closing(sqlite3.connect(filename(f.store.db), timeout=0, isolation_level=None)) as other:
                    other.execute('BEGIN EXCLUSIVE')
                    began = time.monotonic()
                    try:
                        return original_rows()
                    except sqlite3.OperationalError as error:
                        read_errors.append(error)
                        raise
                    finally:
                        locked_for.append(time.monotonic() - began)
                        other.rollback()

            def prepare(value):
                inside.append(True)
                try:
                    return original_prepare(value)
                finally:
                    inside.pop()

            try:
                with patch.object(f.store.mods, 'rows', rows), \
                        patch.object(f.store.shared, 'prepare_mod_claim', prepare):
                    with self.assertRaisesRegex(sqlite3.OperationalError, 'locked|busy') as refused:
                        claude.poll(f)
            finally:
                f.store.db.execute('PRAGMA busy_timeout=' + str(previous_timeout))
            self.assertEqual(len(locked_for), 1, 'The host read inside real peer preparation was not reached once.')
            self.assertGreaterEqual(locked_for[0], .25, 'The real host lock did not outlast the busy timeout.')
            self.assertEqual(read_errors, [refused.exception], 'The actual busy read was replaced or swallowed.')
            after = claude.row(f, request.ident)
            self.assertEqual((after['state'], after['launched'], after['error']), ('sending', False, ''))
            self.assertEqual(after.get('mod_attempt_id'), before.get('mod_attempt_id'),
                             'The unavailable preparation created a claim attempt.')
            self.assertEqual(claude.committed(f, 'SELECT launched FROM shared_bridge_requests WHERE transport_id=?',
                                             (request.ident,)), [(None,)])
            self.idle(f)
            self.healthy_claim_and_send(f, request.ident)

    def test_split_peer_preparation_busy_and_locked_categories_preserve_the_original_error(self):
        for message in ('database is locked', 'database table is locked: fictional',
                        'database schema is locked: main', 'database is busy'):
            with self.subTest(message=message), claude.peer_fixture() as f:
                request = claude.send(f)
                error = sqlite3.OperationalError(message)
                with patch.object(f.store.shared, 'prepare_mod_claim', side_effect=error):
                    with self.assertRaises(sqlite3.OperationalError) as retry:
                        claude.poll(f)
                self.assertIs(retry.exception, error)
                saved = claude.row(f, request.ident)
                self.assertEqual((saved['state'], saved['launched'], saved['error']), ('sending', False, ''))
                self.idle(f)
                self.healthy_claim_and_send(f, request.ident)

    def test_nonbusy_peer_preparation_operational_error_keeps_the_existing_permanent_refusal(self):
        original_fixture = worker.worker_fixture
        for split in (False, True):
            def fixture(_requested_split, **options):
                return original_fixture(split, **options)
            with self.subTest(split=split), patch.object(worker, 'worker_fixture', fixture), \
                    claude.peer_fixture() as f:
                request = claude.send(f)
                error = sqlite3.OperationalError('Fictional preparation failure.')
                with patch.object(f.store.shared, 'prepare_mod_claim', side_effect=error) as prepare:
                    self.assertIsNone(claude.poll(f)['claim'])
                self.assertEqual(prepare.call_count, 1)
                saved = claude.row(f, request.ident)
                self.assertEqual((saved['state'], saved['launched']), ('failed', False))
                self.assertEqual(saved['error'],
                                 'Claude peer authorization changed before claim. Nothing was submitted.')
                self.assertIsNone(claude.poll(f)['claim'], 'A permanent preparation failure became a later claim.')
                self.idle(f)

    def test_reader_refuses_real_claim_commit_then_delivery_rolls_back_and_next_poll_and_send_work(self):
        with claude.peer_fixture() as f:
            request = claude.send(f)
            before = tuple(f.db.iterdump())
            with closing(sqlite3.connect(filename(f.db), timeout=.05, isolation_level=None)) as reader:
                reader.execute('BEGIN')
                reader.execute('SELECT COUNT(*) FROM requests').fetchone()
                try:
                    with self.assertRaisesRegex(sqlite3.OperationalError, 'locked|busy'):
                        claude.poll(f)
                    self.idle(f)
                finally:
                    reader.rollback()
            self.assertEqual(tuple(f.db.iterdump()), before, 'A refused commit kept part of a claim.')
            self.assertFalse(claude.row(f, request.ident)['launched'])
            self.healthy_claim_and_send(f, request.ident)

    def test_reader_refuses_real_maintenance_commit_then_delivery_rolls_back_and_next_poll_and_send_work(self):
        with claude.peer_fixture() as f:
            request = claude.send(f)
            # Produce an expiring record with the real setup writer, then age
            # only that fixture record. The active connection stays healthy.
            f.store.mods.setup_code(19001)
            with f.h, f.d, f.db:
                f.db.execute('UPDATE claude_mod_setup_codes SET expires=?', (f.now - 1,))
            before = f.db.execute('SELECT * FROM claude_mod_setup_codes').fetchall()
            self.assertTrue(before)
            with closing(sqlite3.connect(filename(f.db), timeout=.05, isolation_level=None)) as reader:
                reader.execute('BEGIN')
                reader.execute('SELECT COUNT(*) FROM claude_mod_setup_codes').fetchone()
                try:
                    f.store.tick()  # The ordinary worker catches and retries busy SQLite errors.
                    self.idle(f)
                finally:
                    reader.rollback()
            self.assertEqual(f.db.execute('SELECT * FROM claude_mod_setup_codes').fetchall(), before,
                             'Maintenance partly committed while its commit was refused.')
            self.healthy_claim_and_send(f, request.ident)
            self.assertEqual(f.db.execute('SELECT * FROM claude_mod_setup_codes').fetchall(), [])

    def test_unreadable_admitted_peer_is_counted_and_skipped_while_healthy_owner_reaches_its_deadline(self):
        with claude.peer_fixture() as f:
            damaged = claude.send(f)
            self.assertEqual(claude.poll(f)['claim']['request_id'], damaged.ident)
            healthy = worker.plugin_request(f)
            with f.h, f.d, f.db:
                f.db.execute('UPDATE requests SET data=? WHERE id=?', ('{"broken":', damaged.ident))
            entry = f.store._split_requests
            before = entry._unreadable_peer_rows
            rows = f.store._rows()
            self.assertNotIn(damaged.ident, {row['request_id'] for row in rows})
            self.assertIn(healthy.ident, {row['request_id'] for row in rows})
            self.assertEqual(entry._unreadable_peer_rows, before + 1)
            waits = []
            def stop_after_three(delay):
                waits.append(delay)
                if len(waits) >= 3:
                    f.store.stop.set()
                return f.store.stop.is_set()
            with patch.object(f.store.stop, 'wait', stop_after_three):
                f.store._run()
            f.store.stop.clear()
            self.assertEqual(waits, [1, 1, 1], 'The bounded worker stopped or spun instead of retrying normally.')
            self.idle(f)
            with patch('time.time', return_value=f.now + messaging.claude_mod.TTL + 10):
                f.store.tick()
            saved = claude.row(f, healthy.ident)
            self.assertEqual((saved['state'], saved['launched']), ('failed', False))
            self.assertEqual(saved['error'],
                             'This message expired before a Claude mod claimed it. Nothing was submitted.')
            self.assertGreater(entry._unreadable_peer_rows, before + 1)
            self.assertEqual(f.db.execute('SELECT data FROM requests WHERE id=?', (damaged.ident,)).fetchone(),
                             ('{"broken":',), 'Skipping corrupted content silently rewrote or deleted it.')
            self.idle(f)

    def test_split_readiness_uses_delivery_enrollment_ids_when_the_host_copy_has_none(self):
        with worker.worker_fixture(True, enrollment=True) as f:
            agent = next(iter(f.enrolled_agents))
            with f.h, f.store.db:
                f.store.db.execute('DELETE FROM claude_mod_enrollments')
            self.assertEqual(f.store.db.execute('SELECT COUNT(*) FROM claude_mod_enrollments').fetchone(), (0,))
            with f.h, f.d:
                expected = f.store.mods.active_entry(agent)
            with patch.object(server, 'AGENTS', f.enrolled_agents), \
                    patch.object(server, 'codex_desktop_running', return_value=False):
                result = server.shared_directory_snapshot(f.store)
            self.assertIn(agent, result)
            self.assertEqual(result[agent]['mod_enrollment'], expected['id'])
            self.assertEqual(result[agent]['supported_transport'], 'claude_mod')
            self.idle(f)

    @contextmanager
    def claude_after_antigravity(self, f):
        """Real enrollment/send on the same D file after its AG refusal."""
        f.now = f.case.now
        native_id, client_id = str(uuid.uuid4()), str(uuid.uuid4())
        f.agent = 'c:' + native_id
        f.enrolled_agents = {f.agent: dict(runtime='Claude', name='Fictional recovery chat', cwd=str(f.root))}
        setup = f.store.mods.setup_code(19001, True)
        grant = f.store.mods.call('setup', dict(code=setup['pair_code']), port=19001)
        f.registration = f.store.mods.call('register', dict(native_id=native_id, project=str(f.root),
            client_id=client_id, connection_seq=1, peer_protocol=1, lifecycle_protocol=2),
            grant['grant'], f.enrolled_agents)
        with f.h, f.d:
            entry = f.store.mods.active_entry(f.agent)
            initialized = peer_bridge.initialize_service(f.db, {'providers': ['claude'], 'history_days': 'all'})
            f.credential = peer_bridge.service_credential(f.db, initialized['credential_id'])
        transcript = f.root / (native_id + '.jsonl')
        transcript.write_text(json.dumps(dict(type='custom-title', customTitle='Fictional recovery chat',
            sessionId=native_id, cwd=str(f.root))) + '\n', encoding='utf-8')
        identity = transcript.stat()
        f.target = dict(agent_id=f.agent, native_id=native_id, provider='claude',
            name='Fictional recovery chat', project=str(f.root),
            project_id=peer_bridge.digest(str(f.root).encode('utf-8')), project_label='Fictional project',
            identity_revision=peer_bridge.digest(f.agent.encode('utf-8')), capability='reachable', reason='',
            supported_transport='claude_mod', identity=dict(path=str(transcript), inode=identity.st_ino,
                device=identity.st_dev, mod_enrollment=entry['id']))
        directory = claude.peers.Directory(f.target)
        with patch.object(f.store.shared, 'directory', directory):
            yield

    def test_split_antigravity_claim_and_report_commit_and_same_file_claude_recovers(self):
        for action, region in (('claim', 'AG03'), ('report', 'AG04')):
            with self.subTest(action=action), ag.antigravity_fixture(True, region) as f:
                if action == 'report':
                    with f.h, f.d, f.db:
                        f.db.execute('UPDATE antigravity_message_claims SET result=NULL WHERE id=?', (f.ident,))
                before_host = state(f.store.db)
                if action == 'claim':
                    claim = f.service.poll()
                    self.assertIsNotNone(claim, 'The eligible owner request was not handed out.')
                    self.assertEqual(claim['request_id'], f.ident)
                    self.assertIsNone(f.service.poll(), 'An accepted request was handed out twice.')
                else:
                    claim = f.claim
                self.assertIsNone(f.service.report(f.ident, claim['token'], 'failed'))
                self.assertEqual(f.db.execute('SELECT result FROM antigravity_message_claims WHERE id=?',
                                              (f.ident,)).fetchone(), ('failed',))
                row = json.loads(f.db.execute('SELECT data FROM requests WHERE id=?', (f.ident,)).fetchone()[0])
                self.assertTrue(row['settled'])
                self.assertEqual(row['state'], 'failed')
                self.assertEqual(state(f.store.db), before_host, 'An accepted D path wrote H.')
                self.idle(f)
                self.assertIsNone(f.service.report(f.ident, claim['token'], 'failed'))
                with self.assertRaises(peer_bridge.PeerError) as changed:
                    f.service.report(f.ident, claim['token'], 'accepted')
                self.assertEqual(changed.exception.status, 409)
                self.idle(f)
                with self.claude_after_antigravity(f):
                    request = claude.send(f, 'A fictional request after the Antigravity result.')
                    self.healthy_claim_and_send(f, request.ident)


class SplitSaveReviewTests(unittest.TestCase):
    # Reuse one real pooled H/D fixture without inheriting existing test methods.
    setUpClass = classmethod(storage_fixture.SplitRequestTests.setUpClass.__func__)
    tearDownClass = classmethod(storage_fixture.SplitRequestTests.tearDownClass.__func__)
    setUp = storage_fixture.SplitRequestTests.setUp
    tearDown = storage_fixture.SplitRequestTests.tearDown
    owner_row = storage_fixture.SplitRequestTests.owner_row
    admit_owner = storage_fixture.SplitRequestTests.admit_owner
    peer_row = storage_fixture.SplitRequestTests.peer_row

    def test_repeated_unchanged_owner_save_reports_saved_without_a_revision_or_change_entry(self):
        identity, _ = self.admit_owner()
        current = storage_fixture.committed_row(self.f, identity.id)
        original = state(self.store.db), state(self.delivery)
        revision = self.delivery.execute('SELECT rev FROM owner_admissions WHERE id=?', (identity.id,)).fetchone()
        self.assertEqual(revision, (1,))
        changes = self.delivery.execute('SELECT seq,id,hash,rev,kind FROM owner_changes ORDER BY seq').fetchall()
        self.assertEqual(len(changes), 1)
        for _ in range(3):
            detached = copy.deepcopy(current)
            self.assertEqual(self.entry.save(detached), 'saved')
            self.assertEqual(detached, current)
            self.assertEqual(self.delivery.execute('SELECT rev FROM owner_admissions WHERE id=?',
                                                  (identity.id,)).fetchone(), revision)
            self.assertEqual(self.delivery.execute('SELECT seq,id,hash,rev,kind FROM owner_changes ORDER BY seq').fetchall(), changes)
            self.assertEqual((state(self.store.db), state(self.delivery)), original,
                             'An unchanged owner save wrote or grew its durable change history.')

    def test_successful_owner_and_peer_save_return_the_actual_projected_row_to_the_caller(self):
        identity, owner = self.admit_owner()
        accepted = storage_fixture.NOW - 2
        storage_fixture.owner_protocol.BridgeAdmissions(self.delivery, self.d).save(
            identity.id, identity.digest, dict(owner, codex_accepted_at=accepted))
        detached = dict(owner, state='queued', launched=True, cursor=9,
                        codex_accepted_at=storage_fixture.NOW - 1)
        self.assertEqual(self.entry.save(detached), 'saved')
        current = storage_fixture.committed_row(self.f, identity.id)
        self.assertEqual(current['codex_accepted_at'], accepted)
        self.assertEqual(current['cursor'], 9)
        self.assertEqual(detached, current, 'The owner caller retained its stale accepted time.')
        peer = self.peer_row()
        with self.h, self.d, self.delivery:
            storage_fixture.peer_lifecycle.retire(self.delivery, peer['request_id'],
                                                 storage_fixture.peer_lifecycle.RETIRE_REASON)
        self.assertNotEqual(peer['state'], 'unknown')
        self.assertEqual(self.entry.save(peer), 'saved')
        current = storage_fixture.committed_row(self.f, peer['request_id'])
        self.assertEqual(current['state'], 'unknown')
        self.assertNotIn('execution_outcome', current)
        self.assertEqual(peer, current, 'The peer caller retained a result the durable lifecycle had withheld.')


if __name__ == '__main__':
    unittest.main()
