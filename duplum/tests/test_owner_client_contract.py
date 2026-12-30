"""Bounded source contract for the existing owner endpoint and host capabilities.

Sensitive literal spellings, ordinary binding aliases and simple named-function
returns are refused. Runtime-built names, arbitrary callable results and general
reflection remain outside this bounded claim. A bridge object's own self.store
and the exact proof-owned private initialization remain legitimate.
"""
import ast
from functools import lru_cache
from pathlib import Path
import re
import unittest

PACKAGE = Path(__file__).resolve().parents[1]
ROOT = PACKAGE.parent
SERVICES = frozenset({'reservation', 'requests', 'attachments', 'owner_pin'})
ESCAPES = frozenset({'__self__', '__closure__', '__wrapped__'})
MANGLED_STORE = re.compile(r'^_[A-Za-z][A-Za-z0-9_]*__store$')
# Exact H capability types in officer_messaging and claude_delivery_host.
HOST_CLASS_NAMES = frozenset({'BridgeHost', '_Requests', '_Reservation', 'OwnerPin', 'Attachments'})
REFLECTION_ESCAPES = frozenset({'getclosurevars', '__reduce__', '__reduce_ex__', '__func__'})


@lru_cache(maxsize=1)
def product_trees():
    """One immutable source fixture per process; plants run in fresh processes."""
    return {path: ast.parse(path.read_text(encoding='utf-8'))
            for folder in (ROOT / 'src', PACKAGE / 'src' / 'duplum')
            for path in sorted(folder.rglob('*.py'))}


