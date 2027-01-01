"""Restart, copied completion, clutter and opener guards on fictional records."""
from contextlib import closing, contextmanager
import os
from pathlib import Path
import runpy
import sqlite3
import unittest
from unittest.mock import patch

from duplum import backup, private_storage as private, restore_engine as engine
from duplum import restore_journal as journal, restore_state as state, storage
from duplum.restore_locks import hold_restore_locks

fixture=runpy.run_path(str(Path(__file__).with_name('test_backup_cohort.py')))


class RestoreReviewTests(unittest.TestCase):
    mkdir=fixture['CohortTests'].mkdir
    write=fixture['CohortTests'].write
    database=fixture['CohortTests'].database

    def setUp(self):
        fixture['CohortTests'].setUp(self)
        self.write(self.root/engine.OBJECTS/('a'*32),b'fictional archived object')
        self.image=Path(backup.make_backup(self.root))
        self.write(self.root/engine.OBJECTS/('a'*32),b'fictional newer object')
        self.write(self.root/engine.OBJECTS/('b'*32),b'fictional current-only object')
        for name in (backup.HOST,backup.LEDGER):
            with closing(sqlite3.connect(self.root/name)) as db,db:
                db.execute("UPDATE fictional SET value='fictional newer message'")
        self.mechanic=engine.Engine(self.root,fixture=True)
        self.original=self.records()

    def records(self):
        return {path.relative_to(self.root).as_posix():path.read_bytes()
                for path in self.root.rglob('*') if path.is_file()
                and (engine._allowed(path.relative_to(self.root).as_posix())
                     or path.relative_to(self.root).as_posix().startswith(engine.OBJECTS+'/'))}

    @contextmanager
    def new_device(self):
        folder_identity=private.NoLinkFolder.identity
        file_identity=private.file_identity
        path_identity=private.path_identity
        def shifted(identity):return (identity[0]+123,)+tuple(identity[1:])
        with patch.object(private.NoLinkFolder,'identity',lambda folder:shifted(folder_identity(folder))), \
             patch.object(private,'file_identity',lambda fd:shifted(file_identity(fd))), \
             patch.object(private,'path_identity',lambda path:shifted(path_identity(path))):
            yield

    def completed(self, operation):
        try:return operation()
        except OSError as error:self.fail('Checked operation refused: '+str(getattr(error,'code',type(error).__name__)))

    def copy_private_state(self, destination):
        self.mkdir(destination)
        for source in sorted(self.root.rglob('*'), key=lambda path: len(path.parts)):
            target = destination / source.relative_to(self.root)
            if source.is_dir():
                self.mkdir(target)
            else:
                self.assertTrue(source.is_file())
                self.write(target, source.read_bytes())

    def half_aside(self):
        append=journal.append_receipt
        stopped=[]
        def interrupted(held,session,operation,relative,metadata):
            if operation=='aside.done':
                stopped.append(relative)
                raise state.RestoreError('io')
            return append(held,session,operation,relative,metadata)
        with patch.object(journal,'append_receipt',interrupted),self.assertRaises(state.RestoreError):
            self.mechanic.restore(self.image)
        self.assertEqual(len(stopped),1)
        return stopped[0]

    def test_placed_restart_changes_device_but_resumes_and_undoes(self):
        self.mechanic.restore(self.image)
        with self.new_device():
            self.assertEqual(self.completed(lambda:state.read_pending(self.root)).stage,'placed')
            with hold_restore_locks(self.root) as held:
                session=self.completed(lambda:journal.load(held))
                with private.open_folder(str(self.root/session.progress),private=True) as folder:
                    self.assertEqual(session.progress_identity,folder.identity()[:2])
            self.assertEqual(self.completed(lambda:self.mechanic.restore(self.image))['stage'],'placed')
            self.assertEqual(self.completed(self.mechanic.undo)['stage'],'undone')
        self.assertEqual(self.records(),self.original)

    def test_half_aside_restart_can_finish_then_undo(self):
        self.half_aside()
        with self.new_device():
            self.assertEqual(self.completed(lambda:self.mechanic.restore(self.image))['stage'],'placed')
            self.assertEqual(self.completed(self.mechanic.undo)['stage'],'undone')
        self.assertEqual(self.records(),self.original)

    def test_half_aside_restart_can_undo_directly(self):
        self.half_aside()
        with self.new_device():self.assertEqual(self.completed(self.mechanic.undo)['stage'],'undone')
        self.assertEqual(self.records(),self.original)

    def test_retired_restart_stays_open(self):
        self.mechanic.restore(self.image);self.mechanic.undo()
        with self.new_device():
            self.assertIsNone(self.completed(lambda:state.read_pending(self.root)))
            self.assertIsNone(storage.restore_gate(self.root))

    def test_finished_copy_with_new_inodes_stays_open(self):
        self.mechanic.restore(self.image);self.mechanic.undo()
        copied=self.root.parent/'fictional-copied-state'
        self.copy_private_state(copied)
        self.assertNotEqual(private.path_identity(str(copied))[1],private.path_identity(str(self.root))[1])
        self.assertIsNone(self.completed(lambda:state.read_pending(copied)))
        self.assertIsNone(storage.restore_gate(copied))
        with self.assertRaises(state.RestoreError) as caught:engine.Engine(copied,fixture=True).undo()
        self.assertEqual(caught.exception.code,'missing')

    def test_copied_undone_session_without_retirement_still_refuses(self):
        self.mechanic.restore(self.image)
        with patch.object(journal,'retire',side_effect=state.RestoreError('io')):
            with self.assertRaises(state.RestoreError):self.mechanic.undo()
        copied=self.root.parent/'fictional-unfinished-copy'
        self.copy_private_state(copied)
        with self.assertRaises(state.RestoreError) as caught:state.read_pending(copied)
        self.assertEqual(caught.exception.code,'changed')

    def test_unfinished_progress_and_root_inode_changes_are_refused(self):
        self.mechanic.restore(self.image)
        with hold_restore_locks(self.root) as held:session=journal.load(held)
        identity=private.NoLinkFolder.identity
        for target in (self.root,self.root/session.progress):
            def changed(folder):
                value=identity(folder)
                return (value[0],value[1]+123)+tuple(value[2:]) if Path(folder.path)==target else value
            with self.subTest(target=target),patch.object(private.NoLinkFolder,'identity',changed):
                with self.assertRaises(state.RestoreError) as caught:state.read_pending(self.root)
                self.assertEqual(caught.exception.code,'changed')

    def test_equal_content_replacement_inode_is_refused(self):
        self.mechanic.restore(self.image)
        path=self.root/backup.HOST
        temporary=path.with_name('fictional-equal-replacement')
        self.write(temporary,path.read_bytes())
        self.assertNotEqual(private.path_identity(str(path))[1],private.path_identity(str(temporary))[1])
        os.replace(temporary,path)
        before=self.records()
        with self.assertRaises(state.RestoreError) as caught:self.mechanic.undo()
        self.assertEqual(caught.exception.code,'changed')
        self.assertEqual(self.records(),before)

    def test_regular_clutter_in_retired_metadata_does_not_gate(self):
        report=self.mechanic.restore(self.image);self.mechanic.undo()
        progress=Path(report['set_aside']).parent
        for folder in (progress.parent,progress,progress/'receipts'):
            for name in ('.DS_Store','._fictional'):
                path=folder/name;path.write_bytes(b'fictional system clutter');path.chmod(0o644)
        self.assertIsNone(self.completed(lambda:state.read_pending(self.root)))

    def test_unpublished_setup_ignores_only_regular_clutter(self):
        aside=self.root/'restore-set-aside';self.mkdir(aside)
        setup=aside/('20261230T120000Z-'+'c'*32);self.mkdir(setup)
        for name in ('.DS_Store','._fictional'):
            path=setup/name;path.write_bytes(b'fictional system clutter');path.chmod(0o644)
        self.assertIsNone(self.completed(lambda:state.read_pending(self.root)))
        self.write(setup/'fictional-owner-file',b'keep this fictional file')
        with self.assertRaises(state.RestoreError):state.read_pending(self.root)

    def test_regular_clutter_in_archive_and_set_aside_objects_is_ignored(self):
        for name in ('.DS_Store','._fictional'):
            path=self.image/engine.OBJECTS/name;path.write_bytes(b'fictional archive clutter');path.chmod(0o644)
        report=self.completed(lambda:self.mechanic.restore(self.image))
        clutter=Path(report['set_aside'])/engine.OBJECTS/'.DS_Store'
        clutter.write_bytes(b'fictional set-aside clutter');clutter.chmod(0o644)
        self.completed(self.mechanic.undo)
        self.assertEqual((self.root/engine.OBJECTS/'.DS_Store').read_bytes(),b'fictional set-aside clutter')
        self.assertEqual({key:self.records()[key] for key in self.original},self.original)

    def test_clutter_named_folders_and_links_still_refuse(self):
        report=self.mechanic.restore(self.image)
        aside=self.root/'restore-set-aside'
        directory=aside/'.DS_Store';self.mkdir(directory)
        with self.assertRaises(state.RestoreError):state.read_pending(self.root)
        directory.rmdir()
        link=aside/'._fictional'
        try:link.symlink_to(self.root/'attachments',target_is_directory=True)
        except OSError:self.skipTest('Folder links are unavailable.')
        with self.assertRaises(state.RestoreError):state.read_pending(self.root)
        link.unlink()
        objects=Path(report['set_aside'])/engine.OBJECTS
        self.mkdir(objects/'.DS_Store')
        with self.assertRaises(state.RestoreError):self.mechanic.undo()

    def test_production_opener_gates_parent_before_origin(self):
        self.mechanic.restore(self.image)
        partner=self.root/'duplum';self.mkdir(partner)
        with patch.object(storage,'_origin',side_effect=AssertionError('origin reached')):
            with self.assertRaises(storage.StorageError) as caught:storage.open_checked(str(partner))
        self.assertEqual(caught.exception.kind,'restore')

    def test_proof_and_production_gate_again_after_lock_at_correct_root(self):
        for layout in (storage.PROOF_LAYOUT,storage.PRODUCTION_LAYOUT):
            path=self.root/('fictional-proof' if layout.proof else 'duplum');self.mkdir(path)
            events=[]
            def gate(value):
                events.append(('gate',value))
                if len(events)==4:raise storage.StorageError('restore','fixture gate')
            def origin(*args):events.append(('origin',None));return 17
            def lock(*args,**kwargs):events.append(('lock',None));return None
            with self.subTest(proof=layout.proof),patch.object(storage,'restore_gate',gate), \
                 patch.object(storage,'_origin',origin),patch.object(storage,'_lock',lock), \
                 patch.object(storage,'_connect',side_effect=AssertionError('records opened')):
                with self.assertRaises(storage.StorageError) as caught:storage.open_checked(str(path),layout=layout)
            self.assertEqual(caught.exception.kind,'restore')
            expected=str(path if layout.proof else self.root)
            self.assertEqual(events,[('gate',expected),('origin',None),('lock',None),('gate',expected)])


if __name__=='__main__':unittest.main()
