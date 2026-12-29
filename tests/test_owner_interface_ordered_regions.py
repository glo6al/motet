"""Owner-interface order on fixture files, with native actions recorded only.

Local core calls use the lifetime endpoint; native callbacks keep the host.
The explicit bridge/opening adapters below qualify crossing order; they do not
activate production split routing or qualify a provider delivery.
"""
from contextlib import closing, contextmanager
import json
from pathlib import Path
import sqlite3
import sys
import threading
import unittest
from unittest.mock import patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import peer_admin as admin
import test_peer_ordered_regions as peers
from duplum import delivery_records, owner_api, owner_admin_records, peer_bridge, peer_lifecycle, peer_progress


REGIONS = (
    ('O01', 'hold'), ('O02', 'hold'), ('O03', 'hold'),
    ('O04', 'waiting'), ('O05', 'waiting'), ('O06', 'waiting'),
    ('O07', 'waiting'), ('O08', 'hold'), ('O09', 'clockless'),
    ('O10', 'due'), ('OP01', 'waiting'),
)


class OpeningHost:
    """One stable fixture issuer with D records and the real host's callbacks."""
    def __init__(self, store):
        self.store = store

    def __getattr__(self, name):
        if name in ('db', 'lock'):
            return getattr(self.store.bridge_host, name)
        return getattr(self.store, name)


@contextmanager
def owner_fixture(split=False, shape='hold'):
    """Real admission/lifecycle/progress writers; no native process is started.

    The peer fixture's declared native preflight is a setup seam. The current
    tracked Open pin below is a real temporary file, read by the normal bounded
    pinned reader. Neither setup claims an actual provider acceptance.
    """
    with peers.peer_fixture(split, 'shared') as f:
        f.owner, f.open_host = f.store.bridge_host, OpeningHost(f.store)
        tid = f.db.execute('SELECT transport_id FROM shared_bridge_requests WHERE client_id=?',
                           (f.shared_id,)).fetchone()[0]
        row = json.loads(f.db.execute('SELECT data FROM requests WHERE id=?', (tid,)).fetchone()[0])
        f.transport_id = tid
        native = f.root / 'sessions' / ('rollout-' + row['agent'][2:] + '.jsonl')
        native.write_text(json.dumps({'type': 'session_meta', 'payload': {
            'id': row['agent'][2:], 'cwd': str(f.root), 'source': 'vscode'}}) + '\n', encoding='utf-8')
        st = native.stat()
        row.update(path=str(native), device=st.st_dev, inode=st.st_ino, cursor=st.st_size,
                   target_project=str(f.root), launched=True,
                   state='queued' if shape == 'waiting' else 'unknown')
        f.native, f.row, f.opened = native, row, []
        f.now = row['created'] + 2
        records = delivery_records.DeliveryRecords._borrowed(f.db)
        with patch.object(owner_api.time, 'time', side_effect=lambda: f.now):
            with f.h, f.d, f.db:
                records.shared_set_launched(row['created'] + 1, tid)
                records.update_delivery_request(json.dumps(row), tid)
                peer_lifecycle.reconcile(f.db, row)
                if shape == 'waiting':
                    peer_progress.record(f.db, tid, 'accepted', agent=row['agent'], created=row['created'],
                                         binding={}, fresh=True, clock=lambda: f.now)
                if shape == 'clockless':
                    current = peer_lifecycle.get(f.db, tid)
                    evidence = dict(current['evidence'])
                    evidence.pop('release', None)
                    values = (tid, current['agent'], current['created'], current['execution'],
                              current['capture'], json.dumps(evidence, sort_keys=True))
                    records.execution_replace(values + values)
            current = peer_lifecycle.get(f.db, tid)
            f.deadline = peer_lifecycle.release_due(current['evidence'])
            f.now += peer_lifecycle.WAIT_GRACE + 1 if shape == 'waiting' else 1
            if shape == 'due':
                f.now = f.deadline + 1
            f.item_id = owner_api._held_id(10, tid, tid)
            f.store.codex_app_running = lambda: True
            f.store.codex_open = f.opened.append
            f.base_payload = f.db.execute('SELECT data FROM requests WHERE id=?', (tid,)).fetchone()[0]
            f.base_execution = f.db.execute('SELECT request_id,agent,created,execution,capture,evidence '
                                          'FROM peer_execution WHERE request_id=?', (tid,)).fetchone()
            with f.h, f.store.db:
                f.store.db.execute('INSERT INTO requests VALUES (?,?)',
                    ('fictional-host-note', '{"origin":"owner","note":"Fictional host annotation"}'))
            f.host_note = f.store.db.execute('SELECT data FROM requests WHERE id=?',
                                           ('fictional-host-note',)).fetchone()
            def restore():
                with f.h, f.d, f.db:
                    records.update_delivery_request(f.base_payload, tid)
                    records.execution_replace(f.base_execution + f.base_execution)
                    f.db.execute('DELETE FROM peer_execution_events WHERE request_id=?', (tid,))
                f.opened.clear()
            def observe(sql, params=()):
                with closing(sqlite3.connect(str(f.db_path), timeout=.05)) as db:
                    return db.execute(sql, params).fetchall()
            f.restore, f.observe = restore, observe
            yield f