def capability_escape_failures(tree, *, path=None):
    """Follow finite bindings/returns and literal names, not runtime-built names.

    Tuple/list destructuring, for/with/walrus targets and simple named returns
    are followed. Decorators, generators and arbitrary containers are not run.
    The one proof-owned initialization is a point exception, never a module one.
    """
    nodes = tuple(ast.walk(tree))
    parents = {id(child): parent for parent in nodes for child in ast.iter_child_nodes(parent)}
    aliases, containers, returned, store_names = {}, {}, {}, set()
    builtins = {'getattr', 'hasattr', 'setattr', 'delattr', 'vars'}
    reflective = {'attrgetter', '__getattribute__', 'getattr_static'}
    builtin_modules = {'builtins'}
    imported = {}
    for node in nodes:
        if isinstance(node, ast.Import):
            builtin_modules.update(alias.asname or alias.name for alias in node.names if alias.name == 'builtins')
        elif isinstance(node, ast.ImportFrom) and node.module in ('operator', 'inspect'):
            imported.update((alias.asname or alias.name, 'builtin:' + alias.name)
                            for alias in node.names if alias.name in reflective)
        elif isinstance(node, ast.ImportFrom) and node.module == 'builtins':
            imported.update((alias.asname or alias.name, 'builtin:' + alias.name)
                            for alias in node.names if alias.name in builtins)
    helpers = {node.name: node for node in nodes
               if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}

    def spelling(node):
        if isinstance(node, ast.Name):
            return node.id
        if isinstance(node, ast.Attribute):
            base = spelling(node.value)
            return base + '.' + node.attr if base else ''
        return ''

    def helper(node):
        function = helpers.get(spelling(node.func))
        if function is None and isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name) and node.func.value.id == 'self':
            function = helpers.get(node.func.attr)
        return function

    def choose(values):
        return 'service' if 'service' in values else sorted(values)[0] if values else None

    def store_key(node):
        return (isinstance(node, ast.Constant) and node.value == 'store'
                or spelling(node) in store_names)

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
        if isinstance(node, ast.Attribute) and node.attr in reflective:
            return 'builtin:' + node.attr
        if isinstance(node, ast.Attribute) and node.attr == '__dict__' and role(node.value) == 'service':
            return 'service_map'
        if isinstance(node, ast.Attribute) and node.attr in SERVICES:
            return 'service'
        if isinstance(node, ast.NamedExpr): return role(node.value)
        if isinstance(node, ast.Call):
            if node.args and role(node.func) == 'builtin:vars' and role(node.args[0]) == 'service':
                return 'service_map'
            if node.args and role(node.func) == 'builtin:attrgetter' and store_key(node.args[0]):
                return 'store_getter'
            if len(node.args) >= 2 and role(node.func) == 'builtin:getattr' and isinstance(node.args[1], ast.Constant):
                if node.args[1].value in SERVICES: return 'service'
            function = helper(node)
            if function is not None: return choose(returned.get(id(function), set()))
        return None

    def container(node, seen=frozenset()):
        name = spelling(node)
        if name in containers and name not in seen:
            return container(containers[name], seen | {name})
        return node

    def bind(target, value):
        expanded = container(value)
        if isinstance(target, (ast.Tuple, ast.List)):
            if isinstance(expanded, (ast.Tuple, ast.List)) and len(target.elts) == len(expanded.elts):
                for part, member in zip(target.elts, expanded.elts): bind(part, member)
            else:
                for part in target.elts: bind(part, value)
        elif isinstance(target, ast.Starred): bind(target.value, value)
        else:
            name = spelling(target)
            if name:
                if store_key(value): store_names.add(name)
                result = role(value)
                if result: roles.setdefault(name, set()).add(result)
                if isinstance(expanded, (ast.Tuple, ast.List)): containers[name] = expanded

    def local_returns(function):
        def visit(node):
            if isinstance(node, ast.Return): yield node
            for child in ast.iter_child_nodes(node):
                if not isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
                    yield from visit(child)
        return tuple(visit(function))
    returns = {id(function): local_returns(function) for function in helpers.values()}

    # A finite source unit has a finite number of assignment/parameter names.
    # Monotone union avoids an overwrite hiding a capability-bearing alias.
    roles = {}
    for _ in range(len(nodes) + 1):
        before = (dict(aliases), {key: set(value) for key, value in returned.items()}, dict(containers), frozenset(store_names))
        for node in nodes:
            if isinstance(node, (ast.Assign, ast.AnnAssign)):
                for target in node.targets if isinstance(node, ast.Assign) else [node.target]: bind(target, node.value)
            elif isinstance(node, ast.NamedExpr): bind(node.target, node.value)
            elif isinstance(node, (ast.For, ast.AsyncFor, ast.comprehension)):
                values = container(node.iter)
                for member in values.elts if isinstance(values, (ast.Tuple, ast.List)) else (values,): bind(node.target, member)
            elif isinstance(node, (ast.With, ast.AsyncWith)):
                for item in node.items:
                    if item.optional_vars is not None: bind(item.optional_vars, item.context_expr)
            if isinstance(node, ast.Call):
                function = helper(node)
                if function:
                    parameters = function.args.posonlyargs + function.args.args
                    if isinstance(node.func, ast.Attribute) and parameters and parameters[0].arg == 'self':
                        parameters = parameters[1:]
                    for parameter, argument in zip(parameters, node.args):
                        if store_key(argument): store_names.add(parameter.arg)
                        value = role(argument)
                        if value:
                            roles.setdefault(parameter.arg, set()).add(value)
                    for keyword in node.keywords:
                        if keyword.arg and store_key(keyword.value): store_names.add(keyword.arg)
                        value = role(keyword.value)
                        if keyword.arg and value:
                            roles.setdefault(keyword.arg, set()).add(value)
        # Service provenance wins an ambiguous alias; refusing is conservative.
        aliases = {name: choose(values) for name, values in roles.items()}
        for function in helpers.values():
            for statement in returns[id(function)]:
                value = role(statement.value)
                if value: returned.setdefault(id(function), set()).add(value)
        if before == (aliases, returned, containers, frozenset(store_names)): break

    def host_class(node):
        current = parents.get(id(node))
        while current is not None:
            if isinstance(current, ast.ClassDef): return current.name in HOST_CLASS_NAMES
            current = parents.get(id(current))
        return False

    def proof_ownership_literal(node):
        if path != 'alone.py' or node.value != '_Host__store': return False
        call = parents.get(id(node)); statement = parents.get(id(call))
        function = parents.get(id(statement)); owner = parents.get(id(function))
        return (isinstance(owner, ast.ClassDef) and owner.name == '_Host'
                and isinstance(function, ast.FunctionDef) and function.name == '__init__'
                and function.body == [statement] and isinstance(statement, ast.Expr)
                and ast.unparse(call) == "object.__setattr__(self, '_Host__store', store)")

    failures = set()
    for node in nodes:
        if isinstance(node, ast.Subscript) and role(node.value) == 'service_map' and store_key(node.slice):
            failures.add((node.lineno, 'host service.store'))
        if isinstance(node, ast.Call) and node.args:
            if role(node.func) == 'store_getter' and role(node.args[0]) == 'service':
                failures.add((node.lineno, 'host service.store'))
            if (role(node.func) in {'builtin:getattr', 'builtin:__getattribute__', 'builtin:getattr_static'}
                    and len(node.args) >= 2 and store_key(node.args[1]) and role(node.args[0]) == 'service'):
                failures.add((node.lineno, 'host service.store'))
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            value = node.value
            service_store = any(value.endswith(service + '.store') and (value == service + '.store' or value[-len(service + '.store') - 1] == '.') for service in SERVICES)
            if (value in ESCAPES | REFLECTION_ESCAPES or MANGLED_STORE.fullmatch(value) or service_store) and not proof_ownership_literal(node):
                failures.add((node.lineno, value))
        member = None
        receiver = None
        if isinstance(node, ast.Attribute):
            member, receiver = node.attr, node.value
        elif (isinstance(node, ast.Call) and len(node.args) >= 2
              and role(node.func) in {'builtin:' + name for name in builtins}
              and isinstance(node.args[1], ast.Constant)
              and isinstance(node.args[1].value, str)):
            member, receiver = node.args[1].value, node.args[0]
        if member in ESCAPES | REFLECTION_ESCAPES or member and MANGLED_STORE.fullmatch(member):
            failures.add((node.lineno, member))
        elif member == '__store' and host_class(node): failures.add((node.lineno, '__store'))
        elif member == 'store' and role(receiver) == 'service':
            failures.add((node.lineno, 'host service.store'))
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name in REFLECTION_ESCAPES: failures.add((node.lineno, alias.name))
    return sorted(failures)


