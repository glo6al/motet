"""Fictional owner reports at the shared checked-answer publication boundary."""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
import motet_fix_reporting as reporting
from motet_fix_store import Store
import officer_prompt
import motet_faults
import private_storage
import engines
import threading
import uuid
import test_officer_capabilities as evidence_fixtures
import server


class ReportingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name) / 'fictional-private-state'
        private_storage.make_private_folder(str(self.home))
        self.folder = ['fictional-code-folder']
        self.names = ['FictionalPrivateName']
        self.store = Store(self.home / 'reports.sqlite3', code_folder=lambda: self.folder[0])
        self.addCleanup(self.store.close)
        self.service = reporting.Service(self.store, version='0.0.0',
            private_names=lambda folder: self.names, path_pattern=server.PATH_RX)
        self.stack = ExitStack(); self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.multiple(server, FIX_SERVICE=self.service,
             SELF_SERVICE=None, SELF_SNAPSHOT=None, ENGINES=None, OFFICER_ROUTING_REVISION=0))

    def staged(self, request='fictional-answer'):
        capture = server.officer_answer_capture(request)
        capture.bug_stage.stage(what='A fictional button fails.', steps='Press the example button.', area='Stage')
        return capture

    def publish(self, capture, *, receipt=True, publication=None, **extra):
        out = {'text': 'A fictional checked answer.', '_self_capture': capture, **extra}
        if receipt: out['receipt'] = {'fictional': True}
        with patch.object(server, 'officer_publication', return_value=publication or {'status': 'valid', 'answer': {'text': out['text']}}):
            return server.officer_publish_answer(out)

    def test_checked_answer_saves_once_without_installed_self(self):
        capture = self.staged()
        self.assertEqual(self.store.list_reports(), [])
        self.publish(capture); self.publish(capture)
        rows = self.store.list_reports()
        self.assertEqual(len(rows), 1); self.assertEqual(rows[0]['count'], 1)
        self.assertEqual(rows[0]['fingerprint'], 'owner:fictional-answer')
        self.assertEqual(rows[0]['evidence']['answer_id'], 'fictional-answer')
        self.assertNotIn('_self_capture', self.publish(capture))

    def test_unchecked_filtered_and_erased_answers_never_save(self):
        for kwargs in ({'receipt': False}, {'verification': 'filtered'}, {'_self_fallback': True},
                       {'publication': {'status': 'filtered', 'warnings': []}}):
            with self.subTest(kwargs=kwargs):
                self.publish(self.staged(), **kwargs)
                self.assertEqual(self.store.list_reports(), [])

    def test_model_change_and_folder_change_discard_reports(self):
        capture = self.staged()
        with patch.object(server, 'OFFICER_ROUTING_REVISION', 1):
            self.assertIn('error', self.publish(capture))
        self.folder[0] = 'another-fictional-folder'
        self.publish(capture); self.assertEqual(self.store.list_reports(), [])
        self.folder[0] = None
        self.assertIsNone(server.officer_answer_capture('another').bug_stage)

    def test_every_field_refuses_private_patterns_before_retaining_anything(self):
        private = ('/Users/' + 'demo/projects/file.txt', '/home/' + 'demo/file.txt',
                   'C:\\Users\\demo\\file.txt', 'fictional' + '@example.invalid',
                   'sk-' + 'test-only-key-shape-012345678901234', 'http://127.0.0.1:19000/x',
                   'FictionalPrivateName', '~/' + 'private/file.txt')
        for key in ('what', 'steps', 'area'):
            for value in private:
                fields = dict(what='A button fails.', steps='Press it.', area='Stage'); fields[key] = value
                stage = self.service.capture('fictional')
                with self.subTest(key=key, pattern=value[:6]):
                    with self.assertRaises(reporting.ReportError): stage.stage(**fields)
                    self.assertEqual(stage.items, ())
        self.assertEqual(self.store.list_reports(), [])

    def test_private_names_are_whole_words_not_parts_of_ordinary_words(self):
        self.names[:] = ['A' + 'rt']
        for text in ('The page does not start.', 'A smart party example.', 'Artistic text.', 'Art_box'):
            with self.subTest(text=text):
                stage = self.service.capture('fictional-whole-word')
                stage.stage(what=text, steps='Press the example button.', area='Stage')
                self.assertEqual(stage.fields['what'], text)
        for text in ('A' + 'rt', 'a' + 'rt', 'A' + 'RT', '(A' + 'rt)', 'A' + 'rt-like'):
            with self.subTest(text=text):
                stage = self.service.capture('fictional-whole-word')
                with self.assertRaises(reporting.ReportError):
                    stage.stage(what=text, steps='Press the example button.', area='Stage')
                self.assertEqual(stage.items, ())

    def test_private_names_match_unicode_normalization_and_i_variants(self):
        self.names[:] = ['FictionalCaf\u00e9', 'FictionalIbis']
        for text in ('FictionalCafe\u0301', 'Fictional\u0131bis', 'Fictional\u0130bis'):
            stage = self.service.capture('fictional')
            with self.subTest(text=text), self.assertRaises(reporting.ReportError):
                stage.stage(what=text, steps='A fictional step.', area='Stage')
            self.assertEqual(stage.items, ())

    def test_privacy_is_rechecked_at_publication_and_reader_failure_refuses(self):
        capture = self.staged(); self.names.append('button')
        self.publish(capture); self.assertEqual(self.store.list_reports(), [])
        with patch.object(self.service, 'private_names', side_effect=OSError('fictional private path')):
            with self.assertRaisesRegex(reporting.ReportError, '^The code folder privacy list could not be checked'):
                self.service.capture('fictional').stage(what='A button fails.', steps='Press it.', area='Stage')

    def test_tool_and_schema_available_only_with_configured_report_stage(self):
        bundle = SimpleNamespace(skills=(), active=False)
        self.assertNotIn('report_bug', [t['name'] for t in officer_prompt.tools_for(bundle)])
        schema = next(t for t in officer_prompt.tools_for(bundle, report_bug=True) if t['name'] == 'report_bug')
        self.assertFalse(schema['input_schema']['additionalProperties'])
        self.assertIn('report_bug', [t['name'] for t in officer_prompt.tools_for(bundle, report_bug=True, subscription=True)])
        def tool(capture, fields):
            result = server.officer_tool_call({'name': 'report_bug', 'id': 'fictional', 'input': fields}, 0, 0, 100,
                evidence=SimpleNamespace(_officer_self_capture=capture), budget=None, aliases=None,
                registry=None, remember=None, pending_results=[], staged=[], actions=[], instructions=None,
                end=0, removed=None)[0]
            return json.loads(result['content'])
        capture = server.officer_answer_capture('tool-answer')
        self.assertTrue(tool(capture, dict(what='A button fails.', steps='Press it.', area='Stage'))['staged'])
        self.assertEqual(self.store.list_reports(), [])
        self.folder[0] = None
        self.assertIn('error', tool(server.officer_answer_capture('off'), {}))

    def test_shared_exchange_keeps_bug_capture_for_publication(self):
        capture = self.staged()
        with patch.object(server, '_officer_exchange_live', return_value={'receipt': {'fictional': True}}):
            result = server.officer_exchange([], None, _self_capture=capture)
        self.assertIs(result['_self_capture'], capture)

    def test_handler_labels_and_error_hook_are_wired_without_client_details(self):
        capture = Mock()
        for verb in ('GET', 'POST'):
            handler = SimpleNamespace(path='/officer/self/proposal?private=sentinel', officer_self_http=Mock())
            with patch.object(server, 'FAULT_CAPTURE', capture):
                getattr(server.H, 'do_' + verb)(handler)
            capture.set_request.assert_called_with(verb, handler.path)
        original = Mock()
        with patch.object(server, 'FAULT_CAPTURE', capture), patch('http.server.ThreadingHTTPServer.handle_error', original):
            server.Server.handle_error(object.__new__(server.Server), object(), ('fictional-address', 1))
        capture.record_request.assert_called_once_with((None, None, None))
        original.assert_called_once()

    def test_real_fault_hooks_persist_structured_evidence_only(self):
        capture = motet_faults.Capture(self.service.record_fault)
        sentinel = '/home/' + 'fictional/private.txt fictional' + '@example.invalid'
        namespace = {'sentinel': sentinel}
        try:
            exec(compile('def fictional_fail():\n    raise ValueError(sentinel)\nfictional_fail()\n',
                         server.__file__, 'exec'), namespace)
        except ValueError:
            info = sys.exc_info()
        capture.set_request('GET', '/api/new-chat/folders/' + 'sentinel-project-slug')
        with patch.object(server, 'FAULT_CAPTURE', capture), patch('http.server.ThreadingHTTPServer.handle_error'), \
                patch.object(server.sys, 'exc_info', return_value=info):
            listener = object.__new__(server.Server)
            for _ in range(2):
                capture.set_request('GET', '/api/new-chat/folders/' + 'sentinel-project-slug')
                server.Server.handle_error(listener, None, ('private-client', 1))
        rows = self.store.list_reports()
        self.assertEqual(len(rows), 1); self.assertEqual(rows[0]['count'], 2)
        self.assertEqual(rows[0]['evidence']['label'], 'GET other')
        self.assertEqual(rows[0]['evidence']['occurrences'][-1]['frames'][-1]['file'], 'src/server.py')
        with patch.object(server, 'FAULT_CAPTURE', capture), patch.object(server.threading, 'excepthook', lambda args: None):
            server.install_fault_hooks()
            server.threading.excepthook(SimpleNamespace(exc_type=info[0], exc_traceback=info[2],
                exc_value=info[1], thread=SimpleNamespace(name='sentinel-thread-name')))
        self.assertEqual(len(self.store.list_reports()), 2)
        raw = (self.home / 'reports.sqlite3').read_bytes()
        for text in (sentinel, 'sentinel-project-slug', 'sentinel-thread-name', 'private-client', str(self.home)):
            self.assertNotIn(text.encode(), raw)

    def test_fake_api_and_native_tool_calls_stage_until_checked_publication(self):
        f = evidence_fixtures.OfficerCapabilityTests(); f.setUp(); self.addCleanup(f.tearDown)
        turns = [{'role': 'user', 'content': 'A fictional button is broken.'}]
        fields = dict(what='A button fails.', steps='Press the example button.', area='Stage')
        for source in ('api', 'claude', 'codex'):
            with self.subTest(source=source):
                request = str(uuid.uuid4())
                if source == 'api':
                    calls = []
                    def api(body, **kwargs):
                        calls.append(body)
                        if len(calls) == 1:
                            self.assertIn('report_bug', {t['name'] for t in body['tools']})
                            return evidence_fixtures.message([evidence_fixtures.tool('report_bug', fields)])
                        return evidence_fixtures.message([{'type': 'text', 'text': 'A fictional answer.'}], 'end_turn')
                    out = server.officer_exchange(turns, api,
                        model_snapshot=(evidence_fixtures.MODEL, False), history_request_id=request)
                else:
                    choice = dict(source=source, model='fictional-model', effort='steady',
                                  display_name='Fictional model', effort_label='Steady')
                    manager = SimpleNamespace(lock=threading.RLock(), generation=1, choice=choice,
                                              providers={source: Mock()})
                    def run(*args, **kwargs):
                        self.assertIn('report_bug', {t['name'] for t in args[7]})
                        self.assertTrue(args[8]('report_bug', fields)['staged'])
                        return {'result': 'A fictional answer.'}
                    with patch.object(server, 'ENGINES', manager), patch.object(engines, 'run_' + source, side_effect=run):
                        out = server.officer_exchange(turns, None, engine=(choice, 1), history_request_id=request)
                self.assertNotIn('error', out)
                self.assertIsNone(self.store.admission(request))
                self.assertEqual(out['_self_capture'].bug_stage.request_id, request)
                # The provider fixtures have already exercised the real answer checker.
                # Repeated publication uses the durable answer-id admission.
                with patch.object(server, 'officer_publication', return_value={'status': 'valid', 'answer': {'text': out['text']}}), \
                        patch.object(server, 'officer_selection', return_value=out['_self_selection']):
                    server.officer_publish_answer(out); server.officer_publish_answer(out)
                self.assertEqual(self.store.admission(request)['status'], 'admitted')
                self.assertEqual(self.store.admission(request)['report']['count'], 1)

    def test_background_hook_chains_original_and_installs_once(self):
        previous, capture = Mock(), Mock()
        with patch.object(server.threading, 'excepthook', previous), patch.object(server, 'FAULT_CAPTURE', capture):
            server.install_fault_hooks(); installed = server.threading.excepthook
            server.install_fault_hooks(); self.assertIs(server.threading.excepthook, installed)
            args = object(); installed(args)
            capture.record_thread.assert_called_once_with(args); previous.assert_called_once_with(args)


if __name__ == '__main__': unittest.main()