def owner_action(f, region, *, full_host=False):
    store = f.store if full_host else f.owner
    selector = {'transport_id': f.transport_id}
    if region == 'O01':
        return lambda: owner_api.inspect(store, selector)
    if region == 'O02':
        return lambda: owner_api.held_state(store, {})
    if region == 'O03':
        data = dict(selector, agent=f.row['agent'], confirm=owner_api.CONFIRM)
        return lambda: owner_api.retire(store, data)
    if region == 'O04':
        cursor = f"{f.row['created'] - 1!r}:" + str(uuid.UUID(int=0))
        return lambda: owner_api.waiting_state(store, {'cursor': cursor})
    if region == 'O05':
        return lambda: owner_api.waiting_items(store, f.now, limit=32)
    if region in ('O06', 'OP01'):
        # O06 has no independent D lock: exercise its legitimate opener parent.
        return lambda: admin.open_waiting(f.store if full_host else f.open_host, {'item_id': f.item_id})
    if region == 'O07':
        return lambda: owner_api.dismiss_waiting(store, {'item_id': f.item_id})
    if region in ('O08', 'O09'):
        return lambda: owner_api.release_due(store, owner_api.ReleaseClock(), f.now)
    if region == 'O10':
        return lambda: owner_api._automatic_retire(store, f.transport_id, f.deadline)
    raise ValueError(region)


