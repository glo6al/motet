"""Lifecycle and retired notice SQL remain typed, scoped and caller-owned."""
import ast
import importlib.util
from pathlib import Path
import sys
import unittest
from duplum import delivery_records, joint_records, storage_access as access


def _checker():
    path = Path(__file__).with_name('test_delivery_storage_contract.py')
    spec = importlib.util.spec_from_file_location('_execution_notice_storage_checker', path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


checker = _checker()
PATH = 'duplum/src/duplum/delivery_records.py'
JOINT = ('duplum/src/duplum/joint_records.py', 'JointRecords.lifecycle_protocol_payloads')
CONTEXT = (PATH, 'DeliveryRecords.reply_tick_context')

NEW_READS = frozenset({
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.execution_active_index_definition'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.execution_blockers'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.execution_count'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.execution_first_blocker'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.execution_legacy_identity'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.execution_open_evidence'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.execution_payload'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.execution_recent_open_count'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.execution_recent_releases'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.execution_record'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.execution_retired_exists'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.execution_shared_identity'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.reply_active_credential_exists'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.reply_dispatching_payloads'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.reply_expired_payloads'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.reply_nonce_count'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.reply_notice_request'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.reply_original_admission'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.reply_payload'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.reply_pending_payloads'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.reply_state_counts'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.reply_status_payloads'),
})

NEW_WRITES = frozenset({
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.execution_active_index'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.execution_agent_index'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.execution_create'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.execution_drop_active_index'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.execution_events_create'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.execution_insert_event'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.execution_prune_events'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.execution_replace'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.execution_retire'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.execution_trim_events'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.execution_update_payload'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.execution_withhold'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.reply_create_credentials'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.reply_create_deliveries'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.reply_create_live_index'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.reply_create_nonces'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.reply_expire_nonces'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.reply_insert_nonce'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.reply_mark_pruned'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.reply_revoke_active_credentials'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.reply_revoke_credential'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.reply_update'),
})

NEW_BOUNDARIES = frozenset({
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.reply_tick_context'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.reply_tick_rollback'),
})

CLOSED_READS = frozenset({
    ('duplum/src/duplum/peer_lifecycle.py', 'blockers'),
    ('duplum/src/duplum/peer_lifecycle.py', 'capacity_error'),
    ('duplum/src/duplum/peer_lifecycle.py', 'downgrade_ready'),
    ('duplum/src/duplum/peer_lifecycle.py', 'get'),
    ('duplum/src/duplum/peer_lifecycle.py', 'recent_releases'),
    ('duplum/src/duplum/peer_reply_delivery.py', 'ReplyDelivery.get'),
    ('duplum/src/duplum/peer_reply_delivery.py', 'ReplyDelivery.ledger'),
    ('duplum/src/duplum/peer_reply_delivery.py', 'ReplyDelivery.status'),
    ('duplum/src/duplum/peer_reply_delivery.py', 'ReplyDelivery.statuses'),
})

CLOSED_WRITES = frozenset({
    ('duplum/src/duplum/peer_lifecycle.py', '_update_payload'),
    ('duplum/src/duplum/peer_lifecycle.py', 'migrate'),
    ('duplum/src/duplum/peer_lifecycle.py', 'reconcile'),
    ('duplum/src/duplum/peer_lifecycle.py', 'record_event'),
    ('duplum/src/duplum/peer_lifecycle.py', 'retire'),
    ('duplum/src/duplum/peer_lifecycle.py', 'schema'),
    ('duplum/src/duplum/peer_reply_delivery.py', 'ReplyDelivery._revoke'),
    ('duplum/src/duplum/peer_reply_delivery.py', 'ReplyDelivery.event_in_transaction'),
    ('duplum/src/duplum/peer_reply_delivery.py', 'ReplyDelivery.put'),
    ('duplum/src/duplum/peer_reply_delivery.py', 'create_schema'),
    ('duplum/src/duplum/peer_reply_delivery.py', 'revoke_offline.revoke'),
})

CLOSED_BOUNDARIES = frozenset({
    ('duplum/src/duplum/peer_reply_delivery.py', 'ReplyDelivery.authenticate'),
    ('duplum/src/duplum/peer_reply_delivery.py', 'ReplyDelivery.tick'),
})


