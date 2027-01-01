"""Read-only move checks against real fixture admission and receipt paths."""
from contextlib import closing, contextmanager, nullcontext
import copy
import hashlib
import json
from pathlib import Path
import sqlite3
import sys
import threading
import time
import unittest
import weakref
from unittest.mock import patch
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import attachments_owner_marker
import officer_move_preflight
import officer_messaging as messaging
import test_antigravity_messages as native_fixture
import test_attachments_owner_guards as guarded_fixture
import test_claude_mod as plugin_fixture
import test_claude_peer_backend as plugin_peer_fixture
import test_peer_inbox as inbox_fixture
import test_owner_intents as intent_fixture
import test_shared_bridge as shared_fixture
from duplum import move_preflight, peer_lifecycle


def fixture(test, kind):
    # Calling setUp directly must not bypass a borrowed class's platform skip.
    if getattr(kind, '__unittest_skip__', False):
        test.skipTest(kind.__unittest_skip_why__)
    value = kind()
    test.addCleanup(value.doCleanups)
    value.setUp()
    if type(value).tearDown is not unittest.TestCase.tearDown:
        test.addCleanup(value.tearDown)
    return value


def payload_sql(store):
    return store.host_protection


def inspect(store, *, put_back=False):
    # These fixtures have no background messaging worker or active caller.
    with officer_move_preflight.inspection_window(store, nullcontext()) as evidence:
        check = move_preflight.put_back_quiet_check if put_back else move_preflight.quiet_check
        return check(store.db, evidence, payload_sql=payload_sql(store),
            host_reader=lambda kinds: officer_move_preflight.read_host_facts(store.db, kinds))


class ProducerGate:
    """Fixture admission entry is closed and drained before inspection."""
    def __init__(self):
        self.condition = threading.Condition()
        self.accepting, self.active = True, 0
        self.stopping = threading.Event()

    @contextmanager
    def operation(self):
        with self.condition:
            if not self.accepting:
                raise RuntimeError('Fixture producers are stopped.')
            self.active += 1
        try:
            yield
        finally:
            with self.condition:
                self.active -= 1
                self.condition.notify_all()

    @contextmanager
    def stopped(self):
        with self.condition:
            self.accepting = False
            self.stopping.set()
            limit = time.monotonic() + 20
            while self.active:
                remaining = limit - time.monotonic()
                if remaining <= 0:
                    raise RuntimeError('Fixture producer did not finish.')
                self.condition.wait(remaining)
        try:
            yield
        finally:
            with self.condition:
                self.accepting = True


class PluginRetentionTests(unittest.TestCase):
    def test_real_unclaimed_plugin_row_is_not_a_plugin_claim(self):
        f = fixture(self, plugin_fixture.ClaudeModTests)
        f.enroll()
        f.request()
        self.assertEqual(inspect(f.store).reasons, (('delivery_open', 1),))

    def test_old_ordinary_claim_removed_by_retention_keeps_the_base_late_answer_refusal(self):
        f = fixture(self, plugin_fixture.ClaudeModTests)
        f.enroll()
        _, submitted = f.request()
        status, polled = f.poll()
        self.assertEqual(status, 200, polled)
        claim = polled['claim']
        self.assertIsNotNone(claim)
        self.assertEqual(claim['request_id'], submitted['request_id'])
        before = inspect(f.store)
        self.assertFalse(before.quiet)
        self.assertIn(('plugin_open', 1), before.reasons)
        with f.store.lock:
            row = next(row for row in f.store._rows() if row['request_id'] == claim['request_id'])
            self.assertIsNone(peer_lifecycle.get(f.store.db, claim['request_id']))
            f.store._prune(f.store._rows(), row['created'] + plugin_fixture.messaging.RETENTION + 1)
            self.assertIsNone(f.store.db.execute('SELECT data FROM requests WHERE id=?',
                                               (claim['request_id'],)).fetchone())
        after = inspect(f.store)
        self.assertTrue(after.quiet, after.reasons)
        status, result = f.answer(claim)
        self.assertEqual(status, 409)
        self.assertEqual(result['error'], 'Claude request does not match its original claim.')
        self.assertEqual(inspect(f.store), after)
        with f.store.lock:
            self.assertIsNone(f.store.db.execute('SELECT data FROM requests WHERE id=?',
                                               (claim['request_id'],)).fetchone())


