"""Storage and recovery operate only on private disposable fixture records."""
from contextlib import closing, redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import random
import re
import runpy
import signal
import sqlite3
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from duplum import private_storage, storage
from duplum.__main__ import main as command


JOURNAL_FIXTURE = runpy.run_path(str(Path(__file__).with_name('storage_journal_fixture.py')))
write_hot_journal = JOURNAL_FIXTURE['write_hot_journal']
changed_pages = JOURNAL_FIXTURE['changed_pages']
# A super-journal name in SQLite's own shape ("-mj%06X9%02X"); the old fixture name '-mjA123' is not one.
SUPER_NAME = '-mjA1B2C39D4'
# A two-file commit through ATTACH, with the partner's journal caught once SQLite has written the super-journal
# name and its closing magic into it while its header is live (a hot journal). It writes the caught bytes, or exits
# 3 when the moment was missed.
CAPTURE = '''import sqlite3, sys, threading
main, partner, out = sys.argv[1:4]
got, stop = {}, threading.Event()
def watch():
    while not stop.is_set():
        try:
            with open(partner + '-journal', 'rb') as journal:
                raw = journal.read()
        except OSError:
            continue
        magic = bytes.fromhex('d9d505f920a163d7')
        if raw[:8] == magic and b'-mj' in raw[-300:] and raw[-8:] == magic:   # a live header and the whole trailer
            got['raw'] = raw
            return
thread = threading.Thread(target=watch, daemon=True)
thread.start()
db = sqlite3.connect(main, isolation_level=None)
db.execute('ATTACH ? AS d', (partner,))
db.execute('PRAGMA synchronous=FULL')
db.execute('PRAGMA d.synchronous=FULL')
db.execute('BEGIN')
db.execute('UPDATE main.requests SET value=1, pad=randomblob(8192)')
db.execute('UPDATE d.requests SET value=1, pad=randomblob(8192)')
db.execute('COMMIT')
db.close()
stop.set()
thread.join(5)
if 'raw' not in got:
    sys.exit(3)
with open(out, 'wb') as caught:
    caught.write(got['raw'])
'''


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

    def files(self):
        return {name: (self.host / name).read_bytes() for name in self.names() if (self.host / name).is_file()}

    def rollback_change(self, path, sql):
        old = path.read_bytes()
        with closing(sqlite3.connect(str(path))) as db, db:
            db.execute(sql)
        write_hot_journal(path, old, changed_pages(old, path.read_bytes()))

    def healthy_and_idempotent(self):
        report = storage.recover(str(self.host))
        before = self.files()
        # Recovery already qualified the companion. Check the captured bytes
        # independently of status to distinguish the one permitted partial read.
        journal_name = self.partner.relative_to(self.host) / (storage.DATABASE + '-journal')
        journal = before.get(str(journal_name))
        if journal is not None and journal[:1] in (b'', b'\0'):
            with patch.object(storage, '_connect', side_effect=AssertionError('Journal present')):
                self.assertEqual(storage.status(str(self.host)), dict(report, duplum_reader=None))
        else:
            self.assertEqual(storage.status(str(self.host)), report)
        with closing(storage.open_checked(str(self.partner))):
            pass
        self.assertEqual(storage.recover(str(self.host)), report)
        self.assertEqual(self.files(), before)
        return report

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

    def test_recovery_rolls_back_an_uncommitted_bogus_partner_state(self):
        main, partner = self.pair()
        self.rollback_change(partner, "UPDATE duplum_meta SET state='bogus'")
        self.assertEqual(self.healthy_and_idempotent()['state'], 'split')
        with closing(sqlite3.connect(str(partner))) as db:
            self.assertEqual(db.execute('SELECT state FROM duplum_meta').fetchone()[0], 'split')

    def test_recovery_rolls_back_an_uncommitted_higher_partner_reader(self):
        main, partner = self.pair()
        self.rollback_change(partner, 'UPDATE duplum_meta SET min_reader=%d' % (storage.CURRENT_READER + 1))
        self.assertEqual(self.healthy_and_idempotent()['duplum_reader'], storage.CURRENT_READER)

    def test_recovery_judges_host_reader_and_format_only_after_rollback(self):
        for variant in ('reader', 'format'):
            with self.subTest(variant=variant):
                self.host = self.root / ('host-' + variant)
                private_storage.make_private_folder(str(self.host))
                self.partner = self.host / 'duplum'
                main, partner = self.pair()
                old = main.read_bytes()
                header = storage.encode_host_marker(self.origin, storage.CURRENT_READER + 1, 'split')
                if variant == 'format':
                    header = storage.encode_host_marker(self.origin, storage.CURRENT_READER, 'split')
                    header['user_version'] = ((header['user_version'] & ~(127 << 9)) |
                                              ((storage.FORMAT_VERSION + 1) << 9))
                with closing(sqlite3.connect(str(main))) as db:
                    db.execute('PRAGMA user_version=%d' % header['user_version'])
                write_hot_journal(main, old, changed_pages(old, main.read_bytes()))
                report = self.healthy_and_idempotent()
                self.assertEqual(report['host_reader'], storage.CURRENT_READER)
                with closing(sqlite3.connect(str(main))) as db:
                    self.assertEqual(storage.read_host_marker(db)['version'], storage.FORMAT_VERSION)

    def test_cold_zero_and_zeroed_journals_do_not_strand_verified_storage(self):
        for number, raw in enumerate((b'', bytes(1024), b'\0x', b'\0' + b'x' * 511)):
            with self.subTest(number=number):
                self.host = self.root / ('cold-' + str(number))
                private_storage.make_private_folder(str(self.host))
                self.partner = self.host / 'duplum'
                main, partner = self.pair()
                for path in (main, partner):
                    self.private_bytes(Path(str(path) + '-journal'), raw)
                self.assertEqual(self.healthy_and_idempotent()['state'], 'split')
                self.assertEqual(Path(str(partner) + '-journal').read_bytes(), raw)

    def test_an_unreferenced_private_superjournal_does_not_strand_verified_storage(self):
        self.pair()
        self.private_bytes(self.host / (storage.HOST_DATABASE + SUPER_NAME), b'No hot child journal names this fixture.')
        self.assertEqual(self.healthy_and_idempotent()['state'], 'split')

    def test_committed_missing_inside_superjournal_keeps_the_committed_pair_healthy(self):
        for number, suffix in enumerate((SUPER_NAME, SUPER_NAME.lower())):     # SQLite's shape, in either case
            with self.subTest(name=suffix):
                self.host = self.root / ('host-%d' % number)
                private_storage.make_private_folder(str(self.host))
                self.partner = self.host / 'duplum'
                main, partner = self.pair()
                original = partner.read_bytes()
                for path in (main, partner):
                    with closing(sqlite3.connect(str(path))) as db, db:
                        db.execute('UPDATE requests SET value=1')
                master = self.host / (storage.HOST_DATABASE + suffix)
                write_hot_journal(partner, original, changed_pages(original, partner.read_bytes()),
                                  super_journal=master)
                self.assertFalse(Path(str(main) + '-journal').exists())
                self.assertFalse(master.exists())
                before = self.files()
                with self.assertRaises(storage.StorageError):
                    storage.status(str(self.host))
                with self.assertRaises(storage.StorageError):
                    with closing(storage.open_checked(str(self.partner))):
                        pass
                self.assertEqual(self.files(), before)
                self.assertEqual(self.healthy_and_idempotent()['state'], 'split')
                self.assertEqual(self.values(main), [1])
                self.assertEqual(self.values(partner), [1])

    def test_a_journal_naming_a_superjournal_sqlite_would_not_write_is_refused_raw(self):
        """SQLite 3.51 discards such a journal and 3.55 plays it back; recovery asks neither."""
        # The old fixture name; seven hex digits before the 9; a 9 out of place; a letter after the shape.
        for number, suffix in enumerate(('-mjA123', '-mjA1B2C3D9D4', '-mjA1B2CD39D', '-mjA1B2C39D4E')):
            self.host = self.root / ('host-%d' % number)
            private_storage.make_private_folder(str(self.host))
            self.partner = self.host / 'duplum'
            main, partner = self.pair()
            original = partner.read_bytes()
            for path in (main, partner):
                with closing(sqlite3.connect(str(path))) as db, db:
                    db.execute('UPDATE requests SET value=1')
            write_hot_journal(partner, original, changed_pages(original, partner.read_bytes()),
                              super_journal=self.host / (storage.HOST_DATABASE + suffix))
            before = self.files()
            for name, call in (('recover', lambda: storage.recover(str(self.host))),
                               ('status', lambda: storage.status(str(self.host))),
                               ('open', lambda: storage.open_checked(str(self.partner)).close())):
                with self.subTest(name=suffix, call=name, sqlite=sqlite3.sqlite_version):
                    with patch.object(storage, '_connect', wraps=storage._connect) as connect:
                        with self.assertRaises(storage.StorageError) as refusal:
                            call()
                    connect.assert_not_called()
                    self.assertEqual(refusal.exception.kind, 'recovery')
                    if name == 'recover':
                        self.assertEqual(str(refusal.exception), storage.SUPERJOURNAL_REFUSAL)
                    self.assertEqual(self.files(), before)

    def test_a_journal_sqlite_itself_wrote_keeps_the_committed_pair(self):
        """A real two-file commit, its partner journal caught once SQLite wrote the super-journal name in it and
        put back after the commit: recovery keeps what was committed, on every SQLite. The catch is a race: one
        owned child at a time, 30 s each, at most three tries; a miss is reported as not captured, never a pass."""
        main, partner = self.pair()
        caught = self.root / 'caught-journal'
        for attempt in range(3):
            child = subprocess.Popen([sys.executable, '-I', '-c', CAPTURE, str(main), str(partner), str(caught)],
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            self.children.append(child)
            try:
                out, err = child.communicate(timeout=30)
            except subprocess.TimeoutExpired:
                child.kill()
                child.communicate(timeout=15)
                self.fail('the capture did not finish in 30 s')
            self.assertIn(child.returncode, (0, 3), err)
            if child.returncode == 0:
                break
        else:
            self.skipTest('not captured: the commit finished before its journal could be caught, three times')
        self.assertEqual(self.values(main), [1])
        self.assertEqual(self.values(partner), [1])
        self.assertEqual([name for name in os.listdir(str(self.host)) if '-mj' in name], [])   # committed
        journal = Path(str(partner) + '-journal')
        self.private_bytes(journal, caught.read_bytes())
        caught.unlink()
        self.assertEqual(journal.read_bytes()[:8], JOURNAL_FIXTURE['MAGIC'])     # hot: recovery must decide it
        fd = os.open(str(partner) + '-journal', os.O_RDONLY | getattr(os, 'O_BINARY', 0))
        try:
            named = storage._journal_master(fd)
        finally:
            os.close(fd)
        self.assertRegex(os.path.basename(named),
                         r'\A' + re.escape(storage.HOST_DATABASE) + storage.SUPERJOURNAL_NAME + r'\Z')
        self.assertEqual(self.healthy_and_idempotent()['state'], 'split')
        self.assertFalse(journal.exists() and journal.read_bytes()[:1] not in (b'', b'\0'))   # discarded, not kept hot
        self.assertEqual(self.values(main), [1])
        self.assertEqual(self.values(partner), [1])

    def test_production_opener_refuses_nonzero_journals_of_every_length_before_sqlite(self):
        main, partner = self.pair()
        size = int.from_bytes(partner.read_bytes()[16:18], 'big')
        size = 65536 if size == 1 else size
        header = JOURNAL_FIXTURE['MAGIC'] + struct.pack('>IIIII', 0, 0x1234567, 1, 512, size)
        open_ended = JOURNAL_FIXTURE['MAGIC'] + struct.pack('>IIIII', 0xffffffff, 0x1234567, 1, 512, size)
        for raw in (b'\x01', b'\x01' + bytes(126), header + bytes(512 - len(header)),
                    open_ended + bytes(512 - len(open_ended))):
            with self.subTest(length=len(raw)):
                journal = Path(str(partner) + '-journal')
                self.private_bytes(journal, raw)
                before = self.files()
                with patch.object(storage, '_connect', wraps=storage._connect) as connect:
                    with self.assertRaises(storage.StorageError) as refusal:
                        with closing(storage.open_checked(str(self.partner))):
                            pass
                connect.assert_not_called()
                self.assertEqual(refusal.exception.kind, 'recovery')
                self.assertEqual(self.files(), before)
                journal.unlink()

    def test_superjournal_checksum_rejects_an_altered_sum_with_valid_name_and_length(self):
        main, partner = self.pair()
        master = self.host / (storage.HOST_DATABASE + SUPER_NAME)
        self.private_bytes(master, os.fsencode(str(partner) + '-journal') + b'\0')
        journal = write_hot_journal(partner, partner.read_bytes(), super_journal=master)
        raw = bytearray(journal.read_bytes())
        raw[-12:-8] = (int.from_bytes(raw[-12:-8], 'big') ^ 1).to_bytes(4, 'big')
        self.private_bytes(journal, raw)
        self.assertEqual(int.from_bytes(raw[-16:-12], 'big'), len(os.fsencode(master)))
        before = self.files()
        fd = os.open(str(journal), os.O_RDONLY | getattr(os, 'O_BINARY', 0))
        try:
            with self.assertRaises(storage.StorageError) as refusal:
                storage._journal_master(fd)
        finally:
            os.close(fd)
        self.assertEqual(refusal.exception.kind, 'recovery')
        self.assertEqual(str(refusal.exception), storage.SUPERJOURNAL_REFUSAL)
        self.assertEqual(self.files(), before)

    def test_a_moved_hot_journal_cannot_report_a_half_applied_pair_as_healthy(self):
        main, partner = self.pair()
        master = self.host / (storage.HOST_DATABASE + SUPER_NAME)
        self.private_bytes(master, os.fsencode(str(main) + '-journal') + b'\0' + os.fsencode(str(partner) + '-journal') + b'\0')
        write_hot_journal(main, main.read_bytes(), super_journal=master)
        write_hot_journal(partner, partner.read_bytes(), super_journal=master)
        moved = self.root / 'moved'
        self.host.rename(moved)
        self.host, self.partner = moved, moved / 'duplum'
        before = self.files()
        with patch.object(storage, '_connect', wraps=storage._connect) as connect:
            with self.assertRaises(storage.StorageError) as refusal:
                storage.recover(str(self.host))
        connect.assert_not_called()
        self.assertEqual(str(refusal.exception), storage.SUPERJOURNAL_REFUSAL)
        self.assertEqual(self.files(), before)

    def test_unicode_superjournal_names_accept_signed_and_unsigned_sqlite_checksums(self):
        for representation in ('signed', 'unsigned'):
            with self.subTest(representation=representation):
                self.host = self.root / ('state-\u00e9-' + representation)
                private_storage.make_private_folder(str(self.host))
                self.partner = self.host / 'duplum'
                main, partner = self.pair()
                master = self.host / (storage.HOST_DATABASE + SUPER_NAME)
                self.private_bytes(master, os.fsencode(str(main) + '-journal') + b'\0' +
                                   os.fsencode(str(partner) + '-journal') + b'\0')
                for path in (main, partner):
                    journal = write_hot_journal(path, path.read_bytes(), super_journal=master)
                    if representation == 'signed':
                        raw = bytearray(journal.read_bytes())
                        checksum = sum(byte if byte < 128 else byte - 256 for byte in os.fsencode(master))
                        raw[-12:-8] = (checksum & 0xffffffff).to_bytes(4, 'big')
                        self.private_bytes(journal, raw)
                    fd = os.open(str(journal), os.O_RDONLY | getattr(os, 'O_BINARY', 0))
                    try:
                        self.assertEqual(storage._journal_master(fd), str(master))
                    finally:
                        os.close(fd)
                self.assertEqual(self.healthy_and_idempotent()['state'], 'split')

    @unittest.skipUnless(os.name == 'posix', 'The ordinary umask refusal is a POSIX permission rule.')
    def test_an_ordinary_mask_two_file_writer_leaves_a_named_private_storage_refusal(self):
        main, partner = self.pair()
        child = self.child(main, partner, 'ordinary_mask')
        deadline = time.monotonic() + 15
        while True:
            pid, status = os.waitpid(child.pid, os.WNOHANG | os.WUNTRACED)
            if pid and os.WIFSTOPPED(status):
                masters = list(self.host.glob(storage.HOST_DATABASE + '-mj*'))
                if masters:
                    self.assertTrue(all(path.stat().st_mode & 0o777 == 0o644 for path in masters))
                    break
                os.kill(child.pid, signal.SIGCONT)
            if child.poll() is not None:
                self.fail('The ordinary-mask writer ended before its commit-window stop.')
            if time.monotonic() >= deadline:
                self.fail('The ordinary-mask writer did not stop with its actual superjournal.')
            time.sleep(.001)
        self.kill(child)
        before = self.files()
        with self.assertRaises(storage.StorageError) as refusal:
            storage.recover(str(self.host))
        self.assertEqual(refusal.exception.kind, 'companions')
        self.assertEqual(str(refusal.exception), 'Duplum SQLite companion files are unavailable.')
        self.assertEqual(self.files(), before)

    def test_short_header_with_recognized_marker_is_not_an_unmarked_store(self):
        raw = bytearray(80)
        raw[60:64] = storage.encode_host_marker(self.origin, 1, 'split')['user_version'].to_bytes(4, 'big')
        path = self.root / 'short-record'
        self.private_bytes(path, raw)
        fd = os.open(str(path), os.O_RDONLY | getattr(os, 'O_BINARY', 0))
        try:
            os.lseek(fd, 7, os.SEEK_SET)
            with self.assertRaises(storage.StorageError) as refusal:
                storage.read_host_header(fd)
            self.assertEqual(refusal.exception.kind, 'marker')
            self.assertEqual(os.lseek(fd, 0, os.SEEK_CUR), 7)
        finally:
            os.close(fd)

    @unittest.skipUnless(os.name == 'posix', 'This check pins POSIX file modes; Windows checks private ACLs.')
    def test_companion_requires_mode_600_even_without_group_or_other_access(self):
        self.pair()
        journal = self.host / (storage.HOST_DATABASE + '-journal')
        self.private_bytes(journal, b'')
        journal.chmod(0o400)
        try:
            with self.assertRaises(storage.StorageError) as refusal:
                storage.status(str(self.host))
            self.assertEqual(refusal.exception.kind, 'companions')
        finally:
            journal.chmod(0o600)

    def test_recovered_host_and_partner_markers_must_agree(self):
        main, partner = self.pair()
        with closing(sqlite3.connect(str(partner))) as db, db:
            db.execute("UPDATE duplum_meta SET state='prepared'")
        with self.assertRaises(storage.StorageError) as refusal:
            storage.recover(str(self.host))
        self.assertEqual(refusal.exception.kind, 'marker')

    def test_an_unsplit_recovery_cannot_silently_restore_a_split_marker(self):
        main, partner = self.pair()
        old = main.read_bytes()
        with closing(sqlite3.connect(str(main))) as db:
            db.execute('PRAGMA application_id=0')
            db.execute('PRAGMA user_version=0')
        write_hot_journal(main, old, changed_pages(old, main.read_bytes()))
        with self.assertRaises(storage.StorageError) as refusal:
            storage.recover(str(self.host))
        self.assertEqual(refusal.exception.kind, 'marker')

    def test_changed_path_identity_is_refused_before_sqlite_access(self):
        self.pair()
        with patch.object(storage.private_storage, 'path_identity', return_value=(-1, -1)), \
                patch.object(storage, '_connect', wraps=storage._connect) as connect:
            with self.assertRaises(storage.StorageError) as refusal:
                storage.recover(str(self.host))
        connect.assert_not_called()
        self.assertEqual(refusal.exception.kind, 'changed')

    def test_status_partner_meta_origin_is_checked_before_marker_comparison(self):
        main, partner = self.pair()
        with closing(sqlite3.connect(str(partner))) as db, db:
            db.execute('UPDATE duplum_meta SET origin=?', (self.origin + 1,))
        with self.assertRaises(storage.StorageError) as refusal:
            storage.status(str(self.host))
        self.assertEqual(refusal.exception.kind, 'origin')

    def test_status_on_an_unmarked_host_still_respects_an_existing_partner_lock(self):
        main, partner = self.pair()
        with closing(sqlite3.connect(str(main))) as db:
            db.execute('PRAGMA application_id=0')
            db.execute('PRAGMA user_version=0')
        fd = private_storage.open_private_rw(str(self.partner / storage.LOCK_FILE))
        try:
            self.assertTrue(private_storage.try_lock(fd))
            with self.assertRaises(BlockingIOError):
                storage.status(str(self.host))
        finally:
            private_storage.close_lock(fd)

    def test_opener_checks_header_journal_mode_before_sqlite_access(self):
        main, partner = self.pair()
        with closing(sqlite3.connect(str(partner))) as db:
            self.assertEqual(db.execute('PRAGMA journal_mode=WAL').fetchone()[0], 'wal')
        with patch.object(storage, '_connect', wraps=storage._connect) as connect:
            with self.assertRaises(storage.StorageError) as refusal:
                storage.open_checked(str(self.partner))
        connect.assert_not_called()
        self.assertEqual(refusal.exception.kind, 'journal_mode')

    def test_status_host_and_partner_markers_must_agree(self):
        main, partner = self.pair()
        with closing(sqlite3.connect(str(partner))) as db, db:
            db.execute("UPDATE duplum_meta SET min_reader=2")
        with self.assertRaises(storage.StorageError) as refusal:
            storage.status(str(self.host), reader=2)
        self.assertEqual(refusal.exception.kind, 'marker')

    def test_recovered_partner_application_id_must_match_the_origin(self):
        main, partner = self.pair()
        with closing(sqlite3.connect(str(partner))) as db:
            db.execute('PRAGMA application_id=%d' % (self.origin + 1))
        old = partner.read_bytes()
        with closing(sqlite3.connect(str(partner))) as db:
            db.execute('PRAGMA application_id=%d' % self.origin)
        write_hot_journal(partner, old, changed_pages(old, partner.read_bytes()))
        with self.assertRaises(storage.StorageError) as refusal:
            storage.recover(str(self.host))
        self.assertEqual(refusal.exception.kind, 'origin')

    def test_opener_refuses_a_different_format_version_even_with_a_supported_reader(self):
        main, partner = self.pair()
        with closing(sqlite3.connect(str(partner))) as db, db:
            db.execute('UPDATE duplum_meta SET version=?', (storage.FORMAT_VERSION + 1,))
        with self.assertRaises(storage.StorageError) as refusal:
            with closing(storage.open_checked(str(self.partner))):
                pass
        self.assertEqual(refusal.exception.kind, 'reader')
        self.assertEqual(str(refusal.exception), storage.READER_REFUSAL)

    def test_opener_meta_origin_must_match_the_private_marker(self):
        main, partner = self.pair()
        with closing(sqlite3.connect(str(partner))) as db, db:
            db.execute('UPDATE duplum_meta SET origin=?', (self.origin + 1,))
        with self.assertRaises(storage.StorageError) as refusal:
            with closing(storage.open_checked(str(self.partner))):
                pass
        self.assertEqual(refusal.exception.kind, 'origin')

    def test_origin_file_size_limit_includes_otherwise_valid_json_whitespace(self):
        path = self.proof()
        marker = path / storage.ORIGIN_FILE
        raw = marker.read_bytes()
        self.private_bytes(marker, raw + b' ' * (513 - len(raw)))
        with self.assertRaises(storage.StorageError) as refusal:
            with closing(storage.open_checked(str(path), layout=storage.PROOF_LAYOUT)):
                pass
        self.assertEqual(refusal.exception.kind, 'origin')

    def test_status_rechecks_both_path_pins_after_reading_partner_metadata(self):
        main, _ = self.pair()
        original = storage._read_meta
        identity = private_storage.path_identity
        changed = False

        def change_after_read(db, reader, schema='main'):
            nonlocal changed
            marker = original(db, reader, schema)
            changed = True
            return marker

        def path_identity(path):
            result = identity(path)
            return (result[0], result[1] + 1) if changed and Path(path) == main else result

        with patch.object(storage, '_read_meta', side_effect=change_after_read), \
                patch.object(private_storage, 'path_identity', side_effect=path_identity):
            with self.assertRaises(storage.StorageError) as refusal:
                storage.status(str(self.host))
        self.assertEqual(refusal.exception.kind, 'changed')

    def test_move_status_reads_only_immutable_partner_in_rows_3_4_6_and_7(self):
        main, partner = self.pair()
        backup = '20261230T081500Z-pre-move-3f9a0c12'
        self.private_bytes(self.host / 'duplum-move.json', json.dumps(dict(
            version=1, origin=self.origin, backup=backup, owner_changes_frontier=0)).encode('utf-8'))
        for layout, h_split, d_state, row in ((7, True, 'split', None), (6, True, 'prepared', 'E32'),
                                              (4, False, 'prepared', 'E16'), (3, False, 'prepared', 'E16')):
            with self.subTest(layout=layout):
                with closing(sqlite3.connect(str(main))) as db, db:
                    marker = (storage.encode_host_marker(self.origin, storage.CURRENT_READER, 'split')
                              if h_split else dict(application_id=0, user_version=0))
                    for key, value in marker.items():
                        db.execute('PRAGMA ' + key + '=' + str(value))
                with closing(sqlite3.connect(str(partner))) as db, db:
                    db.execute('UPDATE duplum_meta SET state=?', (d_state,))
                    if layout == 3:
                        db.execute('DELETE FROM requests')
                before = self.files()
                out, err = StringIO(), StringIO()
                with patch.object(storage, '_connect', wraps=storage._connect) as connect, \
                        redirect_stdout(out), redirect_stderr(err):
                    self.assertEqual(command(['storage', 'status', '--state-dir', str(self.host)]), 0)
                connect.assert_called_once_with(str(partner), readonly=True, immutable=True)
                if row == 'E16':
                    self.assertEqual(out.getvalue().splitlines(),
                                     ["Duplum's records are still kept with Motet's. They move at a later start."])
                elif row == 'E32':
                    self.assertEqual(out.getvalue().splitlines(), [
                        "The move of Duplum's records did not finish cleanly. They are checked when Motet next starts, "
                        'and agent messaging is off until then.',
                        'The backup made before the move is kept in:', backup])
                else:
                    self.assertEqual(json.loads(out.getvalue())['state'], 'split')
                self.assertEqual(err.getvalue(), '')
                self.assertEqual(self.files(), before)

    def test_move_status_qualifies_raw_partner_header_before_opening_sqlite(self):
        _, partner = self.pair()
        good = partner.read_bytes()
        wal = good[:18] + b'\x02\x02' + good[20:]
        for contents, expected in ((b'', 'layout_unplaced'), (wal, 'journal_mode')):
            with self.subTest(expected=expected):
                partner.write_bytes(contents)
                before = self.files()
                with patch.object(storage, '_connect', side_effect=AssertionError('Unqualified SQLite read')):
                    with self.assertRaises(storage.StorageError) as refusal:
                        storage.status(str(self.host))
                self.assertEqual(refusal.exception.kind, expected)
                self.assertEqual(self.files(), before)

    def test_move_status_preserves_hot_partner_journal_and_never_opens_sqlite(self):
        main, partner = self.pair()
        self.rollback_change(partner, 'UPDATE requests SET value=1')
        for h_split in (True, False):
            with self.subTest(h_split=h_split):
                if not h_split:
                    with closing(sqlite3.connect(str(main))) as db, db:
                        db.execute('PRAGMA application_id=0')
                        db.execute('PRAGMA user_version=0')
                before = self.files()
                with patch.object(storage, '_connect', side_effect=AssertionError('A journal forbids a status read.')):
                    if h_split:
                        with self.assertRaises(storage.StorageError) as refusal:
                            storage.status(str(self.host))
                        self.assertEqual(refusal.exception.kind, 'recovery')
                    else:
                        self.assertEqual(storage.status(str(self.host))['state'], 'unsplit')
                self.assertEqual(self.files(), before)

    def test_status_refuses_a_hot_host_journal_even_when_the_partner_is_clean(self):
        main, partner = self.pair()
        self.rollback_change(main, 'UPDATE requests SET value=1')
        before = self.files()
        with self.assertRaises(storage.StorageError) as refusal:
            storage.status(str(self.host))
        self.assertEqual(refusal.exception.kind, 'recovery')
        self.assertEqual(self.files(), before)

    def test_status_reports_unsplit_from_a_sound_header_with_a_damaged_schema(self):
        main = self.database(self.host / storage.HOST_DATABASE)
        self.private_bytes(self.host / storage.HOST_LOCK, b'')
        with closing(sqlite3.connect(str(main))) as db:
            declaration, = db.execute("SELECT sql FROM sqlite_master WHERE name='requests'").fetchone()
        sql = declaration.encode('utf-8')
        self.assertTrue(sql.startswith(b'CREATE '))
        raw = main.read_bytes()
        self.assertEqual(raw.count(sql), 1)
        main.write_bytes(raw.replace(sql, b'BROKEN ' + sql[7:]))
        with closing(sqlite3.connect(str(main))) as db:
            with self.assertRaises(sqlite3.DatabaseError):
                db.execute('SELECT * FROM requests')
        before = self.files()
        with patch.object(storage, '_connect', side_effect=AssertionError('Status opened H.')):
            self.assertEqual(storage.status(str(self.host))['state'], 'unsplit')
        self.assertEqual(self.files(), before)

    def test_production_opener_refuses_a_hot_partner_journal(self):
        main, partner = self.pair()
        self.rollback_change(partner, 'UPDATE requests SET value=1')
        before = self.files()
        with self.assertRaises(storage.StorageError) as refusal:
            with closing(storage.open_checked(str(self.partner))):
                pass
        self.assertEqual(refusal.exception.kind, 'recovery')
        self.assertEqual(self.files(), before)

    def test_recovery_verifies_journal_mode_on_its_actual_opened_connection(self):
        main = self.database(self.host / storage.HOST_DATABASE)
        self.private_bytes(self.host / storage.HOST_LOCK, b'')
        original = storage._connect
        def changed(*args, **kwargs):
            db = original(*args, **kwargs)
            if not kwargs.get('readonly'):
                db.execute('PRAGMA journal_mode=WAL')
            return db
        with patch.object(storage, '_connect', side_effect=changed):
            with self.assertRaises(storage.StorageError) as refusal:
                storage.recover(str(self.host))
        self.assertEqual(refusal.exception.kind, 'journal_mode')

    def test_recovery_checks_the_host_header_mode_before_opening_sqlite(self):
        main = self.database(self.host / storage.HOST_DATABASE)
        self.private_bytes(self.host / storage.HOST_LOCK, b'')
        with closing(sqlite3.connect(str(main))) as db:
            self.assertEqual(db.execute('PRAGMA journal_mode=WAL').fetchone()[0], 'wal')
        with patch.object(storage, '_connect', wraps=storage._connect) as connect:
            with self.assertRaises(storage.StorageError) as refusal:
                storage.recover(str(self.host))
        connect.assert_not_called()
        self.assertEqual(refusal.exception.kind, 'journal_mode')

    def test_recovered_host_origin_cannot_switch_to_a_different_matching_pair(self):
        main, partner = self.pair()
        for path, sqls in ((main, ('PRAGMA application_id=%d' % (self.origin + 1),)),
                           (partner, ('UPDATE duplum_meta SET origin=%d' % (self.origin + 1),))):
            old = path.read_bytes()
            with closing(sqlite3.connect(str(path))) as db, db:
                for sql in sqls:
                    db.execute(sql)
            other = path.read_bytes()
            self.private_bytes(path, old)
            write_hot_journal(path, other, changed_pages(other, old))
        with self.assertRaises(storage.StorageError) as refusal:
            storage.recover(str(self.host))
        self.assertEqual(refusal.exception.kind, 'origin')

    def test_production_opener_rejects_extra_tables_as_records_outside_duplum(self):
        main, partner = self.pair()
        with closing(sqlite3.connect(str(partner))) as db:
            db.execute('CREATE TABLE extra_fixture(value INTEGER)')
        with self.assertRaises(storage.StorageError) as refusal:
            with closing(storage.open_checked(str(self.partner))):
                pass
        self.assertEqual(refusal.exception.kind, 'records')

    def test_production_opener_checks_missing_tables_and_its_opened_application_id(self):
        for defect in ('missing_table', 'changed_application_id'):
            with self.subTest(defect=defect):
                self.host = self.root / defect
                private_storage.make_private_folder(str(self.host))
                self.partner = self.host / 'duplum'
                main, partner = self.pair()
                if defect == 'missing_table':
                    with closing(sqlite3.connect(str(partner))) as db:
                        db.execute('DROP TABLE peer_requests')
                connect = storage._connect
                def changed(*args, **kwargs):
                    db = connect(*args, **kwargs)
                    if defect == 'changed_application_id':
                        db.execute('PRAGMA application_id=%d' % (self.origin + 1))
                    return db
                with patch.object(storage, '_connect', side_effect=changed):
                    with self.assertRaises(storage.StorageError) as refusal:
                        with closing(storage.open_checked(str(self.partner))):
                            pass
                self.assertEqual(refusal.exception.kind, 'schema')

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
                report = self.healthy_and_idempotent()
                self.assertEqual(report['state'], 'split')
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