class OwnerClientSourceTests(unittest.TestCase):
    def test_no_bridge_module_reads_hidden_host_capabilities(self):
        failures = []
        for path, tree in product_trees().items():
            if PACKAGE not in path.parents:
                continue
            failures.extend((path.relative_to(PACKAGE).as_posix(), line, reason)
                            for line, reason in capability_escape_failures(tree, path=path.relative_to(PACKAGE / 'src' / 'duplum').as_posix()))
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

    def test_sensitive_literal_names_are_refused_independently_of_lookup_syntax(self):
        members = (*sorted(ESCAPES), '_BridgeHost__store', '_Requests__store',
                   'requests.store', 'store.attachments.store', 'reservation.store', 'owner_pin.store')
        for member in members:
            sources = (
                'name = ' + repr(member),
                'name = ' + repr(member) + '\nresult = vars(callback)[name]',
                'name = ' + repr(member) + '\nresult = callback.__dict__[name]',
                'from operator import attrgetter\nresult = attrgetter(' + repr(member) + ')(callback)',
                'result = object.__getattribute__(callback, ' + repr(member) + ')',
                'import inspect\nresult = inspect.getattr_static(callback, ' + repr(member) + ')',
                'def read(value, name):\n    return getattr(value, name)\nresult = read(callback, ' + repr(member) + ')',
            )
            for source in sources:
                with self.subTest(member=member, source=source):
                    self.assertIn(member, [reason for _, reason in capability_escape_failures(ast.parse(source))])

    def test_ordinary_binding_forms_preserve_each_service_alias(self):
        for service in SERVICES:
            expression = 'store.' + service
            sources = (
                'service, other = ' + expression + ', 1\nresult = service.store',
                '[other, service] = [1, ' + expression + ']\nresult = service.store',
                'pair = (' + expression + ', 1)\nservice, other = pair\nresult = service.store',
                'other, (service, last) = 1, (' + expression + ', 2)\nresult = service.store',
                'for service in [' + expression + ']:\n    result = service.store',
                'for service, other in [(' + expression + ', 1)]:\n    result = service.store',
                'with ' + expression + ' as service:\n    result = service.store',
                'if (service := ' + expression + '):\n    result = service.store',
            )
            for source in sources:
                with self.subTest(service=service, source=source):
                    self.assertEqual([reason for _, reason in capability_escape_failures(ast.parse(source))], ['host service.store'])

    def test_literal_reflection_on_service_receivers_is_refused(self):
        for service in SERVICES:
            value = 'store.' + service
            cases = (
                "result = vars(" + value + ")['store']",
                "result = " + value + ".__dict__['store']",
                "field = 'store'\nresult = vars(" + value + ")[field]",
                "from operator import attrgetter as read\ngetter = read('store')\nresult = getter(" + value + ")",
                "result = object.__getattribute__(" + value + ", 'store')",
                "import inspect\nresult = inspect.getattr_static(" + value + ", 'store')",
                "def read(value, field):\n    return vars(value)[field]\nresult = read(" + value + ", 'store')",
                "def read(value, field):\n    return getattr(value, field)\nresult = read(" + value + ", 'store')",
            )
            for source in cases:
                with self.subTest(service=service, source=source):
                    self.assertIn('host service.store', [reason for _, reason in capability_escape_failures(ast.parse(source))])
        self.assertEqual(capability_escape_failures(ast.parse("result = vars(plain)['store']")), [])
        self.assertEqual(capability_escape_failures(ast.parse("result = getattr(plain, 'store')")), [])

    def test_simple_named_return_chains_preserve_service_provenance(self):
        sources = (
            'def read(owner):\n    return owner.requests\nresult = read(store).store',
            'def first(owner):\n    return owner.attachments\ndef second(owner):\n    return first(owner)\nresult = second(store).store',
            'class Reader:\n    def service(self):\n        return self.store.owner_pin\n    def read(self):\n        return self.service().store',
            'def identity(value):\n    return value\nresult = identity(store.reservation).store',
        )
        for source in sources:
            with self.subTest(source=source):
                self.assertEqual([reason for _, reason in capability_escape_failures(ast.parse(source))], ['host service.store'])

    def test_host_named_private_store_reads_and_writes_are_refused(self):
        for name in HOST_CLASS_NAMES:
            for statement in ('result = held.__store', 'held.__store = value'):
                source = 'class ' + name + ':\n    def use(self, held, value):\n        ' + statement
                with self.subTest(name=name, statement=statement):
                    self.assertEqual([reason for _, reason in capability_escape_failures(ast.parse(source))], ['__store'])
        self.assertEqual(capability_escape_failures(ast.parse('class LocalProof:\n    def use(self):\n        return self.__store')), [])

    def test_exact_proof_ownership_write_is_not_a_private_read_exemption(self):
        source = "class _Host:\n    def __init__(self, store):\n        object.__setattr__(self, '_Host__store', store)\n"
        self.assertEqual(capability_escape_failures(ast.parse(source), path='alone.py'), [])
        self.assertTrue(capability_escape_failures(ast.parse(source), path='fictional.py'))
        self.assertTrue(capability_escape_failures(ast.parse(source + "name = '_Host__store'\n"), path='alone.py'))
        self.assertTrue(capability_escape_failures(ast.parse(source.replace('        object.', '        pass\n        object.')), path='alone.py'))

    def test_fixed_reflection_routes_do_not_need_an_escape_constant(self):
        for source in ('import inspect\ninspect.getclosurevars(callback)',
                       'from inspect import getclosurevars as inspect_callback\ninspect_callback(callback)',
                       'callback.__reduce__()', 'callback.__reduce_ex__(4)', 'result = callback.__func__'):
            with self.subTest(source=source):
                self.assertTrue(capability_escape_failures(ast.parse(source)))

    def test_runtime_built_names_remain_an_explicit_limit(self):
        self.assertEqual(capability_escape_failures(ast.parse("result = getattr(callback, '__se' + 'lf__')")), [])
        self.assertEqual(capability_escape_failures(ast.parse('own = vars(plain)')), [])

    @unittest.skipUnless((ROOT / 'src' / 'officer_messaging.py').is_file(), 'host capability source is outside the isolated package')
    def test_host_capability_class_names_match_the_existing_store_holders(self):
        expected = {
            'officer_messaging.py': {'BridgeHost', '_Requests', '_Reservation'},
            'claude_delivery_host.py': {'OwnerPin', 'Attachments'},
        }
        found = set()
        for file, names in expected.items():
            tree = ast.parse((ROOT / 'src' / file).read_text(encoding='utf-8'))
            actual = {node.name for node in tree.body if isinstance(node, ast.ClassDef)
                      and any(isinstance(part, ast.Attribute) and isinstance(part.value, ast.Name)
                              and part.value.id == 'self' and part.attr in ('store', '__store') for part in ast.walk(node))}
            self.assertEqual(actual, names)
            found.update(actual)
        self.assertEqual(found, HOST_CLASS_NAMES)

    def test_a_bridge_object_own_store_and_normal_service_calls_stay_valid(self):
        source = ('class Bridge:\n    def read(self):\n        own = self.store\n'
                  '        service = own.requests\n        return service.rows()\n')
        self.assertEqual(capability_escape_failures(ast.parse(source)), [])



