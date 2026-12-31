"""Assert that each checked move guard protects its own boundary."""
from pathlib import Path
import runpy
import unittest
from unittest.mock import patch

from duplum import move_storage as move, private_storage as private, storage


fixture = runpy.run_path(str(Path(__file__).with_name('test_move_storage.py')))
backup_for = fixture['backup_for']
edit = fixture['edit']
private_bytes = fixture['private_bytes']
snapshot = fixture['snapshot']


def mark_wal(path):
    with path.open('r+b') as stream:
        stream.seek(18)
        stream.write(b'\x02\x02')


class MoveOpenerGuardTests(unittest.TestCase):
    _base = fixture['MoveStorageTests']
    setUp = _base.setUp
    fresh = _base.fresh
    scope = _base.scope
    staging = _base.staging
    prepare = _base.prepare
    prepare_and_publish = _base.prepare_and_publish
    set_host_marker = _base.set_host_marker

    def test_publish_flushes_each_required_pin_in_order(self):
        for new_folder in (False, True):
            with self.subTest(new_folder=new_folder):
                self.fresh()
                if not new_folder:
                    self.staging()
                proof = backup_for(self.h)
                with self.scope() as held:
                    move.prepare_move(held, proof)
                    self.assertEqual(held.partner_created, new_folder)
                    events = []
                    publish = private.publish_no_replace
                    check = held.check_partner

                    def rename(source, staged, target, final):
                        publish(source, staged, target, final)
                        events.append(('rename', staged, final))

                    def check_pin():
                        check()
                        events.append(('pin', held._partner_name))

                    with patch.object(private, 'full_flush',
                                      side_effect=lambda fd: events.append(('flush', fd))), \
                            patch.object(private, 'folder_barrier',
                                         side_effect=lambda folder, fd: events.append(('barrier', folder.path, fd))), \
                            patch.object(private, 'publish_no_replace', side_effect=rename), \
                            patch.object(held, 'check_partner', side_effect=check_pin):
                        move.publish_partner(held)
                    d_barrier = ('barrier', str(self.partner), held.partner_database_fd)
                    expected = [('pin', storage.PREPARING_DATABASE), ('flush', held.partner_database_fd), d_barrier]
                    if new_folder:
                        expected.append(('barrier', str(self.host), held.host_database_fd))
                    expected.extend([
                        ('rename', storage.PREPARING_ORIGIN, storage.ORIGIN_FILE),
                        ('rename', storage.PREPARING_DATABASE, storage.DATABASE),
                        d_barrier,
                        ('pin', storage.DATABASE),
                    ])
                    self.assertEqual(events, expected)

    def test_restage_barriers_after_renaming_both_files(self):
        self.prepare()
        with self.scope() as held:
            held._pin_partner(storage.DATABASE)
            events = []
            publish = private.publish_no_replace

            def rename(source, final, target, staged):
                publish(source, final, target, staged)
                events.append(('rename', final, staged))

            def barrier(folder, fd):
                events.append(('barrier', folder.path, fd))
                self.assertTrue(self.staged_db.is_file())
                self.assertTrue(self.staged_origin.is_file())
                self.assertFalse(self.d.exists())
                self.assertFalse(self.origin.exists())

            with patch.object(private, 'publish_no_replace', side_effect=rename), \
                    patch.object(private, 'folder_barrier', side_effect=barrier):
                move._restage_names(held)
            self.assertEqual(events, [
                ('rename', storage.DATABASE, storage.PREPARING_DATABASE),
                ('rename', storage.ORIGIN_FILE, storage.PREPARING_ORIGIN),
                ('barrier', str(self.partner), held.partner_database_fd),
            ])

    def test_created_partner_is_device_checked_before_probe_or_writes(self):
        identity = private.NoLinkFolder.identity

        def different_device(folder):
            result = identity(folder)
            if folder.path == str(self.partner):
                return (result[0] + 1,) + result[1:]
            return result

        with self.scope() as held:
            with patch.object(private.NoLinkFolder, 'identity', different_device), \
                    patch.object(move, '_qualify_flush_folder', wraps=move._qualify_flush_folder) as probe, \
                    self.assertRaises(storage.StorageError) as refused:
                move.prepare_move(held, backup_for(self.h))
            self.assertEqual(refused.exception.kind, 'storage_unsupported')
            probe.assert_not_called()
            self.assertTrue(self.partner.is_dir())
            self.assertEqual(list(self.partner.iterdir()), [])

    def test_created_partner_probe_failure_prevents_writes_and_removes_probe(self):
        proof = backup_for(self.h)
        full_flush = private.full_flush
        probes = []

        def reject_probe(fd):
            for entry in self.partner.glob('.duplum-flush-probe-*'):
                if private.file_identity(fd)[:2] == private.path_identity(str(entry)):
                    probes.append(entry.name)
                    raise OSError('Fictional probe flush refusal')
            return full_flush(fd)

        with self.scope() as held:
            with patch.object(private, 'full_flush', side_effect=reject_probe), \
                    self.assertRaises(storage.StorageError) as refused:
                move.prepare_move(held, proof)
            self.assertEqual(refused.exception.kind, 'storage_unsupported')
            self.assertEqual(len(probes), 1)
            self.assertTrue(self.partner.is_dir())
            self.assertEqual(list(self.partner.iterdir()), [])
        self.assertEqual(backup_for(self.h), proof)

    def test_each_opener_refuses_non_utf8_before_yield(self):
        for partner in (False, True):
            for readonly in (False, True):
                with self.subTest(partner=partner, readonly=readonly):
                    self.fresh()
                    if partner:
                        self.staging()
                    path = self.staged_db if partner else self.h
                    with edit(path) as original:
                        origin, = original.execute('PRAGMA application_id').fetchone()
                    path.unlink()
                    private_bytes(path, b'')
                    with edit(path) as foreign:
                        foreign.execute("PRAGMA encoding='UTF-16le'")
                        foreign.execute('CREATE TABLE fictional_probe(value TEXT)')
                        foreign.execute('PRAGMA application_id=%d' % origin)
                    before = snapshot(self.host)
                    with self.scope() as held:
                        if partner:
                            held._pin_partner(storage.PREPARING_DATABASE)
                            opener = move._partner_connection(held, storage.PREPARING_DATABASE, readonly=readonly)
                        else:
                            opener = move._host_connection(held, readonly=readonly)
                        with self.assertRaises(storage.StorageError) as refused:
                            with opener:
                                self.fail('A non-UTF-8 database was opened for the move.')
                        self.assertEqual(refused.exception.kind, 'storage_unsupported')
                        self.assertFalse(held._open_files)
                    self.assertEqual(snapshot(self.host), before)

    def test_path_and_pin_checks_precede_each_sqlite_open(self):
        self.staging()
        with self.scope() as held:
            held._pin_partner(storage.PREPARING_DATABASE)
            for check_name, opener in (
                ('check_paths', lambda: move._host_connection(held, readonly=True)),
                ('check_partner', lambda: move._partner_connection(held, storage.PREPARING_DATABASE, readonly=False)),
            ):
                with self.subTest(check=check_name):
                    error = storage.StorageError('changed', 'Fictional changed identity')
                    with patch.object(held, check_name, side_effect=error), \
                            patch.object(storage, '_connect', wraps=storage._connect) as opened, \
                            self.assertRaises(storage.StorageError) as refused:
                        with opener():
                            self.fail('A refused identity reached the move.')
                    self.assertIs(refused.exception, error)
                    opened.assert_not_called()
                    self.assertFalse(held._open_files)

    def test_builder_refuses_bad_backup_split_host_and_nonempty_partner(self):
        for obstruction, kind in (
            ('backup', 'backup'), ('host', 'already_moved'), ('partner', 'partner_prepared'),
        ):
            with self.subTest(obstruction=obstruction):
                self.fresh()
                staged = self.staging()
                if obstruction == 'host':
                    self.set_host_marker(staged['origin'], 'split')
                if obstruction == 'partner':
                    with edit(self.staged_db) as db:
                        db.execute('CREATE TABLE fictional_payload(value TEXT)')
                backup = backup_for(self.h)
                if obstruction == 'backup':
                    backup = move.VerifiedBackup(backup.size, '0' * 64)
                before = snapshot(self.host)
                with self.scope() as held:
                    held._pin_partner(storage.PREPARING_DATABASE)
                    with self.assertRaises(storage.StorageError) as refused:
                        with move.open_partner_builder(held, backup):
                            self.fail('The builder accepted a refused layout.')
                    self.assertEqual(refused.exception.kind, kind)
                    self.assertFalse(held._open_files)
                self.assertEqual(snapshot(self.host), before)

    def test_switch_refuses_split_host_and_split_partner(self):
        for obstruction, kind in (('host', 'already_moved'), ('partner', 'partner_prepared')):
            with self.subTest(obstruction=obstruction):
                self.fresh()
                published = self.prepare()
                if obstruction == 'host':
                    self.set_host_marker(published.origin, 'split')
                else:
                    with edit(self.d) as db:
                        db.execute("UPDATE duplum_meta SET state='split'")
                proof = backup_for(self.h)
                before = snapshot(self.host)
                with self.scope() as held:
                    held._pin_partner(storage.DATABASE)
                    with self.assertRaises(storage.StorageError) as refused:
                        with move.open_host_switch(held, proof):
                            self.fail('The switch accepted a refused layout.')
                    self.assertEqual(refused.exception.kind, kind)
                    self.assertFalse(held._open_files)
                self.assertEqual(snapshot(self.host), before)

    def test_each_entry_refuses_leftover_companions_before_sqlite_opens(self):
        for operation in ('builder', 'publish', 'switch', 'finisher'):
            for partner in (False, True):
                with self.subTest(operation=operation, partner=partner):
                    self.fresh()
                    staged = operation in ('builder', 'publish')
                    if staged:
                        self.staging()
                    else:
                        self.prepare()
                    d = self.staged_db if staged else self.d
                    path = d if partner else self.h
                    private_bytes(path.with_name(path.name + '-journal'), b'')
                    proof = backup_for(self.h)
                    before = snapshot(self.host)
                    with self.scope() as held:
                        held._pin_partner(d.name)
                        with patch.object(storage, '_connect', wraps=storage._connect) as opened, \
                                self.assertRaises(storage.StorageError) as refused:
                            if operation == 'publish':
                                move.publish_partner(held)
                            else:
                                if operation == 'builder':
                                    opener = move.open_partner_builder(held, proof)
                                elif operation == 'switch':
                                    opener = move.open_host_switch(held, proof)
                                else:
                                    opener = move.open_partner_finisher(held)
                                with opener:
                                    self.fail('A lingering journal reached SQLite.')
                        expected = 'partner_prepared' if staged and partner else 'recovery'
                        self.assertEqual(refused.exception.kind, expected)
                        opened.assert_not_called()
                        self.assertFalse(held._open_files)
                    self.assertEqual(snapshot(self.host), before)

    def test_reused_partner_is_checked_again_before_opening_host_for_unpublish(self):
        self.prepare()
        proof = backup_for(self.h)
        verify = move._verify_backup
        damaged = []

        def damage_after_recovery(held, backup):
            verify(held, backup)
            mark_wal(self.d)
            damaged.append(snapshot(self.host))
            opened.reset_mock()

        with self.scope() as held, patch.object(storage, '_connect', wraps=storage._connect) as opened, \
                patch.object(move, '_verify_backup', damage_after_recovery):
            with self.assertRaises(storage.StorageError) as refused:
                move.prepare_move(held, proof)
            self.assertEqual(refused.exception.kind, 'layout_unplaced')
            self.assertFalse(held._open_files)
        opened.assert_not_called()
        self.assertEqual(damaged, [snapshot(self.host)])

    def test_builder_checks_staged_header_before_opening_either_database(self):
        self.staging()
        proof = backup_for(self.h)
        mark_wal(self.staged_db)
        damaged = snapshot(self.host)
        with self.scope() as held:
            held._pin_partner(storage.PREPARING_DATABASE)
            with patch.object(storage, '_connect', wraps=storage._connect) as opened:
                with self.assertRaises(storage.StorageError) as refused, move.open_partner_builder(held, proof):
                    self.fail('The builder opened a partner with a WAL header.')
            self.assertEqual(refused.exception.kind, 'journal_mode')
            self.assertFalse(held._open_files)
        opened.assert_not_called()
        self.assertEqual(snapshot(self.host), damaged)
