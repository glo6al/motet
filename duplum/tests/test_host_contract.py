"""Check the bridge's declared dependencies without importing its host."""
import ast
from pathlib import Path
import re
import unittest

from duplum.host import HOST_CALLS, HOST_MEMBERS, SERVICE_MEMBERS


PACKAGE = Path(__file__).resolve().parents[1] / 'src' / 'duplum'
_HOST_NAME = (r'(?:controls|expired_controls|request_fulfillments|asks|'
              r'claude_mod_\w*|owner_attachment_\w*|motet_\w*)')
_HOST_TABLE = re.compile(
    r'(?:\b(?:from|join|on|update(?:\s+or\s+\w+)?|into|table(?:\s+if\s+(?:not\s+)?exists)?)\s+'
    r'|[.,(]\s*)["`\[]?' + _HOST_NAME + r'\b', re.I)
_HOST_TABLE_NAME = re.compile(r'\s*' + _HOST_NAME + r'\s*', re.I)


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
    constructor_references = set()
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
        # Permit the constructor's existing binding, including the tuple form.
        # Every other assignment must preserve the host reference and its name.
        if isinstance(node, (ast.Assign, ast.AnnAssign, ast.NamedExpr)):
            owner = parents.get(node)
            while owner is not None and not isinstance(owner, (ast.FunctionDef, ast.AsyncFunctionDef)):
                owner = parents.get(owner)
            constructor = owner is not None and owner.name == '__init__'
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            def check_binding(target, value):
                if (isinstance(target, (ast.Tuple, ast.List)) and
                        isinstance(value, (ast.Tuple, ast.List)) and
                        len(target.elts) == len(value.elts)):
                    for left, right in zip(target.elts, value.elts):
                        check_binding(left, right)
                    return
                permitted = (constructor and isinstance(target, ast.Attribute) and
                             _store(target) and isinstance(value, ast.Name) and value.id == 'store')
                if permitted:
                    constructor_references.add(id(value))
                    return
                if any(_store(part) for part in ast.walk(target)):
                    failures.append((node.lineno, 'store reference write'))
                if _store(value) or _service(value):
                    failures.append((node.lineno, 'store or service alias'))
                elif isinstance(value, (ast.Tuple, ast.List)):
                    if any(_store(part) or _service(part) for part in value.elts):
                        failures.append((node.lineno, 'store or service alias'))
            for target in targets:
                check_binding(target, node.value)
        if _store(node) and isinstance(node.ctx, ast.Load):
            parent = parents.get(node)
            member = isinstance(parent, ast.Attribute) and parent.value is node
            positional = isinstance(parent, ast.Call) and node in parent.args
            if not (member or positional or id(node) in constructor_references):
                failures.append((node.lineno, 'store escapes named reference'))
        if isinstance(node, (ast.Delete, ast.AugAssign)):
            targets = node.targets if isinstance(node, ast.Delete) else [node.target]
            if any(_store(part) for target in targets for part in ast.walk(target)):
                failures.append((node.lineno, 'store reference write'))
        # A dynamically selected service method must also be called directly,
        # rather than saved or traversed through an unchecked name.
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and
                node.func.id == 'getattr' and node.args and _service(node.args[0])):
            parent = parents.get(node)
            if not isinstance(parent, ast.Call) or parent.func is not node:
                failures.append((node.lineno, 'dynamic service member escapes named call'))
        if _service(node):
            parent = parents.get(node)
            # A whole service may only lead straight to a named call or be the
            # first argument of getattr/hasattr. All other uses let it escape.
            direct_member = (isinstance(parent, ast.Attribute) and parent.value is node
                             and isinstance(parents.get(parent), ast.Call)
                             and parents[parent].func is parent)
            lookup = (isinstance(parent, ast.Call) and isinstance(parent.func, ast.Name)
                      and parent.func.id in ('getattr', 'hasattr')
                      and bool(parent.args) and parent.args[0] is node)
            if not (direct_member or lookup):
                failures.append((node.lineno, 'service escapes named calls'))
        if (forbid_host_sql and isinstance(node, ast.Constant) and
                isinstance(node.value, str) and
                (_HOST_TABLE.search(node.value) or _HOST_TABLE_NAME.fullmatch(node.value))):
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
            'tuple alias': 'other, row = store, row',
            'tuple self alias': 'other, row = self.store, row',
            'store rebinding': 'store = another_store',
            'store return': 'def host(self):\n    return self.store',
            'store keyword': 'helper(host=self.store)',
            'store lambda': 'getter = lambda: store',
            'store container': '[store]',
            'store loop': 'for host in (store,):\n    host.mods.maintain()',
            'store deletion': 'del self.store',
            'store augmented assignment': 'store += another_store',
            'self store rebinding': 'self.store = another_store',
            'tuple rebinding': 'self.store, self.directory = another_store, directory',
            'dynamic method alias': 'other = getattr(self.store.mods, "get")',
            'dynamic method traversal': 'getattr(self.store.mods, "get").__globals__',
            'service alias': 'other = self.store.mods',
            'service escape': 'other(self.store.mods)',
            'service keyword': 'helper(mods=store.mods)',
            'service return': 'def mods(self):\n    return self.store.mods',
            'service tuple': '(store.mods,)',
            'service list': '[store.mods][0].maintain()',
            'service loop': 'for m in (store.mods,):\n    m.maintain()',
            'service lambda': 'getter = lambda: store.mods',
            'service context': 'with store.mods as m:\n    m.maintain()',
            'service comparison': 'store.mods is None',
            'service method alias': 'other = self.store.mods.get',
            'service traversal': 'self.store.mods.get.__globals__',
            'controls SQL': 'db.execute("SELECT data FROM controls")',
            'enrollment SQL': 'db.execute("SELECT id FROM claude_mod_enrollments WHERE active=1")',
            'SQL addition': 'db.execute("SELECT data FROM " + "controls")',
            'SQL format': 'db.execute("SELECT data FROM {}".format("controls"))',
            'SQL interpolation': 'table = "controls"\ndb.execute(f"SELECT data FROM {table}")',
            'SQL qualified': 'db.execute("SELECT data FROM main.controls")',
            'SQL comma join': 'db.execute("SELECT p.id FROM peer_requests p, controls c")',
            'SQL table literal': 'table = "controls"',
            'SQL index on': 'db.execute("CREATE INDEX i ON controls(id)")',
            'SQL trigger on': 'db.execute("CREATE TRIGGER t AFTER INSERT ON controls BEGIN SELECT 1; END")',
            'SQL update ignore': 'db.execute("UPDATE OR IGNORE controls SET data=?")',
            'SQL update replace': 'db.execute("UPDATE OR REPLACE controls SET data=?")',
            'SQL pragma': 'db.execute("PRAGMA table_info(controls)")',
        }
        for name, sample in samples.items():
            with self.subTest(name=name):
                self.assertTrue(check_host_contract(sample), sample)

    def test_valid_reads_and_constructor_binding_are_allowed(self):
        source = '''
class Bridge:
    def __init__(self, store):
        self.store = store
        self.store, self.directory = store, None
    def read(self):
        with self.store.lock:
            self.store.db.execute("SELECT data FROM transports")
            getattr(self.store.mods, "get")("entry")
            return self.store.mods.get("entry")
def read(store):
    db = store.db
    hasattr(store.mods, "get")
    helper(store)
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