DORMANT_HOST_MODULES = frozenset({'officer_owner_admission', 'officer_owner_mirror',
                                  'native_discovery',      # D1.1: the bridge's discovery from native records
                                  'discovery_interest',    # D1.2: the host's frames under a lease, and the view
                                  'discovery_observation'})  # D1.2: the host's frame
DORMANT_ENTRIES = frozenset({'officer_owner_admission.initialize', 'officer_owner_admission.HostAdmissions',
                             'officer_owner_mirror.initialize', 'officer_owner_mirror.HostMirror',
                             'native_discovery.ProviderFacts', 'native_discovery.claude_rows',
                             'discovery_interest.Interest', 'discovery_interest.DiscoveryView',
                             'discovery_interest.FrameDirectory',
                             'discovery_observation.frame', 'discovery_observation.wire'})


def dormant_name(name):
    """A dormant module's bare name, however the import spells it: `duplum.native_discovery`, `.native_discovery`."""
    last = (name or '').rsplit('.', 1)[-1]
    return last if last in DORMANT_HOST_MODULES else None


def dormant_host_entries(tree, path):
    """Literal module imports and finite assignment/getattr entry aliases only."""
    aliases, imported = {}, []
    nodes = tuple(ast.walk(tree))
    parents = {id(child): parent for parent in nodes for child in ast.iter_child_nodes(parent)}
    def owner(node):
        names, current = [], parents.get(id(node))
        while current is not None:
            if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                names.append(current.name)
            current = parents.get(id(current))
        return '.'.join(reversed(names)) or '<module>'
    module = Path(path).stem
    if module in DORMANT_HOST_MODULES:
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.ClassDef)):
                aliases[node.name] = module + '.' + node.name
    for node in nodes:
        if isinstance(node, ast.Import):
            for item in node.names:
                if dormant_name(item.name):
                    imported.append((path, owner(node), dormant_name(item.name)))
                    aliases[item.asname or item.name] = dormant_name(item.name)
        elif isinstance(node, ast.ImportFrom) and dormant_name(node.module):
            imported.append((path, owner(node), dormant_name(node.module)))
            aliases.update((item.asname or item.name, dormant_name(node.module) + '.' + item.name)
                           for item in node.names)
        elif isinstance(node, ast.ImportFrom) and any(dormant_name(item.name) for item in node.names):
            for item in node.names:                       # `from duplum import native_discovery`, `from . import ...`
                if dormant_name(item.name):
                    imported.append((path, owner(node), dormant_name(item.name)))
                    aliases[item.asname or item.name] = dormant_name(item.name)
        elif (isinstance(node, ast.Call) and isinstance(node.func, (ast.Name, ast.Attribute))
              and (node.func.id if isinstance(node.func, ast.Name) else node.func.attr) in ('__import__', 'import_module')
              and node.args and isinstance(node.args[0], ast.Constant)
              and node.args[0].value in DORMANT_HOST_MODULES):
            imported.append((path, owner(node), node.args[0].value))
    def value(node):
        if isinstance(node, ast.Name): return aliases.get(node.id, node.id)
        if isinstance(node, ast.Attribute): return value(node.value) + '.' + node.attr
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == 'getattr'
                and len(node.args) >= 2 and isinstance(node.args[1], ast.Constant)
                and isinstance(node.args[1].value, str)):
            return value(node.args[0]) + '.' + node.args[1].value
        if (isinstance(node, ast.Call) and isinstance(node.func, (ast.Name, ast.Attribute))
                and (node.func.id if isinstance(node.func, ast.Name) else node.func.attr) in ('__import__', 'import_module')
                and node.args and isinstance(node.args[0], ast.Constant)
                and node.args[0].value in DORMANT_HOST_MODULES):
            return node.args[0].value
        return ''
    assignments = [node for node in nodes if isinstance(node, (ast.Assign, ast.AnnAssign))]
    for _ in range(len(assignments) + 1):
        before = dict(aliases)
        for node in assignments:
            resolved = value(node.value)
            if resolved.split('.', 1)[0] in DORMANT_HOST_MODULES:
                for target in node.targets if isinstance(node, ast.Assign) else [node.target]:
                    if isinstance(target, ast.Name): aliases[target.id] = resolved
        if aliases == before: break
    calls = [(path, owner(node), value(node.func)) for node in nodes
             if isinstance(node, ast.Call) and value(node.func) in DORMANT_ENTRIES]
    return imported, calls


