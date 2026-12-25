"""Parent lookup keeps plain status updates independent of group scans."""
import json
from pathlib import Path
import sqlite3
import sys
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import officer_action_ids as ids


class ParentLookupTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.db.execute('CREATE TABLE asks(id TEXT PRIMARY KEY,decision TEXT)')

    def test_plain_saved_id_returns_without_parsing_or_scanning(self):
        self.db.executemany('INSERT INTO asks VALUES (?,?)', [('parent', '{'), ('other', '{')])
        statements = []
        self.db.set_trace_callback(statements.append)
        with patch.object(ids.json, 'loads', side_effect=AssertionError('Plain updates do not parse decisions')):
            self.assertEqual(ids.parent_for_row(self.db, dict(request_id='parent', author='motet')), 'parent')
        self.assertEqual(len(statements), 1)
        self.assertTrue(statements[0].startswith('SELECT 1 FROM asks WHERE id='))

    def test_child_scan_still_requires_exact_recipient_and_text(self):
        parent = '44444444-4444-4444-8444-444444444444'
        decision = dict(kind='relay', agent='x:first', question='First.',
            also=[dict(agent='c:second', question='Second.')])
        self.db.execute('INSERT INTO asks VALUES (?,?)', (parent, json.dumps(decision)))
        row = ids.message_plan(parent, decision)[1]
        self.assertEqual(ids.parent_for_row(self.db, row), parent)
        self.assertIsNone(ids.parent_for_row(self.db, dict(row, question='Different.')))

    def test_optional_lookup_error_returns_no_parent(self):
        db = Mock()
        db.execute.side_effect = sqlite3.OperationalError('Fictional read failure')
        self.assertIsNone(ids.parent_for_row(db, dict(request_id='parent', author='motet')))


if __name__ == '__main__':
    unittest.main()
