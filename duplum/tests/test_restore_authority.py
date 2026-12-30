"""Copied managed authority qualifies a backup before restore changes records."""
import hashlib
import json
import os
from pathlib import Path
import runpy
import sqlite3
import unittest
from unittest.mock import patch

from duplum import backup, backup_layout as layout, private_storage as private
from duplum import restore_engine as engine, restore_state as state


_FIXTURE = runpy.run_path(str(Path(__file__).with_name('test_backup_cohort.py')))
REGISTRY = layout.MANAGED+'/'+layout.REGISTRY


def authority(mode):
    rows = [dict(v=1, state='never_created', owner='a'*64),
            dict(state='creating', nonce='b'*64)]
    if mode == 'initialized':
        rows.append(dict(state='initialized', nonce='b'*64,
                         files={name: [1, 2] for name in
                                (layout.MANAGED, layout.REGISTRY, layout.REGISTRY_LOCK,
                                 layout.REGISTRY_EXPECTED, layout.MANAGED_EXPECTED)}))
    return b''.join((json.dumps(row, sort_keys=True, separators=(',', ':'))+'\n').encode()
                    for row in rows)


class RestoreAuthorityTests(unittest.TestCase):
    def setUp(self):
        self.destination = _FIXTURE['CohortTests']()
        self.destination.setUp()
        self.addCleanup(self.destination.doCleanups)
        self.source = _FIXTURE['CohortTests']()
        self.source.setUp()
        self.addCleanup(self.source.doCleanups)
        self.root = self.destination.root
        source = self.source.root
        self.source.write(source/layout.MANAGED_LOCK, b'')
        self.source.write(source/layout.ANCHOR, b'fictional anchor')
        self.source.write(source/layout.AUTHORITY, authority('creating'))
        self.source.mkdir(source/layout.MANAGED)
        for relative in (REGISTRY, REGISTRY+'-journal'):
            self.source.write(source/relative, b'fictional interrupted registry bytes')
        self.image = Path(backup.make_backup(source))
        manifest = backup.verify_backup(self.image)
        self.assertNotIn(REGISTRY, manifest['formats'])
        self.assertIn(REGISTRY+'-journal', manifest['files'])
        self.mechanic = engine.Engine(self.root, fixture=True)

    def edit_file(self, relative, raw):
        self.source.write(self.image/relative, raw)
        manifest = backup.read_manifest(self.image)
        manifest['files'][relative].update(size=len(raw), sha256=hashlib.sha256(raw).hexdigest())
        self.save(manifest)

    def save(self, manifest):
        self.source.write(self.image/'manifest.json', backup.encode(manifest))

    def refusal_before_sql_or_effects(self):
        before = self.destination.bytes()
        names = {path.relative_to(self.root).as_posix() for path in self.root.rglob('*')}
        with patch.object(sqlite3, 'connect', side_effect=AssertionError('authority refusal reached SQLite')):
            with self.assertRaises(state.RestoreError) as caught:
                self.mechanic.restore(self.image)
        self.assertEqual(caught.exception.code, 'changed')
        self.assertEqual(self.destination.bytes(), before)
        self.assertEqual({path.relative_to(self.root).as_posix() for path in self.root.rglob('*')}, names)
        self.assertIsNone(state.read_pending(self.root))
        self.assertFalse((self.root/'duplum').exists())

    def test_creating_raw_registry_and_journal_never_open_as_sqlite(self):
        source_before = self.source.bytes()
        image_before = {path.relative_to(self.image).as_posix(): path.read_bytes()
                        for path in self.image.rglob('*') if path.is_file()}
        original_connect, calls = sqlite3.connect, []

        def connect(database, *args, **kwargs):
            name = os.fspath(database)
            calls.append(name)
            self.assertNotIn(layout.REGISTRY, name)
            return original_connect(database, *args, **kwargs)

        with patch.object(sqlite3, 'connect', side_effect=connect):
            self.assertEqual(self.mechanic.restore(self.image)['stage'], 'placed')
            self.assertEqual(self.mechanic.undo()['stage'], 'undone')
        self.assertTrue(calls)
        self.assertEqual(self.source.bytes(), source_before)
        self.assertEqual({path.relative_to(self.image).as_posix(): path.read_bytes()
                          for path in self.image.rglob('*') if path.is_file()}, image_before)

    def test_initialized_authority_with_journal_refuses_before_sql_or_scaffolding(self):
        self.edit_file(layout.AUTHORITY, authority('initialized'))
        manifest = backup.read_manifest(self.image)
        # Supply the format so the journal condition is tested independently.
        manifest['formats'][REGISTRY] = dict(application_id=0, user_version=0)
        self.save(manifest)
        self.refusal_before_sql_or_effects()

    def test_initialized_authority_without_registry_format_refuses_before_sql(self):
        (self.image/(REGISTRY+'-journal')).unlink()
        manifest = backup.read_manifest(self.image)
        del manifest['files'][REGISTRY+'-journal']
        self.save(manifest)
        self.edit_file(layout.AUTHORITY, authority('initialized'))
        self.refusal_before_sql_or_effects()

    def test_creating_authority_must_not_mark_its_registry_as_a_database(self):
        manifest = backup.read_manifest(self.image)
        manifest['formats'][REGISTRY] = dict(application_id=0, user_version=0)
        self.save(manifest)
        self.refusal_before_sql_or_effects()

    def test_malformed_copied_authority_with_recomputed_digest_refuses_before_sql(self):
        for raw in (b'{}\n', b'not json\n', authority('creating')[:-1],
                    authority('creating').replace(b'creating', b'foreign')):
            with self.subTest(raw=raw):
                self.edit_file(layout.AUTHORITY, raw)
                self.refusal_before_sql_or_effects()

    def test_authority_digest_mismatch_refuses_before_sql_or_scaffolding(self):
        self.source.write(self.image/layout.AUTHORITY,
                          authority('creating').replace(b'b'*64, b'c'*64))
        self.refusal_before_sql_or_effects()

    def test_authority_changed_after_public_verification_is_rechecked(self):
        before = self.destination.bytes()
        names = {path.relative_to(self.root).as_posix() for path in self.root.rglob('*')}
        verify = backup.verify_backup
        reached = []
        edited = authority('creating').replace(b'b'*64, b'c'*64)

        def changed_after_verify(*args, **kwargs):
            result = verify(*args, **kwargs)
            self.source.write(self.image/layout.AUTHORITY, edited)
            reached.append(True)
            return result

        with patch.object(backup, 'verify_backup', side_effect=changed_after_verify):
            with self.assertRaises(state.RestoreError) as caught:
                self.mechanic.restore(self.image)
        self.assertEqual(caught.exception.code, 'changed')
        self.assertEqual(reached, [True])
        self.assertEqual((self.image/layout.AUTHORITY).read_bytes(), edited)
        self.assertEqual(self.destination.bytes(), before)
        self.assertEqual({path.relative_to(self.root).as_posix() for path in self.root.rglob('*')}, names)
        self.assertIsNone(state.read_pending(self.root))


if __name__ == '__main__':
    unittest.main()
