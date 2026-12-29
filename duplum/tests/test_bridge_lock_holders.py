"""Checked open-parent census, not runtime isolation or general flow analysis.

The map names every bridge lock/transaction entrance found by the bounded AST
check. Simple local and attribute aliases are followed. Cache, filesystem and
resource locks are distinguished from delivery-connection locks. An unlisted entrance fails;
open entries remain explicit until their owning later cut qualifies them.
"""
import ast
from collections import Counter
from pathlib import Path
import unittest


PACKAGE = Path(__file__).resolve().parents[1]
ROOT = PACKAGE.parent
STATUSES = frozenset({'ordered in 4c1', 'ordered in 4c2', 'one-side, needs no H',
                      'open: 4d', 'open: 5b', 'open: later'})
LOCKS = frozenset({'self.store.lock', 'store.lock', 'ledger.lock',
                   'self.ledger.lock', 'self.lock', 'lock', 'views.bridge.lock', 'views.host.lock'})
CONNECTIONS = frozenset({'db', 'conn', 'connection', 'self.db', 'self.conn',
                         'self.connection', 'store.db', 'self.store.db',
                         'ledger.db', 'self.ledger.db'})
CONTEXTS = frozenset({'transaction', '_transaction', 'claude_connection_context',
                      'reply_tick_context', 'writer', '_crossing_scope', '_delivery_scope'})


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


def holder_sites(tree, path):
    """Return stable owner/kind/expression entries; line numbers are diagnostic."""
    sites = []

    def visit(scope, owner, inherited):
        aliases = dict(inherited)
        nodes, nested = [], []

        def collect(node):
            for child in ast.iter_child_nodes(node):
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

        def kind(value):
            text = resolved(value)
            if text in LOCKS or text.endswith(('.bridge.lock', '.bridge_host.lock')):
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
                       for node in ast.walk(value) if isinstance(node, (ast.Name, ast.Attribute)))

        for node in nodes:
            if isinstance(node, (ast.With, ast.AsyncWith)):
                for item in node.items:
                    values = ([item.context_expr.body, item.context_expr.orelse]
                              if isinstance(item.context_expr, ast.IfExp) else [item.context_expr])
                    for value in values:
                        found = kind(value)
                        if found and (path.startswith('duplum/src/') or
                                      selected_bridge(value) or
                                      found[1] in ('_crossing_scope', '_delivery_scope')):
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
    return sorted(sites)