class LateUsableReplyTests(unittest.TestCase):
    def test_retained_owner_marker_only_completion_waits_for_a_usable_reply_but_pruned_work_does_not(self):
        f = fixture(self, plugin_fixture.ClaudeModTests)
        f.enroll()
        for answer_before_retention in (True, False):
            with self.subTest(answer_before_retention=answer_before_retention):
                payload, _ = f.request('A fictional question with a late usable answer.')
                status, polled = f.poll()
                self.assertEqual(status, 200, polled)
                claim = polled['claim']
                self.assertIsNotNone(claim)
                turn = plugin_fixture.uid()
                self.assertEqual(f.event(claim, 'started', turn_id=turn)[0], 200)
                completed = f.event(claim, 'answered', turn_id=turn,
                                    answer='WATCH_REPLY ' + claim['request_id'])
                self.assertEqual(completed, (200, dict(request_id=claim['request_id'],
                                                       state='unknown', turn_id=turn)))
                with f.store.lock:
                    retained = next(row for row in f.store.mods.rows()
                                    if row['request_id'] == claim['request_id'])
                self.assertEqual((retained['execution_outcome'], retained['capture_disposition'],
                                  retained['settled']), ('completed', 'unusable', True))
                self.assertEqual(dict(inspect(f.store).reasons), dict(delivery_open=1, plugin_open=1))
                self.assertEqual(dict(inspect(f.store, put_back=True).reasons),
                                 dict(delivery_retained=1, plugin_open=1))
                if answer_before_retention:
                    late = f.answer(claim, turn, text='Fictional late usable answer.')
                    self.assertEqual(late, (200, dict(request_id=claim['request_id'],
                                                     state='answered', turn_id=turn)))
                    self.assertEqual(f.row(payload['request_id'])['reply'], 'Fictional late usable answer.')
                    self.assertTrue(inspect(f.store).quiet)
                with f.store.lock:
                    f.store._prune(f.store._rows(), retained['created'] + messaging.RETENTION + 1)
                    self.assertIsNone(f.store.db.execute('SELECT data FROM requests WHERE id=?',
                                                       (claim['request_id'],)).fetchone())
                self.assertTrue(inspect(f.store).quiet)
                self.assertTrue(inspect(f.store, put_back=True).quiet)
                status, result = f.answer(claim, turn, text='Fictional late usable answer.')
                self.assertEqual(status, 409)
                self.assertEqual(result['error'], 'Claude request does not match its original claim.')
                with f.store.lock:
                    self.assertIsNone(f.store.db.execute('SELECT data FROM requests WHERE id=?',
                                                       (claim['request_id'],)).fetchone())
                self.assertTrue(inspect(f.store).quiet)

    def test_retained_peer_unusable_completion_waits_for_a_usable_reply_but_pruned_receipt_cannot_save_it(self):
        f = fixture(self, plugin_peer_fixture.ClaudePeerBackendTests)
        f.enable_lifecycle()
        for answer_before_retention in (True, False):
            with self.subTest(answer_before_retention=answer_before_retention):
                sent = f.send('A fictional peer question with a late usable answer.')
                status, polled = f.global_poll(f.body['client_id'])
                self.assertEqual(status, 200, polled)
                claim = polled['claim']
                self.assertIsNotNone(claim)
                self.assertEqual(f.event(claim, 'started', turn_id='fictional-turn')[0], 200)
                self.assertEqual(f.completion(claim, 'unusable')[0], 200)
                with f.store.lock:
                    retained = f.peer_row(sent['request_id'])
                    life = peer_lifecycle.get(f.store.db, claim['request_id'])
                self.assertEqual((life['execution'], life['capture']), ('completed', 'unusable'))
                self.assertEqual(dict(inspect(f.store).reasons),
                                 dict(delivery_open=1, plugin_open=1, lifecycle_open=1))
                self.assertEqual(dict(inspect(f.store, put_back=True).reasons),
                                 dict(delivery_retained=1, plugin_open=1, lifecycle_open=1))
                usable_event = plugin_fixture.uid()
                if answer_before_retention:
                    late = f.completion(claim, 'answered', event_id=usable_event)
                    self.assertEqual(late, (200, dict(request_id=claim['request_id'],
                                                     state='answered', turn_id='fictional-turn')))
                    result = f.store.shared.result(sent['request_id'])
                    self.assertEqual((result['state'], result['reply']), ('answered', 'Fictional reply.'))
                    self.assertTrue(inspect(f.store).quiet)
                with f.store.lock:
                    f.store._prune(f.store._rows(), retained['created'] + messaging.RETENTION + 1)
                    self.assertIsNone(f.store.db.execute('SELECT data FROM requests WHERE id=?',
                                                       (claim['request_id'],)).fetchone())
                self.assertTrue(inspect(f.store).quiet)
                self.assertTrue(inspect(f.store, put_back=True).quiet)
                # A peer's durable claim can acknowledge the original receipt,
                # even after retention; it must never recreate the usable payload.
                late = f.completion(claim, 'answered', event_id=usable_event)
                self.assertEqual(late, (200, dict(request_id=claim['request_id'],
                                                 state='unknown', turn_id='fictional-turn')))
                with f.store.lock:
                    self.assertIsNone(f.store.db.execute('SELECT data FROM requests WHERE id=?',
                                                       (claim['request_id'],)).fetchone())
                result = f.store.shared.result(sent['request_id'])
                self.assertEqual((result['state'], result['text_preview'], result['reply']), ('expired', '', ''))
                self.assertTrue(inspect(f.store).quiet)


