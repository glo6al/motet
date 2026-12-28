"""Native metadata queries keep their caller's bounds, checks and connection."""
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from duplum import antigravity, codex_transcript
from duplum.native_records import NativeOperations


OPAQUE = b'opaque\x00-id'
FIELDS = ['id', 'rollout_path', 'cwd', 'archived', 'source', 'agent_path']
CASES = (
 ('query_only', (), ('PRAGMA query_only=ON',)),
 ('summary', (OPAQUE, False), ('SELECT substr(title,1,201), substr(workspace_uris,1,8193), '
    'substr(status,1,129), substr(agent_name,1,121), substr(parent_conversation_id,1,65), not_fully_idle'
    ' FROM conversation_summaries WHERE conversation_id=? LIMIT 2', (OPAQUE,))),
 ('summary', (OPAQUE, True), ('SELECT substr(title,1,201), substr(workspace_uris,1,8193), '
    'substr(status,1,129), substr(agent_name,1,121), substr(parent_conversation_id,1,65), not_fully_idle'
    ', substr(project_id,1,201), nesting_depth, substr(last_modified_time,1,81)'
    ' FROM conversation_summaries WHERE conversation_id=? LIMIT 2', (OPAQUE,))),
 ('thread_columns', (), ('PRAGMA table_info(threads)',)),
 ('thread_rows', (FIELDS, False, [17]), ('SELECT id,rollout_path,cwd,archived,source,agent_path FROM threads LIMIT ?', [17])),
 ('thread_rows', (FIELDS, True, [OPAQUE, 17]), ('SELECT id,rollout_path,cwd,archived,source,agent_path FROM threads WHERE id=? LIMIT ?', [OPAQUE, 17])),
)


class StatementCases(unittest.TestCase):
    def test_queries_keep_exact_columns_bounds_parameters_and_raw_cursors(self):
        calls, cursor = [], object()
        class Database:
            def execute(self, *args):
                calls.append(args)
                return cursor
            def commit(self):
                raise AssertionError('Native reader cannot commit.')
            def rollback(self):
                raise AssertionError('Native reader cannot roll back.')
        operations = NativeOperations(Database())
        for name, args, expected in CASES:
            with self.subTest(operation=name, args=args):
                calls.clear()
                self.assertIs(getattr(operations, name)(*args), cursor)
                self.assertEqual(calls, [expected])
                if name == 'thread_rows':
                    self.assertIs(calls[0][1], args[2])

    def test_query_errors_keep_the_original_type_and_instance(self):
        failure = sqlite3.OperationalError('Fictional native index failure.')
        class Database:
            def execute(self, *args):
                raise failure
        operations = NativeOperations(Database())
        for name, args, _ in CASES:
            with self.subTest(operation=name, args=args):
                with self.assertRaises(sqlite3.OperationalError) as caught:
                    getattr(operations, name)(*args)
                self.assertIs(caught.exception, failure)

    def test_real_summary_query_follows_readonly_on_the_same_native_connection(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            ident = '11111111-1111-4111-8111-111111111111'
            db = sqlite3.connect(str(root / 'conversation_summaries.db'))
            try:
                db.execute('CREATE TABLE conversation_summaries (conversation_id,title,workspace_uris,status,agent_name,parent_conversation_id,not_fully_idle)')
                db.execute('INSERT INTO conversation_summaries VALUES (?,?,?,?,?,?,?)',
                           (ident, 'Fictional title', '[]', 'CASCADE_RUN_STATUS_IDLE', '', '', 0))
                db.commit()
            finally:
                db.close()
            calls = []
            readonly, summary = NativeOperations.query_only, NativeOperations.summary
            def read_only(view):
                calls.append(('read_only', view.db))
                return readonly(view)
            def query(view, selected, messaging):
                calls.append(('summary', view.db, selected, messaging))
                return summary(view, selected, messaging)
            with patch.object(antigravity, 'identity', return_value=(ident, str(root))), \
                    patch.object(NativeOperations, 'query_only', new=read_only), \
                    patch.object(NativeOperations, 'summary', new=query):
                result = antigravity._metadata(root / 'unused.jsonl', str(root))
            self.assertEqual(result['name'], 'Fictional title')
            self.assertEqual([call[0] for call in calls], ['read_only', 'summary'])
            self.assertIs(calls[1][1], calls[0][1])
            self.assertEqual(calls[1][2:], (ident, False))

    @unittest.skipUnless(codex_transcript.private_storage.folder_walk_available(),
                         'Native transcript metadata requires the existing no-link folder walk.')
    def test_real_index_keeps_optional_columns_selected_lookup_and_existing_limit_refusal(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            db = sqlite3.connect(str(root / 'state_5.sqlite'))
            try:
                db.execute('CREATE TABLE threads(id,rollout_path,cwd,archived,source,agent_path)')
                db.executemany('INSERT INTO threads VALUES (?,?,?,?,?,?)',
                               [('first', 'first.jsonl', str(root), 0, 'cli', 'kept'),
                                ('second', 'second.jsonl', str(root), 0, 'cli', 'other')])
                db.commit()
            finally:
                db.close()
            calls = []
            rows = NativeOperations.thread_rows
            def read(view, fields, selected, params):
                calls.append((list(fields), selected, list(params)))
                return rows(view, fields, selected, params)
            with patch.object(NativeOperations, 'thread_rows', new=read):
                result = codex_transcript.index(str(root), 'first', limit=1)
                self.assertEqual(result['first']['agent_path'], 'kept')
                with self.assertRaises(codex_transcript.Unavailable):
                    codex_transcript.index(str(root), limit=1)
            self.assertEqual(calls, [(FIELDS, True, ['first', 2]), (FIELDS, False, [2])])


if __name__ == '__main__':
    unittest.main()
