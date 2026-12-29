"""Bounded source contract for the existing owner endpoint and host capabilities.

This refuses ordinary attribute/literal-getattr escape spellings and aliases;
reflection, runtime-built names and arbitrary callable return inference are not
an isolation claim. A bridge object's own ``self.store`` remains legitimate.
"""
import ast
from pathlib import Path
import re
import unittest

PACKAGE = Path(__file__).resolve().parents[1]
ROOT = PACKAGE.parent
SERVICES = frozenset({'reservation', 'requests', 'attachments', 'owner_pin'})
ESCAPES = frozenset({'__self__', '__closure__', '__wrapped__'})
MANGLED_STORE = re.compile(r'^_[A-Za-z][A-Za-z0-9_]*__store$')


def capability_escape_failures(tree):
    """Follow finite assignments and named helper parameters, not dynamic code."""
    aliases = {}
    builtins = {'getattr', 'hasattr', 'setattr', 'delattr'}
    builtin_modules = {'builtins'}
    imported = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            builtin_modules.update(alias.asname or alias.name for alias in node.names if alias.name == 'builtins')
        elif isinstance(node, ast.ImportFrom) and node.module == 'builtins':
            imported.update((alias.asname or alias.name, 'builtin:' + alias.name)
                            for alias in node.names if alias.name in builtins)
    helpers = {node.name: node for node in ast.walk(tree)
               if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}

    def spelling(node):
        if isinstance(node, ast.Name):
            return node.id
        if isinstance(node, ast.Attribute):
            base = spelling(node.value)
            return base + '.' + node.attr if base else ''
        return ''

    def role(node):
        text = spelling(node)
        if text in aliases:
            return aliases[text]
        if text in imported:
            return imported[text]
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id in builtin_modules and node.attr in builtins:
            return 'builtin:' + node.attr
        if isinstance(node, ast.Name) and node.id in builtins:
            return 'builtin:' + node.id
        if isinstance(node, ast.Attribute) and node.attr in SERVICES:
            return 'service'
        if isinstance(node, ast.Call) and len(node.args) >= 2:
            if role(node.func) == 'builtin:getattr' and isinstance(node.args[1], ast.Constant):
                if node.args[1].value in SERVICES:
                    return 'service'
        return None

    # A finite source unit has a finite number of assignment/parameter names.
    # Monotone union avoids an overwrite hiding a capability-bearing alias.
    roles = {}
    for _ in range(len(tuple(ast.walk(tree))) + 1):
        before = dict(aliases)
        for node in ast.walk(tree):
            if isinstance(node, (ast.Assign, ast.AnnAssign)):
                value = role(node.value)
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                if value:
                    for target in targets:
                        name = spelling(target)
                        if name:
                            roles.setdefault(name, set()).add(value)
            if isinstance(node, ast.Call):
                function = helpers.get(spelling(node.func))
                if function is None and isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name) and node.func.value.id == 'self':
                    function = helpers.get(node.func.attr)
                if function:
                    parameters = function.args.posonlyargs + function.args.args
                    if isinstance(node.func, ast.Attribute) and parameters and parameters[0].arg == 'self':
                        parameters = parameters[1:]
                    for parameter, argument in zip(parameters, node.args):
                        value = role(argument)
                        if value:
                            roles.setdefault(parameter.arg, set()).add(value)
                    for keyword in node.keywords:
                        value = role(keyword.value)
                        if keyword.arg and value:
                            roles.setdefault(keyword.arg, set()).add(value)
        # Service provenance wins an ambiguous alias; refusing is conservative.
        aliases = {name: ('service' if 'service' in values else sorted(values)[0])
                   for name, values in roles.items()}
        if aliases == before:
            break
    failures = []
    for node in ast.walk(tree):
        member = None
        receiver = None
        if isinstance(node, ast.Attribute):
            member, receiver = node.attr, node.value
        elif (isinstance(node, ast.Call) and len(node.args) >= 2
              and role(node.func) in {'builtin:' + name for name in builtins}
              and isinstance(node.args[1], ast.Constant)
              and isinstance(node.args[1].value, str)):
            member, receiver = node.args[1].value, node.args[0]
        if member in ESCAPES or member and MANGLED_STORE.fullmatch(member):
            failures.append((node.lineno, member))
        elif member == 'store' and role(receiver) == 'service':
            failures.append((node.lineno, 'host service.store'))
    return failures