class IntentPreflightTests(unittest.TestCase):
    def test_real_retry_writer_leaves_pending_intent_admitting_copy_and_retry_reservation(self):
        with intent_fixture.fixture() as f:
            f.seed_unsent()
            f.prepare(retry=True)
            # The intent fixture replaces its startup lock to test lock ordering.
            # Inspection accepts only the real pair established by successful startup.
            f.store.close()
            f.store = messaging.MessagingStore(str(f.state), str(f.sessions))
            result = inspect(f.store)
            self.assertEqual(dict(result.reasons), dict(owner_intent_pending=1,
                owner_copy_admitting=1, retry_reserved=1))

    def test_invalid_utf8_intent_text_keeps_the_other_counts_in_both_scans(self):
        with intent_fixture.fixture() as f:
            f.seed_unsent()
            _, identity, _ = f.prepare(retry=True)
            f.store.close()
            f.store = messaging.MessagingStore(str(f.state), str(f.sessions))
            saved, = f.store.db.execute(
                'SELECT identity FROM owner_intents WHERE id=?', (identity.id,)).fetchone()
            alternate_encoding = saved.encode('utf-16')
            for damaged in (b'{"identity":"\xff"}', alternate_encoding):
                with f.store.lock, f.store.db:
                    f.store.db.execute('UPDATE owner_intents SET identity=CAST(? AS TEXT) WHERE id=?',
                                       (damaged, identity.id))

                for put_back in (False, True):
                    with self.subTest(put_back=put_back, alternate_encoding=damaged == alternate_encoding):
                        self.assertEqual(inspect(f.store, put_back=put_back),
                                         move_preflight.QuietResult(False, (
                                             ('intent_unreadable', 1), ('owner_copy_admitting', 1),
                                             ('retry_reserved', 1))))
                self.assertEqual(f.store.db.execute(
                    'SELECT typeof(identity),CAST(identity AS BLOB) FROM owner_intents WHERE id=?',
                    (identity.id,)).fetchone(), ('text', damaged))

            # A real BLOB keeps the existing JSON byte-decoding behavior.
            with f.store.lock, f.store.db:
                f.store.db.execute('UPDATE owner_intents SET identity=? WHERE id=?',
                                   (alternate_encoding, identity.id))
            self.assertEqual(inspect(f.store), move_preflight.QuietResult(False, (
                ('owner_copy_admitting', 1), ('owner_intent_pending', 1), ('retry_reserved', 1))))


    def test_pruned_owner_copy_with_damaged_intent_survives_real_recovery(self):
        with intent_fixture.fixture() as f:
            host, identity, _ = f.prepare()
            with f.store.lock, f.store.db:
                f.store.db.execute("UPDATE owner_intents SET identity='{}' WHERE id=?", (identity.id,))
            f.now += messaging.RETENTION + 1
            self.assertEqual(host.mirror.prune(f.now), 1)
            before = host._intent(identity.id)
            result = host.recover(f.bridge, now=f.now)
            self.assertEqual(result, [dict(request_id=identity.id, error=intent_fixture.host_module.UNAPPLIED)])
            self.assertEqual(host._intent(identity.id), before)
            self.assertIsNone(f.bridge.lookup(identity.id, identity.digest))
            f.store.close()
            f.store = messaging.MessagingStore(str(f.state), str(f.sessions))
            self.assertEqual(dict(inspect(f.store).reasons), {'intent_unreadable': 1})
            self.assertEqual(dict(inspect(f.store, put_back=True).reasons), {'intent_unreadable': 1})

    def test_retry_reservation_with_stale_context_survives_refusal_and_recovery(self):
        from duplum.owner_protocol import Refusal

        with intent_fixture.fixture() as f:
            f.seed_unsent()
            host, identity, _ = f.prepare(retry=True)
            reserved = f.source_raw()
            self.assertEqual(json.loads(reserved)['unsent']['state'], 'retrying')
            context = json.loads(host._intent(identity.id)['context'])
            context['fence'] = 'fictional-previous-boot'
            with f.store.lock, f.store.db:
                f.store.db.execute('UPDATE owner_intents SET context=? WHERE id=?',
                                   (json.dumps(context), identity.id))
            f.bridge.admit(identity, now=f.now, refusal=Refusal('generic', 409, 'Fictional refusal.'))
            host.settle(identity.id, f.bridge, now=f.now)
            self.assertIsNone(host._intent(identity.id)['source_id'])
            self.assertEqual(host.recover(f.bridge, now=f.now + messaging.RETENTION + 1), [])
            self.assertEqual(f.source_raw(), reserved)
            f.store.close()
            f.store = messaging.MessagingStore(str(f.state), str(f.sessions))
            self.assertEqual(dict(inspect(f.store).reasons), {'retry_stranded': 1})
            self.assertEqual(dict(inspect(f.store, put_back=True).reasons), {'retry_stranded': 1})


