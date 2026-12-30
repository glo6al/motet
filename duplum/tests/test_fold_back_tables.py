"""Table put-back planning from fictional SQLite snapshots."""
from contextlib import closing
import sqlite3
import unittest

from duplum import namespace, storage
from duplum.fold_back import FoldBackRefused
from duplum.fold_back_tables import RETURNED_ROW_TABLES, table_back_plan
from split_fixture import OWNER_CHANGE_FRONTIER, _synthetic_host


class TableBackTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        _synthetic_host(self.db)
        self.db.execute(namespace.HISTORICAL_SQL)
        self.db.execute(storage.META_SQL)
        self.db.execute('CREATE TABLE duplum_move_proof (dummy TEXT)')

    def plan(self, **options):
        schema = storage.StorageOperations(self.db).schema_rows()
        rows = {name: tuple(self.db.execute('SELECT rowid,* FROM ' + name + ' ORDER BY rowid'))
                for name in RETURNED_ROW_TABLES}
        sequence = self.db.execute("SELECT seq FROM sqlite_sequence WHERE name='owner_changes'")
        return table_back_plan(schema, rows, sequence, **options)

    def test_replays_exact_stored_declarations_and_rowids(self):
        self.db.execute('ALTER TABLE peer_requests ADD COLUMN "Old Spelling" BLOB')
        self.db.execute('DROP INDEX peer_requests_target')
        self.db.execute('CREATE INDEX "peer_requests_target" ON "peer_requests" (target, created DESC)')
        self.db.execute('INSERT INTO peer_requests (rowid,sender,client_id,target,payload_hash,transport_id,'
                        'created,launched,"Old Spelling") VALUES (?,?,?,?,?,?,?,?,?)',
                        (-41, 'fictional-sender', 'fictional-client', 'fictional-✓', 'fictional-hash',
                         'fictional-transport', 2.5, None, b'\x00\xff'))
        self.db.execute("INSERT INTO owner_historical_bindings VALUES ('fictional-id','retained by archive')")
        self.db.execute("INSERT INTO owner_admissions VALUES ('fictional-id','hash','accepted',2,1)")

        plan = self.plan()
        returned = {table.name: table for table in plan.tables}
        bindings = {'owner_admissions', 'owner_refusals', 'owner_record_identity', 'owner_historical_bindings'}
        self.assertEqual(set(returned), set(storage.BRIDGE_TABLES) | bindings | {'owner_changes'})
        self.assertEqual({name for name, table in returned.items() if table.replace_tombstone},
                         set(storage.BRIDGE_TABLES))
        self.assertTrue(all(not returned[name].rows for name in bindings))
        self.assertEqual(returned['owner_changes'].rows, ())
        self.assertEqual(plan.owner_changes_sequence, OWNER_CHANGE_FRONTIER)

        table = returned['peer_requests']
        with closing(sqlite3.connect(':memory:')) as replay:
            replay.execute(table.declaration)
            replay.executemany('INSERT INTO peer_requests (rowid,sender,client_id,target,payload_hash,'
                               'transport_id,created,launched,"Old Spelling") VALUES (?,?,?,?,?,?,?,?,?)', table.rows)
            for _, statement in table.indexes:
                replay.execute(statement)
            # Shared guards are installed separately, after the table replay.
            schema = ("SELECT type,name,sql FROM sqlite_master WHERE tbl_name='peer_requests' "
                      "AND type IN ('table','index') ORDER BY name")
            rows = 'SELECT rowid,* FROM peer_requests'
            self.assertEqual(replay.execute(schema).fetchall(), self.db.execute(schema).fetchall())
            self.assertEqual(replay.execute(rows).fetchall(), self.db.execute(rows).fetchall())
            self.assertEqual(replay.execute(rows).fetchone()[0], -41)

    def test_selected_sequence_distinguishes_absent_zero_and_empty_log(self):
        self.db.execute('CREATE TABLE fictional_counter (id INTEGER PRIMARY KEY AUTOINCREMENT)')
        self.db.execute('INSERT INTO fictional_counter VALUES (999)')
        self.assertEqual(self.plan().owner_changes_sequence, OWNER_CHANGE_FRONTIER)
        self.db.execute("DELETE FROM sqlite_sequence WHERE name='owner_changes'")
        self.assertIsNone(self.plan().owner_changes_sequence)
        self.db.execute("INSERT INTO sqlite_sequence VALUES ('owner_changes', 0)")
        self.assertEqual(self.plan().owner_changes_sequence, 0)
        self.db.execute("INSERT INTO sqlite_sequence VALUES ('owner_changes', 5)")
        with self.assertRaisesRegex(FoldBackRefused, 'sequence'):
            self.plan()

    def test_reservation_decisions_preserve_or_omit_exact_rows(self):
        self.db.executemany('INSERT INTO foreign_ids(rowid,id,class) VALUES (?,?,?)', (
            (2, 'fictional-attachment', 'attachment'), (4, 'fictional-host', 'host_kept'),
            (7, 'fictional-control', 'control'), (8, 'fictional-next-control', 'control'),
        ))
        for verified in ((), ('host_kept',)):
            with self.subTest(verified=verified), self.assertRaisesRegex(FoldBackRefused, 'reservation class'):
                self.plan(verified_reservation_classes=verified)
        reason = 'Fictional omission decision'
        with self.assertRaisesRegex(FoldBackRefused, 'reservation class'):
            self.plan(omitted_reservation_reasons={'control': reason})
        plan = self.plan(verified_reservation_classes=('host_kept',),
                         omitted_reservation_reasons={'control': reason})
        table = next(table for table in plan.tables if table.name == 'foreign_ids')
        self.assertEqual(table.rows, ((2, 'fictional-attachment', 'attachment'),
                                      (4, 'fictional-host', 'host_kept')))
        self.assertEqual(plan.omitted_reservations, (('control', 2, reason),))