class OwnerClientSourceTests(unittest.TestCase):
    def test_no_bridge_module_reads_hidden_host_capabilities(self):
        failures = []
        for path in sorted((PACKAGE / 'src' / 'duplum').rglob('*.py')):
            tree = ast.parse(path.read_text(encoding='utf-8'))
            failures.extend((path.relative_to(PACKAGE).as_posix(), line, reason)
                            for line, reason in capability_escape_failures(tree))
        self.assertEqual(failures, [])

    def test_each_refused_escape_spelling_is_checked_independently(self):
        for member in ('__self__', '__closure__', '__wrapped__', '_BridgeHost__store', '_Requests__store', '_Reservation__store'):
            for source in ('result = callback.' + member,
                           'read = getattr\nresult = read(callback, ' + repr(member) + ')',
                           'from builtins import getattr as read\nresult = read(callback, ' + repr(member) + ')',
                           'import builtins as b\nread = b.getattr\nresult = read(callback, ' + repr(member) + ')'):
                with self.subTest(member=member, source=source):
                    self.assertEqual([reason for _, reason in capability_escape_failures(ast.parse(source))], [member])

    def test_host_service_aliases_literal_getattr_and_named_receivers_do_not_expose_store(self):
        cases = (
            'result = store.requests.store',
            'service = store.reservation\nresult = service.store',
            'service = getattr(store, "owner_pin")\nread = getattr\nresult = read(service, "store")',
            'def use(service):\n    return service.store\nuse(store.attachments)',
            'class Adapter:\n    def use(self, service):\n        return service.store\n    def run(self, store):\n        return self.use(store.requests)',
            'class Adapter:\n    def bind(self, store):\n        self.service = store.requests\n    def read(self):\n        return self.service.store',
        )
        for source in cases:
            with self.subTest(source=source):
                self.assertEqual([reason for _, reason in capability_escape_failures(ast.parse(source))], ['host service.store'])

    def test_a_bridge_object_own_store_and_normal_service_calls_stay_valid(self):
        source = ('class Bridge:\n    def read(self):\n        own = self.store\n'
                  '        service = own.requests\n        return service.rows()\n')
        self.assertEqual(capability_escape_failures(ast.parse(source)), [])


def functions(tree):
    found = {}
    def visit(node, prefix=''):
        for child in getattr(node, 'body', ()):
            if isinstance(child, ast.ClassDef):
                visit(child, prefix + child.name + '.')
            elif isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                found[prefix + child.name] = child
    visit(tree)
    return found


def call_arguments(function, callee):
    return [tuple(ast.unparse(argument) for argument in node.args)
            for node in ast.walk(function) if isinstance(node, ast.Call)
            and ast.unparse(node.func) == callee]


