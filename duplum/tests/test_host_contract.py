"""Check the bridge's declared dependencies without importing its host."""
import ast
from functools import lru_cache
from pathlib import Path
import re
import unittest

from duplum.host import ADAPTER_MEMBERS, HOST_CALLS, HOST_MEMBERS, SERVICE_MEMBERS


PACKAGE = Path(__file__).resolve().parents[1] / 'src' / 'duplum'
# Only these declared scalar fields may be read as values rather than called.
SERVICE_VALUE_MEMBERS = frozenset({('requests', 'mode')})
_HOST_NAME = (r'(?:controls|expired_controls|request_fulfillments|asks|'
              r'claude_mod_\w*|owner_attachment_\w*|motet_\w*)')
_HOST_TABLE = re.compile(
    r'(?:\b(?:from|join|on|update(?:\s+or\s+\w+)?|into|table(?:\s+if\s+(?:not\s+)?exists)?)\s+'
    r'|[.,(]\s*)["`\[]?' + _HOST_NAME + r'\b', re.I)
_HOST_TABLE_NAME = re.compile(r'\s*' + _HOST_NAME + r'\s*', re.I)
_CLAUDE_TABLES = frozenset({'claude_mod_pairs', 'claude_mod_enrollments', 'claude_mod_decisions',
                          'claude_mod_decision_counter', 'claude_mod_reservations',
                          'claude_mod_setup_codes', 'claude_mod_grants'})
_CLAUDE_TABLE = re.compile(r'\b(?:' + '|'.join(sorted(_CLAUDE_TABLES)) + r')\b', re.I)
_STORAGE_INDEXES = {'claude_mod_agents': 'claude_mod_enrollments',
                    'claude_mod_active_agent': 'claude_mod_enrollments',
                    'claude_mod_reservations_created': 'claude_mod_reservations'}
_STORAGE_HOST_TABLES = frozenset({'controls', 'expired_controls', 'asks', 'request_fulfillments'})
_STORAGE_ATTACHMENT_TABLES = frozenset({'owner_attachment_links', 'owner_attachment_outcomes',
    'owner_attachment_payload_permit', 'owner_attachment_namespace_identity'})
_STORAGE_OPEN_TABLES = frozenset({'motet_codex_opens'})
_STORAGE_GUARDED_TABLES = ('requests', 'controls', 'expired_controls', 'asks', 'request_fulfillments',
    'peer_requests', 'shared_bridge_requests', 'peer_execution', 'peer_execution_events', 'peer_reply_admissions')


def _data_assignment(tree, name):
    assignments = []
    for node in tree.body:
        if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if any(isinstance(target, ast.Name) and target.id == name for target in targets):
                assignments.append(node)
    if (len(assignments) == 1 and isinstance(assignments[0], ast.Assign)
            and len(assignments[0].targets) == 1):
        return assignments[0].value
    return None


