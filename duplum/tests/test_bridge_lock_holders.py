"""Checked open-parent census, not runtime isolation or general flow analysis.

The map names bridge lock/transaction entrances found by this bounded AST check.
It follows direct local assignments, instance attributes assigned in __init__,
and named helper methods returning those expressions, including aliases of
bridge_host. It does not evaluate arbitrary calls, computed getattr names,
lambdas, descriptors or ExitStack. Cache/filesystem locks remain distinguished
from delivery locks. An unlisted entrance fails; open entries remain explicit.
"""
import ast
import copy
from collections import Counter
from functools import lru_cache
from pathlib import Path
import threading
import unittest


PACKAGE = Path(__file__).resolve().parents[1]
ROOT = PACKAGE.parent
STATUSES = frozenset({'ordered in 4c1', 'ordered in 4c2', 'ordered in 4d1', 'ordered in 4d2', 'ordered in 4d3', 'ordered in 5b2', 'ordered in 5b3', 'ordered in 5b4', 'ordered in 5c1', 'one-side, needs no H',
                      'open: 4d', 'open: 5b', 'open: 6', 'open: 8', 'ordered: 5b1, dormant'})
LOCKS = frozenset({'self.store.lock', 'store.lock', 'service.store.lock', 'ledger.lock',
                   'self.ledger.lock', 'self.lock', 'lock', 'views.bridge.lock', 'views.host.lock'})
CONNECTIONS = frozenset({'db', 'conn', 'connection', 'self.db', 'self.conn',
                         'self.connection', 'store.db', 'self.store.db',
                         'ledger.db', 'self.ledger.db'})
SCOPE_CONTEXTS = frozenset({'_crossing_scope', '_delivery_scope', '_worker_delivery_scope', '_worker_maintenance_scope'})
CONTEXTS = frozenset({'transaction', '_transaction', 'claude_connection_context',
                      'reply_tick_context', 'writer', 'delivery_scope'}) | SCOPE_CONTEXTS


def product_sources():
    for folder, prefix in ((ROOT / 'src', 'src/'), (PACKAGE / 'src', 'duplum/src/')):
        if folder.is_dir():
            for path in sorted(folder.rglob('*.py')):
                yield prefix + path.relative_to(folder).as_posix(), path.read_text(encoding='utf-8')


def name(node):
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = name(node.value)
        return base + '.' + node.attr if base else ''
    if isinstance(node, ast.Call):
        base = name(node.func)
        return base + '()' if base else ''
    return ''


@lru_cache(maxsize=1024)
def _syntax_walk(tree):
    """Private read-only tree indexes; every edited source is parsed afresh."""
    return tuple(ast.walk(tree))


@lru_cache(maxsize=512)
def _syntax_children(tree):
    return {node: tuple(ast.iter_child_nodes(node)) for node in _syntax_walk(tree)}


@lru_cache(maxsize=512)
def tree_index(tree):
    """Only immutable parsed trees are shared; each regression parses afresh."""
    nodes = _syntax_walk(tree)
    children = _syntax_children(tree)
    parents = {id(child): node for node in nodes for child in children[node]}
    statements = {node.lineno: node for node in nodes if isinstance(node, (ast.With, ast.AsyncWith))}
    return nodes, parents, statements


