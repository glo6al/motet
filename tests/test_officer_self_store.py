"""Self suggestion admission and recovery use fictional private SQLite state."""
import ast
import ctypes
import os
import sqlite3
from pathlib import Path
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
import motet_self_history as history
import officer_self_store as cards
import private_storage


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(os.path.realpath(self.temp.name)) / 'fictional-private-state'
        private_storage.make_private_folder(str(self.root))
        self.path = self.root / 'fictional-self.sqlite3'
        self.store = cards.Store(self.path)
        self.addCleanup(self.store.close)
        self.snapshot = self.snap()
        self.store.pin(self.snapshot)

    def snap(self, text='Fictional approved rules.\n', generation=1):
        return SimpleNamespace(state='active', texts={'RULES.md': text, 'SOUL.md': 'Fictional soul.\n'},
                               running_generation=generation, manifest_sha256=str(generation) * 64,
                               bundle=SimpleNamespace(skills=()))

    def item(self, text='Fictional proposed rules.\n'):
        return {'file': 'RULES.md', 'text': text, 'reason': 'A fictional clarification.',
                'conflicts': [{'file': 'RULES.md', 'quote': 'Fictional approved rules.'}]}

    def admit(self, text='Fictional proposed rules.\n'):
        return self.store.admit([self.item(text)], self.snapshot)[0]

    def record(self, card=None, *, op='fictional-op', generation=2, kind='apply'):
        card = card or self.admit()
        return {'schema': 1, 'generation': generation, 'kind': kind, 'manifest_sha256': 'a' * 64,
                'base': {'generation': 1, 'manifest_sha256': '1' * 64}, 'request_id': 'fictional-answer',
                'card_id': card['id'] if kind == 'apply' else None, 'op_id': op,
                'files': {card['file']: {'from': card['base_digest'], 'to': card['sha256'], 'notes_sha256': None}}}

    def reserve(self, card, op='fictional-op', snapshot=None, files=None, *, publication_absent=lambda: True):
        return self.store.reservation(card['id'], card['sha256'], op, snapshot or self.snapshot,
                                      files if files is not None else {card['file']: card['text']},
                                      publication_absent=publication_absent)

    def test_card_records_are_exact_copies_and_store_never_writes_working_files(self):
        working = self.root / 'fictional-owner-rules.md'
        working.write_bytes(b'Fictional owner rules.\r\n')
        before = (working.read_bytes(), working.stat().st_mtime_ns)
        item = self.item()
        card = self.store.admit([item], self.snapshot)[0]
        item['conflicts'].clear()
        self.assertEqual(card['file'], 'RULES.md')
        self.assertEqual(card['sha256'], history.sha256(card['text']))
        self.assertEqual(card['base_digest'], history.sha256(self.snapshot.texts['RULES.md']))
        self.assertEqual(card['base_revision'], 1)
        self.assertEqual(card['status'], 'open')
        self.assertIsNone(card['op_id'])
        self.assertTrue(self.store.get(card['id'])['conflicts'])
        card['conflicts'].clear()
        self.assertTrue(self.store.get(card['id'])['conflicts'])
        self.assertEqual((working.read_bytes(), working.stat().st_mtime_ns), before)
        private_storage.check_private(self.path, single_link=True)

    def test_five_card_capacity_survives_restart_and_batch_refusal_is_atomic(self):
        self.store.admit([self.item('Fictional suggestion %d.\n' % n) for n in range(4)], self.snapshot)
        self.store.close()
        self.store = cards.Store(self.path)
        self.addCleanup(self.store.close)
        with self.assertRaises(cards.StoreError) as error:
            self.store.admit([self.item('Fictional fifth.\n'), self.item('Fictional sixth.\n')], self.snapshot)
        self.assertEqual(error.exception.status, 429)
        self.assertEqual(len(self.store.list_cards()), 4)
        self.admit()
        with self.assertRaises(cards.StoreError):
            self.admit('Fictional sixth.\n')
        self.assertEqual(len(self.store.list_cards()), 5)

    def test_original_base_text_survives_staleness_and_restart(self):
        card = self.admit()
        original = self.snapshot.texts['RULES.md']
        self.store.pin(self.snap('Fictional later rules.\n', 2))
        self.store.close()
        self.store = cards.Store(self.path)
        self.addCleanup(self.store.close)
        saved = self.store.get(card['id'])
        self.assertEqual(saved['status'], 'stale')
        self.assertEqual(saved['base_text'], original)
        self.assertEqual(history.sha256(saved['base_text']), saved['base_digest'])
        with self.assertRaises(cards.StoreError):
            with self.reserve(saved, snapshot=self.snap('Fictional later rules.\n', 2)):
                self.fail('The saved display base must not authorize a stale Apply')

    def test_old_card_schema_is_migrated_without_rewriting_existing_cards(self):
        card = self.admit()
        # Reproduce the shipped schema, which did not retain a display base.
        self.store.db.execute('''CREATE TABLE old_cards (
            id TEXT PRIMARY KEY, file TEXT NOT NULL, status TEXT NOT NULL,
            text TEXT NOT NULL, sha256 TEXT NOT NULL, reason TEXT NOT NULL,
            conflicts TEXT NOT NULL, base_digest TEXT NOT NULL, base_revision INTEGER NOT NULL,
            op_id TEXT, generation INTEGER, created REAL NOT NULL)''')
        names = 'id,file,status,text,sha256,reason,conflicts,base_digest,base_revision,op_id,generation,created'
        self.store.db.execute('INSERT INTO old_cards SELECT ' + names + ' FROM cards')
        self.store.db.execute('DROP TABLE cards')
        self.store.db.execute('ALTER TABLE old_cards RENAME TO cards')
        self.store.close()
        self.store = cards.Store(self.path)
        self.addCleanup(self.store.close)
        saved = self.store.get(card['id'])
        self.assertEqual({name: value for name, value in saved.items() if name != 'base_text'},
                         {name: value for name, value in card.items() if name != 'base_text'})
        self.assertIsNone(saved['base_text'])
        self.store.pin(self.snapshot)
        self.assertEqual(self.store.get(card['id'])['base_text'], self.snapshot.texts['RULES.md'])
        self.store.pin(self.snap('Fictional later rules.\n', 2))
        self.assertEqual(self.store.get(card['id'])['base_text'], self.snapshot.texts['RULES.md'])
        self.store.pin(self.snapshot)
        new = self.admit('Fictional later proposal.\n')
        self.assertEqual(new['base_text'], self.snapshot.texts['RULES.md'])

    def test_two_connections_cannot_admit_a_sixth_open_card(self):
        self.store.admit([self.item('Fictional existing %d.\n' % n) for n in range(4)], self.snapshot)
        other = cards.Store(self.path)
        self.addCleanup(other.close)
        barrier = threading.Barrier(2)
        outcomes = []
        def admit(store, number):
            barrier.wait(timeout=5)
            try:
                store.admit([self.item('Fictional contender %d.\n' % number)], self.snapshot)
            except cards.StoreError as error:
                outcomes.append(error.status)
            else:
                outcomes.append(0)
        threads = [threading.Thread(target=admit, args=(store, n)) for n, store in enumerate((self.store, other))]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
            self.assertFalse(thread.is_alive(), 'Concurrent admission did not finish')
        self.assertEqual(sorted(outcomes), [0, 429])
        self.assertEqual(len(self.store.list_cards()), 5)

    def test_same_request_admission_is_one_ordered_batch_across_concurrent_connections(self):
        other = cards.Store(self.path)
        self.addCleanup(other.close)
        barrier = threading.Barrier(2)
        results, errors = [], []
        def admit(store, number):
            barrier.wait(timeout=5)
            try:
                batch = store.admit([self.item('Fictional batch %d first.\n' % number),
                                     self.item('Fictional batch %d second.\n' % number)], self.snapshot,
                                    request_id='fictional-shared-question')
                results.append([card['id'] for card in batch])
            except BaseException as error:
                errors.append(error)
        threads = [threading.Thread(target=admit, args=(store, n)) for n, store in enumerate((self.store, other))]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
            self.assertFalse(thread.is_alive(), 'Concurrent same-request admission did not finish')
        self.assertEqual(errors, [])
        self.assertEqual(len(results), 2)
        self.assertEqual(results[0], results[1])
        self.assertEqual(len(self.store.active_cards()), 2)
        recorded = self.store.admission('fictional-shared-question')
        self.assertEqual(recorded['card_ids'], results[0])
        self.assertEqual([card['id'] for card in recorded['cards']], results[0])
        raw = self.store.db.execute('SELECT data FROM admissions').fetchone()[0]
        self.assertNotIn('Fictional batch', raw)

    def test_closed_card_retry_returns_original_before_revalidating_inputs_and_survives_restart(self):
        original = self.store.admit([self.item()], self.snapshot, request_id='fictional-question')[0]
        self.store.dismiss(original['id'])
        self.store.close()
        self.store = cards.Store(self.path)
        self.addCleanup(self.store.close)
        retry = self.store.admit(None, None, request_id='fictional-question')
        self.assertEqual([card['id'] for card in retry], [original['id']])
        self.assertEqual(retry[0]['status'], 'dismissed')
        self.assertEqual(len(self.store.list_cards(status=None)), 1)
        self.assertIsNone(self.store.admission('fictional-never-recorded-question'))

    def test_recorded_capacity_refusal_remains_refused_after_space_is_freed(self):
        full = self.store.admit([self.item('Fictional existing %d.\n' % n) for n in range(5)], self.snapshot)
        with self.assertRaises(cards.StoreError) as first:
            self.store.admit([self.item()], self.snapshot, request_id='fictional-full-drawer-question')
        self.assertEqual(first.exception.status, 429)
        saved = self.store.admission('fictional-full-drawer-question')
        self.assertEqual(saved['status'], 'refused')
        self.store.dismiss(full[0]['id'])
        with self.assertRaises(cards.StoreError) as retry:
            self.store.admit(None, None, request_id='fictional-full-drawer-question')
        self.assertEqual((retry.exception.status, str(retry.exception)), (429, str(first.exception)))
        self.assertEqual(self.store.admission('fictional-full-drawer-question'), saved)
        self.assertEqual(len(self.store.active_cards()), 4)

    def test_missing_original_card_is_recorded_unavailable_and_never_readmitted(self):
        original = self.store.admit([self.item()], self.snapshot, request_id='fictional-question')[0]
        self.store.db.execute('DELETE FROM cards WHERE id=?', (original['id'],))
        saved = self.store.admission('fictional-question')
        self.assertEqual(saved['status'], 'unavailable')
        self.assertEqual(saved['card_ids'], [original['id']])
        with self.assertRaises(cards.StoreError) as retry:
            self.store.admit([self.item()], self.snapshot, request_id='fictional-question')
        self.assertEqual(retry.exception.status, 503)
        self.assertEqual(self.store.active_cards(), [])

    def test_every_digest_transition_advances_revision_even_when_bytes_return(self):
        card = self.admit()
        self.assertEqual(self.store.pin(self.snapshot)['RULES.md']['revision'], 1)
        self.store.pin(self.snap('Fictional changed rules.\n', 2))
        self.assertEqual(self.store.pin(self.snapshot)['RULES.md']['revision'], 3)
        self.assertEqual(self.store.get(card['id'])['status'], 'stale')
        with self.assertRaises(cards.StoreError):
            with self.reserve(card):
                self.fail('A stale revision was accepted after bytes returned')
        self.assertEqual(self.store.pin(self.snapshot)['SOUL.md']['revision'], 1)

    def test_removed_and_reintroduced_file_does_not_revive_a_card(self):
        card = self.admit()
        removed = self.snap()
        del removed.texts['RULES.md']
        self.store.pin(removed)
        self.assertEqual(self.store.pin(self.snapshot)['RULES.md']['revision'], 3)
        self.assertEqual(self.store.get(card['id'])['status'], 'stale')

    def test_skill_deactivation_and_reactivation_invalidate_cards_without_text_changes(self):
        active = self.snap()
        name = 'skills/fictional.md'
        active.texts[name] = 'Name: Fictional skill\nUse when: A fictional question\nTools: room_snapshot\n\nRead the stage.\n'
        active.bundle = SimpleNamespace(skills=(SimpleNamespace(skill='fictional'),))
        self.store.pin(active)
        item = dict(self.item(), file=name, text=active.texts[name] + 'Fictional proposed step.\n')
        card = self.store.admit([item], active)[0]
        self.assertEqual(card['base_revision'], 1)
        dormant = self.snap(generation=2)
        dormant.texts = dict(active.texts)
        versions = self.store.pin(dormant)
        self.assertEqual(versions[name], {'sha256': None, 'revision': 2})
        self.assertEqual(self.store.get(card['id'])['status'], 'stale')
        self.assertEqual([(row['id'], row['status']) for row in self.store.active_cards()], [(card['id'], 'stale')])
        with self.assertRaises(cards.StoreError):
            self.store.admit([item], dormant)
        reactivated = self.snap(generation=3)
        reactivated.texts = dict(active.texts)
        reactivated.bundle = active.bundle
        self.assertEqual(self.store.pin(reactivated)[name]['revision'], 3)
        with self.assertRaises(cards.StoreError):
            with self.reserve(card, snapshot=reactivated):
                self.fail('A reactivated skill revived its old suggestion')
        self.assertEqual(self.store.admit([item], reactivated)[0]['base_revision'], 3)

    def test_active_cards_reads_bounded_pending_and_stale_windows_without_settled_history(self):
        dismissed = self.admit('Fictional dismissed suggestion.\n')
        self.store.dismiss(dismissed['id'])
        applying = self.admit('Fictional applying suggestion.\n')
        pending = self.admit('Fictional open suggestion.\n')
        with self.reserve(applying):
            pass                       # An unconfirmed save waits for authoritative recovery.
        statements = []
        self.store.db.set_trace_callback(statements.append)
        try:
            result = self.store.active_cards()
        finally:
            self.store.db.set_trace_callback(None)
        self.assertEqual({card['id'] for card in result}, {applying['id'], pending['id']})
        self.assertEqual({card['status'] for card in result}, {'open', 'applying'})
        queries = [statement.upper() for statement in statements if statement.lstrip().upper().startswith('SELECT')]
        self.assertEqual(len(queries), 2)
        self.assertIn("WHERE STATUS IN ('OPEN','APPLYING')", queries[0])
        self.assertIn('LIMIT 5', queries[0])
        self.assertIn("WHERE STATUS='STALE'", queries[1])
        self.assertIn('ORDER BY CREATED DESC,ID DESC LIMIT 5', queries[1])

    def test_admission_rejects_a_snapshot_that_was_not_pinned(self):
        with self.assertRaises(cards.StoreError):
            self.store.admit([self.item()], self.snap('Fictional stale rules.\n'))
        self.assertEqual(self.store.list_cards(), [])

    def test_reservation_binds_card_digest_exact_text_file_and_revision(self):
        card = self.admit()
        with self.assertRaises(cards.StoreError):
            with self.store.reservation(card['id'], '0' * 64, 'fictional-op', self.snapshot, {'RULES.md': card['text']}):
                self.fail('A different text digest was accepted')
        for files in ({'RULES.md': 'Fictional other text.'}, {'SOUL.md': card['text']},
                      {'RULES.md': card['text'], 'SOUL.md': 'Fictional extra text.'}):
            with self.subTest(files=files), self.assertRaises(cards.StoreError):
                with self.reserve(card, files=files):
                    self.fail('Replacement text was not bound to the card')
        self.assertEqual(self.store.get(card['id'])['status'], 'open')
        # A revision counter alone cannot authorize a card against different
        # currently pinned bytes (for example after partial state restoration).
        moved = self.snap('Different currently pinned rules.\n', generation=2)
        with self.assertRaises(cards.StoreError):
            with self.reserve(card, snapshot=moved):
                self.fail('The actual pinned digest must be checked as well as the stored revision')
        self.assertEqual(self.store.get(card['id'])['status'], 'open')

    def test_default_missing_publication_proof_never_reopens_a_failed_reservation(self):
        card = self.admit()
        with self.assertRaises(cards.StoreError) as error:
            with self.store.reservation(card['id'], card['sha256'], 'fictional-op', self.snapshot,
                                        {card['file']: card['text']}):
                raise history.SelfError('Fictional failure with no publication proof.')
        self.assertEqual((error.exception.status, str(error.exception)), (503, cards.UNCONFIRMED))
        self.assertEqual(self.store.get(card['id'])['status'], 'applying')

    def test_definite_refusal_reopens_reservation_before_returning(self):
        card = self.admit()
        with self.assertRaises(history.SelfError):
            with self.reserve(card) as authorized:
                self.assertIs(authorized, True)
                self.assertEqual(self.store.get(card['id'])['status'], 'applying')
                raise history.SelfError('Fictional definite refusal before publication.')
        self.assertEqual(self.store.get(card['id'])['status'], 'open')
        self.assertIsNone(self.store.get(card['id'])['op_id'])

    def test_definite_refusal_marks_stale_if_the_active_revision_changed(self):
        card = self.admit()
        with self.assertRaises(history.SelfError):
            with self.reserve(card):
                self.store.pin(self.snap('Fictional newer rules.\n', 2))
                raise history.SelfError('Fictional moved base.')
        self.assertEqual(self.store.get(card['id'])['status'], 'stale')

    def test_unknown_outcome_stays_reserved_until_reconcile_and_counts_against_capacity(self):
        card = self.admit()
        with self.assertRaises(cards.StoreError) as error:
            with self.reserve(card, publication_absent=lambda: False):
                raise OSError('Fictional interrupted save with unknown outcome')
        self.assertEqual((error.exception.status, str(error.exception)), (503, cards.UNCONFIRMED))
        self.assertEqual(self.store.get(card['id'])['status'], 'applying')
        self.store.admit([self.item('Fictional more %d.\n' % n) for n in range(4)], self.snapshot)
        with self.assertRaises(cards.StoreError):
            self.admit('Fictional sixth.\n')
        self.store.settle([], None)
        self.assertEqual(self.store.get(card['id'])['status'], 'open')
        self.assertEqual(len(self.store.list_cards()), 5)

    def test_committed_settlement_wins_during_reservation_unwind_and_replays(self):
        card = self.admit()
        record = self.record(card)
        with self.assertRaises(cards.StoreError) as error:
            with self.reserve(card, publication_absent=lambda: False):
                self.store.settle([record], self.snap(card['text'], 2))
                raise history.SelfError('Fictional failure after the committed outcome was saved.')
        self.assertEqual(error.exception.status, 503)
        saved = self.store.get(card['id'])
        self.assertEqual((saved['status'], saved['op_id'], saved['generation']), ('applied', 'fictional-op', 2))
        replay = self.store.replay('fictional-op')
        self.assertEqual(replay['generation'], 2)
        self.assertIs(replay['durable'], True)
        self.assertIs(replay['replay'], True)
        with self.assertRaises(cards.StoreError) as error:
            with self.store.reservation('fictional-missing-card', '0' * 64, 'fictional-op', self.snapshot, {}):
                self.fail('A settled operation was reserved a second time')
        self.assertEqual(error.exception.outcome, replay)

    def test_recovered_commit_always_applies_its_exact_card_and_survives_restart(self):
        card = self.admit()
        self.store.dismiss(card['id'])
        record = self.record(card)
        self.store.settle([record], self.snap(card['text'], 2))
        self.store.close()
        self.store = cards.Store(self.path)
        self.addCleanup(self.store.close)
        self.assertEqual(self.store.get(card['id'])['status'], 'applied')
        self.assertEqual(self.store.replay('fictional-op')['generation'], 2)
        self.assertEqual(self.store.unseen()[0]['request_id'], 'fictional-answer')

    def test_settlement_and_revision_updates_roll_back_as_one_transaction(self):
        card = self.admit()
        record = self.record(card)
        wrong = self.record(card, op='fictional-other-op', generation=3)
        wrong['files']['RULES.md']['to'] = '0' * 64
        with self.assertRaises(cards.StoreError):
            self.store.settle([record, wrong], self.snap(card['text'], 3))
        self.assertEqual(self.store.get(card['id'])['status'], 'open')
        self.assertIsNone(self.store.replay('fictional-op'))
        self.assertEqual(self.store.unseen(), [])
        self.assertEqual(self.store.pin(self.snapshot)['RULES.md']['revision'], 1)

    def test_settlement_without_snapshot_does_not_advance_activated_revisions(self):
        card = self.admit()
        self.store.settle([self.record(card)], None)
        self.assertEqual(self.store.pin(self.snapshot)['RULES.md']['revision'], 1)
        self.assertEqual(self.store.get(card['id'])['status'], 'applied')

    def test_unseen_acknowledgement_survives_restart_and_repeated_recovery(self):
        card = self.admit()
        record = self.record(card)
        self.store.settle([record], None)
        self.assertEqual([item['generation'] for item in self.store.unseen()], [2])
        self.assertTrue(self.store.seen(2))
        self.store.close()
        self.store = cards.Store(self.path)
        self.addCleanup(self.store.close)
        self.store.settle([record], None)
        self.assertEqual(self.store.unseen(), [])
        self.assertEqual(self.store.replay('fictional-op')['request_id'], 'fictional-answer')

    def test_dismiss_closes_open_card_and_replays_before_card_lookup(self):
        card = self.admit()
        result = self.store.dismiss(card['id'], card['sha256'], 'fictional-dismiss')
        self.assertEqual(result['status'], 'dismissed')
        self.assertEqual(self.store.dismiss('fictional-missing', '0' * 64, 'fictional-dismiss'), result)
        with self.assertRaises(cards.StoreError):
            self.store.dismiss(card['id'])

    def test_stale_card_remains_visible_after_pin_and_restart_and_requires_exact_digest_to_dismiss(self):
        card = self.admit()
        self.store.pin(self.snap('Fictional changed rules.\n', 2))
        self.store.close()
        self.store = cards.Store(self.path)
        self.addCleanup(self.store.close)
        visible = self.store.active_cards()
        self.assertEqual([(row['id'], row['status']) for row in visible], [(card['id'], 'stale')])
        for digest in (None, '0' * 64):
            with self.subTest(digest=digest), self.assertRaises(cards.StoreError):
                self.store.dismiss(card['id'], digest, 'fictional-stale-dismiss')
            self.assertEqual(self.store.get(card['id'])['status'], 'stale')
            self.assertIsNone(self.store.replay('fictional-stale-dismiss'))
        result = self.store.dismiss(card['id'], card['sha256'], 'fictional-stale-dismiss')
        self.assertEqual(result['status'], 'dismissed')
        self.assertEqual(self.store.active_cards(), [])
        self.assertEqual(self.store.dismiss('fictional-missing', '0' * 64, 'fictional-stale-dismiss'), result)
        self.assertEqual(self.store.get(card['id'])['status'], 'dismissed')

    def test_visible_stale_window_is_bounded_without_consuming_open_capacity_or_deleting_history(self):
        stale = []
        for number in range(cards.MAX_STALE_VISIBLE + 2):
            self.snapshot = self.snap('Fictional active rules %d.\n' % number, number + 1)
            self.store.pin(self.snapshot)
            card = self.admit('Fictional suggestion %d.\n' % number)
            # Ordering is fixture data, independent of wall-clock resolution.
            self.store.db.execute('UPDATE cards SET created=? WHERE id=?', (number, card['id']))
            stale.append(card)
        self.snapshot = self.snap('Fictional final active rules.\n', 10)
        self.store.pin(self.snapshot)
        pending = self.store.admit([self.item('Fictional open suggestion %d.\n' % number)
                                   for number in range(cards.MAX_OPEN)], self.snapshot)
        with self.reserve(pending[0]):
            visible = self.store.active_cards()
            self.assertEqual(len(visible), cards.MAX_OPEN + cards.MAX_STALE_VISIBLE)
            self.assertEqual({row['id'] for row in visible if row['status'] in ('open', 'applying')},
                             {row['id'] for row in pending})
            self.assertEqual({row['id'] for row in visible if row['status'] == 'stale'},
                             {row['id'] for row in stale[-cards.MAX_STALE_VISIBLE:]})
            self.assertEqual(next(row['status'] for row in visible if row['id'] == pending[0]['id']), 'applying')
            with self.assertRaises(cards.StoreError) as capacity:
                self.admit('Fictional sixth pending suggestion.\n')
            self.assertEqual(capacity.exception.status, 429)
        latest = stale[-1]
        self.store.dismiss(latest['id'], latest['sha256'], 'fictional-window-dismiss')
        self.assertEqual({row['id'] for row in self.store.active_cards() if row['status'] == 'stale'},
                         {row['id'] for row in stale[-cards.MAX_STALE_VISIBLE - 1:-1]})
        self.assertEqual(len(self.store.list_cards(status='stale')), len(stale) - 1)
        self.assertEqual(len(self.store.list_cards(status=None)), len(stale) + len(pending))

    def test_exact_digest_cannot_dismiss_applying_or_applied_cards(self):
        card = self.admit()
        with self.reserve(card):
            with self.assertRaises(cards.StoreError):
                self.store.dismiss(card['id'], card['sha256'], 'fictional-overlapping-dismiss')
            self.assertEqual(self.store.get(card['id'])['status'], 'applying')
            self.store.settle([self.record(card)], self.snap(card['text'], 2))
        with self.assertRaises(cards.StoreError):
            self.store.dismiss(card['id'], card['sha256'], 'fictional-after-apply-dismiss')
        self.assertEqual(self.store.get(card['id'])['status'], 'applied')

    def test_inflight_apply_operation_cannot_be_claimed_by_another_cards_dismiss(self):
        first = self.admit('Fictional first proposed rules.\n')
        second = self.store.admit([dict(self.item(), file='SOUL.md', text='Fictional proposed soul.\n')], self.snapshot)[0]
        other = cards.Store(self.path)
        self.addCleanup(other.close)
        record = self.record(first)
        with self.reserve(first):
            with self.assertRaises(cards.StoreError) as error:
                other.dismiss(second['id'], second['sha256'], 'fictional-op')
            self.assertEqual(error.exception.status, 409)
            self.assertEqual(other.get(second['id'])['status'], 'open')
            self.assertIsNone(other.replay('fictional-op'))
            self.store.settle([record], self.snap(first['text'], 2))
        self.assertEqual(other.get(first['id'])['status'], 'applied')
        self.assertEqual(other.get(second['id'])['status'], 'open')
        self.assertEqual(other.replay('fictional-op')['generation'], 2)
        # A later authoritative reconcile is idempotent; no dismiss outcome poisoned it.
        other.settle([record], None)
        self.assertEqual(other.get(first['id'])['status'], 'applied')
        self.assertEqual(other.replay('fictional-op')['kind'], 'apply')

    def test_inflight_operation_cannot_reserve_a_second_card_through_another_connection(self):
        first = self.admit('Fictional first proposed rules.\n')
        second = self.admit('Fictional second proposed rules.\n')
        other = cards.Store(self.path)
        self.addCleanup(other.close)
        with self.reserve(first):
            with self.assertRaises(cards.StoreError) as error:
                with other.reservation(second['id'], second['sha256'], 'fictional-op', self.snapshot,
                                       {second['file']: second['text']}):
                    self.fail('An operation reserved two different suggestions')
            self.assertEqual(error.exception.status, 409)
            self.assertEqual(other.get(first['id'])['status'], 'applying')
            self.assertEqual(other.get(second['id'])['status'], 'open')
        self.store.settle([self.record(first)], self.snap(first['text'], 2))
        self.assertEqual(other.get(first['id'])['status'], 'applied')
        self.assertEqual(other.replay('fictional-op')['generation'], 2)

    def test_apply_and_dismiss_have_exactly_one_winner(self):
        card = self.admit()
        barrier = threading.Barrier(2)
        results = []
        def apply():
            barrier.wait(timeout=5)
            try:
                with self.reserve(card):
                    results.append('apply')
            except cards.StoreError:
                results.append('apply refused')
        def dismiss():
            barrier.wait(timeout=5)
            try:
                self.store.dismiss(card['id'])
                results.append('dismiss')
            except cards.StoreError:
                results.append('dismiss refused')
        threads = [threading.Thread(target=apply), threading.Thread(target=dismiss)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
            self.assertFalse(thread.is_alive(), 'Concurrent card action did not finish')
        self.assertEqual(sum(value in ('apply', 'dismiss') for value in results), 1)
        self.assertIn(self.store.get(card['id'])['status'], ('applying', 'dismissed'))

    @unittest.skipIf(os.name == 'nt', 'Windows held handles prevent this parent move')
    def test_parent_replacement_before_or_after_connect_refuses_before_sqlite_statements(self):
        self.store.close()
        original_connect = sqlite3.connect
        for timing in ('before', 'after'):
            with self.subTest(timing=timing), tempfile.TemporaryDirectory() as tmp:
                base = Path(os.path.realpath(tmp))
                parent, replacement, moved = base / 'fictional-state', base / 'fictional-replacement', base / 'fictional-held-state'
                for directory in (parent, replacement):
                    private_storage.make_private_folder(str(directory))
                path = parent / 'fictional.sqlite3'
                initial = cards.Store(path)
                initial.close()
                foreign = replacement / path.name
                descriptor = private_storage.create_private_file(str(foreign))
                os.close(descriptor)
                with original_connect(foreign) as db:
                    db.execute('CREATE TABLE fictional_owner (value TEXT)')
                    db.execute("INSERT INTO fictional_owner VALUES ('Fictional owner data')")
                before = (foreign.read_bytes(), foreign.stat().st_mtime_ns)
                statements = []
                class ObservedConnection:
                    def __init__(self, connection):
                        object.__setattr__(self, 'connection', connection)
                    def __getattr__(self, name):
                        return getattr(self.connection, name)
                    def __setattr__(self, name, value):
                        setattr(self.connection, name, value)
                    def execute(self, statement, *args):
                        statements.append(statement)
                        return self.connection.execute(statement, *args)
                def move():
                    parent.rename(moved)
                    replacement.rename(parent)
                def connect(*args, **kwargs):
                    if timing == 'before':
                        move()
                    connection = original_connect(*args, **kwargs)
                    if timing == 'after':
                        move()
                    return ObservedConnection(connection)
                with patch.object(cards.sqlite3, 'connect', side_effect=connect):
                    with self.assertRaises(cards.StoreError):
                        cards.Store(path)
                self.assertEqual(statements, [], 'SQLite settings or DDL ran before the post-open identity check')
                foreign = parent / path.name
                self.assertEqual((foreign.read_bytes(), foreign.stat().st_mtime_ns), before)
                with original_connect(foreign) as db:
                    self.assertEqual(db.execute('SELECT value FROM fictional_owner').fetchall(), [('Fictional owner data',)])
                    self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='cards'").fetchone())

    @unittest.skipIf(os.name == 'nt', 'Windows held handles prevent this parent move')
    def test_each_store_read_and_transaction_refuses_a_moved_absolute_parent(self):
        card = self.admit()
        moved, replacement = self.root.with_name('fictional-held-state'), self.root.with_name('fictional-new-state')
        private_storage.make_private_folder(str(replacement))
        self.root.rename(moved)
        replacement.rename(self.root)
        for action in (lambda: self.store.get(card['id']), self.store.active_cards,
                       lambda: self.store.admission('fictional-request'),
                       lambda: self.store.dismiss(card['id'])):
            with self.subTest(action=action), self.assertRaises(cards.StoreError):
                action()
        self.assertEqual(list(self.root.iterdir()), [])

    @unittest.skipIf(os.name == 'nt', 'POSIX link creation fixture')
    def test_linked_sqlite_companion_is_refused_without_touching_its_target(self):
        foreign = self.root / 'fictional-unrelated.txt'
        foreign.write_bytes(b'Fictional unrelated owner text')
        self.store.close()
        Path(str(self.path) + '-journal').symlink_to(foreign)
        with self.assertRaises((cards.StoreError, OSError)):
            cards.Store(self.path)
        self.assertEqual(foreign.read_bytes(), b'Fictional unrelated owner text')

    @unittest.skipIf(os.name == 'nt', 'POSIX mode checks; Windows uses access lists')
    def test_nonprivate_existing_database_is_refused_without_repair(self):
        self.store.close()
        self.path.chmod(0o644)
        with self.assertRaises(OSError):
            cards.Store(self.path)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o644)

    def test_store_has_no_writer_server_or_provider_import(self):
        tree = ast.parse(Path(cards.__file__).read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                self.assertFalse({'motet_self', 'server', 'engines'} & {item.name for item in node.names})
            elif isinstance(node, ast.ImportFrom):
                self.assertNotIn(node.module, ('motet_self', 'server', 'engines'))


class WindowsPathLikeBoundaryTests(unittest.TestCase):
    def boundary(self):
        calls = []
        signature = ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_uint32,
                                     ctypes.c_uint32, ctypes.c_void_p, ctypes.c_uint32,
                                     ctypes.c_uint32, ctypes.c_void_p)

        def create(path, access, share, security, disposition, flags, template):
            calls.append((path, access, share, security, disposition, flags, template))
            return 91

        # A typed ctypes boundary reproduces CreateFileW's rejection of Path
        # without invoking Windows APIs or opening any real file.
        kernel = SimpleNamespace(CreateFileW=signature(create))
        return (None, kernel, SimpleNamespace(HANDLE=ctypes.c_void_p)), calls

    def test_pathlike_values_reach_createfile_as_text_with_all_privacy_checks_intact(self):
        class BytesPath:
            def __fspath__(self):
                return os.fsencode('fictional-private-state/fictional-self.sqlite3')

        for value in (Path('fictional-private-state') / 'fictional-self.sqlite3', BytesPath(),
                      'fictional-private-state/fictional-\u0394.sqlite3'):
            with self.subTest(path_type=type(value).__name__):
                api, calls = self.boundary()
                with patch.object(private_storage, 'WIN', True), \
                        patch.object(private_storage, '_win_api', return_value=api), \
                        patch.object(private_storage, '_win_check_handle') as checked, \
                        patch.object(private_storage, '_win_close') as closed:
                    private_storage.check_private(value, single_link=True)
                self.assertEqual(calls, [(os.fsdecode(value),
                    private_storage._READ_CONTROL | private_storage._FILE_READ_ATTRIBUTES,
                    private_storage._SHARE_READ | private_storage._SHARE_WRITE | private_storage._SHARE_DELETE,
                    None, private_storage._OPEN_EXISTING,
                    private_storage._BACKUP_SEMANTICS | private_storage._OPEN_REPARSE_POINT, None)])
                checked.assert_called_once_with(91, False, 'file', True)
                closed.assert_called_once_with(91)

    def test_pathlike_conversion_never_bypasses_refusal_or_handle_cleanup(self):
        for reason in ('owner', 'access', 'links', 'link', 'not_regular'):
            with self.subTest(reason=reason):
                api, calls = self.boundary()
                refusal = private_storage.PrivateStorageError('Fictional private-file refusal', reason)
                with patch.object(private_storage, 'WIN', True), \
                        patch.object(private_storage, '_win_api', return_value=api), \
                        patch.object(private_storage, '_win_check_handle', side_effect=refusal) as checked, \
                        patch.object(private_storage, '_win_close') as closed:
                    with self.assertRaises(private_storage.PrivateStorageError) as caught:
                        private_storage.check_private(Path('fictional-self.sqlite3'), single_link=True)
                self.assertIs(caught.exception, refusal)
                self.assertEqual(len(calls), 1)
                checked.assert_called_once_with(91, False, 'file', True)
                closed.assert_called_once_with(91)

    def test_invalid_pathlike_fails_before_a_native_open(self):
        class InvalidPath:
            def __fspath__(self):
                return 17

        api, calls = self.boundary()
        with patch.object(private_storage, '_win_api', return_value=api):
            with self.assertRaises(TypeError):
                private_storage._win_open(InvalidPath(), 0, 0, private_storage._OPEN_EXISTING, 0)
        self.assertEqual(calls, [])


if __name__ == '__main__':
    unittest.main()