def _storage_data_sql(tree):
    """The future table map is data, not permission for storage to query host tables."""
    permitted = set()
    tables = _data_assignment(tree, 'BRIDGE_TABLES')
    if (isinstance(tables, ast.Call) and isinstance(tables.func, ast.Name) and tables.func.id == 'frozenset'
            and len(tables.args) == 1 and not tables.keywords and isinstance(tables.args[0], ast.Set)
            and all(isinstance(node, ast.Constant) and isinstance(node.value, str) for node in tables.args[0].elts)):
        permitted.update(id(node) for node in tables.args[0].elts if node.value in _CLAUDE_TABLES)
    indexes = _data_assignment(tree, 'INDEXES')
    if isinstance(indexes, ast.Dict):
        for key, value in zip(indexes.keys, indexes.values):
            if (isinstance(key, ast.Constant) and isinstance(value, ast.Constant)
                    and isinstance(key.value, str) and key.value in _STORAGE_INDEXES
                    and _STORAGE_INDEXES[key.value] == value.value):
                permitted.update((id(key), id(value)))
    # These exact top-level declarations describe ownership and implicit-index
    # counts. Only inert literal/container/comprehension syntax is permitted;
    # even a nested call in a declaration invalidates its whole exemption.
    for name, expected in (('_HOST_TABLES', _STORAGE_HOST_TABLES),
                           ('_HOST_ATTACHMENT_TABLES', _STORAGE_ATTACHMENT_TABLES),
                           ('_HOST_OPEN_TABLES', _STORAGE_OPEN_TABLES)):
        value = _data_assignment(tree, name)
        if (isinstance(value, ast.Call) and isinstance(value.func, ast.Name) and value.func.id == 'frozenset'
                and len(value.args) == 1 and not value.keywords and isinstance(value.args[0], ast.Set)
                and all(isinstance(part, ast.Constant) and isinstance(part.value, str)
                        for part in value.args[0].elts)
                and {part.value for part in value.args[0].elts} == expected):
            permitted.update(id(part) for part in value.args[0].elts)
    guarded = _data_assignment(tree, '_GUARDED_TABLES')
    if (isinstance(guarded, ast.Tuple) and all(isinstance(part, ast.Constant) for part in guarded.elts)
            and tuple(part.value for part in guarded.elts) == _STORAGE_GUARDED_TABLES):
        permitted.update(id(part) for part in guarded.elts)
    counts = _data_assignment(tree, '_AUTO_INDEX_COUNTS')
    data_nodes = (ast.Dict, ast.DictComp, ast.comprehension, ast.Name, ast.Load, ast.Store,
                  ast.Constant, ast.BinOp, ast.Sub, ast.Set)
    if (isinstance(counts, ast.Dict)
            and all(isinstance(part, data_nodes) for part in ast.walk(counts))
            and all(part.id in {'name', 'BRIDGE_TABLES', '_HOST_TABLES'}
                    for part in ast.walk(counts) if isinstance(part, ast.Name))):
        allowed = _CLAUDE_TABLES | _STORAGE_HOST_TABLES | _STORAGE_ATTACHMENT_TABLES | _STORAGE_OPEN_TABLES
        permitted.update(id(part) for part in ast.walk(counts)
                         if isinstance(part, ast.Constant) and isinstance(part.value, str)
                         and part.value in allowed)
    return permitted


def _claude_owned_sql(tree, parents, class_name='ClaudeMod'):
    """Permit the adapter class's exact tables, never a module-wide SQL exception."""
    owners = [node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == class_name]
    if len(owners) != 1:
        return set()
    permitted = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
            continue
        owner = parents.get(node)
        while owner is not None and not isinstance(owner, ast.ClassDef):
            owner = parents.get(owner)
        if owner is owners[0] and _CLAUDE_TABLE.search(node.value):
            remaining = _CLAUDE_TABLE.sub('delivery_table', node.value)
            if not (_HOST_TABLE.search(remaining) or _HOST_TABLE_NAME.fullmatch(remaining)):
                permitted.add(id(node))
    return permitted

# Transitional offline recovery uses its own locked or read-only connection.
_RECOVERY_SQL = 'SELECT agent,project,token_hash,grant_id FROM claude_mod_enrollments WHERE id=?'
_RECOVERY_CALL = ast.parse(
    "OfflineOperations(db).recovery_enrollment(shard['enrollment_id']).fetchone()", mode='eval').body
_RECOVERY_BACKEND_CALL = ast.parse(
    'self.db.execute(' + repr(_RECOVERY_SQL) + ', (enrollment_id,))', mode='eval').body


def _recovery_reference(node):
    return (isinstance(node, ast.Attribute) and node.attr == 'recovery_enrollment' or
            isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and
            node.func.id in ('getattr', 'hasattr') and len(node.args) >= 2 and
            isinstance(node.args[1], ast.Constant) and node.args[1].value == 'recovery_enrollment')


