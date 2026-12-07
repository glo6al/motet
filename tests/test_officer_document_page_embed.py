"""Nonce delivery seam without importing or starting the application server."""
import ast
import json
import os
from pathlib import Path
import secrets
import tempfile
import threading
import unittest


class EmbedTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        (self.root / 'web').mkdir()
        self.html = self.root / 'web' / 'index.html'
        self.pending = self.root / 'web' / 'officer-document-pending.js'
        self.client = self.root / 'web' / 'officer-documents-client.js'
        self.html.write_text('<html><style>body{}</style><script>const app = true;</script></html>')
        self.pending.write_text('function createOfficerDocumentPending() { return {}; }')
        self.client.write_text('function createOfficerDocumentsClient() { return {}; }')
        self.self_view = self.html.parent / 'officer-self-view.js'
        self.self_client = self.html.parent / 'officer-self-client.js'
        self.self_style = self.html.parent / 'officer-self.css'
        self.self_view.write_text('const MotetSelfView = {};')
        self.self_client.write_text('const OfficerSelfClient = {};')
        self.self_style.write_text('.motet-self-card{}')
        self.fix_view = self.html.parent / 'motet-fix-view.js'
        self.fix_client = self.html.parent / 'motet-fix-client.js'
        self.fix_style = self.html.parent / 'motet-fix.css'
        self.fix_view.write_text('const MotetFixView = {};')
        self.fix_client.write_text('const MotetFixClient = {};')
        self.fix_style.write_text('.motet-fix-card{}')
        source = Path(__file__).resolve().parents[1] / 'src' / 'server.py'
        module = ast.parse(source.read_text())
        method = next(n for n in module.body if isinstance(n, ast.FunctionDef) and n.name == 'page_with_nonce')
        scope = {'os': os, 'secrets': secrets, 'HERE': str(self.root), 'PORT': 18801,
                 'UI_CSP': "script-src 'nonce-%s' http://127.0.0.1:%d/dictation-worklet.js http://localhost:%d/dictation-worklet.js"}
        exec(compile(ast.Module(body=[method], type_ignores=[]), str(source), 'exec'), scope)
        # This seam isolates attachment embedding; dictation has real-HTTP coverage separately.
        self.render = lambda **options: scope['page_with_nonce'](dictation_modules=False, **options)

    def tearDown(self):
        self.temp.cleanup()

    def test_one_nonce_covers_both_fixed_modules_and_page_with_fresh_response(self):
        first, policy = self.render()
        self.assertEqual(first.count(b'<script nonce='), 1)
        self.assertEqual(first.count(b'</script>'), 1)
        nonce = first.split(b'nonce="')[1].split(b'"')[0].decode()
        expected = (b'<script nonce="%s">\n' % nonce.encode() + self.pending.read_bytes() + b'\n;\n' +
                    self.client.read_bytes() + b'\n;\n' + self.self_view.read_bytes() + b'\n;\n' +
                    self.self_client.read_bytes() + b'\n;\n' + self.fix_view.read_bytes() + b'\n;\n' +
                    self.fix_client.read_bytes() + b'\n;\n')
        expected_page = self.html.read_bytes().replace(b'</style>', self.self_style.read_bytes() + b'\n</style>', 1)
        expected_page = expected_page.replace(b'</style>', self.fix_style.read_bytes() + b'\n</style>', 1)
        self.assertEqual(first, expected_page.replace(b'<script>', expected))
        self.assertIn(nonce, policy)
        self.assertNotEqual(first, self.render()[0])

    def test_invalid_module_or_page_fails_closed(self):
        for module in (self.pending, self.client, self.self_view, self.self_client, self.fix_view, self.fix_client):
            valid = module.read_bytes()
            for invalid in (b'// </script>', b'// </ScRiPt>', b'x' * 200001):
                with self.subTest(module=module.name, size=len(invalid)):
                    module.write_bytes(invalid)
                    with self.assertRaises(RuntimeError):
                        self.render()
            module.write_bytes(valid)
        for style in (self.self_style, self.fix_style):
            valid_style = style.read_bytes()
            for invalid in (b'/* </style> */', b'/* </StYlE> */', b'x' * 200001):
                with self.subTest(style=style.name, size=len(invalid)):
                    style.write_bytes(invalid)
                    with self.assertRaises(RuntimeError):
                        self.render()
            style.write_bytes(valid_style)
        self.html.write_text('<script></script><script></script>')
        with self.assertRaises(RuntimeError): self.render()

    def test_native_agent_modules_are_opt_in_under_the_same_nonce(self):
        names = ('journal', 'client', 'page')
        modules = [self.html.parent / f'native-agent-attachments-{name}.js' for name in names]
        for name, module in zip(names, modules):
            module.write_text(f'// native {name} sentinel')
        default_page, _ = self.render()
        native_page, policy = self.render(native_agent_modules=True)
        self.assertEqual(native_page.count(b'<script nonce='), 1)
        nonce = native_page.split(b'nonce="')[1].split(b'"')[0].decode()
        self.assertIn(nonce, policy)
        markers = [module.read_bytes() for module in modules]
        self.assertTrue(all(marker not in default_page for marker in markers))
        self.assertIn(b'\n;\n'.join(markers), native_page)
        modules[-1].write_bytes(b'// </script>')
        with self.assertRaises(RuntimeError): self.render(native_agent_modules=True)
        self.assertNotIn(markers[-1], self.render()[0])

    def test_saved_model_discovery_never_loads_catalogue_or_changes_selection(self):
        source = Path(__file__).resolve().parents[1] / 'src' / 'server.py'
        module = ast.parse(source.read_text())
        handler = next(n for n in module.body if isinstance(n, ast.ClassDef) and n.name == 'H')
        method = next(n for n in handler.body if isinstance(n, ast.FunctionDef) and n.name == 'officer_models_http')
        document_selection = next(n for n in module.body if isinstance(n, ast.FunctionDef)
                                  and n.name == 'officer_document_selected_model')
        def forbidden_call(*args): raise AssertionError('No catalogue or selection mutation permitted')
        scope = {'json': json, 'OFFICER_LOCK': threading.RLock(), 'OFFICER_MODEL': 'claude-haiku-5-5',
                 'ENGINE_CHOICE': None, 'AUTOMATIC': '@automatic',
                 'OFFICER_MODEL_ERROR': '', 'officer_catalog': forbidden_call, 'select_officer_model': forbidden_call,
                 'attachment_availability': lambda: (False, False, 'Sending files is turned off in this Motet.')}
        exec(compile(ast.Module(body=[document_selection, method], type_ignores=[]), str(source), 'exec'), scope)
        class Request:
            path = '/officer/model-selection'
            headers = {'X-Live-Room-Key': 'fictional-owner'}
            allowed = True
            def host_ok(self): return self.allowed
            def owner_keyed(self): return self.keyed(self.headers.get('X-Live-Room-Key', ''))

            def keyed(self, key): return self.allowed and key == 'fictional-owner'
            def send(self, code, body, kind=None, extra=()): return code, body, extra
        req = Request()
        code, body, extra = scope['officer_models_http'](req, 'GET')
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(body), {'schemaVersion': 1, 'selected_model': 'claude-haiku-5-5',
                                          'selection_available': True, 'attachments_enabled': False, 'documents_enabled': False,
                                          'attachments_reason': 'Sending files is turned off in this Motet.'})
        self.assertIn(('Cache-Control', 'no-store'), extra)
        for provider in ('claude', 'codex'):
            choice = {'source': provider, 'model': 'fictional-plan-model', 'effort': None}
            scope['ENGINE_CHOICE'] = choice.copy()
            scope['OFFICER_MODEL_ERROR'] = 'An earlier API selection is unavailable.'
            code, body, extra = scope['officer_models_http'](req, 'GET')
            self.assertEqual(code, 200)
            value = json.loads(body)
            self.assertEqual(value['selected_model'], '@automatic')
            self.assertTrue(value['selection_available'])
            self.assertFalse(value['documents_enabled'])
            self.assertEqual(scope['ENGINE_CHOICE'], choice)
            self.assertEqual(scope['OFFICER_MODEL'], 'claude-haiku-5-5')
        req.allowed = False
        self.assertEqual(scope['officer_models_http'](req, 'GET')[0], 403)
        self.assertEqual(scope['OFFICER_MODEL'], 'claude-haiku-5-5')


if __name__ == '__main__': unittest.main()
