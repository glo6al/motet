"""Bounded storage regression fence, not runtime isolation or Python flow analysis."""
import ast
import hashlib
import sys
import types
from contextvars import ContextVar
from threading import Event, RLock, Thread
from collections import Counter, OrderedDict, deque
from copy import copy, deepcopy
from pathlib import Path, PurePosixPath, PureWindowsPath
import unittest

from duplum import storage_access as access

PACKAGE = Path(__file__).resolve().parents[1]
ROOT = PACKAGE.parent


def _call_name(node):
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        prefix = _call_name(node.value)
        return prefix + '.' + node.attr if prefix else None
    if isinstance(node, ast.Call):
        prefix = _call_name(node.func)
        return prefix + '()' if prefix else None
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return repr(node.value)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _call_name(node.left), _call_name(node.right)
        return '(' + left + ' + ' + right + ')' if left and right else None
    if (isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant)
            and isinstance(node.slice.value, str)):
        prefix = _call_name(node.value)
        return prefix + '[' + repr(node.slice.value) + ']' if prefix else None
    return None


def source_facts(source, module_path=None):
    """A captured execute/cursor attribute is raw even when not immediately called."""
    syntax = _SYNTAX_CONTEXT.get()
    if syntax is not None and isinstance(source, (str, bytes)):
        return syntax.source_facts(source, module_path)
    tree = ast.parse(source)
    scopes, raw, calls = {}, {}, {}

    def walk(node, prefix=(), owner='<module>'):
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            prefix += (node.name,)
            owner = '.'.join(prefix)
            scopes[owner] = node
        if isinstance(node, ast.Attribute) and node.attr in access.RAW_OPERATIONS:
            raw.setdefault(owner, []).append(node.lineno)
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                and node.func.id in ('getattr', 'hasattr') and len(node.args) >= 2
                and isinstance(node.args[1], ast.Constant)
                and node.args[1].value in access.RAW_OPERATIONS):
            raw.setdefault(owner, []).append(node.lineno)
        if isinstance(node, ast.Call):
            call = _call_name(node.func)
            if call is None and module_path is not None:
                structural = ast.unparse(node.func)
                if structural in access.STRUCTURAL_CLOSED_CALLS.get((module_path, owner), ()):
                    call = structural
            calls.setdefault(owner, []).append((node.lineno, call))
        for child in ast.iter_child_nodes(node):
            walk(child, prefix, owner)
    walk(tree)
    return scopes, raw, calls


def isolated_owner_source(scopes, name, statement=None):
    """Copy one exact owner and its original function/class ancestor headers."""
    node = deepcopy(scopes[name])
    if statement is not None:
        node.body.insert(0, ast.parse(statement).body[0])
    parts = name.split('.')
    for end in range(len(parts) - 1, 0, -1):
        parent = deepcopy(scopes['.'.join(parts[:end])])
        parent.body = [node]
        node = parent
    module = ast.Module(body=[node], type_ignores=[])
    return ast.unparse(ast.fix_missing_locations(module)) + '\n'


def isolated_owner_sources(facts, keys, statement=None):
    """Project one AST forest per module, retaining every selected owner.

    Ancestors contribute only their exact headers. Copying an entire class for
    each method and then discarding its siblings makes the proof quadratic.
    A selected outer function already carries its nested owners; inject into
    each selected owner once, including that nested case.
    """
    sources = {}
    for path in sorted({path for path, _ in keys}):
        scopes = facts[path][0]
        wanted = {name for filename, name in keys if filename == path}
        roots, projected = [], {}
        for name in sorted(wanted):
            parts = name.split('.')
            if any('.'.join(parts[:end]) in wanted for end in range(1, len(parts))):
                continue
            for end in range(1, len(parts) + 1):
                prefix = '.'.join(parts[:end])
                if prefix in projected:
                    continue
                original = scopes[prefix]
                if prefix == name:
                    node = deepcopy(original)
                else:
                    node = copy(original)
                    for field, value in ast.iter_fields(original):
                        if field != 'body':
                            setattr(node, field, deepcopy(value))
                    node.body = []
                projected[prefix] = node
                if end == 1:
                    roots.append(node)
                else:
                    projected['.'.join(parts[:end - 1])].body.append(node)
        module = ast.Module(body=roots, type_ignores=[])
        found = set()
        injected = ast.parse(statement).body[0] if statement is not None else None

        def inject(node, prefix=()):
            if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                prefix += (node.name,)
                owner = '.'.join(prefix)
                if owner in wanted:
                    found.add(owner)
                    if injected is not None:
                        node.body.insert(0, deepcopy(injected))
            for child in ast.iter_child_nodes(node):
                inject(child, prefix)
        inject(module)
        if found != wanted:
            raise AssertionError('An owner was lost from its source projection.')
        sources[path] = ast.unparse(ast.fix_missing_locations(module)) + '\n'
    return sources


def failure_owners(failures, reason):
    """Keep each owner's own failure required when mutations are checked together."""
    return {details[:2] for kind, details in failures
            if kind == reason and isinstance(details, tuple) and len(details) >= 2}


# The checker is loaded under several test-only module names. Share syntax, not
# policy decisions, between those loaders; source content is part of every key.
_SYNTAX_MODULE = '_duplum_storage_contract_syntax_cache'
if _SYNTAX_MODULE not in sys.modules:
    _syntax_module = types.ModuleType(_SYNTAX_MODULE)
    _syntax_module.entries = OrderedDict()
    _syntax_module.lock = RLock()
    sys.modules[_SYNTAX_MODULE] = _syntax_module
_SYNTAX_ENTRIES = sys.modules[_SYNTAX_MODULE].entries
_SYNTAX_LOCK = sys.modules[_SYNTAX_MODULE].lock
_SYNTAX_LIMIT = 256