class ReadOnlyPreflightTests(unittest.TestCase):
    def test_real_move_mirror_and_payload_projection_use_the_supplied_transaction(self):
        from officer_owner_mirror import prepare_move_mirror

        with closing(sqlite3.connect(':memory:', isolation_level=None)) as db:
            db.execute('CREATE TABLE requests(id TEXT PRIMARY KEY, data TEXT NOT NULL)')
            protected = '{"attachment_owner_version":1,"body":"Fictional protected payload"}'
            db.executemany('INSERT INTO requests VALUES (?,?)', [('clear', '{}'), ('protected', protected)])
            db.execute('BEGIN IMMEDIATE')
            prepare_move_mirror(db)
            prepare_move_mirror(db)
            names = tuple(name for name, in db.execute(
                "SELECT name FROM sqlite_master WHERE name LIKE 'owner_%' ORDER BY name"))
            self.assertEqual(names, ('owner_copies', 'owner_mirror_cursor', 'owner_mirror_reports'))
            projection = officer_move_preflight.move_payload_rows(db)
            self.assertIsInstance(projection, officer_move_preflight.MoveHostProtection)
            self.assertEqual(dict((ident, (body, verdict)) for ident, body, verdict in projection.classified_rows(db)),
                             {'clear': ('{}', 0), 'protected': (None, 1)})
            db.rollback()
            self.assertEqual(db.execute("SELECT name FROM sqlite_master WHERE name LIKE 'owner_%'").fetchall(), [])
            with self.assertRaises(move_preflight.PreflightUnavailable):
                projection.classified_rows(db)

    def test_real_store_files_schema_and_rows_are_unchanged_by_inspection(self):
        f = fixture(self, guarded_fixture.MessagingGuardTests)
        identity = guarded_fixture.uid()
        f.store.claim_ask(identity, 'A fictional retained owner question.')
        f.store.submit(f.agent, 'A fictional send that was not submitted.', identity, f.agents,
                       failure={'reason': 'A fictional connection is unavailable.'})

        def files():
            root = Path(f.store.state_dir)
            # Windows denies reading the held lifetime lock; compare its presence.
            return {str(path.relative_to(root)): (None if path.name == 'officer-messages.lock'
                                                  else hashlib.sha256(path.read_bytes()).hexdigest())
                    for path in root.rglob('*') if path.is_file()}

        with f.store.lock:
            schema = f.store.db.execute('SELECT type,name,tbl_name,sql FROM sqlite_master '
                                        'ORDER BY type,name').fetchall()
            rows = f.store.db.execute('SELECT * FROM requests ORDER BY id').fetchall()
            changes = f.store.db.total_changes
        before, statements = files(), []
        f.store.db.set_trace_callback(statements.append)
        try:
            result = inspect(f.store)
            with officer_move_preflight.inspection_window(f.store, nullcontext()) as evidence:
                memberships = move_preflight.host_kept_ids(f.store.db, evidence,
                    payload_sql=payload_sql(f.store),
                    host_reader=lambda kinds: officer_move_preflight.read_host_facts(f.store.db, kinds))
        finally:
            f.store.db.set_trace_callback(None)
        self.assertTrue(result.quiet, result.reasons)
        self.assertEqual(memberships[identity], frozenset(('unsent', 'asks.id')))
        self.assertEqual(files(), before)
        self.assertTrue(statements)
        self.assertTrue(all(sql.lstrip().upper().startswith(('SELECT ', 'BEGIN', 'ROLLBACK'))
                            for sql in statements), statements)
        self.assertFalse(any(sql.lstrip().upper().startswith(('BEGIN IMMEDIATE', 'BEGIN EXCLUSIVE'))
                             for sql in statements), statements)
        with f.store.lock:
            self.assertFalse(f.store.db.in_transaction)
            self.assertEqual(f.store.db.total_changes, changes)
            self.assertEqual(f.store.db.execute('SELECT type,name,tbl_name,sql FROM sqlite_master '
                                               'ORDER BY type,name').fetchall(), schema)
            self.assertEqual(f.store.db.execute('SELECT * FROM requests ORDER BY id').fetchall(), rows)


