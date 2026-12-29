"""Pin qualified entrances and the still-open producer ancestry.

This is a bounded source regression check, not Python flow analysis or a claim
that the later worker, opener or independent-persistence cuts are qualified.
"""
import ast
from collections import Counter
from pathlib import Path
import unittest


PACKAGE = Path(__file__).resolve().parents[1]
PEER = 'peer_bridge.py'
OWNER = 'owner_api.py'
PROGRESS = 'peer_progress.py'
CLAUDE = 'claude_delivery.py'
ALONE = 'alone.py'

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

# These shared policy/producer helpers do not repair inherited D-only parents
# by first acquiring H beneath D. Their outer authority remains a named task.
CLOSED_OWNER_SCOPES = {
    (OWNER, 'inspect'): '4d1: qualified O/OP component; full-host routing stays 5a and wake ancestors remain 4d3.',
    (OWNER, 'held_state'): '4d1: qualified O/OP component; full-host routing stays 5a and wake ancestors remain 4d3.',
    (OWNER, 'retire'): '4d1: qualified O/OP component; full-host routing stays 5a and wake ancestors remain 4d3.',
    (OWNER, 'waiting_state'): '4d1: qualified O/OP component; full-host routing stays 5a and wake ancestors remain 4d3.',
    (OWNER, 'waiting_items'): '4d1: qualified O/OP component; full-host routing stays 5a and wake ancestors remain 4d3.',
    (OWNER, 'prepare_open'): '4d1: qualified O/OP component; full-host routing stays 5a and wake ancestors remain 4d3.',
    (OWNER, 'dismiss_waiting'): '4d1: qualified O/OP component; full-host routing stays 5a and wake ancestors remain 4d3.',
    (OWNER, 'release_due'): '4d1: qualified O/OP component; full-host routing stays 5a and wake ancestors remain 4d3.',
    (OWNER, '_automatic_retire'): '4d1: qualified O/OP component; full-host routing stays 5a and wake ancestors remain 4d3.',
    (OWNER, '_automatic_retire_in_transaction'): '4d1: qualified O/OP component; full-host routing stays 5a and wake ancestors remain 4d3.',
    (OWNER, '_selection'): '4d1: qualified O/OP component; full-host routing stays 5a and wake ancestors remain 4d3.',
    (OWNER, '_held_item'): '4d1: qualified O/OP component; full-host routing stays 5a and wake ancestors remain 4d3.',
    (OWNER, '_waiting'): '4d1: qualified O/OP component; full-host routing stays 5a and wake ancestors remain 4d3.',
    (OWNER, '_waiting_item'): '4d1: qualified O/OP component; full-host routing stays 5a and wake ancestors remain 4d3.',
}

OPEN_PARENTS = {
    (OWNER, 'enable_antigravity'): '4d2: AG08/U5 supplied writer interval remains open.',
    (CLAUDE, 'ClaudeMod.__init__'): 'later: constructor normalization remains under startup exclusion.',
    (CLAUDE, 'ClaudeMod.maintain'): '4d/5b: worker calls retain their outer save/transaction qualification.',
    (ALONE, 'AloneStore._write_request'): 'shared proof only: no independent host view is activated.',
}

HOST_CLOSED_PARENTS = {
    ('peer_admin_host.py', 'open_waiting'): '4d1: owner/Click parent qualified without routing changes; client wiring remains 5a.',
    ('peer_admin_host.py', 'held'): '4d1: owner/Click parent qualified without routing changes; client wiring remains 5a.',
    ('peer_admin_host.py', 'waiting'): '4d1: owner/Click parent qualified without routing changes; client wiring remains 5a.',
    ('peer_admin_host.py', 'release_overdue'): '4d1: owner/Click parent qualified without routing changes; client wiring remains 5a.',
    ('peer_admin_host.py', 'handle_http'): '4d1: owner/Click parent qualified without routing changes; client wiring remains 5a.',
}

HOST_OPEN_PARENTS = {
    ('officer_messaging.py', '_Requests.save'): '5b: host request writer forwards to the authoritative save closure.',
    ('officer_messaging.py', 'MessagingStore._save'): '5b: current host retry/ordinary writer must finish before an independent D commit.',
    ('officer_messaging.py', 'MessagingStore._write_request'): '5b: host payload/lifecycle/progress persistence is not split-qualified.',
    ('officer_messaging.py', 'MessagingStore.tick'): '4d3: initial maintenance, per-row saves and final reconciliation remain outer regions.',
    ('officer_messaging.py', 'MessagingStore.__init__'): 'later: startup retained-row normalization remains under construction exclusion.',
    ('officer_wake.py', '_candidate'): '4d3: step-away selection reaches the authoritative waiting reader.',
    ('officer_wake.py', 'tick'): '4d3: reservation and final proof-before-launch retain separate existing regions.',
    ('officer_messaging.py', 'MessagingStore.submit'): '4d3: U2 prunes under the existing H owner-send parent.',
    ('officer_messaging.py', 'MessagingStore.snapshot'): '4d3: U4 reaches the H-held setup read.',
    ('officer_messaging.py', 'MessagingStore._unavailable_reason'): '4d3: U4 Claude setup read remains open.',
    ('officer_messaging.py', 'MessagingStore.submit_control'): '4d3: U6 live completion reconciles under H and its transaction.',
    ('officer_messaging.py', 'MessagingStore._reconcile_fulfillments'): '4d3: U6 is live, not startup-only.',
    ('server.py', 'shared_directory_snapshot'): '4d3: U1 maintenance remains under H and its transaction.',
    ('attachments_claude_service.py', 'ClaudeAttachmentService._current'): '4d2: U3 reads attachment enrollment under H.',
    ('attachments_claude_service.py', 'ClaudeAttachmentService._refuse_blocked_send'): '4d2: attachment lifecycle refusal remains open.',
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
                      for name in (PEER, OWNER, PROGRESS, CLAUDE, ALONE)}
        host = PACKAGE.parent / 'src'
        cls.host_scopes = ({path: functions(ast.parse((host / path).read_text(encoding='utf-8')))
                            for path in sorted({path for path, _ in HOST_OPEN_PARENTS} | {path for path, _ in HOST_CLOSED_PARENTS} | {path for path, _, _ in HOST_ENTRANCES})}
                           if host.is_dir() else None)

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
            self.assertIn(('officer_wake.py', '_candidate'), HOST_OPEN_PARENTS)
            self.assertIn('4d3', HOST_OPEN_PARENTS['officer_wake.py', '_candidate'])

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


if __name__ == '__main__':
    unittest.main()