class _ParsedSyntax:
    """Private read-only syntax indexes; permissions and verdicts are never cached."""
    def __init__(self, original, persistent=False):
        original = getattr(original, '_storage_raw_ast', original)
        self.__dict__.update({name: value for name, value in vars(original).items()
                              if name not in ('parse', 'walk', 'iter_child_nodes')})
        self.original, self.trees = original, {}
        self.persistent = persistent
        self.indexes = {}

    def parse(self, source, filename='<unknown>', mode='exec', **kwargs):
        # Caller-owned AST inputs must never be cached by identity or pathname.
        if not isinstance(source, (str, bytes)):
            return self.original.parse(source, filename, mode, **kwargs)
        key = (source, filename, mode, tuple(sorted(kwargs.items())))
        if key not in self.trees:
            entry = None
            if self.persistent:
                with _SYNTAX_LOCK:
                    entry = _SYNTAX_ENTRIES.get(key)
                    if entry is not None:
                        _SYNTAX_ENTRIES.move_to_end(key)
            if entry is None:
                tree = self.original.parse(source, filename, mode, **kwargs)
                children = {}
                queue = [tree]
                while queue:
                    node = queue.pop()
                    if node in children:
                        continue
                    children[node] = tuple(self.original.iter_child_nodes(node))
                    queue.extend(children[node])
                entry = tree, children, {}, {}, {}
                if self.persistent:
                    with _SYNTAX_LOCK:
                        _SYNTAX_ENTRIES[key] = entry
                        if len(_SYNTAX_ENTRIES) > _SYNTAX_LIMIT:
                            _SYNTAX_ENTRIES.popitem(last=False)
            self.trees[key] = entry[0]
            for node in entry[1]:
                self.indexes[node] = entry
        return self.trees[key]

    def source_facts(self, source, module_path):
        tree = self.parse(source)
        entry = self.indexes[tree]
        if 'events' not in entry[4]:
            scopes, raw_tokens, call_tokens, symbols = [], [], [], set()

            def collect(node, prefix=(), owner='<module>'):
                if isinstance(node, self.Name):
                    symbols.add(node.id)
                elif isinstance(node, self.Attribute):
                    symbols.add(node.attr)
                elif isinstance(node, self.Constant) and isinstance(node.value, str):
                    symbols.add(node.value)
                elif isinstance(node, self.alias):
                    symbols.update(node.name.split('.'))
                    if node.asname is not None:
                        symbols.add(node.asname)
                if isinstance(node, (self.ClassDef, self.FunctionDef, self.AsyncFunctionDef)):
                    prefix += (node.name,)
                    owner = '.'.join(prefix)
                    scopes.append((owner, node))
                if isinstance(node, self.Attribute):
                    raw_tokens.append((owner, node.lineno, node.attr))
                if isinstance(node, self.Call):
                    if (isinstance(node.func, self.Name) and node.func.id in ('getattr', 'hasattr')
                            and len(node.args) >= 2 and isinstance(node.args[1], self.Constant)):
                        raw_tokens.append((owner, node.lineno, node.args[1].value))
                    name = _call_name(node.func)
                    structural = self.original.unparse(node.func) if name is None else None
                    call_tokens.append((owner, node.lineno, name, structural))
                for child in entry[1][node]:
                    collect(child, prefix, owner)
            collect(tree)
            entry[4]['events'] = (tuple(scopes), tuple(raw_tokens), tuple(call_tokens),
                                  frozenset(symbols))
        scope_tokens, raw_tokens, call_tokens, _ = entry[4]['events']
        # These classifications remain policy decisions on every invocation.
        scopes, raw, calls = dict(scope_tokens), {}, {}
        for owner, line, operation in raw_tokens:
            if operation in access.RAW_OPERATIONS:
                raw.setdefault(owner, []).append(line)
        for owner, line, name, structural in call_tokens:
            if name is None and module_path is not None:
                if structural in access.STRUCTURAL_CLOSED_CALLS.get((module_path, owner), ()):
                    name = structural
            calls.setdefault(owner, []).append((line, name))
        return scopes, raw, calls

    def has_tokens(self, source, tokens):
        tree = self.parse(source)
        entry = self.indexes[tree]
        if 'events' not in entry[4]:
            self.source_facts(source, None)
        return not entry[4]['events'][3].isdisjoint(tokens)

    def iter_child_nodes(self, node):
        entry = self.indexes.get(node)
        return iter(entry[1][node]) if entry is not None else self.original.iter_child_nodes(node)

    def parents(self, node):
        entry = self.indexes.get(node)
        if entry is None:
            return {child: parent for parent in self.original.walk(node)
                    for child in self.original.iter_child_nodes(parent)}
        if node not in entry[3]:
            entry[3][node] = {child: parent for parent in self.walk(node)
                              for child in entry[1][parent]}
        return entry[3][node]

    def walk(self, node):
        entry = self.indexes.get(node)
        if entry is None:
            return self.original.walk(node)
        if node not in entry[2]:
            result, pending = [], deque([node])
            while pending:
                item = pending.popleft()
                result.append(item)
                pending.extend(entry[1][item])
            entry[2][node] = tuple(result)
        return iter(entry[2][node])


_RAW_AST = ast
_SYNTAX_CONTEXT = ContextVar('storage_contract_syntax', default=None)


class _SyntaxDispatch:
    """Other threads and public fact callers retain fresh caller-owned ASTs."""
    _storage_raw_ast = _RAW_AST

    def __init__(self):
        self.__dict__.update({name: value for name, value in vars(_RAW_AST).items()
                              if name not in ('parse', 'walk', 'iter_child_nodes')})

    def __getattr__(self, name):
        syntax = _SYNTAX_CONTEXT.get()
        if syntax is not None and name in ('parse', 'walk', 'iter_child_nodes'):
            return getattr(syntax, name)
        return getattr(_RAW_AST, name)


ast = _SyntaxDispatch()


def _syntax_parents(tree):
    syntax = _SYNTAX_CONTEXT.get()
    if syntax is not None:
        return syntax.parents(tree)
    return {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}


def _has_syntax_tokens(source, tokens):
    # The uncached checker remains the complete reference traversal. A private
    # scan may avoid a helper walk only when its syntax has no candidate token.
    syntax = _SYNTAX_CONTEXT.get()
    return syntax is None or not isinstance(source, (str, bytes)) or syntax.has_tokens(source, tokens)


def check_storage_access_cached(sources, **options):
    """Cache private syntax by source content, never permissions or verdicts.

    Context-local dispatch keeps public fact trees fresh in other threads. This
    checker returns primitive failures only; no cached AST escapes to its caller.
    """
    token = _SYNTAX_CONTEXT.set(_ParsedSyntax(_RAW_AST, persistent=True))
    try:
        return _check_storage_access(sources, **options)
    finally:
        _SYNTAX_CONTEXT.reset(token)


_OPAQUE_OPERATIONS = frozenset({'blobopen', 'iterdump', 'backup'})
_BACKUP_OWNERS = frozenset({
    ('duplum/src/duplum/offline_records.py', 'OfflineOperations.preflight_snapshot'),
    ('duplum/src/duplum/offline_records.py', 'OfflineOperations.recovery_snapshot'),
})


def _opaque_operations(source):
    """Find direct or literal dynamic raw methods without relying on SQL authorizers."""
    if not _has_syntax_tokens(source, _OPAQUE_OPERATIONS):
        return []
    found = []
    def walk(node, prefix=(), owner='<module>'):
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            prefix += (node.name,)
            owner = '.'.join(prefix)
        if isinstance(node, ast.Attribute) and node.attr in _OPAQUE_OPERATIONS:
            found.append((owner, node.attr, node.lineno))
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                and node.func.id in ('getattr', 'hasattr') and len(node.args) >= 2
                and isinstance(node.args[1], ast.Constant)
                and node.args[1].value in _OPAQUE_OPERATIONS):
            found.append((owner, node.args[1].value, node.lineno))
        for child in ast.iter_child_nodes(node):
            walk(child, prefix, owner)
    walk(ast.parse(source))
    return found


def _connection_context_shape(node):
    if (isinstance(node, ast.FunctionDef) and node.name == 'claude_connection_context'
            and len(node.args.args) == 2):
        expected = ast.parse("""def claude_connection_context(self, mode='shared'):
    if mode == 'shared':
        return self.db
    if mode != 'split':
        raise RequestStorageError(REQUEST_LAYOUT_UNAVAILABLE)
    return self._claude_split_context()
""").body[0]
        body = list(node.body)
        if (body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant)
                and isinstance(body[0].value.value, str)):
            body = body[1:]
        return (not node.decorator_list
                and ast.dump(node.args, include_attributes=False) == ast.dump(expected.args, include_attributes=False)
                and [ast.dump(part, include_attributes=False) for part in body]
                == [ast.dump(part, include_attributes=False) for part in expected.body])
    if (not isinstance(node, ast.FunctionDef) or node.decorator_list
            or any(isinstance(part, ast.Call) for part in ast.walk(node))
            or ast.dump(node.args, include_attributes=False) != ast.dump(
                ast.parse('def boundary(self): pass').body[0].args, include_attributes=False)):
        return False
    body = list(node.body)
    if (body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant)
            and isinstance(body[0].value.value, str)):
        body = body[1:]
    return (len(body) == 1 and isinstance(body[0], ast.Return) and body[0].value is not None
            and ast.dump(body[0].value, include_attributes=False)
            == ast.dump(ast.parse('self.db', mode='eval').body, include_attributes=False))


def _split_connection_boundary_shape(node):
    """One exact D-owned boundary: BEGIN, body and COMMIT share rollback handling."""
    expected = ast.parse("""@contextmanager
def _claude_split_context(self):
    if self.db.in_transaction:
        raise RequestStorageError(REQUEST_LAYOUT_UNAVAILABLE)
    try:
        self.db.execute('BEGIN IMMEDIATE')
        yield self.db
        self.db.commit()
    except BaseException:
        self.db.rollback()
        raise
""").body[0]
    return isinstance(node, ast.FunctionDef) and ast.dump(node, include_attributes=False) == ast.dump(expected, include_attributes=False)


# These two temporary split refusals are removed deliberately by 5b4.
# Shared mode retains its statements and physical transaction ownership.
SPLIT_ANTIGRAVITY_REFUSALS = frozenset({'Messages.poll', 'Messages.report'})