def _recovery_enrollment_pin(tree, parents):
    """Pin the original enrollment identity once in top-level claude_proof."""
    references = [node for node in ast.walk(tree) if _recovery_reference(node)]
    calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call)
             and ast.dump(node, include_attributes=False) == ast.dump(_RECOVERY_CALL, include_attributes=False)]
    proofs = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == 'claude_proof']
    if len(references) == len(calls) == len(proofs) == 1:
        owner = parents.get(calls[0])
        while owner is not None and not isinstance(owner, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
            owner = parents.get(owner)
        if owner is proofs[0] and any(part is references[0] for part in ast.walk(calls[0])):
            return {id(references[0])}, []
    return set(), [(0, 'recovery enrollment read must be the single pinned claude_proof call')]


def _recovery_backend_pin(tree):
    """Permit the one exact enrollment operation, not the backend's whole class."""
    owners = [node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == 'OfflineOperations']
    literals = [node for node in ast.walk(tree) if isinstance(node, ast.Constant) and node.value == _RECOVERY_SQL]
    if len(owners) == len(literals) == 1:
        methods = [node for node in owners[0].body if isinstance(node, ast.FunctionDef) and node.name == 'recovery_enrollment']
        if len(methods) == 1:
            method = methods[0]
            body = list(method.body)
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant) and isinstance(body[0].value.value, str):
                body = body[1:]
            expected_args = ast.parse('def read(self, enrollment_id): pass').body[0].args
            expected_body = [ast.Return(value=_RECOVERY_BACKEND_CALL)]
            if (not method.decorator_list and ast.dump(method.args, include_attributes=False) == ast.dump(expected_args, include_attributes=False)
                    and [ast.dump(node, include_attributes=False) for node in body]
                    == [ast.dump(node, include_attributes=False) for node in expected_body]):
                return {id(literals[0])}, []
    return set(), [(0, 'recovery enrollment backend must be the single pinned OfflineOperations method')]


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


def _adapter(node):
    if (isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)
            and node.value.id == 'self' and node.attr in ADAPTER_MEMBERS):
        return node.attr
    return None


def _adapter_contract(tree, parents):
    failures = []
    for node in ast.walk(tree):
        adapter = _adapter(node.value) if isinstance(node, ast.Attribute) else None
        if adapter:
            if node.attr not in ADAPTER_MEMBERS[adapter]:
                failures.append((node.lineno, 'unlisted adapter operation: ' + adapter + '.' + node.attr))
            if not isinstance(node.ctx, ast.Load):
                failures.append((node.lineno, 'adapter operation write'))
            parent = parents.get(node)
            if not isinstance(parent, ast.Call) or parent.func is not node:
                failures.append((node.lineno, 'adapter operation escapes named call'))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.args:
            adapter = _adapter(node.args[0])
            if adapter and node.func.id in ('getattr', 'hasattr', 'setattr', 'delattr'):
                name = node.args[1] if len(node.args) > 1 else None
                if (node.func.id in ('setattr', 'delattr') or not isinstance(name, ast.Constant)
                        or name.value not in ADAPTER_MEMBERS[adapter]):
                    failures.append((node.lineno, 'unlisted or writable dynamic adapter operation'))
                parent = parents.get(node)
                if node.func.id == 'getattr' and (not isinstance(parent, ast.Call) or parent.func is not node):
                    failures.append((node.lineno, 'dynamic adapter operation escapes named call'))
        adapter = _adapter(node)
        if not adapter:
            continue
        parent = parents.get(node)
        if not isinstance(node.ctx, ast.Load):
            owner = parent
            while owner is not None and not isinstance(owner, (ast.FunctionDef, ast.AsyncFunctionDef)):
                owner = parents.get(owner)
            binding = (isinstance(parent, ast.Assign) and parent.targets == [node]
                       and isinstance(parent.value, ast.Name) and parent.value.id == adapter
                       and owner is not None and owner.name == '__init__')
            if not binding:
                failures.append((node.lineno, 'adapter reference write'))
            continue
        member = isinstance(parent, ast.Attribute) and parent.value is node
        lookup = (isinstance(parent, ast.Call) and isinstance(parent.func, ast.Name)
                  and parent.func.id in ('getattr', 'hasattr') and bool(parent.args) and parent.args[0] is node)
        absent = (isinstance(parent, ast.Compare) and len(parent.ops) == 1
                  and isinstance(parent.ops[0], (ast.Is, ast.IsNot))
                  and any(isinstance(value, ast.Constant) and value.value is None
                          for value in [parent.left, *parent.comparators]))
        if not (member or lookup or absent):
            failures.append((node.lineno, 'adapter escapes named operations'))
    return failures