class OwnerInterfaceOrderTests(unittest.TestCase):
    def locked(self, f):
        self.assertGreater(f.h.depth, 0, 'Owner operation lacks H.')
        self.assertGreater(f.d.depth, 0, 'Owner operation lacks D.')

    def unchanged_host(self, f):
        self.assertEqual(f.store.db.execute('SELECT data FROM requests WHERE id=?',
                                          ('fictional-host-note',)).fetchone(), f.host_note)
        self.assertFalse(f.db.in_transaction or f.store.db.in_transaction)
        self.assertEqual((f.h.depth, f.d.depth), (0, 0))

    def test_real_owner_regions_reach_their_callbacks_and_statements_under_both_locks(self):
        for split in (False, True):
            for region, shape in REGIONS:
                with self.subTest(split=split, region=region), owner_fixture(split, shape) as f:
                    calls = []
                    payload = f.store._peer_payload
                    candidates = owner_admin_records.OwnerAdminOperations.release_candidates
                    update = owner_admin_records.OwnerAdminOperations.update_release_evidence
                    insert = delivery_records.DeliveryRecords.execution_insert_event
                    def read(ident):
                        self.locked(f)
                        calls.append(('payload', ident))
                        return payload(ident)
                    def released(view):
                        self.locked(f)
                        self.assertIs(view.db, f.db)
                        calls.append(('release_candidates', None))
                        return candidates(view)
                    def updated(view, *args):
                        self.locked(f)
                        self.assertTrue(f.db.in_transaction)
                        calls.append(('release_clock', None))
                        return update(view, *args)
                    def journal(view, *args):
                        self.locked(f)
                        self.assertTrue(f.db.in_transaction)
                        calls.append(('journal', None))
                        return insert(view, *args)
                    with patch.object(f.store, '_peer_payload', side_effect=read), \
                            patch.object(owner_admin_records.OwnerAdminOperations, 'release_candidates', released), \
                            patch.object(owner_admin_records.OwnerAdminOperations, 'update_release_evidence', updated), \
                            patch.object(delivery_records.DeliveryRecords, 'execution_insert_event', journal):
                        result = owner_action(f, region)()
                    wanted = 'release_candidates' if region == 'O08' else (
                        'release_clock' if region == 'O09' else 'journal' if region in ('O06', 'OP01') else 'payload')
                    self.assertIn(wanted, [kind for kind, _ in calls])
                    if region in ('O06', 'OP01'):
                        self.assertEqual(result, {'status': 'opened', 'message': ''})
                        self.assertEqual(f.opened, ['codex://threads/' + f.row['agent'][2:]])
                    self.unchanged_host(f)

    def test_shared_reservation_scopes_add_no_sql_or_lock_acquisition(self):
        for region, shape in REGIONS:
            with self.subTest(region=region), owner_fixture(False, shape) as f:
                service = type(f.store.reservation)
                original = service.host_scope
                calls, statements = [], []
                f.db.set_trace_callback(statements.append)
                @contextmanager
                def observed(reservation):
                    before = list(f.events), list(statements)
                    with original(reservation):
                        self.assertEqual((f.events, statements), before)
                        calls.append(True)
                        try:
                            yield
                        finally:
                            after = list(f.events), list(statements)
                    self.assertEqual((f.events, statements), after)
                try:
                    with patch.object(service, 'host_scope', observed):
                        owner_action(f, region, full_host=True)()
                finally:
                    f.db.set_trace_callback(None)
                self.assertTrue(calls)
                self.unchanged_host(f)

    def test_release_snapshot_ends_before_parsing_and_clock_update_is_a_separate_region(self):
        for shape in ('hold', 'clockless'):
            with self.subTest(shape=shape), owner_fixture(True, shape) as f:
                raw = f.base_execution[-1]
                real_loads = owner_api.json.loads
                parsed = []
                def loads(value, *args, **kwargs):
                    if value == raw:
                        parsed.append((f.h.depth, f.d.depth, f.db.in_transaction))
                    return real_loads(value, *args, **kwargs)
                with patch.object(owner_api.json, 'loads', side_effect=loads):
                    owner_api.release_due(f.owner, owner_api.ReleaseClock(), f.now)
                self.assertTrue(parsed)
                self.assertEqual(parsed[0], (0, 0, False))
                self.unchanged_host(f)

    def test_original_writer_boundaries_commit_and_rollback_on_the_delivery_file(self):
        operations = delivery_records.DeliveryRecords
        admin_operations = owner_admin_records.OwnerAdminOperations
        for split in (False, True):
            for region, shape in (('O03', 'hold'), ('O07', 'waiting'), ('O09', 'clockless'),
                                  ('O10', 'due'), ('O06', 'waiting')):
                with self.subTest(split=split, region=region), owner_fixture(split, shape) as f:
                    for fault in ('normal', 'body', 'commit-before', 'commit-after'):
                        with self.subTest(fault=fault):
                            f.restore()
                            failure = sqlite3.OperationalError('Fictional owner boundary failure.')
                            commit, rollback = operations.peer_commit, operations.peer_rollback
                            target_type, target_name = ((admin_operations, 'update_release_evidence') if region == 'O09'
                                else (operations, 'execution_insert_event') if region == 'O06'
                                else (operations, 'execution_retire'))
                            write = getattr(target_type, target_name)
                            boundaries, during = [], []
                            sql = ("SELECT COUNT(*) FROM peer_execution_events WHERE request_id=? AND kind='owner_opened'"
                                   if region == 'O06' else 'SELECT execution,evidence FROM peer_execution WHERE request_id=?')
                            before = f.observe(sql, (f.transport_id,))
                            def written(view, *args):
                                self.locked(f)
                                self.assertIs(view.db, f.db)
                                result = write(view, *args)
                                during.append(f.observe(sql, (f.transport_id,)))
                                if fault == 'body':
                                    raise failure
                                return result
                            def committed(view):
                                self.locked(f)
                                boundaries.append('commit')
                                self.assertEqual(f.observe(sql, (f.transport_id,)), before)
                                if fault == 'commit-before':
                                    raise failure
                                result = commit(view)
                                if fault == 'commit-after':
                                    raise failure
                                return result
                            def rolled_back(view):
                                self.locked(f)
                                boundaries.append('rollback')
                                return rollback(view)
                            with patch.object(target_type, target_name, written), \
                                    patch.object(operations, 'peer_commit', committed), \
                                    patch.object(operations, 'peer_rollback', rolled_back):
                                if fault != 'normal' and region not in ('O06', 'O09'):
                                    with self.assertRaises(sqlite3.OperationalError) as caught:
                                        owner_action(f, region)()
                                    self.assertIs(caught.exception, failure)
                                else:
                                    result = owner_action(f, region)()
                                    if region == 'O06':
                                        self.assertEqual(result, {'status': 'opened', 'message': ''})
                                        self.assertEqual(len(f.opened), 1)
                            self.assertTrue(during)
                            self.assertTrue(all(value == before for value in during))
                            self.assertEqual(boundaries, ['commit'] if fault == 'normal' else (
                                ['rollback'] if fault == 'body' else ['commit', 'rollback']))
                            after = f.observe(sql, (f.transport_id,))
                            self.assertEqual(after == before, fault in ('body', 'commit-before'))
                            self.unchanged_host(f)

    def test_click_keeps_one_issuer_and_proof_before_launch_and_journal(self):
        for split in (False, True):
            with self.subTest(split=split), owner_fixture(split, 'waiting') as f:
                order, issued, receivers = [], [], []
                verify, prepare, recheck, record = admin._caught_up, admin.prepare_open, admin.verify_open, admin.record_opened
                def checked(store, row, name):
                    self.assertIs(store, f.open_host)
                    self.locked(f)
                    order.append('verify')
                    return verify(store, row, name)
                def prepared(store, data, verifier):
                    self.assertIs(store, f.store.bridge_host)
                    receivers.append(store)
                    result = prepare(store, data, verifier)
                    issued.append(result)
                    return result
                def verified(store, preparation, verifier):
                    self.assertIs(store, f.store.bridge_host)
                    receivers.append(store)
                    return recheck(store, preparation, verifier)
                def running():
                    self.locked(f)
                    order.append('running')
                    return True
                def launch(uri):
                    self.locked(f)
                    order.append('launch')
                    self.assertEqual(f.observe("SELECT COUNT(*) FROM peer_execution_events WHERE kind='owner_opened'"), [(0,)])
                    f.opened.append(uri)
                def recorded(store, preparation):
                    self.locked(f)
                    self.assertIs(store, f.owner)
                    receivers.append(store)
                    self.assertIs(preparation, issued[0])
                    order.append('record')
                    return record(store, preparation)
                f.store.codex_app_running, f.store.codex_open = running, launch
                with patch.object(admin, '_caught_up', side_effect=checked), \
                        patch.object(admin, 'prepare_open', side_effect=prepared), \
                        patch.object(admin, 'verify_open', side_effect=verified), \
                        patch.object(admin, 'record_opened', side_effect=recorded):
                    self.assertEqual(owner_action(f, 'OP01')(), {'status': 'opened', 'message': ''})
                self.assertEqual(len(receivers), 3)
                self.assertTrue(all(receiver is f.store.bridge_host for receiver in receivers))
                self.assertEqual(order, ['verify', 'running', 'verify', 'launch', 'record'])
                self.assertEqual(f.opened, ['codex://threads/' + f.row['agent'][2:]])
                with self.assertRaises(peer_bridge.PeerError) as caught:
                    admin.record_opened(f.owner, issued[0])
                self.assertEqual(caught.exception.status, 409)
                self.unchanged_host(f)

    def test_click_rechecks_after_app_check_and_refuses_a_late_native_start(self):
        for split in (False, True):
            with self.subTest(split=split), owner_fixture(split, 'waiting') as f:
                def running():
                    self.locked(f)
                    with f.native.open('ab') as source:
                        source.write(json.dumps({'type': 'event_msg', 'payload': {
                            'type': 'task_started', 'turn_id': 'fictional-late-turn'}}).encode() + b'\n')
                    return True
                f.store.codex_app_running = running
                self.assertEqual(owner_action(f, 'OP01')()['status'], 'not_opened')
                self.assertEqual(f.opened, [])
                self.assertEqual(f.observe("SELECT COUNT(*) FROM peer_execution_events WHERE kind='owner_opened'"), [(0,)])
                self.unchanged_host(f)

    def test_owner_read_errors_keep_the_original_exception_and_missing_table_translation(self):
        for region, shape, target_name in (('O01', 'hold', 'payload'), ('O02', 'hold', 'payload'),
                                           ('O04', 'waiting', 'waiting_candidates'),
                                           ('O05', 'waiting', 'waiting_candidates'),
                                           ('O08', 'hold', 'release_candidates')):
            with self.subTest(region=region), owner_fixture(True, shape) as f:
                failure = sqlite3.OperationalError('database is locked')
                target = f.store if target_name == 'payload' else owner_admin_records.OwnerAdminOperations
                attribute = '_peer_payload' if target_name == 'payload' else target_name
                def refused(*args, **kwargs):
                    self.locked(f)
                    raise failure
                with patch.object(target, attribute, side_effect=refused):
                    with self.assertRaises(sqlite3.OperationalError) as caught:
                        owner_action(f, region)()
                self.assertIs(caught.exception, failure)
                if region == 'O05':
                    missing = sqlite3.OperationalError('no such table: fictional_missing_table')
                    with patch.object(target, attribute, side_effect=missing):
                        with self.assertRaises(owner_api.ReadUnavailable) as caught:
                            owner_action(f, region)()
                    self.assertIs(caught.exception.__cause__, missing)
                self.unchanged_host(f)

    def test_every_owner_region_has_a_bounded_host_first_trial_twenty_times(self):
        for region, shape in REGIONS:
            with self.subTest(region=region), owner_fixture(True, shape) as f:
                for iteration in range(20):
                    with self.subTest(iteration=iteration):
                        f.restore()
                        self.host_first(f, owner_action(f, region), after_snapshot=region == 'O09')

    def test_every_owner_region_excludes_a_host_contender_until_the_actor_exits_twenty_times(self):
        for region, shape in REGIONS:
            with self.subTest(region=region), owner_fixture(True, shape) as f:
                for iteration in range(20):
                    with self.subTest(iteration=iteration):
                        f.restore()
                        paused, release, attempted, entered = (threading.Event() for _ in range(4))
                        actor_done, contender_done = threading.Event(), threading.Event()
                        errors, results, observations, callbacks = [], [], [], []
                        if region == 'O08':
                            target, attribute = owner_admin_records.OwnerAdminOperations, 'release_candidates'
                        elif region == 'O09':
                            target, attribute = owner_admin_records.OwnerAdminOperations, 'update_release_evidence'
                        elif region == 'O06':
                            target, attribute = delivery_records.DeliveryRecords, 'execution_insert_event'
                        else:
                            target = f.store
                            attribute = 'codex_app_running' if region == 'OP01' else '_peer_payload'
                        original = getattr(target, attribute)
                        def observed(*args, **kwargs):
                            if threading.current_thread() is actor:
                                self.locked(f)
                            result = original(*args, **kwargs)
                            if threading.current_thread() is actor and not paused.is_set():
                                self.locked(f)
                                if region in ('O03', 'O06', 'O07', 'O09', 'O10'):
                                    self.assertTrue(f.db.in_transaction)
                                callbacks.append(attribute)
                                paused.set()
                                self.assertTrue(release.wait(3), 'Owner actor did not receive its bounded release signal.')
                            return result
                        def before_host():
                            if threading.current_thread() is contender and not attempted.is_set():
                                self.assertEqual(f.d.depth, 0, 'Host contender tried H while already holding D.')
                                attempted.set()
                        def run_actor():
                            try:
                                results.append(owner_action(f, region)())
                            except BaseException as error:
                                errors.append(error)
                                paused.set()
                            finally:
                                actor_done.set()
                        def run_contender():
                            try:
                                with f.h:
                                    entered.set()
                                    self.assertFalse(f.db.in_transaction, 'H was released before the original transaction exited.')
                                    with f.d:
                                        self.locked(f)
                                        if region in ('O06', 'OP01'):
                                            rows = f.observe("SELECT COUNT(*) FROM peer_execution_events "
                                                "WHERE request_id=? AND kind='owner_opened'", (f.transport_id,))
                                            self.assertEqual(rows, [(1,)])
                                        else:
                                            rows = f.observe('SELECT execution,evidence FROM peer_execution WHERE request_id=?',
                                                             (f.transport_id,))
                                            self.assertEqual(len(rows), 1)
                                            if region in ('O03', 'O07', 'O10'):
                                                self.assertEqual(rows[0][0], 'retired')
                                            if region == 'O09':
                                                self.assertIsNotNone(peer_lifecycle.release_clock(json.loads(rows[0][1])))
                                        observations.append(rows)
                            except BaseException as error:
                                errors.append(error)
                            finally:
                                contender_done.set()
                        actor = threading.Thread(target=run_actor, daemon=True)
                        contender = threading.Thread(target=run_contender, daemon=True)
                        f.h.attempt = before_host
                        with patch.object(target, attribute, observed):
                            try:
                                actor.start()
                                self.assertTrue(paused.wait(3), 'Owner actor did not reach its real callback.')
                                self.assertFalse(actor_done.is_set())
                                contender.start()
                                self.assertTrue(attempted.wait(3), 'Host contender did not reach its bounded H wait.')
                                self.assertFalse(entered.is_set(), 'Host contender entered while the owner actor held H and D.')
                                self.assertFalse(contender_done.is_set())
                                release.set()
                                actor.join(3)
                                contender.join(3)
                            finally:
                                release.set()
                                f.h.attempt = None
                                if actor.ident is not None:
                                    actor.join(3)
                                if contender.ident is not None:
                                    contender.join(3)
                        self.assertFalse(actor.is_alive(), 'Owner actor did not finish in the bounded join.')
                        self.assertFalse(contender.is_alive(), 'Host contender did not finish in the bounded join.')
                        self.assertEqual(errors, [], repr(errors))
                        self.assertEqual(callbacks, [attribute])
                        self.assertEqual(len(results), 1)
                        self.assertEqual(len(observations), 1)
                        self.assertTrue(entered.is_set() and contender_done.is_set())
                        self.unchanged_host(f)

    def host_first(self, f, invoke, *, after_snapshot=False):
        ready, proceed, attempted, finished = (threading.Event() for _ in range(4))
        armed = threading.Event()
        actor, errors, results, exits = [None], [], [], []
        service, original = type(f.store.reservation), type(f.store.reservation).host_scope
        def pause():
            self.assertEqual((f.h.depth, f.d.depth), (0, 0))
            self.assertFalse(f.db.in_transaction)
            ready.set()
            self.assertTrue(proceed.wait(3), 'Owner actor did not receive its bounded start signal.')
        @contextmanager
        def observed(reservation):
            with original(reservation):
                yield
            if after_snapshot and threading.current_thread() is actor[0]:
                exits.append(True)
                if len(exits) == 1:
                    pause()
        def before_host():
            if threading.current_thread() is actor[0] and armed.is_set() and not attempted.is_set():
                self.assertEqual(f.d.depth, 0, 'Owner actor held D before asking for its first H.')
                attempted.set()
        def run():
            try:
                if not after_snapshot:
                    pause()
                results.append(invoke())
            except BaseException as error:
                errors.append(error)
                ready.set()
            finally:
                finished.set()
                attempted.set()
        thread = threading.Thread(target=run, daemon=True)
        actor[0] = thread
        f.h.attempt = before_host
        with patch.object(service, 'host_scope', observed):
            try:
                thread.start()
                self.assertTrue(ready.wait(3), 'Owner actor did not reach its bounded pause.')
                with f.h:
                    armed.set()
                    proceed.set()
                    self.assertTrue(attempted.wait(3), 'Owner actor did not reach its bounded H wait.')
                    self.assertFalse(finished.is_set())
                    with f.d:
                        self.assertGreater(f.d.depth, 0)
                thread.join(3)
            finally:
                proceed.set()
                f.h.attempt = None
                if thread.ident is not None:
                    thread.join(3)
        self.assertFalse(thread.is_alive(), 'Owner actor did not finish after H was released.')
        self.assertEqual(errors, [], repr(errors))
        self.assertEqual(len(results), 1)
        self.unchanged_host(f)


if __name__ == '__main__':
    unittest.main()