# Removing the one new guard must recover the complete pre-correction method.
# The fixed direct-child index keeps the guard at its actual write boundary,
# after the existing read-only refusals and before claim/result persistence.
SPLIT_ANTIGRAVITY_GUARD_POSITIONS = {'Messages.poll': (8, '8dd356b011aedbaadafe70f98139eef1e8d34ea46033e5e5c7a93bd7192dab7b'), 'Messages.report': (5, 'ae96f404a79990f131c0e992ed584b91a1eb8b9139c4a1b31c9db6a847d80325')}
SPLIT_ANTIGRAVITY_WRITE_CALLS = {
    'Messages.poll': frozenset({'DeliveryRecords._borrowed().antigravity_launch',
                               'DeliveryRecords._borrowed().antigravity_insert_claim'}),
    'Messages.report': frozenset({'DeliveryRecords._borrowed().antigravity_record_result'}),
}


def _split_antigravity_guard(node):
    """Recognize the exact unconditional refusal using common AST fields."""
    if (not isinstance(node, ast.If) or node.orelse or len(node.body) != 1
            or not isinstance(node.test, ast.Compare) or len(node.test.ops) != 1
            or not isinstance(node.test.ops[0], ast.Eq) or len(node.test.comparators) != 1
            or _call_name(node.test.left) != 'self.store.requests.mode'
            or not isinstance(node.test.comparators[0], ast.Constant)
            or node.test.comparators[0].value != 'split'):
        return False
    refusal = node.body[0]
    return (isinstance(refusal, ast.Raise) and refusal.cause is None
            and isinstance(refusal.exc, ast.Call) and isinstance(refusal.exc.func, ast.Name)
            and refusal.exc.func.id == 'RequestStorageError' and not refusal.exc.keywords
            and len(refusal.exc.args) == 1 and isinstance(refusal.exc.args[0], ast.Name)
            and refusal.exc.args[0].id == 'REQUEST_LAYOUT_UNAVAILABLE')


def _antigravity_writer(node):
    if not isinstance(node, ast.With) or len(node.items) != 2:
        return False
    scope, writer = node.items
    return (isinstance(scope.context_expr, ast.Call) and scope.optional_vars is None
            and _call_name(scope.context_expr.func) == 'self._delivery_scope'
            and not scope.context_expr.args and not scope.context_expr.keywords
            and isinstance(writer.context_expr, ast.Call)
            and isinstance(writer.context_expr.func, ast.Name) and writer.context_expr.func.id == 'writer'
            and len(writer.context_expr.args) == 1 and not writer.context_expr.keywords
            and _call_name(writer.context_expr.args[0]) == 'self.store'
            and isinstance(writer.optional_vars, ast.Name) and writer.optional_vars.id == 'proof')


def _antigravity_guard_boundary(writer, index, write_calls):
    """The one direct refusal precedes every named claim/result write."""
    if not _antigravity_writer(writer):
        return False
    guards = [number for number, part in enumerate(writer.body) if _split_antigravity_guard(part)]
    all_guards = sum(_split_antigravity_guard(part) for part in ast.walk(writer))
    writes = [number for number, statement in enumerate(writer.body)
              if any(isinstance(part, ast.Call) and _call_name(part.func) in write_calls
                     for part in ast.walk(statement))]
    return guards == [index] and all_guards == 1 and bool(writes) and min(writes) > index

def _version_independent_boundary_dump(node, omitted=None):
    # Serialize fields explicitly: ast.dump defaults differ across Python
    # versions. Preserve every common empty/optional field; skip only the
    # empty generic-parameter field absent on 3.9 and eager-import is_lazy=0
    # added in 3.15. Active lazy imports and every other field remain pinned.
    def freeze(value):
        if isinstance(value, ast.AST):
            return type(value).__name__, tuple(
                (field, freeze(item)) for field, item in ast.iter_fields(value)
                if not (field == 'type_params' and item == [])
                and not (isinstance(value, (ast.Import, ast.ImportFrom))
                         and field == 'is_lazy' and item == 0))
        if isinstance(value, list): return tuple(freeze(item) for item in value if omitted is None or item is not omitted)
        return value
    return repr(freeze(node))


def _antigravity_split_guard_failures(scopes):
    failures = []
    for owner in sorted(SPLIT_ANTIGRAVITY_REFUSALS):
        if owner not in scopes: continue
        node = scopes[owner]
        writers = [part for part in ast.walk(node) if _antigravity_writer(part)]
        valid = len(writers) == 1
        if valid:
            writer = writers[0]
            index, original = SPLIT_ANTIGRAVITY_GUARD_POSITIONS[owner]
            valid = _antigravity_guard_boundary(writer, index, SPLIT_ANTIGRAVITY_WRITE_CALLS[owner])
            if valid:
                valid = hashlib.sha256(_version_independent_boundary_dump(
                    node, writer.body[index]).encode()).hexdigest() == original
        if not valid: failures.append(('split_antigravity_refusal_guard', owner))
    return failures


def _transaction_state_shape(node):
    if (not isinstance(node, ast.FunctionDef) or node.decorator_list
            or any(isinstance(part, ast.Call) for part in ast.walk(node))
            or ast.dump(node.args, include_attributes=False) != ast.dump(
                ast.parse('def boundary(self): pass').body[0].args, include_attributes=False)):
        return False
    body = list(node.body)
    if (body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant)
            and isinstance(body[0].value.value, str)):
        body = body[1:]
    return (len(body) == 1 and isinstance(body[0], ast.Return) and body[0].value is not None
            and ast.dump(body[0].value, include_attributes=False)
            == ast.dump(ast.parse('self.db.in_transaction', mode='eval').body, include_attributes=False))


def _bare_connection_context(node, key=None):
    names = {'db', 'conn', 'connection'} | set(access.CONNECTION_LOCAL_NAMES.get(key, ()))
    def bare(value):
        if isinstance(value, ast.Name):
            return value.id in names
        if isinstance(value, ast.Attribute):
            return value.attr in {'db', 'conn', 'connection'}
        if isinstance(value, ast.IfExp):
            return bare(value.body) or bare(value.orelse)
        if isinstance(value, ast.BoolOp):
            return any(bare(part) for part in value.values)
        return False
    for part in ast.walk(node):
        if isinstance(part, ast.withitem):
            if bare(part.context_expr):
                return True
    return False


def _raw_call_contract_failures(allowed_calls):
    """Check every callee, including modules absent from a small trial."""
    failures, parsed = [], {}
    for key, callees in allowed_calls.items():
        for callee in callees:
            blocked = True
            if isinstance(callee, str):
                if callee not in parsed:
                    try:
                        tree = ast.parse(callee, mode='eval')
                        parsed[callee] = any(
                            isinstance(node, ast.Name) and node.id in access.RAW_OPERATIONS
                            or isinstance(node, ast.Attribute) and node.attr in access.RAW_OPERATIONS
                            or isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant)
                               and node.slice.value in access.RAW_OPERATIONS
                            for node in ast.walk(tree))
                    except (SyntaxError, TypeError, ValueError):
                        parsed[callee] = True
                blocked = parsed[callee]
            if blocked:
                failures.append(('raw_call_permission', (key, callee)))
    return failures


def _bare_transaction_state(node):
    for part in ast.walk(node):
        if isinstance(part, ast.Attribute) and part.attr == 'in_transaction':
            return True
        if (isinstance(part, ast.Call) and isinstance(part.func, ast.Name)
                and part.func.id in ('getattr', 'hasattr') and len(part.args) >= 2
                and isinstance(part.args[1], ast.Constant)
                and part.args[1].value == 'in_transaction'):
            return True
    return False


def _escaped_connection_context(source):
    names = {name.rsplit('.', 1)[-1] for _, name in access.CONNECTION_CONTEXT_IMPLEMENTATIONS}
    if not _has_syntax_tokens(source, names):
        return []
    tree = ast.parse(source)
    parents = _syntax_parents(tree)
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr in names:
            call = parents.get(node)
            item = parents.get(call)
            if not (isinstance(call, ast.Call) and call.func is node
                    and isinstance(item, ast.withitem) and item.context_expr is call):
                found.append(node.lineno)
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                and node.func.id in ('getattr', 'hasattr') and len(node.args) >= 2
                and isinstance(node.args[1], ast.Constant)
                and node.args[1].value in names):
            found.append(node.lineno)
    return found


