"""Real in-process Antigravity claims and reports across two disposable files.

The helper's native transcript and the owner's admission writers are real.
An independent D connection observes transaction boundaries. No thread,
child, HTTP server, provider program, live folder or production split startup
is used; all SQLite observer waits are bounded to 30 ms.
"""
from contextlib import closing, contextmanager
import copy
import json
from pathlib import Path
import sqlite3
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import officer_messaging as messaging
import test_antigravity_ordered_regions as ordered
from split_fixture_support import admit_fixture_owner_row
from duplum import owner_protocol, peer_bridge
from duplum.owner_records import OwnerOperations


def host_state(f):
    return tuple(f.store.db.iterdump()), f.store.db.total_changes, f.store.db.in_transaction


def delivery_state(db, ident):
    body = db.execute('SELECT data FROM requests WHERE id=?', (ident,)).fetchone()
    claim = db.execute('SELECT token,result FROM antigravity_message_claims WHERE id=?', (ident,)).fetchone()
    launch = db.execute('SELECT launched FROM shared_bridge_requests WHERE transport_id=?', (ident,)).fetchone()
    return (None if body is None else json.loads(body[0]), claim, launch)


@contextmanager
def fixture():
    # AG03 seeds an unlaunched real owner row and changes neither tick nor quiet.
    with ordered.antigravity_fixture(True, 'AG03') as f:
        path = next(item[2] for item in f.db.execute('PRAGMA database_list') if item[1] == 'main')
        with closing(sqlite3.connect(path, timeout=.03)) as observer:
            yield f, observer


