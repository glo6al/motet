"""Pin qualified entrances and the still-open producer ancestry.

This is a bounded source regression check, not Python flow analysis or a claim
that independent persistence or full owner-client routing is qualified.
"""
import ast
import copy
from collections import Counter
from pathlib import Path
import unittest
from unittest.mock import patch


PACKAGE = Path(__file__).resolve().parents[1]
PEER = 'peer_bridge.py'
OWNER = 'owner_api.py'
PROGRESS = 'peer_progress.py'
CLAUDE = 'claude_delivery.py'
ALONE = 'alone.py'
ANTIGRAVITY = 'antigravity_delivery.py'
SPLIT_REQUESTS = 'split_requests.py'

# The index counts existing D regions in source order, not H context items.
ENTRANCES = {
    (PEER, 'PeerBridge.rpc', 2): ('self.store.reservation.host_scope()', 'self.store.lock'),
    (PEER, 'PeerBridge.rpc', 3): ('self.store.reservation.host_scope()', 'self.store.lock'),
    (PEER, 'PeerBridge.send', 1): ('self.store.reservation.host_scope()', 'self.store.lock'),
    (PEER, 'PeerBridge.send', 2): ('self.store.reservation.host_scope()', 'transaction(db, self.store.lock)'),
    (PEER, 'PeerBridge.send', 3): ('self.store.reservation.host_scope()', 'self.store.lock'),
    (PEER, 'SharedBridge.rpc', 2): ('self.store.reservation.host_scope()', 'self.store.lock'),
    (PEER, 'SharedBridge.rpc', 3): ('self.store.reservation.host_scope()', 'self.store.lock'),
    (PEER, 'SharedBridge.send', 1): ('self.store.reservation.host_scope()', 'self.store.lock'),
    (PEER, 'SharedBridge.send', 4): ('self.store.reservation.host_scope()', 'transaction(self.store.db, self.store.lock)'),
    (OWNER, 'record', 1): ('store.reservation.host_scope()', 'store.lock'),
    (OWNER, 'held_acceptance', 1): ('store.reservation.host_scope()', 'store.lock'),
    (OWNER, 'release_eligible', 1): ('store.reservation.host_scope()', 'store.lock'),
    (PROGRESS, '_store_observation', 1): ('store.reservation.host_scope()', 'store.lock'),
    (OWNER, 'inspect', 1): ('store.reservation.host_scope()', 'store.lock'),
    (OWNER, 'held_state', 1): ('store.reservation.host_scope()', 'store.lock'),
    (OWNER, 'retire', 1): ('store.reservation.host_scope()', 'peer_bridge.transaction(store.db, store.lock)'),
    (OWNER, 'waiting_state', 1): ('store.reservation.host_scope()', 'store.lock'),
    (OWNER, 'waiting_items', 1): ('store.reservation.host_scope()', 'store.lock'),
    (OWNER, 'record_opened', 1): ('store.reservation.host_scope()', 'peer_bridge.transaction(store.db)'),
    (OWNER, 'dismiss_waiting', 1): ('store.reservation.host_scope()', 'peer_bridge.transaction(store.db, store.lock)'),
    (OWNER, 'release_due', 1): ('store.reservation.host_scope()', 'store.lock'),
    (OWNER, 'release_due', 2): ('store.reservation.host_scope()', 'peer_bridge.transaction(store.db, store.lock)'),
    (OWNER, '_automatic_retire', 1): ('store.reservation.host_scope()', 'peer_bridge.transaction(store.db, store.lock)'),
}

HOST_ENTRANCES = {
    ('peer_admin_host.py', 'open_waiting', 1): ('_crossing_scope(store._storage_views)', 'store.lock'),
}

ANTIGRAVITY_ENTRANCES = {
    ('Messages.poll', 1): ('self._delivery_scope()', 'self.store.lock'),
    ('Messages.poll', 2): ('self._delivery_scope()', 'writer(self.store)'),
    ('Messages.report', 1): ('self._delivery_scope()', 'writer(self.store)'),
    ('Messages.capture', 1): ('self._delivery_scope()', 'self.store.lock'),
    ('Messages.tick', 1): ('self._delivery_scope()', 'self.store.lock'),
    ('Messages.tick', 2): ('self._delivery_scope()', 'self.store.lock'),
    ('Messages.tick', 3): ('self._delivery_scope()', 'self.store.lock'),
}
HOST_4D2_PARENTS = {
    ('attachments_claude_service.py', 'ClaudeAttachmentService._current'):
        '4d2: H stays outside the native fence; D is added only for the following enrollment read. Native guard binding remains 6-9.',
    ('attachments_claude_service.py', 'ClaudeAttachmentService._refuse_blocked_send'):
        '4d2: ordered lifecycle snapshot finishes before the separate attachment transaction; no independent D write is activated.',
}

