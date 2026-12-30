"""Pure archive planning against the independent version-2 build-1 verifier."""
from contextlib import closing
import json
from pathlib import Path
import runpy
import sqlite3
import unittest
import uuid

from duplum import historical_binding, owner_protocol
from duplum.downgrade_archive import ARCHIVE_SQL, ArchiveError, forward_bindings, seal_archive


oracle = runpy.run_path(str(Path(__file__).resolve().parents[2] / 'tests' / 'downgrade_archive.py'))


def uid(number):
    return str(uuid.UUID(int=number))


class ArchivePlanTests(unittest.TestCase):
    def setUp(self):
        stored = ' { "question": "Fictional ✓" } '
        self.data = dict(
            admissions=[[uid(1), 'a' * 64, 'accepted', 6, 1], [uid(2), 'b' * 64, 'refused', 7, 0]],
            refusals=[[uid(2), 'b' * 64, 'generic', 409, 'Fictional refusal.', 7],
                      [uid(4), 'd' * 64, 'generic', 409, 'Fictional protected ID.', 7]],
            historical=[[uid(3), json.dumps(historical_binding.canonical_record(uid(3), stored), indent=1)]],
            identities=[[uid(1), ' { "path": "Fictional ✓.jsonl" } ']],
        )
        self.empty = {key: [] for key in self.data}
        self.routes = {uid(1): 'insert', uid(2): 'preexisting', uid(3): 'insert', uid(4): 'native'}

    def seal(self):
        return seal_archive(self.data, 'fictional-cohort', self.routes, expiry_ids={uid(2)},
                            native_ids={uid(4)}, live_control_ids={uid(3)})

    def forward(self, archive, **changes):
        options = dict(current_bindings=self.empty, expiry_ids={uid(1), uid(2), uid(3), uid(8)},
                       native_ids={uid(4)})
        options.update(changes)
        return forward_bindings(archive.body, archive.seal, archive.seal, 'fictional-cohort', **options)

    def test_exact_archive_body_passes_the_build_one_oracle(self):
        archive = self.seal()
        with closing(sqlite3.connect(':memory:')) as db:
            owner_protocol.initialize(db)
            with db:
                db.execute(oracle['HISTORICAL_SQL'])
                db.execute('CREATE TABLE expired_controls (id TEXT PRIMARY KEY)')
                db.execute(ARCHIVE_SQL)
                db.execute('INSERT INTO duplum_downgrade_archive VALUES (1,?,?)',
                           (archive.body, archive.seal))
                db.executemany('INSERT INTO expired_controls VALUES (?)',
                               ((ident,) for ident in (*archive.expiry_inserts, uid(2), uid(8))))
            verified = oracle['check'](db, archive.seal, 'fictional-cohort',
                                       released_guard_predicate=lambda conn, ident: ident == uid(4))
        self.assertEqual(verified['data'], self.data)
        self.assertEqual(verified['inserted_expiry_ids'], [uid(1)])
        self.assertEqual(verified['release_held_expiry_ids'], [uid(3)])
        self.assertEqual(archive.expiry_inserts, (uid(1), uid(3)))
        forward = self.forward(archive)
        self.assertEqual(forward.data, self.data)
        self.assertEqual(forward.remove_expiry_ids, (uid(1),))

    def test_anchor_and_coverage_are_rechecked_before_forward_plan(self):
        archive = self.seal()
        with self.assertRaises(ArchiveError):
            forward_bindings(archive.body, archive.seal, '1' * 64, 'fictional-cohort',
                             current_bindings=self.empty, expiry_ids={uid(1), uid(2), uid(3)},
                             native_ids={uid(4)})
        for changes in (
            dict(expiry_ids={uid(1), uid(3)}), dict(native_ids=set()), dict(current_bindings=self.data),
            dict(expiry_ids={uid(1), uid(2), uid(3), uid(4)}),
        ):
            with self.subTest(changes=changes), self.assertRaises(ArchiveError):
                self.forward(archive, **changes)

    def test_missing_route_or_lost_coverage_refuses_archive_planning(self):
        del self.routes[uid(4)]
        with self.assertRaises(ArchiveError):
            self.seal()
        self.routes[uid(4)] = 'insert'
        self.routes[uid(2)] = 'native'
        with self.assertRaises(ArchiveError):
            self.seal()