class SplitAntigravityActivationTests(unittest.TestCase):
    def idle(self, f, before):
        self.assertEqual(host_state(f), before, 'Antigravity delivery changed H.')
        self.assertFalse(f.db.in_transaction, 'Antigravity returned with D writer open.')
        self.assertFalse(f.store.db.in_transaction, 'Antigravity opened H writer.')
        self.assertFalse(getattr(f.store._split_request_writer, 'active', False), 'Writer marker leaked.')

    @contextmanager
    def before_commit(self, f, observer, ident):
        original, before, commits = OwnerOperations.commit_transaction, delivery_state(observer, ident), []
        def commit(operations):
            if operations.db is f.db:
                self.assertFalse(f.store.db.in_transaction)
                self.assertTrue(f.db.in_transaction)
                self.assertEqual(delivery_state(observer, ident), before,
                                 'A delivery effect became visible before the one D commit.')
                commits.append(True)
            return original(operations)
        with patch.object(OwnerOperations, 'commit_transaction', commit):
            yield commits

    def assert_claim(self, f, observer, ident, claim, *, peer=False):
        self.assertIsNotNone(claim, 'The real eligible poll did not hand out the request.')
        self.assertEqual(claim['request_id'], ident)
        row, stored, launch = delivery_state(observer, ident)
        self.assertEqual((row['state'], row['launched']), ('queued', True))
        self.assertEqual(stored, (claim['token'], None))
        self.assertEqual(claim['envelope'], row['envelope'])
        self.assertEqual(launch, (f.case.now,) if peer else None)

    def peer(self, f):
        # Remove the fixture owner's body through its real protocol, retaining
        # the permanent original identity. Then use the real shared send path.
        digest = f.db.execute('SELECT hash FROM owner_admissions WHERE id=?', (f.ident,)).fetchone()[0]
        owner_protocol.BridgeAdmissions(f.db, f.d).prune(f.ident, digest)
        with f.h, f.d:
            initialized = peer_bridge.initialize_service(f.db,
                {'providers': ['antigravity'], 'history_days': 'all'})
            credential = peer_bridge.service_credential(f.db, initialized['credential_id'])
        public_id = str(uuid.uuid4())
        f.store.shared.send(credential, f.case.target['agent_id'], f.case.target['identity_revision'],
            'Report the fictional peer activation result.', public_id, 'Fictional requester')
        return f.db.execute('SELECT transport_id FROM shared_bridge_requests WHERE client_id=?',
                            (public_id,)).fetchone()[0]

    def test_owner_claim_row_and_token_appear_together_after_the_one_delivery_commit(self):
        with fixture() as (f, observer):
            before = host_state(f)
            with self.before_commit(f, observer, f.ident) as commits:
                claim = f.service.poll()
            self.assertEqual(commits, [True])
            self.assert_claim(f, observer, f.ident, claim)
            self.assertIsNone(f.service.poll(), 'The owner request was handed out twice.')
            self.idle(f, before)

    def test_real_peer_launch_claim_and_body_commit_together_without_host_writes(self):
        with fixture() as (f, observer):
            ident = self.peer(f)
            before = host_state(f)
            self.assertEqual(delivery_state(observer, ident)[2], (None,))
            with self.before_commit(f, observer, ident) as commits:
                claim = f.service.poll()
            self.assertEqual(commits, [True])
            self.assert_claim(f, observer, ident, claim, peer=True)
            self.assertIsNone(f.service.poll(), 'The launched peer request was handed out twice.')
            self.idle(f, before)

    def test_report_result_and_row_commit_together_with_same_repeat_and_different_result_refusal(self):
        with fixture() as (f, observer):
            claim = f.service.poll()
            self.assert_claim(f, observer, f.ident, claim)
            before = host_state(f)
            with self.before_commit(f, observer, f.ident) as commits:
                f.service.report(f.ident, claim['token'], 'failed')
            self.assertEqual(commits, [True])
            row, receipt, _ = delivery_state(observer, f.ident)
            self.assertEqual(receipt, (claim['token'], 'failed'))
            self.assertEqual((row['state'], row['settled'], row['execution_outcome']), ('failed', True, 'dropped'))
            self.assertEqual(row['error'], 'Antigravity could not start the delivery; nothing was sent.')
            once = tuple(observer.iterdump())
            f.service.report(f.ident, claim['token'], 'failed')
            self.assertEqual(tuple(observer.iterdump()), once)
            with self.assertRaises(peer_bridge.PeerError) as caught:
                f.service.report(f.ident, claim['token'], 'unknown')
            self.assertEqual(caught.exception.status, 409)
            self.assertEqual(str(caught.exception), 'The delivery result was already recorded.')
            self.assertEqual(tuple(observer.iterdump()), once)
            self.idle(f, before)

    def test_primary_write_refusal_undoes_claim_then_a_later_poll_hands_out_once(self):
        for peer in (False, True):
            with self.subTest(peer=peer), fixture() as (f, observer):
                ident = self.peer(f) if peer else f.ident
                before, host_before = tuple(observer.iterdump()), host_state(f)
                entry = f.store._split_requests
                original, calls = entry.write_in, []
                def refuse(value, **kwargs):
                    if value['request_id'] == ident:
                        calls.append(True)
                        return 'refused'
                    return original(value, **kwargs)
                with patch.object(entry, 'write_in', refuse):
                    self.assertIsNone(f.service.poll(), 'A refused primary save escaped as a claim.')
                self.assertEqual(calls, [True])
                self.assertEqual(tuple(observer.iterdump()), before, 'A refused save kept claim or launch writes.')
                self.idle(f, host_before)
                self.assert_claim(f, observer, ident, f.service.poll(), peer=peer)
                self.assertIsNone(f.service.poll())
                self.idle(f, host_before)

    def test_refused_older_tracking_stop_undoes_the_earlier_claim_insert_and_then_retries(self):
        with fixture() as (f, observer):
            current = delivery_state(observer, f.ident)[0]
            older = dict(copy.deepcopy(current), request_id=str(uuid.uuid4()), created=current['created'] - 1,
                         question='A different fictional earlier question.', state='sending', launched=False)
            older['envelope'] = messaging.envelope(older['request_id'], older['question'], version=3,
                                                  author=older['author'])
            identity = admit_fixture_owner_row(SimpleNamespace(views=f.views, now=older['created']), older)
            older.update(state='expired', launched=True)
            owner_protocol.BridgeAdmissions(f.db, f.d).save(identity.id, identity.digest, older)
            before, host_before = tuple(observer.iterdump()), host_state(f)
            entry, calls = f.store._split_requests, []
            original = entry.write_in
            def refuse(value, **kwargs):
                if value['request_id'] == identity.id:
                    calls.append(True)
                    return 'not_saved'
                return original(value, **kwargs)
            # Isolate the claim's existing older-row stop from the earlier
            # detached capture tick; all claim rechecks/writes remain real.
            with patch.object(f.service, 'tick', return_value=None):
                with patch.object(entry, 'write_in', refuse):
                    self.assertIsNone(f.service.poll())
                self.assertEqual(calls, [True])
                self.assertEqual(tuple(observer.iterdump()), before)
                self.assert_claim(f, observer, f.ident, f.service.poll())
                self.assertTrue(delivery_state(observer, identity.id)[0]['tracking_stopped'])
                self.assertIsNone(f.service.poll())
            self.idle(f, host_before)

    def test_lost_claim_commit_answer_withholds_the_already_committed_handout(self):
        with fixture() as (f, observer):
            before = host_state(f)
            original = OwnerOperations.commit_transaction
            failure = sqlite3.OperationalError('Fictional lost Antigravity commit answer.')
            def lost(operations):
                original(operations)
                if operations.db is f.db:
                    raise failure
            with patch.object(OwnerOperations, 'commit_transaction', lost):
                with self.assertRaises(sqlite3.OperationalError) as caught:
                    f.service.poll()
            self.assertIs(caught.exception, failure)
            saved = delivery_state(observer, f.ident)
            self.assertEqual((saved[0]['state'], saved[0]['launched']), ('queued', True))
            self.assertIsNotNone(saved[1])
            self.assertIsNone(f.service.poll(), 'A lost committed handout was replaced by a fresh attempt.')
            self.assertEqual(delivery_state(observer, f.ident)[1], saved[1])
            self.idle(f, before)

    def test_refused_report_save_undoes_the_result_and_retry_records_it_once(self):
        with fixture() as (f, observer):
            claim = f.service.poll()
            self.assert_claim(f, observer, f.ident, claim)
            before, host_before = tuple(observer.iterdump()), host_state(f)
            entry = f.store._split_requests
            with patch.object(entry, 'write_in', return_value='not_saved') as write:
                with self.assertRaises(ValueError):
                    f.service.report(f.ident, claim['token'], 'unknown')
            self.assertEqual(write.call_count, 1)
            self.assertEqual(tuple(observer.iterdump()), before, 'A refused row save retained the report result.')
            f.service.report(f.ident, claim['token'], 'unknown')
            row, result, _ = delivery_state(observer, f.ident)
            self.assertEqual((row['state'], result[1]), ('unknown', 'unknown'))
            self.assertEqual(row['error'], 'Delivery could not be confirmed. Motet will not resend.')
            self.idle(f, host_before)


if __name__ == '__main__':
    unittest.main()