@lru_cache(maxsize=512)
def holder_sites(tree, path):
    """Return stable owner/kind/expression entries; line numbers are diagnostic."""
    sites = []
    children = _syntax_children(tree)

    def visit(scope, owner, inherited):
        aliases = dict(inherited)
        nodes, nested = [], []

        def collect(node):
            for child in children[node]:
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    nested.append(child)
                    continue
                nodes.append(child)
                collect(child)
        collect(scope)
        for node in nodes:
            if isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    aliases[alias.asname or alias.name] = alias.name
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    aliases[alias.asname or alias.name] = alias.name
            elif isinstance(node, (ast.Assign, ast.AnnAssign)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                value = node.value
                for target in targets:
                    if isinstance(target, (ast.Tuple, ast.List)) and isinstance(value, (ast.Tuple, ast.List)):
                        for left, right in zip(target.elts, value.elts):
                            if name(left) and name(right):
                                aliases[name(left)] = name(right)
                    elif name(target) and name(value):
                        aliases[name(target)] = name(value)

        def resolved(value):
            current = name(value)
            for _ in range(8):
                parts = current.split('.')
                replacement = None
                for end in range(len(parts), 0, -1):
                    prefix = '.'.join(parts[:end])
                    if prefix in aliases and aliases[prefix] != prefix:
                        replacement = aliases[prefix] + ('.' + '.'.join(parts[end:]) if end < len(parts) else '')
                        break
                if replacement is None or replacement == current:
                    break
                current = replacement
            return current

        if isinstance(scope, ast.ClassDef):
            # Only constructor-written attributes cross sibling method scopes.
            # Preserve the census's standard names rather than renaming self.lock.
            for method in scope.body:
                if isinstance(method, (ast.FunctionDef, ast.AsyncFunctionDef)) and method.name == '__init__':
                    for node in _syntax_walk(method):
                        if isinstance(node, (ast.Assign, ast.AnnAssign)):
                            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                            for target in targets:
                                target_name = name(target)
                                value = resolved(node.value)
                                if (target_name.startswith('self.') and target_name not in LOCKS
                                        and target_name not in CONNECTIONS
                                        and (value in LOCKS or value in CONNECTIONS or
                                             value.endswith(('.bridge', '.bridge_host', '.bridge.lock',
                                                             '.bridge_host.lock', '.bridge.db', '.bridge_host.db')))):
                                    aliases[target_name] = value
            # A fixed point permits a helper returning another direct helper.
            for _ in range(8):
                changed = False
                for method in scope.body:
                    if not isinstance(method, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        continue
                    returns = [node for node in _syntax_walk(method) if isinstance(node, ast.Return)]
                    values = {resolved(node.value) for node in returns if node.value is not None}
                    if len(values) == 1:
                        value = values.pop()
                        key = 'self.' + method.name + '()'
                        if ((value in LOCKS or value in CONNECTIONS or value.endswith(
                                ('.bridge.lock', '.bridge_host.lock', '.bridge.db', '.bridge_host.db')))
                                and aliases.get(key) != value):
                            aliases[key] = value
                            changed = True
                if not changed:
                    break
        elif isinstance(scope, ast.Module):
            # Plain helpers returning a named delivery lock use the same bounded
            # rule as methods. Calls with computed/dynamic bodies are not run.
            for function in scope.body:
                if isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    returns = [node for node in _syntax_walk(function) if isinstance(node, ast.Return)]
                    values = {resolved(node.value) for node in returns if node.value is not None}
                    if len(values) == 1:
                        value = values.pop()
                        if value in LOCKS or value.endswith(('.bridge.lock', '.bridge_host.lock')):
                            aliases[function.name + '()'] = value

        def kind(value):
            text = resolved(value)
            if (text in LOCKS or text.endswith(('.bridge.lock', '.bridge_host.lock'))
                    or path == SPLIT_REQUEST_PATH and text == 'self.views.host.lock'):
                return 'lock', text
            if text in CONNECTIONS or text.endswith(('.bridge.db', '.bridge_host.db')):
                return 'connection', text
            if isinstance(value, ast.Call):
                call = resolved(value.func)
                tail = call.rsplit('.', 1)[-1]
                if tail in CONTEXTS:
                    return 'context', tail
            return None

        def selected_bridge(value):
            return any(resolved(node).endswith(('.bridge.lock', '.bridge_host.lock',
                                                '.bridge.db', '.bridge_host.db'))
                       for node in _syntax_walk(value) if isinstance(node, (ast.Name, ast.Attribute)))

        for node in nodes:
            if (path == 'duplum/src/duplum/claude_delivery.py' and owner == 'ClaudeMod.__init__'
                    and isinstance(node, ast.Call) and name(node.func) == 'self.rows'):
                sites.append((owner, 'implicit-request-read', 'self.rows', node.lineno))
            if isinstance(node, (ast.With, ast.AsyncWith)):
                for item in node.items:
                    values = ([item.context_expr.body, item.context_expr.orelse]
                              if isinstance(item.context_expr, ast.IfExp) else [item.context_expr])
                    for value in values:
                        found = kind(value)
                        if found and (path.startswith('duplum/src/') or
                                      selected_bridge(value) or
                                      found[1] in SCOPE_CONTEXTS):
                            sites.append((owner, *found, node.lineno))
            elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                  and node.func.attr == 'acquire'):
                found = kind(node.func.value)
                if found and found[0] == 'lock' and (path.startswith('duplum/src/')
                                                   or selected_bridge(node.func.value)):
                    sites.append((owner, 'acquire', found[1], node.lineno))
        for node in nested:
            visit(node, owner + '.' + node.name if owner else node.name, aliases)

    visit(tree, '', {})
    return tuple(sorted(sites))


# Keys are (path, owner, kind, expression, occurrence within that owner/kind).
# Each value is (status, reason).
# The reasons describe current authority, not permission to activate split mode.
HOLDERS = {
    ('duplum/src/duplum/owner_protocol.py', 'BridgeAdmissions.unsent_absence', 'context', '_transaction', 1):
        ('one-side, needs no H', 'Read-only D snapshot; supplied digest is captured by the host endpoint under H before the host writer.'),
    ('duplum/src/duplum/storage.py', '_prepare_locked', 'context', 'transaction', 1):
        ('one-side, needs no H', 'Offline preparation; host file untouched.'),
    # Dormant C2a relay. The callback is outside these D-only regions.
    ('duplum/src/duplum/claude_attachment_relay.py', 'Relay._writer', 'context', 'transaction', 1):
        ('one-side, needs no H', 'Fixture-bound relay writer. It reserves and decides using D facts only.'),
    ('duplum/src/duplum/claude_attachment_relay.py', 'Relay.clear', 'lock', 'self.lock', 1):
        ('one-side, needs no H', 'Retire volatile callback addresses after the local clear commits.'),
    ('duplum/src/duplum/claude_attachment_relay.py', 'Relay.lookup', 'acquire', 'self.lock', 1):
        ('one-side, needs no H', 'Nonblocking exact handout lookup without a host or provider call.'),
    ('duplum/src/duplum/alone.py', 'AloneStore.__init__', 'context', 'transaction', 1):
        ('one-side, needs no H', 'Explicitly shared proof-store binding; no independent host view or split authority.'),
    ('duplum/src/duplum/alone.py', 'AloneStore.close', 'lock', 'self.lock', 1):
        ('one-side, needs no H', 'Explicitly shared proof-store binding; no independent host view or split authority.'),
    ('duplum/src/duplum/alone.py', '_Reservation.payload', 'lock', 'self.store.lock', 1):
        ('one-side, needs no H', 'Explicitly shared proof-store binding; no independent host view or split authority.'),
    ('duplum/src/duplum/alone_driver.py', 'Driver._current', 'lock', 'self.ledger.lock', 1):
        ('one-side, needs no H', 'Explicitly shared proof-store binding; no independent host view or split authority.'),
    ('duplum/src/duplum/alone_driver.py', 'Driver.run', 'lock', 'self.ledger.lock', 1):
        ('one-side, needs no H', 'Explicitly shared proof-store binding; no independent host view or split authority.'),
    ('duplum/src/duplum/alone_driver.py', 'Driver.run', 'lock', 'self.ledger.lock', 2):
        ('one-side, needs no H', 'Explicitly shared proof-store binding; no independent host view or split authority.'),
    ('duplum/src/duplum/alone_driver.py', 'Driver.tick', 'context', 'transaction', 1):
        ('one-side, needs no H', 'Explicitly shared proof-store binding; no independent host view or split authority.'),
    ('duplum/src/duplum/alone_driver.py', 'Driver.tick', 'context', 'transaction', 2):
        ('one-side, needs no H', 'Explicitly shared proof-store binding; no independent host view or split authority.'),
    ('duplum/src/duplum/alone_driver.py', 'Driver.tick', 'lock', 'self.ledger.lock', 1):
        ('one-side, needs no H', 'Explicitly shared proof-store binding; no independent host view or split authority.'),
    ('duplum/src/duplum/alone_driver.py', 'Driver.tick', 'lock', 'self.ledger.lock', 2):
        ('one-side, needs no H', 'Explicitly shared proof-store binding; no independent host view or split authority.'),
    ('duplum/src/duplum/alone_driver.py', 'Driver.tick', 'lock', 'self.ledger.lock', 3):
        ('one-side, needs no H', 'Explicitly shared proof-store binding; no independent host view or split authority.'),
    ('duplum/src/duplum/alone_driver.py', 'Driver.tick', 'lock', 'self.ledger.lock', 4):
        ('one-side, needs no H', 'Explicitly shared proof-store binding; no independent host view or split authority.'),
    ('duplum/src/duplum/antigravity_delivery.py', 'Messages.__init__', 'context', 'writer', 1):
        ('open: 8', 'Build 8 binds split startup and cached adapters; builds 6/7 prepare the layouts, and build 9 alone activates them.'),
    ('duplum/src/duplum/antigravity_delivery.py', 'Messages.capture', 'lock', 'self.store.lock', 1):
        ('open: 4d', 'Real request rows/save or inherited H request writer; include HTTP poll as well as worker callers.'),
    ('duplum/src/duplum/antigravity_delivery.py', 'Messages.configuration', 'lock', 'self.store.lock', 1):
        ('one-side, needs no H', 'Only in-memory configured key/heartbeat state under the delivery mutex.'),
    ('duplum/src/duplum/antigravity_delivery.py', 'Messages.poll', 'context', 'writer', 1):
        ('open: 4d', 'Real request rows/save or inherited H request writer; include HTTP poll as well as worker callers.'),
    ('duplum/src/duplum/antigravity_delivery.py', 'Messages.poll', 'lock', 'self.store.lock', 1):
        ('open: 4d', 'Real request rows/save or inherited H request writer; include HTTP poll as well as worker callers.'),
    ('duplum/src/duplum/antigravity_delivery.py', 'Messages.report', 'context', 'writer', 1):
        ('open: 4d', 'Real request rows/save or inherited H request writer; include HTTP poll as well as worker callers.'),
    ('duplum/src/duplum/antigravity_delivery.py', 'Messages.status', 'lock', 'self.store.lock', 1):
        ('one-side, needs no H', 'Only in-memory configured key/heartbeat state under the delivery mutex.'),
    ('duplum/src/duplum/antigravity_delivery.py', 'Messages.tick', 'lock', 'self.store.lock', 1):
        ('open: 4d', 'Real request rows/save or inherited H request writer; include HTTP poll as well as worker callers.'),
    ('duplum/src/duplum/antigravity_delivery.py', 'Messages.tick', 'lock', 'self.store.lock', 2):
        ('open: 4d', 'Real request rows/save or inherited H request writer; include HTTP poll as well as worker callers.'),
    ('duplum/src/duplum/antigravity_delivery.py', 'Messages.tick', 'lock', 'self.store.lock', 3):
        ('open: 4d', 'Real request rows/save or inherited H request writer; include HTTP poll as well as worker callers.'),
    ('duplum/src/duplum/antigravity_delivery.py', 'writer', 'context', 'writer', 1):
        ('open: 4d', 'Real request rows/save or inherited H request writer; include HTTP poll as well as worker callers.'),
    ('duplum/src/duplum/chat_directory.py', 'ChatDirectory._advance_claude_coverage', 'lock', 'self.lock', 1):
        ('one-side, needs no H', 'Directory observation/cache mutex, not a delivery connection lock or host request callback.'),
    ('duplum/src/duplum/chat_directory.py', 'ChatDirectory._advance_claude_coverage', 'lock', 'self.lock', 2):
        ('one-side, needs no H', 'Directory observation/cache mutex, not a delivery connection lock or host request callback.'),
    ('duplum/src/duplum/chat_directory.py', 'ChatDirectory._claude_candidates', 'lock', 'self.lock', 1):
        ('one-side, needs no H', 'Directory observation/cache mutex, not a delivery connection lock or host request callback.'),
    ('duplum/src/duplum/chat_directory.py', 'ChatDirectory._claude_folder_heads', 'lock', 'self.lock', 1):
        ('one-side, needs no H', 'Directory observation/cache mutex, not a delivery connection lock or host request callback.'),
    ('duplum/src/duplum/chat_directory.py', 'ChatDirectory._observe_claude_project', 'lock', 'self.lock', 1):
        ('one-side, needs no H', 'Directory observation/cache mutex, not a delivery connection lock or host request callback.'),
    ('duplum/src/duplum/chat_directory.py', 'ChatDirectory._publish', 'lock', 'self.lock', 1):
        ('one-side, needs no H', 'Directory observation/cache mutex, not a delivery connection lock or host request callback.'),
    ('duplum/src/duplum/chat_directory.py', 'ChatDirectory._resolve_claude', 'lock', 'self.lock', 1):
        ('one-side, needs no H', 'Directory observation/cache mutex, not a delivery connection lock or host request callback.'),
    ('duplum/src/duplum/chat_directory.py', 'ChatDirectory._resolve_claude', 'lock', 'self.lock', 2):
        ('one-side, needs no H', 'Directory observation/cache mutex, not a delivery connection lock or host request callback.'),
    ('duplum/src/duplum/chat_directory.py', 'ChatDirectory.claude_metadata', 'lock', 'self.lock', 1):
        ('one-side, needs no H', 'Directory observation/cache mutex, not a delivery connection lock or host request callback.'),
    ('duplum/src/duplum/chat_directory.py', 'ChatDirectory.continuations_published', 'lock', 'self.lock', 1):
        ('one-side, needs no H', 'Directory observation/cache mutex, not a delivery connection lock or host request callback.'),
    ('duplum/src/duplum/chat_directory.py', 'ChatDirectory.continued', 'lock', 'self.lock', 1):
        ('one-side, needs no H', 'Directory observation/cache mutex, not a delivery connection lock or host request callback.'),
    ('duplum/src/duplum/chat_directory.py', 'ChatDirectory.list_agents', 'lock', 'self.lock', 1):
        ('one-side, needs no H', 'Directory observation/cache mutex, not a delivery connection lock or host request callback.'),
    ('duplum/src/duplum/chat_directory.py', 'ChatDirectory.resolve', 'lock', 'self.lock', 1):
        ('one-side, needs no H', 'Directory observation/cache mutex, not a delivery connection lock or host request callback.'),
    ('duplum/src/duplum/chat_directory.py', 'ChatDirectory.resolve', 'lock', 'self.lock', 2):
        ('one-side, needs no H', 'Directory observation/cache mutex, not a delivery connection lock or host request callback.'),
    ('duplum/src/duplum/chat_directory.py', 'ChatDirectory.resolve', 'lock', 'self.lock', 3):
        ('one-side, needs no H', 'Directory observation/cache mutex, not a delivery connection lock or host request callback.'),
    ('duplum/src/duplum/chat_directory.py', 'ChatDirectory.resolve', 'lock', 'self.lock', 4):
        ('one-side, needs no H', 'Directory observation/cache mutex, not a delivery connection lock or host request callback.'),
    ('duplum/src/duplum/chat_directory.py', 'ChatDirectory.status', 'lock', 'self.lock', 1):
        ('one-side, needs no H', 'Directory observation/cache mutex, not a delivery connection lock or host request callback.'),
    ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.any_ready', 'context', 'claude_connection_context', 1):
        ('ordered in 4c1', 'C01-C15: H scope precedes the existing D lock/context and its maintenance callbacks.'),
    ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.any_ready', 'lock', 'self.store.lock', 1):
        ('ordered in 4c1', 'C01-C15: H scope precedes the existing D lock/context and its maintenance callbacks.'),
    ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.call', 'context', 'claude_connection_context', 1):
        ('ordered in 4c1', 'C01-C15: H scope precedes the existing D lock/context and its maintenance callbacks.'),
    ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.call', 'context', 'claude_connection_context', 2):
        ('ordered in 4c1', 'C01-C15: H scope precedes the existing D lock/context and its maintenance callbacks.'),
    ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.call', 'context', 'claude_connection_context', 3):
        ('ordered in 4c1', 'C01-C15: H scope precedes the existing D lock/context and its maintenance callbacks.'),
    ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.call', 'context', 'claude_connection_context', 4):
        ('ordered in 4c1', 'C01-C15: H scope precedes the existing D lock/context and its maintenance callbacks.'),
    ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.call', 'context', 'claude_connection_context', 5):
        ('ordered in 4c1', 'C01-C15: H scope precedes the existing D lock/context and its maintenance callbacks.'),
    ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.call', 'context', 'claude_connection_context', 6):
        ('ordered in 4c1', 'C01-C15: H scope precedes the existing D lock/context and its maintenance callbacks.'),
    ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.call', 'lock', 'self.store.lock', 1):
        ('ordered in 4c1', 'C01-C15: H scope precedes the existing D lock/context and its maintenance callbacks.'),
    ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.call', 'lock', 'self.store.lock', 2):
        ('ordered in 4c1', 'C01-C15: H scope precedes the existing D lock/context and its maintenance callbacks.'),
    ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.call', 'lock', 'self.store.lock', 3):
        ('ordered in 4c1', 'C01-C15: H scope precedes the existing D lock/context and its maintenance callbacks.'),
    ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.call', 'lock', 'self.store.lock', 4):
        ('ordered in 4c1', 'C01-C15: H scope precedes the existing D lock/context and its maintenance callbacks.'),
    ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.call', 'lock', 'self.store.lock', 5):
        ('ordered in 4c1', 'C01-C15: H scope precedes the existing D lock/context and its maintenance callbacks.'),
    ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.call', 'lock', 'self.store.lock', 6):
        ('ordered in 4c1', 'C01-C15: H scope precedes the existing D lock/context and its maintenance callbacks.'),
    ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.capability', 'context', 'claude_connection_context', 1):
        ('ordered in 4c1', 'C01-C15: H scope precedes the existing D lock/context and its maintenance callbacks.'),
    ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.capability', 'lock', 'self.store.lock', 1):
        ('ordered in 4c1', 'C01-C15: H scope precedes the existing D lock/context and its maintenance callbacks.'),
    ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.pair', 'context', 'claude_connection_context', 1):
        ('ordered in 4c1', 'C01-C15: H scope precedes the existing D lock/context and its maintenance callbacks.'),
    ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.pair', 'lock', 'self.store.lock', 1):
        ('ordered in 4c1', 'C01-C15: H scope precedes the existing D lock/context and its maintenance callbacks.'),
    ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.peer_capability', 'context', 'claude_connection_context', 1):
        ('ordered in 4c1', 'C01-C15: H scope precedes the existing D lock/context and its maintenance callbacks.'),
    ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.peer_capability', 'lock', 'self.store.lock', 1):
        ('ordered in 4c1', 'C01-C15: H scope precedes the existing D lock/context and its maintenance callbacks.'),
    ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.poll_call', 'context', 'claude_connection_context', 1):
        ('ordered in 4c1', 'C01-C15: H scope precedes the existing D lock/context and its maintenance callbacks.'),
    ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.poll_call', 'context', 'claude_connection_context', 2):
        ('ordered in 4c1', 'C01-C15: H scope precedes the existing D lock/context and its maintenance callbacks.'),
    ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.poll_call', 'lock', 'self.store.lock', 1):
        ('ordered in 4c1', 'C01-C15: H scope precedes the existing D lock/context and its maintenance callbacks.'),
    ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.poll_call', 'lock', 'self.store.lock', 2):
        ('ordered in 4c1', 'C01-C15: H scope precedes the existing D lock/context and its maintenance callbacks.'),
    ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.revoke', 'context', 'claude_connection_context', 1):
        ('ordered in 4c1', 'C01-C15: H scope precedes the existing D lock/context and its maintenance callbacks.'),
    ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.revoke', 'lock', 'self.store.lock', 1):
        ('ordered in 4c1', 'C01-C15: H scope precedes the existing D lock/context and its maintenance callbacks.'),
    ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.setup_code', 'context', 'claude_connection_context', 1):
        ('ordered in 4c1', 'C01-C15: H scope precedes the existing D lock/context and its maintenance callbacks.'),
    ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.setup_code', 'lock', 'self.store.lock', 1):
        ('ordered in 4c1', 'C01-C15: H scope precedes the existing D lock/context and its maintenance callbacks.'),
    ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.setup_status', 'context', 'claude_connection_context', 1):
        ('ordered in 4c1', 'C01-C15: H scope precedes the existing D lock/context and its maintenance callbacks.'),
    ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.setup_status', 'lock', 'self.store.lock', 1):
        ('ordered in 4c1', 'C01-C15: H scope precedes the existing D lock/context and its maintenance callbacks.'),
    ('duplum/src/duplum/cli/watch_peer.py', 'enroll_launch', 'context', 'transaction', 1):
        ('open: 8', 'Build 8 qualifies split enrollment and exclusive-opener wiring after builds 6/7; build 9 activates it. Current shared CLI behavior is unchanged.'),
    ('duplum/src/duplum/cli/watch_peer.py', 'main', 'context', 'transaction', 1):
        ('open: 8', 'Build 8 qualifies split enrollment and exclusive-opener wiring after builds 6/7; build 9 activates it. Current shared CLI behavior is unchanged.'),
    ('duplum/src/duplum/cli/watch_peer.py', 'main', 'context', 'transaction', 2):
        ('open: 8', 'Build 8 qualifies split enrollment and exclusive-opener wiring after builds 6/7; build 9 activates it. Current shared CLI behavior is unchanged.'),
    ('duplum/src/duplum/cli/watch_peer.py', 'main', 'context', 'transaction', 3):
        ('open: 8', 'Build 8 qualifies split enrollment and exclusive-opener wiring after builds 6/7; build 9 activates it. Current shared CLI behavior is unchanged.'),
    ('duplum/src/duplum/cli/watch_peer.py', 'main', 'context', 'transaction', 4):
        ('open: 8', 'Build 8 qualifies split enrollment and exclusive-opener wiring after builds 6/7; build 9 activates it. Current shared CLI behavior is unchanged.'),
    ('duplum/src/duplum/codex_delivery.py', 'CodexDelivery._previous_codex_envelope', 'lock', 'self.store.lock', 1):
        ('one-side, needs no H', 'Only exact immutable admission/execution reads; transcript preflight and I/O stay outside this lock.'),
    ('duplum/src/duplum/move_preflight.py', 'inspection_window', 'lock', 'lock', 1):
        ('one-side, needs no H', 'Read-only inspection evidence under the registered caller lock; no delivery write or callback.'),
    ('duplum/src/duplum/namespace.py', 'Namespace.backfill', 'lock', 'self.lock', 1):
        ('open: 6', 'Build 6 prepares and backfills the offline D namespace; build 7 qualifies its inverse before build 8 binds it live.'),
    ('duplum/src/duplum/namespace.py', 'Namespace.delivery_membership', 'lock', 'self.lock', 1):
        ('one-side, needs no H', 'Fixed bridge namespace/membership read on its already-bound connection.'),
    ('duplum/src/duplum/namespace.py', 'Namespace.foreign_class', 'lock', 'self.lock', 1):
        ('one-side, needs no H', 'Fixed bridge namespace/membership read on its already-bound connection.'),
    ('duplum/src/duplum/namespace.py', 'Namespace.host_id_status', 'lock', 'self.lock', 1):
        ('one-side, needs no H', 'Fixed bridge namespace/membership read on its already-bound connection.'),
    ('duplum/src/duplum/namespace.py', 'Namespace.lookup', 'lock', 'self.lock', 1):
        ('open: 8', 'Build 8 binds the live D namespace after builds 6/7; idle-H prefix commits and D-only epoch accounting are required before build 9 activation.'),
    ('duplum/src/duplum/namespace.py', 'Namespace.reserve', 'lock', 'self.lock', 1):
        ('open: 8', 'Build 8 binds the live D namespace after builds 6/7; idle-H prefix commits and D-only epoch accounting are required before build 9 activation.'),
    ('duplum/src/duplum/owner_api.py', '_automatic_retire', 'context', 'transaction', 1):
        ('ordered in 4d1', 'O01-O10: H precedes the existing region when reached through the bridge host; current full-host routing stays shared until 5a.'),
    ('duplum/src/duplum/owner_api.py', 'dismiss_waiting', 'context', 'transaction', 1):
        ('ordered in 4d1', 'O01-O10: H precedes the existing region when reached through the bridge host; current full-host routing stays shared until 5a.'),
    ('duplum/src/duplum/owner_api.py', 'enable_antigravity', 'context', 'writer', 1):
        ('open: 4d', 'AG08/U5: existing Antigravity H writer and policy interval is the 4d2 caller closure; no commit point moves.'),
    ('duplum/src/duplum/owner_api.py', 'held_acceptance', 'lock', 'store.lock', 1):
        ('ordered in 4c2', 'R10-R12: direct entrance takes H before its existing D read lock; inherited 4d parents remain open.'),
    ('duplum/src/duplum/owner_api.py', 'held_state', 'lock', 'store.lock', 1):
        ('ordered in 4d1', 'O01-O10: H precedes the existing region when reached through the bridge host; current full-host routing stays shared until 5a.'),
    ('duplum/src/duplum/owner_api.py', 'inspect', 'lock', 'store.lock', 1):
        ('ordered in 4d1', 'O01-O10: H precedes the existing region when reached through the bridge host; current full-host routing stays shared until 5a.'),
    ('duplum/src/duplum/owner_api.py', 'record', 'lock', 'store.lock', 1):
        ('ordered in 4c2', 'R10-R12: direct entrance takes H before its existing D read lock; inherited 4d parents remain open.'),
    ('duplum/src/duplum/owner_api.py', 'record_opened', 'context', 'transaction', 1):
        ('ordered in 4d1', 'O01-O10: H precedes the existing region when reached through the bridge host; current full-host routing stays shared until 5a.'),
    ('duplum/src/duplum/owner_api.py', 'release_due', 'context', 'transaction', 1):
        ('ordered in 4d1', 'O01-O10: H precedes the existing region when reached through the bridge host; current full-host routing stays shared until 5a.'),
    ('duplum/src/duplum/owner_api.py', 'release_due', 'lock', 'store.lock', 1):
        ('ordered in 4d1', 'O01-O10: H precedes the existing region when reached through the bridge host; current full-host routing stays shared until 5a.'),
    ('duplum/src/duplum/owner_api.py', 'release_eligible', 'lock', 'store.lock', 1):
        ('ordered in 4c2', 'R10-R12: direct entrance takes H before its existing D read lock; inherited 4d parents remain open.'),
    ('duplum/src/duplum/owner_api.py', 'retire', 'context', 'transaction', 1):
        ('ordered in 4d1', 'O01-O10: H precedes the existing region when reached through the bridge host; current full-host routing stays shared until 5a.'),
    ('duplum/src/duplum/owner_api.py', 'waiting_items', 'lock', 'store.lock', 1):
        ('ordered in 4d1', 'O01-O10: H precedes the existing region when reached through the bridge host; current full-host routing stays shared until 5a.'),
    ('duplum/src/duplum/owner_api.py', 'waiting_state', 'lock', 'store.lock', 1):
        ('ordered in 4d1', 'O01-O10: H precedes the existing region when reached through the bridge host; current full-host routing stays shared until 5a.'),
    ('duplum/src/duplum/owner_protocol.py', 'BridgeAdmissions._transaction', 'lock', 'self.lock', 1):
        ('one-side, needs no H', 'Dormant bridge-owned protocol transaction; all host inputs are already plain values.'),
    ('duplum/src/duplum/owner_protocol.py', 'BridgeAdmissions.admit', 'context', '_transaction', 1):
        ('one-side, needs no H', 'Dormant bridge-owned protocol transaction; all host inputs are already plain values.'),
    ('duplum/src/duplum/owner_protocol.py', 'BridgeAdmissions.changes', 'context', '_transaction', 1):
        ('one-side, needs no H', 'Dormant bridge-owned protocol transaction; all host inputs are already plain values.'),
    ('duplum/src/duplum/owner_protocol.py', 'BridgeAdmissions.dispatchable', 'context', '_transaction', 1):
        ('one-side, needs no H', 'Dormant bridge-owned protocol transaction; all host inputs are already plain values.'),
    ('duplum/src/duplum/owner_protocol.py', 'BridgeAdmissions.lookup', 'context', '_transaction', 1):
        ('one-side, needs no H', 'Dormant bridge-owned protocol transaction; all host inputs are already plain values.'),
    ('duplum/src/duplum/owner_protocol.py', 'BridgeAdmissions.prune', 'context', '_transaction', 1):
        ('one-side, needs no H', 'Dormant bridge-owned protocol transaction; all host inputs are already plain values.'),
    ('duplum/src/duplum/owner_protocol.py', 'BridgeAdmissions.record', 'context', '_transaction', 1):
        ('one-side, needs no H', 'Dormant bridge-owned protocol transaction; all host inputs are already plain values.'),
    ('duplum/src/duplum/owner_protocol.py', 'BridgeAdmissions.records', 'context', '_transaction', 1):
        ('one-side, needs no H', 'Dormant bridge-owned protocol transaction; all host inputs are already plain values.'),
    ('duplum/src/duplum/owner_protocol.py', 'BridgeAdmissions.refuse_missing', 'context', '_transaction', 1):
        ('one-side, needs no H', 'Dormant bridge-owned protocol transaction; all host inputs are already plain values.'),
    ('duplum/src/duplum/owner_protocol.py', 'BridgeAdmissions.save', 'context', '_transaction', 1):
        ('one-side, needs no H', 'Dormant bridge-owned protocol transaction; all host inputs are already plain values.'),
    ('duplum/src/duplum/owner_protocol.py', 'BridgeAdmissions.trim_changes', 'context', '_transaction', 1):
        ('one-side, needs no H', 'Dormant bridge-owned protocol transaction; all host inputs are already plain values.'),
    ('duplum/src/duplum/peer_bridge.py', 'PeerBridge.__init__', 'context', 'transaction', 1):
        ('one-side, needs no H', 'Bridge schema/authentication/nonce/lifecycle facts only; any native preflight stays outside this region.'),
    ('duplum/src/duplum/peer_bridge.py', 'PeerBridge.authenticate', 'context', 'transaction', 1):
        ('one-side, needs no H', 'Bridge schema/authentication/nonce/lifecycle facts only; any native preflight stays outside this region.'),
    ('duplum/src/duplum/peer_bridge.py', 'PeerBridge.authorize', 'context', 'transaction', 1):
        ('one-side, needs no H', 'Bridge schema/authentication/nonce/lifecycle facts only; any native preflight stays outside this region.'),
    ('duplum/src/duplum/peer_bridge.py', 'PeerBridge.authorize', 'lock', 'self.store.lock', 1):
        ('one-side, needs no H', 'Bridge schema/authentication/nonce/lifecycle facts only; any native preflight stays outside this region.'),
    ('duplum/src/duplum/peer_bridge.py', 'PeerBridge.challenge', 'lock', 'self.store.lock', 1):
        ('one-side, needs no H', 'Bridge schema/authentication/nonce/lifecycle facts only; any native preflight stays outside this region.'),
    ('duplum/src/duplum/peer_bridge.py', 'PeerBridge.list_peers', 'lock', 'self.store.lock', 1):
        ('one-side, needs no H', 'Bridge schema/authentication/nonce/lifecycle facts only; any native preflight stays outside this region.'),
    ('duplum/src/duplum/peer_bridge.py', 'PeerBridge.list_peers', 'lock', 'self.store.lock', 2):
        ('one-side, needs no H', 'Bridge schema/authentication/nonce/lifecycle facts only; any native preflight stays outside this region.'),
    ('duplum/src/duplum/peer_bridge.py', 'PeerBridge.rpc', 'lock', 'self.store.lock', 1):
        ('one-side, needs no H', 'Initial credential/principal read only, before dispatch.'),
    ('duplum/src/duplum/peer_bridge.py', 'PeerBridge.rpc', 'lock', 'self.store.lock', 2):
        ('ordered in 4c2', 'R01/R02/R05/R06: bound H scope precedes this same D reply/list region; live payload callback unchanged.'),
    ('duplum/src/duplum/peer_bridge.py', 'PeerBridge.rpc', 'lock', 'self.store.lock', 3):
        ('ordered in 4c2', 'R01/R02/R05/R06: bound H scope precedes this same D reply/list region; live payload callback unchanged.'),
    ('duplum/src/duplum/peer_bridge.py', 'PeerBridge.send', 'context', 'transaction', 1):
        ('ordered in 4c2', 'R03/R04/R07-R09: H scope spans this existing D duplicate/result/capacity region through its original exit.'),
    ('duplum/src/duplum/peer_bridge.py', 'PeerBridge.send', 'lock', 'self.store.lock', 1):
        ('ordered in 4c2', 'R03/R04/R07-R09: H scope spans this existing D duplicate/result/capacity region through its original exit.'),
    ('duplum/src/duplum/peer_bridge.py', 'PeerBridge.send', 'lock', 'self.store.lock', 2):
        ('ordered in 4c2', 'R03/R04/R07-R09: H scope spans this existing D duplicate/result/capacity region through its original exit.'),
    ('duplum/src/duplum/peer_bridge.py', 'SharedBridge.authenticate', 'context', 'transaction', 1):
        ('one-side, needs no H', 'Bridge schema/authentication/nonce/lifecycle facts only; any native preflight stays outside this region.'),
    ('duplum/src/duplum/peer_bridge.py', 'SharedBridge.authorize', 'context', 'transaction', 1):
        ('one-side, needs no H', 'Bridge schema/authentication/nonce/lifecycle facts only; any native preflight stays outside this region.'),
    ('duplum/src/duplum/peer_bridge.py', 'SharedBridge.authorize', 'lock', 'self.store.lock', 1):
        ('one-side, needs no H', 'Bridge schema/authentication/nonce/lifecycle facts only; any native preflight stays outside this region.'),
    ('duplum/src/duplum/peer_bridge.py', 'SharedBridge.challenge', 'lock', 'self.store.lock', 1):
        ('one-side, needs no H', 'Bridge schema/authentication/nonce/lifecycle facts only; any native preflight stays outside this region.'),
    ('duplum/src/duplum/peer_bridge.py', 'SharedBridge.enabled', 'lock', 'self.store.lock', 1):
        ('one-side, needs no H', 'Bridge schema/authentication/nonce/lifecycle facts only; any native preflight stays outside this region.'),
    ('duplum/src/duplum/peer_bridge.py', 'SharedBridge.policy', 'lock', 'self.store.lock', 1):
        ('one-side, needs no H', 'Bridge schema/authentication/nonce/lifecycle facts only; any native preflight stays outside this region.'),
    ('duplum/src/duplum/peer_bridge.py', 'SharedBridge.rpc', 'lock', 'self.store.lock', 1):
        ('one-side, needs no H', 'Initial credential/principal read only, before dispatch.'),
    ('duplum/src/duplum/peer_bridge.py', 'SharedBridge.rpc', 'lock', 'self.store.lock', 2):
        ('ordered in 4c2', 'R01/R02/R05/R06: bound H scope precedes this same D reply/list region; live payload callback unchanged.'),
    ('duplum/src/duplum/peer_bridge.py', 'SharedBridge.rpc', 'lock', 'self.store.lock', 3):
        ('ordered in 4c2', 'R01/R02/R05/R06: bound H scope precedes this same D reply/list region; live payload callback unchanged.'),
    ('duplum/src/duplum/peer_bridge.py', 'SharedBridge.send', 'context', 'transaction', 1):
        ('ordered in 4c2', 'R03/R04/R07-R09: H scope spans this existing D duplicate/result/capacity region through its original exit.'),
    ('duplum/src/duplum/peer_bridge.py', 'SharedBridge.send', 'lock', 'self.store.lock', 1):
        ('ordered in 4c2', 'R03/R04/R07-R09: H scope spans this existing D duplicate/result/capacity region through its original exit.'),
    ('duplum/src/duplum/peer_bridge.py', 'SharedBridge.send', 'lock', 'self.store.lock', 2):
        ('one-side, needs no H', 'Current entry/readiness snapshot uses D plus room/cache facts; no request maintenance or H SQL.'),
    ('duplum/src/duplum/peer_bridge.py', 'SharedBridge.send', 'lock', 'self.store.lock', 3):
        ('one-side, needs no H', 'Current entry/readiness snapshot uses D plus room/cache facts; no request maintenance or H SQL.'),
    ('duplum/src/duplum/peer_bridge.py', '_project_result_terminal', 'lock', 'store.lock', 1):
        ('one-side, needs no H', 'Bridge schema/authentication/nonce/lifecycle facts only; any native preflight stays outside this region.'),
    ('duplum/src/duplum/peer_bridge.py', '_with_schema', 'context', 'transaction', 1):
        ('open: 8', 'Build 8 binds split schema/enrollment and the exclusive opener after builds 6/7; build 9 activates it. Current shared-file behavior is unchanged.'),
    ('duplum/src/duplum/peer_bridge.py', 'enroll', 'context', 'transaction', 1):
        ('open: 8', 'Build 8 binds split schema/enrollment and the exclusive opener after builds 6/7; build 9 activates it. Current shared-file behavior is unchanged.'),
    ('duplum/src/duplum/peer_bridge.py', 'initialize_service', 'context', 'transaction', 1):
        ('open: 8', 'Build 8 binds split schema/enrollment and the exclusive opener after builds 6/7; build 9 activates it. Current shared-file behavior is unchanged.'),
    ('duplum/src/duplum/peer_bridge.py', 'transaction', 'acquire', 'lock', 1):
        ('one-side, needs no H', 'Bridge schema/authentication/nonce/lifecycle facts only; any native preflight stays outside this region.'),
    ('duplum/src/duplum/peer_bridge.py', 'update_endpoint', 'context', 'transaction', 1):
        ('open: 8', 'Build 8 binds split schema/enrollment and the exclusive opener after builds 6/7; build 9 activates it. Current shared-file behavior is unchanged.'),
    ('duplum/src/duplum/peer_bridge.py', 'update_service_policy', 'context', 'transaction', 1):
        ('open: 8', 'Build 8 binds split schema/enrollment and the exclusive opener after builds 6/7; build 9 activates it. Current shared-file behavior is unchanged.'),
    ('duplum/src/duplum/peer_inbox.py', 'PeerInbox.rpc', 'context', 'transaction', 1):
        ('one-side, needs no H', 'Inbox credential and message records only; native namespace facts are on the current connection.'),
    ('duplum/src/duplum/peer_inbox.py', 'PeerInbox.rpc', 'lock', 'self.store.lock', 1):
        ('one-side, needs no H', 'Inbox credential and message records only; native namespace facts are on the current connection.'),
    ('duplum/src/duplum/peer_progress.py', '_store_observation', 'lock', 'store.lock', 1):
        ('ordered in 4c2', 'P01: direct observation enters H before its existing D lock/savepoint; inherited 4d/5b producers remain open.'),
    ('duplum/src/duplum/peer_reply_delivery.py', 'ReplyDelivery.__init__', 'context', 'transaction', 1):
        ('one-side, needs no H', 'Retired notice authentication/maintenance/acknowledgment records only; no host callback.'),
    ('duplum/src/duplum/peer_reply_delivery.py', 'ReplyDelivery.authenticate', 'context', 'transaction', 1):
        ('one-side, needs no H', 'Retired notice authentication/maintenance/acknowledgment records only; no host callback.'),
    ('duplum/src/duplum/peer_reply_delivery.py', 'ReplyDelivery.challenge', 'lock', 'self.store.lock', 1):
        ('one-side, needs no H', 'Retired notice authentication/maintenance/acknowledgment records only; no host callback.'),
    ('duplum/src/duplum/peer_reply_delivery.py', 'ReplyDelivery.revoke', 'context', 'transaction', 1):
        ('one-side, needs no H', 'Retired notice authentication/maintenance/acknowledgment records only; no host callback.'),
    ('duplum/src/duplum/peer_reply_delivery.py', 'ReplyDelivery.status', 'lock', 'self.store.lock', 1):
        ('one-side, needs no H', 'Retired notice authentication/maintenance/acknowledgment records only; no host callback.'),
    ('duplum/src/duplum/peer_reply_delivery.py', 'ReplyDelivery.tick', 'context', 'reply_tick_context', 1):
        ('one-side, needs no H', 'Retired notice authentication/maintenance/acknowledgment records only; no host callback.'),
    ('duplum/src/duplum/peer_reply_delivery.py', 'ReplyDelivery.tick', 'lock', 'self.store.lock', 1):
        ('one-side, needs no H', 'Retired notice authentication/maintenance/acknowledgment records only; no host callback.'),
    ('duplum/src/duplum/peer_reply_delivery.py', '_offline', 'context', 'transaction', 1):
        ('one-side, needs no H', 'Retired notice authentication/maintenance/acknowledgment records only; no host callback.'),
    ('duplum/src/duplum/storage.py', 'initialize_proof', 'context', 'transaction', 1):
        ('one-side, needs no H', 'New proof-store initialization under offline exclusive ownership.'),
    ('duplum/src/duplum/storage_views.py', '_crossing_scope', 'lock', 'views.bridge.lock', 1):
        ('ordered in 4c1', 'Exact bound views; shared no-op, split H-only or H-before-D mechanics.'),
    ('duplum/src/duplum/storage_views.py', '_crossing_scope', 'lock', 'views.host.lock', 1):
        ('ordered in 4c1', 'Exact bound views; shared no-op, split H-only or H-before-D mechanics.'),
    ('duplum/src/duplum/storage_views.py', '_host_scope', 'lock', 'views.host.lock', 1):
        ('ordered in 4c1', 'Exact bound views; shared no-op, split H-only or H-before-D mechanics.'),
    ('src/claude_attachment_adapter.py', 'ClaudeAttachmentAdapter.event', 'context', '_delivery_scope', 1):
        ('ordered in 4c1', 'N01-N05: detached preparation precedes the bound H-then-D entrance; current H exit remains authoritative.'),
    ('src/claude_attachment_adapter.py', 'ClaudeAttachmentAdapter.event', 'context', '_delivery_scope', 2):
        ('ordered in 4c1', 'N01-N05: detached preparation precedes the bound H-then-D entrance; current H exit remains authoritative.'),
    ('src/claude_attachment_adapter.py', 'ClaudeAttachmentAdapter.event', 'context', '_delivery_scope', 3):
        ('ordered in 4c1', 'N01-N05: detached preparation precedes the bound H-then-D entrance; current H exit remains authoritative.'),
    ('src/claude_attachment_adapter.py', 'ClaudeAttachmentAdapter.poll', 'context', '_delivery_scope', 1):
        ('ordered in 4c1', 'N01-N05: detached preparation precedes the bound H-then-D entrance; current H exit remains authoritative.'),
    ('src/claude_delivery_host.py', 'Attachments.event', 'context', '_crossing_scope', 1):
        ('ordered in 4c1', 'N01-N05: detached preparation precedes the bound H-then-D entrance; current H exit remains authoritative.'),
    ('src/host_protection.py', 'HostProtection.__init__', 'lock', 'self.views.bridge.lock', 1):
        ('ordered in 4c1', 'Existing 4b H-before-D observation; preserve both locks and masking.'),
    ('src/host_protection.py', 'HostProtection.classified_rows', 'lock', 'self.views.bridge.lock', 1):
        ('ordered in 4c1', 'Existing 4b H-before-D observation; preserve both locks and masking.'),
    ('src/host_protection.py', 'HostProtection.point', 'lock', 'self.views.bridge.lock', 1):
        ('ordered in 4c1', 'Existing 4b H-before-D observation; preserve both locks and masking.'),
    ('src/peer_admin_host.py', 'open_waiting', 'context', '_crossing_scope', 1):
        ('ordered in 4d1', 'OP01: bound H-then-D spans the unchanged Click Open proof/launch/journal; product full-host routing remains 5a.'),
}

# Exact new phase keys; existing R10-R12 keep their 4c2 classification.
ORDERED_PHASES = {
    ('duplum/src/duplum/owner_api.py', '_automatic_retire', 'context', 'transaction', 1): 'ordered in 4d1',
    ('duplum/src/duplum/owner_api.py', 'dismiss_waiting', 'context', 'transaction', 1): 'ordered in 4d1',
    ('duplum/src/duplum/owner_api.py', 'held_state', 'lock', 'store.lock', 1): 'ordered in 4d1',
    ('duplum/src/duplum/owner_api.py', 'inspect', 'lock', 'store.lock', 1): 'ordered in 4d1',
    ('duplum/src/duplum/owner_api.py', 'record_opened', 'context', 'transaction', 1): 'ordered in 4d1',
    ('duplum/src/duplum/owner_api.py', 'release_due', 'context', 'transaction', 1): 'ordered in 4d1',
    ('duplum/src/duplum/owner_api.py', 'release_due', 'lock', 'store.lock', 1): 'ordered in 4d1',
    ('duplum/src/duplum/owner_api.py', 'retire', 'context', 'transaction', 1): 'ordered in 4d1',
    ('duplum/src/duplum/owner_api.py', 'waiting_items', 'lock', 'store.lock', 1): 'ordered in 4d1',
    ('duplum/src/duplum/owner_api.py', 'waiting_state', 'lock', 'store.lock', 1): 'ordered in 4d1',
    ('src/peer_admin_host.py', 'open_waiting', 'context', '_crossing_scope', 1): 'ordered in 4d1',
}
OP01_ENTRANCE = ('src/peer_admin_host.py', 'open_waiting', 'context', '_crossing_scope', 1)

# The writer owns the existing H writer, not an independent D lock. Only these
# four callers may supply its outer authority; construction remains exclusive.
AG_PATH = 'duplum/src/duplum/antigravity_delivery.py'
AG_WRITER = (AG_PATH, 'writer', 'context', 'writer', 1)
AG_WRITER_CALLERS = frozenset({
    (AG_PATH, 'Messages.__init__'),
    (AG_PATH, 'Messages.poll'),
    (AG_PATH, 'Messages.report'),
    ('duplum/src/duplum/owner_api.py', 'enable_antigravity'),
})
AG_REGIONS = (
    ('Messages.poll', 'lock', 'self.store.lock', 1),
    ('Messages.poll', 'context', 'writer', 1),
    ('Messages.report', 'context', 'writer', 1),
    ('Messages.capture', 'lock', 'self.store.lock', 1),
    ('Messages.tick', 'lock', 'self.store.lock', 1),
    ('Messages.tick', 'lock', 'self.store.lock', 2),
    ('Messages.tick', 'lock', 'self.store.lock', 3),
)
QUALIFIED_4D2_HOLDERS = frozenset(
    {(AG_PATH, *region) for region in AG_REGIONS}
    | {(AG_PATH, owner, 'context', '_delivery_scope', occurrence)
       for owner, occurrence in (('Messages.poll', 1), ('Messages.poll', 2),
                                 ('Messages.report', 1), ('Messages.capture', 1),
                                 ('Messages.tick', 1), ('Messages.tick', 2), ('Messages.tick', 3))}
    | {AG_WRITER,
       ('duplum/src/duplum/owner_api.py', 'enable_antigravity', 'context', 'writer', 1),
       ('duplum/src/duplum/owner_api.py', 'enable_antigravity', 'context', 'delivery_scope', 1),
       ('src/attachments_claude_service.py', 'ClaudeAttachmentService._current', 'context', '_crossing_scope', 1),
       ('src/attachments_claude_service.py', 'ClaudeAttachmentService._refuse_blocked_send', 'context', '_crossing_scope', 1)})
for _key in QUALIFIED_4D2_HOLDERS:
    HOLDERS[_key] = ('ordered in 4d2',
                     'Qualified H-then-D entrance or exact AG writer ancestry; shared statements and commits stay unchanged, final persistence remains 5b.')
    ORDERED_PHASES[_key] = 'ordered in 4d2'

WORKER_MAINTENANCE_CALLERS = frozenset({
    ('src/officer_messaging.py', 'MessagingStore.tick'),
    ('src/server.py', 'shared_directory_snapshot'),
})
WORKER_MAINTENANCE_KEYS = frozenset({
    ('src/officer_messaging.py', 'MessagingStore._worker_maintenance_scope', 'context', 'claude_connection_context', 1),
    ('src/officer_messaging.py', 'MessagingStore.tick', 'context', '_worker_maintenance_scope', 1),
    ('src/server.py', 'shared_directory_snapshot', 'context', '_worker_maintenance_scope', 1),
})
QUALIFIED_4D3_HOLDERS = frozenset(
    {('src/officer_messaging.py', owner, 'context', '_worker_delivery_scope', occurrence)
     for owner, occurrence in (('MessagingStore._worker_current', 1),
                               ('MessagingStore.tick', 1), ('MessagingStore.tick', 2), ('MessagingStore.tick', 3),
                               ('MessagingStore.tick', 4), ('MessagingStore.tick', 5), ('MessagingStore.tick', 6), ('MessagingStore.tick', 7),
                               ('MessagingStore.submit', 1), ('MessagingStore._unavailable_reason', 1),
                               ('MessagingStore._reconcile_fulfillments', 1), ('MessagingStore._reconcile_fulfillments', 2))}
    | {('src/officer_wake.py', 'tick', 'context', '_worker_delivery_scope', occurrence) for occurrence in (1, 2, 3)}
    | {('src/server.py', 'shared_directory_snapshot', 'context', '_worker_delivery_scope', 1)}
    | WORKER_MAINTENANCE_KEYS)
for _key in QUALIFIED_4D3_HOLDERS:
    HOLDERS[_key] = ('ordered in 4d3',
                     'Exact worker/wake observation or finite two-caller maintenance region; shared routing stays unchanged, owner routing remains 5a and physical persistence 5b.')
    ORDERED_PHASES[_key] = 'ordered in 4d3'

# New dormant entry only: detecting its H view must not change the original
# three HostProtection nested-D inventories or imply a general H-lock census.
SPLIT_REQUEST_PATH = 'duplum/src/duplum/split_requests.py'
SPLIT_REQUEST_PHASE = 'ordered: 5b1, dormant'
SPLIT_PUBLIC_OWNERS = frozenset({'SplitRequestStore.owner', 'SplitRequestStore.rows',
                               'SplitRequestStore.write_in', 'SplitRequestStore.save'})
SPLIT_REQUEST_HOLDERS = frozenset(
    {(SPLIT_REQUEST_PATH, owner, 'lock', expression, 1)
     for owner in SPLIT_PUBLIC_OWNERS
     for expression in ('self.views.host.lock', 'self.views.bridge.lock')}
    | {(SPLIT_REQUEST_PATH, 'SplitRequestStore._held', 'acquire', expression, 1)
       for expression in ('self.views.host.lock', 'self.views.bridge.lock')})
for _key in SPLIT_REQUEST_HOLDERS:
    HOLDERS[_key] = (SPLIT_REQUEST_PHASE,
        'Dormant explicit H-before-D entry, or its exact nonblocking H/D helper; no product importer or split activation.')

# 5b3 qualifies the new owned D retention and its existing H-first caller.
# The host cleanup owns only H SQL, after this parent captured every D fact.
RETENTION_PUBLIC_OWNERS = frozenset({'SplitRequestStore.prune_in', 'SplitRequestStore.prune'})
RETENTION_HOLDERS = {
    **{(SPLIT_REQUEST_PATH, owner, 'lock', expression, 1):
          ('ordered in 5b3', 'Exact H-before-D retention entrance; prune owns D while prune_in joins only an already-open D writer.')
       for owner in RETENTION_PUBLIC_OWNERS
       for expression in ('self.views.host.lock', 'self.views.bridge.lock')},
    ('src/officer_messaging.py', 'MessagingStore._prune_split', 'lock', 'self._storage_views.bridge.lock', 1):
        ('ordered in 5b3', 'Sole split prune parent takes H then D, captures D absence and namespace facts before H cleanup.'),
}
HOLDERS.update(RETENTION_HOLDERS)
for _key, (_status, _) in RETENTION_HOLDERS.items():
    ORDERED_PHASES[_key] = _status

# One preparing writer's D entrance is nested after its exact H-only guard
# checks. This is a single named shape, not a general ancestor-lock exception.
PREPARING_REQUEST_WRITER = ('src/officer_messaging.py', '_Requests.writer', 'lock', 'self.__store._storage_views.bridge.lock', 1)
HOLDERS[PREPARING_REQUEST_WRITER] = ('ordered in 5b4',
    'Preparing writer only: exact H outer lock, read-only guard, then D; AG claim/report and U5 activation are qualified separately; full family closure awaits their proofs.')
ORDERED_PHASES[PREPARING_REQUEST_WRITER] = 'ordered in 5b4'

C2_HOST_HOLDERS = {
    ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.__init__', 'implicit-request-read', 'self.rows', 1):
        ('ordered in 5b2', 'Only the routed request snapshot takes H then D transitively; constructor startup writes and progress stay open for build 8, whose split start must enter with both locks free.'),
    ('src/officer_messaging.py', 'MessagingStore._split_requests', 'lock', 'self._storage_views.bridge.lock', 1):
        ('ordered in 5b2', 'Explicit split lazy factory takes H then D before binding the lifetime unit.'),
    ('src/officer_messaging.py', 'MessagingStore.delivery_record', 'acquire', 'self._storage_views.bridge.lock', 1):
        ('ordered in 5b2', 'Exact nonblocking H-then-D acquisition precedes even the cold split factory.'),
}
HOLDERS.update(C2_HOST_HOLDERS)
for _key, (_status, _) in C2_HOST_HOLDERS.items():
    if _status.startswith('ordered'):
        ORDERED_PHASES[_key] = _status

C2_CALLER_SHAPES = {
    '_Requests.write_in': '''def write_in(self, row, *, observations=(), hold_observed=False):
        try:
            views = self.__store._storage_views
            if not views.host.lock._is_owned() or not views.bridge.lock._is_owned():
                raise SplitNotReady()
            result = self.__store._split_requests.write_in(row, observations=observations,
                                                          hold_observed=hold_observed)
            return self.__store._count_split_result(result)
        except SplitNotReady:
            raise self.__store._split_unavailable() from None
        except OwnerGuardError as error:
            raise RequestStorageError(str(error)) from None''',
    'MessagingStore.delivery_record': '''def delivery_record(self, request_id):
        """Read-only: Motet's own record of a request a delivered envelope names, for labelling only.

        Returns origin ('owner' route or 'peer'), author ('owner', 'motet' or 'unknown'), agent, name, the time
        Motet recorded the request (created) and the SHA-256 of the exact envelope Motet sent, so a caller can confirm the words match; None when Motet holds no
        such request; False when the ledger was busy (it never waits behind delivery work). It never grants
        anything; an unknown author is never the owner."""
        if not valid_uuid(request_id):
            return None
        views = self._storage_views
        if views.mode == 'split':
            if not views.host.lock.acquire(blocking=False):
                return False
            try:
                if not views.bridge.lock.acquire(blocking=False):
                    return False
                try:
                    # Acquire both before the cold factory: its binding checks
                    # may re-enter them but must never wait behind D's owner.
                    rows = self._split_requests.rows(nonblocking=True)
                    if rows is False:
                        return False
                    row = next((r for r in rows if r.get('request_id') == request_id), None)
                except SplitNotReady:
                    raise self._split_unavailable() from None
                finally:
                    views.bridge.lock.release()
            finally:
                views.host.lock.release()
        else:
            if not self.lock.acquire(blocking=False):
                return False
            try:
                row = next((r for r in self._rows() if r.get('request_id') == request_id), None)
            finally:
                self.lock.release()
        if row is None:
            return None
        origin = 'peer' if row.get('origin') == 'peer' else 'owner'
        sent = outgoing_message(row)
        return {'origin': origin, 'author': 'unknown' if origin == 'peer' else message_author(row),
                'agent': str(row.get('agent') or ''), 'name': str(row.get('name') or '')[:120],
                'created': row['created'] if self._timestamp(row.get('created')) else None,
                'envelope_sha256': hashlib.sha256(sent.encode('utf-8', 'surrogatepass')).hexdigest() if isinstance(sent, str) else ''}''',
    '_Requests.writer': "@contextmanager\ndef writer(self):\n    store = self.__store\n    try:\n        views = store._storage_views\n        if views.mode == 'split':\n            if views.bridge.lock._is_owned() and (not views.host.lock._is_owned()):\n                raise RequestStorageError(REQUEST_LAYOUT_UNAVAILABLE)\n            with views.host.lock:\n                if views.host.db.in_transaction:\n                    raise RequestStorageError(REQUEST_LAYOUT_UNAVAILABLE)\n                guard = store._attachment_guard\n                if guard is not None:\n                    guard.require_unshadowed()\n                    guard.require_schema()\n                    guard.require_neutral()\n                with views.bridge.lock:\n                    if views.host.db.in_transaction or views.bridge.db.in_transaction:\n                        raise RequestStorageError(REQUEST_LAYOUT_UNAVAILABLE)\n                    active = store._split_request_writer\n                    if active is None:\n                        active = store._split_request_writer = threading.local()\n                    operations = OwnerOperations(views.bridge.db)\n                    try:\n                        operations.begin_transaction(True)\n                        active.active = True\n                        yield None\n                        operations.commit_transaction()\n                    except BaseException:\n                        operations.rollback_transaction()\n                        raise\n                    finally:\n                        active.active = False\n            return\n        with store.lock:\n            runtime = store._native_owner_runtime\n            if runtime is not None:\n                with runtime.ledger.ordinary_writer() as proof:\n                    yield proof\n            else:\n                with peer_bridge.transaction(store.db):\n                    guard = store._attachment_guard\n                    if guard is not None:\n                        guard.require_schema()\n                        guard.require_neutral()\n                    yield None\n    except OwnerGuardError as error:\n        raise RequestStorageError(str(error)) from None",
    'MessagingStore._save': "def _save(self, row, *, commit=True, ordinary_proof=None, observations=(), hold_observed=False, admission=None):\n    if not commit and self._storage_views.mode == 'split':\n        if not getattr(self._split_request_writer, 'active', False) or admission is not None:\n            raise SplitNotReady()\n        try:\n            result = self._split_requests.write_in(row, observations=observations, hold_observed=hold_observed)\n        except SplitNotReady:\n            raise RequestStorageError(REQUEST_LAYOUT_UNAVAILABLE) from None\n        if result != 'saved':\n            raise RequestStorageError(REQUEST_LAYOUT_UNAVAILABLE)\n        self._count_split_result(result)\n        return result\n    if self._storage_views.mode == 'split':\n        try:\n            if admission is not None:\n                raise SplitNotReady()\n            result = self._split_requests.save(row, observations=observations, hold_observed=hold_observed)\n            self._count_split_result(result)\n            if result == 'saved':\n                self._history_outcome(row)\n            return result\n        except SplitNotReady:\n            raise self._split_unavailable() from None\n    runtime = self._native_owner_runtime\n    progress = {'observations': observations} if observations else {}\n    if hold_observed:\n        progress['hold_observed'] = True\n    if commit and runtime is not None and (not self.db.in_transaction):\n        with ExitStack() as held:\n            with runtime.ledger.ordinary_writer() as proof:\n                if admission is not None:\n                    held.enter_context(admission())\n                self._write_request(row, proof, **progress)\n        self._history_outcome(row)\n        return\n    try:\n        with ExitStack() as held:\n            if admission is not None:\n                held.enter_context(admission())\n            self._write_request(row, ordinary_proof, **progress)\n            if commit:\n                self.db.commit()\n        if commit:\n            self._history_outcome(row)\n    except BaseException:\n        self.db.rollback()\n        raise",
}

SPLIT_WRITE_CALLERS = {
    ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.put', 'self.store.requests.write_in'): 1,
    ('src/officer_messaging.py', '_Requests.write_in', 'self.__store._split_requests.write_in'): 1,
    ('src/officer_messaging.py', '_Requests.put', 'self.write_in'): 1,
    (SPLIT_REQUEST_PATH, 'SplitRequestStore.save', 'self.write_in'): 1,
    ('src/officer_messaging.py', 'MessagingStore._save', 'self._split_requests.write_in'): 1,
}
# Ownership checks show both locks are held; they do not prove acquisition
# order. Each real caller establishes H before D at the named outer entrance.
SPLIT_WRITE_CALLER_ORDER = {
    ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.put', 'self.store.requests.write_in'):
        'Claim, receipt and maintenance callers enter their listed H-before-D region before the D connection context. Constructor normalization remains open for build 8; split startup is not qualified here.',
    ('src/officer_messaging.py', '_Requests.write_in', 'self.__store._split_requests.write_in'):
        'The exact Claude put parent already carries the listed H-before-D entrance; this wrapper only verifies ownership and joins D without another first lock acquisition.',
    ('src/officer_messaging.py', '_Requests.put', 'self.write_in'):
        'The listed put producers enter H-before-D before invoking this compatibility forwarding path; the wrapper never supplies missing order after entry.',
    (SPLIT_REQUEST_PATH, 'SplitRequestStore.save', 'self.write_in'):
        'The same save statement takes self.views.host.lock then self.views.bridge.lock before starting its owned D writer.',
    ('src/officer_messaging.py', 'MessagingStore._save', 'self._split_requests.write_in'): 'Only the current store/thread active writer permits this participant branch; exact writer scope takes H then D before BEGIN, exact save scope requires saved and no admission. AG paths remain guarded until activation.',
}

CLAUDE_PUT_PARENTS = {'ClaudeMod.__init__': ('open: 8', 1),
    'ClaudeMod.maintain': ('ordered in 5b2', 2),
    'ClaudeMod.uncertain': ('ordered in 5b2', 1),
    'ClaudeMod._fail_unclaimed': ('ordered in 5b2', 1),
    'ClaudeMod.poll': ('ordered in 5b2', 4),
    'ClaudeMod.event': ('ordered in 5b2', 1)}


def preparing_request_writer_failures(trees):
    path = 'src/officer_messaging.py'
    tree = trees.get(path)
    if tree is None: return []
    scopes = {}
    begin = []
    def visit(node, owner=''):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            owner = (owner + '.' if owner else '') + node.name
            scopes[owner] = node
        if isinstance(node, ast.Call) and name(node.func).rsplit('.', 1)[-1] == 'begin_transaction':
            begin.append((owner, node))
        for child in ast.iter_child_nodes(node): visit(child, owner)
    visit(tree)
    failures = []
    for owner in ('_Requests.writer', 'MessagingStore._save'):
        node = scopes.get(owner)
        expected = ast.parse(C2_CALLER_SHAPES[owner]).body[0]
        if node is None or ast.dump(node) != ast.dump(expected):
            failures.append((owner, 'exact preparing writer/participant shape changed'))
    expected = ast.parse('operations.begin_transaction(True)').body[0].value
    if len(begin) != 1 or begin[0][0] != '_Requests.writer' or ast.dump(begin[0][1]) != ast.dump(expected):
        failures.append(('_Requests.writer', 'named host-side D BEGIN authority changed'))
    constructor = scopes.get('MessagingStore.__init__')
    initial = [node for node in ast.walk(constructor) if isinstance(node, ast.Assign)
               and any(name(target) == 'self._split_request_writer' for target in node.targets)] if constructor else []
    if len(initial) != 1 or not isinstance(initial[0].value, ast.Constant) or initial[0].value.value is not None:
        failures.append(('_split_request_writer', 'private writer marker no longer starts absent'))
    return failures


def split_write_caller_failures(trees):
    found = Counter(); failures = []; put = Counter()
    for path, tree in trees.items():
        parents = {id(child): node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
        def walk(node, owner=''):
            if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                owner = owner + '.' + node.name if owner else node.name
                if path == 'src/officer_messaging.py' and owner in C2_CALLER_SHAPES:
                    expected = ast.parse(C2_CALLER_SHAPES[owner]).body[0]
                    if ast.dump(node, include_attributes=False) != ast.dump(expected, include_attributes=False):
                        failures.append((owner, 'split caller ownership/nonblocking shape changed'))
            if isinstance(node, ast.Attribute) and node.attr == 'write_in':
                found[path, owner, name(node)] += 1
                parent = parents.get(id(node))
                if not isinstance(parent, ast.Call) or parent.func is not node:
                    failures.append((owner, 'participant reference escaped its direct call'))
            if (isinstance(node, ast.Call) and name(node.func) == 'getattr' and len(node.args) >= 2
                    and isinstance(node.args[1], ast.Constant) and node.args[1].value == 'write_in'):
                failures.append((owner, 'participant obtained through getattr'))
            if (path == 'duplum/src/duplum/claude_delivery.py' and isinstance(node, ast.Call)
                    and name(node.func) == 'self.put'):
                put[owner] += 1
            for child in ast.iter_child_nodes(node): walk(child, owner)
        walk(tree)
    expected = {key: count for key, count in SPLIT_WRITE_CALLERS.items()
                if key[0] in trees}
    if found != expected:
        failures.append(('write_in', 'participant caller set or reference form changed'))
    if 'duplum/src/duplum/claude_delivery.py' in trees and put != {
            owner: count for owner, (_, count) in CLAUDE_PUT_PARENTS.items()}:
        failures.append(('ClaudeMod.put', 'producer parent set changed'))
    return failures


# Only constructor request snapshots are qualified above. Startup schema,
# normalization writes, put and progress still belong to the build-8 exclusion.
CONSTRUCTION_EXEMPTIONS = {
    ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.__init__'):
        ('open: 8', 'Build 8 binds construction/startup request put and progress after builds 6/7; no live split writer is qualified here.'),
}


# Deferred classifications are independent of the editable holder reasons.
DEFERRED_HOLDER_BUILDS = {
    ('duplum/src/duplum/antigravity_delivery.py', 'Messages.__init__', 'context', 'writer', 1): 'open: 8',
    ('duplum/src/duplum/cli/watch_peer.py', 'enroll_launch', 'context', 'transaction', 1): 'open: 8',
    ('duplum/src/duplum/cli/watch_peer.py', 'main', 'context', 'transaction', 1): 'open: 8',
    ('duplum/src/duplum/cli/watch_peer.py', 'main', 'context', 'transaction', 2): 'open: 8',
    ('duplum/src/duplum/cli/watch_peer.py', 'main', 'context', 'transaction', 3): 'open: 8',
    ('duplum/src/duplum/cli/watch_peer.py', 'main', 'context', 'transaction', 4): 'open: 8',
    ('duplum/src/duplum/namespace.py', 'Namespace.backfill', 'lock', 'self.lock', 1): 'open: 6',
    ('duplum/src/duplum/namespace.py', 'Namespace.lookup', 'lock', 'self.lock', 1): 'open: 8',
    ('duplum/src/duplum/namespace.py', 'Namespace.reserve', 'lock', 'self.lock', 1): 'open: 8',
    ('duplum/src/duplum/peer_bridge.py', '_with_schema', 'context', 'transaction', 1): 'open: 8',
    ('duplum/src/duplum/peer_bridge.py', 'enroll', 'context', 'transaction', 1): 'open: 8',
    ('duplum/src/duplum/peer_bridge.py', 'initialize_service', 'context', 'transaction', 1): 'open: 8',
    ('duplum/src/duplum/peer_bridge.py', 'update_endpoint', 'context', 'transaction', 1): 'open: 8',
    ('duplum/src/duplum/peer_bridge.py', 'update_service_policy', 'context', 'transaction', 1): 'open: 8',
}


def deferred_holder_failures(expected, required=None):
    required = DEFERRED_HOLDER_BUILDS if required is None else required
    failures = [(key, 'deferred build changed') for key, status in required.items()
                if expected.get(key, (None,))[0] != status]
    failures.extend((key, 'deferred build unassigned') for key, (status, _) in expected.items()
                    if status.startswith('open:') and key not in required)
    return failures


HOST_ID_ENDPOINT_HOLDER = ('src/officer_messaging.py', 'BridgeHost._host_id_scope', 'lock', 'self.__store._storage_views.bridge.lock', 1)
HOLDERS[HOST_ID_ENDPOINT_HOLDER] = ('ordered in 5c1', 'Owner-client ID operation holds H then D before namespace authority; 5c1 host writers call it before any H transaction.')
ORDERED_PHASES[HOST_ID_ENDPOINT_HOLDER] = 'ordered in 5c1'


def expected_holders(host_source_present):
    # Two export modes only: never trim the census to the files found, because
    # deleting a product file must leave its expected holders missing.
    if host_source_present:
        return HOLDERS
    return {key: value for key, value in HOLDERS.items() if key[0].startswith('duplum/src/')}


def census_failures(trees, expected=HOLDERS):
    actual = set()
    for path, tree in trees.items():
        counts = Counter()
        for owner, kind, expression, line in holder_sites(tree, path):
            prefix = (path, owner, kind, expression)
            counts[prefix] += 1
            actual.add(prefix + (counts[prefix],))
    return ([(key, 'unlisted') for key in sorted(actual - expected.keys())]
            + [(key, 'missing') for key in sorted(expected.keys() - actual)])


# These named SQL boundaries are not additional lock holders. Three have a
# census-listed caller; the other three explicitly remain offline/dormant.
BEGIN_SITES = {
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords._claude_split_context'):
        ('one-side, needs no H', 'Explicit split-only D boundary reached through the exact mode-selected Claude contexts.'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.peer_begin'):
        ('one-side, needs no H', 'Called by the listed transaction context; its caller owns exclusion.'),
    ('duplum/src/duplum/namespace_records.py', 'NamespaceOperations.begin_reservation'):
        ('one-side, needs no H', 'Called inside the listed namespace reservation lock.'),
    ('duplum/src/duplum/owner_records.py', 'OwnerOperations.begin_transaction'):
        ('one-side, needs no H', 'Called inside the listed BridgeAdmissions._transaction lock or the exact dormant split-save authority below.'),
    ('duplum/src/duplum/owner_records.py', 'OwnerOperations.begin_initialization'):
        ('open: 6', 'Build 6 supplies production initialization; this existing fixture initializer stays dormant and is not a live split writer.'),
    ('duplum/src/duplum/offline_records.py', 'OfflineOperations.begin_apply'):
        ('open: 6', 'Build 6 integrates offline recovery under lifetime exclusion before migration; build 7 qualifies inverse recovery, without live enrollment authority.'),
    ('duplum/src/duplum/move_records.py', 'MoveInspectionOperations.begin_snapshot'):
        ('open: 6', 'Build 6 consumes the dormant store-issued quiet snapshot for offline migration; no daily caller or activation is added.'),
    ('duplum/src/duplum/move_storage.py', 'MoveOperations.begin_move'):
        ('open: 6', 'Only the dormant checked recovery and attached writer under the move lifetime locks.'),
}
UNHELD_BEGIN_CALLERS = {
    ('duplum/src/duplum/owner_protocol.py', 'initialize', 'begin_initialization'),
    ('duplum/src/duplum/peer_recovery.py', 'recover', 'begin_apply'),
    ('duplum/src/duplum/move_preflight.py', 'quiet_check', 'begin_snapshot'),
}
# These existing 4b statements use a separate immediately enclosing H statement.
# The same-statement scan reports exactly these three, and a separate structural
# test pins their immediate parent rather than inferring a distant ancestor.
EXISTING_NESTED_HOST = frozenset({
    ('src/host_protection.py', 'HostProtection.__init__', 'lock', 'self.views.bridge.lock', 1),
    ('src/host_protection.py', 'HostProtection.classified_rows', 'lock', 'self.views.bridge.lock', 1),
    ('src/host_protection.py', 'HostProtection.point', 'lock', 'self.views.bridge.lock', 1),
})


def raw_begin_sites(trees):
    sites = []
    def visit(node, path, owner=''):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            owner = owner + '.' + node.name if owner else node.name
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr == 'execute' and node.args
                and any(isinstance(value, ast.Constant) and isinstance(value.value, str)
                        and value.value.lstrip().upper().startswith('BEGIN')
                        for value in ast.walk(node.args[0]))):
            sites.append((path, owner))
        for child in ast.iter_child_nodes(node):
            visit(child, path, owner)
    for path, tree in trees.items():
        if path.startswith('duplum/src/'):
            visit(tree, path)
    return sorted(sites)


def antigravity_writer_failures(trees):
    """Prove the finite inherited-writer case, not an arbitrary parent lock."""
    failures, found = [], set()
    helper = None
    for path in (AG_PATH, 'duplum/src/duplum/owner_api.py'):
        tree = trees.get(path)
        if tree is None:
            failures.append((path, 'writer source missing'))
            continue
        _, parents, _ = tree_index(tree)
        def visit(node, owner=''):
            nonlocal helper
            if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                owner = owner + '.' + node.name if owner else node.name
            if path == AG_PATH and owner == 'writer' and isinstance(node, ast.FunctionDef):
                helper = node
            if isinstance(node, ast.Call) and name(node.func) == 'writer':
                found.add((path, owner))
                parent = parents.get(id(node))
                statement = parents.get(id(parent)) if isinstance(parent, ast.withitem) else None
                items = (tuple(ast.unparse(item.context_expr) for item in statement.items)
                         if isinstance(statement, ast.With) else ())
                wanted = (('writer(store)',) if owner == 'Messages.__init__' else
                          ('self._delivery_scope()', 'writer(self.store)') if path == AG_PATH else
                          ('delivery_scope()', 'writer(store)'))
                if (path, owner) not in AG_WRITER_CALLERS or items != wanted:
                    failures.append(((path, owner), 'writer lacks its exact caller entrance'))
            for child in ast.iter_child_nodes(node):
                visit(child, owner)
        visit(tree)
    if found != AG_WRITER_CALLERS:
        failures.append((AG_WRITER, 'writer caller set changed'))
    original = ast.parse('def writer(store):\n    with store.requests.writer() as proof:\n'
                         '        schema(store)\n        yield proof\n').body[0]
    if helper is None or [ast.dump(node) for node in helper.body] != [ast.dump(node) for node in original.body]:
        failures.append((AG_WRITER, 'existing writer body or order changed'))
    return failures


@lru_cache(maxsize=512)
def maintenance_reference_index(tree):
    """Immutable AST index only; every supplied product tree is still checked."""
    scopes, references = {}, []
    children = _syntax_children(tree)
    def visit(node, owner=''):
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            owner = owner + '.' + node.name if owner else node.name
            if not isinstance(node, ast.ClassDef): scopes[owner] = node
        direct = isinstance(node, ast.Attribute) and node.attr == '_worker_maintenance_scope'
        literal_getter = (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == 'getattr'
                          and len(node.args) >= 2 and isinstance(node.args[1], ast.Constant)
                          and node.args[1].value == '_worker_maintenance_scope')
        if direct or literal_getter:
            references.append((owner, node))
        for child in children[node]: visit(child, owner)
    visit(tree)
    return scopes, tuple(references)


def worker_maintenance_failures(trees):
    """Pin exact attributes and literal getattr in every supplied product tree.

    The sole inherited D context has two exact, already-ordered callers.
    Runtime-built names and reflection remain outside this bounded check.
    """
    found, failures, scopes = set(), [], {}
    for path in ('src/officer_messaging.py', 'src/server.py'):
        if path not in trees:
            failures.append((path, 'maintenance source missing'))
    for path, tree in trees.items():
        functions, references = maintenance_reference_index(tree)
        scopes.update(((path, owner), node) for owner, node in functions.items())
        if not references:
            continue
        _, parents, _ = tree_index(tree)
        for owner, node in references:
            found.add((path, owner))
            call = parents.get(id(node)); item = parents.get(id(call))
            statement = parents.get(id(item)) if isinstance(item, ast.withitem) else None
            prefix = 'self' if path.endswith('officer_messaging.py') else 'store'
            if (not isinstance(statement, ast.With)
                    or tuple(ast.unparse(value.context_expr) for value in statement.items) != (prefix + '._worker_maintenance_scope()',)
                    or [ast.unparse(value) for value in statement.body] != (
                        [prefix + '.mods.maintain()', 'views = self._storage_views',
                         "peer_inbox.cleanup(views.bridge.db if views.mode == 'split' else self.db)"]
                        if path.endswith('officer_messaging.py') else [prefix + '.mods.maintain()'])):
                failures.append(((path, owner), 'maintenance callback or context changed'))
            elif path.endswith('officer_messaging.py'):
                connection = parents.get(id(statement)); attempt = parents.get(id(connection))
                outer = parents.get(id(attempt))
                if (not isinstance(connection, ast.With)
                        or tuple(ast.unparse(value.context_expr) for value in connection.items) != ('self.db',)
                        or not isinstance(attempt, ast.Try) or not isinstance(outer, ast.With)
                        or tuple(ast.unparse(value.context_expr) for value in outer.items) != ('self._worker_delivery_scope()', 'self.lock')
                        or connection not in attempt.body or statement not in connection.body):
                    failures.append(((path, owner), 'maintenance lost its exact worker H parent'))
            else:
                outer = parents.get(id(statement))
                if (not isinstance(outer, ast.With)
                        or tuple(ast.unparse(value.context_expr) for value in outer.items) != ('store._worker_delivery_scope()', 'store.lock', 'store.db')):
                    failures.append(((path, owner), 'maintenance lost its exact readiness H parent'))
    if found != WORKER_MAINTENANCE_CALLERS:
        failures.append((WORKER_MAINTENANCE_KEYS, 'maintenance caller set changed'))
    source = 'src/officer_messaging.py'
    helper = scopes.get((source, 'MessagingStore._worker_maintenance_scope'))
    original = ast.parse("def helper(self):\n    views = self._storage_views\n    if views.mode == 'shared':\n        yield\n    else:\n        try:\n            with DeliveryRecords._borrowed(views.bridge.db).claude_connection_context('split'):\n                yield\n        except SplitNotReady:\n            raise self._split_unavailable() from None\n").body[0]
    body = helper.body[1:] if helper and isinstance(helper.body[0], ast.Expr) and isinstance(helper.body[0].value, ast.Constant) and isinstance(helper.body[0].value.value, str) else helper.body if helper else []
    if [ast.dump(node) for node in body] != [ast.dump(node) for node in original.body]:
        failures.append((source, 'shared-inert/split-D maintenance body changed'))
    factory = scopes.get((source, 'MessagingStore._worker_delivery_scope'))
    if factory is None or [ast.unparse(node) for node in factory.body] != ['return _crossing_scope(self._storage_views)']:
        failures.append((source, 'worker factory is not its live bound crossing'))
    return failures


def ordered_entrance_failures(trees, expected=HOLDERS, *, nested_host=True):
    """Check each ordered statement, not merely the owner's list membership.

    The nested check covers only the three pre-existing 4b forms;
    it is not a general licence to infer an H lock anywhere in an ancestor.
    """
    failures = []
    maintenance = None
    for path, tree in trees.items():
        _, parents, statements = tree_index(tree)
        counts = Counter()
        for owner, kind, expression, line in holder_sites(tree, path):
            prefix = (path, owner, kind, expression)
            counts[prefix] += 1
            key = prefix + (counts[prefix],)
            status = expected.get(key, ('', ''))[0]
            statement = statements.get(line)
            if statement is None:
                continue
            items = [name(item.context_expr) for item in statement.items]
            entrance = None
            # These scopes themselves carry the entrance, including native H+D.
            for index, item in enumerate(items):
                if item.endswith(('.reservation.host_scope()', '._delivery_scope()', '._worker_delivery_scope()')) or item == '_crossing_scope()':
                    entrance = index
                    break
            index = next((index for index, item in enumerate(statement.items)
                          if any(getattr(node, 'lineno', None) == line and
                                 (name(node) == expression or
                                  isinstance(node, ast.Call) and name(node.func).rsplit('.', 1)[-1] == expression)
                                 for node in ast.walk(item.context_expr))), len(items))
            ordered = entrance is not None and entrance <= index
            if key in {
                    ('duplum/src/duplum/owner_api.py', 'enable_antigravity', 'context', 'writer', 1),
                    ('duplum/src/duplum/owner_api.py', 'enable_antigravity', 'context', 'delivery_scope', 1)}:
                ordered = tuple(ast.unparse(item.context_expr) for item in statement.items) == (
                    'delivery_scope()', 'writer(store)')
            if key == PREPARING_REQUEST_WRITER:
                ordered = (items == ['views.bridge.lock'] and not preparing_request_writer_failures(trees))
            if key == AG_WRITER:
                ordered = not antigravity_writer_failures(trees)
            if key in WORKER_MAINTENANCE_KEYS:
                if maintenance is None: maintenance = not worker_maintenance_failures(trees)
                ordered = maintenance
            if key == OP01_ENTRANCE:
                ordered = tuple(ast.unparse(item.context_expr) for item in statement.items) == (
                    '_crossing_scope(store._storage_views)', 'store.lock')
            if (path, owner) in {('src/officer_messaging.py', 'MessagingStore._split_requests'),
                                 ('src/officer_messaging.py', 'MessagingStore._prune_split'),
                                 ('src/officer_messaging.py', 'BridgeHost._host_id_scope')}:
                ordered = items == ['views.host.lock', 'views.bridge.lock']
            if path == SPLIT_REQUEST_PATH and owner in SPLIT_PUBLIC_OWNERS | RETENTION_PUBLIC_OWNERS:
                ordered = items == ['self.views.host.lock', 'self.views.bridge.lock']
            if path == 'duplum/src/duplum/storage_views.py':
                if owner == '_host_scope':
                    ordered = items == ['views.host.lock']
                elif owner == '_crossing_scope':
                    ordered = items == ['views.host.lock', 'views.bridge.lock']
            if (nested_host and path == 'src/host_protection.py' and owner in
                    ('HostProtection.__init__', 'HostProtection.classified_rows', 'HostProtection.point')):
                outer = parents.get(id(statement))
                ordered = (items == ['self.views.bridge.lock'] and isinstance(outer, ast.With)
                           and outer.body == [statement]
                           and [name(item.context_expr) for item in outer.items] == ['self.views.host.lock'])
            if status.startswith('ordered'):
                wanted = (SPLIT_REQUEST_PHASE if key in SPLIT_REQUEST_HOLDERS else
                          ORDERED_PHASES.get(key, 'ordered in 4c2' if path.endswith(('/peer_bridge.py', '/owner_api.py', '/peer_progress.py')) else 'ordered in 4c1'))
                if not ordered or status != wanted:
                    failures.append((key, 'ordered entrance missing or misclassified'))
            elif ordered:
                failures.append((key, 'ordered entrance labelled unordered'))
    if SPLIT_REQUEST_PATH in trees:
        failures.extend(split_request_order_failures(trees))
    failures.extend(constructor_request_read_failures(trees))
    return failures



def constructor_request_read_failures(trees):
    path = 'duplum/src/duplum/claude_delivery.py'
    tree = trees.get(path)
    if tree is None:
        return []
    failures = []
    adapter = next((node for node in tree.body if isinstance(node, ast.ClassDef)
                    and node.name == 'ClaudeMod'), None)
    methods = {node.name: node for node in adapter.body if isinstance(node, ast.FunctionDef)} if adapter else {}
    constructor = methods.get('__init__'); reader = methods.get('rows')
    calls = [node for node in ast.walk(constructor) if isinstance(node, ast.Call)
             and name(node.func) == 'self.rows'] if constructor else []
    if (len(calls) != 1 or calls[0].args or calls[0].keywords
            or not any(isinstance(node, ast.For) and node.iter is calls[0]
                       for node in constructor.body)):
        failures.append(('ClaudeMod.__init__', 'constructor snapshot call moved or changed'))
    if (reader is None or len(reader.body) != 1 or not isinstance(reader.body[0], ast.Return)
            or not isinstance(reader.body[0].value, ast.ListComp)
            or len(reader.body[0].value.generators) != 1):
        failures.append(('ClaudeMod.rows', 'request snapshot projection changed'))
    else:
        iterator = reader.body[0].value.generators[0].iter
        if (not isinstance(iterator, ast.Call) or name(iterator.func) != 'self.store.requests.rows'
                or iterator.args or iterator.keywords):
            failures.append(('ClaudeMod.rows', 'constructor snapshot no longer delegates to requests.rows'))
    host = trees.get('src/officer_messaging.py')
    if host is not None:
        owner = next((node for node in host.body if isinstance(node, ast.ClassDef) and node.name == '_Requests'), None)
        forwarding = next((node for node in owner.body if isinstance(node, ast.FunctionDef) and node.name == 'rows'), None) if owner else None
        expected = ast.parse("""def rows(self):
    try:
        return self.__store._rows()
    except OwnerGuardError as error:
        raise RequestStorageError(str(error)) from None
""").body[0]
        if forwarding is None or [ast.dump(node) for node in forwarding.body] != [ast.dump(node) for node in expected.body]:
            failures.append(('_Requests.rows', 'constructor snapshot forwarding changed'))
        store = next((node for node in host.body if isinstance(node, ast.ClassDef) and node.name == 'MessagingStore'), None)
        routed = next((node for node in store.body if isinstance(node, ast.FunctionDef) and node.name == '_rows'), None) if store else None
        expected = ast.parse("""if self._storage_views.mode == 'split':
    try:
        return self._split_requests.rows()
    except SplitNotReady:
        raise self._split_unavailable() from None
""").body[0]
        if routed is None or not routed.body or ast.dump(routed.body[0]) != ast.dump(expected):
            failures.append(('MessagingStore._rows', 'constructor snapshot split route changed'))
    return failures


def split_request_order_failures(trees):
    """Exact dormant public entrances and one finite acquire/release helper."""
    tree = trees.get(SPLIT_REQUEST_PATH)
    if tree is None:
        return [(SPLIT_REQUEST_PATH, 'dormant split entry source missing')]
    functions = {}
    def visit(node, owner=''):
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            owner = owner + '.' + node.name if owner else node.name
            functions[owner] = node
        for child in ast.iter_child_nodes(node):
            visit(child, owner)
    visit(tree)
    failures = []
    for owner in SPLIT_PUBLIC_OWNERS | RETENTION_PUBLIC_OWNERS:
        function = functions.get(owner)
        held = [node for node in ast.walk(function) if isinstance(node, ast.With)
                and tuple(name(item.context_expr) for item in node.items) ==
                    ('self.views.host.lock', 'self.views.bridge.lock')] if function else []
        if len(held) != 1 or held[0] not in function.body:
            failures.append((owner, 'dormant public H-before-D entrance changed'))
    original = ast.parse("""@contextmanager
 def _held(self, nonblocking=False):
    h, d = self.views.host.lock, self.views.bridge.lock
    first = h.acquire(blocking=not nonblocking)
    if not first:
        yield False
        return
    try:
        second = d.acquire(blocking=not nonblocking)
        if not second:
            yield False
            return
        try:
            yield True
        finally:
            d.release()
    finally:
        h.release()
""".replace('\n def _held', '\ndef _held')).body[0]
    helper = functions.get('SplitRequestStore._held')
    if helper is None or ast.dump(helper, include_attributes=False) != ast.dump(original, include_attributes=False):
        failures.append(('SplitRequestStore._held', 'nonblocking H-first/D-second/reverse-release body changed'))
    # A reference, alias or another owner may not borrow this helper. Its sole
    # original with statement owns the acquired flag and the false return.
    _, parents, _ = tree_index(tree)
    references = []
    for owner, function in functions.items():
        if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for node in ast.walk(function):
            if isinstance(node, ast.Attribute) and node.attr == '_held':
                references.append((owner, node))
    expected_with = ast.parse('with self._held(True) as acquired:\n    return self._read_rows() if acquired else False\n').body[0]
    if len(references) != 1 or references[0][0] != 'SplitRequestStore.rows':
        failures.append(('SplitRequestStore._held', 'nonblocking helper caller set changed'))
    else:
        node = references[0][1]; call = parents.get(id(node)); item = parents.get(id(call))
        statement = parents.get(id(item)) if isinstance(item, ast.withitem) else None
        if (not isinstance(statement, ast.With)
                or ast.dump(statement, include_attributes=False) != ast.dump(expected_with, include_attributes=False)):
            failures.append(('SplitRequestStore.rows', 'nonblocking flag/false-return statement changed'))
    return failures


# Physical BEGIN remains the already listed OwnerOperations operation. This
# is one named caller authority, never a new raw SQL BEGIN or a host writer.
NAMED_BEGIN_AUTHORITIES = {
    (SPLIT_REQUEST_PATH, 'SplitRequestStore.save', 'OwnerOperations.begin_transaction'):
        (SPLIT_REQUEST_PHASE, 'D BEGIN IMMEDIATE under the exact dormant H-then-D entrance; physical SQL stays in owner_records.py.'),
    (SPLIT_REQUEST_PATH, 'SplitRequestStore.prune', 'OwnerOperations.begin_transaction'):
        ('ordered in 5b3', 'Owned retention D BEGIN IMMEDIATE after both connections are idle under H then D; physical SQL stays in owner_records.py.'),
    ('src/officer_messaging.py', '_Requests.writer', 'OwnerOperations.begin_transaction'): ('ordered in 5b4', 'Preparing split-only D writer: exact H guard then nested D, both idle before BEGIN try; shared suffix is unchanged.'),
}


def split_request_begin_failures(trees):
    tree = trees.get(SPLIT_REQUEST_PATH)
    if tree is None:
        return [(SPLIT_REQUEST_PATH, 'split entry source missing')]
    scopes = {}
    sites = []
    def visit(node, owner=''):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            owner = owner + '.' + node.name if owner else node.name
            scopes[owner] = node
        if isinstance(node, ast.Call) and name(node.func).rsplit('.', 1)[-1] == 'begin_transaction':
            sites.append((owner, node))
        for child in ast.iter_child_nodes(node): visit(child, owner)
    visit(tree)
    failures = []
    expected = {'SplitRequestStore.save', 'SplitRequestStore.prune'}
    wanted_call = ast.parse('operations.begin_transaction(True)').body[0].value
    if (Counter(owner for owner, _ in sites) != Counter({owner: 1 for owner in expected})
            or any(ast.dump(node, include_attributes=False) != ast.dump(wanted_call, include_attributes=False)
                   for _, node in sites)):
        failures.append((SPLIT_REQUEST_PATH, 'named D begin caller changed'))
    wanted = ast.parse('operations = OwnerOperations(self.views.bridge.db)').body[0]
    for owner in expected:
        function = scopes.get(owner)
        assignments = [node for node in ast.walk(function) if isinstance(node, ast.Assign)
                       and any(name(target) == 'operations' for target in node.targets)] if function else []
        if len(assignments) != 1 or ast.dump(assignments[0], include_attributes=False) != ast.dump(wanted, include_attributes=False):
            failures.append((owner, 'named begin is not bound to the bridge connection'))
    failures.extend(preparing_request_writer_failures(trees))
    if raw_begin_sites({SPLIT_REQUEST_PATH: tree}):
        failures.append((SPLIT_REQUEST_PATH, 'raw begin bypasses the named operation'))
    return failures


def split_constructors(tree, path=''):
    """Only the shared factory is external; individual views stay in their module.

    Direct aliases and bounded named helper/formal flows are checked. Names
    built from strings at runtime and frozen-field changes using
    object.__setattr__ are deliberate limits, as are dynamic imports/reflection.
    """
    failures = set(_view_constructors(tree, 'StorageViews', True))
    if path != 'duplum/src/duplum/storage_views.py':
        failures.update(_view_constructors(tree, 'StorageView', False))
    return sorted(failures)


@lru_cache(maxsize=512)
def _view_constructors(tree, class_name, shared_factory, *, indexed=True):
    """Allow only the literal public shared factory, not alternative spellings.

    Direct imports/module aliases, assignment aliases, views-valued attributes,
    and module-local plain/self helper class/instance returns and arguments are
    tracked by a bounded fixed point. Ambiguous named views helpers are refused.
    This is a source
    contract, not protection against reflection, mutation or dynamic imports.
    The class's own factory implementation is not an external construction site.
    """
    classes = {class_name}
    modules = {'storage_views', 'duplum.storage_views'}
    replacements = {'dataclasses.replace', 'copy.replace'}
    values = {'views', 'self.views'}
    nodes, parents, _ = tree_index(tree)
    # Index syntax kinds once. Each original loop ignored all other kinds;
    # retaining the original order preserves the bounded alias fixed point.
    imports = tuple(node for node in nodes if isinstance(node, (ast.ImportFrom, ast.Import))) if indexed else nodes
    flow = tuple(node for node in nodes if isinstance(node, (
        ast.Assign, ast.AnnAssign, ast.Call, ast.Return))) if indexed else nodes
    checks = tuple(node for node in nodes if isinstance(node, (ast.Call, ast.Attribute))) if indexed else nodes
    # No named helper can acquire this provenance without a seed in this module.
    # Avoid building call summaries for unrelated source modules.
    helper_seed = any(
        isinstance(node, ast.Name) and node.id in (class_name, 'views')
        or isinstance(node, ast.Attribute) and (node.attr in ('_storage_views', class_name)
            or node.attr == 'views' and isinstance(node.value, ast.Name) and node.value.id == 'self')
        or isinstance(node, ast.ImportFrom) and any(alias.name == class_name for alias in node.names)
        for node in nodes)
    # Classes and values can originate only at these literal syntax seeds.
    # Alias/helper propagation starts empty and cannot create provenance on its
    # own. Keep the full-walk path available for independent equivalence tests.
    if indexed and not helper_seed:
        return ()
    functions = [node for node in nodes if helper_seed and isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))]
    helpers, local_values, local_classes = {}, {}, {}
    returned_views, returned_classes = set(), set()
    scopes = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Module)

    @lru_cache(maxsize=None)
    def scope_of(node):
        current = parents.get(id(node))
        while current is not None and not isinstance(current, scopes):
            current = parents.get(id(current))
        return current

    for function in functions:
        helpers.setdefault((id(scope_of(function)), function.name), []).append(function)
        local_values[id(function)] = set()
        local_classes[id(function)] = set()

    @lru_cache(maxsize=None)
    def callees(call):
        if not isinstance(call, ast.Call):
            return []
        if isinstance(call.func, ast.Name):
            current = scope_of(call)
            while current is not None:
                found = helpers.get((id(current), call.func.id), [])
                if found:
                    return found
                current = scope_of(current)
        elif (isinstance(call.func, ast.Attribute) and isinstance(call.func.value, ast.Name)
              and call.func.value.id == 'self'):
            current = scope_of(call)
            while current is not None and not isinstance(current, ast.ClassDef):
                current = scope_of(current)
            return helpers.get((id(current), call.func.attr), [])
        return []
    for node in imports:
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                local = alias.asname or alias.name
                if node.module == 'duplum.storage_views' and alias.name == class_name:
                    classes.add(local)
                elif node.module == 'duplum' and alias.name == 'storage_views':
                    modules.add(local)
                elif node.module in ('dataclasses', 'copy') and alias.name == 'replace':
                    replacements.add(local)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == 'duplum.storage_views':
                    modules.add(alias.asname or alias.name)
                elif alias.name in ('dataclasses', 'copy'):
                    replacements.add((alias.asname or alias.name) + '.replace')

    def is_class(node):
        text = name(node)
        return (text in classes or text in local_classes.get(id(scope_of(node)), set())
                or any(text == module + '.' + class_name for module in modules)
                or isinstance(node, ast.Call) and any(id(function) in returned_classes for function in callees(node))
                or isinstance(node, ast.Call) and name(node.func) == 'type'
                and len(node.args) == 1 and is_value(node.args[0]))

    def is_value(node):
        text = name(node)
        local = local_values.get(id(scope_of(node)), set())
        return (text in values or text in local or text.endswith('._storage_views') or
                isinstance(node, ast.Attribute) and node.attr in ('host', 'bridge') and is_value(node.value) or
                isinstance(node, ast.Call) and (is_class(node.func) or
                    isinstance(node.func, ast.Attribute) and is_class(node.func.value) and
                    node.func.attr in ('shared', 'split') or
                    any(id(function) in returned_views for function in callees(node))))

    # Assignment aliases can cross methods, as an instance-bound views value can.
    for _ in range(8):
        before = (len(classes), len(values), len(replacements), len(returned_views), len(returned_classes),
                  sum(map(len, local_values.values())), sum(map(len, local_classes.values())))
        for node in flow:
            if isinstance(node, (ast.Assign, ast.AnnAssign)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                for target in targets:
                    text = name(target)
                    if not text:
                        continue
                    if is_class(node.value):
                        owner = scope_of(node)
                        if isinstance(owner, (ast.FunctionDef, ast.AsyncFunctionDef)) and isinstance(target, ast.Name):
                            local_classes[id(owner)].add(text)
                        else:
                            classes.add(text)
                    if is_value(node.value):
                        owner = scope_of(node)
                        if isinstance(owner, (ast.FunctionDef, ast.AsyncFunctionDef)) and isinstance(target, ast.Name):
                            local_values[id(owner)].add(text)
                        else:
                            values.add(text)
                    if name(node.value) in replacements:
                        replacements.add(text)
            elif functions and isinstance(node, ast.Call):
                for function in callees(node):
                    formal = list(function.args.posonlyargs) + list(function.args.args)
                    if isinstance(node.func, ast.Attribute) and formal and formal[0].arg == 'self':
                        formal = formal[1:]
                    bound = [(parameter.arg, value) for parameter, value in zip(formal, node.args)]
                    names = {parameter.arg for parameter in formal + list(function.args.kwonlyargs)}
                    bound.extend((keyword.arg, keyword.value) for keyword in node.keywords if keyword.arg in names)
                    local_values[id(function)].update(parameter for parameter, value in bound if is_value(value))
                    local_classes[id(function)].update(parameter for parameter, value in bound if is_class(value))
            elif functions and isinstance(node, ast.Return):
                owner = scope_of(node)
                if isinstance(owner, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    if is_value(node.value):
                        returned_views.add(id(owner))
                    if is_class(node.value):
                        returned_classes.add(id(owner))
        if before == (len(classes), len(values), len(replacements), len(returned_views), len(returned_classes),
                      sum(map(len, local_values.values())), sum(map(len, local_classes.values()))):
            break

    failures = set()
    for node in checks:
        if (isinstance(node, ast.Call) and len(callees(node)) > 1
                and (any(id(function) in returned_views or id(function) in returned_classes for function in callees(node))
                     or any(is_value(argument) or is_class(argument) for argument in node.args)
                     or any(is_value(keyword.value) or is_class(keyword.value) for keyword in node.keywords))):
            failures.add(node.lineno)
        elif isinstance(node, ast.Call) and is_class(node.func):
            failures.add(node.lineno)  # Even a literal shared mode must use shared().
        elif isinstance(node, ast.Attribute) and node.attr in ('shared', 'split'):
            if is_class(node.value) or is_value(node.value):
                parent = parents.get(id(node))
                allowed = (shared_factory and name(node) == 'StorageViews.shared' and isinstance(parent, ast.Call)
                           and parent.func is node and is_class(node.value))
                if not allowed:
                    failures.add(node.lineno)
        elif isinstance(node, ast.Call) and name(node.func) in replacements:
            if node.args and is_value(node.args[0]):
                failures.add(node.lineno)
        elif (isinstance(node, ast.Call) and name(node.func) in ('getattr', 'hasattr')
              and len(node.args) >= 2 and isinstance(node.args[1], ast.Constant)
              and node.args[1].value in ('shared', 'split')
              and (is_class(node.args[0]) or is_value(node.args[0]))):
            failures.add(node.lineno)
    return tuple(sorted(failures))


def mod_claim_callers(trees):
    result = []
    for path, tree in trees.items():
        nodes, parents, _ = tree_index(tree)
        children = _syntax_children(tree)
        entries = []
        for node in nodes:
            if not ((isinstance(node, ast.Attribute) and node.attr == 'authorize_mod_claim_in_transaction')
                or (isinstance(node, ast.ImportFrom) and any(
                    alias.name == 'authorize_mod_claim_in_transaction' for alias in node.names))
                or (isinstance(node, ast.Call) and name(node.func) in ('getattr', 'hasattr')
                    and len(node.args) >= 2 and isinstance(node.args[1], ast.Constant)
                    and node.args[1].value == 'authorize_mod_claim_in_transaction')
                or (isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant)
                    and node.slice.value == 'authorize_mod_claim_in_transaction')):
                continue
            scopes, position = [], []
            current = node
            while id(current) in parents:
                parent = parents[id(current)]
                position.append(children[parent].index(current))
                if isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    scopes.append(parent.name)
                current = parent
            entries.append((tuple(reversed(position)), '.'.join(reversed(scopes))))
        result.extend((path, owner) for _, owner in sorted(entries))
    return result


class BridgeLockHolderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.host_source_present = (ROOT / 'src').is_dir()
        cls.trees = {path: ast.parse(source) for path, source in product_sources()}

    def test_constructor_syntax_indexes_match_original_full_walk(self):
        sources = (
            'StorageViews(mode, host, bridge)',
            'StorageView(db, lock)',
            'from duplum.storage_views import StorageViews as SV\nSV.split(host, bridge)',
            'import duplum.storage_views as sv\nfactory = sv.StorageViews.split\nfactory(a, b)',
            'def helper(value):\n    return value\nhelper(views).split(a, b)',
            'def helper():\n    return StorageViews\nhelper()(a, b, c)',
            'class Owner:\n    def get(self):\n        return self._storage_views\n    def use(self):\n        self.get().split(a, b)',
            'import copy\ncopy.replace(owner._storage_views, mode="split")',
            'getattr(owner._storage_views, "split")(a, b)',
            'views = StorageViews.shared(db, lock)',
            'unrelated = [value * 2 for value in range(200)]',
        )
        for source in sources:
            tree = ast.parse('unrelated = {"ordinary": [1, 2, 3]}\n' + source)
            for class_name, shared in (('StorageViews', True), ('StorageView', False)):
                with self.subTest(source=source, class_name=class_name):
                    self.assertEqual(_view_constructors(tree, class_name, shared),
                        _view_constructors(tree, class_name, shared, indexed=False))
        caller_tree = ast.parse('StorageViews.shared(db, lock)')
        changed = copy.deepcopy(caller_tree)
        changed.body[0].value.func.attr = 'split'
        self.assertEqual(split_constructors(caller_tree), [])
        self.assertTrue(split_constructors(changed))

    def test_syntax_indexes_keep_path_policy_and_original_caller_order(self):
        tree = ast.parse('def extra(store):\n    with store.lock:\n        pass\n')
        self.assertTrue(holder_sites(tree, 'duplum/src/duplum/fictional.py'))
        self.assertEqual(holder_sites(tree, 'src/fictional.py'), ())
        source = ('class Outer:\n'
                  '    @bridge.authorize_mod_claim_in_transaction\n'
                  '    def first(self):\n'
                  '        def inner():\n'
                  '            return getattr(bridge, "authorize_mod_claim_in_transaction")\n'
                  '        return bridge.authorize_mod_claim_in_transaction\n'
                  '    def second(self):\n'
                  '        return bridge.authorize_mod_claim_in_transaction\n')
        tree = ast.parse(source)
        self.assertEqual(mod_claim_callers({'fictional.py': tree}), [
            ('fictional.py', 'Outer.first.inner'), ('fictional.py', 'Outer.first'),
            ('fictional.py', 'Outer.first'), ('fictional.py', 'Outer.second')])

    def test_every_bridge_lock_and_context_holder_is_classified(self):
        self.assertEqual(census_failures(self.trees, expected_holders(self.host_source_present)), [])
        for status, reason in HOLDERS.values():
            self.assertIn(status, STATUSES)
            self.assertTrue(reason)

    def test_deferred_holders_keep_exact_builds_and_cannot_become_one_side(self):
        self.assertEqual(len(DEFERRED_HOLDER_BUILDS), 14)
        self.assertEqual(Counter(DEFERRED_HOLDER_BUILDS.values()), {'open: 6': 1, 'open: 8': 13})
        self.assertEqual(deferred_holder_failures(HOLDERS), [])
        for key in DEFERRED_HOLDER_BUILDS:
            for status in ('one-side, needs no H', 'ordered in 4c1', 'open: 5b'):
                with self.subTest(key=key, status=status):
                    changed = dict(HOLDERS)
                    changed[key] = (status, 'Incorrect relabel.')
                    self.assertTrue(deferred_holder_failures(changed))
        # The same rule protects an explicitly assigned persistence boundary.
        key = ('duplum/src/duplum/fictional.py', 'save', 'context', 'transaction', 1)
        required = {key: 'open: 5b'}
        self.assertEqual(deferred_holder_failures({key: ('open: 5b', 'Persistence.')}, required), [])
        for status in ('one-side, needs no H', 'ordered in 4c1'):
            with self.subTest(persistence_status=status):
                self.assertTrue(deferred_holder_failures({key: (status, 'Incorrect relabel.')}, required))

    def test_package_export_keeps_the_complete_package_census(self):
        self.assertIs(expected_holders(True), HOLDERS)
        package = {path: tree for path, tree in self.trees.items() if path.startswith('duplum/src/')}
        expected = expected_holders(False)
        self.assertEqual(set(expected), {key for key in HOLDERS if key[0].startswith('duplum/src/')})
        self.assertEqual(census_failures(package, expected), [])
        removed = next(iter(expected))[0]
        self.assertIn(removed, package)
        del package[removed]
        self.assertTrue(any(key[0] == removed and reason == 'missing'
                            for key, reason in census_failures(package, expected)))

    def test_unlisted_aliased_and_extra_holders_fail_the_census(self):
        samples = ('with store.lock:\n        pass',
                   'guard = store.lock\n    with guard:\n        pass',
                   'guard, connection = store.lock, store.db\n    with guard, connection:\n        pass',
                   'boundary = bridge.transaction\n    with boundary(db, store.lock):\n        pass',
                   'from duplum.peer_bridge import transaction as boundary\n    with boundary(db):\n        pass',
                   'boundary = records.claude_connection_context\n    with boundary():\n        pass')
        for body in samples:
            with self.subTest(body=body):
                tree = ast.parse('def extra(store, db):\n    ' + body + '\n')
                self.assertTrue(census_failures({'duplum/src/duplum/fictional.py': tree}, {}))
        key = next(iter(HOLDERS))
        source = 'def extra(store):\n    with store.lock:\n        pass\n'
        tree = ast.parse(source)
        self.assertTrue(census_failures({key[0]: tree}, {key: HOLDERS[key]}))
        for body in ('with store.bridge_host.lock:\n        pass',
                     'guard = store.bridge_host.lock\n    with guard:\n        pass',
                     'bridge = store.bridge_host\n    connection = bridge.db\n    with connection:\n        pass',
                     'with transaction(store.bridge_host.db):\n        pass'):
            with self.subTest(host_body=body):
                tree = ast.parse('def extra(store):\n    ' + body + '\n')
                self.assertTrue(census_failures({'src/fictional.py': tree}, {}))

    def test_constructor_request_snapshot_is_transitively_ordered_without_qualifying_startup_writes(self):
        key = ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.__init__',
               'implicit-request-read', 'self.rows', 1)
        self.assertEqual(HOLDERS[key][0], 'ordered in 5b2')
        self.assertEqual(CONSTRUCTION_EXEMPTIONS[key[:2]][0], 'open: 8')
        self.assertEqual(constructor_request_read_failures(self.trees), [])
        changed = dict(self.trees)
        path = key[0]
        for old, replacement in (('for row in self.rows():', 'for row in self.other_rows():'),
                                 ('self.store.requests.rows()', 'self.store.requests.other_rows()')):
            source = ast.unparse(self.trees[path])
            self.assertIn(old, source)
            changed[path] = ast.parse(source.replace(old, replacement, 1))
            self.assertTrue(constructor_request_read_failures(changed))

    def test_split_participant_callers_and_nonblocking_factory_are_exact(self):
        self.assertEqual(split_write_caller_failures(self.trees), [])
        for path in ('src/officer_messaging.py', 'duplum/src/duplum/claude_delivery.py'):
            if path not in self.trees:
                continue
            changed = dict(self.trees)
            changed[path] = ast.parse(ast.unparse(changed[path]) + '\ndef unlisted(entry, row):\n    return entry.write_in(row)\n')
            self.assertTrue(split_write_caller_failures(changed))

    def test_preparing_writer_owns_only_its_exact_nested_h_then_d_scope(self):
        self.assertEqual(HOLDERS[PREPARING_REQUEST_WRITER][0], 'ordered in 5b4')
        self.assertEqual(preparing_request_writer_failures(self.trees), [])
        path = 'src/officer_messaging.py'
        if path not in self.trees: return
        for change in ('H guard removed', 'D idle test moved', 'active finally changed'):
            tree = copy.deepcopy(self.trees[path])
            requests = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == '_Requests')
            writer = next(node for node in requests.body if isinstance(node, ast.FunctionDef) and node.name == 'writer')
            if change == 'H guard removed':
                call = next(node for node in ast.walk(writer) if isinstance(node, ast.Call) and name(node.func) == 'guard.require_unshadowed')
                call.func = ast.Name(id='unlisted_guard', ctx=ast.Load())
            elif change == 'D idle test moved':
                condition = next(node for node in ast.walk(writer) if isinstance(node, ast.If)
                                 and ast.unparse(node.test) == 'views.host.db.in_transaction or views.bridge.db.in_transaction')
                condition.test = ast.Constant(value=False)
            else:
                final = next(node for node in ast.walk(writer) if isinstance(node, ast.Assign)
                             and any(name(target) == 'active.active' for target in node.targets)
                             and isinstance(node.value, ast.Constant) and node.value.value is False)
                final.value = ast.Constant(value=True)
            with self.subTest(change=change):
                self.assertTrue(preparing_request_writer_failures(dict(self.trees, **{path: tree})))

    def test_split_participant_order_is_established_by_each_exact_caller(self):
        self.assertEqual(set(SPLIT_WRITE_CALLER_ORDER), set(SPLIT_WRITE_CALLERS))
        self.assertTrue(all(reason.strip() for reason in SPLIT_WRITE_CALLER_ORDER.values()))

    def test_dormant_split_request_holders_are_exact_and_ordered(self):
        self.assertEqual(len(SPLIT_REQUEST_HOLDERS), 10)
        self.assertEqual({key: HOLDERS[key][0] for key in SPLIT_REQUEST_HOLDERS},
                         {key: SPLIT_REQUEST_PHASE for key in SPLIT_REQUEST_HOLDERS})
        self.assertEqual(split_request_order_failures(self.trees), [])
        source = self.trees[SPLIT_REQUEST_PATH]
        for owner in sorted(SPLIT_PUBLIC_OWNERS):
            changed = copy.deepcopy(source)
            function = next(node for node in ast.walk(changed)
                            if isinstance(node, ast.FunctionDef) and node.name == owner.rsplit('.', 1)[-1])
            statement = next(node for node in ast.walk(function) if isinstance(node, ast.With)
                             and [name(item.context_expr) for item in node.items] ==
                                 ['self.views.host.lock', 'self.views.bridge.lock'])
            statement.items = statement.items[1:]
            with self.subTest(owner=owner):
                self.assertTrue(split_request_order_failures({SPLIT_REQUEST_PATH: changed}))
        changed = copy.deepcopy(source)
        helper = next(node for node in ast.walk(changed)
                      if isinstance(node, ast.FunctionDef) and node.name == '_held')
        helper.body[0].value.elts.reverse()
        self.assertTrue(split_request_order_failures({SPLIT_REQUEST_PATH: changed}))
        changed = ast.parse(ast.unparse(source) + '\nclass Extra:\n    def borrowed(self, unit):\n        return unit._held(True)\n')
        self.assertTrue(split_request_order_failures({SPLIT_REQUEST_PATH: changed}))

    def test_dormant_split_save_has_one_named_immediate_bridge_boundary(self):
        self.assertEqual(NAMED_BEGIN_AUTHORITIES, {
            (SPLIT_REQUEST_PATH, 'SplitRequestStore.save', 'OwnerOperations.begin_transaction'):
                (SPLIT_REQUEST_PHASE, 'D BEGIN IMMEDIATE under the exact dormant H-then-D entrance; physical SQL stays in owner_records.py.'),
            (SPLIT_REQUEST_PATH, 'SplitRequestStore.prune', 'OwnerOperations.begin_transaction'):
                ('ordered in 5b3', 'Owned retention D BEGIN IMMEDIATE after both connections are idle under H then D; physical SQL stays in owner_records.py.'),
            ('src/officer_messaging.py', '_Requests.writer', 'OwnerOperations.begin_transaction'):
                ('ordered in 5b4', 'Preparing split-only D writer: exact H guard then nested D, both idle before BEGIN try; shared suffix is unchanged.'),
        })
        self.assertEqual(split_request_begin_failures(self.trees), [])
        self.assertEqual(raw_begin_sites({SPLIT_REQUEST_PATH: self.trees[SPLIT_REQUEST_PATH]}), [])
        changed = copy.deepcopy(self.trees[SPLIT_REQUEST_PATH])
        begin = next(node for node in ast.walk(changed) if isinstance(node, ast.Call)
                     and name(node.func) == 'operations.begin_transaction')
        begin.args = [ast.Constant(value=False)]
        self.assertTrue(split_request_begin_failures({SPLIT_REQUEST_PATH: changed}))
        changed = copy.deepcopy(self.trees[SPLIT_REQUEST_PATH])
        # Replace the specific save-owner binding, not an arbitrary earlier read.
        function = next(node for node in ast.walk(changed) if isinstance(node, ast.FunctionDef) and node.name == 'save')
        binding = next(node.value for node in ast.walk(function) if isinstance(node, ast.Assign)
                       and any(name(target) == 'operations' for target in node.targets))
        binding.args[0] = ast.parse('self.views.host.db').body[0].value
        self.assertTrue(split_request_begin_failures({SPLIT_REQUEST_PATH: changed}))

    def test_retention_entrances_and_owned_prune_begin_are_exact(self):
        self.assertEqual(len(RETENTION_HOLDERS), 5)
        self.assertEqual({key: HOLDERS[key] for key in RETENTION_HOLDERS}, RETENTION_HOLDERS)
        self.assertEqual(split_request_order_failures(self.trees), [])
        self.assertEqual(split_request_begin_failures(self.trees), [])
        for owner in sorted(RETENTION_PUBLIC_OWNERS):
            changed = copy.deepcopy(self.trees[SPLIT_REQUEST_PATH])
            function = next(node for node in ast.walk(changed) if isinstance(node, ast.FunctionDef)
                            and node.name == owner.rsplit('.', 1)[-1])
            statement = next(node for node in ast.walk(function) if isinstance(node, ast.With)
                             and [name(item.context_expr) for item in node.items] ==
                                 ['self.views.host.lock', 'self.views.bridge.lock'])
            statement.items.reverse()
            with self.subTest(owner=owner):
                self.assertTrue(split_request_order_failures({SPLIT_REQUEST_PATH: changed}))
        changed = copy.deepcopy(self.trees[SPLIT_REQUEST_PATH])
        function = next(node for node in ast.walk(changed) if isinstance(node, ast.FunctionDef) and node.name == 'prune')
        begin = next(node for node in ast.walk(function) if isinstance(node, ast.Call)
                     and name(node.func) == 'operations.begin_transaction')
        begin.args = [ast.Constant(value=False)]
        self.assertTrue(split_request_begin_failures({SPLIT_REQUEST_PATH: changed}))
        path = 'src/officer_messaging.py'
        if path in self.trees:
            changed = copy.deepcopy(self.trees[path])
            function = next(node for node in ast.walk(changed) if isinstance(node, ast.FunctionDef)
                            and node.name == '_prune_split')
            statement = next(node for node in ast.walk(function) if isinstance(node, ast.With))
            statement.items.reverse()
            self.assertTrue(ordered_entrance_failures(dict(self.trees, **{path: changed})))

    def test_product_code_cannot_construct_or_capture_split_views(self):
        self.assertEqual([(path, line) for path, tree in self.trees.items()
                          for line in split_constructors(tree, path)], [])
        for source in ('StorageViews.split(a,b,c,d)',
                       'from duplum.storage_views import StorageViews as Views\nViews.split(a,b,c,d)',
                       'from duplum import storage_views as binding\nbinding.StorageViews.split(a,b,c,d)',
                       'import duplum.storage_views as binding\ncreator = binding.StorageViews.split',
                       "StorageViews('split',a,b)", "StorageViews(mode='split',host=a,bridge=b)",
                       "from duplum import storage_views as binding\nbinding.StorageViews('split',a,b)",
                       "import duplum.storage_views as binding\nbinding.StorageViews(mode='split',host=a,bridge=b)",
                       "from duplum import storage_views as binding\ngetattr(binding.StorageViews, 'split')(a,b,c,d)",
                       "getattr(StorageViews, 'split')(a,b,c,d)"):
            with self.subTest(source=source):
                self.assertTrue(split_constructors(ast.parse(source)))

    def test_only_the_literal_shared_factory_is_an_allowed_views_construction(self):
        self.assertEqual(split_constructors(ast.parse('views = StorageViews.shared(db, lock)')), [])
        samples = (
            "MODE = 'split'\nStorageViews(MODE, host, bridge)",
            "StorageViews('shared', host, bridge)",
            'StorageViews(*args)', 'StorageViews(**kwargs)',
            'Views = StorageViews\nViews.split(a,b,c,d)',
            'import duplum.storage_views as sv\nViews = sv.StorageViews\nViews.split(a,b,c,d)',
            'import duplum.storage_views as sv\nsv.StorageViews.shared(a,b)',
            'from duplum.storage_views import StorageViews as Views\nViews.shared(a,b)',
            'factory = StorageViews.shared\nfactory(a,b)',
            'views = StorageViews.shared(a,b)\nviews.split(a,b,c,d)',
            'views = store._storage_views\nalias = views\nalias.split(a,b,c,d)',
            'views = store._storage_views\ntype(views).split(a,b,c,d)',
            'def f(self):\n    return self._storage_views.split(a,b,c,d)',
            'import dataclasses\nviews = StorageViews.shared(a,b)\ndataclasses.replace(views, mode=MODE)',
            'from dataclasses import replace as copy\nviews = store._storage_views\ncopy(views, mode=MODE)',
            'import dataclasses as dc\ncopy = dc.replace\ncopy(store._storage_views, mode=MODE)',
        )
        for source in samples:
            with self.subTest(source=source):
                self.assertTrue(split_constructors(ast.parse(source)))

    def test_individual_views_are_constructed_only_in_the_binding_module(self):
        intrinsic = 'duplum/src/duplum/storage_views.py'
        direct = ast.parse('StorageView(db, lock)')
        self.assertEqual(split_constructors(direct, intrinsic), [])
        self.assertTrue(split_constructors(direct, 'src/storage_views.py'))
        self.assertTrue(split_constructors(ast.parse('StorageViews(MODE, host, bridge)'), intrinsic))
        samples = (
            'StorageView(db, lock)',
            'from duplum.storage_views import StorageView as View\nView(db, lock)',
            'from duplum import storage_views as binding\nbinding.StorageView(db, lock)',
            'import duplum.storage_views as binding\nView = binding.StorageView\nView(db, lock)',
            'View = StorageView\nView(db, lock)',
            'def construct(kind):\n    return kind(db, lock)\nconstruct(StorageView)',
            'def constructor():\n    return StorageView\nfactory = constructor()\nfactory(db, lock)',
            'class Adapter:\n    def constructor(self):\n        return StorageView\n'
            '    def extra(self):\n        factory = self.constructor()\n        return factory(db, lock)',
        )
        for source in samples:
            with self.subTest(source=source):
                self.assertTrue(split_constructors(ast.parse(source), 'duplum/src/duplum/fictional.py'))

    def test_copy_replace_and_its_aliases_cannot_rebuild_views(self):
        # These are syntax checks on every Python version, including versions
        # whose copy module does not yet supply replace.
        samples = (
            "import copy\ncopy.replace(StorageViews.shared(db, lock), mode='split')",
            "import copy as cloning\ncloning.replace(store._storage_views, mode='split')",
            "from copy import replace as clone\nclone(store._storage_views, mode='split')",
            "import copy as cloning\nclone = cloning.replace\nclone(store._storage_views, mode='split')",
            "import copy\ndef clone(value):\n    return copy.replace(value, mode=MODE)\nclone(store._storage_views)",
            'import copy\ncopy.replace(store._storage_views.bridge, lock=other_lock)',
        )
        for source in samples:
            with self.subTest(source=source):
                self.assertTrue(split_constructors(ast.parse(source)))
        self.assertEqual(split_constructors(ast.parse('import copy\ncopy.replace(record, active=True)')), [])

    @unittest.skipUnless(hasattr(copy, 'replace'), 'copy.replace is not supplied by this Python.')
    def test_copy_replace_can_change_a_fixture_binding_but_its_source_is_rejected(self):
        from duplum.storage_views import StorageView, StorageViews
        db, other_db = object(), object()
        lock, other_lock = threading.RLock(), threading.RLock()
        shared = StorageViews.shared(db, lock)
        with self.assertRaises(ValueError) as refused:
            copy.replace(shared, mode='split', bridge=StorageView(db, other_lock))
        self.assertEqual(str(refused.exception), 'Split storage requires distinct connections and locks.')
        changed = copy.replace(shared, mode='split', bridge=StorageView(other_db, other_lock))
        self.assertEqual(changed.mode, 'split')
        self.assertIs(changed.host.lock, lock)
        self.assertIs(changed.bridge.lock, other_lock)
        self.assertIsNot(changed.host.db, changed.bridge.db)
        self.assertTrue(split_constructors(ast.parse(
            "import copy\ncopy.replace(StorageViews.shared(db, lock), mode='split', "
            'bridge=StorageView(other_db, other_lock))')))

    def test_constructor_attribute_and_returned_lock_aliases_are_census_holders(self):
        templates = (
            ('self._delivery_lock = store.lock', 'self._delivery_lock'),
            ('self._bridge = store.bridge_host', 'self._bridge.lock'),
            ('self._delivery_lock = store.lock', 'self.delivery_lock()'),
            ('self._delivery_lock = store.lock', 'self.second_lock()'),
        )
        for assignment, expression in templates:
            source = ('class Adapter:\n    def __init__(self, store):\n        ' + assignment +
                      '\n    def delivery_lock(self):\n        return self._delivery_lock\n'
                      '    def second_lock(self):\n        return self.delivery_lock()\n'
                      '    def extra(self):\n        with ' + expression + ':\n            self.store.requests.rows()\n')
            for path in ('duplum/src/duplum/fictional.py', 'src/fictional.py'):
                # A generic store.lock in src is H, not D. The bridge_host alias
                # is the host-side case; all four are D aliases in the package.
                if path.startswith('src/') and 'bridge_host' not in assignment:
                    continue
                with self.subTest(assignment=assignment, expression=expression, path=path):
                    sites = holder_sites(ast.parse(source), path)
                    self.assertEqual(len(sites), 1)
                    self.assertEqual(sites[0][0], 'Adapter.extra')
                    self.assertTrue(census_failures({path: ast.parse(source)}, {}))
        source = ('def delivery_lock(store):\n    return store.lock\n'
                  'def extra(store):\n    with delivery_lock(store):\n        pass\n')
        sites = holder_sites(ast.parse(source), 'duplum/src/duplum/fictional.py')
        self.assertEqual([(owner, kind, expression) for owner, kind, expression, _ in sites],
                         [('extra', 'lock', 'store.lock')])

    def test_named_views_helper_returns_and_formals_cannot_hide_split(self):
        samples = (
            ('def helper(store):\n    return store._storage_views\n'
             'candidate = helper(store)\ncandidate.split(a,b,c,d)'),
            ('import dataclasses\ndef change(value):\n    return dataclasses.replace(value, mode=MODE)\n'
             'change(store._storage_views)'),
            ('def passthrough(value):\n    return value\n'
             'candidate = passthrough(value=store._storage_views)\ncandidate.split(a,b,c,d)'),
            ('class Adapter:\n    def helper(self):\n        return self._storage_views\n'
             '    def extra(self):\n        candidate = self.helper()\n        return candidate.split(a,b,c,d)'),
            ('def helper(store):\n    return store._storage_views\n'
             'def helper(store):\n    return unrelated\nhelper(store)'),
            ('def construct(kind):\n    return kind(MODE, host, bridge)\nconstruct(StorageViews)'),
            ('def constructor():\n    return StorageViews\n'
             'factory = constructor()\nfactory(MODE, host, bridge)'),
        )
        for source in samples:
            with self.subTest(source=source):
                self.assertTrue(split_constructors(ast.parse(source)))
        # The fixed point does not ban unrelated dataclass replacements or turn
        # another function's same-named formal into a views value.
        self.assertEqual(split_constructors(ast.parse(
            'import dataclasses\ndef ordinary(value):\n    return dataclasses.replace(value, active=True)\n'
            'ordinary(record)')), [])
        self.assertEqual(split_constructors(ast.parse(
            'import dataclasses\ndef passthrough(value):\n    copied = value\n    return copied\n'
            'def ordinary(copied):\n    return dataclasses.replace(copied, active=True)\n'
            'passthrough(store._storage_views)\nordinary(record)')), [])
        self.assertEqual(split_constructors(ast.parse(
            'class StorageViews:\n    @classmethod\n    def shared(cls, db, lock):\n'
            "        return cls('shared', db, lock)\nStorageViews.shared(db, lock)")), [])

    def test_ordered_labels_require_the_entrance_in_the_same_statement(self):
        nested = EXISTING_NESTED_HOST if self.host_source_present else frozenset()
        self.assertEqual(ordered_entrance_failures(self.trees), [])
        self.assertEqual({key for key, _ in ordered_entrance_failures(self.trees, nested_host=False)}, nested)
        path = 'duplum/src/duplum/peer_bridge.py'
        key = (path, 'extra', 'lock', 'store.lock', 1)
        entry = {key: ('ordered in 4c2', 'Fictional ordered region.')}
        good = ast.parse('def extra(store):\n    with store.reservation.host_scope(), store.lock:\n        pass\n')
        self.assertEqual(ordered_entrance_failures({path: good}, entry), [])
        samples = (
            'with store.lock:\n        pass',
            'with store.lock, store.reservation.host_scope():\n        pass',
            'with store.reservation.host_scope():\n        pass\n    with store.lock:\n        pass',
            'with store.reservation.host_scope():\n        with store.lock:\n            pass',
        )
        for body in samples:
            with self.subTest(body=body):
                self.assertTrue(ordered_entrance_failures(
                    {path: ast.parse('def extra(store):\n    ' + body + '\n')}, entry))
        for status in ('one-side, needs no H', 'open: 4d', 'ordered in 4c1'):
            with self.subTest(status=status):
                self.assertTrue(ordered_entrance_failures(
                    {path: good}, {key: (status, 'Incorrect relabel.')}))

    def test_existing_4b_nested_entrances_have_an_exact_immediate_host_parent(self):
        self.assertEqual({key for key, _ in ordered_entrance_failures(self.trees, nested_host=False)} -
                         {key for key, _ in ordered_entrance_failures(self.trees, nested_host=True)},
                         EXISTING_NESTED_HOST if self.host_source_present else frozenset())
        self.assertEqual(ordered_entrance_failures(self.trees, nested_host=True), [])
        path = 'src/host_protection.py'
        for owner in ('__init__', 'classified_rows', 'point'):
            key = (path, 'HostProtection.' + owner, 'lock', 'self.views.bridge.lock', 1)
            expected = {key: HOLDERS[key]}
            for outer in ('self.views.host.lock', 'unrelated_lock'):
                source = ('class HostProtection:\n    def ' + owner + '(self):\n'
                          '        with ' + outer + ':\n            with self.views.bridge.lock:\n                pass\n')
                with self.subTest(owner=owner, outer=outer):
                    failures = ordered_entrance_failures({path: ast.parse(source)}, expected, nested_host=True)
                    self.assertEqual(bool(failures), outer != 'self.views.host.lock')
        for other_path, owner in ((path, 'extra'), ('src/fictional.py', 'point')):
            key = (other_path, 'HostProtection.' + owner, 'lock', 'self.views.bridge.lock', 1)
            source = ('class HostProtection:\n    def ' + owner + '(self):\n'
                      '        with self.views.host.lock:\n            with self.views.bridge.lock:\n                pass\n')
            with self.subTest(path=other_path, owner=owner):
                self.assertTrue(ordered_entrance_failures(
                    {other_path: ast.parse(source)}, {key: ('ordered in 4c1', 'No nested exception here.')}))

    def test_raw_begin_boundaries_and_the_three_unheld_callers_are_explicit(self):
        self.assertEqual(raw_begin_sites(self.trees), sorted(BEGIN_SITES))
        self.assertEqual({key: status for key, (status, _) in BEGIN_SITES.items()}, {
            ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords._claude_split_context'): 'one-side, needs no H',
            ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.peer_begin'): 'one-side, needs no H',
            ('duplum/src/duplum/namespace_records.py', 'NamespaceOperations.begin_reservation'): 'one-side, needs no H',
            ('duplum/src/duplum/owner_records.py', 'OwnerOperations.begin_transaction'): 'one-side, needs no H',
            ('duplum/src/duplum/owner_records.py', 'OwnerOperations.begin_initialization'): 'open: 6',
            ('duplum/src/duplum/offline_records.py', 'OfflineOperations.begin_apply'): 'open: 6',
            ('duplum/src/duplum/move_records.py', 'MoveInspectionOperations.begin_snapshot'): 'open: 6',
            ('duplum/src/duplum/move_storage.py', 'MoveOperations.begin_move'): 'open: 6',
        })
        callers = set()
        def visit(node, path, owner=''):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                owner = owner + '.' + node.name if owner else node.name
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr in {'begin_initialization', 'begin_apply', 'begin_snapshot'}):
                callers.add((path, owner, node.func.attr))
            for child in ast.iter_child_nodes(node):
                visit(child, path, owner)
        for path, tree in self.trees.items():
            visit(tree, path)
        self.assertEqual(callers, UNHELD_BEGIN_CALLERS)
        for status, reason in BEGIN_SITES.values():
            self.assertIn(status, STATUSES)
            self.assertTrue(reason)
        unknown = {'duplum/src/duplum/fictional.py': ast.parse(
            "def extra(conn):\n    conn.execute('BEGIN IMMEDIATE')\n")}
        self.assertNotEqual(raw_begin_sites(unknown), [])

    def test_owner_and_click_phases_are_exact_keys_not_a_file_wide_promotion(self):
        self.assertEqual(len(ORDERED_PHASES), 59)
        self.assertEqual(Counter(ORDERED_PHASES.values()), {'ordered in 4d1': 11, 'ordered in 4d2': 19, 'ordered in 4d3': 19, 'ordered in 5b2': 3, 'ordered in 5b3': 5, 'ordered in 5b4': 1, 'ordered in 5c1': 1})
        for phase in ('ordered in 4d1', 'ordered in 4d2', 'ordered in 4d3', 'ordered in 5b2', 'ordered in 5b3', 'ordered in 5b4', 'ordered in 5c1'):
            self.assertEqual({key for key, value in ORDERED_PHASES.items() if value == phase},
                             {key for key, (status, _) in HOLDERS.items() if status == phase})
        for owner in ('record', 'held_acceptance', 'release_eligible'):
            key = ('duplum/src/duplum/owner_api.py', owner, 'lock', 'store.lock', 1)
            self.assertEqual(HOLDERS[key][0], 'ordered in 4c2')
            self.assertNotIn(key, ORDERED_PHASES)
        key = ('duplum/src/duplum/owner_api.py', 'enable_antigravity', 'context', 'writer', 1)
        self.assertEqual(HOLDERS[key][0], 'ordered in 4d2')
        self.assertEqual(ORDERED_PHASES[key], 'ordered in 4d2')
        path = 'duplum/src/duplum/owner_api.py'
        extra = ast.parse('def extra(store):\n    with store.reservation.host_scope(), store.lock:\n        pass\n')
        unqualified = (path, 'extra', 'lock', 'store.lock', 1)
        self.assertTrue(ordered_entrance_failures({path: extra}, {
            unqualified: ('ordered in 4d1', 'A different owner still needs an explicit phase key.')}))
        path = 'src/peer_admin_host.py'
        for contexts, wrong in (('_crossing_scope(store._storage_views), store.lock', False),
                                ('store.lock, _crossing_scope(store._storage_views)', True)):
            with self.subTest(contexts=contexts):
                tree = ast.parse('def open_waiting(store):\n    with ' + contexts + ':\n        pass\n')
                self.assertEqual(bool(ordered_entrance_failures(
                    {path: tree}, {OP01_ENTRANCE: HOLDERS[OP01_ENTRANCE]})), wrong)

    def test_worker_maintenance_is_gated_by_its_exact_two_ordered_callers(self):
        self.assertEqual(len(QUALIFIED_4D3_HOLDERS), 19)
        self.assertFalse(any(status.startswith('open: 4d') for status, _ in HOLDERS.values()))
        if not self.host_source_present:
            self.skipTest('Host producer source is absent from the isolated package.')
        self.assertEqual(worker_maintenance_failures(self.trees), [])
        changed = dict(self.trees, **{'src/fictional_maintenance.py': ast.parse(
            'def borrow(store):\n    return store._worker_maintenance_scope()\n')})
        self.assertTrue(worker_maintenance_failures(changed))
        changed = dict(self.trees, **{'src/fictional_maintenance.py': ast.parse(
            "def borrow(store):\n    return getattr(store, '_worker_maintenance_scope')()\n")})
        self.assertTrue(worker_maintenance_failures(changed))
        changed = dict(self.trees)
        path = 'src/server.py'
        changed[path] = ast.parse(ast.unparse(changed[path]) + '\ndef extra(store):\n    with store._worker_maintenance_scope():\n        store.mods.maintain()\n')
        self.assertTrue(worker_maintenance_failures(changed))
        changed = dict(self.trees)
        changed[path] = ast.parse(ast.unparse(changed[path]) + '\ndef extra(store):\n    held = store._worker_maintenance_scope\n    with held():\n        store.mods.maintain()\n')
        self.assertTrue(worker_maintenance_failures(changed))
        changed = dict(self.trees)
        changed[path] = ast.parse(ast.unparse(changed[path]) + '\ndef extra(store):\n    with store._worker_delivery_scope(), store.lock, store.db:\n        with store._worker_maintenance_scope():\n            store.mods.maintain()\n')
        self.assertTrue(worker_maintenance_failures(changed))
        path = 'src/officer_messaging.py'
        source = ast.unparse(self.trees[path])
        changed = dict(self.trees, **{path: ast.parse(source.replace("if views.mode == 'shared':", 'if False:', 1))})
        self.assertTrue(worker_maintenance_failures(changed))

    def test_handler_delivery_lock_and_whole_antigravity_tick_scope_are_unlisted(self):
        tree = copy.deepcopy(self.trees[AG_PATH])
        handler = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == 'handle_http')
        handler.body = [ast.With(items=[ast.withitem(context_expr=ast.parse('service.store.lock', mode='eval').body)], body=handler.body)]
        changed = dict(self.trees, **{AG_PATH: ast.fix_missing_locations(tree)})
        self.assertIn(((AG_PATH, 'handle_http', 'lock', 'service.store.lock', 1), 'unlisted'), census_failures(changed))
        if not self.host_source_present:
            return
        path = 'src/officer_messaging.py'
        tree = copy.deepcopy(self.trees[path])
        store = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == 'MessagingStore')
        tick = next(node for node in store.body if isinstance(node, ast.FunctionDef) and node.name == 'tick')
        attempt = next(node for node in tick.body if isinstance(node, ast.Try))
        attempt.body[0] = ast.With(items=[ast.withitem(context_expr=ast.parse('self._worker_delivery_scope()', mode='eval').body)], body=[attempt.body[0]])
        changed = dict(self.trees, **{path: ast.fix_missing_locations(tree)})
        self.assertIn(((path, 'MessagingStore.tick', 'context', '_worker_delivery_scope', 8), 'unlisted'), census_failures(changed))

    def test_authorize_mod_claim_has_only_the_final_poll_caller(self):
        expected = [('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.poll')]
        self.assertEqual(mod_claim_callers(self.trees), expected)
        changed = dict(self.trees, **{'duplum/src/duplum/fictional.py': ast.parse(
            'def extra(bridge):\n    return bridge.authorize_mod_claim_in_transaction\n')})
        self.assertNotEqual(mod_claim_callers(changed), expected)

    def test_provider_crossings_and_startup_limit_are_explicit(self):
        path = 'duplum/src/duplum/antigravity_delivery.py'
        crossings = [(path, 'Messages.poll', 'lock', 'self.store.lock', 1),
                     (path, 'Messages.capture', 'lock', 'self.store.lock', 1)]
        crossings.extend((path, 'Messages.tick', 'lock', 'self.store.lock', index)
                         for index in (1, 2, 3))
        self.assertEqual([HOLDERS[key][0] for key in crossings], ['ordered in 4d2'] * 5)
        handler = next(node for node in self.trees[path].body
                       if isinstance(node, ast.FunctionDef) and node.name == 'handle_http')
        self.assertEqual(sum(isinstance(node, ast.Call) and name(node.func) == 'service.poll'
                             for node in ast.walk(handler)), 1)
        codex = [key[1:] for key in HOLDERS if key[0] == 'duplum/src/duplum/codex_delivery.py']
        self.assertEqual(codex, [('CodexDelivery._previous_codex_envelope', 'lock', 'self.store.lock', 1)])
        self.assertEqual(HOLDERS[('duplum/src/duplum/codex_delivery.py',) + codex[0]][0],
                         'one-side, needs no H')
        # Construction runs before producers can reach the store. It is not an
        # accepted two-file writer and must not be presented as a live region.
        self.assertEqual(set(CONSTRUCTION_EXEMPTIONS),
                         {('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.__init__')})
        self.assertEqual(CONSTRUCTION_EXEMPTIONS[
            'duplum/src/duplum/claude_delivery.py', 'ClaudeMod.__init__'],
            ('open: 8', 'Build 8 binds construction/startup request put and progress after builds 6/7; no live split writer is qualified here.'))
        claude = self.trees['duplum/src/duplum/claude_delivery.py']
        adapter = next(node for node in claude.body if isinstance(node, ast.ClassDef) and node.name == 'ClaudeMod')
        constructor = next(node for node in adapter.body
                           if isinstance(node, ast.FunctionDef) and node.name == '__init__')
        self.assertEqual(sum(isinstance(node, ast.Call) and name(node.func) == 'self.put'
                             for node in ast.walk(constructor)), 1)

    def test_antigravity_writer_has_only_its_exact_ordered_callers_and_original_body(self):
        self.assertEqual(antigravity_writer_failures(self.trees), [])
        self.assertEqual(len(QUALIFIED_4D2_HOLDERS), 19)
        self.assertEqual({key for key, (status, _) in HOLDERS.items() if status == 'ordered in 4d2'},
                         QUALIFIED_4D2_HOLDERS)
        self.assertEqual(HOLDERS[(AG_PATH, 'Messages.__init__', 'context', 'writer', 1)][0], 'open: 8')
        for owner in ('configuration', 'status'):
            self.assertEqual(HOLDERS[(AG_PATH, 'Messages.' + owner, 'lock', 'self.store.lock', 1)][0],
                             'one-side, needs no H')
        source = ast.unparse(self.trees[AG_PATH])
        changes = (
            source + '\ndef extra(store):\n    with writer(store):\n        pass\n',
            source.replace('with self._delivery_scope(), writer(self.store)', 'with writer(self.store)', 1),
            source.replace('schema(store)\n        yield proof', 'yield proof\n        schema(store)', 1),
        )
        for changed in changes:
            with self.subTest(change=changes.index(changed)):
                trees = dict(self.trees, **{AG_PATH: ast.parse(changed)})
                self.assertTrue(antigravity_writer_failures(trees))


if __name__ == '__main__':
    unittest.main()
