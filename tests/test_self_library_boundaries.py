"""Library boundaries against fictional releases, private homes and side copies."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import motet_self as writer
import motet_self_history as history
import officer_self
import private_storage as storage
from test_motet_self_failures import fictional_home


@contextmanager
def approved():
    yield True


class LibraryBoundaryTests(unittest.TestCase):
    def exports(self, case):
        """Owner-edited completed and partial copies are never working inputs."""
        copies = case.root / '.history' / 'sync'
        with storage.open_folder(str(case.root / '.history'), private=True, writable=True) as hist:
            hist.mkdir('sync')
            with hist.folder('sync', private=True, writable=True) as sync:
                for suffix in ('1', '1-2'):
                    sync.mkdir(suffix)
                    with sync.folder(suffix, private=True, writable=True) as output:
                        output.mkdir('skills')
        for suffix in ('1', '1-2'):
            output = copies / suffix
            for name, raw in (
                    ('RULES.md', b'Fictional owner edit of a side copy.\n'),
                    ('skills/extra-card.md', b'Name: Extra card\nUse when: A fictional copy is read.\nTools: room_snapshot\n\nRead the copied stage.\n'),
                    ('owner-copy', b'Fictional partial export remains here.\n')):
                fd = storage.create_private_file(str(output / name))
                with os.fdopen(fd, 'wb') as stream:
                    stream.write(raw)
        return copies

    def copy_bytes(self, copies):
        return {str(path.relative_to(copies)): path.read_bytes()
                for path in copies.rglob('*') if path.is_file()}

    def runtime(self, case):
        snapshot = officer_self.load(home=str(case.home), release_root=str(case.release))
        self.assertEqual(snapshot.state, 'active', snapshot.reason)
        return officer_self.Runtime(snapshot)

    def test_scan_ignores_sync_copies_and_creates_no_side_copy_versions(self):
        with fictional_home() as case:
            case.install()
            copies = self.exports(case)
            before = case.tree()
            self.assertEqual(case.scan(), [(name, 'unchanged') for name in sorted(case.files)])
            self.assertEqual(case.tree(), before)
            self.assertEqual(len(history.load_history(str(case.root), 'RULES.md')), 1)
            self.assertFalse((case.root / '.history' / 'skills' / 'extra-card.md').exists())
            self.assertEqual(len(self.copy_bytes(copies)), 6)

    def test_install_refresh_roster_and_preview_ignore_sync_copies(self):
        with fictional_home() as case:
            case.install()
            case.refresh()
            clean = case.plan()
            self.assertEqual(clean.refusals, [])
            copies = self.exports(case)
            copied = self.copy_bytes(copies)
            plan = case.plan()
            self.assertEqual(plan.to_dict(), clean.to_dict())
            self.assertEqual({item['name'] for item in plan.roster}, set(case.files))
            self.assertEqual(set(plan.working), set(case.files))
            result = case.confirm(plan)
            manifest = json.loads(case.manifest(result.generation).read_bytes())
            self.assertEqual({item['name'] for item in manifest['roster']}, set(case.files))
            self.assertEqual(self.copy_bytes(copies), copied)
            self.assertFalse((case.root / 'skills' / 'extra-card.md').exists())
            self.assertEqual((case.root / 'RULES.md').read_bytes(), b'Fictional rules.\n')

    def test_owner_apply_cannot_change_an_active_card_tools(self):
        with fictional_home() as case:
            case.install()
            runtime = self.runtime(case)
            name = 'skills/shift-report.md'
            changed = runtime.snapshot.texts[name].replace('Tools: room_snapshot', 'Tools: evidence_query')
            self.assertNotEqual(changed, runtime.snapshot.texts[name])
            before = case.tree()
            with self.assertRaisesRegex(history.SelfError, 'tools cannot change'):
                writer.self_change('apply', {name: changed}, base=runtime.snapshot, runtime=runtime,
                                   request_id='fictional-apply-request', op_id='fictional-apply-operation',
                                   card_id='fictional-card', authorize=approved,
                                   home=str(case.home), release_root=str(case.release))
            self.assertEqual(case.tree(), before)
            self.assertEqual(runtime.snapshot.running_generation, 1)
            self.assertEqual(runtime.snapshot.texts[name], case.files[name])
            self.assertFalse(case.manifest(2).exists())

    def test_install_refresh_publishes_exact_new_ownership_record(self):
        with fictional_home() as case:
            case.install()
            old_path = case.root / '.history' / 'changes' / 'o1.json'
            old = old_path.read_bytes()
            self.assertEqual(json.loads(old),
                             {'schema': 1, 'generation': 1, 'owned': dict.fromkeys(case.files)})
            case.refresh()
            plan = case.plan()
            self.assertEqual(plan.refusals, [])
            result = case.confirm(plan)
            self.assertEqual(result.generation, 2)
            record = case.root / '.history' / 'changes' / 'o2.json'
            self.assertEqual(json.loads(record.read_bytes()),
                             {'schema': 1, 'generation': 2, 'owned': dict.fromkeys(case.files)})
            self.assertEqual(old_path.read_bytes(), old)
            self.assertEqual(self.runtime(case).snapshot.owned, dict.fromkeys(case.files))


if __name__ == '__main__':
    unittest.main()