# Keys are (path, owner, kind, expression, occurrence within that owner/kind).
# Each value is (status, reason).
# The reasons describe current authority, not permission to activate split mode.
HOLDERS = {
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
        ('open: later', 'Construction owns exclusion; request-writer and claim-schema binding are not split-qualified.'),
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
        ('open: later', 'Current command-line shared-file writer; split online/offline enrollment policy is not activated.'),
    ('duplum/src/duplum/cli/watch_peer.py', 'main', 'context', 'transaction', 1):
        ('open: later', 'Current command-line shared-file writer; split online/offline enrollment policy is not activated.'),
    ('duplum/src/duplum/cli/watch_peer.py', 'main', 'context', 'transaction', 2):
        ('open: later', 'Current command-line shared-file writer; split online/offline enrollment policy is not activated.'),
    ('duplum/src/duplum/cli/watch_peer.py', 'main', 'context', 'transaction', 3):
        ('open: later', 'Current command-line shared-file writer; split online/offline enrollment policy is not activated.'),
    ('duplum/src/duplum/cli/watch_peer.py', 'main', 'context', 'transaction', 4):
        ('open: later', 'Current command-line shared-file writer; split online/offline enrollment policy is not activated.'),
    ('duplum/src/duplum/codex_delivery.py', 'CodexDelivery._previous_codex_envelope', 'lock', 'self.store.lock', 1):
        ('one-side, needs no H', 'Only exact immutable admission/execution reads; transcript preflight and I/O stay outside this lock.'),
    ('duplum/src/duplum/move_preflight.py', 'inspection_window', 'lock', 'lock', 1):
        ('one-side, needs no H', 'Read-only inspection evidence under the registered caller lock; no delivery write or callback.'),
    ('duplum/src/duplum/namespace.py', 'Namespace.backfill', 'lock', 'self.lock', 1):
        ('open: later', 'Shared native namespace today; physical rebind, idle-host gate and epoch accounting remain later.'),
    ('duplum/src/duplum/namespace.py', 'Namespace.delivery_membership', 'lock', 'self.lock', 1):
        ('one-side, needs no H', 'Fixed bridge namespace/membership read on its already-bound connection.'),
    ('duplum/src/duplum/namespace.py', 'Namespace.foreign_class', 'lock', 'self.lock', 1):
        ('one-side, needs no H', 'Fixed bridge namespace/membership read on its already-bound connection.'),
    ('duplum/src/duplum/namespace.py', 'Namespace.lookup', 'lock', 'self.lock', 1):
        ('open: later', 'Shared native namespace today; physical rebind, idle-host gate and epoch accounting remain later.'),
    ('duplum/src/duplum/namespace.py', 'Namespace.reserve', 'lock', 'self.lock', 1):
        ('open: later', 'Shared native namespace today; physical rebind, idle-host gate and epoch accounting remain later.'),
    ('duplum/src/duplum/owner_api.py', '_automatic_retire', 'context', 'transaction', 1):
        ('open: 4d', 'Owner selection, waiting/release or opener ancestor still needs its H-before-D caller closure.'),
    ('duplum/src/duplum/owner_api.py', 'dismiss_waiting', 'context', 'transaction', 1):
        ('open: 4d', 'Owner selection, waiting/release or opener ancestor still needs its H-before-D caller closure.'),
    ('duplum/src/duplum/owner_api.py', 'enable_antigravity', 'context', 'writer', 1):
        ('open: later', 'Installer caller supplies the request writer; split start/binding is not activated.'),
    ('duplum/src/duplum/owner_api.py', 'held_acceptance', 'lock', 'store.lock', 1):
        ('ordered in 4c2', 'R10-R12: direct entrance takes H before its existing D read lock; inherited 4d parents remain open.'),
    ('duplum/src/duplum/owner_api.py', 'held_state', 'lock', 'store.lock', 1):
        ('open: 4d', 'Owner selection, waiting/release or opener ancestor still needs its H-before-D caller closure.'),
    ('duplum/src/duplum/owner_api.py', 'inspect', 'lock', 'store.lock', 1):
        ('open: 4d', 'Owner selection, waiting/release or opener ancestor still needs its H-before-D caller closure.'),
    ('duplum/src/duplum/owner_api.py', 'record', 'lock', 'store.lock', 1):
        ('ordered in 4c2', 'R10-R12: direct entrance takes H before its existing D read lock; inherited 4d parents remain open.'),
    ('duplum/src/duplum/owner_api.py', 'record_opened', 'context', 'transaction', 1):
        ('open: 4d', 'Owner selection, waiting/release or opener ancestor still needs its H-before-D caller closure.'),
    ('duplum/src/duplum/owner_api.py', 'release_due', 'context', 'transaction', 1):
        ('open: 4d', 'Owner selection, waiting/release or opener ancestor still needs its H-before-D caller closure.'),
    ('duplum/src/duplum/owner_api.py', 'release_due', 'lock', 'store.lock', 1):
        ('open: 4d', 'Owner selection, waiting/release or opener ancestor still needs its H-before-D caller closure.'),
    ('duplum/src/duplum/owner_api.py', 'release_eligible', 'lock', 'store.lock', 1):
        ('ordered in 4c2', 'R10-R12: direct entrance takes H before its existing D read lock; inherited 4d parents remain open.'),
    ('duplum/src/duplum/owner_api.py', 'retire', 'context', 'transaction', 1):
        ('open: 4d', 'Owner selection, waiting/release or opener ancestor still needs its H-before-D caller closure.'),
    ('duplum/src/duplum/owner_api.py', 'waiting_items', 'lock', 'store.lock', 1):
        ('open: 4d', 'Owner selection, waiting/release or opener ancestor still needs its H-before-D caller closure.'),
    ('duplum/src/duplum/owner_api.py', 'waiting_state', 'lock', 'store.lock', 1):
        ('open: 4d', 'Owner selection, waiting/release or opener ancestor still needs its H-before-D caller closure.'),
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
        ('open: later', 'Offline/current shared-file entry; split startup and exclusive-opener policy remain later.'),
    ('duplum/src/duplum/peer_bridge.py', 'enroll', 'context', 'transaction', 1):
        ('open: later', 'Offline/current shared-file entry; split startup and exclusive-opener policy remain later.'),
    ('duplum/src/duplum/peer_bridge.py', 'initialize_service', 'context', 'transaction', 1):
        ('open: later', 'Offline/current shared-file entry; split startup and exclusive-opener policy remain later.'),
    ('duplum/src/duplum/peer_bridge.py', 'transaction', 'acquire', 'lock', 1):
        ('one-side, needs no H', 'Bridge schema/authentication/nonce/lifecycle facts only; any native preflight stays outside this region.'),
    ('duplum/src/duplum/peer_bridge.py', 'update_endpoint', 'context', 'transaction', 1):
        ('open: later', 'Offline/current shared-file entry; split startup and exclusive-opener policy remain later.'),
    ('duplum/src/duplum/peer_bridge.py', 'update_service_policy', 'context', 'transaction', 1):
        ('open: later', 'Offline/current shared-file entry; split startup and exclusive-opener policy remain later.'),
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
}