def _namespace_install_references(source):
    """The prepared-trigger boundary is confined to the existing schema caller."""
    if not _has_syntax_tokens(source, {'install_trigger_change'}):
        return []
    tree = ast.parse(source)
    parents = _syntax_parents(tree)
    found = []
    def walk(node, prefix=(), owner='<module>'):
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            prefix += (node.name,)
            owner = '.'.join(prefix)
        if isinstance(node, ast.Attribute) and node.attr == 'install_trigger_change':
            parent = parents.get(node)
            immediate = isinstance(parent, ast.Call) and parent.func is node
            found.append((owner, node.lineno, immediate))
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                and node.func.id in ('getattr', 'hasattr') and len(node.args) >= 2
                and isinstance(node.args[1], ast.Constant)
                and node.args[1].value == 'install_trigger_change'):
            found.append((owner, node.lineno, False))
        for child in ast.iter_child_nodes(node):
            walk(child, prefix, owner)
    walk(tree)
    return found


def _backup_authority_failures(source, path):
    """Keep both snapshot operations at their exact original offline call sites."""
    expected = {key: ast.parse(value, mode='eval').body for key, value in access.OFFLINE_BACKUP_CALLS.items()}
    methods = {node.func.attr for node in expected.values()}
    if (not any(key[0] == path for key in expected)
            and not _has_syntax_tokens(source, methods)):
        return []
    tree = ast.parse(source)
    parents = _syntax_parents(tree)
    scopes, counts, failures = set(), Counter(), []
    def walk(node, prefix=(), owner='<module>'):
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            prefix += (node.name,)
            owner = '.'.join(prefix)
            scopes.add(owner)
        elif isinstance(node, ast.Lambda):
            prefix += ('<lambda>',)
            owner = '.'.join(prefix)
            scopes.add(owner)
        reference = None
        if isinstance(node, ast.Attribute) and node.attr in methods:
            parent = parents.get(node)
            reference = parent if isinstance(parent, ast.Call) and parent.func is node else node
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                and node.func.id in ('getattr', 'hasattr') and len(node.args) >= 2
                and isinstance(node.args[1], ast.Constant) and node.args[1].value in methods):
            reference = node
        if reference is not None:
            key = (path, owner)
            counts[key] += 1
            if (key not in expected or ast.dump(reference, include_attributes=False)
                    != ast.dump(expected[key], include_attributes=False)):
                failures.append(('backup_call_authority', (path, owner, node.lineno)))
        for child in ast.iter_child_nodes(node):
            walk(child, prefix, owner)
    walk(tree)
    for key in expected:
        if key[0] == path and key[1] in scopes and counts[key] != 1:
            failures.append(('backup_call_cardinality', key))
    return failures


def _inspection_joint_authority_failures(source, path):
    """Keep the host safeguard projection at its sole original joint caller."""
    expected = {key: ast.parse(value, mode='eval').body for key, value in access.INSPECTION_JOINT_CALLS.items()}
    methods = {name.rsplit('.', 1)[-1] for _, name in access.INSPECTION_JOINT_READERS}
    if (not any(key[0] == path for key in expected)
            and not _has_syntax_tokens(source, methods)):
        return []
    tree = ast.parse(source)
    parents = _syntax_parents(tree)
    scopes, counts, failures = set(), Counter(), []
    def walk(node, prefix=(), owner='<module>'):
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            prefix += (node.name,)
            owner = '.'.join(prefix)
            scopes.add(owner)
        elif isinstance(node, ast.Lambda):
            prefix += ('<lambda>',)
            owner = '.'.join(prefix)
            scopes.add(owner)
        elif isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
            prefix += ('<comprehension>',)
            owner = '.'.join(prefix)
            scopes.add(owner)
        reference = None
        if (isinstance(node, ast.Attribute) and node.attr in methods
                or isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and node.id in methods):
            parent = parents.get(node)
            reference = parent if isinstance(parent, ast.Call) and parent.func is node else node
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                and node.func.id in ('getattr', 'hasattr') and len(node.args) >= 2
                and isinstance(node.args[1], ast.Constant) and node.args[1].value in methods):
            reference = node
        if reference is not None:
            key = (path, owner)
            counts[key] += 1
            if (key not in expected or ast.dump(reference, include_attributes=False)
                    != ast.dump(expected[key], include_attributes=False)):
                failures.append(('inspection_joint_authority', (path, owner, node.lineno)))
        for child in ast.iter_child_nodes(node):
            walk(child, prefix, owner)
    walk(tree)
    for key in expected:
        if key[0] == path and key[1] in scopes and counts[key] != 1:
            failures.append(('inspection_joint_cardinality', key))
    return failures


def _payload_read_authority_failures(source, path):
    """Pin each payload-reader construction to its canonical host operation."""
    if ('PayloadRecords' not in source
            and not any(key[0] == path for key in access.PAYLOAD_READ_CALLS)):
        return []
    tree = ast.parse(source)
    parents = _syntax_parents(tree)
    expected = {key: tuple(ast.dump(ast.parse(value, mode='eval').body, include_attributes=False)
                           for value in values) for key, values in access.PAYLOAD_READ_CALLS.items()}
    scopes, counts, failures = set(), Counter(), []

    def walk(node, prefix=(), owner='<module>'):
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            prefix += (node.name,)
            owner = '.'.join(prefix)
            scopes.add(owner)
        elif isinstance(node, ast.Lambda):
            prefix += ('<lambda>',)
            owner = '.'.join(prefix)
            scopes.add(owner)
        elif isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
            prefix += ('<comprehension>',)
            owner = '.'.join(prefix)
            scopes.add(owner)
        reference = None
        if ((isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and node.id == 'PayloadRecords')
                or isinstance(node, ast.Attribute) and node.attr == 'PayloadRecords'
                or isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant)
                and node.slice.value == 'PayloadRecords'):
            reference = node
            parent = parents.get(node)
            if isinstance(parent, ast.Call) and parent.func is node:
                reference = parent
                method = parents.get(parent)
                if isinstance(method, ast.Attribute):
                    invoked = parents.get(method)
                    reference = invoked if isinstance(invoked, ast.Call) and invoked.func is method else method
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in ('getattr', 'hasattr'):
            if len(node.args) > 1 and isinstance(node.args[1], ast.Constant) and node.args[1].value == 'PayloadRecords':
                reference = node
        if (isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant)
                and node.slice.value == 'PayloadRecords'):
            reference = node
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name == 'PayloadRecords' and alias.asname not in (None, 'PayloadRecords'):
                    failures.append(('payload_read_alias', (path, owner, node.lineno)))
        if reference is not None:
            key = (path, owner)
            shape = ast.dump(reference, include_attributes=False)
            counts[key, shape] += 1
            if shape not in expected.get(key, ()):
                failures.append(('payload_read_authority', (path, owner, node.lineno)))
        for child in ast.iter_child_nodes(node):
            walk(child, prefix, owner)
    walk(tree)
    for key, shapes in expected.items():
        if key[0] == path and key[1] in scopes:
            for shape in shapes:
                if counts[key, shape] != 1:
                    failures.append(('payload_read_cardinality', key))
    return failures


def check_storage_access(sources, *, remaining=None, implementation=None, closed=None,
                         allowed_calls=None, include_host=True):
    return check_storage_access_cached(sources, remaining=remaining, implementation=implementation,
                                       closed=closed, allowed_calls=allowed_calls, include_host=include_host)


