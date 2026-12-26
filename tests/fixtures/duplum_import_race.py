"""First-import lock handoff, with events rather than scheduler timing margins."""
import _frozen_importlib as bootstrap
import importlib
import sys
import threading
from unittest.mock import patch

source, name, attribute = sys.argv[1:4]
canonical_name = sys.argv[4] if len(sys.argv) > 4 else 'duplum.' + name
sys.path.insert(0, source)
loading, second_waiting, release = threading.Event(), threading.Event(), threading.Event()
original_enter = bootstrap._ModuleLockManager.__enter__
original_unlock = bootstrap._lock_unlock_module

def enter(manager):
    if manager._name == name and threading.current_thread().name == 'secondary':
        second_waiting.set()
    return original_enter(manager)

def unlock(module_name):
    if module_name == name and threading.current_thread().name == 'secondary':
        second_waiting.set()
    return original_unlock(module_name)

class Finder:
    def find_spec(self, fullname, path=None, target=None):
        if fullname == canonical_name:
            loading.set()
            if not release.wait(10):
                raise AssertionError('Primary import was not released')
        return None

results, errors = {}, []
def load(label):
    try:
        module = __import__(name)
        results[label] = module
        getattr(module, attribute)
    except BaseException as error:
        errors.append(error)

sys.meta_path.insert(0, Finder())
with patch.object(bootstrap._ModuleLockManager, '__enter__', enter), patch.object(bootstrap, '_lock_unlock_module', unlock):
    first = threading.Thread(target=load, args=('first',), name='primary')
    second = threading.Thread(target=load, args=('second',), name='secondary')
    first.start()
    try:
        assert loading.wait(10), 'Primary import did not reach implementation'
        second.start()
        assert second_waiting.wait(10), 'Secondary import did not wait on the old name'
    finally:
        release.set()
        first.join(10)
        if second.ident is not None: second.join(10)
assert not first.is_alive() and not second.is_alive(), 'Import threads did not finish'
assert not errors, repr(errors)
canonical = importlib.import_module(canonical_name)
assert importlib.import_module(name) is canonical
for module in results.values():
    assert getattr(module, attribute) is getattr(canonical, attribute)
    original = getattr(canonical, attribute)
    with patch.object(module, attribute, 'fictional'):
        assert getattr(canonical, attribute) == 'fictional', 'Race proxy did not forward a patch'
    assert getattr(canonical, attribute) is original
namespace = {}
exec('from ' + name + ' import ' + attribute, namespace)
assert namespace[attribute] is getattr(canonical, attribute)