# These shared policy/producer helpers do not repair inherited D-only parents
# by first acquiring H beneath D. Their outer authority remains a named task.
CLOSED_OWNER_SCOPES = {
    (OWNER, 'inspect'): '4d1 O/OP component; 5a1 named local core routes use the lifetime endpoint, while native H capabilities and physical persistence remain explicit 5b/8.',
    (OWNER, 'held_state'): '4d1 O/OP component; 5a1 named local core routes use the lifetime endpoint, while native H capabilities and physical persistence remain explicit 5b/8.',
    (OWNER, 'retire'): '4d1 O/OP component; 5a1 named local core routes use the lifetime endpoint, while native H capabilities and physical persistence remain explicit 5b/8.',
    (OWNER, 'waiting_state'): '4d1 O/OP component; 5a1 named local core routes use the lifetime endpoint, while native H capabilities and physical persistence remain explicit 5b/8.',
    (OWNER, 'waiting_items'): '4d1 O/OP component; 5a1 named local core routes use the lifetime endpoint, while native H capabilities and physical persistence remain explicit 5b/8.',
    (OWNER, 'prepare_open'): '4d1 O/OP component; 5a1 named local core routes use the lifetime endpoint, while native H capabilities and physical persistence remain explicit 5b/8.',
    (OWNER, 'dismiss_waiting'): '4d1 O/OP component; 5a1 named local core routes use the lifetime endpoint, while native H capabilities and physical persistence remain explicit 5b/8.',
    (OWNER, 'release_due'): '4d1 O/OP component; 5a1 named local core routes use the lifetime endpoint, while native H capabilities and physical persistence remain explicit 5b/8.',
    (OWNER, '_automatic_retire'): '4d1 O/OP component; 5a1 named local core routes use the lifetime endpoint, while native H capabilities and physical persistence remain explicit 5b/8.',
    (OWNER, '_automatic_retire_in_transaction'): '4d1 O/OP component; 5a1 named local core routes use the lifetime endpoint, while native H capabilities and physical persistence remain explicit 5b/8.',
    (OWNER, '_selection'): '4d1 O/OP component; 5a1 named local core routes use the lifetime endpoint, while native H capabilities and physical persistence remain explicit 5b/8.',
    (OWNER, '_held_item'): '4d1 O/OP component; 5a1 named local core routes use the lifetime endpoint, while native H capabilities and physical persistence remain explicit 5b/8.',
    (OWNER, '_waiting'): '4d1 O/OP component; 5a1 named local core routes use the lifetime endpoint, while native H capabilities and physical persistence remain explicit 5b/8.',
    (OWNER, '_waiting_item'): '4d1 O/OP component; 5a1 named local core routes use the lifetime endpoint, while native H capabilities and physical persistence remain explicit 5b/8.',
}

# These helpers inherit their caller's already-qualified region. A new local
# caller is refused even if it has the same spelling as a public wrapper.
INHERITED_CALLERS = {
    '_held_item': Counter({'held_state': 1}),
    '_waiting': Counter({'held_state': 1, 'waiting_state': 1, 'waiting_items': 1, '_waiting_item': 1}),
    '_waiting_item': Counter({'prepare_open': 1, 'dismiss_waiting': 1}),
    '_automatic_retire_in_transaction': Counter({'_automatic_retire': 1}),
}


QUALIFIED_MAINTENANCE = {(CLAUDE, 'ClaudeMod.maintain'): '5b2: exact worker/readiness parents own one D transaction; shared behavior is unchanged.'}

OPEN_PARENTS = {
    (CLAUDE, 'ClaudeMod.__init__'): 'later: constructor normalization remains under startup exclusion.',
    (ALONE, 'AloneStore._write_request'): 'shared proof only: no independent host view is activated.',
}

HOST_CLOSED_PARENTS = {
    ('officer_messaging.py', '_Requests.save'): '5a lifetime request service; 5b2 committed split save owns D, while the preparing 5b4 participant joins only its current-thread H-before-D writer; AG activation is qualified separately; shared saves are unchanged.',
    ('officer_messaging.py', 'MessagingStore._save'): '5a lifetime request service; 5b2 committed D save still precedes history; preparing 5b4 commit=False requires the exact active thread/store writer and saved result; shared commits are unchanged.',
    ('officer_messaging.py', 'MessagingStore._write_request'): '5a host service boundary; 5b2 shared/native host writer only, with every split delivery save bypassing this path.',
    ('peer_admin_host.py', 'open_waiting'): '4d1 component; 5a1 routes the exact named core calls and Open through the lifetime endpoint; native verification remains explicitly H-owned and persistence stays 5b.',
    ('peer_admin_host.py', 'held'): '4d1 component; 5a1 routes the exact named core calls and Open through the lifetime endpoint; native verification remains explicitly H-owned and persistence stays 5b.',
    ('peer_admin_host.py', 'waiting'): '4d1 component; 5a1 routes the exact named core calls and Open through the lifetime endpoint; native verification remains explicitly H-owned and persistence stays 5b.',
    ('peer_admin_host.py', 'release_overdue'): '4d1 component; 5a1 routes the exact named core calls and Open through the lifetime endpoint; native verification remains explicitly H-owned and persistence stays 5b.',
    ('peer_admin_host.py', 'handle_http'): '4d1 component; 5a1 routes the exact named core calls and Open through the lifetime endpoint; native verification remains explicitly H-owned and persistence stays 5b.',
    ('officer_messaging.py', '_Requests.writer'): '5a declared request writer; preparing 5b4 adds the exact H guard then nested D owned boundary, while the shared suffix remains unchanged; AG activation is qualified separately.',
}


# Exact migrated local-page operations, including the approved Open receiver
# change. Native verification stays H-owned; 5b persistence is not closed.
HOST_CLIENT_ROUTES = {
    ('peer_admin_host.py', 'held', 'admin.held_state'): ('store.bridge_host', 'data'),
    ('peer_admin_host.py', 'waiting', 'admin.waiting_state'): ('store.bridge_host', 'data'),
    ('peer_admin_host.py', 'release_overdue', 'admin.release_due'): ('store.bridge_host', 'store._owner_release_clock', 'now'),
    ('peer_admin_host.py', 'protected_record', 'admin.record'): ('store.bridge_host', 'transport_id'),
    ('peer_admin_host.py', 'open_waiting', 'admin.prepare_open'): ('endpoint', 'data', 'verifier'),
    ('peer_admin_host.py', 'open_waiting', 'admin.verify_open'): ('endpoint', 'prepared', 'verifier'),
    ('peer_admin_host.py', 'open_waiting', 'admin.record_opened'): ('endpoint', 'prepared'),
}


