"""The mixed legacy module keeps host entries and live bridge patch routes."""
from contextlib import contextmanager
import inspect
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
import peer_admin as legacy
import peer_bridge
from duplum import owner_api
import test_owner_api_reads as fixtures


@contextmanager
def store_fixture():
    case = fixtures.OwnerReadTests('runTest')
    case.setUp()
    try:
        yield case.store
    finally:
        try:
            case.tearDown()
        finally:
            case.doCleanups()


class OwnerMoveTests(unittest.TestCase):
    def test_moved_objects_are_identical_through_legacy_imports_and_star_import(self):
        namespace = {}
        exec('from peer_admin import *', namespace)
        moved = []
        for name, value in vars(owner_api).items():
            if ((inspect.isfunction(value) or inspect.isclass(value))
                    and value.__module__ == owner_api.__name__):
                moved.append(name)
                self.assertIs(getattr(legacy, name), value)
                self.assertIn(name, dir(legacy))
                if not name.startswith('_'):
                    self.assertIs(namespace[name], value)
        self.assertTrue(moved)
        self.assertIs(legacy._preparations, owner_api._preparations)
        for name in ('held', 'waiting', 'open_waiting', 'handle_http', 'release_overdue'):
            self.assertTrue(callable(getattr(legacy, name)))
            self.assertIs(namespace[name], getattr(legacy, name))

    def test_old_owner_patches_reach_the_real_capacity_caller_and_restore_canonical_names(self):
        with store_fixture() as store, peer_bridge.transaction(store.db, store.lock):
            calls = []
            held, release = owner_api.held_acceptance, owner_api.release_eligible
            with patch.object(legacy, 'held_acceptance', side_effect=lambda *args: calls.append('held') or 42), \
                    patch.object(legacy, 'release_eligible', side_effect=lambda *args: calls.append('release') or True):
                store.shared._recipient_capacity('fictional-id', 'c:11111111-1111-4111-8111-111111111111', 'uncertain')
                self.assertEqual(calls, ['held'])
            self.assertIs(owner_api.held_acceptance, held)
            self.assertIs(owner_api.release_eligible, release)
            calls.clear()
            with patch('peer_admin.held_acceptance', side_effect=lambda *args: calls.append('held')), \
                    patch('peer_admin.release_eligible', side_effect=lambda *args: calls.append('release') or True):
                store.shared._recipient_capacity('fictional-id', 'c:11111111-1111-4111-8111-111111111111', 'uncertain')
                self.assertEqual(calls, ['held', 'release'])
            self.assertIs(owner_api.held_acceptance, held)
            self.assertIs(owner_api.release_eligible, release)

    def test_deleting_and_restoring_a_moved_name_keeps_its_canonical_patch_route(self):
        with store_fixture() as store:
            original = owner_api.held_acceptance
            try:
                del legacy.held_acceptance
                self.assertFalse(hasattr(owner_api, 'held_acceptance'))
                self.assertFalse(hasattr(legacy, 'held_acceptance'))
                with self.assertRaises(AttributeError):
                    store.shared._held_acceptance('fictional-id')
            finally:
                legacy.held_acceptance = original
            self.assertIs(owner_api.held_acceptance, original)
            self.assertIsNone(store.shared._held_acceptance('fictional-id'))

    def test_concurrent_first_imports_preserve_old_and_canonical_objects(self):
        program = r'''
import importlib,sys,threading
from pathlib import Path
root=Path.cwd()
sys.path[:0]=[str(root/'src'),str(root/'duplum'/'src')]
barrier=threading.Barrier(2)
errors=[]
def load(name):
    try:
        barrier.wait(timeout=10)
        importlib.import_module(name)
    except BaseException as error:
        errors.append(error)
threads=[threading.Thread(target=load,args=(name,)) for name in sys.argv[1:]]
for thread in threads:thread.start()
for thread in threads:thread.join(timeout=10)
assert not any(thread.is_alive() for thread in threads), 'first import did not finish'
assert not errors, errors
old=importlib.import_module('peer_admin')
new=importlib.import_module('duplum.owner_api')
assert old.prepare_open is new.prepare_open
assert old.ReadUnavailable is new.ReadUnavailable
assert old._preparations is new._preparations
assert callable(old.handle_http)
'''
        for names in (('peer_admin', 'duplum.owner_api'), ('duplum.owner_api', 'peer_admin'),
                      ('duplum.peer_bridge', 'peer_admin'), ('peer_admin', 'duplum.peer_bridge')):
            with self.subTest(imports=names):
                result = subprocess.run([sys.executable, '-c', program, *names], cwd=ROOT,
                                        capture_output=True, text=True, timeout=30)
                self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == '__main__':
    unittest.main()
