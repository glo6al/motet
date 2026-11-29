"""Content-free answer-check diagnostics at the log and durable history boundaries."""
import contextlib
import copy
import io
import json
import unittest
from unittest.mock import patch

import test_officer_capabilities as fixtures
from test_officer_capabilities import message, tool
import server
from officer_evidence import EvidenceSession


QUESTION = 'Private question about the confidential launch.'
CHAT = 'Confidential Chat Label'
RECORD = 'Private source body with confidential launch details.'
ANSWER = 'A private narrative derived from the source.'


class CheckDiagnosticTests(unittest.TestCase):
    def setUp(self):
        self.f = fixtures.OfficerCapabilityTests()
        self.f.setUp()
        self.addCleanup(self.f.tearDown)
        self.f.add(RECORD, name=CHAT, stamp=self.f.now)
        self.f.settle_archive()
        server.AGENTS['x:demo-ada'] = dict(name=CHAT, runtime='Codex')
        server.LOG.append(dict(seq=0, agent='x:demo-ada', kind='say', text=RECORD, ts=self.f.now))

    def model(self, body):
        if body['tools'] == server.DISPATCH_TOOLS:
            return message([], 'end_turn')
        if len(self.f.calls) == 2:
            return message([tool('evidence_query', self.f.query())])
        return message([self.f.finish(self.f.supplied(body)[0], text=ANSWER, include_quantity=False)])

    def run_logged(self, reason, tools, model=None):
        stream = io.StringIO()
        with contextlib.redirect_stdout(stream):
            result = self.f.execute(model or self.model, ask=True,
                                    turns=[dict(role='user', content=QUESTION)])
        rows = self.f.history.db.execute('SELECT payload FROM officer_entries WHERE request_id=?',
                                        (result['request_id'],)).fetchall()
        self.assertEqual(len(rows), 1, result)
        saved = json.loads(rows[0][0])
        diagnostic = saved['check_failure']
        self.assertEqual(diagnostic, dict(reason=reason, tools=sorted(tools)))
        lines = stream.getvalue().splitlines()
        self.assertEqual(len(lines), 1, lines)
        self.assertTrue(lines[0].startswith('motet_answer_check '), lines)
        self.assertEqual(json.loads(lines[0].removeprefix('motet_answer_check ')), diagnostic)
        self.assertNotIn('_check_failure', result)
        encoded = json.dumps(diagnostic)
        self.assertLess(len(encoded), 1200)
        for private in (QUESTION, CHAT, RECORD, ANSWER, 'x:demo-ada'):
            self.assertNotIn(private, encoded)
            self.assertNotIn(private, stream.getvalue())
        return result, saved

    def test_prepare_pending_missing_source_records_exact_check(self):
        original = server.officer_tool
        def model(body):
            if body['tools'] == server.DISPATCH_TOOLS:
                return message([], 'end_turn')
            return message([tool('list_agents', {}, 'agents'), tool('events_since', {'minutes': 30}, 'recent')])
        # Only trim after the numbered read: list_agents itself has no refs.
        def numbered_read(name, *args, **kwargs):
            result = original(name, *args, **kwargs)
            if name == 'events_since':
                server.LOG.clear()
            return result
        with patch.object(server, 'officer_tool', side_effect=numbered_read):
            result, _ = self.run_logged('prepare_pending_refs:pending_source_unavailable',
                                        ['list_agents', 'events_since'], model)
        self.assertEqual(result['verification'], 'unavailable')

    def test_current_validation_records_exact_check(self):
        original = EvidenceSession.validate
        def invalidate(evidence):
            if evidence.pending:
                return dict(valid=False, reason='invalid_references')
            return original(evidence)
        with patch.object(EvidenceSession, 'validate', invalidate):
            self.run_logged('current:validate_not_valid', ['evidence_query'])

    def test_current_dependency_revision_records_exact_check(self):
        original = EvidenceSession.current_generation
        def regress(evidence):
            result = original(evidence)
            if getattr(evidence, '_officer_archive_dependencies', []):
                return dict(result, erasure=result['erasure'] - 1)
            return result
        def model(body):
            if body['tools'] == server.DISPATCH_TOOLS:
                return message([], 'end_turn')
            return message([tool('search_history', {'query': 'confidential'})])
        with patch.object(EvidenceSession, 'current_generation', regress):
            self.run_logged('current:dependency_erasure', ['search_history'], model)

    def test_evidence_answer_validation_records_exact_check(self):
        original = server.officer_evidence_answer
        def invalid(checked, evidence, *args, **kwargs):
            with patch.object(evidence, 'validate', return_value=dict(valid=False, reason='invalid_references')):
                return original(checked, evidence, *args, **kwargs)
        with patch.object(server, 'officer_evidence_answer', side_effect=invalid):
            self.run_logged('evidence_answer:not_valid', ['evidence_query', 'finish_answer'])

    def test_receipt_size_records_exact_check(self):
        with patch.object(server, 'sign_receipt', side_effect=ValueError(RECORD)):
            self.run_logged('size', ['evidence_query', 'finish_answer'])

    def prepared_answer(self):
        def model(body):
            if len(self.f.calls) == 1:
                return message([tool('evidence_query', self.f.query())])
            return message([self.f.finish(self.f.supplied(body)[0], text=ANSWER, include_quantity=False)])
        result = self.f.execute(model)
        self.assertTrue(result.get('evidence_checked'), result)
        return result

    def test_publication_unavailable_records_exact_check_and_tools(self):
        prepared = self.prepared_answer()
        state = self.f.history.evidence_state()
        with patch.object(server, '_officer_ask_live', return_value=copy.deepcopy(prepared)), \
             patch.object(self.f.history, 'evidence_state', return_value=dict(state, erasure=-1)):
            result, _ = self.run_logged('publication:unavailable', ['evidence_query', 'finish_answer'])
        self.assertEqual(result['verification'], 'unavailable')

    def test_publication_deletion_records_tools_and_does_not_repeat_erased_content(self):
        prepared = self.prepared_answer()
        # Delete first, then record a fresh question. Erasure correctly removes
        # any earlier officer history; this test must not recreate those rows.
        deletion = self.f.history.delete(all=True)
        self.f.history.activate(deletion['capture_epoch'])
        with patch.object(server, '_officer_ask_live', return_value=copy.deepcopy(prepared)):
            result, saved = self.run_logged('publication:filtered', ['evidence_query', 'finish_answer'])
        self.assertEqual(result['verification'], 'filtered')
        self.assertNotIn(RECORD, result['text'])
        self.assertNotIn(ANSWER, saved['answer'])

    def test_late_publication_failure_updates_the_existing_history_entry(self):
        prepared = self.f.execute(self.model, ask=True,
                                  turns=[dict(role='user', content=QUESTION)])
        self.assertTrue(prepared.get('evidence_checked'), prepared)
        original = self.f.history.db.execute('SELECT payload FROM officer_entries WHERE request_id=?',
                                            (prepared['request_id'],)).fetchone()
        self.assertNotIn('check_failure', json.loads(original[0]))
        state = self.f.history.evidence_state()
        stream = io.StringIO()
        with contextlib.redirect_stdout(stream), \
             patch.object(self.f.history, 'evidence_state', return_value=dict(state, erasure=-1)):
            assessed = server.officer_publication(prepared['receipt'], prepared['text'])
        self.assertEqual(assessed['status'], 'unavailable')
        rows = self.f.history.db.execute('SELECT payload FROM officer_entries WHERE request_id=?',
                                        (prepared['request_id'],)).fetchall()
        self.assertEqual(len(rows), 1)
        saved = json.loads(rows[0][0])
        expected = dict(reason='publication:unavailable', tools=['evidence_query', 'finish_answer'])
        self.assertEqual(saved['check_failure'], expected)
        self.assertEqual(saved['answer'], json.loads(original[0])['answer'])
        lines = stream.getvalue().splitlines()
        self.assertEqual(len(lines), 1)
        self.assertEqual(json.loads(lines[0].removeprefix('motet_answer_check ')), expected)
        for private in (QUESTION, CHAT, RECORD, ANSWER):
            self.assertNotIn(private, lines[0])

    def test_late_publication_failure_never_recreates_an_erased_entry(self):
        prepared = self.f.execute(self.model, ask=True,
                                  turns=[dict(role='user', content=QUESTION)])
        self.assertTrue(prepared.get('evidence_checked'), prepared)
        self.assertEqual(self.f.history.db.execute('SELECT count(*) FROM officer_entries').fetchone()[0], 1)
        self.f.history.delete(all=True)
        stream = io.StringIO()
        with contextlib.redirect_stdout(stream):
            assessed = server.officer_publication(prepared['receipt'], prepared['text'])
        self.assertEqual(assessed['status'], 'filtered')
        self.assertEqual(self.f.history.db.execute('SELECT count(*) FROM officer_entries').fetchone()[0], 0)
        lines = stream.getvalue().splitlines()
        self.assertEqual(len(lines), 1)
        self.assertEqual(json.loads(lines[0].removeprefix('motet_answer_check ')),
                         dict(reason='publication:filtered', tools=['evidence_query', 'finish_answer']))
        self.assertNotIn(RECORD, assessed['answer']['text'])
        self.assertNotIn(ANSWER, assessed['answer']['text'])

    def test_malformed_publication_receipts_fail_safely(self):
        generation = server.officer_evidence_session().generation()
        receipts = [None, {'payload': None},
                    server.sign_receipt(ANSWER, None, generation, server.BOOT)]
        for receipt in receipts:
            with self.subTest(receipt=receipt):
                stream = io.StringIO()
                with contextlib.redirect_stdout(stream):
                    assessed = server.officer_publication(receipt, ANSWER)
                self.assertEqual(assessed['status'], 'invalid')
                self.assertFalse(assessed['valid'])
                lines = stream.getvalue().splitlines()
                self.assertEqual(len(lines), 1)
                self.assertEqual(json.loads(lines[0].removeprefix('motet_answer_check ')),
                                 dict(reason='publication:invalid', tools=[]))
                self.assertNotIn(ANSWER, stream.getvalue())

    def test_failure_immediately_after_model_return_includes_its_new_tools(self):
        returned = [False]
        original = EvidenceSession.validate
        def invalidate(evidence):
            return dict(valid=False, reason='invalid_references') if returned[0] else original(evidence)
        def model(body):
            if body['tools'] == server.DISPATCH_TOOLS:
                return message([], 'end_turn')
            returned[0] = True
            return message([tool('list_agents', {}, 'agents'),
                            tool('search_events', {'text': RECORD}, 'search')])
        with patch.object(EvidenceSession, 'validate', invalidate), \
             patch.object(server, 'officer_tool', side_effect=AssertionError('No tool may execute after invalidation.')):
            result, _ = self.run_logged('current:validate_not_valid', ['list_agents', 'search_events'], model)
        self.assertEqual(result['verification'], 'unavailable')
        self.assertEqual(len(self.f.calls), 2)

    def test_malicious_diagnostic_labels_are_content_free_in_both_places(self):
        def fail(*args, **kwargs):
            return server.officer_check_failure(dict(text='An answer could not be checked.'),
                                                'validate_pending:' + RECORD,
                                                tools=['search_events', CHAT, QUESTION, ANSWER, {'record': RECORD}] * 100)
        with patch.object(server, '_officer_ask_live', side_effect=fail):
            self.run_logged('fallback:unknown', ['search_events', 'unknown_tool'])

    def test_durable_boundary_sanitizes_forged_diagnostic_again(self):
        forged = dict(text='An answer could not be checked.',
                      _check_failure=dict(reason=RECORD, tools=['events_since', CHAT] * 500))
        with patch.object(server, '_officer_ask_live', return_value=forged):
            result = self.f.execute(self.model, ask=True)
        row = self.f.history.db.execute('SELECT payload FROM officer_entries WHERE request_id=?',
                                       (result['request_id'],)).fetchone()
        self.assertEqual(json.loads(row[0])['check_failure'],
                         dict(reason='fallback:unknown', tools=['events_since', 'unknown_tool']))


def pending_failure(reason):
    def test(self):
        original = EvidenceSession.validate_pending
        def invalid(evidence, results):
            if results:
                return dict(valid=False, reason=reason)
            return original(evidence, results)
        with patch.object(EvidenceSession, 'validate_pending', invalid):
            self.run_logged('validate_pending:' + reason, ['evidence_query'])
    return test


for _reason in ('pending_source_unavailable', 'pending_quantity_changed',
                'invalid_pending_results', 'invalid_pending_references'):
    setattr(CheckDiagnosticTests, 'test_validate_pending_' + _reason, pending_failure(_reason))


if __name__ == '__main__':
    unittest.main()