@lru_cache(maxsize=256)
def _host_syntax(source):
    """Private immutable-source syntax; module permissions are evaluated later."""
    tree = ast.parse(source)
    nodes = tuple(ast.walk(tree))
    parents = {child: node for node in nodes for child in ast.iter_child_nodes(node)}
    # Every branch below starts from one of these syntax kinds. Keep their
    # original walk order, including nodes nested inside unrelated statements.
    candidates = tuple(node for node in nodes if isinstance(node, (
        ast.Name, ast.Attribute, ast.Call, ast.Assign, ast.AnnAssign,
        ast.NamedExpr, ast.Delete, ast.AugAssign, ast.Constant)))
    return tree, candidates, parents


def check_host_contract(source, *, forbid_host_sql=True, module_path=None):
    # Caller-owned trees remain uncached, because callers can edit them in place.
    syntax = _host_syntax(source) if isinstance(source, (str, bytes)) else None
    return _check_host_contract(source, forbid_host_sql=forbid_host_sql,
                                module_path=module_path, syntax=syntax)


def _check_host_contract(source, *, forbid_host_sql=True, module_path=None, syntax=None):
    """Return line/reason pairs. This catches accidental dependencies, not evasion."""
    if syntax is None:
        tree = ast.parse(source)
        nodes = tuple(ast.walk(tree))
        parents = {child: node for node in nodes for child in ast.iter_child_nodes(node)}
    else:
        tree, nodes, parents = syntax
    failures = _adapter_contract(tree, parents) if module_path == 'peer_bridge.py' else []
    permitted_sql = set()
    if forbid_host_sql and module_path == 'peer_recovery.py':
        permitted_sql, pin_failures = _recovery_enrollment_pin(tree, parents)
        failures.extend(pin_failures)
    if forbid_host_sql and module_path == 'offline_records.py':
        backend_sql, pin_failures = _recovery_backend_pin(tree)
        permitted_sql.update(backend_sql)
        failures.extend(pin_failures)
    if forbid_host_sql and module_path == 'claude_delivery.py':
        permitted_sql.update(_claude_owned_sql(tree, parents))
    if forbid_host_sql and module_path == 'delivery_records.py':
        permitted_sql.update(_claude_owned_sql(tree, parents, 'DeliveryRecords'))
    if forbid_host_sql and module_path == 'storage.py':
        permitted_sql.update(_storage_data_sql(tree))
    allowed = set(HOST_MEMBERS) | set(HOST_CALLS)
    constructor_references = set()
    for node in nodes:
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
            scalar = (service, node.attr) in SERVICE_VALUE_MEMBERS
            if scalar:
                if isinstance(parent, ast.Call) and parent.func is node:
                    failures.append((node.lineno, 'service scalar is not callable'))
            elif not isinstance(parent, ast.Call) or parent.func is not node:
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
                             and (isinstance(parents.get(parent), ast.Call)
                                  and parents[parent].func is parent
                                  or (_service(node), parent.attr) in SERVICE_VALUE_MEMBERS))
            lookup = (isinstance(parent, ast.Call) and isinstance(parent.func, ast.Name)
                      and parent.func.id in ('getattr', 'hasattr')
                      and bool(parent.args) and parent.args[0] is node)
            if not (direct_member or lookup):
                failures.append((node.lineno, 'service escapes named calls'))
        if forbid_host_sql and _recovery_reference(node) and id(node) not in permitted_sql:
            failures.append((node.lineno, 'host-owned SQL table'))
        if (forbid_host_sql and isinstance(node, ast.Constant) and
                isinstance(node.value, str) and id(node) not in permitted_sql and
                (_HOST_TABLE.search(node.value) or _HOST_TABLE_NAME.fullmatch(node.value))):
            failures.append((node.lineno, 'host-owned SQL table'))
    return failures


