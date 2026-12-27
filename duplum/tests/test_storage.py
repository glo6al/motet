"""Storage and recovery operate only on private disposable fixture records."""
from contextlib import closing
import json
import os
from pathlib import Path
import random
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from duplum import private_storage, storage


class StorageTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.host = self.root / 'host'
        private_storage.make_private_folder(str(self.host))
        self.partner = self.host / 'duplum'
        self.origin = 1780621
        self.children = []
        self.addCleanup(self.stop_children)

    def stop_children(self):
        for child in self.children:
            if child.poll() is None:
                child.kill()
            child.communicate(timeout=15)

    def private_bytes(self, path, raw):
        fd = private_storage.open_private_rw(str(path), not path.exists())
        try:
            os.ftruncate(fd, 0)
            os.write(fd, raw)
            os.fsync(fd)
        finally:
            os.close(fd)

    def database(self, path, *, origin=None):
        self.private_bytes(path, b'')
        with closing(sqlite3.connect(str(path))) as db, db:
            if origin is not None:
                db.execute('PRAGMA application_id=%d' % origin)
            db.execute('CREATE TABLE requests(id INTEGER PRIMARY KEY,value INTEGER NOT NULL,pad BLOB NOT NULL)')
            db.executemany('INSERT INTO requests VALUES (?,0,?)', ((index, b'x' * 8192) for index in range(64)))
        return path

    def values(self, path):
        with closing(sqlite3.connect(Path(path).as_uri() + '?mode=ro', uri=True)) as db:
            return [row[0] for row in db.execute('SELECT DISTINCT value FROM requests')]

    def names(self):
        return sorted(str(path.relative_to(self.host)) for path in self.host.rglob('*'))

    def proof(self):
        path = self.root / 'proof'
        storage.initialize_proof(str(path))
        return path

    def pair(self, state='split', min_reader=None):
        minimum = storage.CURRENT_READER if min_reader is None else min_reader
        main = self.database(self.host / storage.HOST_DATABASE)
        self.private_bytes(self.host / storage.HOST_LOCK, b'')
        private_storage.make_private_folder(str(self.partner))
        partner = self.database(self.partner / storage.DATABASE, origin=self.origin)
        self.private_bytes(self.partner / storage.LOCK_FILE, b'')
        self.private_bytes(self.partner / storage.ORIGIN_FILE,
                           json.dumps({'version': 1, 'origin': self.origin}).encode('utf-8'))
        self.host_marker(main, state, minimum)
        with closing(sqlite3.connect(str(partner))) as db, db:
            db.execute(storage.META_SQL)
            db.execute('INSERT INTO %s VALUES (1,?,?,?,?)' % storage.META_TABLE,
                       (storage.FORMAT_VERSION, self.origin, minimum, state))
        # The opener checks the table map, not each future store's schema. These
        # inert named tables keep the recovery fixture independent of adapters.
        with closing(sqlite3.connect(str(partner))) as db, db:
            for name in storage.PRODUCTION_LAYOUT.tables - {'requests', storage.META_TABLE}:
                db.execute('CREATE TABLE %s (fixture_value INTEGER)' % name)
        return main, partner

    def host_marker(self, path, state, minimum):
        with closing(sqlite3.connect(str(path))) as db, db:
            for name, value in storage.encode_host_marker(self.origin, minimum, state).items():
                db.execute('PRAGMA %s=%d' % (name, value))

    def test_proof_opener_reopens_same_origin_and_releases_the_lock(self):
        path = self.proof()
        marker = (path / storage.PROOF_LAYOUT.origin_file).read_bytes()
        with closing(storage.open_checked(str(path), layout=storage.PROOF_LAYOUT)) as opened:
            self.assertEqual(opened.origin, json.loads(marker)['origin'])
            self.assertEqual(opened.db.execute('PRAGMA application_id').fetchone()[0], opened.origin)
        with closing(storage.open_checked(str(path), layout=storage.PROOF_LAYOUT)):
            pass
        self.assertEqual((path / storage.PROOF_LAYOUT.origin_file).read_bytes(), marker)

    def test_missing_marker_and_wrong_origin_refuse_without_repair(self):
        for remove in (False, True):
            with self.subTest(remove=remove):
                path = self.root / ('proof-' + str(remove))
                storage.initialize_proof(str(path))
                marker = path / storage.PROOF_LAYOUT.origin_file
                database = path / storage.PROOF_LAYOUT.database
                before = database.read_bytes()
                if remove:
                    marker.unlink()
                else:
                    value = json.loads(marker.read_text(encoding='utf-8'))
                    value['origin'] = value['origin'] % (2 ** 31 - 1) + 1
                    self.private_bytes(marker, json.dumps(value).encode('utf-8'))
                with self.assertRaises(OSError):
                    storage.open_checked(str(path), layout=storage.PROOF_LAYOUT)
                self.assertEqual(database.read_bytes(), before)
                self.assertEqual(marker.exists(), not remove)

    def test_second_opener_is_refused_until_the_first_closes(self):
        path = self.proof()
        with closing(storage.open_checked(str(path), layout=storage.PROOF_LAYOUT)):
            with self.assertRaises(OSError):
                storage.open_checked(str(path), layout=storage.PROOF_LAYOUT)
        with closing(storage.open_checked(str(path), layout=storage.PROOF_LAYOUT)):
            pass

    def test_linked_and_second_link_companions_refuse_before_database_writes(self):
        path = self.proof()
        database = path / storage.PROOF_LAYOUT.database
        before = database.read_bytes()
        target = self.root / 'outside-journal'
        self.private_bytes(target, b'Fictional companion bytes.')
        for suffix in ('-journal', '-wal', '-shm', '-mj123456'):
            for second_link in (False, True):
                if not second_link and os.name != 'posix':
                    continue  # Windows hard links do not require symbolic-link privileges.
                with self.subTest(suffix=suffix, second_link=second_link):
                    companion = path / (storage.PROOF_LAYOUT.database + suffix)
                    if second_link:
                        os.link(str(target), str(companion))
                    else:
                        companion.symlink_to(target)
                    try:
                        with self.assertRaises(OSError):
                            storage.open_checked(str(path), layout=storage.PROOF_LAYOUT)
                        self.assertEqual(database.read_bytes(), before)
                        self.assertEqual(target.read_bytes(), b'Fictional companion bytes.')
                    finally:
                        companion.unlink()

    def test_retained_non_delete_journal_mode_is_refused_and_not_changed(self):
        path = self.proof()
        database = path / storage.PROOF_LAYOUT.database
        with closing(sqlite3.connect(str(database))) as db:
            self.assertEqual(db.execute('PRAGMA journal_mode=WAL').fetchone()[0], 'wal')
        before = database.read_bytes()
        with self.assertRaises(storage.StorageError):
            storage.open_checked(str(path), layout=storage.PROOF_LAYOUT)
        self.assertEqual(database.read_bytes(), before)
        with closing(sqlite3.connect(str(database))) as db:
            self.assertEqual(db.execute('PRAGMA journal_mode').fetchone()[0], 'wal')

    def test_full_synchronisation_is_verified_for_each_attached_schema(self):
        self.pair()
        connect = storage._connect
        statements = []

        class NotFull:
            def __init__(self, db):
                self.db = db

            def execute(self, sql, *args):
                statements.append(sql.lower().replace(' ', ''))
                if (statements[-1].startswith('pragma') and statements[-1].endswith('.synchronous')
                        and statements[-1] != 'pragmamain.synchronous'):
                    class Result:
                        def fetchone(self):
                            return (1,)
                    return Result()
                return self.db.execute(sql, *args)

            def __getattr__(self, name):
                return getattr(self.db, name)

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return self.db.__exit__(*args)

        with patch.object(storage, '_connect', side_effect=lambda *args, **kwargs: NotFull(connect(*args, **kwargs))):
            with self.assertRaises(storage.StorageError):
                storage.recover(str(self.host))
        configured = {sql[6:].split('.')[0] for sql in statements if sql.endswith('.synchronous=full')}
        self.assertIn('main', configured)
        self.assertEqual(len(configured), 2)
        self.assertTrue(all('pragma' + name + '.synchronous' in statements for name in configured))

    def test_reader_gate_refuses_higher_and_accepts_equal_or_lower_requirement(self):
        main, partner = self.pair(min_reader=storage.CURRENT_READER + 1)
        before = main.read_bytes(), partner.read_bytes()
        with self.assertRaises(storage.StorageError) as refusal:
            storage.open_checked(str(self.partner))
        self.assertEqual(str(refusal.exception), storage.READER_REFUSAL)
        with self.assertRaises(storage.StorageError) as refusal:
            storage.recover(str(self.host))
        self.assertEqual(str(refusal.exception), storage.READER_REFUSAL)
        self.assertEqual((main.read_bytes(), partner.read_bytes()), before)
        for reader in (storage.CURRENT_READER, storage.CURRENT_READER + 1):
            self.host_marker(main, 'split', storage.CURRENT_READER)
            with closing(sqlite3.connect(str(partner))) as db, db:
                db.execute('UPDATE %s SET min_reader=?' % storage.META_TABLE, (storage.CURRENT_READER,))
            with closing(storage.open_checked(str(self.partner), reader=reader)):
                pass
            self.assertEqual(storage.recover(str(self.host), reader=reader)['state'], 'split')

    def test_r3_unsplit_hot_main_recovers_alone_without_looking_for_partner(self):
        main = self.database(self.host / storage.HOST_DATABASE)
        self.private_bytes(self.host / storage.HOST_LOCK, b'')
        child = self.child(main, None, 'after_first_write')
        self.kill(child)
        journal = Path(str(main) + '-journal')
        self.assertTrue(journal.is_file())
        self.assertGreater(journal.stat().st_size, 512)
        self.assertNotEqual(journal.read_bytes()[:8], bytes(8))
        with patch.object(storage, '_connect', wraps=storage._connect) as connect:
            report = storage.recover(str(self.host))
        self.assertTrue(connect.call_args_list)
        self.assertTrue(all(Path(call.args[0]) == main for call in connect.call_args_list))
        self.assertEqual(report['state'], 'unsplit')
        self.assertEqual(self.values(main), [0])
        self.assertFalse(self.partner.exists())
        self.assertEqual(self.names(), sorted([storage.HOST_DATABASE, storage.HOST_LOCK]))

    def test_r3_prepared_recovers_without_completing_the_preparation(self):
        main, partner = self.pair(state='prepared')
        child = self.child(main, partner, 'before_commit')
        self.kill(child)
        report = storage.recover(str(self.host))
        self.assertEqual(report['state'], 'prepared')
        self.assertEqual(self.values(main), [0])
        self.assertEqual(self.values(partner), [0])
        with closing(sqlite3.connect(str(main))) as db:
            self.assertEqual(storage.read_host_marker(db)['state'], 'prepared')
        with closing(sqlite3.connect(str(partner))) as db:
            self.assertEqual(db.execute('SELECT state FROM ' + storage.META_TABLE).fetchone()[0], 'prepared')

    def test_r3_split_requires_the_existing_matching_partner_and_never_recreates_it(self):
        main, partner = self.pair()
        saved = partner.read_bytes()
        partner.unlink()
        main_before = main.read_bytes()
        names_before = self.names()
        with self.assertRaises(OSError):
            storage.recover(str(self.host))
        self.assertEqual(self.names(), names_before)
        self.assertEqual(main.read_bytes(), main_before)
        self.assertFalse(partner.exists())
        self.private_bytes(partner, saved)
        with closing(sqlite3.connect(str(partner))) as db, db:
            db.execute('PRAGMA application_id=%d' % (self.origin + 1))
            db.execute('UPDATE %s SET origin=?' % storage.META_TABLE, (self.origin + 1,))
        self.private_bytes(self.partner / storage.ORIGIN_FILE,
                           json.dumps({'version': 1, 'origin': self.origin + 1}).encode('utf-8'))
        before = main.read_bytes(), partner.read_bytes()
        with self.assertRaises(OSError):
            storage.recover(str(self.host))
        self.assertEqual((main.read_bytes(), partner.read_bytes()), before)

    def test_two_file_recovery_after_named_process_death_boundaries(self):
        for point, expected in (('after_first_write', 0), ('before_commit', 0), ('after_commit', 1)):
            with self.subTest(point=point):
                self.host = self.root / point
                private_storage.make_private_folder(str(self.host))
                self.partner = self.host / 'duplum'
                main, partner = self.pair()
                child = self.child(main, partner, point)
                self.kill(child)
                report = storage.recover(str(self.host))
                self.assertEqual(report['state'], 'split')
                self.assertEqual(self.values(main), [expected])
                self.assertEqual(self.values(partner), [expected])

    @unittest.skipUnless(os.name == 'posix', 'Randomly timed process stops supplement the portable checkpoints.')
    def test_two_file_recovery_after_randomly_timed_process_stops(self):
        delays = random.Random(617).uniform
        for number in range(8):
            with self.subTest(number=number):
                self.host = self.root / ('random-' + str(number))
                private_storage.make_private_folder(str(self.host))
                self.partner = self.host / 'duplum'
                main, partner = self.pair()
                child = self.child(main, partner, 'random')
                time.sleep(delays(0, .02))
                self.kill(child)
                self.assertEqual(storage.recover(str(self.host))['state'], 'split')
                self.assertEqual(self.values(main), self.values(partner))
                self.assertEqual(len(self.values(main)), 1)

    def test_status_is_read_only_and_refuses_either_held_lock(self):
        main, partner = self.pair()
        before = {name: (self.host / name).read_bytes() for name in self.names() if (self.host / name).is_file()}
        report = storage.status(str(self.host))
        self.assertEqual(report['state'], 'split')
        self.assertTrue(report['origin_match'])
        self.assertEqual((report['reader'], report['host_reader'], report['duplum_reader']),
                         (storage.CURRENT_READER,) * 3)
        for path in (self.host / storage.HOST_LOCK, self.partner / storage.LOCK_FILE):
            fd = private_storage.open_private_rw(str(path))
            try:
                self.assertTrue(private_storage.try_lock(fd))
                with self.assertRaises(OSError):
                    storage.status(str(self.host))
            finally:
                private_storage.close_lock(fd)
        self.assertEqual({name: (self.host / name).read_bytes() for name in self.names()
                          if (self.host / name).is_file()}, before)

    def test_status_refuses_a_hot_journal_without_recovering_it(self):
        main, partner = self.pair()
        child = self.child(main, partner, 'before_commit')
        self.kill(child)
        before = {name: (self.host / name).read_bytes() for name in self.names() if (self.host / name).is_file()}
        with self.assertRaises(OSError):
            storage.status(str(self.host))
        self.assertEqual({name: (self.host / name).read_bytes() for name in self.names()
                          if (self.host / name).is_file()}, before)

    def child(self, main, partner, point):
        signal = self.root / ('checkpoint-' + str(len(self.children)))
        helper = Path(__file__).with_name('storage_crash_child.py')
        child = subprocess.Popen([sys.executable, str(helper), str(main), str(partner) if partner else '-',
                                  str(signal), point], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.children.append(child)
        deadline = time.monotonic() + 20
        while not signal.exists():
            if child.poll() is not None:
                stdout, stderr = child.communicate()
                self.fail('The fixture writer exited before its checkpoint: %r %r' % (stdout, stderr))
            if time.monotonic() >= deadline:
                self.fail('The fixture writer did not reach its checkpoint.')
            time.sleep(.01)
        return child

    def kill(self, child):
        # Popen.kill uses TerminateProcess on Windows, not a cooperative exit.
        child.kill()
        stdout, stderr = child.communicate(timeout=15)
        self.assertNotEqual(child.returncode, 0, (stdout, stderr))


if __name__ == '__main__':
    unittest.main()
