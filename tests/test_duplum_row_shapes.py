"""Classify rows emitted by disposable stores, never by a provider program."""
from contextlib import closing, contextmanager
import copy
import json
from pathlib import Path
import sys
import tempfile
import time
import sqlite3
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
import officer_messaging as messaging
import attachments_owner_guards as guards
import claude_channel
from duplum import peer_bridge, peer_lifecycle, row_classifier as classifier
import test_antigravity_messages as antigravity_fixture
import test_attachments_owner_guards as attachment_fixture
import test_peer_bridge as peer_fixture
import test_shared_bridge as shared_fixture


def uid():
    return str(uuid.uuid4())


@contextmanager
def fixture(case):
    if getattr(case, '__unittest_skip__', False):
        raise unittest.SkipTest(case.__unittest_skip_why__)
    current = case(methodName='runTest')
    current.setUp()
    try:
        yield current
    finally:
        try:
            current.tearDown()
        finally:
            current.doCleanups()


class RowShapeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.project = self.root / 'fictional-project'
        self.project.mkdir()
        self.sessions = self.root / 'sessions'
        self.sessions.mkdir()
        self.native = uid()
        self.agent = 'x:' + self.native
        self.path = self.sessions / ('rollout-' + self.native + '.jsonl')
        self.append(self.path, 'session_meta', {'id': self.native, 'cwd': str(self.project),
                                               'source': 'vscode', 'originator': 'Codex Desktop'})
        self.store = messaging.MessagingStore(str(self.root / 'state'), str(self.sessions))
        self.addCleanup(self.store.close)
        self.store.available = True
        self.agents = {self.agent: dict(runtime='Codex', name='Atlas', cwd=str(self.project))}

    def append(self, path, kind, payload):
        with Path(path).open('ab') as output:
            output.write((json.dumps(dict(type=kind, payload=payload)) + '\n').encode('utf-8'))

    def facts(self, store, identity):
        state = guards.bind_uninstalled_payload_state(store.db)('data')
        raw, verdict = store.db.execute('SELECT data,' + state + ' FROM requests WHERE id=?', (identity,)).fetchone()
        metadata = peer_lifecycle.metadata(store.db, identity).get(identity)
        return raw, verdict, metadata

    def check(self, store, identity, kind, reason=None):
        raw, state, metadata = self.facts(store, identity)
        before = copy.deepcopy((identity, raw, state, metadata))
        result = classifier.classify_row(identity, raw, payload_state=state, admission=metadata)
        self.assertEqual(result, classifier.Classification(kind, reason))
        self.assertEqual((identity, raw, state, metadata), before)
        return json.loads(raw)

    def codex(self, *, pinned=False, revision=None):
        identity = uid()
        transport = None
        if pinned:
            info = self.path.stat()
            transport = self.store.peers._preflight(dict(runtime='codex', session=self.native,
                project=str(self.project), identity=dict(path=str(self.path), inode=info.st_ino, device=info.st_dev)))
        row = self.store._queue_row(self.agent, self.agents, identity, 'Inspect the fictional change.', 'Atlas',
                                    time.time(), [], 'owner', transport, revision)
        self.store._save(row)
        return identity

    def failed_receipt(self):
        identity = uid()
        self.store.submit(self.agent, 'Inspect the fictional change.', identity, self.agents,
                          failure={'name': 'Atlas', 'reason': 'A fictional admission refusal.'})
        return identity

    def claude(self):
        native, client = uid(), uid()
        agent = 'c:' + native
        agents = {agent: dict(runtime='Claude', name='Brook', cwd=str(self.project))}
        code = self.store.mods.setup_code(19001)
        grant = self.store.mods.call('setup', {'code': code['pair_code']}, agents=agents, port=19001)
        registered = self.store.mods.call('register', dict(native_id=native, project=str(self.project),
            client_id=client, connection_seq=0, lifecycle_protocol=2), grant['grant'], agents=agents, port=19001)
        identity = uid()
        self.store.submit(agent, 'Inspect the fictional change.', identity, agents, author='owner')
        return identity, agent, agents, client, registered

    @unittest.skipUnless(messaging.codex_records_checkable(), 'Native Codex transcript identity is unavailable on this platform.')
    def test_real_ordinary_and_pinned_codex_builders_copy_without_a_transport_key(self):
        for pinned, revision in ((False, None), (False, 'a' * 64), (True, None), (True, 'b' * 64)):
            with self.subTest(pinned=pinned, revision=revision):
                identity = self.codex(pinned=pinned, revision=revision)
                row = self.check(self.store, identity, 'owner_codex')
                self.assertNotIn('transport', row)
                self.assertEqual('directory_revision' in row, pinned)

    def test_real_claude_plugin_builder_is_copied(self):
        identity, *_ = self.claude()
        self.check(self.store, identity, 'owner_claude')

    def test_real_claude_claim_and_completion_fields_remain_classifiable(self):
        identity, agent, agents, client, registration = self.claude()
        token = registration['token']
        native = agent[2:]
        poll = dict(generation=registration['generation'], native_id=native, client_id=client,
                    project=str(self.project), accept=True)
        claim = self.store.mods.call('poll', poll, token, agents=agents, port=19001)['claim']
        self.assertIsNotNone(claim)
        self.assertEqual(self.check(self.store, identity, 'owner_claude')['state'], 'queued')
        event = dict(generation=registration['generation'], native_id=native, client_id=client,
                     request_id=identity, attempt_id=claim['attempt_id'])
        turn = uid()
        self.store.mods.call('event', dict(event, kind='started', turn_id=turn), token, agents=agents, port=19001)
        self.assertEqual(self.check(self.store, identity, 'owner_claude')['state'], 'awaiting_reply')
        self.store.mods.call('event', dict(event, kind='completed', turn_id=turn, outcome='answered',
            answer='WATCH_REPLY ' + identity + '\nThe fictional change is sound.', event_id=uid(),
            occurred_at=int(time.time() * 1000)), token, agents=agents, port=19001)
        self.assertEqual(self.check(self.store, identity, 'owner_claude')['state'], 'answered')

    def test_claude_plugin_lifecycle_states_and_terminal_outcomes_are_classified_per_shape(self):
        states, captures, executions = set(), set(), set()

        def observe(identity, expected):
            row = self.check(self.store, identity, 'owner_claude')
            self.assertEqual(row['state'], expected)
            states.add(row['state'])
            captures.update([row['capture_disposition']] if row.get('capture_disposition') else [])
            executions.update([row['execution_outcome']] if row.get('execution_outcome') else [])
            return row

        def prepared():
            identity, agent, agents, client, registration = self.claude()
            observe(identity, 'sending')
            data = dict(generation=registration['generation'], native_id=agent[2:], client_id=client,
                        project=str(self.project), accept=True)
            claim = self.store.mods.call('poll', data, registration['token'], agents=agents, port=19001)['claim']
            self.assertIsNotNone(claim)
            observe(identity, 'queued')
            event = dict(generation=registration['generation'], native_id=agent[2:], client_id=client,
                         request_id=identity, attempt_id=claim['attempt_id'])

            def emit(kind, **extra):
                return self.store.mods.call('event', dict(event, kind=kind, **extra), registration['token'],
                                            agents=agents, port=19001)
            return identity, emit

        for outcome, capture in (('answered', 'captured'), ('unusable', 'unusable'),
                                 ('aborted', 'unusable'), ('withheld', 'withheld')):
            with self.subTest(outcome=outcome):
                identity, emit = prepared()
                turn = uid()
                emit('started', turn_id=turn)
                observe(identity, 'awaiting_reply')
                emit('completed', turn_id=turn, outcome=outcome,
                     answer='WATCH_REPLY ' + identity + '\nA fictional result.' if outcome == 'answered' else '',
                     event_id=uid(), occurred_at=int(time.time() * 1000))
                row = observe(identity, 'answered' if outcome == 'answered' else 'unknown')
                self.assertEqual((row['capture_disposition'], row['execution_outcome']), (capture, 'completed'))
                self.assertTrue(row['settled'])

        identity, emit = prepared()
        emit('unknown')
        observe(identity, 'unknown')
        identity, emit = prepared()
        emit('dropped')
        row = observe(identity, 'failed')
        self.assertEqual(row['execution_outcome'], 'dropped')

        identity, _ = prepared()
        created = observe(identity, 'queued')['created']
        # Keep the real lease live so the owner reply deadline, rather than
        # disconnection, exercises the production expired transition.
        with patch.object(messaging.claude_mod, 'LEASE', messaging.TTL * 2), \
                patch('time.time', return_value=created + messaging.TTL + 1), self.store.db:
            self.store.mods.maintain()
        observe(identity, 'expired')

        identity, *_ = self.claude()
        created = observe(identity, 'sending')['created']
        with patch('time.time', return_value=created + messaging.TTL + 1), self.store.db:
            self.store.mods.maintain()
        observe(identity, 'failed')
        # Claude plugin writes no quarantined state: that is a Codex peer
        # candidate waiting for transcript cursors, not a plugin lifecycle.
        self.assertEqual(states, {'sending', 'queued', 'awaiting_reply', 'answered', 'unknown', 'failed', 'expired'})
        self.assertEqual(captures, {'captured', 'unusable', 'withheld'})
        self.assertEqual(executions, {'completed', 'dropped'})

    def test_real_antigravity_claim_binding_and_capture_fields_remain_classifiable(self):
        with fixture(antigravity_fixture.AntigravityMessagesTests) as current:
            identity = current.queue()
            claim = current.claim(identity)
            self.assertEqual(self.check(current.store, identity, 'owner_antigravity')['state'], 'queued')
            current.bound(claim)
            current.service.tick()
            self.assertEqual(self.check(current.store, identity, 'owner_antigravity')['state'], 'awaiting_reply')
            current.answer(identity)
            current.service.tick()
            self.assertEqual(self.check(current.store, identity, 'owner_antigravity')['state'], 'answered')

    def test_antigravity_lifecycle_states_and_terminal_outcomes_are_classified_per_shape(self):
        states, captures, executions = set(), set(), set()

        def observe(current, identity, expected):
            row = self.check(current.store, identity, 'owner_antigravity')
            self.assertEqual(row['state'], expected)
            states.add(row['state'])
            captures.update([row['capture_disposition']] if row.get('capture_disposition') else [])
            executions.update([row['execution_outcome']] if row.get('execution_outcome') else [])
            return row

        for scenario in ('answered', 'withheld', 'unknown', 'failed', 'expired', 'unclaimed'):
            with self.subTest(scenario=scenario), fixture(antigravity_fixture.AntigravityMessagesTests) as current:
                identity = current.queue()
                observe(current, identity, 'sending')
                if scenario == 'unclaimed':
                    current.now += 901
                    current.service.tick()
                    observe(current, identity, 'failed')
                    continue
                claim = current.service.poll()
                self.assertIsNotNone(claim)
                observe(current, identity, 'queued')
                if scenario in ('unknown', 'failed'):
                    current.service.report(identity, claim['token'], scenario)
                    observe(current, identity, scenario)
                    continue
                current.service.report(identity, claim['token'], 'accepted')
                current.bound(claim)
                current.service.tick()
                observe(current, identity, 'awaiting_reply')
                if scenario == 'expired':
                    current.now += 901
                    current.service.tick()
                    observe(current, identity, 'expired')
                elif scenario == 'withheld':
                    current.append(2, 'USER_INPUT', 'A different fictional request.', source='USER')
                    current.service.tick()
                    row = observe(current, identity, 'unknown')
                    self.assertEqual(row['capture_disposition'], 'withheld')
                else:
                    current.answer(identity)
                    current.service.tick()
                    row = observe(current, identity, 'answered')
                    self.assertEqual((row['execution_outcome'], row['capture_disposition']), ('completed', 'captured'))
        # This adapter withholds unusable native answers; it never writes the
        # Claude-specific unusable disposition or Codex-specific quarantine.
        self.assertEqual(states, {'sending', 'queued', 'awaiting_reply', 'answered', 'unknown', 'failed', 'expired'})
        self.assertEqual(captures, {'captured', 'withheld'})
        self.assertEqual(executions, {'completed', 'dropped'})

    def test_real_antigravity_target_and_owner_builder_are_copied(self):
        with fixture(antigravity_fixture.AntigravityMessagesTests) as current:
            identity = current.queue()
            self.check(current.store, identity, 'owner_antigravity')

    def test_real_legacy_peer_builder_and_admission_move_together(self):
        with fixture(peer_fixture.PeerTests) as current:
            identity = uid()
            current.send(rid=identity)
            row = current.row(rid=identity)
            self.check(current.store, row['request_id'], 'peer')

    def test_real_shared_peer_builder_and_admission_move_together(self):
        with fixture(shared_fixture.SharedTests) as current:
            identity = uid()
            current.send(rid=identity)
            row = current.row(identity)
            self.check(current.store, row['request_id'], 'peer')

    def test_real_failed_receipt_builder_stays_unsent(self):
        identity = self.failed_receipt()
        self.check(self.store, identity, 'unsent')

    def test_real_attachment_ledger_payload_stays_before_json_shape_checks(self):
        with fixture(attachment_fixture.SQLGuardTests) as current:
            admission = attachment_fixture.admission(current.agent)
            current.ledger.admit(admission, now_ms=int(time.time() * 1000))
            self.check(current, admission.owner_request_id, 'attachment')

    def retained_channel(self, identity, *, peer=False):
        # No current producer may create a legacy Claude-channel delivery.
        # This is its documented retained format, read by _send_claude/_poll_claude.
        native = uid()
        question = 'Inspect the retained note.'
        return dict(request_id=identity, agent='c:' + native, name='Cove', question=question,
            state='queued' if peer else 'sending', reply='', error='', created=time.time(), launched=peer,
            runtime='claude', channel=dict(session_id=native, instance_id=uid(), port=19001, token_hash='a' * 64),
            envelope=(peer_bridge.envelope(identity, 'Atlas', question, 'claude') if peer else
                      claude_channel.envelope(identity, question)), **({'origin': 'peer'} if peer else {}))

    def test_retained_owner_channel_stays_in_the_host(self):
        for version in (None, 1, 2):
            with self.subTest(version=version):
                identity = uid()
                row = self.retained_channel(identity)
                if version is not None:
                    row['channel']['version'] = version
                if version == 2:
                    row['channel'].update(peer_protocol=1, project=str(self.project))
                self.store._save(row)
                self.check(self.store, identity, 'legacy')

    def test_retained_launched_claude_peer_v1_uses_its_immutable_admission(self):
        identity = uid()
        row = self.retained_channel(identity, peer=True)
        sender = peer_bridge.enroll(self.store.db, 'Atlas', 'codex', self.native, str(self.project), {})
        target = peer_bridge.enroll(self.store.db, 'Cove', 'claude', row['agent'][2:], str(self.project),
                                    row['channel'], binding='launch')
        with self.store.db:
            self.store.db.execute('INSERT INTO peer_requests VALUES (?,?,?,?,?,?,?)',
                (sender['endpoint_id'], uid(), target['endpoint_id'], 'a' * 64, identity, row['created'], row['created']))
            self.store.db.execute('INSERT INTO requests VALUES (?,?)', (identity, json.dumps(row)))
        self.check(self.store, identity, 'peer')

    def damaged(self, identity, change):
        row = json.loads(self.facts(self.store, identity)[0])
        change(row)
        with self.store.db:
            self.store.db.execute('UPDATE requests SET data=? WHERE id=?', (json.dumps(row), identity))

    def test_guard_uncertainty_is_not_reinterpreted_as_an_ordinary_row(self):
        identity = self.failed_receipt()
        raw = self.facts(self.store, identity)[0]
        with self.store.db:
            self.store.db.execute('UPDATE requests SET data=? WHERE id=?', (raw.encode('utf-8'), identity))
        self.check(self.store, identity, 'refuse', 'payload_uncertain')

    def test_duplicate_json_fields_refuse_even_when_the_payload_guard_says_clear(self):
        identity = self.failed_receipt()
        raw = self.facts(self.store, identity)[0]
        duplicate = '{"request_id":' + json.dumps(identity) + ',' + raw[1:]
        with self.store.db:
            self.store.db.execute('UPDATE requests SET data=? WHERE id=?', (duplicate, identity))
        self.assertEqual(self.facts(self.store, identity)[1], 0)
        self.check(self.store, identity, 'refuse', 'unreadable')

    def test_complete_builder_row_must_match_its_stored_sql_identity(self):
        identity = self.failed_receipt()
        self.damaged(identity, lambda row: row.update(request_id=uid()))
        self.assertEqual(self.facts(self.store, identity)[1], 0)
        self.check(self.store, identity, 'refuse', 'invalid_row')

    @unittest.skipUnless(messaging.codex_records_checkable(), 'Native Codex transcript identity is unavailable on this platform.')
    def test_native_tail_checkpoint_preserves_a_signed_file_timestamp(self):
        identity = self.codex()
        row = json.loads(self.facts(self.store, identity)[0])
        # File mtimes before the epoch are legal. Use the production checkpoint
        # producer so the fixture does not invent a checkpoint layout.
        checkpoint = self.store.codex._tail_key(row, SimpleNamespace(st_size=self.path.stat().st_size, st_mtime_ns=-1))
        self.assertEqual(checkpoint[-1], -1)
        row['codex_tail_wait'] = checkpoint
        self.store._save(row)
        self.check(self.store, identity, 'owner_codex')

    def native_tick(self):
        process = Mock()
        process.wait.return_value = 0
        with patch.object(messaging.subprocess, 'Popen', return_value=process):
            self.store.tick()

    @unittest.skipUnless(messaging.codex_records_checkable(), 'Native Codex transcript identity is unavailable on this platform.')
    def test_native_continuation_and_tracking_fields_are_written_by_the_real_worker(self):
        for _ in range(30):
            self.append(self.path, 'event_msg', dict(type='fixture', value='x' * 100))
        identity = self.codex()
        self.native_tick()
        original = self.check(self.store, identity, 'owner_codex')
        self.assertEqual(original['state'], 'queued')
        raw = self.path.read_bytes()
        successor = self.sessions / ('rollout-' + self.native + '_' + uid() + '.jsonl')
        self.append(successor, 'session_meta', dict(id=self.native, session_id=self.native,
            cwd=str(self.project), source='vscode', history_mode='paginated',
            history_base=dict(thread_id=self.native, end_byte_offset=len(raw), end_ordinal_exclusive=raw.count(b'\n'))))
        with closing(sqlite3.connect(self.root / 'state_5.sqlite')) as index:
            index.execute('CREATE TABLE threads (id TEXT PRIMARY KEY, rollout_path TEXT, cwd TEXT, archived INTEGER, source TEXT)')
            index.execute('INSERT INTO threads VALUES (?,?,?,?,?)',
                          (self.native, str(successor), str(self.project), 0, 'vscode'))
            index.commit()
        with patch.object(messaging, 'MAX_READ', 512):
            self.native_tick()
            partial = self.check(self.store, identity, 'owner_codex')
            self.assertEqual(partial['codex_continuation']['offset'], 512)
            self.assertNotIn('codex_tracking', partial)
            for _ in range(30):
                self.native_tick()
                tracked = self.check(self.store, identity, 'owner_codex')
                if 'codex_tracking' in tracked:
                    break
        self.assertEqual(tracked['codex_tracking']['path'], str(successor))
        self.assertEqual(tracked['path'], original['path'])
        self.assertEqual(set(tracked['codex_tracking']), {'path', 'device', 'inode', 'cursor'})
        self.assertEqual(set(tracked['codex_continuation']), {'signature', 'offset', 'ordinal'})
        self.append(successor, 'event_msg', dict(type='task_started', turn_id='continued-turn'))
        self.append(successor, 'response_item', dict(type='message', role='user',
                                                   content=[dict(text=original['envelope'])]))
        self.append(successor, 'event_msg', dict(type='task_complete', turn_id='continued-turn',
            last_agent_message='WATCH_REPLY ' + identity + '\nA continued fictional answer.'))
        self.native_tick()
        finished = self.check(self.store, identity, 'owner_codex')
        self.assertEqual((finished['state'], finished['reply']), ('answered', 'A continued fictional answer.'))

    @unittest.skipUnless(messaging.codex_records_checkable(), 'Native Codex transcript identity is unavailable on this platform.')
    def test_native_oversized_record_discard_fields_are_written_by_the_real_worker(self):
        # Only peer captures discard and continue after an oversized record.
        # Owner Codex captures stop instead; do not invent this field on one.
        with fixture(peer_fixture.PeerTests) as current:
            current.send()
            current.tick()
            initial = current.row()
            identity, path = initial['request_id'], Path(initial['path'])
            with path.open('ab') as output:
                output.write(b'{"type":"compacted","payload":{"opaque":"' + b'x' * 600)
            with patch.object(messaging, 'MAX_LINE', 200), patch.object(messaging, 'MAX_READ', 400):
                current.tick()
            discarded = self.check(current.store, identity, 'peer')
            self.assertTrue(discarded.get('codex_discard_record'))
            self.assertTrue(discarded['codex_gap_seen'])
            self.assertTrue(discarded['codex_gap_needs_envelope'])
            self.assertEqual(discarded['state'], 'unknown')
            self.assertLess(discarded['cursor'], path.stat().st_size)
            with path.open('ab') as output:
                output.write(b'"}}\n')
            current.tick()
            drained = self.check(current.store, identity, 'peer')
            self.assertNotIn('codex_discard_record', drained)
            self.assertEqual(drained['cursor'], path.stat().st_size)

    def test_missing_required_owner_fields_never_default_to_a_copy(self):
        for field in ('request_id', 'agent', 'name', 'question', 'created', 'launched', 'state', 'reply', 'error'):
            with self.subTest(field=field):
                identity = self.failed_receipt()
                try:
                    self.damaged(identity, lambda row: row.pop(field))
                    self.check(self.store, identity, 'refuse', 'invalid_row')
                finally:
                    # The next real builder must not enumerate this intentionally damaged row.
                    with self.store.db:
                        self.store.db.execute('DELETE FROM requests WHERE id=?', (identity,))

    @unittest.skipUnless(messaging.codex_records_checkable(), 'Native Codex transcript identity is unavailable on this platform.')
    def test_owner_codex_requires_the_native_capture_and_envelope_fields(self):
        for field in ('path', 'inode', 'cursor', 'envelope'):
            with self.subTest(field=field):
                identity = self.codex()
                self.damaged(identity, lambda row: row.pop(field))
                self.check(self.store, identity, 'refuse', 'invalid_row')
        identity = self.codex()
        self.damaged(identity, lambda row: row.update(envelope=''))
        self.check(self.store, identity, 'refuse', 'invalid_row')

    def test_known_fields_are_still_type_checked(self):
        for field, value in (('cursor', True), ('launched', 1), ('created', 'yesterday'), ('state', 'new-state'),
                             ('name', ''), ('question', ''), ('path', ''), ('agent', 'x:bad')):
            with self.subTest(field=field):
                identity = self.failed_receipt()
                try:
                    self.damaged(identity, lambda row: row.update({field: value}))
                    self.check(self.store, identity, 'refuse', 'invalid_row')
                finally:
                    with self.store.db:
                        self.store.db.execute('DELETE FROM requests WHERE id=?', (identity,))

    def test_untraced_fields_are_refused(self):
        identity = self.failed_receipt()
        self.damaged(identity, lambda row: row.update(future_capture='not understood'))
        self.check(self.store, identity, 'refuse', 'unknown_fields')

    def test_channel_and_transport_cannot_both_claim_a_row(self):
        identity = self.failed_receipt()
        self.damaged(identity, lambda row: row.update(channel=self.retained_channel(uid())['channel'],
                                                     transport='claude_mod'))
        self.check(self.store, identity, 'refuse', 'conflicting_shape')

    @unittest.skipUnless(messaging.codex_records_checkable(), 'Native Codex transcript identity is unavailable on this platform.')
    def test_recognized_transport_requires_its_own_agent_prefix(self):
        identity = self.codex()
        self.damaged(identity, lambda row: row.update(agent='c:' + uid()))
        self.check(self.store, identity, 'refuse', 'conflicting_shape')

    @unittest.skipUnless(messaging.codex_records_checkable(), 'Native Codex transcript identity is unavailable on this platform.')
    def test_known_fields_from_another_transport_do_not_cross_a_family(self):
        identity = self.codex()
        self.damaged(identity, lambda row: row.update(mod_enrollment=uid()))
        self.check(self.store, identity, 'refuse', 'conflicting_shape')

    def test_unrecognized_runtime_has_no_legacy_fallback(self):
        identity = self.failed_receipt()
        self.damaged(identity, lambda row: row.update(runtime='other'))
        self.check(self.store, identity, 'refuse', 'unrecognized_shape')

    def test_peer_requires_the_saved_admission_not_its_origin_word(self):
        with fixture(peer_fixture.PeerTests) as current:
            current.send()
            identity = current.row()['request_id']
            with current.store.db:
                current.store.db.execute('DELETE FROM peer_requests WHERE transport_id=?', (identity,))
            self.check(current.store, identity, 'refuse', 'peer_without_admission')

    def test_admitted_peer_stays_bridge_owned_when_its_transport_body_is_damaged(self):
        # The immutable admission and today's row validation decide ownership.
        # The existing bridge still handles (and may refuse) the damaged body;
        # owner-only transport-shape rules do not take that request away from it.
        with fixture(peer_fixture.PeerTests) as current:
            current.send()
            original = current.row()
            identity = original['request_id']
            _, clear, admission = self.facts(current.store, identity)
            self.assertEqual(clear, 0)
            self.assertIsNotNone(admission)

            native, client = uid(), uid()
            agent = 'c:' + native
            agents = {agent: dict(runtime='Claude', name='Brook', cwd=current.project)}
            code = current.store.mods.setup_code(19001)
            grant = current.store.mods.call('setup', {'code': code['pair_code']}, agents=agents, port=19001)
            current.store.mods.call('register', dict(native_id=native, project=current.project,
                client_id=client, connection_seq=0, lifecycle_protocol=2), grant['grant'], agents=agents, port=19001)
            enrollment = current.store.mods.active_entry(agent)['id']

            variants = {
                'runtime absent': lambda row: row.pop('runtime'),
                'runtime disagrees with agent': lambda row: row.update(runtime='antigravity'),
                'Claude plugin on Codex agent': lambda row: row.update(runtime='claude', transport='claude_mod',
                    mod_enrollment=enrollment, mod_project=current.project),
                'question absent': lambda row: row.pop('question'),
                'envelope absent': lambda row: row.pop('envelope'),
                'native file fields absent': lambda row: [row.pop(key) for key in ('path', 'device', 'inode', 'cursor')],
            }
            for label, damage in variants.items():
                with self.subTest(damage=label):
                    row = copy.deepcopy(original)
                    damage(row)
                    with current.store.db:
                        current.store.db.execute('UPDATE requests SET data=? WHERE id=?', (json.dumps(row), identity))
                    _, clear, still_admitted = self.facts(current.store, identity)
                    self.assertEqual((clear, still_admitted), (0, admission))
                    self.assertEqual(self.check(current.store, identity, 'peer'), row)

    def test_peer_fields_must_match_every_immutable_admission_binding(self):
        changes = (dict(agent='x:' + uid()), dict(created=123.0), dict(launched=True),
                   dict(bridge_version=2), dict(origin='owner'))
        for change in changes:
            with self.subTest(change=change), fixture(peer_fixture.PeerTests) as current:
                current.send()
                identity = current.row()['request_id']
                row = json.loads(self.facts(current.store, identity)[0])
                row.update(change)
                with current.store.db:
                    current.store.db.execute('UPDATE requests SET data=? WHERE id=?', (json.dumps(row), identity))
                self.check(current.store, identity, 'refuse', 'invalid_peer')

    @unittest.skipUnless(messaging.codex_records_checkable(), 'Native Codex capture is unavailable on this platform.')
    def test_actual_producers_and_worker_transitions_classify_every_persisted_state(self):
        seen = {'owner_codex': set(), 'peer': set()}

        def record(store, identity, kind):
            row = self.check(store, identity, kind)
            seen[kind].add(row['state'])
            return row

        def tick(store, process=None):
            process = process or Mock()
            if process.wait.return_value is not None and not isinstance(process.wait.return_value, int):
                process.wait.return_value = 0
            with patch.object(messaging.subprocess, 'Popen', return_value=process):
                store.tick()

        identity = self.codex()
        record(self.store, identity, 'owner_codex')
        tick(self.store)
        row = record(self.store, identity, 'owner_codex')
        self.append(self.path, 'event_msg', dict(type='task_started', turn_id='fictional-turn'))
        self.append(self.path, 'response_item', dict(type='message', role='user', content=[dict(text=row['envelope'])]))
        tick(self.store)
        record(self.store, identity, 'owner_codex')
        self.append(self.path, 'event_msg', dict(type='task_complete', turn_id='fictional-turn',
            last_agent_message='WATCH_REPLY ' + identity + '\nThe fictional change is sound.'))
        tick(self.store)
        record(self.store, identity, 'owner_codex')

        expired = self.codex()
        tick(self.store)
        created = self.check(self.store, expired, 'owner_codex')['created']
        with patch('time.time', return_value=created + messaging.TTL + 1):
            tick(self.store)
        record(self.store, expired, 'owner_codex')

        unknown = self.codex()
        process = Mock()
        process.wait.return_value = 1
        tick(self.store, process)
        record(self.store, unknown, 'owner_codex')

        failed = self.codex()
        with patch.object(messaging.subprocess, 'Popen', side_effect=OSError('fictional missing executable')):
            self.store.tick()
        record(self.store, failed, 'owner_codex')

        # Observe actual writes, including a private candidate before reconciliation.
        # The owner request is queued before the peer answer, so its cursor must catch up.
        with fixture(peer_fixture.PeerTests) as current:
            current.send()
            peer = current.row()
            current.tick()
            owner = current.store.submit(peer['agent'], 'Owner question', uid(),
                                         {peer['agent']: dict(runtime='Codex')})
            current.tick()
            original = current.store._save

            def saved(value, **kwargs):
                result = original(value, **kwargs)
                if value.get('origin') == 'peer':
                    record(current.store, value['request_id'], 'peer')
                return result

            current.answer(peer)
            with patch.object(current.store, '_save', side_effect=saved):
                current.tick()
            self.assertEqual(current.row()['state'], 'answered')
            self.assertIn(owner['request_id'], {row['request_id'] for row in current.store._rows()})
        self.assertEqual(seen['owner_codex'],
                         {'sending', 'queued', 'awaiting_reply', 'answered', 'expired', 'unknown', 'failed'})
        # This peer scenario specifically checks the private candidate and its
        # publication. It does not claim a complete peer transport state walk.
        self.assertEqual(seen['peer'], {'quarantined', 'answered'})
        self.assertEqual(seen['owner_codex'] | seen['peer'], classifier.STATES)


if __name__ == '__main__':
    unittest.main()