CONSTRUCTION_EXEMPTIONS = {
    ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.__init__'):
        ('open: later', 'Construction/startup exclusion; request put/progress binding remains later.'),
}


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


def split_constructors(tree):
    aliases = {'StorageViews'}
    modules = {'storage_views'}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            if node.module == 'duplum.storage_views':
                aliases.update(alias.asname or alias.name for alias in node.names if alias.name == 'StorageViews')
            elif node.module == 'duplum':
                modules.update(alias.asname or alias.name for alias in node.names if alias.name == 'storage_views')
        elif isinstance(node, ast.Import):
            modules.update(alias.asname or alias.name for alias in node.names if alias.name == 'duplum.storage_views')
    failures = []
    def is_class(value):
        return value in aliases or any(value == module + '.StorageViews' for module in modules)

    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr == 'split':
            base = name(node.value)
            if is_class(base):
                failures.append(node.lineno)
        elif isinstance(node, ast.Call) and is_class(name(node.func)):
            if (node.args and isinstance(node.args[0], ast.Constant) and node.args[0].value == 'split'
                    or any(keyword.arg == 'mode' and isinstance(keyword.value, ast.Constant)
                           and keyword.value.value == 'split' for keyword in node.keywords)):
                failures.append(node.lineno)
        elif (isinstance(node, ast.Call) and name(node.func) in ('getattr', 'hasattr')
              and len(node.args) >= 2 and isinstance(node.args[1], ast.Constant)
              and node.args[1].value == 'split' and is_class(name(node.args[0]))):
            failures.append(node.lineno)
    return failures


def mod_claim_callers(trees):
    result = []
    def visit(node, path, owner=''):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            owner = owner + '.' + node.name if owner else node.name
        if ((isinstance(node, ast.Attribute) and node.attr == 'authorize_mod_claim_in_transaction')
                or (isinstance(node, ast.ImportFrom) and any(
                    alias.name == 'authorize_mod_claim_in_transaction' for alias in node.names))
                or (isinstance(node, ast.Call) and name(node.func) in ('getattr', 'hasattr')
                    and len(node.args) >= 2 and isinstance(node.args[1], ast.Constant)
                    and node.args[1].value == 'authorize_mod_claim_in_transaction')
                or (isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant)
                    and node.slice.value == 'authorize_mod_claim_in_transaction')):
            result.append((path, owner))
        for child in ast.iter_child_nodes(node):
            visit(child, path, owner)
    for path, tree in trees.items():
        visit(tree, path)
    return result


class BridgeLockHolderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.host_source_present = (ROOT / 'src').is_dir()
        cls.trees = {path: ast.parse(source) for path, source in product_sources()}

    def test_every_bridge_lock_and_context_holder_is_classified(self):
        self.assertEqual(census_failures(self.trees, expected_holders(self.host_source_present)), [])
        for status, reason in HOLDERS.values():
            self.assertIn(status, STATUSES)
            self.assertTrue(reason)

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

    def test_product_code_cannot_construct_or_capture_split_views(self):
        self.assertEqual([(path, line) for path, tree in self.trees.items()
                          for line in split_constructors(tree)], [])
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
        self.assertEqual([HOLDERS[key][0] for key in crossings], ['open: 4d'] * 5)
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
            ('open: later', 'Construction/startup exclusion; request put/progress binding remains later.'))
        claude = self.trees['duplum/src/duplum/claude_delivery.py']
        adapter = next(node for node in claude.body if isinstance(node, ast.ClassDef) and node.name == 'ClaudeMod')
        constructor = next(node for node in adapter.body
                           if isinstance(node, ast.FunctionDef) and node.name == '__init__')
        self.assertEqual(sum(isinstance(node, ast.Call) and name(node.func) == 'self.put'
                             for node in ast.walk(constructor)), 1)


if __name__ == '__main__':
    unittest.main()
