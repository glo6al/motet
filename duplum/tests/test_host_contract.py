"""Check the bridge's declared dependencies without importing its host."""
import ast
from pathlib import Path
import re
import unittest

from duplum.host import HOST_CALLS, HOST_MEMBERS, SERVICE_MEMBERS


PACKAGE = Path(__file__).resolve().parents[1] / 'src' / 'duplum'
_HOST_TABLE = re.compile(
    r'\b(?:from|join|update|into|table(?:\s+if\s+(?:not\s+)?exists)?)\s+'
    r'["`\[]?(controls|expired_controls|request_fulfillments|asks|'
    r'claude_mod_\w*|owner_attachment_\w*|motet_\w*)\b', re.I)


def _store(node):
    return (isinstance(node, ast.Name) and node.id == 'store' or
            isinstance(node, ast.Attribute) and node.attr == 'store' and
            isinstance(node.value, ast.Name) and node.value.id == 'self')


def _service(node):
    if isinstance(node, ast.Attribute) and _store(node.value):
        return node.attr if node.attr in SERVICE_MEMBERS else None
    if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and
            node.func.id == 'getattr' and len(node.args) >= 2 and
            _store(node.args[0]) and isinstance(node.args[1], ast.Constant)):
        name = node.args[1].value
        return name if name in SERVICE_MEMBERS else None
    return None


def check_host_contract(source, *, forbid_host_sql=True):
    """Return line/reason pairs. This catches accidental dependencies, not evasion."""
    tree = ast.parse(source)
    parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
    failures = []
    allowed = set(HOST_MEMBERS) | set(HOST_CALLS)
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and _store(node.value):
            if node.attr not in allowed:
                failures.append((node.lineno, 'unlisted store member: ' + node.attr))
            if not isinstance(node.ctx, ast.Load):
                failures.append((node.lineno, 'store member write: ' + node.attr))
        if isinstance(node, ast.Attribute) and _service(node.value):
            service = _service(node.value)
            if node.attr not in SERVICE_MEMBERS[service]:
                failures.append((node.lineno, 'unlisted service member: ' + service + '.' + node.attr))
            if not isinstance(node.ctx, ast.Load):
                failures.append((node.lineno, 'service member write: ' + service + '.' + node.attr))
            parent = parents.get(node)
            if not isinstance(parent, ast.Call) or parent.func is not node:
                failures.append((node.lineno, 'service member escapes named call'))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            if node.func.id in ('getattr', 'hasattr', 'setattr', 'delattr') and node.args:
                target = node.args[0]
                service = _service(target)
                if _store(target) or service:
                    name = node.args[1] if len(node.args) > 1 else None
                    names = SERVICE_MEMBERS[service] if service else allowed
                    if (node.func.id in ('setattr', 'delattr') or
                            not isinstance(name, ast.Constant) or name.value not in names):
                        failures.append((node.lineno, 'unlisted or writable dynamic member'))
        # Keep only the existing constructor binding; neither the host object nor
        # one of its adapters may acquire another name that escapes this check.
        if isinstance(node, (ast.Assign, ast.AnnAssign, ast.NamedExpr)):
            value = node.value
            if _store(value) or _service(value):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                constructor_binding = (_store(value) and isinstance(value, ast.Name) and
                                       len(targets) == 1 and _store(targets[0]) and
                                       isinstance(targets[0], ast.Attribute))
                if not constructor_binding:
                    failures.append((node.lineno, 'store or service alias'))
        if _service(node):
            parent = parents.get(node)
            # Allowed adapter uses are direct member access or getattr/hasattr;
            # passing the entire adapter elsewhere hides its later reads.
            if isinstance(parent, ast.Call) and node in parent.args:
                if not isinstance(parent.func, ast.Name) or parent.func.id not in ('getattr', 'hasattr'):
                    failures.append((node.lineno, 'service escapes named calls'))
        if (forbid_host_sql and isinstance(node, ast.Constant) and
                isinstance(node.value, str) and _HOST_TABLE.search(node.value)):
            failures.append((node.lineno, 'host-owned SQL table'))
    return failures


class HostContractTests(unittest.TestCase):
    def test_package_reads_only_declared_host_members(self):
        failures = []
        for path in sorted(PACKAGE.rglob('*.py')):
            failures.extend((str(path.relative_to(PACKAGE)), line, reason)
                            for line, reason in check_host_contract(path.read_text(encoding='utf-8')))
        self.assertEqual(failures, [])

    def test_each_forbidden_dependency_is_detected(self):
        samples = {
            'member': 'store.owner_key',
            'service': 'self.store.mods.maintain()',
            'write': 'store.available = True',
            'delete': 'del self.store.available',
            'dynamic': 'getattr(store, name)',
            'dynamic service': 'getattr(self.store.mods, name)',
            'wrapped service': 'getattr(store, "mods").maintain()',
            'nested dynamic service': 'getattr(getattr(store, "mods"), name)',
            'dynamic write': 'setattr(store, "available", True)',
            'alias': 'other = store',
            'service alias': 'other = self.store.mods',
            'service escape': 'other(self.store.mods)',
            'service method alias': 'other = self.store.mods.get',
            'service traversal': 'self.store.mods.get.__globals__',
            'controls SQL': 'db.execute("SELECT data FROM controls")',
            'enrollment SQL': 'db.execute("SELECT id FROM claude_mod_enrollments WHERE active=1")',
        }
        for name, sample in samples.items():
            with self.subTest(name=name):
                self.assertTrue(check_host_contract(sample), sample)

    def test_valid_reads_and_constructor_binding_are_allowed(self):
        source = '''
class Bridge:
    def __init__(self, store):
        self.store = store
    def read(self):
        with self.store.lock:
            self.store.db.execute("SELECT data FROM transports")
            return self.store.mods.get("entry")
def read(store):
    db = store.db
    return getattr(store, "_peer_progress_clock", None)
'''
        self.assertEqual(check_host_contract(source), [])

    def test_original_host_sql_reads_fail_only_when_sql_guard_is_enabled(self):
        # These are the exact two host-table statements removed in wave 2.
        source = """
controls = [json.loads(raw) for (raw,) in self.store.db.execute('SELECT data FROM controls')]
active = self.store.db.execute('SELECT id FROM claude_mod_enrollments WHERE agent=? AND active=1', (agent_id,)).fetchone()
"""
        self.assertEqual(check_host_contract(source, forbid_host_sql=False), [])
        self.assertEqual(check_host_contract(source), [
            (2, 'host-owned SQL table'), (3, 'host-owned SQL table')])

    def test_wave_one_sql_allowance_does_not_disable_member_checks(self):
        self.assertEqual(check_host_contract('db.execute("SELECT data FROM controls")',
                                            forbid_host_sql=False), [])
        self.assertTrue(check_host_contract('store.owner_key', forbid_host_sql=False))


if __name__ == '__main__':
    unittest.main()