class HostContractTests(unittest.TestCase):
    def test_syntax_cache_keeps_path_policy_and_source_changes_independent(self):
        global HOST_MEMBERS
        sources = ('store.fictional', 'store.available',
                   'store.requests.read()', 'value = "SELECT id FROM controls"',
                   'store = alias', 'store.available += 1', 'del store.available')
        for source in sources:
            for path in (None, 'peer_bridge.py', 'peer_recovery.py', 'storage.py'):
                for forbid in (False, True):
                    with self.subTest(source=source, path=path, forbid=forbid):
                        self.assertEqual(check_host_contract(source, module_path=path, forbid_host_sql=forbid),
                            _check_host_contract(source, module_path=path, forbid_host_sql=forbid))
        original = HOST_MEMBERS
        try:
            self.assertTrue(check_host_contract('store.fictional'))
            HOST_MEMBERS = set(HOST_MEMBERS) | {'fictional'}
            self.assertEqual(check_host_contract('store.fictional'), [])
        finally:
            HOST_MEMBERS = original
        self.assertTrue(check_host_contract('store.fictional'))

    def test_syntax_cache_does_not_capture_caller_owned_mutable_trees(self):
        source = 'store.available'
        self.assertEqual(check_host_contract(source), [])
        caller_tree = ast.parse(source)
        caller_tree.body[0].value.attr = 'fictional'
        self.assertTrue(check_host_contract(caller_tree))
        caller_tree.body[0].value.attr = 'available'
        self.assertEqual(check_host_contract(caller_tree), [])
        self.assertEqual(check_host_contract(source), [])

    def test_package_reads_only_declared_host_members(self):
        failures = []
        for path in sorted(PACKAGE.rglob('*.py')):
            failures.extend((str(path.relative_to(PACKAGE)), line, reason)
                            for line, reason in check_host_contract(path.read_text(encoding='utf-8'),
                                module_path=path.relative_to(PACKAGE).as_posix()))
        self.assertEqual(failures, [])

    def test_storage_table_map_is_only_declared_data(self):
        tables = 'BRIDGE_TABLES = frozenset(' + repr(set(_CLAUDE_TABLES)) + ')\n'
        indexes = 'INDEXES = ' + repr(_STORAGE_INDEXES) + '\n'
        self.assertEqual(check_host_contract(tables + indexes, module_path='storage.py'), [])
        actual = (PACKAGE / 'storage.py').read_text(encoding='utf-8')
        self.assertEqual(check_host_contract(actual, module_path='storage.py'), [])
        injected = actual + '\ndef other(db):\n    return db.execute("SELECT id FROM claude_mod_enrollments")\n'
        self.assertIn('host-owned SQL table', [reason for _, reason in
            check_host_contract(injected, module_path='storage.py')])
        for source in (tables.replace('BRIDGE_TABLES', 'OTHER'), indexes.replace('INDEXES', 'OTHER'),
                       tables + tables, indexes + indexes,
                       tables.replace("'claude_mod_pairs'", "'controls'"),
                       'BRIDGE_TABLES = frozenset({"SELECT id FROM claude_mod_pairs"})\n',
                       'INDEXES = {"claude_mod_agents": "claude_mod_grants"}\n',
                       'INDEXES = {"claude_mod_other": "claude_mod_enrollments"}\n',
                       'INDEXES = {"controls": None}\n',
                       'db.execute("SELECT id FROM claude_mod_pairs")\n'):
            with self.subTest(source=source):
                self.assertIn('host-owned SQL table', [reason for _, reason in
                    check_host_contract(source, module_path='storage.py')])
        for module in (None, 'other.py', 'nested/storage.py'):
            with self.subTest(module=module):
                self.assertIn('host-owned SQL table', [reason for _, reason in
                    check_host_contract(tables + indexes, module_path=module)])

    def test_storage_manifest_exemption_rejects_calls_other_scopes_and_other_modules(self):
        host = '_HOST_TABLES = frozenset(' + repr(set(_STORAGE_HOST_TABLES)) + ')\n'
        attachments = '_HOST_ATTACHMENT_TABLES = frozenset(' + repr(set(_STORAGE_ATTACHMENT_TABLES)) + ')\n'
        guarded = '_GUARDED_TABLES = ' + repr(_STORAGE_GUARDED_TABLES) + '\n'
        counts = ('_AUTO_INDEX_COUNTS = {**{name: 1 for name in BRIDGE_TABLES - {"shared_bridge_service"}}, '
                  '"claude_mod_grants": 2, **{name: 1 for name in _HOST_TABLES}, "owner_attachment_links": 1}\n')
        declared = host + attachments + guarded + counts
        self.assertEqual(check_host_contract(declared, module_path='storage.py'), [])
        invalid = (
            declared + 'db.execute("SELECT id FROM controls")\n',
            declared + 'def read(db):\n    return db.execute("SELECT id FROM controls")\n',
            '_HOST_TABLES = frozenset({"controls", db.execute("SELECT id FROM controls")})\n',
            '_HOST_ATTACHMENT_TABLES = frozenset({"owner_attachment_links", query()})\n',
            '_GUARDED_TABLES = ("controls", db.execute("SELECT id FROM controls"))\n',
            '_AUTO_INDEX_COUNTS = {"controls": db.execute("SELECT id FROM controls")}\n',
            '_AUTO_INDEX_COUNTS = {name: query("SELECT id FROM controls") for name in BRIDGE_TABLES}\n',
            '_AUTO_INDEX_COUNTS = {"controls": reader("controls")}\n',
            'def nested():\n' + ''.join('    ' + line + '\n' for line in declared.splitlines()),
            'class Nested:\n' + ''.join('    ' + line + '\n' for line in declared.splitlines()),
            host + host,
            counts + counts,
        )
        for source in invalid:
            with self.subTest(source=source):
                self.assertIn('host-owned SQL table', [reason for _, reason in
                    check_host_contract(source, module_path='storage.py')])
        for module in (None, 'other.py', 'nested/storage.py'):
            with self.subTest(module=module):
                self.assertIn('host-owned SQL table', [reason for _, reason in
                    check_host_contract(declared, module_path=module)])

    def test_requests_mode_is_the_only_declared_scalar_service_value(self):
        self.assertEqual(SERVICE_VALUE_MEMBERS, {('requests', 'mode')})
        self.assertIn('mode', SERVICE_MEMBERS['requests'])
        source = "class Bridge:\n    def read(self):\n        return self.store.requests.mode == 'split'\n"
        self.assertEqual(check_host_contract(source), [])
        for expression in ('self.store.requests.mode()', 'self.store.requests.rows',
                           'self.store.requests.unknown_value', 'self.store.requests',
                           'getattr(self.store.requests, "mode")'):
            planted = 'class Bridge:\n    def read(self):\n        return ' + expression + '\n'
            with self.subTest(expression=expression):
                self.assertTrue(check_host_contract(planted))

    def test_shared_adapter_operations_keep_the_existing_seven_and_target(self):
        self.assertEqual(ADAPTER_MEMBERS, {
            'mods': {'active_entry', 'get', 'readiness_cause', 'peer_capability', 'peer_ready', 'peer_row', 'rows'},
            'antigravity': {'target'},
        })
        source = 'class SharedBridge:\n    def __init__(self, mods, antigravity):\n        self.mods = mods\n        self.antigravity = antigravity\n'
        for adapter, names in ADAPTER_MEMBERS.items():
            for name in sorted(names):
                source += '    def ' + adapter + '_' + name + '(self):\n        if self.' + adapter + ' is not None:\n            return self.' + adapter + '.' + name + '()\n'
        self.assertEqual(check_host_contract(source, module_path='peer_bridge.py'), [])

    def test_shared_adapter_operations_reject_storage_unlisted_calls_and_escapes(self):
        for expression in ('self.mods.db', 'self.antigravity.db', 'self.mods.maintain()',
                           'self.antigravity.reset()', 'other = self.mods', 'self.mods.rows',
                           'self.mods.rows.__globals__', 'getattr(self.mods, name)()',
                           'getattr(self.antigravity, "db")', 'getattr(obj=self.mods, name="rows")', 'self.mods = other',
                           'del self.antigravity', 'self.mods.rows = other'):
            source = 'class SharedBridge:\n    def read(self):\n        ' + expression + '\n'
            with self.subTest(expression=expression):
                for class_name in ('SharedBridge', 'OtherBridge'):
                    self.assertTrue(any('adapter' in reason for _, reason in
                        check_host_contract(source.replace('SharedBridge', class_name), module_path='peer_bridge.py')))

    def test_shared_adapter_injected_operations_fail_the_real_bridge_check(self):
        source = (PACKAGE / 'peer_bridge.py').read_text(encoding='utf-8')
        self.assertEqual(check_host_contract(source, module_path='peer_bridge.py'), [])
        anchor = 'class SharedBridge:\n'
        self.assertEqual(source.count(anchor), 1)
        for expression in ('self.mods.db', 'self.mods.maintain()', 'self.antigravity.reset()'):
            changed = source.replace(anchor, anchor + '    def injected(self):\n        return ' + expression + '\n')
            with self.subTest(expression=expression):
                self.assertTrue(any('adapter' in reason for _, reason in
                                    check_host_contract(changed, module_path='peer_bridge.py')))

    def test_claude_table_ownership_accepts_exact_tables_in_the_adapter_class(self):
        for table in sorted(_CLAUDE_TABLES):
            statements = (f'SELECT id FROM main.{table}', f'PRAGMA table_info({table})', table)
            for statement in statements:
                source = 'class ClaudeMod:\n    def read(self):\n        self.db.execute(' + repr(statement) + ')\n'
                with self.subTest(table=table, statement=statement):
                    self.assertEqual(check_host_contract(source, module_path='claude_delivery.py'), [])

    def test_claude_table_ownership_rejects_other_modules_and_classes(self):
        query = "self.db.execute('SELECT id FROM claude_mod_enrollments')"
        source = 'class ClaudeMod:\n    def read(self):\n        ' + query + '\n'
        for module in (None, 'other.py', 'nested/claude_delivery.py'):
            with self.subTest(module=module):
                self.assertIn('host-owned SQL table', [reason for _, reason in
                    check_host_contract(source, module_path=module)])
        invalid = (
            source.replace('class ClaudeMod:', 'class Other:'),
            query + '\n' + source.replace(query, 'pass'),
            source + '\nclass ClaudeMod:\n    pass\n',
            'class ClaudeMod:\n    class Other:\n        def read(self):\n            ' + query + '\n',
            'class ClaudeMod:\n    class ClaudeMod:\n        def read(self):\n            ' + query + '\n',
        )
        for changed in invalid:
            with self.subTest(source=changed):
                self.assertIn('host-owned SQL table', [reason for _, reason in
                    check_host_contract(changed, module_path='claude_delivery.py')])

    def test_claude_table_ownership_preserves_other_host_sql_refusals(self):
        for query in ('SELECT id FROM claude_mod_unknown',
                      'SELECT id FROM claude_mod_enrollments_extra',
                      'SELECT c.id FROM claude_mod_enrollments c JOIN controls ON c.id=controls.id',
                      'SELECT data FROM controls', 'owner_attachment_links'):
            source = 'class ClaudeMod:\n    def read(self):\n        self.db.execute(' + repr(query) + ')\n'
            with self.subTest(query=query):
                self.assertIn('host-owned SQL table', [reason for _, reason in
                    check_host_contract(source, module_path='claude_delivery.py')])

    def test_recovery_exemption_is_only_for_the_named_module(self):
        source = (PACKAGE / 'peer_recovery.py').read_text(encoding='utf-8')
        self.assertEqual(check_host_contract(source, module_path='peer_recovery.py'), [])
        for module in (None, 'other.py', 'nested/peer_recovery.py', *(p.relative_to(PACKAGE).as_posix() for p in sorted(PACKAGE.rglob('*.py')) if p != PACKAGE / 'peer_recovery.py')):
            with self.subTest(module=module):
                self.assertIn('host-owned SQL table', [reason for _, reason in check_host_contract(source, module_path=module)])

    def recovery_source_and_statement(self):
        source = (PACKAGE / 'peer_recovery.py').read_text(encoding='utf-8')
        tree = ast.parse(source)
        statement = next(node for node in ast.walk(tree) if isinstance(node, ast.Assign)
                         and ast.dump(node.value, include_attributes=False) == ast.dump(_RECOVERY_CALL, include_attributes=False))
        return source, ast.get_source_segment(source, statement)

    def test_recovery_exemption_rejects_a_moved_or_rebound_call(self):
        source, statement = self.recovery_source_and_statement()
        moved = source.replace(statement, 'enrollment = None') + '\ndef other(db, shard):\n    ' + statement + '\n'
        rebound = source.replace(statement, statement.replace("shard['enrollment_id']", "shard['grant_id']"))
        removed = source.replace(statement, 'enrollment = None')
        shadowed = source + '\ndef claude_proof(db):\n    return None\n'
        for changed in (moved, rebound, removed, shadowed):
            with self.subTest(source=changed[-80:]):
                failures = check_host_contract(changed, module_path='peer_recovery.py')
                self.assertTrue(any('single pinned' in reason for _, reason in failures))

    def test_recovery_exemption_rejects_a_second_read_and_other_host_sql(self):
        source, statement = self.recovery_source_and_statement()
        indent = source[:source.index(statement)].rsplit('\n', 1)[-1]
        self.assertTrue(indent.isspace())
        same_scope = source.replace(statement, statement + '\n' + indent + statement)
        self.assertIn('host-owned SQL table', [reason for _, reason in
            check_host_contract(same_scope, module_path='peer_recovery.py')])
        for extra in (statement, "owner = db.execute('SELECT data FROM controls').fetchone()"):
            changed = source + '\ndef other(db, shard):\n    ' + extra + '\n'
            with self.subTest(extra=extra):
                self.assertIn('host-owned SQL table', [reason for _, reason in
                    check_host_contract(changed, module_path='peer_recovery.py')])

    def test_each_forbidden_dependency_is_detected(self):
        samples = {
            'removed Claude adapter member': 'store.mods.active_entry("fictional")',
            'removed controls call': 'store.owner_controls()',
            'removed reserved call': 'store._attachment_reserved("fictional")',
            'removed payload call': 'store._peer_payload("fictional")',
            'removed adapter member': 'store.antigravity.target({})',
            'passive request errors': 'store.requests.errors',
            'undeclared request operation': 'store.requests.remove("fictional")',
            'member': 'store.owner_key',
            'service': 'self.store.requests.maintain()',
            'write': 'store.available = True',
            'delete': 'del self.store.available',
            'dynamic': 'getattr(store, name)',
            'dynamic service': 'getattr(self.store.requests, name)',
            'wrapped service': 'getattr(store, "requests").maintain()',
            'nested dynamic service': 'getattr(getattr(store, "requests"), name)',
            'dynamic write': 'setattr(store, "available", True)',
            'alias': 'other = store',
            'tuple alias': 'other, row = store, row',
            'tuple self alias': 'other, row = self.store, row',
            'store rebinding': 'store = another_store',
            'store return': 'def host(self):\n    return self.store',
            'store keyword': 'helper(host=self.store)',
            'store lambda': 'getter = lambda: store',
            'store container': '[store]',
            'store loop': 'for host in (store,):\n    host.requests.maintain()',
            'store deletion': 'del self.store',
            'store augmented assignment': 'store += another_store',
            'self store rebinding': 'self.store = another_store',
            'tuple rebinding': 'self.store, self.directory = another_store, directory',
            'dynamic method alias': 'other = getattr(self.store.requests, "rows")',
            'dynamic method traversal': 'getattr(self.store.requests, "rows").__globals__',
            'service alias': 'other = self.store.requests',
            'service escape': 'other(self.store.requests)',
            'service keyword': 'helper(requests=store.requests)',
            'service return': 'def requests(self):\n    return self.store.requests',
            'service tuple': '(store.requests,)',
            'service list': '[store.requests][0].maintain()',
            'service loop': 'for m in (store.requests,):\n    m.maintain()',
            'service lambda': 'getter = lambda: store.requests',
            'service context': 'with store.requests as m:\n    m.maintain()',
            'service comparison': 'store.requests is None',
            'service method alias': 'other = self.store.requests.rows',
            'service traversal': 'self.store.requests.rows.__globals__',
            'removed Codex readiness': 'store.codex_available',
            'removed Codex desktop': 'getattr(store, \"codex_app_running\", None)',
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
            getattr(self.store.requests, "rows")()
            return self.store.requests.rows()
    def request(self, row):
        with self.store.requests.writer() as proof:
            self.store.requests.rows()
            self.store.requests.save(row, commit=False, ordinary_proof=proof)
def read(store):
    db = store.db
    hasattr(store.requests, "rows")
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
