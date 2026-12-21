"""Queue crash durability with the store reopened in the same Motet run.

The process-stop cases retain the fictional run identity and erasure generation.
They test SQLite publication and same-run retry, not retry after Motet restarts.
The separate new-boot case records the refusal after a change of run identity.
"""
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import test_officer_routing as routing
import test_attachments_owner_guards as guarded

BOOT = 'fictional-owner-context'
EXIT = 73


def reopen(state, sessions):
    store = routing.MessagingStore(state, sessions)
    store.available = True
    if store._attachment_guard is not None:
        # Bind the genuine combined-capacity writer on this new connection.
        guarded.owner.OwnerAttachmentLedger(store.db, store.lock, guard=store._attachment_guard)
    routing.server.MESSAGING = store
    return store


def retry(request_id):
    return routing.run_action('try again', request_id,
        lambda *args, **kwargs: ({'content': [{'type': 'tool_use', 'name': 'retry_unsent', 'input': {}}]}, ''))


def child(arguments):
    state, sessions, agent, source, request_id, point = arguments
    with patch.object(sys, 'platform', 'darwin'), patch.object(routing.server, 'HISTORY', None), \
            patch.object(routing.server, 'BOOT', BOOT):
        store = reopen(state, sessions)
        routing.server.AGENTS.clear()
        routing.server.AGENTS[agent] = {'runtime': 'Codex', 'name': 'Atlas'}
        original = store._write_request
        def write(row, proof, *args, **kwargs):
            if row['request_id'] != request_id:
                return original(row, proof, *args, **kwargs)
            decision = json.loads(store.db.execute('SELECT decision FROM asks WHERE id=?', (source,)).fetchone()[0])
            assert decision['unsent']['state'] == 'retried'
            assert store.db.in_transaction
            if point == 'before_write':
                os._exit(EXIT)
            original(row, proof, *args, **kwargs)
            assert store.db.execute('SELECT 1 FROM requests WHERE id=?', (request_id,)).fetchone()
            if point == 'after_write':
                os._exit(EXIT)
        def committed(row, kind='message'):
            if row['request_id'] == request_id and point == 'after_commit':
                assert not store.db.in_transaction
                assert store.db.execute('SELECT 1 FROM requests WHERE id=?', (request_id,)).fetchone()
                os._exit(EXIT)
        with patch.object(store, '_write_request', side_effect=write), \
                patch.object(store, '_history_outcome', side_effect=committed):
            retry(request_id)
        raise AssertionError('The retry did not reach its requested process-stop boundary')


@unittest.skipIf(os.name == 'nt', 'The fictional Codex queue fixture uses POSIX native identity')
class RetryProcessStopTests(unittest.TestCase):
    def exercise(self, installed, point, *, new_boot=False):
        f = routing.FollowupRetryTests(methodName='runTest')
        f.setUp()
        try:
            with patch.object(routing.server, 'BOOT', BOOT):
                if installed:
                    guarded.owner.OwnerAttachmentLedger(f.store.db, f.store.lock)
                    guarded.install(f.store.db)
                    state = f.store.state_dir
                    f.store.close()
                    f.store = reopen(state, f.sessions)
                source, question = f.refused(question='Motet: Preserve the fictional build result exactly.')
                state = f.store.state_dir
                request_id = guarded.uid()
                original = f.store.db.execute('SELECT decision FROM asks WHERE id=?', (source,)).fetchone()[0]
                # A portable new interpreter takes the lifetime lock only after
                # this parent connection and its owning store have closed.
                f.store.close()
                result = subprocess.run([sys.executable, str(Path(__file__).resolve()), '--child',
                    state, f.sessions, f.aid, source, request_id, point],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding='utf-8', timeout=30)
                f.store = reopen(state, f.sessions)
                self.assertEqual(result.returncode, EXIT, result.stdout + result.stderr)
                saved = json.loads(f.store.db.execute('SELECT decision FROM asks WHERE id=?', (source,)).fetchone()[0])
                rows = f.store._rows()
                if point != 'after_commit':
                    self.assertEqual(rows, [])
                    self.assertEqual(saved['unsent']['state'], 'unsent')
                    self.assertEqual(f.store.db.execute('SELECT decision FROM asks WHERE id=?', (source,)).fetchone()[0], original)
                    if new_boot:
                        with patch.object(routing.server, 'BOOT', 'fictional-new-owner-context'), \
                                patch.object(f.store, 'owner_action', side_effect=AssertionError('A new boot cannot retry old context')):
                            self.assertFalse(f.retry().get('messages'))
                        self.assertEqual(f.store._rows(), [])
                        self.assertEqual(f.store.db.execute('SELECT decision FROM asks WHERE id=?', (source,)).fetchone()[0], original)
                        return
                    sent = f.retry()
                    self.assertEqual(len(sent['messages']), 1)
                    delivered = sent['messages'][0]['request_id']
                else:
                    self.assertEqual(saved['unsent']['state'], 'retried')
                    self.assertEqual(saved['unsent']['retried_by'], request_id)
                    self.assertEqual([row['request_id'] for row in rows], [request_id])
                    # Replaying the interrupted request uses its existing row,
                    # even though the outer action result never reached us.
                    replay = retry(request_id)
                    self.assertEqual([row['request_id'] for row in replay['messages']], [request_id])
                    delivered = request_id
                with patch.object(f.store, 'owner_action', side_effect=AssertionError('A consumed retry cannot queue again')):
                    self.assertFalse(f.retry().get('messages'))
                rows = f.store._rows()
                self.assertEqual(len(rows), 1)
                self.assertEqual((rows[0]['request_id'], rows[0]['agent'], rows[0]['question']),
                                 (delivered, f.aid, question))
                saved = json.loads(f.store.db.execute('SELECT decision FROM asks WHERE id=?', (source,)).fetchone()[0])
                self.assertEqual(saved['unsent']['state'], 'retried')
                self.assertEqual(saved['unsent']['retried_by'], delivered)
        finally:
            f.tearDown()
            f.doCleanups()

    def test_plain_same_run_process_stop_before_row_write_leaves_retry_unused(self):
        self.exercise(False, 'before_write')

    def test_plain_same_run_process_stop_after_row_write_rolls_back_retry_and_row(self):
        self.exercise(False, 'after_write')

    def test_plain_process_stop_after_commit_preserves_one_consumed_retry(self):
        self.exercise(False, 'after_commit')

    def test_guarded_same_run_process_stop_before_row_write_leaves_retry_unused(self):
        self.exercise(True, 'before_write')

    def test_guarded_same_run_process_stop_after_row_write_rolls_back_retry_and_row(self):
        self.exercise(True, 'after_write')

    def test_guarded_process_stop_after_commit_preserves_one_consumed_retry(self):
        self.exercise(True, 'after_commit')

    def test_new_motet_boot_refuses_persisted_unsent_retry_after_precommit_process_stop(self):
        for installed in (False, True):
            with self.subTest(guarded=installed):
                self.exercise(installed, 'after_write', new_boot=True)


if __name__ == '__main__':
    if sys.argv[1:2] == ['--child']:
        child(sys.argv[2:])
    else:
        unittest.main()