def _methods(source, name='DeliveryRecords'):
    owner = next(node for node in ast.parse(source).body if isinstance(node, ast.ClassDef) and node.name == name)
    return {node.name: node for node in owner.body if isinstance(node, ast.FunctionDef)}


class ExecutionNoticeStorageContractTests(unittest.TestCase):
    def test_two_complete_families_close_with_exact_caller_roles(self):
        for name in ('execution_and_holds', 'reply_notices'):
            self.assertNotIn(name, access.REMAINING_FAMILIES)
        remaining = {key for values in access.REMAINING_FAMILIES.values() for key in values}
        self.assertEqual((len(access.REMAINING_FAMILIES), len(remaining)), (11, 88))
        closed = CLOSED_READS | CLOSED_WRITES | CLOSED_BOUNDARIES
        self.assertEqual((len(CLOSED_READS), len(CLOSED_WRITES), len(CLOSED_BOUNDARIES)), (9, 11, 2))
        self.assertEqual(len(closed), 22)
        self.assertFalse(closed & remaining)
        self.assertTrue(CLOSED_READS <= access.CLOSED_READERS)
        self.assertTrue(CLOSED_WRITES <= access.CLOSED_WRITERS)
        self.assertTrue(CLOSED_BOUNDARIES <= access.CLOSED_BOUNDARIES)
        self.assertTrue(closed <= set(access.CLOSED_CALLS))

    def test_operations_keep_joint_privileged_write_and_boundary_roles_separate(self):
        self.assertEqual((len(NEW_READS), len(NEW_WRITES), len(NEW_BOUNDARIES)), (22, 22, 2))
        self.assertTrue(NEW_READS <= access.PRIVILEGED_IMPLEMENTATION_READERS)
        self.assertTrue(NEW_WRITES <= access.IMPLEMENTATION_WRITERS)
        self.assertTrue(NEW_BOUNDARIES <= access.IMPLEMENTATION_BOUNDARIES)
        self.assertIn(JOINT, access.JOINT_IMPLEMENTATION_READERS)
        self.assertNotIn(JOINT, access.DELIVERY_IMPLEMENTATION_READERS | access.PRIVILEGED_IMPLEMENTATION_READERS)
        self.assertFalse((NEW_READS | NEW_WRITES | NEW_BOUNDARIES) & access.DELIVERY_IMPLEMENTATION_READERS)
        self.assertFalse(NEW_READS & access.IMPLEMENTATION_WRITERS)
        self.assertFalse(NEW_WRITES & access.IMPLEMENTATION_READERS)
        self.assertFalse(NEW_BOUNDARIES & (access.IMPLEMENTATION_READERS | access.IMPLEMENTATION_WRITERS))

    def test_every_closed_owner_rejects_restored_direct_sql(self):
        sources, host = checker.current_sources()
        self.assertEqual(checker.check_storage_access_cached(sources, include_host=host), [])
        owners = CLOSED_READS | CLOSED_WRITES | CLOSED_BOUNDARIES
        facts = {path: checker.source_facts(sources[path]) for path in {path for path, _ in owners}}
        options = dict(remaining={}, implementation=set(), closed=owners,
                       allowed_calls={key: access.CLOSED_CALLS[key] for key in owners}, include_host=host)
        clean = checker.isolated_owner_sources(facts, owners)
        clean_facts = {path: checker.source_facts(source)[0] for path, source in clean.items()}
        self.assertEqual(checker.check_storage_access_cached(clean, **options), [])
        changed = checker.isolated_owner_sources(facts, owners, 'connection.execute("SELECT 1")')
        for path, source in changed.items():
            compile(source, path, 'exec')
        failures = checker.check_storage_access_cached(changed, **options)
        for path, name in sorted(owners):
            with self.subTest(owner=name):
                self.assertEqual(ast.dump(clean_facts[path][name], include_attributes=False),
                                 ast.dump(facts[path][0][name], include_attributes=False))
                self.assertIn(('closed_reader_raw_access', (path, name)),
                              failures)

    def test_reply_tick_keeps_original_connection_context_and_rollback_primitives(self):
        self.assertEqual(access.CONNECTION_CONTEXT_IMPLEMENTATIONS, {
            (PATH, 'DeliveryRecords.claude_connection_context'), CONTEXT})
        source = Path(delivery_records.__file__).read_text(encoding='utf-8')
        methods = _methods(source)
        self.assertTrue(checker._connection_context_shape(methods['reply_tick_context']))
        self.assertEqual([ast.dump(node, include_attributes=False) for node in methods['reply_tick_rollback'].body],
                         [ast.dump(ast.parse('return self.db.rollback()').body[0], include_attributes=False)])

    def test_both_named_contexts_cannot_escape_their_with_items(self):
        names = {name.rsplit('.', 1)[-1] for _, name in access.CONNECTION_CONTEXT_IMPLEMENTATIONS}
        self.assertEqual(names, {'claude_connection_context', 'reply_tick_context'})
        path, key = 'duplum/src/duplum/fictional.py', ('duplum/src/duplum/fictional.py', 'routed')
        for name in sorted(names):
            options = dict(remaining={}, implementation=set(), closed={key}, allowed_calls={key: {'records.' + name, 'getattr'}})
            clean = 'def routed(records):\n    with records.' + name + '():\n        pass\n'
            self.assertEqual(checker.check_storage_access_cached({path: clean}, **options), [])
            for expression in ('records.' + name, 'records.' + name + '()', 'getattr(records, ' + repr(name) + ')'):
                with self.subTest(context=name, expression=expression):
                    source = 'def routed(records):\n    return ' + expression + '\n'
                    self.assertIn('connection_context_escapes_with', {kind for kind, _ in checker.check_storage_access_cached({path: source}, **options)})

    def test_downgrade_payload_scan_remains_explicitly_joint_and_exact(self):
        source = Path(joint_records.__file__).read_text(encoding='utf-8')
        method = _methods(source, 'JointRecords')['lifecycle_protocol_payloads']
        body = list(method.body)
        if (body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant)
                and isinstance(body[0].value.value, str)):
            body = body[1:]
        self.assertEqual([ast.dump(node, include_attributes=False) for node in body],
                         [ast.dump(ast.parse("return self.db.execute('SELECT data FROM requests')").body[0], include_attributes=False)])
        self.assertEqual([argument.arg for argument in method.args.args], ['self'])

    def test_literal_addition_callees_preserve_the_exact_existing_ack_expression(self):
        expression = "(entry['id'] + '\\0' + data['attempt_id']).encode"
        expected = "((entry['id'] + '\\x00') + data['attempt_id']).encode"
        self.assertEqual(checker._call_name(ast.parse(expression, mode='eval').body), expected)
        for expression in ("(entry['id'] - data['attempt_id']).encode", "(entry['id'] + data[key]).encode",
                           "(entry['id'] + 1).encode", "f'{entry}'.encode", "(entry['id'] * 2).encode"):
            with self.subTest(expression=expression):
                self.assertIsNone(checker._call_name(ast.parse(expression, mode='eval').body))

    def test_dynamic_ack_receiver_cannot_inherit_the_literal_callee_permission(self):
        path, key = 'duplum/src/duplum/fictional.py', ('duplum/src/duplum/fictional.py', 'routed')
        expected = "((entry['id'] + '\\x00') + data['attempt_id']).encode"
        options = dict(remaining={}, implementation=set(), closed={key}, allowed_calls={key: {expected}})
        source = "def routed(entry, data):\n    return (entry['id'] + '\\0' + data['attempt_id']).encode()\n"
        self.assertEqual(checker.check_storage_access_cached({path: source}, **options), [])
        changed = source.replace("['attempt_id']", '[key]')
        self.assertIn('unlisted_closed_call', {kind for kind, _ in checker.check_storage_access_cached({path: changed}, **options)})

    def test_new_cursor_statements_do_not_accept_sql_fragments_or_own_a_transaction(self):
        source = Path(delivery_records.__file__).read_text(encoding='utf-8')
        methods = _methods(source)
        for _, qualified in sorted(NEW_READS | NEW_WRITES):
            name = qualified.split('.', 1)[1]
            with self.subTest(statement=name):
                body = methods[name].body
                self.assertEqual(len(body), 1)
                self.assertIsInstance(body[0], ast.Return)
                call = body[0].value
                self.assertIsInstance(call, ast.Call)
                self.assertEqual(ast.dump(call.func, include_attributes=False), ast.dump(ast.parse('self.db.execute', mode='eval').body, include_attributes=False))
                self.assertIsInstance(call.args[0], ast.Constant)
                self.assertIsInstance(call.args[0].value, str)


if __name__ == '__main__':
    unittest.main()