def _check_storage_access(sources, *, remaining=None, implementation=None, closed=None,
                         allowed_calls=None, include_host=True):
    remaining = access.REMAINING_FAMILIES if remaining is None else remaining
    implementation = (access.IMPLEMENTATION_READERS | access.IMPLEMENTATION_WRITERS | access.IMPLEMENTATION_BOUNDARIES
                      | access.STORAGE_IMPLEMENTATION_READERS | access.STORAGE_IMPLEMENTATION_WRITERS
                      | access.PROOF_IMPLEMENTATION_READERS | access.PROOF_IMPLEMENTATION_BOUNDARIES
                      | access.NAMESPACE_IMPLEMENTATION_READERS | access.NAMESPACE_IMPLEMENTATION_WRITERS
                      | access.NAMESPACE_IMPLEMENTATION_BOUNDARIES
                      | access.NATIVE_IMPLEMENTATION_READERS | access.NATIVE_IMPLEMENTATION_WRITERS
                      | access.INSPECTION_IMPLEMENTATION_READERS | access.INSPECTION_IMPLEMENTATION_BOUNDARIES
                      | access.MOVE_IMPLEMENTATION_READERS | access.MOVE_IMPLEMENTATION_WRITERS | access.MOVE_IMPLEMENTATION_BOUNDARIES
                      | access.OFFLINE_IMPLEMENTATION_READERS | access.OFFLINE_IMPLEMENTATION_WRITERS
                      | access.OFFLINE_IMPLEMENTATION_BOUNDARIES
                      | access.OWNER_IMPLEMENTATION_READERS | access.OWNER_IMPLEMENTATION_WRITERS
                      | access.OWNER_IMPLEMENTATION_BOUNDARIES
                      | access.OWNER_ADMIN_IMPLEMENTATION_READERS | access.OWNER_ADMIN_IMPLEMENTATION_WRITERS
                      | access.PROTECTION_IMPLEMENTATION_READERS
                      | access.RELAY_IMPLEMENTATION_READERS | access.RELAY_IMPLEMENTATION_WRITERS
                      ) if implementation is None else implementation
    closed = (access.CLOSED_READERS | access.CLOSED_WRITERS | access.CLOSED_BOUNDARIES) if closed is None else closed
    allowed_calls = access.CLOSED_CALLS if allowed_calls is None else allowed_calls
    facts = {path: source_facts(source, path) for path, source in sources.items()}
    failures, owners = [], Counter()
    failures.extend(_raw_call_contract_failures(allowed_calls))

    def in_scope(key):
        return include_host or key[0] not in access.HOST_MODULES

    for family, members in remaining.items():
        if not members:
            failures.append(('empty_family', family))
        for key in members:
            if in_scope(key):
                owners[key] += 1
    for key in implementation:
        if in_scope(key):
            owners[key] += 1
    for key, count in owners.items():
        path, name = key
        if count != 1 or key in closed:
            failures.append(('duplicate_owner', key))
        if path not in facts or name not in facts[path][0]:
            failures.append(('missing_member', key))
        elif key == ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords._claude_split_context'):
            if not _split_connection_boundary_shape(facts[path][0][name]):
                failures.append(('split_connection_boundary_shape', key))
        elif key in access.CONNECTION_CONTEXT_IMPLEMENTATIONS:
            if not _connection_context_shape(facts[path][0][name]):
                failures.append(('connection_context_shape', key))
        elif key in access.TRANSACTION_STATE_IMPLEMENTATIONS:
            if not _transaction_state_shape(facts[path][0][name]):
                failures.append(('transaction_state_shape', key))
        elif name not in facts[path][1]:
            failures.append(('stale_member', key))
    for path, (scopes, raw, calls) in facts.items():
        if path == 'duplum/src/duplum/antigravity_delivery.py':
            failures.extend(_antigravity_split_guard_failures(scopes))
        failures.extend(_backup_authority_failures(sources[path], path))
        failures.extend(_inspection_joint_authority_failures(sources[path], path))
        failures.extend(_payload_read_authority_failures(sources[path], path))
        for name, line, immediate in _namespace_install_references(sources[path]):
            if (path, name) not in access.NAMESPACE_INSTALL_CALLERS or not immediate:
                failures.append(('namespace_install_authority', (path, name, line)))
        for line in _escaped_connection_context(sources[path]):
            failures.append(('connection_context_escapes_with', (path, line)))
        for name, operation, line in _opaque_operations(sources[path]):
            key = (path, name)
            if any(path == reader_path and (name == reader or name.startswith(reader + '.'))
                   for reader_path, reader in access.DELIVERY_IMPLEMENTATION_READERS | access.PRIVILEGED_IMPLEMENTATION_READERS
                   | access.PROTECTION_IMPLEMENTATION_READERS | access.RELAY_IMPLEMENTATION_READERS):
                failures.append(('delivery_reader_opaque_access', (path, name, line, operation)))
            if operation == 'backup' and key not in _BACKUP_OWNERS:
                failures.append(('unlisted_backup_access', (path, name, line)))
        for name in raw:
            key = (path, name)
            if key not in owners:
                failures.append(('unclassified_raw_access', key))
        for key in closed:
            if key[0] != path:
                continue
            name = key[1]
            if name not in scopes:
                failures.append(('missing_closed_reader', key))
                continue
            if name in raw:
                failures.append(('closed_reader_raw_access', key))
            if _bare_connection_context(scopes[name], key):
                failures.append(('closed_connection_context', key))
            if key in access.TRANSACTION_STATE_CLOSED_OWNERS and _bare_transaction_state(scopes[name]):
                failures.append(('closed_transaction_state', key))
            if key not in allowed_calls:
                failures.append(('missing_call_contract', key))
            for line, call in calls.get(name, ()):
                if call not in allowed_calls.get(key, ()):
                    failures.append(('unlisted_closed_call', (path, name, line, call)))
    for key in closed:
        if in_scope(key) and key[0] not in facts:
            failures.append(('missing_closed_reader', key))
    if set(allowed_calls) != set(closed):
        failures.append(('call_contract_membership', None))
    return failures


def _relative_name(path, root):
    return path.relative_to(root).as_posix()


def current_sources():
    sources = {_relative_name(path, ROOT): path.read_text(encoding='utf-8')
               for path in (PACKAGE / 'src' / 'duplum').rglob('*.py')}
    include_host = (ROOT / 'src').is_dir()
    if include_host:
        for name in access.HOST_MODULES:
            path = ROOT / name
            if path.is_file():
                sources[name] = path.read_text(encoding='utf-8')
    return sources, include_host


