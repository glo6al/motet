"""Identifier-bearing inspection reads choose fixed SQL before touching SQLite."""
from contextlib import closing
import sqlite3
import unittest
from duplum.move_records import MoveInspectionOperations
from duplum.native_records import NativeOperations


COLUMNS = (('peer_requests', 'transport_id'), ('shared_bridge_requests', 'transport_id'),
           ('peer_execution', 'request_id'), ('peer_execution_events', 'request_id'),
           ('peer_reply_admissions', 'request_id'))
FIELDS = ('id', 'rollout_path', 'cwd', 'archived', 'source', 'agent_path',
          'thread_source', 'originator', 'attached_thread_parent_id')


class Probe:
    def __init__(self, failure=None):
        self.calls = []
        self.cursor = object()
        self.failure = failure
    def execute(self, *args):
        self.calls.append(args)
        if self.failure is not None:
            raise self.failure
        return self.cursor


def invoke(call):
    try:
        return call(), None
    except BaseException as error:
        return None, error


class TextSubclass(str):
    pass


class ListSubclass(list):
    pass


class FiniteInspectionInputsTests(unittest.TestCase):
    def test_all_five_move_columns_keep_exact_sql_and_raw_cursor(self):
        db = Probe()
        operation = MoveInspectionOperations(db)
        for table, column in COLUMNS:
            with self.subTest(table=table):
                value, error = invoke(lambda: operation.column_ids(table, column))
                self.assertIsNone(error)
                self.assertIs(value, db.cursor)
                self.assertEqual(db.calls[-1], ('SELECT ' + column + ' FROM ' + table,))
        self.assertEqual(len(db.calls), 5)

    def test_move_unknown_crafted_and_nonplain_identifiers_refuse_before_sql(self):
        invalid = [('requests', 'id'), ('owner_admissions', 'id'), ('peer_requests', 'id'),
                   ('peer_requests; DROP TABLE requests', 'transport_id'),
                   ('peer_requests', 'transport_id FROM requests --'),
                   (None, 'transport_id'), ('peer_requests', None),
                   (b'peer_requests', 'transport_id'), ('peer_requests', b'transport_id'),
                   (TextSubclass('peer_requests'), 'transport_id'),
                   ('peer_requests', TextSubclass('transport_id'))]
        for table, column in invalid:
            with self.subTest(table=table, column=column):
                db = Probe()
                value, error = invoke(lambda: MoveInspectionOperations(db).column_ids(table, column))
                self.assertIsNone(value)
                self.assertIs(type(error), ValueError)
                self.assertEqual(db.calls, [])

    def test_native_all_nine_fields_order_duplicates_selection_and_binding_object_stay_exact(self):
        for fields in (list(FIELDS), FIELDS, ('source', 'id', 'id'), ['attached_thread_parent_id']):
            for selected in (False, True):
                with self.subTest(fields=fields, selected=selected):
                    db = Probe()
                    original_fields = tuple(fields)
                    params = [b'opaque\x00id', 3] if selected else [3]
                    value, error = invoke(lambda: NativeOperations(db).thread_rows(fields, selected, params))
                    self.assertIsNone(error)
                    self.assertIs(value, db.cursor)
                    query = 'SELECT ' + ','.join(fields) + ' FROM threads'
                    if selected:
                        query += ' WHERE id=?'
                    self.assertEqual(db.calls, [(query + ' LIMIT ?', params)])
                    self.assertIs(db.calls[0][1], params)
                    self.assertEqual(tuple(fields), original_fields)

    def test_native_unknown_crafted_and_nonplain_fields_refuse_before_sql(self):
        invalid = [None, True, 'id', b'id', {'id': 1}, iter(['id']), [], (), ListSubclass(['id']),
                   ['unknown'], ['id,secret'], ['id FROM threads; DROP TABLE threads --'],
                   [None], [b'id'], [TextSubclass('id')]]
        for fields in invalid:
            with self.subTest(fields=repr(fields)):
                db = Probe()
                value, error = invoke(lambda: NativeOperations(db).thread_rows(fields, False, (1,)))
                self.assertIsNone(value)
                self.assertIs(type(error), ValueError)
                self.assertEqual(db.calls, [])

    def test_valid_identifiers_forward_the_exact_original_database_exception(self):
        for call in (lambda db: MoveInspectionOperations(db).column_ids('peer_requests', 'transport_id'),
                     lambda db: NativeOperations(db).thread_rows(['id'], False, (1,))):
            for failure in (sqlite3.OperationalError('Fictional locked database.'),
                            sqlite3.ProgrammingError('Fictional closed database.')):
                with self.subTest(call=call, failure=failure):
                    db = Probe(failure)
                    _, error = invoke(lambda: call(db))
                    self.assertIs(error, failure)
                    self.assertEqual(len(db.calls), 1)

    def test_fixed_identifiers_read_real_rows_without_changing_result_container(self):
        with closing(sqlite3.connect(':memory:')) as db:
            for number, (table, column) in enumerate(COLUMNS):
                db.execute('CREATE TABLE ' + table + '(' + column + ' TEXT)')
                db.execute('INSERT INTO ' + table + ' VALUES (?)', ('fixture-' + str(number),))
                cursor = MoveInspectionOperations(db).column_ids(table, column)
                self.assertIsInstance(cursor, sqlite3.Cursor)
                self.assertEqual(cursor.fetchall(), [('fixture-' + str(number),)])
            db.execute('CREATE TABLE threads(' + ','.join(field + ' TEXT' for field in FIELDS) + ')')
            values = tuple('fixture-' + str(number) for number in range(9))
            db.execute('INSERT INTO threads VALUES (' + ','.join('?' for _ in FIELDS) + ')', values)
            params = [values[0], 2]
            cursor = NativeOperations(db).thread_rows(list(FIELDS), True, params)
            self.assertIsInstance(cursor, sqlite3.Cursor)
            self.assertEqual(cursor.fetchall(), [values])


if __name__ == '__main__':
    unittest.main()