HOST_OPEN_PARENTS = {
    ('officer_messaging.py', 'MessagingStore.__init__'): 'later: startup retained-row normalization remains under construction exclusion.',
}

# These are exact component qualifications; full host routes still belong to 5a
# and physical shared-file saves/deletes still belong to 5b.
WORKER_ENTRANCES = {
    ('officer_messaging.py', 'MessagingStore._worker_current', 1): ('self._worker_delivery_scope()', 'self.lock'),
    ('officer_messaging.py', 'MessagingStore.tick', 1): ('self._worker_delivery_scope()',),
    ('officer_messaging.py', 'MessagingStore.tick', 2): ('self._worker_delivery_scope()', 'self.lock'),
    ('officer_messaging.py', 'MessagingStore.tick', 3): ('self._worker_delivery_scope()', 'self.lock'),
    ('officer_messaging.py', 'MessagingStore.tick', 4): ('self._worker_delivery_scope()', 'self.lock'),
    ('officer_messaging.py', 'MessagingStore.tick', 5): ('self._worker_delivery_scope()', 'self.lock'),
    ('officer_messaging.py', 'MessagingStore.tick', 6): ('self._worker_delivery_scope()', 'self.lock'),
    ('officer_messaging.py', 'MessagingStore.tick', 7): ('self._worker_delivery_scope()', 'self.lock'),
    ('officer_messaging.py', 'MessagingStore.submit', 1): ('self._worker_delivery_scope()',),
    ('officer_messaging.py', 'MessagingStore._unavailable_reason', 1): ('self._worker_delivery_scope()',),
    ('officer_messaging.py', 'MessagingStore._reconcile_fulfillments', 1): ('self._worker_delivery_scope()',),
    ('officer_messaging.py', 'MessagingStore._reconcile_fulfillments', 2): ('self._worker_delivery_scope()',),
    ('officer_wake.py', 'tick', 1): ('store._worker_delivery_scope()', 'store.lock'),
    ('officer_wake.py', 'tick', 2): ('store._worker_delivery_scope()', '_writer(store)'),
    ('officer_wake.py', 'tick', 3): ('store._worker_delivery_scope()', 'store.lock'),
    ('server.py', 'shared_directory_snapshot', 1): ('store._worker_delivery_scope()', 'store.lock', 'store.db'),
}
HOST_WORKER_PARENTS = {
    ('officer_messaging.py', 'MessagingStore.tick'): '4d3: six original H-first windows plus the 5c1 flagged fulfilment prefix; detached provider calls remain outside them, split persistence is qualified in 5b2; shared paths remain exact.',
    ('officer_messaging.py', 'MessagingStore._worker_current'): '4d3: exact current-row observation window; split current-body routing is qualified in 5b2.',
    ('officer_messaging.py', 'MessagingStore.submit'): '4d3: only the prune expression is crossed; owner client routing remains 5a and native preparation stays outside D.',
    ('officer_messaging.py', 'MessagingStore.snapshot'): '4d3: its original H scope reaches the single crossed setup read; full snapshot client routing remains 5a.',
    ('officer_messaging.py', 'MessagingStore._unavailable_reason'): '4d3: exact setup read only, inherited H from snapshot; client routing remains 5a.',
    ('officer_messaging.py', 'MessagingStore.submit_control'): '4d3 shared regions unchanged; 5c1 qualifies control reservation before H writer, with captured fulfilment facts before the existing final H transaction.',
    ('officer_messaging.py', 'MessagingStore._reconcile_fulfillments'): '4d3 shared observations unchanged; 5c1 qualifies existing-delivery membership before H writer; detached transcript parsing and commit ownership stay unchanged.',
    ('officer_wake.py', '_candidate'): '4d3: exact three tick callers inherit their entered scope; owner client routing stays 5a.',
    ('officer_wake.py', '_ready'): '4d3: exact two tick callers retain the existing bounded readiness interval; client routing stays 5a.',
    ('officer_wake.py', 'tick'): '4d3: exact three snapshot/reservation/proof regions; journal remains host-owned.',
    ('server.py', 'shared_directory_snapshot'): '4d3: exact maintenance/readiness scope; split enrollment reads use the declared D operation in 5b2.',
}