class GuardedPreflightTests(unittest.TestCase):
    def test_started_identity_and_weakref_callback_only_match_their_own_registration(self):
        f = fixture(self, guarded_fixture.MessagingGuardTests)
        key = id(f.store)
        saved = messaging._STARTED_STORES[key]
        callback = saved[0].__callback__
        self.assertTrue(callable(callback))

        class Other:
            pass

        other = Other()
        # The assertions below operate on memory only. An identical pair
        # belongs to neither another object nor a retired startup reference.
        with patch.dict(messaging._STARTED_STORES, {key: (weakref.ref(other), saved[1], saved[2])}):
            self.assertIsNone(messaging.MessagingStore._inspection_pair(f.store))
            with self.assertRaises(move_preflight.PreflightUnavailable):
                with officer_move_preflight.inspection_window(f.store, nullcontext()):
                    self.fail('The weak reference must name this exact started object.')
        replacement = (weakref.ref(f.store), saved[1], saved[2])
        self.assertIsNot(replacement[0], saved[0])
        with patch.dict(messaging._STARTED_STORES, {key: replacement}):
            callback(saved[0])
            self.assertIs(messaging._STARTED_STORES.get(key), replacement)
            self.assertIsNotNone(messaging.MessagingStore._inspection_pair(f.store))
        with patch.dict(messaging._STARTED_STORES, {key: saved}):
            callback(saved[0])
            self.assertNotIn(key, messaging._STARTED_STORES)
            self.assertIsNone(messaging.MessagingStore._inspection_pair(f.store))
            # No garbage-collection timing is needed for the empty case.
            try:
                callback(saved[0])
            except Exception as error:
                self.fail('An already removed registration callback raised: ' + type(error).__name__)
        self.assertIs(messaging.MessagingStore._inspection_pair(f.store)[0], saved[1])

    def test_uninitialized_subclass_and_copied_stores_cannot_issue_during_a_real_crossing(self):
        f = fixture(self, guarded_fixture.MessagingGuardTests)
        guarded_fixture.one_thread(self)
        ledger = f.installed()
        admission = guarded_fixture.admission(f.agent)
        paused, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        errors = []

        def stop_before_host_write(*args, **kwargs):
            self.assertTrue(f.store.lock._is_owned())
            self.assertFalse(f.store.db.in_transaction)
            paused.set()
            if not release.wait(20):
                raise RuntimeError('Fixture pause did not end.')
            raise RuntimeError('Fictional host write refused after reservation.')

        def admit():
            try:
                ledger.admit(admission, now_ms=int(time.time() * 1000))
            except BaseException as error:
                errors.append(error)

        class OverrideStore(messaging.MessagingStore):
            def _inspection_pair(self):
                return self.db, self.lock

        class ClassSpoof:
            @property
            def __class__(self):
                return messaging.MessagingStore

        with patch.object(ledger, '_admit_reserved', side_effect=stop_before_host_write):
            writer = threading.Thread(target=admit)
            writer.start()
            self.addCleanup(writer.join, 20)
            self.addCleanup(release.set)
            self.assertTrue(paused.wait(10))
            exact = object.__new__(messaging.MessagingStore)
            subclass = object.__new__(OverrideStore)
            shallow = copy.copy(f.store)
            # Preserve uncopyable connection/lock fields explicitly; deepcopy still
            # creates a distinct store object, not a successful startup registration.
            deep = copy.deepcopy(f.store, {id(value): value for value in vars(f.store).values()})
            spoof = ClassSpoof()
            for kind, forged in (('uninitialized', exact), ('overriding subclass', subclass),
                                 ('shallow copy', shallow), ('deep copy', deep), ('class spoof', spoof)):
                forged.db, forged.lock = f.store.db, threading.RLock()
                with self.subTest(kind=kind):
                    self.assertIsNone(messaging.MessagingStore._inspection_pair(forged))
                    with self.assertRaises(move_preflight.PreflightUnavailable):
                        with officer_move_preflight.inspection_window(forged, nullcontext()):
                            self.fail('A copied or uninitialized store must not issue evidence.')
            with self.assertRaises(OSError):
                second = f.open_store()
                self.addCleanup(second.close)
            release.set()
            writer.join(20)
            self.assertFalse(writer.is_alive())
        self.assertEqual(len(errors), 1, errors)
        self.assertIsInstance(errors[0], RuntimeError)
        self.assertIn('Fictional host write refused', str(errors[0]))
        with officer_move_preflight.inspection_window(f.store, nullcontext()) as evidence:
            self.assertTrue(move_preflight.quiet_check(f.store.db, evidence,
                payload_sql=payload_sql(f.store),
                host_reader=lambda kinds: officer_move_preflight.read_host_facts(f.store.db, kinds)).quiet)
        self.assertEqual(move_preflight.quiet_check(f.store.db, evidence,
                         payload_sql=payload_sql(f.store)).reasons, (('could_not_establish', 1),))

    def test_real_startup_pair_rejects_connection_and_lock_replacement(self):
        f = fixture(self, guarded_fixture.MessagingGuardTests)
        pair = messaging.MessagingStore._inspection_pair(f.store)
        self.assertIs(pair[0], f.store.db)
        self.assertIs(pair[1], f.store.lock)
        with officer_move_preflight.inspection_window(f.store, nullcontext()) as evidence:
            for field in ('db', 'lock'):
                original = getattr(f.store, field)
                try:
                    setattr(f.store, field, object() if field == 'db' else threading.RLock())
                    with self.subTest(field=field):
                        self.assertIsNone(messaging.MessagingStore._inspection_pair(f.store))
                        with self.assertRaises(move_preflight.PreflightUnavailable):
                            with officer_move_preflight.inspection_window(f.store, nullcontext()):
                                self.fail('Changing the startup pair must not authorize another pair.')
                        self.assertEqual(move_preflight.quiet_check(pair[0], evidence,
                            payload_sql=payload_sql(f.store)).reasons, (('could_not_establish', 1),))
                finally:
                    setattr(f.store, field, original)
            self.assertTrue(move_preflight._valid(pair[0], evidence))

    def test_closed_store_cannot_issue_an_inspection_window(self):
        f = fixture(self, guarded_fixture.MessagingGuardTests)
        closed = f.store
        f.close_store()
        self.assertIsNone(messaging.MessagingStore._inspection_pair(closed))
        with self.assertRaises(move_preflight.PreflightUnavailable):
            with officer_move_preflight.inspection_window(closed, nullcontext()):
                self.fail('A closed store must not issue evidence.')

    def test_registration_is_not_published_before_the_final_constructor_step_succeeds(self):
        f = fixture(self, guarded_fixture.MessagingGuardTests)
        failed = object.__new__(messaging.MessagingStore)
        # The ordinary constructor failure handler closes its own connection and
        # lifetime lock. The fixture uses a separate disposable state folder.
        with patch.object(messaging.claude_mod.ClaudeMod, 'bind_bridges',
                          side_effect=RuntimeError('Fictional final startup refusal.')):
            with self.assertRaisesRegex(RuntimeError, 'Fictional final startup refusal'):
                messaging.MessagingStore.__init__(failed, str(f.state / 'failed-final-step'), str(f.sessions))
        self.assertIsNone(failed.owner_fd)
        self.assertIsNone(messaging.MessagingStore._inspection_pair(failed))
        with self.assertRaises(move_preflight.PreflightUnavailable):
            with officer_move_preflight.inspection_window(failed, nullcontext()):
                self.fail('Only a fully completed startup may issue inspection evidence.')

    def test_failed_constructor_cannot_issue_even_with_a_real_connection_and_private_lock(self):
        f = fixture(self, guarded_fixture.MessagingGuardTests)
        failed = object.__new__(messaging.MessagingStore)
        # Fail before opening a database or lifetime lock; this needs no private
        # callback API and cannot leave a partially opened fixture behind.
        with patch.object(messaging, 'private_state_folder', side_effect=OSError('Fictional startup refusal.')):
            with self.assertRaisesRegex(OSError, 'Fictional startup refusal'):
                messaging.MessagingStore.__init__(failed, str(f.state), str(f.sessions))
        failed.db, failed.lock = f.store.db, threading.RLock()
        self.assertIsNone(messaging.MessagingStore._inspection_pair(failed))
        with self.assertRaises(move_preflight.PreflightUnavailable):
            with officer_move_preflight.inspection_window(failed, nullcontext()):
                self.fail('A failed startup must not issue evidence.')

    def test_live_prefix_then_admission_crossing_cannot_issue_a_window_until_it_finishes(self):
        f = fixture(self, guarded_fixture.MessagingGuardTests)
        guarded_fixture.one_thread(self)
        ledger = f.installed()
        admission = guarded_fixture.admission(f.agent)
        paused, release, issued = threading.Event(), threading.Event(), threading.Event()
        self.addCleanup(release.set)
        gate, results, errors, evidence_values = ProducerGate(), [], [], []

        def stop_before_host_write(*args, **kwargs):
            self.assertTrue(f.store.lock._is_owned())
            self.assertFalse(f.store.db.in_transaction)
            self.assertEqual(f.store.db.execute('SELECT class FROM foreign_ids WHERE id=?',
                                               (admission.owner_request_id,)).fetchone(), ('attachment',))
            paused.set()
            if not release.wait(20):
                raise RuntimeError('Fixture pause did not end.')
            raise RuntimeError('Fictional host write refused after the permanent reservation.')

        def admit():
            try:
                with gate.operation():
                    ledger.admit(admission, now_ms=int(time.time() * 1000))
            except BaseException as error:
                errors.append(error)

        def inspect_after_drain():
            try:
                with officer_move_preflight.inspection_window(f.store, gate.stopped()) as evidence:
                    issued.set()
                    evidence_values.append(evidence)
                    results.append(move_preflight.quiet_check(f.store.db, evidence,
                        payload_sql=payload_sql(f.store),
                        host_reader=lambda kinds: officer_move_preflight.read_host_facts(f.store.db, kinds)))
            except BaseException as error:
                errors.append(error)

        with patch.object(ledger, '_admit_reserved', side_effect=stop_before_host_write):
            writer = threading.Thread(target=admit)
            writer.start()
            self.addCleanup(writer.join, 20)
            self.assertTrue(paused.wait(10))
            for substitute in (threading.RLock(), threading.Condition()):
                with self.subTest(substitute=type(substitute).__name__), self.assertRaises(move_preflight.PreflightUnavailable):
                    with move_preflight.inspection_window(f.store.db, substitute, nullcontext()):
                        self.fail('A substitute lock must not issue evidence during a crossing.')
                forged = SimpleNamespace(db=f.store.db, lock=substitute)
                with self.assertRaises(move_preflight.PreflightUnavailable):
                    with officer_move_preflight.inspection_window(forged, nullcontext()):
                        self.fail('A substitute store must not register a lock.')
            absent = move_preflight.quiet_check(f.store.db, payload_sql=payload_sql(f.store))
            self.assertEqual(absent.reasons, (('could_not_establish', 1),))
            reader = threading.Thread(target=inspect_after_drain)
            reader.start()
            self.addCleanup(reader.join, 20)
            self.assertTrue(gate.stopping.wait(10))
            self.assertFalse(issued.is_set())
            release.set()
            writer.join(20)
            reader.join(20)
            self.assertFalse(writer.is_alive())
            self.assertFalse(reader.is_alive())
        self.assertEqual(len(errors), 1, errors)
        self.assertIsInstance(errors[0], RuntimeError)
        self.assertIn('Fictional host write refused', str(errors[0]))
        self.assertEqual(len(results), 1)
        self.assertTrue(results[0].quiet, results[0].reasons)
        stale = move_preflight.quiet_check(f.store.db, evidence_values[0], payload_sql=payload_sql(f.store))
        self.assertEqual(stale.reasons, (('could_not_establish', 1),))
        with f.store.lock:
            self.assertEqual(f.store.db.execute('SELECT class FROM foreign_ids WHERE id=?',
                                               (admission.owner_request_id,)).fetchone(), ('attachment',))
            self.assertIsNone(f.store.db.execute('SELECT owner_request_id FROM owner_attachment_links '
                                                'WHERE owner_request_id=?',
                                                (admission.owner_request_id,)).fetchone())

    def test_host_only_attachment_claim_and_unacknowledged_outcome_do_not_block_the_move(self):
        f = fixture(self, guarded_fixture.MessagingGuardTests)
        ledger = f.installed()
        admission = guarded_fixture.admission(f.agent)
        now = int(time.time() * 1000)
        receipt = ledger.admit(admission, now_ms=now)
        claim = ledger.record_claim(admission.owner_request_id, receipt['admission_digest'], now_ms=now + 1)
        self.assertTrue(claim['new_claim'])
        result = inspect(f.store)
        self.assertTrue(result.quiet, result.reasons)
        self.assertEqual(ledger.status(admission.owner_request_id)['state'], 'delivery_pending')

    def test_moving_owner_row_linked_to_protected_host_id_stays_set_aside(self):
        f = fixture(self, guarded_fixture.MessagingGuardTests)
        ledger = f.installed()
        protected = guarded_fixture.admission(f.agent)
        ledger.admit(protected, now_ms=int(time.time() * 1000))
        ident = guarded_fixture.uid()
        f.store.claim_ask(ident, 'A fictional retained question.')
        f.store.submit(f.agent, 'A fictional send.', ident, f.agents)
        with f.store.lock:
            row = next(row for row in f.store._rows() if row['request_id'] == ident)
            row.update(launched=True, state='failed', execution_outcome='dropped',
                       error='Codex could not be launched; nothing was sent.')
            f.store._save(row)
            # Contradictory legacy data: current admission cannot create it.
            f.store.db.execute('INSERT INTO owner_attachment_links SELECT ?,record FROM owner_attachment_links '
                               'WHERE owner_request_id=?', (ident, protected.owner_request_id))
            f.store.db.commit()
            self.assertNotIn(ident, {row['request_id'] for row in f.store._rows()})
        self.assertEqual(inspect(f.store).reasons, (('cross_column_quarantine', 1),))