class StorageAccessContractTests(unittest.TestCase):
    PATH = 'duplum/src/duplum/fictional.py'
    RAW = 'def old(db):\n    return db.execute("SELECT 1")\n'
    CLOSED = 'def routed(db):\n    return records.read(db)\n'

    def check(self, source=None, remaining=None, **options):
        options.setdefault('implementation', frozenset())
        options.setdefault('closed', frozenset())
        options.setdefault('allowed_calls', {})
        return check_storage_access({self.PATH: self.RAW if source is None else source},
            remaining={'unfinished': ((self.PATH, 'old'),)} if remaining is None else remaining,
            **options)

    def kinds(self, *args, **kwargs):
        return {item[0] for item in self.check(*args, **kwargs)}

    def closed_options(self):
        key = (self.PATH, 'routed')
        return dict(remaining={}, closed={key}, allowed_calls={key: {'records.read'}})

    def test_isolated_owner_projection_copies_target_and_ancestor_nodes(self):
        source = ("class Outer:\n"
                  "    def middle(self):\n"
                  "        marker = 'outer statement'\n"
                  "        def inner():\n"
                  "            return 'kept'\n"
                  "        return inner\n")
        scopes, _, _ = source_facts(source)
        before = {name: ast.dump(node, include_attributes=False) for name, node in scopes.items()}
        target = 'Outer.middle.inner'
        clean = isolated_owner_source(scopes, target)
        changed = isolated_owner_source(scopes, target, 'db.execute("SELECT 1")')
        compile(clean, '<clean owner>', 'exec')
        compile(changed, '<injected owner>', 'exec')
        clean_scopes, _, _ = source_facts(clean)
        changed_scopes, _, _ = source_facts(changed)
        self.assertEqual(ast.dump(clean_scopes[target], include_attributes=False), before[target])
        self.assertEqual([(name, type(node).__name__) for name, node in clean_scopes.items()],
                         [('Outer', 'ClassDef'), ('Outer.middle', 'FunctionDef'),
                          ('Outer.middle.inner', 'FunctionDef')])
        self.assertEqual(ast.dump(changed_scopes[target].body[0], include_attributes=False),
                         ast.dump(ast.parse('db.execute("SELECT 1")').body[0], include_attributes=False))
        changed_scopes[target].body.pop(0)
        self.assertEqual(ast.dump(changed_scopes[target], include_attributes=False), before[target])
        self.assertEqual({name: ast.dump(node, include_attributes=False) for name, node in scopes.items()}, before)

    def test_batch_projection_keeps_headers_nested_owners_and_independent_trees(self):
        source = ('@decorate\nclass Outer(Base, option=True):\n'
                  '    def first(self, value=1):\n'
                  '        def inner():\n            return value\n'
                  '        return inner()\n'
                  '    async def second(self, *, value=2):\n        return value\n'
                  '    def omitted(self):\n        return None\n')
        path = self.PATH
        facts = {path: source_facts(source)}
        keys = {(path, name) for name in ('Outer.first', 'Outer.first.inner', 'Outer.second')}
        before = {name: ast.dump(node, include_attributes=False) for name, node in facts[path][0].items()}
        clean = isolated_owner_sources(facts, keys)[path]
        changed = isolated_owner_sources(facts, keys, 'connection.execute("SELECT 1")')[path]
        compile(clean, '<batch clean>', 'exec')
        compile(changed, '<batch mutation>', 'exec')
        clean_scopes, _, _ = source_facts(clean)
        changed_scopes, _, _ = source_facts(changed)
        self.assertNotIn('Outer.omitted', clean_scopes)
        for _, name in sorted(keys, key=lambda key: key[1].count('.'), reverse=True):
            self.assertEqual(ast.dump(clean_scopes[name], include_attributes=False), before[name])
            injected = changed_scopes[name].body.pop(0)
            self.assertEqual(ast.dump(injected, include_attributes=False),
                             ast.dump(ast.parse('connection.execute("SELECT 1")').body[0], include_attributes=False))
            self.assertEqual(ast.dump(changed_scopes[name], include_attributes=False), before[name])
        original = copy(facts[path][0]['Outer'])
        projected = copy(clean_scopes['Outer'])
        original.body, projected.body = [], []
        self.assertEqual(ast.dump(original, include_attributes=False),
                         ast.dump(projected, include_attributes=False))
        self.assertEqual({name: ast.dump(node, include_attributes=False) for name, node in facts[path][0].items()}, before)

    def test_cached_scan_reuses_syntax_but_rechecks_permissions_and_restores_ast(self):
        key = (self.PATH, 'reader')
        source = 'def reader(db):\n    return helper()\n'
        options = dict(remaining={}, implementation=set(), closed={key}, allowed_calls={key: {'helper'}})
        original = ast
        fresh = _check_storage_access({self.PATH: source}, **options)
        self.assertEqual(check_storage_access_cached({self.PATH: source}, **options), fresh)
        self.assertIs(ast, original)
        options['allowed_calls'] = {key: set()}
        denied = check_storage_access_cached({self.PATH: source}, **options)
        self.assertEqual(denied, _check_storage_access({self.PATH: source}, **options))
        self.assertIn(key, failure_owners(denied, 'unlisted_closed_call'))
        self.assertIs(ast, original)
        syntax = _ParsedSyntax(ast)
        self.assertIs(syntax.parse(source), syntax.parse(source))
        self.assertEqual(len(syntax.trees), 1)
        with self.assertRaises(SyntaxError):
            check_storage_access_cached({self.PATH: 'def reader(:\n'}, **options)
        self.assertIs(ast, original)

    def test_cached_scan_rechecks_changed_text_same_path_and_named_permissions(self):
        key = (self.PATH, 'routed')
        options = dict(remaining={}, implementation=set(), closed={key},
                       allowed_calls={key: {'records.read'}})
        variants = (self.CLOSED,
                    self.CLOSED + '    db.execute("SELECT 1")\n',
                    'def routed(db):\n    return unlisted(db)\n')
        for source in variants:
            with self.subTest(source=source):
                expected = _check_storage_access({self.PATH: source}, **options)
                for _ in range(2):
                    self.assertEqual(check_storage_access({self.PATH: source}, **options), expected)
        self.assertIn('closed_reader_raw_access',
                      {item[0] for item in check_storage_access({self.PATH: variants[1]}, **options)})
        self.assertIn('unlisted_closed_call',
                      {item[0] for item in check_storage_access({self.PATH: variants[2]}, **options)})
        raw_options = dict(remaining={}, implementation={(self.PATH, 'old')},
                           closed=set(), allowed_calls={})
        self.assertEqual(check_storage_access({self.PATH: self.RAW}, **raw_options), [])
        raw_options['implementation'] = set()
        self.assertIn('unclassified_raw_access',
                      {item[0] for item in check_storage_access({self.PATH: self.RAW}, **raw_options)})
        other_path = 'duplum/src/duplum/another_fictional.py'
        raw_options['implementation'] = {(self.PATH, 'old')}
        self.assertIn('unclassified_raw_access',
                      {item[0] for item in check_storage_access({other_path: self.RAW}, **raw_options)})

    def test_cached_events_replay_raw_and_structural_policy_for_each_path(self):
        source = 'def routed(db):\n    db.future()\n    return (lambda: None)()\n'
        key = (self.PATH, 'routed')
        structural_call = _RAW_AST.unparse(_RAW_AST.parse('(lambda: None)()').body[0].value.func)
        other_path = 'duplum/src/duplum/another_fictional.py'
        original_raw = access.RAW_OPERATIONS
        original_structural = access.STRUCTURAL_CLOSED_CALLS
        options = dict(remaining={}, implementation=set(), closed={key},
                       allowed_calls={key: {'db.future', structural_call}})
        try:
            for raw, structural in ((original_raw, {}),
                                    (original_raw | {'future'}, {key: {structural_call}}),
                                    (original_raw, {key: {structural_call}}),
                                    (original_raw, {})):
                access.RAW_OPERATIONS = raw
                access.STRUCTURAL_CLOSED_CALLS = structural
                expected = _check_storage_access({self.PATH: source}, **options)
                for _ in range(2):
                    self.assertEqual(check_storage_access({self.PATH: source}, **options), expected)
                syntax = _ParsedSyntax(_RAW_AST, persistent=True)
                token = _SYNTAX_CONTEXT.set(syntax)
                try:
                    scopes, raw_facts, calls = source_facts(source, self.PATH)
                    self.assertEqual(bool(raw_facts), 'future' in raw)
                    self.assertEqual(calls['routed'][-1][1],
                                     structural_call if structural else None)
                    self.assertIsNone(source_facts(source, other_path)[2]['routed'][-1][1])
                    scopes.clear()
                    raw_facts.clear()
                    calls.clear()
                    self.assertIn('routed', source_facts(source, self.PATH)[0])
                finally:
                    _SYNTAX_CONTEXT.reset(token)
        finally:
            access.RAW_OPERATIONS = original_raw
            access.STRUCTURAL_CLOSED_CALLS = original_structural

    def test_candidate_filters_match_unfiltered_attribute_reflection_and_name_walks(self):
        cases = (
            (_opaque_operations, 'def owner(db):\n    return db.backup(other)\n', ()),
            (_opaque_operations, 'def owner(db):\n    return getattr(db, "backup")(other)\n', ()),
            (_opaque_operations, 'def owner(db):\n    return db.𝑏𝑎𝑐𝑘𝑢𝑝(other)\n', ()),
            (_namespace_install_references,
             'def owner(ops):\n    return ops.install_trigger_change()\n', ()),
            (_namespace_install_references,
             'def owner(ops):\n    return getattr(ops, "install_trigger_change")\n', ()),
            (_backup_authority_failures,
             'def owner(ops):\n    return ops.preflight_snapshot(destination)\n', (self.PATH,)),
            (_backup_authority_failures,
             'def owner(ops):\n    return getattr(ops, "preflight_snapshot")\n', (self.PATH,)),
            (_escaped_connection_context,
             'def owner(ops):\n    return ops.reply_tick_context\n', ()),
            (_escaped_connection_context,
             'def owner(ops):\n    return getattr(ops, "reply_tick_context")\n', ()),
            (_inspection_joint_authority_failures,
             'def owner(ops):\n    return ops.classified_payloads(payload_sql)\n', (self.PATH,)),
            (_inspection_joint_authority_failures,
             'def owner(ops):\n    return classified_payloads(payload_sql)\n', (self.PATH,)),
            (_inspection_joint_authority_failures,
             'def owner(ops):\n    return getattr(ops, "classified_payloads")\n', (self.PATH,)),
        )
        for helper, source, args in cases:
            for candidate in (source, 'def unrelated():\n    return None\n'):
                with self.subTest(helper=helper.__name__, source=candidate):
                    expected = helper(candidate, *args)
                    if candidate == source:
                        self.assertTrue(expected)
                    token = _SYNTAX_CONTEXT.set(_ParsedSyntax(_RAW_AST, persistent=True))
                    try:
                        self.assertEqual(helper(candidate, *args), expected)
                        self.assertEqual(helper(candidate, *args), expected)
                    finally:
                        _SYNTAX_CONTEXT.reset(token)
        syntax = _ParsedSyntax(_RAW_AST, persistent=True)
        source = ('from fictional import Item as Alias\n'
                  'def owner(value):\n    return Alias(value.𝑏𝑎𝑐𝑘𝑢𝑝, "literal_token")\n')
        for symbol in ('Item', 'Alias', 'value', 'backup', 'literal_token'):
            self.assertTrue(syntax.has_tokens(source, {symbol}))
        self.assertFalse(syntax.has_tokens(source, {'missing_token'}))

    def test_candidate_filters_never_skip_new_policy_cardinality_requirements(self):
        source = 'def owner(db):\n    return None\n'
        key = (self.PATH, 'owner')
        previous_backup = access.OFFLINE_BACKUP_CALLS
        previous_calls = access.INSPECTION_JOINT_CALLS
        previous_readers = access.INSPECTION_JOINT_READERS
        try:
            for policy_path in ('duplum/src/duplum/another_fictional.py', self.PATH,
                                'duplum/src/duplum/another_fictional.py', self.PATH):
                access.OFFLINE_BACKUP_CALLS = {(policy_path, 'owner'): 'ops.future_snapshot(db)'}
                access.INSPECTION_JOINT_CALLS = {(policy_path, 'owner'): 'ops.future_inspection(db)'}
                access.INSPECTION_JOINT_READERS = {(policy_path, 'Records.future_inspection')}
                for helper, refusal in ((_backup_authority_failures, 'backup_call_cardinality'),
                                        (_inspection_joint_authority_failures, 'inspection_joint_cardinality')):
                    expected = helper(source, self.PATH)
                    token = _SYNTAX_CONTEXT.set(_ParsedSyntax(_RAW_AST, persistent=True))
                    try:
                        actual = helper(source, self.PATH)
                        self.assertEqual(actual, expected)
                        self.assertEqual((refusal, key) in actual, policy_path == self.PATH)
                    finally:
                        _SYNTAX_CONTEXT.reset(token)
        finally:
            access.OFFLINE_BACKUP_CALLS = previous_backup
            access.INSPECTION_JOINT_CALLS = previous_calls
            access.INSPECTION_JOINT_READERS = previous_readers

    def test_public_fact_mutations_do_not_change_cached_syntax(self):
        options = dict(remaining={}, implementation=set(), closed=set(), allowed_calls={})
        expected = check_storage_access({self.PATH: self.RAW}, **options)
        scopes, _, _ = source_facts(self.RAW)
        scopes['old'].body.clear()
        self.assertEqual(check_storage_access({self.PATH: self.RAW}, **options), expected)
        self.assertEqual(len(source_facts(self.RAW)[0]['old'].body), 1)

    def test_event_cache_publishes_symbols_with_events_before_another_thread_reads(self):
        source = 'def cache_publication_probe(db):\n    return db.backup(other)\n'
        syntax = _ParsedSyntax(_RAW_AST)
        tree = syntax.parse(source)
        entry = syntax.indexes[tree]
        published, observed = Event(), Event()
        errors, results = [], []

        class PausedPublication(dict):
            def __setitem__(self, key, value):
                super().__setitem__(key, value)
                if key == 'events':
                    published.set()
                    if not observed.wait(5):
                        errors.append('The concurrent reader did not finish.')

        replacement = entry[:4] + (PausedPublication(),)
        for node in entry[1]:
            syntax.indexes[node] = replacement

        def build_events():
            try:
                syntax.source_facts(source, None)
            except BaseException as error:
                errors.append(error)

        def read_symbols():
            try:
                results.append(syntax.has_tokens(source, {'backup'}))
            except BaseException as error:
                errors.append(error)
            finally:
                observed.set()

        builder = Thread(target=build_events)
        reader = Thread(target=read_symbols)
        builder.start()
        try:
            self.assertTrue(published.wait(5))
            reader.start()
            reader.join(5)
            builder.join(5)
            self.assertFalse(reader.is_alive())
            self.assertFalse(builder.is_alive())
            self.assertEqual(errors, [])
            self.assertEqual(results, [True])
        finally:
            observed.set()
            builder.join(5)
            if reader.ident is not None:
                reader.join(5)

    def test_other_thread_fact_trees_remain_fresh_during_cached_scan(self):
        syntax = _ParsedSyntax(_RAW_AST, persistent=True)
        token = _SYNTAX_CONTEXT.set(syntax)
        errors = []
        try:
            private_tree = ast.parse(self.RAW)
            def public_caller():
                try:
                    scopes, _, _ = source_facts(self.RAW)
                    scopes['old'].body.clear()
                    self.assertEqual(len(source_facts(self.RAW)[0]['old'].body), 1)
                except BaseException as error:
                    errors.append(error)
            thread = Thread(target=public_caller)
            thread.start()
            thread.join(5)
            self.assertFalse(thread.is_alive())
            self.assertEqual(errors, [])
            self.assertEqual(len(private_tree.body[0].body), 1)
        finally:
            _SYNTAX_CONTEXT.reset(token)

    def test_current_source_has_only_the_explicit_remaining_families_and_named_read_object(self):
        sources, host = current_sources()
        self.assertEqual(check_storage_access(sources, include_host=host), [])

    def test_split_boundary_keeps_begin_commit_and_rollback_in_one_try(self):
        sources, _ = current_sources()
        scope = source_facts(sources['duplum/src/duplum/delivery_records.py'])[0]['DeliveryRecords._claude_split_context']
        self.assertTrue(_split_connection_boundary_shape(scope))
        for change in ('begin outside try', 'commit removed', 'rollback removed', 'deferred begin'):
            node = ast.parse(ast.unparse(scope)).body[0]
            attempt = node.body[1]
            if change == 'begin outside try':
                node.body.insert(1, attempt.body.pop(0))
            elif change == 'commit removed':
                attempt.body.pop()
            elif change == 'rollback removed':
                attempt.handlers[0].body.pop(0)
            else:
                attempt.body[0].value.args[0] = ast.Constant(value='BEGIN')
            with self.subTest(change=change):
                self.assertFalse(_split_connection_boundary_shape(node))

    def test_antigravity_poll_and_report_refuse_split_at_the_exact_write_boundary_until_5b4(self):
        sources, _ = current_sources()
        scopes = source_facts(sources['duplum/src/duplum/antigravity_delivery.py'])[0]
        self.assertEqual(SPLIT_ANTIGRAVITY_REFUSALS, {'Messages.poll', 'Messages.report'})
        self.assertEqual(set(SPLIT_ANTIGRAVITY_GUARD_POSITIONS), SPLIT_ANTIGRAVITY_REFUSALS)
        self.assertEqual(set(SPLIT_ANTIGRAVITY_WRITE_CALLS), SPLIT_ANTIGRAVITY_REFUSALS)
        self.assertEqual(_antigravity_split_guard_failures(scopes), [])
        for owner in sorted(SPLIT_ANTIGRAVITY_REFUSALS):
            for change in ('removed', 'moved past write'):
                node = ast.parse(ast.unparse(scopes[owner])).body[0]
                writer = next(part for part in ast.walk(node) if isinstance(part, ast.With)
                              and tuple(ast.unparse(item.context_expr) for item in part.items) ==
                                  ('self._delivery_scope()', 'writer(self.store)'))
                index = SPLIT_ANTIGRAVITY_GUARD_POSITIONS[owner][0]
                guard = writer.body.pop(index)
                if change == 'moved past write': writer.body.append(guard)
                with self.subTest(owner=owner, change=change):
                    self.assertEqual(_antigravity_split_guard_failures({owner: node}),
                                     [('split_antigravity_refusal_guard', owner)])

    def test_antigravity_boundary_accepts_common_structures_and_refuses_unsafe_shapes(self):
        guard = ("        if self.store.requests.mode == 'split':\n"
                 "            raise RequestStorageError(REQUEST_LAYOUT_UNAVAILABLE)\n")
        sources = {
            'Messages.poll': ("def poll(self):\n"
                "    from fictional import DirectoryError\n"
                "    with self._delivery_scope(), writer(self.store) as proof:\n"
                "        current = self.read_current()\n" + guard +
                "        if current:\n"
                "            DeliveryRecords._borrowed(self.store.db).antigravity_launch(1, 'fictional')\n"
                "        DeliveryRecords._borrowed(self.store.db).antigravity_insert_claim('fictional', 'token')\n"),
            'Messages.report': ("def report(self):\n"
                "    with self._delivery_scope(), writer(self.store) as proof:\n"
                "        current = self.read_current()\n" + guard +
                "        DeliveryRecords._borrowed(self.store.db).antigravity_record_result('accepted', 'fictional')\n"),
        }
        for owner, source in sources.items():
            def boundary(text):
                method = ast.parse(text).body[0]
                writers = [node for node in ast.walk(method) if _antigravity_writer(node)]
                return (len(writers) == 1 and _antigravity_guard_boundary(
                    writers[0], 1, SPLIT_ANTIGRAVITY_WRITE_CALLS[owner]))
            with self.subTest(owner=owner, shape='valid'):
                self.assertTrue(boundary(source))
            rejected = {
                'removed': source.replace(guard, ''),
                'moved after write': source.replace(guard, '') + guard,
                'nested': source.replace(guard, '        if current:\n' +
                                        ''.join('    ' + line for line in guard.splitlines(True))),
                'duplicate': source + guard,
                'wrong mode': source.replace("mode == 'split'", "mode == 'shared'"),
                'wrong exception': source.replace('raise RequestStorageError(', 'raise ValueError('),
                'conditional raise': source.replace('            raise RequestStorageError(',
                    '            if current:\n                raise RequestStorageError('),
                'wrong writer': source.replace('writer(self.store)', 'other_writer(self.store)'),
                'wrong binding': source.replace('as proof:', 'as other:'),
            }
            for shape, text in rejected.items():
                with self.subTest(owner=owner, shape=shape):
                    self.assertFalse(boundary(text))

    def test_antigravity_fingerprint_ignores_only_documented_eager_import_metadata(self):
        source = ("def poll(self):\n"
                  "    from fictional import DirectoryError\n"
                  "    import fictional\n"
                  "    return fictional\n")
        original = ast.parse(source).body[0]
        expected = _version_independent_boundary_dump(original)
        changed = deepcopy(original)
        imports = [node for node in ast.walk(changed) if isinstance(node, (ast.Import, ast.ImportFrom))]
        for node in imports:
            # Simulate the documented 3.15 field on older local interpreters.
            if 'is_lazy' not in node._fields:
                node._fields = (*node._fields, 'is_lazy')
            node.is_lazy = 0
        self.assertEqual(_version_independent_boundary_dump(changed), expected)
        imported_from = next(node for node in imports if isinstance(node, ast.ImportFrom))
        imported_from.is_lazy = 1
        self.assertNotEqual(_version_independent_boundary_dump(changed), expected)
        imported_from.is_lazy = 0
        imported_from.module = 'different_fictional'
        self.assertNotEqual(_version_independent_boundary_dump(changed), expected)
        imported_from.module = 'fictional'
        imported_from._fields = (*imported_from._fields, 'fictional_import_mode')
        imported_from.fictional_import_mode = 0
        self.assertNotEqual(_version_independent_boundary_dump(changed), expected)


    def test_registry_names_use_the_same_separator_on_both_path_platforms(self):
        for kind in (PurePosixPath, PureWindowsPath):
            root = kind('fictional')
            path = root / 'duplum' / 'src' / 'duplum' / 'peer_bridge.py'
            self.assertEqual(_relative_name(path, root), 'duplum/src/duplum/peer_bridge.py')

    def test_removing_a_family_before_routing_its_reads_is_refused(self):
        self.assertEqual(self.check(), [])
        self.assertIn('unclassified_raw_access', self.kinds(remaining={}))

    def test_new_direct_access_in_a_closed_reader_is_refused(self):
        for expression in ('db.execute("SELECT 1")', 'db.executemany("SELECT 1", [])',
                           'db.executescript("SELECT 1")', 'db.cursor()',
                           'db.commit()', 'db.rollback()'):
            with self.subTest(expression=expression):
                self.assertIn('closed_reader_raw_access',
                              self.kinds(self.CLOSED + '    ' + expression + '\n', **self.closed_options()))

    def test_ordinary_method_and_cursor_aliases_do_not_hide_raw_access(self):
        for extra in ('    run = db.execute\n    run("SELECT 1")\n',
                      '    cursor = db.cursor()\n    cursor.execute("SELECT 1")\n',
                      '    run = getattr(db, "execute")\n    run("SELECT 1")\n',
                      '    hasattr(db, "execute")\n'):
            with self.subTest(extra=extra):
                self.assertIn('closed_reader_raw_access',
                              self.kinds(self.CLOSED + extra, **self.closed_options()))

    def test_new_raw_helper_is_unclassified_even_beside_a_remaining_family(self):
        source = self.RAW + '\ndef hidden(alias):\n    return alias.execute("SELECT 1")\n'
        self.assertIn('unclassified_raw_access', self.kinds(source))

    def test_closed_reader_cannot_forward_to_a_remaining_raw_helper(self):
        source = self.RAW + '\ndef routed(db):\n    return old(db)\n'
        options = self.closed_options()
        options['remaining'] = {'unfinished': ((self.PATH, 'old'),)}
        self.assertIn('unlisted_closed_call', self.kinds(source, **options))

    def test_implementation_permission_is_per_named_method_not_module_wide(self):
        key = (self.PATH, 'old')
        self.assertEqual(self.check(remaining={}, implementation={key}), [])
        source = self.RAW + '\ndef another(db):\n    return db.execute("SELECT 2")\n'
        self.assertIn('unclassified_raw_access',
                      self.kinds(source, remaining={}, implementation={key}))

    def test_a_remaining_member_must_exist(self):
        self.assertIn('missing_member', self.kinds('def other():\n    pass\n'))

    def test_a_remaining_member_cannot_keep_a_stale_raw_permission(self):
        self.assertIn('stale_member', self.kinds('def old(db):\n    return 1\n'))

    def test_each_raw_member_has_exactly_one_family(self):
        key = (self.PATH, 'old')
        self.assertIn('duplicate_owner', self.kinds(remaining={'one': (key,), 'two': (key,)}))

    def test_a_closed_reader_cannot_also_be_a_remaining_member(self):
        key = (self.PATH, 'old')
        self.assertIn('duplicate_owner', self.kinds(closed={key}, allowed_calls={key: set()}))

    def test_a_closed_reader_must_exist(self):
        options = self.closed_options()
        self.assertIn('missing_closed_reader', self.kinds('def other():\n    pass\n', **options))
        self.assertIn('missing_closed_reader', {item[0] for item in check_storage_access(
            {}, implementation=set(), **options)})

    def test_every_closed_reader_has_a_call_contract(self):
        options = self.closed_options()
        options['allowed_calls'] = {}
        self.assertIn('missing_call_contract', self.kinds(self.CLOSED, **options))
        self.assertIn('call_contract_membership', self.kinds(self.CLOSED, **options))

    def test_call_contract_has_no_unclaimed_reader(self):
        self.assertIn('call_contract_membership',
                      self.kinds(allowed_calls={(self.PATH, 'nonexistent'): set()}))

    def test_remaining_families_are_not_empty_labels(self):
        self.assertIn('empty_family', self.kinds(remaining={'unfinished': ()}))

    def test_nested_helpers_are_not_covered_by_the_outer_functions_permission(self):
        source = self.RAW + '    def nested():\n        return db.execute("SELECT 2")\n'
        self.assertIn('unclassified_raw_access', self.kinds(source))

    def test_host_permissions_are_optional_only_for_an_isolated_package_tree(self):
        key = (access.HOST_MODULES[0], 'fictional')
        options = dict(remaining={'host': (key,)}, implementation=set(), closed=set(), allowed_calls={})
        self.assertEqual(check_storage_access({}, include_host=False, **options), [])
        self.assertIn('missing_member', {item[0] for item in check_storage_access({}, **options)})


if __name__ == '__main__':
    unittest.main()
