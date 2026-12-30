"""The backup description admits only its versioned, bounded cohort."""
import copy
import unittest

from duplum import backup_layout as layout
from duplum import backup_manifest as manifest

RUN = '10a9de26-b28f-4d51-a158-0c79755a1137'


def sample(version=2):
    value = dict(version=version, generation='a' * 32, ordinal=1, kind='manual',
                 created='2026-12-30T01:00:00Z', layout='unsplit', origin=None,
                 files={}, formats={})
    for name in (manifest.HOST, manifest.LEDGER):
        value['files'][name] = dict(size=0, sha256='b' * 64)
        if version == 2:
            value['files'][name]['identity'] = [1, 2]
        value['formats'][name] = dict(application_id=0, user_version=0)
    if version == 2:
        value.update(directories={name: [1, 3] for name in ('', 'attachments', 'attachments/objects')},
                     locks={}, skipped=[])
    return value


class ManifestTests(unittest.TestCase):
    def decoded(self, value):
        return manifest.decode(manifest.encode(value))

    def refused(self, value):
        with self.assertRaises(manifest.BackupError) as caught:
            self.decoded(value)
        self.assertEqual(caught.exception.kind, 'not_backup')

    def test_both_versions_round_trip_and_future_versions_refuse(self):
        for version in (1, 2):
            value = sample(version)
            self.assertEqual(self.decoded(value), value)
        for version in (0, 3, True, '2'):
            value = sample()
            value['version'] = version
            self.refused(value)

    def test_identity_is_required_and_strict_for_every_v2_entry(self):
        for field in ('files', 'directories', 'locks'):
            for identity in (None, [], [1], [1, 2, 3], [-1, 2], [True, 2], [1, 2**64], '1,2'):
                value = sample()
                if field == 'files':
                    value[field][manifest.HOST]['identity'] = identity
                else:
                    value[field][layout.MANAGED_LOCK if field == 'locks' else ''] = identity
                self.refused(value)
        value = sample()
        del value['files'][manifest.HOST]['identity']
        self.refused(value)
        value = sample(1)
        value['files'][manifest.HOST]['identity'] = [1, 2]
        self.refused(value)

    def test_top_level_keys_date_and_duplicates_are_strict(self):
        for key in ('directories', 'locks', 'skipped'):
            value = sample()
            del value[key]
            self.refused(value)
        for date in ('2026-02-30T01:00:00Z', '٢٠٢٦-12-30T01:00:00Z', '2026-1-30T01:00:00Z'):
            value = sample()
            value['created'] = date
            self.refused(value)
        for key in ('', 'attachments', 'attachments/objects'):
            value = sample()
            del value['directories'][key]
            self.refused(value)
        value = sample()
        value['extra'] = 1
        self.refused(value)
        raw = manifest.encode(sample()).replace(b'"version":2', b'"version":2,"version":2')
        with self.assertRaises(manifest.BackupError):
            manifest.decode(raw)

    def test_managed_roster_and_opaque_run_ledger(self):
        value = sample()
        value['directories'].update({layout.MANAGED: [1, 4], layout.MANAGED + '/' + RUN: [1, 5], layout.NEW_CHAT: [1, 6]})
        value['locks'][layout.MANAGED_LOCK] = [1, 7]
        names = [layout.ANCHOR, layout.AUTHORITY, layout.MANAGED_EXPECTED, layout.READINESS,
                 layout.MANAGED + '/' + layout.REGISTRY,
                 layout.NEW_CHAT + '/' + layout.NEW_CHAT_DATABASE,
                 layout.NEW_CHAT + '/' + layout.NEW_CHAT_LOCK]
        names += [layout.MANAGED + '/' + RUN + '/' + name for name in layout.RUN_FILES]
        for name in names:
            value['files'][name] = copy.deepcopy(value['files'][manifest.HOST])
        value['formats'][layout.NEW_CHAT + '/' + layout.NEW_CHAT_DATABASE] = dict(application_id=0, user_version=0)
        self.assertEqual(self.decoded(value), value)
        for path in ('managed-claude/not-a-run/token', layout.MANAGED + '/' + RUN + '/ledger.sqlite3-wal',
                     layout.MANAGED + '/' + RUN + '/ledger.sqlite3-shm', 'new-chat/other',
                     'managed-claude/registry.sqlite3-journal', 'attachments/objects/not-hex', '../foreign'):
            changed = copy.deepcopy(value)
            changed['files'][path] = copy.deepcopy(value['files'][manifest.HOST])
            self.refused(changed)
        changed = copy.deepcopy(value)
        changed['formats'][layout.MANAGED + '/' + RUN + '/ledger.sqlite3'] = dict(application_id=0, user_version=0)
        self.refused(changed)

    def test_directories_locks_and_socket_skip_cannot_smuggle_paths(self):
        value = sample()
        value['directories'].update({layout.MANAGED: [1, 4], layout.MANAGED + '/' + RUN: [1, 5]})
        value['locks'][layout.MANAGED_LOCK] = [1, 6]
        socket = layout.MANAGED + '/' + RUN + '/control.sock'
        value['skipped'] = [socket]
        self.assertEqual(self.decoded(value), value)
        for paths in ([socket, socket], ['elsewhere/control.sock'], [layout.MANAGED + '/bad/control.sock'], [layout.MANAGED + '/' + RUN + '/token']):
            changed = copy.deepcopy(value)
            changed['skipped'] = paths
            self.refused(changed)
        for key in ('managed-claude/registry.lock', '../managed-claude.lock'):
            changed = copy.deepcopy(value)
            changed['locks'][key] = [1, 6]
            self.refused(changed)
        for key in ('foreign', 'managed-claude/not-uuid', 'new-chat/nested', 'duplum'):
            changed = copy.deepcopy(value)
            changed['directories'][key] = [1, 6]
            self.refused(changed)
        changed = copy.deepcopy(value)
        changed['files'][layout.MANAGED + '/' + RUN + '/control.json'] = copy.deepcopy(value['files'][manifest.HOST])
        self.refused(changed)
        del value['directories'][layout.MANAGED]
        self.refused(value)

    def test_witness_pair_and_checked_new_chat_database(self):
        value = sample()
        value['files'][layout.ANCHOR] = copy.deepcopy(value['files'][manifest.HOST])
        value['locks'][layout.MANAGED_LOCK] = [1, 7]
        self.refused(value)
        value = sample()
        value['directories'][layout.NEW_CHAT] = [1, 5]
        value['files'][layout.NEW_CHAT + '/' + layout.NEW_CHAT_DATABASE] = copy.deepcopy(value['files'][manifest.HOST])
        self.assertEqual(self.decoded(value), value)
        value['files'][layout.NEW_CHAT + '/' + layout.NEW_CHAT_DATABASE]['size'] = 1
        self.refused(value)

    def test_split_formats_and_file_metadata_are_exact(self):
        value = sample()
        value['layout'], value['origin'] = 'split', 42
        value['directories']['duplum'] = [1, 8]
        for path in (manifest.PARTNER, manifest.ORIGIN):
            value['files'][path] = copy.deepcopy(value['files'][manifest.HOST])
        value['formats'][manifest.PARTNER] = dict(application_id=1, user_version=1)
        self.assertEqual(self.decoded(value), value)
        changed = copy.deepcopy(value)
        del changed['directories']['duplum']
        self.refused(changed)
        for path in (manifest.PARTNER, manifest.ORIGIN):
            changed = copy.deepcopy(value)
            del changed['files'][path]
            self.refused(changed)
        for metadata in ({'size': -1, 'sha256': 'b' * 64, 'identity': [1, 2]},
                         {'size': True, 'sha256': 'b' * 64, 'identity': [1, 2]},
                         {'size': 0, 'sha256': 'B' * 64, 'identity': [1, 2]},
                         {'size': 0, 'sha256': 'b' * 64, 'identity': [1, 2], 'extra': 1}):
            changed = copy.deepcopy(value)
            changed['files'][manifest.HOST] = metadata
            self.refused(changed)
        for header in ({'application_id': True, 'user_version': 1},
                       {'application_id': -1, 'user_version': 1},
                       {'application_id': 0, 'user_version': 2**32},
                       {'application_id': 0, 'user_version': 1, 'extra': 2}):
            changed = copy.deepcopy(value)
            changed['formats'][manifest.PARTNER] = header
            self.refused(changed)
        changed = copy.deepcopy(value)
        changed['layout'], changed['origin'] = 'unsplit', None
        self.refused(changed)

    def test_witness_pair_requires_the_canonical_lock_with_valid_parents(self):
        value = sample()
        for name in (layout.ANCHOR, layout.AUTHORITY):
            value['files'][name] = copy.deepcopy(value['files'][manifest.HOST])
        self.refused(value)
        value['locks'][layout.MANAGED_LOCK] = [1, 7]
        self.assertEqual(self.decoded(value), value)

    def test_inventory_bound_uses_named_shared_constant(self):
        from unittest.mock import patch
        value = sample()
        value['directories'][layout.MANAGED] = [1, 4]
        with patch.object(layout, 'MAX_MANAGED_INVENTORY', 1):
            self.assertEqual(self.decoded(value), value)
            value['files'][layout.MANAGED + '/' + layout.REGISTRY] = copy.deepcopy(value['files'][manifest.HOST])
            self.refused(value)
        self.assertEqual(layout.MAX_MANAGED_INVENTORY, 4096 * 8 + 4)
