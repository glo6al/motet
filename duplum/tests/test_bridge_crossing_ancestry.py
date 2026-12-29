"""Pin the 4c2 entrances and the still-open producer ancestry.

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
}

# These shared policy/producer helpers do not repair inherited D-only parents
# by first acquiring H beneath D. Their outer authority remains a named task.
OPEN_PARENTS = {
    (OWNER, 'inspect'): '4d: direct owner inspection still owns its original D selection region.',
    (OWNER, 'held_state'): '4d: held-page selection reaches _held_item and the protected record.',
    (OWNER, 'retire'): '4d: owner retirement still owns its original writer transaction.',
    (OWNER, 'waiting_state'): '4d: waiting-page selection reaches the protected record.',
    (OWNER, 'waiting_items'): '4d: authoritative waiting read has host/opener callers.',
    (OWNER, 'prepare_open'): '4d: Click Open and step-away preparation retain their outer proof interval.',
    (OWNER, 'dismiss_waiting'): '4d: dismissal still owns its existing writer transaction.',
    (OWNER, 'release_due'): '4d: tick release scan and automatic retirement remain outer callers.',
    (OWNER, '_automatic_retire'): '4d: automatic retirement enters its existing D transaction.',
    (OWNER, '_automatic_retire_in_transaction'): '4d: transaction-owned selection must inherit H first.',
    (OWNER, '_selection'): '4d: shared selector called by both qualified reads and open owner transactions.',
    (OWNER, '_held_item'): '4d: called under held_state, not a new independent H entrance.',
    (OWNER, '_waiting'): '4d: called under waiting/held/opener parents, not a late H repair.',
    (OWNER, '_waiting_item'): '4d: called by preparation/dismissal inside their existing authority.',
    (CLAUDE, 'ClaudeMod.__init__'): 'later: constructor normalization remains under startup exclusion.',
    (CLAUDE, 'ClaudeMod.maintain'): '4d/5b: worker calls retain their outer save/transaction qualification.',
    (ALONE, 'AloneStore._write_request'): 'shared proof only: no independent host view is activated.',
}

HOST_OPEN_PARENTS = {
    ('officer_messaging.py', '_Requests.save'): '5b: host request writer forwards to the authoritative save closure.',
    ('officer_messaging.py', 'MessagingStore._save'): '5b: current host retry/ordinary writer must finish before an independent D commit.',
    ('officer_messaging.py', 'MessagingStore._write_request'): '5b: host payload/lifecycle/progress persistence is not split-qualified.',
    ('officer_messaging.py', 'MessagingStore.tick'): '4d: initial maintenance, per-row saves and final reconciliation remain outer regions.',
    ('officer_messaging.py', 'MessagingStore.__init__'): 'later: startup retained-row normalization remains under construction exclusion.',
    ('peer_admin_host.py', 'open_waiting'): '4d: Click Open keeps its existing proof-before-launch interval.',
    ('peer_admin_host.py', 'held'): '4d: held-page wrapper reaches the open held-state reader.',
    ('peer_admin_host.py', 'waiting'): '4d: waiting-page wrapper reaches the open waiting-state reader.',
    ('peer_admin_host.py', 'release_overdue'): '4d: worker release wrapper reaches the open release_due parent.',
    ('peer_admin_host.py', 'handle_http'): '4d: owner HTTP dispatch must preserve each inner authority region.',
    ('officer_wake.py', '_candidate'): '4d: step-away selection reaches the authoritative waiting reader.',
    ('officer_wake.py', 'tick'): '4d: reservation and final proof-before-launch retain separate existing regions.',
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
                or isinstance(value, ast.Call) and call_name(value.func) == 'transaction')
    return sorted((part for part in ast.walk(node)
                   if isinstance(part, ast.With) and any(delivery(item) for item in part.items)),
                  key=lambda part: part.lineno)


class CrossingAncestryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.scopes = {name: functions(ast.parse((PACKAGE / 'src' / 'duplum' / name).read_text()))
                      for name in (PEER, OWNER, PROGRESS, CLAUDE, ALONE)}
        host = PACKAGE.parent / 'src'
        cls.host_scopes = ({path: functions(ast.parse((host / path).read_text()))
                            for path in sorted({path for path, _ in HOST_OPEN_PARENTS})}
                           if host.is_dir() else None)

    def test_all_thirteen_entrances_precede_the_same_delivery_region(self):
        self.assertEqual(len(ENTRANCES), 13)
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
