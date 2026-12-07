"""Fixed page assets and isolated owner fix-card integration, with fictional data."""
import os
from pathlib import Path
import shutil
import subprocess
import unittest

from test_dictation_server import actual_scope

ROOT = Path(__file__).resolve().parents[1]


class FixPageTests(unittest.TestCase):
    def test_nonce_contains_exact_fix_assets_without_optional_modules(self):
        scope = actual_scope()
        body, policy = scope['page_with_nonce'](officer_document_modules=False,
                                               native_agent_modules=False, dictation_modules=False)
        self.assertEqual(body.count(b'<script nonce='), 1)
        self.assertEqual(body.count(b'</script>'), 1)
        self.assertNotIn(b'<script src=', body)
        entry = body.index(b'function workspaceFixClient()')
        for name in ('motet-fix-client.js', 'motet-fix-view.js'):
            with self.subTest(asset=name):
                source = (ROOT / 'src' / 'web' / name).read_bytes().replace(b'\r\n', b'\n')
                self.assertIn(source, body)
                self.assertLess(body.index(source), entry)
        styles = (ROOT / 'src' / 'web' / 'motet-fix.css').read_bytes().replace(b'\r\n', b'\n')
        self.assertIn(styles, body)
        self.assertIn("connect-src 'self'", policy)
        self.assertNotIn('unsafe-eval', policy)

    @unittest.skipUnless(shutil.which('node'), 'Node is needed for isolated page integration checks')
    def test_actual_fix_client_view_and_page(self):
        for name in ('test_motet_fix_client.js', 'test_motet_fix_view.js', 'test_motet_fix_page.js'):
            with self.subTest(script=name):
                result = subprocess.run([shutil.which('node'), str(ROOT / 'tests' / name)],
                                        cwd=ROOT, env=os.environ.copy(), capture_output=True,
                                        text=True, timeout=60)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == '__main__':
    unittest.main()
