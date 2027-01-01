"""Read-only backup choices over private, verified fictional record cohorts."""
import datetime
from pathlib import Path
import runpy
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from duplum import backup, storage

HERE = Path(__file__).resolve().parent
fixtures = SimpleNamespace(
    cohort=runpy.run_path(str(HERE / 'test_backup_cohort.py'))['CohortTests'],
    split=runpy.run_path(str(HERE / 'test_restore_split.py'))['SplitRestoreTests'])


class BackupChoiceTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.cohort()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.folder = self.fixture.root / 'backups'
        self.sources = {}
        self.origin = 123456789
        self.other_origin = 987654321
        self.verified = []
        self.connections = []

    def source(self, layout, matching=True):
        if layout == 'unsplit':
            obj = self.fixture.root / 'attachments/objects' / ('a' * 32)
            if not obj.exists():
                self.fixture.write(obj, b'fictional unsplit object')
            return self.fixture.root
        key = 'matching' if matching else 'other'
        if key not in self.sources:
            name = 'fictional-split-source' if matching else 'fictional-other-source'
            source = self.fixture.root.with_name(name)
            builder = fixtures.split()
            builder.fixture = self.fixture
            builder.real_split(source)
            self.sources[key] = source
        return self.sources[key]

    def make(self, day, *, layout='split', kind='manual', matching=True):
        source = self.source(layout, matching)
        when = datetime.datetime(2026, 12, day, tzinfo=datetime.timezone.utc)
        # A common folder can hold backups collected by hand. Retention has its
        # own tests; keep every fixture candidate here so choice is observable.
        with patch.object(backup, '_prune'):
            path = Path(backup.make_backup(source, to=self.folder, now=when, kind=kind))
        manifest = backup.verify_backup(path)
        self.assertEqual(manifest['layout'], layout)
        self.assertEqual(manifest['origin'],
                         (self.origin if matching else self.other_origin) if layout == 'split' else None)
        return path

    def snapshot(self, folder=None):
        folder = self.folder if folder is None else folder
        if not folder.exists():
            return None
        result = {}
        for path in [folder] + sorted(folder.rglob('*')):
            self.assertFalse(path.is_symlink())
            info = path.stat()
            self.assertTrue(path.is_dir() or path.is_file())
            result[path.relative_to(folder).as_posix()] = (
                info.st_dev, info.st_ino, info.st_mode, info.st_size,
                info.st_mtime_ns, None if path.is_dir() else path.read_bytes())
        return result

    def choose(self, origin=None, *, folder=None):
        origin = self.origin if origin is None else origin
        folder = self.folder if folder is None else folder
        before = self.snapshot(folder)
        native = storage._connect
        opened = []

        def reader(path, *args, **kwargs):
            self.assertTrue(kwargs.get('readonly'), 'Choice opened a database for writing.')
            self.assertTrue(kwargs.get('immutable'), 'Choice could recover a backup journal.')
            opened.append(Path(path))
            return native(path, *args, **kwargs)

        try:
            with patch.object(storage, '_connect', side_effect=reader), \
                    patch.object(backup, 'verify_backup', wraps=backup.verify_backup) as verified:
                answer = backup.restorable_for(folder, origin)
                self.verified = [call.args[1] if len(call.args) > 1 else Path(call.args[0]).name
                                 for call in verified.call_args_list]
        finally:
            self.assertEqual(self.snapshot(folder), before,
                             'Choosing changed a backup name, identity, mode or byte.')
        self.connections = opened
        if answer is not None:
            self.assertIs(type(answer), tuple)
            self.assertEqual(len(answer), 2)
            self.assertIs(type(answer[0]), str)
            self.assertIn(answer[1], ('pre-move', 'newer'))
        return answer

    def damage(self, path):
        target = path / 'attachments/objects' / ('a' * 32)
        original = target.read_bytes()
        replacement = b'X' + original[1:]
        self.assertEqual(len(replacement), len(original))
        self.assertNotEqual(replacement, original)
        self.fixture.write(target, replacement)

    def listed(self, day, *, layout='split', kind='manual'):
        # Small controlled listings isolate the work bound. All content and
        # database verification cases below use real published backups.
        return dict(name='202612%02dT000000Z-%s-%08x' % (day, kind, day),
                    created='2026-12-%02dT00:00:00Z' % day,
                    layout=layout, kind=kind,
                    origin=self.origin if layout == 'split' else None)

    def controlled_choice(self, items, good=()):
        values = {item['name']: item for item in items}
        def verify(folder, name=None):
            name = Path(folder).name if name is None else name
            if name not in good:
                raise backup.BackupError('verification')
            return values[name]
        with patch.object(backup, 'list_backups', return_value=items), \
                patch.object(backup, 'verify_backup', side_effect=verify):
            return self.choose()

    def test_matching_split_is_preferred_to_the_pre_move_backup(self):
        before = self.make(1, layout='unsplit', kind='pre-move')
        newest = self.make(2)
        self.assertEqual(self.choose(), (newest.name, 'newer'))
        self.assertEqual(self.verified, [newest.name])
        self.assertNotIn(before.name, self.verified)
        self.assertEqual(len(self.connections), 3)

    def test_matching_split_is_preferred_even_when_pre_move_time_is_later(self):
        matching = self.make(1)
        self.make(2, layout='unsplit', kind='pre-move')
        self.assertEqual(self.choose(), (matching.name, 'newer'))

    def test_wrong_origin_newer_backup_is_not_offered(self):
        matching = self.make(1)
        wrong = self.make(2, matching=False)
        self.assertEqual(self.choose(), (matching.name, 'newer'))
        self.assertEqual(self.verified, [matching.name])
        self.assertNotIn(wrong.name, self.verified)

    def test_stale_listing_origin_is_rechecked_after_verification(self):
        before = self.make(1, layout='unsplit', kind='pre-move')
        changed = self.make(2, matching=False)
        stale = dict(backup.read_manifest(changed), name=changed.name, origin=self.origin)
        fallback = dict(backup.read_manifest(before), name=before.name)
        # The listing may precede a replacement. The real verifier observes
        # the current, valid other-origin backup at this same name.
        with patch.object(backup, 'list_backups', return_value=[stale, fallback]):
            self.assertEqual(self.choose(), (before.name, 'pre-move'))
        self.assertEqual(self.verified, [changed.name, before.name])

    def test_stale_listing_layout_is_rechecked_after_verification(self):
        before = self.make(1, layout='unsplit', kind='pre-move')
        changed = self.make(2, layout='unsplit')
        stale = dict(backup.read_manifest(changed), name=changed.name,
                     layout='split', origin=self.origin)
        fallback = dict(backup.read_manifest(before), name=before.name)
        with patch.object(backup, 'list_backups', return_value=[stale, fallback]):
            self.assertEqual(self.choose(), (before.name, 'pre-move'))
        self.assertEqual(self.verified, [changed.name, before.name])

    def test_changed_digest_skips_a_newer_matching_split(self):
        older = self.make(1)
        damaged = self.make(2)
        self.damage(damaged)
        self.assertEqual(self.choose(), (older.name, 'newer'))
        self.assertEqual(self.verified, [damaged.name, older.name])

    def test_unsplit_manual_backup_is_never_a_split_or_pre_move_choice(self):
        before = self.make(1, layout='unsplit', kind='pre-move')
        manual = self.make(2, layout='unsplit')
        self.assertEqual(self.choose(), (before.name, 'pre-move'))
        self.assertEqual(self.verified, [before.name])
        self.assertNotIn(manual.name, self.verified)

    def test_newest_pre_move_is_the_fallback(self):
        self.make(1, layout='unsplit', kind='pre-move')
        latest = self.make(2, layout='unsplit', kind='pre-move')
        self.make(3, matching=False)
        self.assertEqual(self.choose(), (latest.name, 'pre-move'))
        self.assertEqual(self.verified, [latest.name])

    def test_damaged_pre_move_does_not_hide_an_older_good_fallback(self):
        older = self.make(1, layout='unsplit', kind='pre-move')
        damaged = self.make(2, layout='unsplit', kind='pre-move')
        self.damage(damaged)
        self.assertEqual(self.choose(), (older.name, 'pre-move'))
        self.assertEqual(self.verified, [damaged.name, older.name])

    def test_no_verifying_backup_returns_none_and_preserves_the_damaged_one(self):
        damaged = self.make(1)
        self.damage(damaged)
        self.assertIsNone(self.choose())
        self.assertEqual(self.verified, [damaged.name])
        self.assertTrue(damaged.exists())

    def test_wrong_origin_alone_is_not_a_restorable_choice(self):
        self.make(1, matching=False)
        self.assertIsNone(self.choose())
        self.assertEqual(self.verified, [])
        self.assertEqual(self.connections, [])

    def test_missing_backup_folder_returns_none_without_creating_it(self):
        self.assertFalse(self.folder.exists())
        self.assertIsNone(self.choose())
        self.assertFalse(self.folder.exists())
        self.assertEqual(self.verified, [])
        self.assertEqual(self.connections, [])

    def test_newest_means_recorded_time_not_creation_ordinal(self):
        later_time = self.make(4)
        later_write = self.make(1)
        self.assertLess(backup.read_manifest(later_time)['ordinal'],
                        backup.read_manifest(later_write)['ordinal'])
        self.assertEqual(self.choose(), (later_time.name, 'newer'))
        self.assertEqual(self.verified, [later_time.name])

    def test_pre_move_fallback_order_is_also_recorded_time(self):
        later_time = self.make(4, layout='unsplit', kind='pre-move')
        later_write = self.make(1, layout='unsplit', kind='pre-move')
        self.assertLess(backup.read_manifest(later_time)['ordinal'],
                        backup.read_manifest(later_write)['ordinal'])
        self.assertEqual(self.choose(), (later_time.name, 'pre-move'))
        self.assertEqual(self.verified, [later_time.name])

    def test_eight_bad_split_candidates_do_not_consume_the_pre_move_pass(self):
        split = [self.listed(day) for day in range(2, 10)]
        fallback = self.listed(1, layout='unsplit', kind='pre-move')
        self.assertEqual(self.controlled_choice(split + [fallback], [fallback['name']]),
                         (fallback['name'], 'pre-move'))
        self.assertEqual(self.verified,
                         [item['name'] for item in reversed(split)] + [fallback['name']])

    def test_ninth_split_candidate_is_not_verified(self):
        candidates = [self.listed(day) for day in range(1, 10)]
        self.assertIsNone(self.controlled_choice(candidates, [candidates[0]['name']]))
        self.assertEqual(self.verified, [item['name'] for item in reversed(candidates[1:])])
        self.assertEqual(len(self.verified), 8)

    def test_duplicate_across_passes_is_verified_once(self):
        duplicate = self.listed(3, kind='pre-move')
        fallback = self.listed(1, layout='unsplit', kind='pre-move')
        self.assertEqual(self.controlled_choice([duplicate, fallback], [fallback['name']]),
                         (fallback['name'], 'pre-move'))
        self.assertEqual(self.verified, [duplicate['name'], fallback['name']])

    def test_matching_first_pass_reports_newer_even_when_manifest_kind_is_pre_move(self):
        candidate = self.listed(3, kind='pre-move')
        self.assertEqual(self.controlled_choice([candidate], [candidate['name']]),
                         (candidate['name'], 'newer'))
        self.assertEqual(self.verified, [candidate['name']])

    def test_pre_move_pass_also_stops_after_the_newest_eight(self):
        candidates = [self.listed(day, layout='unsplit', kind='pre-move') for day in range(1, 10)]
        self.assertIsNone(self.controlled_choice(candidates, [candidates[0]['name']]))
        self.assertEqual(self.verified, [item['name'] for item in reversed(candidates[1:])])
        self.assertEqual(len(self.verified), 8)

    def test_both_exhausted_passes_make_at_most_sixteen_checks(self):
        split = [self.listed(day) for day in range(10, 18)]
        before = [self.listed(day, layout='unsplit', kind='pre-move') for day in range(1, 9)]
        self.assertIsNone(self.controlled_choice(before + split))
        self.assertEqual(self.verified,
                         [item['name'] for item in reversed(split)] +
                         [item['name'] for item in reversed(before)])
        self.assertEqual(len(self.verified), 16)

    def test_unreadable_backup_listing_returns_no_verified_choice(self):
        with patch.object(backup, 'list_backups', side_effect=backup.BackupError('private')):
            self.assertIsNone(self.choose())
        self.assertEqual(self.verified, [])


if __name__ == '__main__':
    unittest.main()
