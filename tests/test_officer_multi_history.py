"""Several-recipient outcomes in disposable history and conversation records."""
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from deck_log import DeckLog
from officer_action_ids import message_plan
from officer_history import stamp
from officer_messaging import MessagingStore
import test_officer_fulfillment as pauses


class MultiHistoryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.history = DeckLog(str(Path(self.temp.name).resolve() / 'history'), clock=lambda: 1800000000.)
        self.addCleanup(self.history.close)
        settings = self.history.configure(enabled=True)
        self.history.activate(settings['capture_epoch'])
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.db.execute('CREATE TABLE asks(id TEXT PRIMARY KEY,decision TEXT)')
        self.parent = str(uuid.uuid4())
        self.decision = dict(kind='relay', agent='x:' + str(uuid.uuid4()), name='Atlas', question='First fictional instruction.',
            also=[dict(agent='c:' + str(uuid.uuid4()), name='Brook', question='Second fictional instruction.'),
                  dict(agent='a:' + str(uuid.uuid4()), name='Cedar', question='Third fictional instruction.')])
        self.db.execute('INSERT INTO asks VALUES (?,?)', (self.parent, json.dumps(self.decision)))
        self.rows = [dict(row, state='queued', author='motet') for row in message_plan(self.parent, self.decision)]
        self.token = self.history.officer_begin(self.parent, 'Tell the fictional group.', {'scope': 'room'})
        self.store = MessagingStore.__new__(MessagingStore)
        self.store.db = self.db
        self.store.history_observer = self.history.officer_outcome

    def actions(self):
        archive = self.history.officer_read(day=stamp(1800000000.)[:10])['entries']
        window = self.history.window_read({'scope': 'room'})['entries']
        self.assertEqual(len(archive), 1)
        self.assertEqual(len(window), 1)
        return [archive[0]['actions'], window[0]['actions']]

    def finish(self, rows=None):
        self.assertTrue(self.history.officer_finish(self.token, dict(text='Fictional response.', messages=self.rows if rows is None else rows)))

    def test_additional_status_updates_parent_without_erasing_sibling_actions(self):
        self.finish()
        self.store._history_outcome(dict(self.rows[1], state='answered'))
        self.store._history_outcome(dict(self.rows[0], state='failed'))
        for actions in self.actions():
            self.assertEqual({row['request_id']: row['outcome'] for row in actions},
                {self.rows[0]['request_id']: 'failed', self.rows[1]['request_id']: 'answered', self.rows[2]['request_id']: 'queued'})
            self.assertEqual({row['request_id']: row['text'] for row in actions},
                             {row['request_id']: row['question'] for row in self.rows})

    def test_child_before_finish_keeps_observed_outcome_and_adds_missing_siblings(self):
        self.store._history_outcome(dict(self.rows[1], state='answered'))
        self.finish()
        self.finish(self.rows[:1])
        for actions in self.actions():
            self.assertEqual(len(actions), 3)
            self.assertEqual(next(row['outcome'] for row in actions if row['request_id'] == self.rows[1]['request_id']), 'answered')

    def test_partial_finish_preserves_two_anonymous_screen_suggestions(self):
        suggestions = [dict(name='First fictional suggestion.'), dict(name='Second fictional suggestion.')]
        self.assertTrue(self.history.officer_finish(self.token, dict(text='Fictional response.', messages=self.rows,
                                                                   actions=suggestions)))
        self.assertTrue(self.history.officer_finish(self.token, dict(text='Fictional response.', messages=self.rows[:1],
                                                                   actions=suggestions[:1])))
        for actions in self.actions():
            self.assertEqual(len([row for row in actions if row['kind'] == 'message']), 3)
            self.assertEqual(len([row for row in actions if row['kind'] == 'screen_suggestion']), 2)

    def test_single_message_observed_before_finish_keeps_legacy_suggestion_behavior(self):
        self.store._history_outcome(self.rows[0])
        self.assertTrue(self.history.officer_finish(self.token, dict(text='Fictional response.', messages=self.rows[:1],
            actions=[dict(name='Fictional suggestion.')])))
        for actions in self.actions():
            self.assertEqual([(row['kind'], row['request_id']) for row in actions], [('message', self.parent)])

    def test_single_message_status_update_drops_suggestions_as_before(self):
        self.assertTrue(self.history.officer_finish(self.token, dict(text='Fictional response.', messages=self.rows[:1],
            actions=[dict(name='First fictional suggestion.'), dict(name='Second fictional suggestion.')])))
        self.store._history_outcome(dict(self.rows[0], state='answered'))
        for actions in self.actions():
            self.assertEqual([(row['kind'], row['outcome']) for row in actions], [('message', 'answered')])

    def test_observer_verifies_child_binding_before_forwarding_full_text(self):
        observed = []
        self.store.history_observer = lambda row, kind: observed.append(row)
        self.store._history_outcome(self.rows[1])
        self.assertEqual((observed[-1]['parent_request_id'], observed[-1]['chain_step']), (self.parent, 1))
        self.assertEqual((observed[-1]['question'], observed[-1]['name'], observed[-1]['author']),
                         (self.rows[1]['question'], 'Brook', 'motet'))
        for changed in (dict(question='Unrelated fictional text.'), dict(agent='c:' + str(uuid.uuid4()))):
            self.store._history_outcome(dict(self.rows[1], **changed))
            self.assertNotIn('parent_request_id', observed[-1])
            self.assertNotIn('question', observed[-1])

    def test_unverified_child_cannot_change_parent_exchange(self):
        self.finish()
        before = self.actions()
        self.store._history_outcome(dict(self.rows[1], question='A different fictional instruction.', state='failed'))
        self.assertEqual(self.actions(), before)

    def test_late_child_update_after_erasure_never_recreates_exchange(self):
        self.finish()
        self.assertTrue(self.history.delete(all=True)['ok'])
        self.store._history_outcome(dict(self.rows[1], state='answered'))
        self.assertEqual(self.history.window_read({'scope': 'room'})['entries'], [])
        self.assertEqual(self.history.db.execute('SELECT count(*) FROM officer_entries').fetchone()[0], 0)


