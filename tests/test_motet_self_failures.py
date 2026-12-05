"""Publication failure boundaries and competing owners use only fictional homes."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import shutil
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
import motet_self as writer
import motet_self_history as history
import officer_self
import private_storage as storage
import test_motet_self as fixtures


@contextmanager
def fictional_home():
    case = fixtures.WriterTests(methodName='runTest')
    case.setUp()
    try:
        yield case
    finally:
        case.doCleanups()


def folder_id(folder):
    info = folder.stat()
    return info.st_dev, info.st_ino


class DirectoryDurability:
    """Lose unflushed directory entries, including names created by a failed attempt.

    This models directory-entry durability, not a physical disk or file contents.
    Successful real file flushes still run. Held-folder identities keep staging
    renames from making the ledger depend on an obsolete pathname.
    """
    def __init__(self, home):
        self.home = home
        self.pending = set()
        self.events = []

    @contextmanager
    def track(self):
        original_mkdir = storage.NoLinkFolder.mkdir
        original_publish = storage.publish_no_replace
        original_replace = storage.replace_child
        original_sync = storage.NoLinkFolder.sync
        def mkdir(parent, name):
            result = original_mkdir(parent, name)
            self.pending.add((folder_id(parent), name))
            self.events.append(('mkdir', name))
            return result
        def publish(source, temporary, target, name):
            result = original_publish(source, temporary, target, name)
            self.pending.add((folder_id(target), name))
            self.events.append(('publish', name))
            return result
        def replace(source, temporary, target, name):
            result = original_replace(source, temporary, target, name)
            self.pending.add((folder_id(target), name))
            self.events.append(('replace', name))
            return result
        def sync(parent):
            result = original_sync(parent)
            identity = folder_id(parent)
            self.pending = {item for item in self.pending if item[0] != identity}
            self.events.append(('sync', identity))
            return result
        with patch.object(storage.NoLinkFolder, 'mkdir', mkdir), \
                patch.object(storage, 'publish_no_replace', publish), \
                patch.object(storage, 'replace_child', replace), \
                patch.object(storage.NoLinkFolder, 'sync', sync):
            yield

    def power_loss(self):
        by_identity = {}
        for path in (self.home, *self.home.rglob('*')):
            if path.is_dir() and not path.is_symlink():
                info = path.stat()
                by_identity[(info.st_dev, info.st_ino)] = path
        lost = []
        for identity, name in list(self.pending):
            parent = by_identity.get(identity)
            if parent is None:
                continue                 # A discarded staging tree is no longer visible.
            path = parent / name
            if path.exists():
                lost.append(path.relative_to(self.home).as_posix())
                if path.is_dir():
                    shutil.rmtree(path)
                else:
                    path.unlink()
        return lost


class PublicationFailureTests(unittest.TestCase):
    def load(self, case):
        return officer_self.load(home=str(case.home), release_root=str(case.release))

    def assert_safe_interruption(self, case, previous=None):
        snapshot = self.load(case)
        self.assertIn(snapshot.state, ('legacy', 'active', 'suspended'))
        if snapshot.state == 'active':
            self.assertEqual(snapshot.running_generation, previous)
        if previous is None:
            self.assertNotEqual(snapshot.state, 'active')

    def flush_failure(self, *, index, reuse):
        with fictional_home() as case:
            if reuse:
                case.install()
                plan = case.plan('repair', {'to': 1})
            else:
                plan = case.plan()
            sealed = [history.sha256(case.files[name]) + '.json' for name in sorted(case.files)]
            selected = (sealed + ['m2.json' if reuse else 'm1.json'])[index]
            original_publish = storage.publish_no_replace
            original_sync = storage.NoLinkFolder.sync
            armed, fired = [], []
            def publish(source, temporary, target, name):
                if armed:
                    self.fail('A later publication ran before the prior record was flushed')
                wanted = name == selected and Path(target.path).name in ('sealed', 'manifests')
                try:
                    result = original_publish(source, temporary, target, name)
                except FileExistsError:
                    if wanted:
                        armed.append(folder_id(target))
                    raise
                if wanted:
                    armed.append(folder_id(target))
                    if reuse and name.startswith('m'):
                        # A same-byte competing final record drives the manifest reuse branch.
                        raise FileExistsError('Fictional same-byte manifest already exists')
                return result
            def sync(parent):
                if armed and folder_id(parent) == armed[0]:
                    armed.clear()
                    fired.append(selected)
                    raise OSError('Fictional record directory flush failed')
                return original_sync(parent)
            with patch.object(storage, 'publish_no_replace', publish), \
                    patch.object(storage.NoLinkFolder, 'sync', sync):
                with self.assertRaises(history.SelfError):
                    case.confirm(plan)
            self.assertEqual(fired, [selected])
            self.assert_safe_interruption(case, 1 if reuse else None)
            if reuse:
                self.assertEqual(case.activation()['generation'], 1)
            else:
                self.assertFalse((case.live / writer.CHECKPOINT).exists())

    def test_failure_after_each_fresh_sealed_and_manifest_publication(self):
        for index in range(len(fixtures.FILES) + 1):
            with self.subTest(record=index):
                self.flush_failure(index=index, reuse=False)

    def test_failure_before_flush_on_each_sealed_and_manifest_reuse(self):
        for index in range(len(fixtures.FILES) + 1):
            with self.subTest(record=index):
                self.flush_failure(index=index, reuse=True)

    def test_each_reused_final_record_inode_is_flushed_before_checkpoint_publication(self):
        for index in range(len(fixtures.FILES) + 1):
            with self.subTest(record=index), fictional_home() as case:
                case.install()
                plan = case.plan('repair', {'to': 1})
                checkpoint = (case.live / writer.CHECKPOINT).read_bytes()
                sealed = [history.sha256(case.files[name]) + '.json' for name in sorted(case.files)]
                selected = (sealed + ['m2.json'])[index]
                final = case.root / '.history' / ('manifests' if selected == 'm2.json' else 'sealed') / selected
                target_identity = []
                if final.exists():
                    info = final.stat()
                    target_identity.append((info.st_dev, info.st_ino))
                original_publish = storage.publish_no_replace
                original_sync_file = storage.sync_file
                synced_existing = []
                def publish(source, temporary, target, name):
                    result = original_publish(source, temporary, target, name)
                    if name == selected and selected == 'm2.json':
                        # Simulate a same-byte final record appearing at publication.
                        info = (Path(target.path) / name).stat()
                        target_identity.append((info.st_dev, info.st_ino))
                        raise FileExistsError('Fictional same-byte manifest already exists')
                    return result
                def sync_file(descriptor):
                    info = os.fstat(descriptor)
                    if target_identity and (info.st_dev, info.st_ino) == target_identity[0]:
                        synced_existing.append(selected)
                        raise OSError('Fictional existing final inode flush failed')
                    return original_sync_file(descriptor)
                with patch.object(storage, 'publish_no_replace', publish), \
                        patch.object(storage, 'sync_file', sync_file):
                    with self.assertRaises(history.SelfError) as error:
                        case.confirm(plan)
                self.assertEqual(synced_existing, [selected])
                if selected == 'm2.json':
                    self.assertIn('repair --to 2', str(error.exception))
                self.assertEqual((case.live / writer.CHECKPOINT).read_bytes(), checkpoint)
                self.assert_safe_interruption(case, previous=1)

    def test_each_sealed_and_manifest_temporary_inode_is_flushed_before_rename(self):
        for existing in (False, True):
            for selected_index in range(len(fixtures.FILES) + 1):
                with self.subTest(existing=existing, record=selected_index), fictional_home() as case:
                    if existing:
                        case.install()
                        plan = case.plan('repair', {'to': 1})
                        checkpoint = (case.live / writer.CHECKPOINT).read_bytes()
                    else:
                        plan = case.plan()
                        checkpoint = None
                    original_create = storage.create_temp
                    original_sync = storage.sync_file
                    original_publish = storage.publish_no_replace
                    records, target, fired = [], [], []
                    def create_temp(parent, prefix):
                        descriptor, name = original_create(parent, prefix)
                        if prefix in ('.motet-sealed-', '.motet-manifest-'):
                            records.append(prefix)
                            if len(records) - 1 == selected_index:
                                info = os.fstat(descriptor)
                                target.append(((info.st_dev, info.st_ino), name))
                        return descriptor, name
                    def sync_file(descriptor):
                        info = os.fstat(descriptor)
                        if target and (info.st_dev, info.st_ino) == target[0][0]:
                            fired.append(target[0][1])
                            raise OSError('Fictional temporary inode flush failed')
                        return original_sync(descriptor)
                    def publish(source, temporary, parent, final):
                        if target and temporary == target[0][1]:
                            self.fail('A temporary record was renamed without a successful inode flush')
                        return original_publish(source, temporary, parent, final)
                    with patch.object(storage, 'create_temp', create_temp), \
                            patch.object(storage, 'sync_file', sync_file), \
                            patch.object(storage, 'publish_no_replace', publish):
                        with self.assertRaises(history.SelfError):
                            case.confirm(plan)
                    self.assertEqual(len(target), 1)
                    self.assertEqual(fired, [target[0][1]])
                    self.assert_safe_interruption(case, previous=1 if existing else None)
                    if existing:
                        self.assertEqual((case.live / writer.CHECKPOINT).read_bytes(), checkpoint)
                    else:
                        self.assertFalse((case.live / writer.CHECKPOINT).exists())

    def test_interruption_after_temp_write_before_publish_never_activates_partial_text(self):
        for prefix in ('.motet-sealed-', '.motet-manifest-'):
            with self.subTest(prefix=prefix), fictional_home() as case:
                original = storage.publish_no_replace
                seen = []
                def interrupt(source, temporary, target, name):
                    if temporary.startswith(prefix):
                        raw = (Path(source.path) / temporary).read_bytes()
                        self.assertTrue(raw.endswith(b'\n'))
                        self.assertIsInstance(json.loads(raw), dict)
                        seen.append(name)
                        raise OSError('Fictional interruption after flushed temporary write')
                    return original(source, temporary, target, name)
                with patch.object(storage, 'publish_no_replace', interrupt):
                    with self.assertRaises(history.SelfError):
                        case.confirm(case.plan())
                self.assertEqual(len(seen), 1)
                self.assert_safe_interruption(case)
                result = case.install()
                self.assertTrue(result.durable)
                self.assertEqual(self.load(case).running_generation, result.generation)

    def test_mkdir_and_fresh_tree_interruptions_then_durable_retry_survive_entry_loss(self):
        for name in ('.live-room', '.history', 'sealed', 'manifests', 'motet-self'):
            with self.subTest(entry=name), fictional_home() as case:
                ledger = DirectoryDurability(case.home)
                with ledger.track():
                    original_mkdir = storage.NoLinkFolder.mkdir
                    original_publish = storage.publish_no_replace
                    fired = []
                    def mkdir(parent, child):
                        result = original_mkdir(parent, child)
                        if child == name and not fired:
                            fired.append(child)
                            raise OSError('Fictional crash between mkdir and parent flush')
                        return result
                    def publish(source, temporary, target, child):
                        result = original_publish(source, temporary, target, child)
                        if child == name and name == 'motet-self' and not fired:
                            fired.append(child)
                            raise OSError('Fictional crash between fresh-tree rename and parent flush')
                        return result
                    with patch.object(storage.NoLinkFolder, 'mkdir', mkdir), \
                            patch.object(storage, 'publish_no_replace', publish):
                        with self.assertRaises(history.SelfError):
                            case.confirm(case.plan())
                    self.assertEqual(fired, [name])
                    if name == 'motet-self':
                        retry = case.plan('repair', {'to': 1})
                    else:
                        retry = case.plan()
                    self.assertEqual(retry.refusals, [])
                    result = case.confirm(retry)
                    self.assertTrue(result.durable)
                self.assertEqual(ledger.power_loss(), [])
                snapshot = self.load(case)
                self.assertEqual((snapshot.state, snapshot.running_generation), ('active', result.generation))
                self.assertEqual(case.activation()['generation'], result.generation)

    def test_two_first_installs_have_one_lock_winner_without_a_second_publication(self):
        with fictional_home() as case:
            first, second = case.plan(), case.plan()
            original = writer._preview
            contender, entered = [], []
            def during_first(*args, **kwargs):
                self.assertEqual(entered, [], 'The competing confirmation bypassed the real lock')
                entered.append(True)
                before = case.tree()
                with self.assertRaisesRegex(history.SelfError, 'Another self-file command') as caught:
                    case.confirm(second)
                contender.append(str(caught.exception))
                self.assertEqual(case.tree(), before)
                return original(*args, **kwargs)
            with patch.object(writer, '_preview', during_first):
                result = case.confirm(first)
            self.assertEqual(len(contender), 1)
            self.assertTrue(result.durable)
            self.assertEqual(result.generation, 1)
            self.assertEqual([p.name for p in (case.root / '.history' / 'manifests').iterdir()], ['m1.json'])

    def test_install_and_activate_contend_on_the_same_outer_lock(self):
        with fictional_home() as case:
            case.install()
            refresh = case.plan()
            activate = case.plan('activate', {'changes': {'RULES.md': 1}})
            original = writer._preview
            contender, entered = [], []
            def during_install(*args, **kwargs):
                self.assertEqual(entered, [], 'The competing confirmation bypassed the real lock')
                entered.append(True)
                before = case.tree()
                with self.assertRaisesRegex(history.SelfError, 'Another self-file command') as caught:
                    case.confirm(activate)
                contender.append(str(caught.exception))
                self.assertEqual(case.tree(), before)
                return original(*args, **kwargs)
            with patch.object(writer, '_preview', during_install):
                result = case.confirm(refresh)
            self.assertEqual(len(contender), 1)
            self.assertEqual(result.generation, 2)
            self.assertFalse(case.manifest(3).exists())

    def editor_operation(self, case, operation):
        case.install()
        if operation == 'install':
            case.refresh()
            return case.plan()
        if operation == 'activate':
            case.edit('RULES.md', 'Fictional scanned selected rules.\n')
            case.scan()
            return case.plan('activate', {'changes': {'RULES.md': 2}})
        case.edit('RULES.md', 'Fictional existing unscanned owner draft.\n')
        return case.plan('repair', {'to': 1})

    def owner_edit(self, case):
        path = case.root / 'RULES.md'
        raw = b'Fictional owner text written during confirmation.\r\n'
        path.write_bytes(raw)
        timestamp = 1_700_000_000_123_456_700
        os.utime(path, ns=(timestamp, timestamp))
        return raw, path.stat().st_mtime_ns

    def test_editor_before_consent_rebuild_invalidates_install_activate_and_repair(self):
        for operation in ('install', 'activate', 'repair'):
            with self.subTest(operation=operation), fictional_home() as case:
                plan = self.editor_operation(case, operation)
                checkpoint = (case.live / writer.CHECKPOINT).read_bytes()
                original = writer._preview
                edited = []
                def before_rebuild(*args, **kwargs):
                    edited.append(self.owner_edit(case))
                    return original(*args, **kwargs)
                with patch.object(writer, '_preview', before_rebuild):
                    with self.assertRaises(history.SelfError):
                        case.confirm(plan)
                self.assertEqual(len(edited), 1)
                path = case.root / 'RULES.md'
                self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), edited[0])
                self.assertEqual((case.live / writer.CHECKPOINT).read_bytes(), checkpoint)
                self.assertFalse(case.manifest(2).exists())

    def test_editor_after_consent_rebuild_keeps_its_bytes_and_time_during_all_operations(self):
        for operation in ('install', 'activate', 'repair'):
            with self.subTest(operation=operation), fictional_home() as case:
                plan = self.editor_operation(case, operation)
                original = writer._preview
                edited = []
                def after_rebuild(*args, **kwargs):
                    result = original(*args, **kwargs)
                    edited.append(self.owner_edit(case))
                    return result
                with patch.object(writer, '_preview', after_rebuild):
                    result = case.confirm(plan)
                self.assertTrue(result.durable)
                self.assertEqual(len(edited), 1)
                path = case.root / 'RULES.md'
                self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), edited[0])
                selected = next(item['sha256'] for item in plan.roster if item['name'] == 'RULES.md')
                manifest = json.loads(case.manifest(result.generation).read_bytes())
                self.assertEqual(next(item['sha256'] for item in manifest['roster'] if item['name'] == 'RULES.md'), selected)
                self.assertNotEqual(history.digest(edited[0][0]), selected)
                snapshot = self.load(case)
                self.assertEqual((snapshot.state, snapshot.running_generation), ('active', result.generation))

    def test_fresh_install_never_replaces_an_editor_created_self_folder(self):
        with fictional_home() as case:
            plan = case.plan()
            original = storage.publish_no_replace
            edited = []
            def editor_before_final_publish(source, temporary, target, name):
                if name == 'motet-self':
                    case.root.mkdir(mode=0o700)
                    path = case.root / 'RULES.md'
                    descriptor = storage.create_private_file(str(path))
                    os.close(descriptor)
                    edited.append(self.owner_edit(case))
                return original(source, temporary, target, name)
            with patch.object(storage, 'publish_no_replace', editor_before_final_publish):
                with self.assertRaises(history.SelfError):
                    case.confirm(plan)
            self.assertEqual(len(edited), 1)
            path = case.root / 'RULES.md'
            self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), edited[0])
            self.assertFalse((case.live / writer.CHECKPOINT).exists())
            self.assert_safe_interruption(case)


if __name__ == '__main__':
    unittest.main()