DISCOVERY_NAME = re.compile(r'(?:\.+|duplum\.)?native_discovery(?:\.[A-Za-z_][A-Za-z0-9_]*)*')
DISCOVERY_HOME = 'duplum/src/duplum/native_discovery.py'


def static_text(node):
    """The text of a string constant, or of string constants joined by + or in an f-string whose fields are plain
    string constants; None for anything only known at run time."""
    if isinstance(node, ast.Constant):
        return node.value if isinstance(node.value, str) else None
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = static_text(node.left), static_text(node.right)
        return None if left is None or right is None else left + right
    if isinstance(node, ast.FormattedValue) and node.conversion == -1 and node.format_spec is None:
        return static_text(node.value)
    if isinstance(node, ast.JoinedStr):
        parts = [static_text(value) for value in node.values]
        return None if None in parts else ''.join(parts)
    return None


def native_discovery_mentions(tree, path):
    """Every string that names the dormant discovery module in a spelling an import could use (bare, dotted,
    relative: a deferred import_module or __import__ needs one), written as one constant or built from constants,
    and every attribute access native_discovery on a name the module binds to the duplum package by an import. A
    name built at run time from variables is outside what a static census can see. Plain AST fields only,
    unchanged across Python versions."""
    package = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.asname is None and (alias.name == 'duplum' or alias.name.startswith('duplum.')):
                    package.add('duplum')
                elif alias.asname is not None and alias.name == 'duplum':
                    package.add(alias.asname)
    found = []
    for node in ast.walk(tree):
        text = static_text(node) if isinstance(node, (ast.Constant, ast.BinOp, ast.JoinedStr)) else None
        if text is not None and DISCOVERY_NAME.fullmatch(text):
            found.append((path, 'name', text))
        elif (isinstance(node, ast.Attribute) and node.attr == 'native_discovery'
              and isinstance(node.value, ast.Name) and node.value.id in package):
            found.append((path, 'attribute', node.value.id + '.native_discovery'))
    return found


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
        cls.trees = product_trees()
        cls.host = cls.trees[ROOT / 'src' / 'officer_messaging.py']
        cls.page = cls.trees[ROOT / 'src' / 'peer_admin_host.py']
        cls.wake = cls.trees[ROOT / 'src' / 'officer_wake.py']
        cls.host_functions = functions(cls.host)
        cls.page_functions = functions(cls.page)

    def test_dormant_host_modules_have_only_the_named_internal_import_and_entrypoints(self):
        imports, calls = [], []
        for folder, prefix in ((ROOT / 'src', 'src/'), (PACKAGE / 'src' / 'duplum', 'duplum/src/duplum/')):
            for path in sorted(folder.rglob('*.py')):
                relative = prefix + path.relative_to(folder).as_posix()
                found_imports, found_calls = dormant_host_entries(self.trees[path], relative)
                imports.extend(found_imports)
                calls.extend(found_calls)
        self.assertEqual(sorted(imports), [('duplum/src/duplum/discovery_interest.py', '<module>', 'native_discovery'),
                                           ('src/officer_owner_admission.py', '<module>', 'officer_owner_mirror')])
        self.assertEqual(sorted(calls), [
            ('src/discovery_observation.py', 'wire', 'discovery_observation.frame'),
            ('src/officer_owner_admission.py', 'HostAdmissions.__init__', 'officer_owner_mirror.HostMirror'),
            ('src/officer_owner_admission.py', 'initialize', 'officer_owner_mirror.initialize'),
        ])

    def test_no_product_code_names_the_dormant_discovery_module(self):
        found = []
        for folder, prefix in ((ROOT / 'src', 'src/'), (PACKAGE / 'src' / 'duplum', 'duplum/src/duplum/')):
            for path in sorted(folder.rglob('*.py')):
                relative = prefix + path.relative_to(folder).as_posix()
                if relative != DISCOVERY_HOME:
                    found.extend(native_discovery_mentions(self.trees[path], relative))
        self.assertEqual(found, [])

    def test_the_discovery_matcher_catches_every_spelling_and_allows_the_rest(self):
        caught = {
            "def f():\n    importlib.import_module('duplum.native_discovery')\n": 'name',
            "def f():\n    __import__('duplum.native_discovery', fromlist=['ProviderFacts'])\n": 'name',
            "def f():\n    import_module('.native_discovery', 'duplum')\n": 'name',
            "def f():\n    return getattr(duplum, 'native_discovery')\n": 'name',
            "name = 'native_discovery'\n": 'name',
            "where = 'duplum.native_discovery.ProviderFacts'\n": 'name',
            "import duplum.native_discovery\ndef f():\n    duplum.native_discovery.ProviderFacts()\n": 'attribute',
            "import duplum as d\ndef f():\n    d.native_discovery.ProviderFacts()\n": 'attribute',
            "def f():\n    importlib.import_module('duplum.native_' + 'discovery')\n": 'name',
            "def f():\n    importlib.import_module(f'duplum.{\"native_\"}discovery')\n": 'name',
        }
        for source, kind in caught.items():
            with self.subTest(source=source):
                kinds = {found[1] for found in native_discovery_mentions(ast.parse(source), 'x.py')}
                self.assertIn(kind, kinds)
        for source in ("text = 'native_discovery_extra'\n", "text = 'my_native_discovery'\n",
                       "other.native_discovery.x()\n", "text = 'Discovery from native records'\n",
                       "duplum = Fictional()\nduplum.native_discovery = 1\n", "text = 'native_' + suffix\n",
                       "text = f'native_{suffix}'\n",
                       "text = 'native discovery'\n"):
            with self.subTest(source=source):
                self.assertEqual(native_discovery_mentions(ast.parse(source), 'x.py'), [])

    def test_dormant_entrypoint_aliases_are_recorded_without_granting_a_live_caller(self):
        cases = (
            'import officer_owner_admission as dormant\nentry = dormant.initialize\nentry(store)',
            'from officer_owner_admission import initialize as start\nstart(store)',
            'import officer_owner_admission as dormant\ngetattr(dormant, "initialize")(store)',
            'dormant = __import__("officer_owner_admission")\ndormant.initialize(store)',
        )
        for source in cases:
            with self.subTest(source=source):
                imports, calls = dormant_host_entries(ast.parse(source), 'src/fictional.py')
                self.assertEqual(imports, [('src/fictional.py', '<module>', 'officer_owner_admission')])
                self.assertEqual(calls, [('src/fictional.py', '<module>', 'officer_owner_admission.initialize')])
        for entry in sorted(DORMANT_ENTRIES):
            _, calls = dormant_host_entries(ast.parse(entry + '(store)'), 'src/fictional.py')
            self.assertEqual(calls, [('src/fictional.py', '<module>', entry)])

    def test_report_statement_owners_are_host_only_and_all_writes_use_counted_execute(self):
        path = ROOT / 'src' / 'officer_owner_mirror.py'
        tree = self.trees[path]
        owners = functions(tree)
        ddl = next(node.value for node in tree.body if isinstance(node, ast.Assign)
                   and any(isinstance(target, ast.Name) and target.id == '_DDL' for target in node.targets))
        declarations = ast.literal_eval(ddl)
        self.assertIn('owner_mirror_reports', declarations)
        self.assertEqual(declarations['owner_mirror_reports'],
                         'CREATE TABLE owner_mirror_reports (id TEXT NOT NULL, hash TEXT NOT NULL, '
                         'rev INTEGER NOT NULL, reason TEXT NOT NULL, first_at REAL NOT NULL, expiry REAL NOT NULL, '
                         'PRIMARY KEY(id,hash,rev,reason))')
        actual = []
        for owner, function in owners.items():
            for node in ast.walk(function):
                if (isinstance(node, ast.Call) and node.args and isinstance(node.args[0], ast.Constant)
                        and isinstance(node.args[0].value, str) and 'owner_mirror_reports' in node.args[0].value):
                    actual.append((owner, ast.unparse(node.func), node.args[0].value.split()[0]))
                    if node.args[0].value.split()[0] != 'SELECT':
                        self.assertEqual(ast.unparse(node.func), 'self._execute')
                        self.assertEqual(len(node.args), 3)
                        self.assertEqual(ast.unparse(node.args[2]), 'proof')
        self.assertEqual(sorted(actual), [
            ('HostMirror._prune_reports', 'self._execute', 'DELETE'),
            ('HostMirror.report', 'self._execute', 'DELETE'),
            ('HostMirror.report', 'self._execute', 'INSERT'),
            ('HostMirror.reports', 'self.conn.execute', 'SELECT'),
        ])
        self.assertEqual(call_arguments(owners['HostMirror._execute'], 'self.conn.execute'), [('sql', 'parameters')])
        self.assertEqual(call_arguments(owners['HostMirror._execute'], 'proof.record'), [('cursor',)])
        self.assertEqual(call_arguments(owners['initialize'], 'conn.execute').count(('declaration',)), 1)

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

    def test_admission_record_has_one_settlement_caller_and_borrows_only_its_existing_region(self):
        path = ROOT / 'src' / 'officer_owner_admission.py'
        tree = self.trees[path]
        scopes = functions(tree)
        wrapper = scopes['HostAdmissions.admission_record']
        body = wrapper.body[1:] if isinstance(wrapper.body[0], ast.Expr) and isinstance(wrapper.body[0].value, ast.Constant) else wrapper.body
        self.assertEqual(len(body), 2)
        self.assertIsInstance(body[0], ast.If)
        self.assertEqual(ast.unparse(body[0].test), 'self.store.db.in_transaction')
        self.assertEqual(len(body[0].body), 1)
        self.assertIsInstance(body[0].body[0], ast.Raise)
        self.assertIsInstance(body[0].body[0].exc, ast.Call)
        self.assertEqual(ast.unparse(body[0].body[0].exc.func), 'ProtocolError')
        self.assertEqual(body[0].orelse, [])
        self.assertIsInstance(body[1], ast.Return)
        self.assertEqual(ast.unparse(body[1].value), 'bridge.record(ident, digest)')
        self.assertFalse(any(isinstance(node, (ast.With, ast.AsyncWith)) for node in ast.walk(wrapper)))
        references = []
        for folder in (ROOT / 'src', PACKAGE / 'src' / 'duplum'):
            for source in sorted(folder.rglob('*.py')):
                parsed = self.trees[source]
                for node in ast.walk(parsed):
                    if isinstance(node, ast.Attribute) and node.attr == 'admission_record':
                        references.append((source, ast.unparse(node)))
                    elif isinstance(node, ast.Constant) and node.value == 'admission_record':
                        references.append((source, 'literal lookup'))
        self.assertEqual(references, [(path, 'self.admission_record')])
        settle = scopes['HostAdmissions.settle']
        calls = [node for node in ast.walk(settle) if isinstance(node, ast.Call)
                 and ast.unparse(node.func) == 'self.admission_record']
        self.assertEqual(len(calls), 1)
        call = calls[0]
        self.assertEqual(tuple(ast.unparse(argument) for argument in call.args), ('ident', "meta['hash']", 'bridge'))
        parents = {id(child): parent for parent in ast.walk(settle) for child in ast.iter_child_nodes(parent)}
        current, regions = call, []
        while id(current) in parents:
            current = parents[id(current)]
            if isinstance(current, ast.With): regions.append(current)
        self.assertEqual([tuple(ast.unparse(item.context_expr) for item in region.items) for region in regions],
                         [('self.store.lock', 'bridge.lock')])
        outer = regions[0]
        record_statement = next(index for index, statement in enumerate(outer.body) if call in tuple(ast.walk(statement)))
        writer_statement = next(index for index, statement in enumerate(outer.body) if isinstance(statement, ast.With)
                                and any(ast.unparse(item.context_expr) == 'self._writer()' for item in statement.items))
        self.assertLess(record_statement, writer_statement)
        self.assertEqual(call_arguments(settle, 'bridge.record'), [])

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