class NativeClaimTests(unittest.TestCase):
    def test_real_antigravity_claim_blocks_only_while_report_can_complete(self):
        f = fixture(self, native_fixture.AntigravityMessagesTests)
        ident = f.queue()
        claim = f.service.poll()
        self.assertEqual(claim['request_id'], ident)
        self.assertIn(('antigravity_open', 1), inspect(f.store).reasons)
        with f.store.lock:
            row = f.row(ident)
            f.store._prune(f.store._rows(), row['created'] + plugin_fixture.messaging.RETENTION + 1)
            self.assertIsNone(f.store.db.execute('SELECT data FROM requests WHERE id=?', (ident,)).fetchone())
        result = inspect(f.store)
        self.assertTrue(result.quiet, result.reasons)
        for outcome in ('accepted', 'failed', 'unknown'):
            with self.subTest(outcome=outcome), self.assertRaises(native_fixture.peer_bridge.PeerError) as error:
                f.service.report(ident, claim['token'], outcome)
            self.assertEqual(error.exception.status, 409)
            self.assertEqual(str(error.exception), 'The delivery is no longer retained.')
        self.assertEqual(inspect(f.store), result)


class PeerLifecycleTests(unittest.TestCase):
    @unittest.skipUnless(plugin_fixture.messaging.codex_records_checkable(),
                         'Native transcript capture is unavailable on this platform.')
    def test_real_capture_candidate_waits_for_publication_even_after_the_turn_ends(self):
        f = fixture(self, shared_fixture.SharedTests)
        sent = f.send()
        f.tick()  # The fixture replaces the provider process with a stand-in.
        row = f.row(sent['request_id'])
        f.answer(row)
        with f.store.lock:
            f.store._poll(row)
            f.store._save(row)
            self.assertEqual(row['state'], 'quarantined')
            self.assertEqual(row['candidate_reply'], 'Answer.')
            self.assertEqual(peer_lifecycle.get(f.store.db, row['request_id'])['execution'], 'completed')
        result = inspect(f.store)
        self.assertIn(('candidate_pending', 1), result.reasons)
        self.assertIn(('lifecycle_open', 1), result.reasons)
        with f.store.lock:
            f.store._prune(f.store._rows(), row['created'] + plugin_fixture.messaging.RETENTION + 1)
            self.assertIsNone(f.store.db.execute('SELECT 1 FROM requests WHERE id=?', (row['request_id'],)).fetchone())
        f.tick()  # The real worker cannot select a candidate whose body is gone.
        with f.store.lock:
            self.assertIsNone(f.store.db.execute('SELECT 1 FROM requests WHERE id=?', (row['request_id'],)).fetchone())
        self.assertTrue(inspect(f.store).quiet)

    def test_real_peer_admission_blocks_until_its_never_launched_drop_is_recorded(self):
        f = fixture(self, shared_fixture.SharedTests)
        sent = f.send()
        result = inspect(f.store)
        self.assertIn(('lifecycle_open', 1), result.reasons)
        with f.store.lock:
            row = f.row(sent['request_id'])
            row.update(state='failed', error='Fictional request failed before delivery.')
            f.store._save(row)
            self.assertEqual(peer_lifecycle.get(f.store.db, row['request_id'])['execution'], 'dropped')
        result = inspect(f.store)
        self.assertTrue(result.quiet, result.reasons)


class InboxPreflightTests(unittest.TestCase):
    def test_real_inbox_queue_and_claim_block_until_the_reply_is_recorded(self):
        f = fixture(self, inbox_fixture.InboxTests)
        arguments = f.send_args()
        f.result('send_inbox_message', arguments)
        self.assertIn(('inbox_open', 1), inspect(f.store).reasons)
        claim = f.claim_args(arguments['request_id'])
        f.result('claim_inbox_message', claim, recv=f.config)
        self.assertIn(('inbox_open', 1), inspect(f.store).reasons)
        f.result('answer_inbox_message', dict(claim, answer='Fictional completed reply.'), recv=f.config)
        result = inspect(f.store)
        self.assertTrue(result.quiet, result.reasons)


if __name__ == '__main__':
    unittest.main()
