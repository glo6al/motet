"""Split restore mechanics with real canonical guards and a legacy host namespace."""
from contextlib import closing
import hashlib
import json
from pathlib import Path
import runpy
import secrets
import sqlite3
import unittest
from unittest.mock import patch

from duplum import backup, private_storage as private, restore_engine as engine
from duplum import restore_state as state, storage
build_split_pair = runpy.run_path(str(Path(__file__).with_name('split_fixture.py')))['build_split_pair']


_FIXTURE = runpy.run_path(str(Path(__file__).with_name('test_backup_cohort.py')))
TEMPORARY = (storage.PREPARING_DATABASE, storage.PREPARING_ORIGIN,
             storage.PREPARING_JOURNAL)
PRODUCT_FILES = ('owner-credential.json', 'credential-repoint.json',
                 'credential-repoint.lock', '.owner-credential-'+'a'*24,
                 '.repoint-'+'b'*24, '.DS_Store', 'fictional-unknown')


class SplitRestoreTests(unittest.TestCase):
    def setUp(self):
        self.fixture = _FIXTURE['CohortTests']()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.root = self.fixture.root
        self.source = self.root.with_name('fictional-split-source')
        self.real_split(self.source)
        self.image = Path(backup.make_backup(self.source))
        self.assertEqual(backup.verify_backup(self.image)['layout'], 'split')
        self.mechanic = engine.Engine(self.root, fixture=True)

    def write(self, relative, raw=b'fictional original bytes'):
        self.fixture.write(self.root/relative, raw)

    def real_split(self, root):
        # Different source/live origins with fixed digit widths keep crash traces stable.
        def origin(bound):
            self.assertEqual(bound, 2 ** 31 - 1)
            return 123456788 if Path(root).name == 'fictional-split-source' else 987654320
        with patch.object(secrets, 'randbelow', side_effect=origin):
            pair = build_split_pair(root)
        # Native attachment installation is optional. Compose the legacy host
        # without changing the copied D schema or its real split guards.
        with closing(sqlite3.connect(pair['host'])) as db, db:
            for name in sorted(storage._HOST_CLAUDE_TABLES | storage._HOST_ATTACHMENT_TABLES):
                db.execute('DROP TABLE '+name)
            self.assertIsNone(storage.StorageOperations(db).backup_native_signal().fetchone())
        with closing(sqlite3.connect(pair['database'])) as db:
            self.assertIsNone(storage.check_split_schema(db, 'main'))
        self.fixture.mkdir(root/'attachments')
        self.fixture.mkdir(root/'attachments/objects')
        self.fixture.write(root/'attachments/writer.lock', b'')
        self.fixture.database(root/backup.LEDGER)
        self.fixture.write(root/'attachments/objects'/('a'*32), b'fictional split object')
        return pair

    def partner(self, lock=True):
        self.fixture.mkdir(self.root/'duplum')
        if lock:
            self.write('duplum/'+storage.LOCK_FILE, b'')

    def snapshot(self, root=None):
        root = self.root if root is None else Path(root)
        selected = {backup.HOST, backup.LEDGER, backup.PARTNER, backup.ORIGIN}
        selected.update('duplum/'+name for name in TEMPORARY)
        result = {}
        for path in root.rglob('*'):
            relative = path.relative_to(root).as_posix()
            if (relative in selected or relative == engine.OBJECTS
                    or relative.startswith(engine.OBJECTS+'/')
                    or any(relative.startswith(name+'-') for name in
                           (backup.HOST, backup.LEDGER, backup.PARTNER))):
                result[relative+('/' if path.is_dir() else '')] = (
                    None if path.is_dir() else path.read_bytes())
        return result

    def assert_placed(self, image):
        manifest = backup.read_manifest(image)
        for relative in manifest['files']:
            self.assertEqual((self.root/relative).read_bytes(), (image/relative).read_bytes())
        with closing(sqlite3.connect(self.root/backup.PARTNER)) as db:
            self.assertIsNone(storage.check_split_schema(db, 'main'))
        self.assertEqual(state.read_pending(self.root).stage, 'placed')
        with self.assertRaises(storage.StorageError) as caught:
            storage.restore_gate(self.root)
        self.assertEqual(caught.exception.kind, 'restore')

    def roundtrip(self, image=None):
        image = self.image if image is None else image
        before = self.snapshot()
        report = self.mechanic.restore(image)
        self.assertEqual(report['stage'], 'placed')
        for relative, raw in before.items():
            if raw is not None:
                self.assertEqual((Path(report['set_aside'])/relative).read_bytes(), raw)
        if backup.read_manifest(image)['layout'] == 'split':
            self.assert_placed(image)
        self.assertEqual(self.mechanic.restore(image)['stage'], 'placed')
        self.assertEqual(self.mechanic.undo()['stage'], 'undone')
        self.assertEqual(self.snapshot(), before)
        self.assertIsNone(state.read_pending(self.root))
        return report

    def test_source_and_live_origins_keep_distinct_fixed_width_census_bytes(self):
        raws = [(self.source/backup.ORIGIN).read_bytes()]
        for name, random_value in (('fictional-first-live', 0),
                                   ('fictional-second-live', 2 ** 31 - 2)):
            root = self.root.with_name(name)
            with patch.object(secrets, 'randbelow', return_value=random_value):
                self.real_split(root)
            raws.append((root/backup.ORIGIN).read_bytes())
        self.assertEqual(len({len(raw) for raw in raws}), 1)
        origins = [json.loads(raw)['origin'] for raw in raws]
        self.assertEqual(origins[1], origins[2])
        self.assertNotEqual(origins[0], origins[1])

    def test_split_into_unsplit_without_partner_leaves_only_created_lock_after_undo(self):
        self.assertFalse((self.root/'duplum').exists())
        self.roundtrip()
        self.assertEqual(sorted(path.name for path in (self.root/'duplum').iterdir()), [storage.LOCK_FILE])

    def test_split_into_unsplit_existing_lock_keeps_its_identity(self):
        self.partner()
        lock = private.path_identity(str(self.root/'duplum'/storage.LOCK_FILE))
        self.roundtrip()
        self.assertEqual(private.path_identity(str(self.root/'duplum'/storage.LOCK_FILE)), lock)
        self.assertEqual(sorted(path.name for path in (self.root/'duplum').iterdir()), [storage.LOCK_FILE])

    def test_split_into_empty_partner_creates_lock_for_undo(self):
        self.partner(lock=False)
        identity = private.path_identity(str(self.root/'duplum'))
        self.roundtrip()
        self.assertEqual(private.path_identity(str(self.root/'duplum')), identity)
        self.assertEqual(sorted(path.name for path in (self.root/'duplum').iterdir()), [storage.LOCK_FILE])

    def test_unsplit_backup_leaves_empty_partner_without_creating_a_lock(self):
        image = Path(backup.make_backup(self.root))
        self.partner(lock=False)
        identity = private.path_identity(str(self.root/'duplum'))
        self.roundtrip(image)
        self.assertEqual(private.path_identity(str(self.root/'duplum')), identity)
        self.assertEqual(list((self.root/'duplum').iterdir()), [])

    def test_nonempty_partner_without_lock_refuses_both_layouts_without_changes(self):
        unsplit = Path(backup.make_backup(self.root))
        self.partner(lock=False)
        self.write('duplum/fictional-unknown')
        before = self.fixture.bytes()
        for image in (self.image, unsplit):
            with self.subTest(layout=backup.read_manifest(image)['layout']):
                with self.assertRaises(state.RestoreError) as caught:
                    self.mechanic.restore(image)
                self.assertEqual(caught.exception.code, 'missing')
                self.assertEqual(self.fixture.bytes(), before)
                self.assertIsNone(state.read_pending(self.root))

    def test_split_destination_restores_split_backup_and_undo_returns_its_pair(self):
        destination = self.root.with_name('fictional-split-destination')
        self.real_split(destination)
        self.root = destination
        self.mechanic = engine.Engine(self.root, fixture=True)
        lock = private.path_identity(str(self.root/'duplum'/storage.LOCK_FILE))
        self.roundtrip()
        self.assertEqual(private.path_identity(str(self.root/'duplum'/storage.LOCK_FILE)), lock)

    def test_unsplit_backup_sets_aside_real_split_pair_and_undo_returns_it(self):
        image = Path(backup.make_backup(self.root))
        destination = self.root.with_name('fictional-split-destination')
        self.real_split(destination)
        self.root = destination
        self.mechanic = engine.Engine(self.root, fixture=True)
        before = self.snapshot()
        self.assertEqual(self.mechanic.restore(image)['stage'], 'placed')
        self.assertEqual(sorted(path.name for path in (self.root/'duplum').iterdir()), [storage.LOCK_FILE])
        self.assertEqual(self.mechanic.undo()['stage'], 'undone')
        self.assertEqual(self.snapshot(), before)

    def test_preparing_names_are_set_aside_for_both_layouts_and_undone(self):
        unsplit = Path(backup.make_backup(self.root))
        self.partner()
        for image in (self.image, unsplit):
            for names in ((TEMPORARY[0],), (TEMPORARY[1],), (TEMPORARY[2],), TEMPORARY):
                with self.subTest(layout=backup.read_manifest(image)['layout'], names=names):
                    for name in names:
                        self.write('duplum/'+name, ('fictional interrupted '+name).encode())
                    before = self.snapshot()
                    report = self.mechanic.restore(image)
                    for name in names:
                        self.assertFalse((self.root/'duplum'/name).exists())
                        self.assertEqual((Path(report['set_aside'])/'duplum'/name).read_bytes(), before['duplum/'+name])
                    expected = {storage.LOCK_FILE}
                    if backup.read_manifest(image)['layout'] == 'split':
                        expected.update((storage.DATABASE, storage.ORIGIN_FILE))
                    self.assertEqual({path.name for path in (self.root/'duplum').iterdir()}, expected)
                    self.mechanic.undo()
                    self.assertEqual(self.snapshot(), before)
                    for name in names:
                        (self.root/'duplum'/name).unlink()

    def test_preparing_names_beside_real_split_pair_are_preserved_for_undo(self):
        destination = self.root.with_name('fictional-split-destination')
        self.real_split(destination)
        self.root = destination
        self.mechanic = engine.Engine(self.root, fixture=True)
        for name in TEMPORARY:
            self.write('duplum/'+name, ('fictional interrupted '+name).encode())
        self.roundtrip()

    def test_product_files_and_unknown_clutter_keep_identity_and_content(self):
        self.partner()
        for name in PRODUCT_FILES:
            self.write('duplum/'+name, ('fictional product '+name).encode())
        before = {name: (private.path_identity(str(self.root/'duplum'/name)),
                         (self.root/'duplum'/name).read_bytes()) for name in PRODUCT_FILES}
        self.mechanic.restore(self.image)
        for name, facts in before.items():
            self.assertEqual((private.path_identity(str(self.root/'duplum'/name)),
                              (self.root/'duplum'/name).read_bytes()), facts)
        self.mechanic.undo()
        for name, facts in before.items():
            self.assertEqual((private.path_identity(str(self.root/'duplum'/name)),
                              (self.root/'duplum'/name).read_bytes()), facts)

    def test_recomputed_backup_with_changed_guard_refuses_placed_and_can_undo(self):
        database = self.image/backup.PARTNER
        with closing(sqlite3.connect(database)) as db, db:
            name, sql = db.execute("SELECT name,sql FROM sqlite_schema WHERE type='trigger' ORDER BY name LIMIT 1").fetchone()
            changed = sql.replace('BEGIN', 'BEGIN SELECT 1;', 1)
            self.assertNotEqual(changed, sql)
            db.execute('DROP TRIGGER "'+name+'"')
            db.execute(changed)
        manifest = backup.read_manifest(self.image)
        raw = database.read_bytes()
        manifest['files'][backup.PARTNER].update(size=len(raw), sha256=hashlib.sha256(raw).hexdigest())
        self.fixture.write(self.image/'manifest.json', backup.encode(manifest))
        self.assertEqual(backup.verify_backup(self.image)['layout'], 'split')
        before = self.snapshot()
        with self.assertRaises(state.RestoreError) as caught:
            self.mechanic.restore(self.image)
        self.assertEqual(caught.exception.code, 'changed')
        self.assertIsNotNone(state.read_pending(self.root))
        self.assertNotEqual(state.read_pending(self.root).stage, 'placed')
        with self.assertRaises(storage.StorageError):
            storage.restore_gate(self.root)
        self.mechanic.undo()
        self.assertEqual(self.snapshot(), before)
        self.assertIsNone(state.read_pending(self.root))


if __name__ == '__main__':
    unittest.main()
