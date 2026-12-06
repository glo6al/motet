"""Fixed page delivery and isolated Node composer regressions, no provider or homes."""
import os
from pathlib import Path
import shutil
import subprocess
import unittest

from test_dictation_server import actual_scope

ROOT = Path(__file__).resolve().parents[1]


class SelfPageTests(unittest.TestCase):
    def test_nonce_includes_self_views_controller_and_scoped_styles_even_without_optional_modules(self):
        scope = actual_scope()
        body, policy = scope['page_with_nonce'](officer_document_modules=False,
                                               native_agent_modules=False, dictation_modules=False)
        self.assertEqual(body.count(b'<script nonce='), 1)
        self.assertEqual(body.count(b'</script>'), 1)
        self.assertIn(b'root.OfficerSelfClient', body)
        self.assertIn(b'scope.MotetSelfView', body)
        self.assertIn(b'function workspaceSelfTakeApproval()', body)
        self.assertIn(b'.motet-self-reply-chip{', body)
        self.assertLess(body.index(b'root.OfficerSelfClient'), body.index(b'function workspaceSelfClient()'))
        self.assertIn("connect-src 'self'", policy)
        self.assertNotIn('unsafe-eval', policy)

    @unittest.skipUnless(shutil.which('node'), 'Node is needed for the isolated page consumer checks')
    def test_real_composer_and_controller_regressions(self):
        for name in ('test_officer_self_client.js', 'test_officer_self_view.js', 'test_officer_self_page.js'):
            with self.subTest(script=name):
                result = subprocess.run([shutil.which('node'), str(ROOT / 'tests' / name)],
                                        cwd=ROOT, env=os.environ.copy(), capture_output=True,
                                        text=True, timeout=60)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == '__main__':
    unittest.main()