@unittest.skipIf(os.name == 'nt', 'Existing pause evidence uses POSIX Codex transcript identity')
class MultiPauseTests(unittest.TestCase):
    def fixture(self):
        f = pauses.FulfillmentTests(methodName='runTest')
        f.setUp()
        self.addCleanup(f.doCleanups)
        self.addCleanup(f.tearDown)
        return f

    def test_primary_multi_pause_fails_closed(self):
        f = self.fixture()
        f.source()
        decision = json.loads(f.store.db.execute('SELECT decision FROM asks WHERE id=?', (f.rid,)).fetchone()[0])
        decision['also'] = [dict(agent='x:' + str(uuid.uuid4()), question='Pause your work.')]
        f.store.db.execute('UPDATE asks SET decision=? WHERE id=?', (json.dumps(decision), f.rid))
        f.store.db.commit()
        f.interrupt()
        self.assertNotIn('fulfillment', f.row())

    def test_additional_pause_without_its_own_ask_fails_closed(self):
        f = self.fixture()
        row = f.source()
        parent = f.rid
        child = str(uuid.uuid5(uuid.UUID(parent), 'motet-also:1'))
        decision = dict(kind='relay', agent='x:' + str(uuid.uuid4()), question='Pause your work.',
                        also=[dict(agent=f.aid, question=row['question'])])
        f.store.db.execute('UPDATE asks SET decision=? WHERE id=?', (json.dumps(decision), parent))
        f.store.db.execute('DELETE FROM requests WHERE id=?', (parent,))
        f.store.db.commit()
        row['request_id'] = child
        f.store._save(row)
        f.rid = child
        f.interrupt()
        self.assertNotIn('fulfillment', f.row())

    def test_intervening_multi_decision_for_additional_chat_blocks_pause_fulfillment(self):
        f = self.fixture()
        f.source()
        decision = dict(kind='relay', agent='x:' + str(uuid.uuid4()), question='Continue the fictional work.',
                        also=[dict(agent=f.aid, question='Continue the fictional work.')])
        f.store.db.execute('INSERT INTO asks VALUES (?,?,?,?)',
                          (str(uuid.uuid4()), 'Fictional group instruction.', f.base + 5, json.dumps(decision)))
        f.store.db.commit()
        f.interrupt()
        self.assertNotIn('fulfillment', f.row())


if __name__ == '__main__':
    unittest.main()
