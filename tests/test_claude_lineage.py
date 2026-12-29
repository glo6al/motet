#!/usr/bin/env python3
"""Reported Claude Desktop launches from fictional transcripts."""
from contextlib import nullcontext, redirect_stdout
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import server


CHILD = '11111111-1111-4111-8111-111111111111'
PARENT = '22222222-2222-4222-8222-222222222222'
OTHER = '33333333-3333-4333-8333-333333333333'
CHILD_AID = 'c:' + CHILD
PARENT_AID = 'c:' + PARENT
OTHER_AID = 'c:' + OTHER
VIA = 'launched by it in Claude Desktop'


def derived(child=CHILD, parent=PARENT, via='launch'):
    return {'type': 'derived-from', 'v': 1, 'sessionId': child,
            'sessions': [{'type': 'claude_code_session', 'id': parent, 'via': via, 'started': OTHER}]}


class ClaudeLineageTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.links_path = self.root / 'links.json'
        patches = patch.multiple(server, AGENTS={}, LINKS={}, LINKS_PATH=str(self.links_path),
                                 SEEN_SAVED={}, KNOWN_NAMES={}, LOG=[], HISTORY=None)
        patches.start()
        self.addCleanup(patches.stop)

    def transcript(self, session, *records):
        path = self.root / (session + '.jsonl')
        path.write_bytes(b''.join((json.dumps(record) + '\n').encode() if not isinstance(record, bytes)
                                  else record for record in records))
        return path

    def read(self, session, *records):
        tail = server.ClaudeTail(str(self.transcript(session, *records)))
        tail.poll()
        return tail

    def assert_reported(self):
        child = server.AGENTS[CHILD_AID]
        self.assertEqual((child['parent'], child['via']), (PARENT_AID, VIA))
        self.assertFalse(child.get('soft'))
        self.assertFalse(child.get('sub'))
        link = server.LINKS[CHILD_AID]
        self.assertEqual((link['parent'], link['how'], link['soft'], link['sub']),
                         (PARENT_AID, 'reported', False, False))
        self.assertEqual(json.loads(self.links_path.read_text())[CHILD_AID]['how'], 'reported')

    def test_parent_already_seen(self):
        self.read(PARENT, {'type': 'custom-title', 'customTitle': 'Fictional Orchard'})
        self.read(CHILD, derived())
        self.assert_reported()
        event = next(e for e in reversed(server.LOG) if e['agent'] == CHILD_AID and e['kind'] == 'agent')
        self.assertEqual(event['parent'], PARENT_AID)
        self.assertFalse(event.get('soft'))

    def test_parent_seen_later(self):
        self.read(CHILD, derived())
        self.assertNotIn(PARENT_AID, server.AGENTS)
        self.read(PARENT, {'type': 'custom-title', 'customTitle': 'Fictional Orchard'})
        self.assertIn(PARENT_AID, server.AGENTS)
        self.assert_reported()

    def test_parent_never_seen(self):
        self.read(CHILD, derived())
        self.assertEqual(set(server.AGENTS), {CHILD_AID})
        self.assert_reported()

    def test_other_via_is_ignored(self):
        self.read(CHILD, derived(via='resume'))
        self.assertNotIn('parent', server.AGENTS[CHILD_AID])
        self.assertNotIn(CHILD_AID, server.LINKS)

    def test_malformed_records_are_ignored(self):
        record = derived()
        session = record['sessions'][0]
        malformed = [
            b'{invalid JSON}\n', [], dict(record, type='user'), dict(record, v=True),
            dict(record, v=1.0), dict(record, v=2), dict(record, sessionId=OTHER),
            dict(record, sessions=session), dict(record, sessions=[None]),
            dict(record, sessions=[dict(session, type='another_session')]),
            dict(record, sessions=[dict(session, id='bad-uuid')]),
            dict(record, sessions=[dict(session, via=None)]),
        ]
        for bad in malformed:
            with self.subTest(record=bad):
                output = io.StringIO()
                with redirect_stdout(output):
                    self.read(CHILD, bad)
                self.assertEqual(output.getvalue(), '')
                self.assertNotIn('parent', server.AGENTS[CHILD_AID])
                self.assertNotIn(CHILD_AID, server.LINKS)

    def test_unknown_or_malformed_entries_are_skipped_one_by_one(self):
        record = derived()
        session = record['sessions'][0]
        self.read(CHILD, dict(record, sessions=['malformed entry', dict(session, type='another_session', via='launch'), session]))
        self.assert_reported()

    def test_long_first_record_that_is_not_derived_from_is_not_parsed(self):
        path = self.transcript(CHILD, {'type': 'user', 'text': 'x' * (server.ClaudeTail.HEAD_RECORD_MAX * 4)},
                               {'type': 'ignored', 'padding': 'x' * server.BACKLOG})
        with patch.object(server.ClaudeTail, 'first_record', autospec=True) as head, \
                patch.object(server.json, 'loads', side_effect=AssertionError('the long first record was parsed')) as loads:
            server.ClaudeTail(str(path))
            head.assert_not_called()

    def test_only_the_first_sixteen_entries_are_looked_at(self):
        record = derived()
        session = record['sessions'][0]
        self.read(CHILD, dict(record, sessions=['filler'] * 16 + [session]))
        self.assertNotIn('parent', server.AGENTS[CHILD_AID])
        self.read(CHILD, dict(record, sessions=['filler'] * 15 + [session]))
        self.assert_reported()

    def test_only_the_first_record_counts(self):
        self.read(CHILD, {'type': 'custom-title', 'customTitle': 'Fictional Seedling'}, derived())
        self.assertNotIn('parent', server.AGENTS[CHILD_AID])
        self.assertNotIn(CHILD_AID, server.LINKS)

    def test_cycle_is_refused(self):
        self.read(PARENT, derived(child=PARENT, parent=CHILD))
        self.read(CHILD, derived())
        self.assertEqual(server.LINKS[PARENT_AID]['parent'], CHILD_AID)
        self.assertNotIn('parent', server.AGENTS[CHILD_AID])
        self.assertNotIn(CHILD_AID, server.LINKS)

    def test_report_never_replaces_inferred_or_related_links(self):
        for via in ('matched a launch', 'related work in the same folder'):
            with self.subTest(via=via):
                server.unlink(CHILD_AID)
                server.describe(CHILD_AID, parent=OTHER_AID, via=via, soft=True)
                self.assertEqual(server.AGENTS[CHILD_AID]['parent'], OTHER_AID)
                self.read(CHILD, derived())
                self.assertEqual(server.decision_parent(server.AGENTS[CHILD_AID]), OTHER_AID)
                self.assertEqual(server.LINKS[CHILD_AID]['via'], via)

    def test_report_cannot_replace_recorded_link(self):
        server.describe(CHILD_AID, parent=OTHER_AID, via='runtime metadata')
        self.read(CHILD, derived())
        self.assertEqual(server.AGENTS[CHILD_AID]['parent'], OTHER_AID)
        self.assertEqual(server.LINKS[CHILD_AID]['how'], 'recorded')

    def test_recorded_link_replaces_report_even_for_same_parent(self):
        for parent in (PARENT_AID, OTHER_AID):
            server.unlink(CHILD_AID)
            self.read(CHILD, derived())
            server.describe(CHILD_AID, parent=parent, via='runtime metadata')
            self.assertEqual(server.AGENTS[CHILD_AID]['parent'], parent)
            self.assertEqual(server.LINKS[CHILD_AID]['how'], 'recorded')
            self.assertEqual(server.officer_relation(server.AGENTS[CHILD_AID])['how'], 'recorded')

    def test_inferred_link_replaces_report(self):
        self.read(CHILD, derived())
        server.describe(CHILD_AID, parent=OTHER_AID, via='matched launch', soft=True)
        self.assertEqual(server.decision_parent(server.AGENTS[CHILD_AID]), OTHER_AID)
        self.assertEqual(server.LINKS[CHILD_AID]['how'], 'inferred')

    def test_stronger_link_drops_only_reports_closing_cycle(self):
        for soft in (False, True):
            with self.subTest(soft=soft):
                server.AGENTS.clear(); server.LINKS.clear()
                server.describe(PARENT_AID, parent=CHILD_AID, via=VIA)
                server.describe(CHILD_AID, parent=PARENT_AID, via='runtime' if not soft else 'matched launch', soft=soft)
                self.assertEqual(server.decision_parent(server.AGENTS[CHILD_AID]), PARENT_AID)
                self.assertNotIn(PARENT_AID, server.LINKS)
                self.assertNotIn('parent', server.AGENTS[PARENT_AID])
                self.assertNotIn(PARENT_AID, json.loads(self.links_path.read_text()))
                cleared = [e for e in server.LOG if e['agent'] == PARENT_AID and e['kind'] == 'agent'][-1]
                self.assertNotIn('parent', cleared)
        # A loop wholly made of stronger edges is still refused.
        server.AGENTS.clear(); server.LINKS.clear()
        server.describe(PARENT_AID, parent=CHILD_AID, via='runtime')
        server.describe(CHILD_AID, parent=PARENT_AID, via='runtime')
        self.assertNotIn(CHILD_AID, server.LINKS)

    def test_reported_evidence_and_claude_eligibility(self):
        import claude_mod
        import officer_capabilities
        server.describe(CHILD_AID, runtime='Claude', cwd=str(self.root), parent=PARENT_AID, via=VIA)
        child = server.AGENTS[CHILD_AID]
        self.assertTrue(claude_mod.eligible(CHILD_AID, child))
        projected = officer_capabilities.live_view('fictional', server.AGENTS, [], {})
        fact = next(f for f in projected['facts'] if f['chat_id'] == CHILD_AID and f['field'] == 'parent')
        self.assertEqual(fact['value']['qualification'], 'reported')
        server.describe(CHILD_AID, parent=PARENT_AID, via='runtime')
        self.assertFalse(claude_mod.eligible(CHILD_AID, child))

    def test_receiving_capability_ignores_reported_parent(self):
        import claude_mod
        import sqlite3
        import threading
        import time
        from types import SimpleNamespace
        from unittest.mock import Mock
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.execute('CREATE TABLE claude_mod_enrollments (id TEXT, active INTEGER)')
        db.execute("INSERT INTO claude_mod_enrollments VALUES ('fictional', 1)")
        db.execute('CREATE TABLE claude_mod_grants (id TEXT, active INTEGER, peer_receive INTEGER)')
        db.execute("INSERT INTO claude_mod_grants VALUES ('fictional-grant', 1, 1)")
        mods = object.__new__(claude_mod.ClaudeMod)
        mods.db = db
        mods.room_snapshot = None
        mods.maintain = Mock()
        mods._decision = Mock(return_value=(0, False, 0))
        mods.get = Mock(return_value=dict(id='fictional', agent=CHILD_AID, project=str(self.root), active=True,
                                          grant_id='fictional-grant', peer_protocol=1, receipt_only=False,
                                          generation='fictional-generation', last_seen=time.time()))
        store = SimpleNamespace(available=False, codex_available=False, worker_failed=False,
                                lock=threading.RLock(), db=db, mods=mods,
                                _worker_delivery_scope=nullcontext, _worker_maintenance_scope=nullcontext)
        from duplum.storage_views import StorageViews
        store._storage_views = StorageViews.shared(db, store.lock)
        mods.store = store
        server.describe(CHILD_AID, runtime='Claude', cwd=str(self.root), parent=PARENT_AID, via=VIA)
        self.assertEqual(server.shared_directory_snapshot(store)[CHILD_AID]['capability'], 'reachable')
        # A guessed link from a matched launch is not a recorded parent either (effd3a5); a recorded one still is.
        server.describe(CHILD_AID, parent=PARENT_AID, via='matched launch', soft=True)
        self.assertEqual(server.shared_directory_snapshot(store)[CHILD_AID]['capability'], 'reachable')
        server.describe(CHILD_AID, parent=PARENT_AID, via='runtime')
        recorded = server.shared_directory_snapshot(store)[CHILD_AID]
        self.assertEqual((recorded['capability'], recorded['readiness_cause']), ('unavailable', 'room_mismatch'))

    def test_loading_cycle_discards_reports_in_either_file_order(self):
        for reverse in (False, True):
            rows = [(CHILD_AID, dict(parent=PARENT_AID, via='runtime')),
                    (PARENT_AID, dict(parent=CHILD_AID, via=VIA))]
            if reverse:
                rows.reverse()
            self.links_path.write_text(json.dumps(dict(rows)))
            server.LINKS.clear()
            server.load_links()
            self.assertEqual(set(server.LINKS), {CHILD_AID})

    def test_loading_cycle_without_reports_drops_the_inferred_link(self):
        for reverse in (False, True):
            rows = [(CHILD_AID, dict(parent=PARENT_AID, via='runtime')),
                    (PARENT_AID, dict(parent=CHILD_AID, via='matched launch', soft=True))]
            if reverse:
                rows.reverse()
            self.links_path.write_text(json.dumps(dict(rows)))
            server.LINKS.clear()
            server.load_links()
            with self.subTest(reverse=reverse):
                self.assertEqual(set(server.LINKS), {CHILD_AID})

    def test_legacy_saved_link_loads_as_reported(self):
        self.links_path.write_text(json.dumps({CHILD_AID: dict(parent=PARENT_AID, via=VIA, how='recorded')}))
        server.load_links()
        server.describe(CHILD_AID, name='Carl')
        self.assertEqual(server.LINKS[CHILD_AID]['how'], 'reported')
        self.assertEqual(server.AGENTS[CHILD_AID]['parent'], PARENT_AID)
        self.assertEqual(server.officer_relation(server.AGENTS[CHILD_AID])['how'], "reported by the chat's own log")
        self.assertIsNone(server.decision_parent(server.AGENTS[CHILD_AID]))

    def test_tail_replay_reads_the_head_once(self):
        path = self.transcript(CHILD, derived(), {'type': 'ignored', 'padding': 'x' * server.BACKLOG},
                               {'type': 'custom-title', 'customTitle': 'Fictional Seedling'})
        with patch.object(server.ClaudeTail, 'first_record', autospec=True,
                          side_effect=server.ClaudeTail.first_record) as head:
            tail = server.ClaudeTail(str(path))
            self.assertGreater(tail.off, path.read_bytes().index(b'\n'))
            tail.poll()
            tail.poll()
            head.assert_called_once()
        self.assertEqual(server.AGENTS[CHILD_AID]['name'], 'Fictional Seedling')
        self.assert_reported()

    def test_first_record_can_arrive_in_pieces(self):
        raw = (json.dumps(derived()) + '\n').encode()
        path = self.transcript(CHILD, raw[:30])
        tail = server.ClaudeTail(str(path))
        tail.poll()
        self.assertNotIn(CHILD_AID, server.LINKS)
        with path.open('ab') as stream:
            stream.write(raw[30:])
        tail.poll()
        self.assert_reported()


if __name__ == '__main__':
    unittest.main()