@unittest.skipUnless((ROOT / 'src' / 'officer_messaging.py').is_file(), 'host source is outside the isolated package')
class OwnerClientRoutingSourceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.host = ast.parse((ROOT / 'src' / 'officer_messaging.py').read_text(encoding='utf-8'))
        cls.page = ast.parse((ROOT / 'src' / 'peer_admin_host.py').read_text(encoding='utf-8'))
        cls.wake = ast.parse((ROOT / 'src' / 'officer_wake.py').read_text(encoding='utf-8'))
        cls.host_functions = functions(cls.host)
        cls.page_functions = functions(cls.page)

    def test_endpoint_is_bound_once_without_reading_a_connection_during_construction(self):
        assignments = [node for node in ast.walk(self.host) if isinstance(node, ast.Assign)
                       and any(ast.unparse(target) == 'self.bridge_host' for target in node.targets)]
        self.assertEqual(len(assignments), 1)
        self.assertEqual(ast.unparse(assignments[0].value), 'BridgeHost(self)')
        self.assertIn(assignments[0], tuple(ast.walk(self.host_functions['MessagingStore.__init__'])))
        constructor = self.host_functions['BridgeHost.__init__']
        self.assertEqual(call_arguments(constructor, 'object.__setattr__'),
                         [('self', "'_BridgeHost__store'", 'store')])
        self.assertFalse(any(isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)
                             and node.value.id == 'store' for node in ast.walk(constructor)))
        contract = ast.parse((PACKAGE / 'src' / 'duplum' / 'host.py').read_text(encoding='utf-8'))
        members = next(node.value.args[0] for node in contract.body if isinstance(node, ast.Assign)
                       and any(isinstance(target, ast.Name) and target.id == 'HOST_MEMBERS' for target in node.targets))
        self.assertEqual(ast.literal_eval(members), {
            'db', 'lock', 'state_dir', 'sessions_dir', 'stop', 'available', 'worker_failed',
            'reservation', '_peer_progress_clock', '_metadata', 'owner_pin', 'attachments', 'requests'})
        calls = next(node.value.args[0] for node in contract.body if isinstance(node, ast.Assign)
                     and any(isinstance(target, ast.Name) and target.id == 'HOST_CALLS' for target in node.targets))
        self.assertEqual(ast.literal_eval(calls), {'steered_turns'})
        self.assertEqual(len(ast.literal_eval(members)) + len(ast.literal_eval(calls)), 14)

    def test_moved_page_operations_use_the_same_lifetime_endpoint(self):
        expected = {
            'held': ('admin.held_state', ('store.bridge_host', 'data')),
            'waiting': ('admin.waiting_state', ('store.bridge_host', 'data')),
            'release_overdue': ('admin.release_due', ('store.bridge_host', 'store._owner_release_clock', 'now')),
            'protected_record': ('admin.record', ('store.bridge_host', 'transport_id')),
        }
        for owner, (callee, arguments) in expected.items():
            with self.subTest(owner=owner):
                self.assertEqual(call_arguments(self.page_functions[owner], callee), [arguments])

    def test_open_uses_one_endpoint_under_the_original_scope_and_a_live_host_verifier(self):
        function = self.page_functions['open_waiting']
        regions = [node for node in function.body if isinstance(node, ast.With)]
        self.assertEqual(len(regions), 1)
        region = regions[0]
        self.assertEqual(tuple(ast.unparse(item.context_expr) for item in region.items),
                         ('_crossing_scope(store._storage_views)', 'store.lock'))
        bindings = [node for node in ast.walk(function) if isinstance(node, ast.Assign)
                    and any(isinstance(target, ast.Name) and target.id == 'endpoint' for target in node.targets)]
        self.assertEqual(len(bindings), 1)
        self.assertIn(bindings[0], region.body)
        self.assertEqual(ast.unparse(bindings[0].value), 'store.bridge_host')
        verifiers = [node for node in region.body if isinstance(node, ast.FunctionDef) and node.name == 'verifier']
        self.assertEqual(len(verifiers), 1)
        verifier = verifiers[0]
        expected = ast.parse('def verifier(_endpoint, row, name):\n    return admin._caught_up(store, row, name)').body[0]
        self.assertEqual(ast.dump(verifier, include_attributes=False), ast.dump(expected, include_attributes=False))
        expected_calls = {
            'admin.prepare_open': ('endpoint', 'data', 'verifier'),
            'admin.verify_open': ('endpoint', 'prepared', 'verifier'),
            'admin.record_opened': ('endpoint', 'prepared'),
        }
        for callee, arguments in expected_calls.items():
            with self.subTest(callee=callee):
                self.assertEqual(call_arguments(function, callee), [arguments])
                call = next(node for node in ast.walk(function) if isinstance(node, ast.Call)
                            and ast.unparse(node.func) == callee)
                self.assertLess(bindings[0].lineno, call.lineno)
                self.assertLess(verifier.lineno, call.lineno)

    def test_only_the_named_metadata_reads_route_through_the_endpoint(self):
        expected = (
            (self.host_functions['MessagingStore._rows'], 'peer_admin.peer_ids'),
            (self.host_functions['MessagingStore._ordinary_row'], 'peer_admin.peer_ids'),
            (self.host_functions['MessagingStore._reconcile_fulfillments'], 'peer_admin.launches'),
            (functions(self.wake)['_candidate'], 'peer_admin.waiting_items'),
        )
        for function, callee in expected:
            with self.subTest(callee=callee):
                calls = call_arguments(function, callee)
                self.assertEqual(len(calls), 1)
                self.assertEqual(calls[0][0], 'self.bridge_host' if function.name != '_candidate' else 'store.bridge_host')

    def test_http_core_and_host_dispatch_receive_only_their_named_receiver(self):
        function = self.page_functions['handle_http']
        maps = {}
        for node in ast.walk(function):
            if isinstance(node, ast.Assign) and isinstance(node.value, ast.Dict):
                for target in node.targets:
                    if isinstance(target, ast.Name) and target.id in ('bridge_operations', 'host_operations'):
                        maps[target.id] = {ast.literal_eval(key): ast.unparse(value)
                                           for key, value in zip(node.value.keys, node.value.values)}
        self.assertEqual(maps, {
            'bridge_operations': {'/bridge-admin/v1/inspect': 'admin.inspect',
                                  '/bridge-admin/v1/retire': 'admin.retire',
                                  '/bridge-admin/v1/dismiss-waiting': 'admin.dismiss_waiting'},
            'host_operations': {'/bridge-admin/v1/held': 'admin.held',
                                '/bridge-admin/v1/waiting': 'admin.waiting',
                                '/bridge-admin/v1/open-waiting': 'admin.open_waiting'},
        })
        self.assertEqual(call_arguments(function, 'bridge_operations[handler.path]'), [('store.bridge_host', 'data')])
        self.assertEqual(call_arguments(function, 'host_operations[handler.path]'), [('store', 'data')])

    def test_protected_read_is_not_an_admission_receipt_or_the_host_wake_journal(self):
        wrapper = self.page_functions['protected_record']
        self.assertEqual(call_arguments(wrapper, 'admin.record'), [('store.bridge_host', 'transport_id')])
        self.assertFalse(any(isinstance(node, ast.Call) and 'admission_record' in ast.unparse(node.func)
                             for node in ast.walk(wrapper)))
        wake = functions(self.wake)
        self.assertEqual(call_arguments(wake['tick'], 'record'), [('store', 'request_id')])
        self.assertTrue(call_arguments(wake['record'], 'store.db.execute'))


if __name__ == '__main__':
    unittest.main()