# 5b3 retains the shared-only legacy helpers and qualifies this exact split
# parent chain. The H cleanup consumes captured facts, never a D callback.
RETENTION_HOST_PARENTS = {
    'MessagingStore._prune': '5b3: explicit split route precedes the byte-identical shared-only remainder.',
    'MessagingStore._prune_split': '5b3: H then D; owned D prune commits before namespace/presence facts and the separate H-only sweep.',
    'MessagingStore._prune_split_host': '5b3: sole ordered parent supplies absence, expiry and protected-ID facts before this H writer.',
    'MessagingStore._prune_split_host.cleanup': '5b3: H-only legacy/unsent bytes and fulfilments under both canonical protected-column checks.',
    'MessagingStore._prune_rows': '5b3: exact shared-only helper; no split request storage or independent commit is routed here.',
    'MessagingStore._hold_pruned_codex': '5b3: exact shared-only lifecycle helper; split holds run inside the D retention participant.',
}
RETENTION_HOST_CALLERS = {
    '_prune_split': Counter({'MessagingStore._prune': 1}),
    '_prune_split_host': Counter({'MessagingStore._prune_split': 1}),
    '_prune_rows': Counter({'MessagingStore._prune': 2}),
    '_hold_pruned_codex': Counter({'MessagingStore._prune_rows': 1}),
}
RETENTION_D_CALLERS = {
    'prune_in': Counter({'SplitRequestStore.prune': 1}),
    '_retention_expired': Counter({'SplitRequestStore.prune': 1}),
    '_retention_one': Counter({'SplitRequestStore.prune_in': 1, 'SplitRequestStore._retention_expired': 1}),
    '_retention_shared_one': Counter({'SplitRequestStore.prune_in': 2, 'SplitRequestStore._retention_expired': 1}),
    '_retention_after_delete': Counter({'SplitRequestStore.prune_in': 1}),
    '_retention_holds': Counter({'SplitRequestStore.prune_in': 1}),
}

# This is a qualified participant capability, not AG activation or a new route.
PREPARING_SAVE_PARTICIPANTS = {
    ('officer_messaging.py', 'MessagingStore._save', 'self._split_requests.write_in'): 1,
}


def functions(tree):
    result = {}
    def visit(node, owner=''):
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            owner = owner + '.' + node.name if owner else node.name
            if not isinstance(node, ast.ClassDef):
                result[owner] = node
        for child in ast.iter_child_nodes(node):
            visit(child, owner)
    visit(tree)
    return result


def call_name(node):
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = call_name(node.value)
        return base + '.' + node.attr if base else ''
    return ''


def calls(node):
    return [call_name(part.func) for part in ast.walk(node) if isinstance(part, ast.Call)]


def inherited_call_count(node, callee):
    """Count bare names and qualified final names conservatively.

    A receiver ending in the private helper name is counted without proving its
    identity, so an unrelated same-named method is conservatively refused too.
    Aliases that rename the helper, reflection and runtime flow are not followed.
    """
    return sum(name.rsplit('.', 1)[-1] == callee for name in calls(node))


def regions(node):
    def delivery(item):
        value = item.context_expr
        return (isinstance(value, ast.Attribute) and call_name(value) in ('store.lock', 'self.store.lock')
                or isinstance(value, ast.Call) and call_name(value.func).rsplit('.', 1)[-1] == 'transaction')
    return sorted((part for part in ast.walk(node)
                   if isinstance(part, ast.With) and any(delivery(item) for item in part.items)),
                  key=lambda part: part.lineno)


class CrossingAncestryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.scopes = {name: functions(ast.parse((PACKAGE / 'src' / 'duplum' / name).read_text(encoding='utf-8')))
                      for name in (PEER, OWNER, PROGRESS, CLAUDE, ALONE, ANTIGRAVITY, SPLIT_REQUESTS)}
        host = PACKAGE.parent / 'src'
        cls.host_scopes = ({path: functions(ast.parse((host / path).read_text(encoding='utf-8')))
                            for path in sorted({path for path, _ in HOST_OPEN_PARENTS} | {path for path, _ in HOST_CLOSED_PARENTS} | {path for path, _ in HOST_4D2_PARENTS} | {path for path, _ in HOST_WORKER_PARENTS} | {path for path, _, _ in HOST_ENTRANCES})}
                           if host.is_dir() else None)

    def test_preparing_save_participant_has_its_exact_guarded_host_parent(self):
        self.assertEqual(PREPARING_SAVE_PARTICIPANTS, {
            ('officer_messaging.py', 'MessagingStore._save', 'self._split_requests.write_in'): 1})
        if self.host_scopes is None: return
        scopes = self.host_scopes['officer_messaging.py']
        found = Counter({owner: calls(node).count('self._split_requests.write_in')
                         for owner, node in scopes.items()})
        self.assertEqual(+found, Counter({'MessagingStore._save': 1}))
        node = scopes['MessagingStore._save']
        expected = ast.parse("not commit and self._storage_views.mode == 'split'", mode='eval').body
        self.assertIsInstance(node.body[0], ast.If)
        self.assertEqual(ast.dump(node.body[0].test), ast.dump(expected))
        self.assertEqual(calls(node.body[0]).count('self._split_requests.write_in'), 1)

    def test_retention_helpers_inherit_only_their_exact_owned_parents(self):
        self.assertEqual(set(RETENTION_HOST_PARENTS), {
            'MessagingStore._prune', 'MessagingStore._prune_split', 'MessagingStore._prune_split_host',
            'MessagingStore._prune_split_host.cleanup', 'MessagingStore._prune_rows',
            'MessagingStore._hold_pruned_codex'})
        def assert_callers(scopes, expected, *, local=False):
            counted = {owner: Counter(calls(function) if local else
                                     (name.rsplit('.', 1)[-1] for name in calls(function)))
                       for owner, function in scopes.items()}
            for callee, wanted in expected.items():
                key = 'self.' + callee if local else callee
                found = Counter({owner: counts[key] for owner, counts in counted.items()})
                self.assertEqual(+found, wanted, callee)
        if self.host_scopes is not None:
            scopes = self.host_scopes['officer_messaging.py']
            for owner, reason in RETENTION_HOST_PARENTS.items():
                self.assertIn(owner, scopes)
                self.assertIn('5b3', reason)
            assert_callers(scopes, RETENTION_HOST_CALLERS)
            changed = dict(scopes, fictional=ast.parse('def fictional(store, rows, now): return store._prune_split(rows, now)').body[0])
            with self.assertRaises(AssertionError):
                assert_callers(changed, RETENTION_HOST_CALLERS)
        assert_callers(self.scopes[SPLIT_REQUESTS], RETENTION_D_CALLERS, local=True)
        changed = dict(self.scopes[SPLIT_REQUESTS], fictional=ast.parse('def fictional(self, rows, now): return self.prune_in(rows, now)').body[0])
        with self.assertRaises(AssertionError):
            assert_callers(changed, RETENTION_D_CALLERS, local=True)

    def test_all_twenty_three_entrances_precede_the_same_delivery_region(self):
        self.assertEqual(len(ENTRANCES), 23)
        expected_calls = Counter((path, owner) for path, owner, _ in ENTRANCES)
        actual_calls = Counter()
        for path in (PEER, OWNER, PROGRESS):
            for owner, function in self.scopes[path].items():
                actual_calls[path, owner] = sum(name.endswith('.reservation.host_scope') for name in calls(function))
        self.assertEqual(+actual_calls, expected_calls)
        for (path, owner, index), expected in ENTRANCES.items():
            with self.subTest(path=path, owner=owner, region=index):
                node = regions(self.scopes[path][owner])[index - 1]
                self.assertEqual(tuple(ast.unparse(item.context_expr) for item in node.items), expected)

    def test_readiness_and_credential_only_regions_gain_no_host_scope(self):
        for owner in ('PeerBridge.rpc', 'SharedBridge.rpc'):
            with self.subTest(owner=owner):
                self.assertEqual(tuple(ast.unparse(item.context_expr)
                                       for item in regions(self.scopes[PEER][owner])[0].items),
                                 ('self.store.lock',))
        sender = regions(self.scopes[PEER]['SharedBridge.send'])
        for index in (1, 2):
            with self.subTest(readiness_region=index + 1):
                self.assertEqual(tuple(ast.unparse(item.context_expr) for item in sender[index].items),
                                 ('self.store.lock',))
                self.assertIn('self.mods.readiness_cause', calls(sender[index]))

    def test_click_parent_and_closed_owner_components_keep_exact_scope_and_routing_limits(self):
        for (path, owner), reason in CLOSED_OWNER_SCOPES.items():
            self.assertIn(owner, self.scopes[path])
            self.assertIn('5a', reason)
            if not any(file == path and name == owner for file, name, _ in ENTRANCES):
                self.assertFalse(any(name.endswith('.reservation.host_scope') for name in calls(self.scopes[path][owner])))
        self.assertEqual(len(HOST_ENTRANCES), 1)
        if self.host_scopes is not None:
            for (path, owner, index), expected in HOST_ENTRANCES.items():
                statement = regions(self.host_scopes[path][owner])[index - 1]
                self.assertEqual(tuple(ast.unparse(item.context_expr) for item in statement.items), expected)
            for (path, owner), reason in HOST_CLOSED_PARENTS.items():
                self.assertIn(owner, self.host_scopes[path])
                self.assertIn('5a', reason)
                if not any(file == path and name == owner for file, name, _ in HOST_ENTRANCES):
                    self.assertFalse(any(name.endswith('.reservation.host_scope')
                                         for name in calls(self.host_scopes[path][owner])))
            self.assertEqual(set(HOST_CLIENT_ROUTES), {
                ('peer_admin_host.py', 'held', 'admin.held_state'),
                ('peer_admin_host.py', 'waiting', 'admin.waiting_state'),
                ('peer_admin_host.py', 'release_overdue', 'admin.release_due'),
                ('peer_admin_host.py', 'protected_record', 'admin.record'),
                ('peer_admin_host.py', 'open_waiting', 'admin.prepare_open'),
                ('peer_admin_host.py', 'open_waiting', 'admin.verify_open'),
                ('peer_admin_host.py', 'open_waiting', 'admin.record_opened'),
            })
            for (path, owner, callee), arguments in HOST_CLIENT_ROUTES.items():
                function = self.host_scopes[path][owner]
                actual = [tuple(ast.unparse(argument) for argument in node.args)
                          for node in ast.walk(function) if isinstance(node, ast.Call)
                          and ast.unparse(node.func) == callee]
                self.assertEqual(actual, [arguments])
            opened = self.host_scopes['peer_admin_host.py']['open_waiting']
            region = regions(opened)[0]
            self.assertEqual(sum(isinstance(node, ast.Assign) and any(call_name(target) == 'endpoint' for target in node.targets)
                                 and call_name(node.value) == 'store.bridge_host' for node in region.body), 1)
            verifier = [node for node in region.body if isinstance(node, ast.FunctionDef) and node.name == 'verifier']
            self.assertEqual(len(verifier), 1)
            self.assertEqual(calls(verifier[0]), ['admin._caught_up'])
            call = next(node for node in ast.walk(verifier[0]) if isinstance(node, ast.Call))
            self.assertEqual(tuple(ast.unparse(argument) for argument in call.args), ('store', 'row', 'name'))
            self.assertIn(('officer_wake.py', '_candidate'), HOST_WORKER_PARENTS)
            self.assertIn('4d3', HOST_WORKER_PARENTS['officer_wake.py', '_candidate'])

    def test_split_maintenance_has_one_exact_positive_qualification(self):
        self.assertEqual(set(QUALIFIED_MAINTENANCE), {(CLAUDE, 'ClaudeMod.maintain')})
        for (path, owner), reason in QUALIFIED_MAINTENANCE.items():
            self.assertIn(owner, self.scopes[path])
            self.assertIn('5b2', reason)
            self.assertNotIn((path, owner), OPEN_PARENTS)
            self.assertFalse(any(name.endswith('.reservation.host_scope') for name in calls(self.scopes[path][owner])))

    def test_open_parents_do_not_add_a_late_first_host_entrance(self):
        for (path, owner), reason in OPEN_PARENTS.items():
            with self.subTest(path=path, owner=owner):
                self.assertIn(owner, self.scopes[path])
                self.assertTrue(reason)
                self.assertFalse(any(name.endswith('.reservation.host_scope')
                                     for name in calls(self.scopes[path][owner])))
        # The record wrapper is a direct entrance, not a license to move its
        # acquisition into the selector under an unqualified caller's D lock.
        self.assertEqual(sum(name == 'record' for name in calls(self.scopes[OWNER]['_selection'])), 1)

    def test_real_record_and_progress_producers_remain_an_exact_named_set(self):
        selection = Counter()
        for owner, function in self.scopes[OWNER].items():
            selection[owner] = calls(function).count('_selection')
        self.assertEqual(+selection, Counter({'inspect': 1, '_held_item': 1, 'retire': 1,
                                              '_waiting': 1, 'release_eligible': 1,
                                              'held_acceptance': 1, '_automatic_retire_in_transaction': 1}))
        progress = Counter()
        for path in (CLAUDE, ALONE):
            for owner, function in self.scopes[path].items():
                for name in calls(function):
                    if name in ('peer_progress.ensure', 'peer_progress.observe'):
                        progress[path, owner, name] += 1
        self.assertEqual(progress, Counter({
            (CLAUDE, 'ClaudeMod.put', 'peer_progress.ensure'): 1,
            (CLAUDE, 'ClaudeMod.poll', 'peer_progress.observe'): 1,
            (CLAUDE, 'ClaudeMod.event', 'peer_progress.observe'): 2,
            (ALONE, 'AloneStore._write_request', 'peer_progress.ensure'): 1,
            (ALONE, 'AloneStore._write_request', 'peer_progress.observe'): 1,
        }))
        if self.host_scopes is not None:
            producers = Counter()
            for owner, function in self.host_scopes['officer_messaging.py'].items():
                for name in calls(function):
                    if name in ('peer_progress.ensure', 'peer_progress.observe'):
                        producers[owner, name] += 1
            self.assertEqual(producers, Counter({('MessagingStore._write_request', 'peer_progress.ensure'): 1,
                                                 ('MessagingStore._write_request', 'peer_progress.observe'): 1}))
            for (path, owner), reason in HOST_OPEN_PARENTS.items():
                with self.subTest(host_path=path, host_owner=owner):
                    self.assertIn(owner, self.host_scopes[path])
                    self.assertTrue(reason)
                    self.assertFalse(any(name.endswith('.reservation.host_scope')
                                         for name in calls(self.host_scopes[path][owner])))

    def _assert_inherited_callers(self, scopes):
        self.assertEqual(set(INHERITED_CALLERS), {
            '_held_item', '_waiting', '_waiting_item', '_automatic_retire_in_transaction'})
        for callee, expected in INHERITED_CALLERS.items():
            actual = Counter({owner: inherited_call_count(function, callee) for owner, function in scopes.items()})
            self.assertEqual(+actual, expected, callee)

    def test_inherited_owner_helpers_keep_their_exact_real_callers(self):
        self._assert_inherited_callers(self.scopes[OWNER])

    def test_inherited_helper_registry_cannot_omit_or_add_a_name(self):
        original = dict(INHERITED_CALLERS)
        changes = []
        for callee in original:
            changed = dict(original)
            changed.pop(callee)
            changes.append((callee, changed))
        changes.append(('extra', dict(original, _fictional_helper=Counter())))
        for name, changed in changes:
            with self.subTest(name=name), patch.dict(INHERITED_CALLERS, changed, clear=True):
                with self.assertRaises(AssertionError):
                    self._assert_inherited_callers(self.scopes[OWNER])

    def test_new_unlocked_callers_of_each_inherited_helper_are_rejected(self):
        plants = {
            '_held_item': 'def fictional_held_reader(store, candidate): return _held_item(store, candidate, 0.0)',
            '_waiting': 'def fictional_waiting_reader(store): return _waiting(store, 0.0)',
            '_waiting_item': 'def fictional_item_reader(store, data): return _waiting_item(store, data)',
            '_automatic_retire_in_transaction':
                'def fictional_retire_writer(store, ident): return _automatic_retire_in_transaction(store, ident, 0.0)',
        }
        for callee, source in plants.items():
            with self.subTest(callee=callee):
                changed = dict(self.scopes[OWNER])
                changed.update(functions(ast.parse(source)))
                with self.assertRaisesRegex(AssertionError, 'fictional_'):
                    self._assert_inherited_callers(changed)

    def test_qualified_callers_of_each_inherited_helper_are_rejected(self):
        arguments = {
            '_held_item': 'store, None, 0.0', '_waiting': 'store, 0.0',
            '_waiting_item': 'store, {}', '_automatic_retire_in_transaction': 'store, None, 0.0',
        }
        for callee, args in arguments.items():
            with self.subTest(callee=callee):
                source = ('def fictional_qualified_reader(store):\n'
                          '    from duplum import owner_api as api\n'
                          f'    return api.{callee}({args})')
                changed = dict(self.scopes[OWNER])
                changed.update(functions(ast.parse(source)))
                with self.assertRaisesRegex(AssertionError, 'fictional_'):
                    self._assert_inherited_callers(changed)

    def test_closed_host_wrappers_reject_a_planted_late_host_entrance(self):
        if self.host_scopes is None:
            self.skipTest('Host source is absent from the isolated package.')
        original = self.host_scopes
        for owner in ('held', 'waiting', 'release_overdue', 'handle_http'):
            with self.subTest(owner=owner):
                changed = dict(original)
                changed['peer_admin_host.py'] = dict(original['peer_admin_host.py'])
                planted = copy.deepcopy(original['peer_admin_host.py'][owner])
                planted.body = [ast.With(items=[ast.withitem(
                    context_expr=ast.parse('store.reservation.host_scope()', mode='eval').body,
                    optional_vars=None)], body=planted.body, type_comment=None)]
                ast.fix_missing_locations(planted)
                changed['peer_admin_host.py'][owner] = planted
                self.host_scopes = changed
                try:
                    with self.assertRaisesRegex(AssertionError, 'True is not false'):
                        self.test_click_parent_and_closed_owner_components_keep_exact_scope_and_routing_limits()
                finally:
                    self.host_scopes = original

    def test_antigravity_regions_and_supplied_setup_writer_keep_their_exact_entrances(self):
        self.assertEqual(len(ANTIGRAVITY_ENTRANCES), 7)
        actual = Counter()
        for owner, function in self.scopes[ANTIGRAVITY].items():
            actual[owner] = calls(function).count('self._delivery_scope')
        self.assertEqual(+actual, Counter(owner for owner, _ in ANTIGRAVITY_ENTRANCES))
        for (owner, index), expected in ANTIGRAVITY_ENTRANCES.items():
            selected = sorted((node for node in ast.walk(self.scopes[ANTIGRAVITY][owner])
                               if isinstance(node, ast.With) and any(
                                   ast.unparse(item.context_expr) in ('self.store.lock', 'writer(self.store)')
                                   for item in node.items)), key=lambda node: node.lineno)
            with self.subTest(owner=owner, region=index):
                self.assertEqual(tuple(ast.unparse(item.context_expr) for item in selected[index - 1].items), expected)
        setup = self.scopes[OWNER]['enable_antigravity']
        contexts = [node for node in ast.walk(setup) if isinstance(node, ast.With)]
        self.assertEqual(len(contexts), 1)
        self.assertEqual(tuple(ast.unparse(item.context_expr) for item in contexts[0].items),
                         ('delivery_scope()', 'writer(store)'))
        self.assertEqual([argument.arg for argument in setup.args.kwonlyargs], ['delivery_scope'])
        self.assertEqual([ast.unparse(value) for value in setup.args.kw_defaults], ['nullcontext'])
        self.assertFalse(any(isinstance(node, ast.Attribute) and node.attr == '_storage_views'
                             for node in ast.walk(setup)))
        for owner in ('Messages.__init__', 'Messages.configuration', 'Messages.status'):
            self.assertNotIn('self._delivery_scope', calls(self.scopes[ANTIGRAVITY][owner]))
        self.assertIn(('officer_messaging.py', 'MessagingStore.tick'), HOST_WORKER_PARENTS)
        self.assertNotIn((OWNER, 'enable_antigravity'), OPEN_PARENTS)

    def test_control_and_fulfilment_crossings_qualify_id_authority_in_5c1(self):
        for key in (('officer_messaging.py', 'MessagingStore.submit_control'),
                    ('officer_messaging.py', 'MessagingStore._reconcile_fulfillments')):
            self.assertIn(key, HOST_WORKER_PARENTS)
            self.assertIn('4d3', HOST_WORKER_PARENTS[key])
            self.assertIn('5c1', HOST_WORKER_PARENTS[key])
            self.assertIn('before H writer', HOST_WORKER_PARENTS[key])

    def _assert_worker_entrances(self, scopes):
        self.assertEqual(len(WORKER_ENTRANCES), 16)
        expected = Counter((path, owner) for path, owner, _ in WORKER_ENTRANCES)
        actual = Counter()
        for path, owners in scopes.items():
            for owner, function in owners.items():
                actual[path, owner] = sum(name.endswith('._worker_delivery_scope') for name in calls(function))
        self.assertEqual(+actual, expected)
        for (path, owner, index), items in WORKER_ENTRANCES.items():
            entered = sorted((node for node in ast.walk(scopes[path][owner]) if isinstance(node, ast.With)
                              and any(isinstance(item.context_expr, ast.Call) and call_name(item.context_expr.func).endswith('._worker_delivery_scope')
                                      for item in node.items)), key=lambda node: node.lineno)
            self.assertEqual(tuple(ast.unparse(item.context_expr) for item in entered[index - 1].items), items)

    def test_worker_wake_and_readiness_entrances_are_exact_and_physical_writers_stay_open(self):
        if self.host_scopes is None:
            self.skipTest('Host source is absent from the isolated package.')
        self._assert_worker_entrances(self.host_scopes)
        self.assertFalse(any('4d' in reason for reason in HOST_OPEN_PARENTS.values()))
        for (path, owner), reason in HOST_WORKER_PARENTS.items():
            self.assertIn(owner, self.host_scopes[path])
            self.assertIn('4d3', reason)
        for owner in ('MessagingStore.tick', 'MessagingStore._run'):
            found = [node for node in ast.walk(self.host_scopes['officer_messaging.py'][owner]) if isinstance(node, ast.With)
                     and tuple(ast.unparse(item.context_expr) for item in node.items) == ('self.lock',)
                     and [ast.unparse(part) for part in node.body] == ['self.db.rollback()']]
            self.assertEqual(len(found), 1, owner)

    def test_each_worker_prefix_is_required_in_its_own_named_region(self):
        if self.host_scopes is None:
            self.skipTest('Host source is absent from the isolated package.')
        for path, owner, index in WORKER_ENTRANCES:
            changed = {file: dict(owners) for file, owners in self.host_scopes.items()}
            function = copy.deepcopy(changed[path][owner]); changed[path][owner] = function
            entered = sorted((node for node in ast.walk(function) if isinstance(node, ast.With)
                              and any(isinstance(item.context_expr, ast.Call) and call_name(item.context_expr.func).endswith('._worker_delivery_scope')
                                      for item in node.items)), key=lambda node: node.lineno)
            entered[index - 1].items[0].context_expr = ast.Name(id='fictional_unentered_scope', ctx=ast.Load())
            with self.subTest(path=path, owner=owner, index=index):
                with self.assertRaises(AssertionError):
                    self._assert_worker_entrances(changed)

    def test_attachment_target_scope_follows_the_fence_and_refusal_releases_before_attachment_write(self):
        if self.host_scopes is None:
            self.skipTest('Host source is absent from the isolated package.')
        current = self.host_scopes['attachments_claude_service.py']['ClaudeAttachmentService._current']
        parent = next(node for node in ast.walk(current) if isinstance(node, ast.With)
                      and tuple(ast.unparse(item.context_expr) for item in node.items) == ('self.messaging.lock',))
        entry = next(node for node in ast.walk(current) if isinstance(node, ast.With)
                     and any(call_name(item.context_expr.func) == '_crossing_scope'
                             for item in node.items if isinstance(item.context_expr, ast.Call)))
        self.assertIn(entry, parent.body)
        self.assertEqual(tuple(ast.unparse(item.context_expr) for item in entry.items),
                         ('_crossing_scope(self.messaging._storage_views)',))
        self.assertEqual(calls(entry), ['_crossing_scope', 'self.messaging.mods.attachment_entry'])
        admission = next(node for node in ast.walk(current) if isinstance(node, ast.Call)
                         and call_name(node.func).endswith('.namespace.admission'))
        self.assertLess(admission.lineno, entry.lineno)
        self.assertNotIn(admission, tuple(ast.walk(entry)))
        refusal = self.host_scopes['attachments_claude_service.py']['ClaudeAttachmentService._refuse_blocked_send']
        contexts = sorted((node for node in ast.walk(refusal) if isinstance(node, ast.With)), key=lambda node: node.lineno)
        self.assertEqual(len(contexts), 2)
        self.assertEqual(tuple(ast.unparse(item.context_expr) for item in contexts[0].items),
                         ('_crossing_scope(self.messaging._storage_views)', 'self.messaging.lock'))
        self.assertIn('peer_lifecycle.blockers', calls(contexts[0]))
        self.assertEqual(tuple(ast.unparse(item.context_expr) for item in contexts[1].items),
                         ('self.store._gate()', 'self.store._transaction(reclaim=True)'))
        self.assertNotIn(contexts[1], tuple(ast.walk(contexts[0])))
        self.assertEqual(set(HOST_4D2_PARENTS), {
            ('attachments_claude_service.py', 'ClaudeAttachmentService._current'),
            ('attachments_claude_service.py', 'ClaudeAttachmentService._refuse_blocked_send')})

    def test_antigravity_factory_is_optional_callable_and_bound_lazily_by_real_host(self):
        constructor = self.scopes[ANTIGRAVITY]['Messages.__init__']
        self.assertEqual([argument.arg for argument in constructor.args.kwonlyargs], ['delivery_scope'])
        self.assertEqual([ast.unparse(value) for value in constructor.args.kw_defaults], ['None'])
        self.assertEqual(calls(constructor).count('callable'), 1)
        self.assertNotIn('delivery_scope', calls(constructor))
        self.assertNotIn('self._delivery_scope', calls(constructor))
        selected = [node for node in ast.walk(constructor) if isinstance(node, ast.Assign)
                    and any(call_name(target) == 'self._delivery_scope' for target in node.targets)]
        self.assertEqual(len(selected), 1)
        self.assertEqual(ast.unparse(selected[0].value), 'nullcontext if delivery_scope is None else delivery_scope')
        if self.host_scopes is None:
            return
        host = self.host_scopes['officer_messaging.py']
        factory = host['MessagingStore._antigravity_delivery_scope']
        self.assertEqual(len(factory.body), 1)
        self.assertEqual(ast.unparse(factory.body[0]), 'return _crossing_scope(self._storage_views)')
        bound = [node for node in ast.walk(host['MessagingStore.__init__']) if isinstance(node, ast.Call)
                 and call_name(node.func) == 'antigravity_messages.Messages']
        self.assertEqual(len(bound), 1)
        self.assertEqual([(keyword.arg, ast.unparse(keyword.value)) for keyword in bound[0].keywords],
                         [('delivery_scope', 'self._antigravity_delivery_scope')])
        setup_callers = [node for node in ast.walk(self.host_scopes['server.py']['H.do_POST'])
                        if isinstance(node, ast.Call) and call_name(node.func) == 'peer_admin.enable_antigravity']
        self.assertEqual(len(setup_callers), 1)
        self.assertEqual([(keyword.arg, ast.unparse(keyword.value)) for keyword in setup_callers[0].keywords],
                         [('delivery_scope', 'MESSAGING._antigravity_delivery_scope')])


if __name__ == '__main__':
    unittest.main()
