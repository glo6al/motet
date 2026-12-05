"""Release digests and LF checkout bytes, using only a disposable local repository."""
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import officer_prompt

ROOT = Path(__file__).resolve().parents[1]


class CatalogTests(unittest.TestCase):
    def test_seed_catalog_covers_exact_current_bytes_and_legacy_classifiers(self):
        catalog = json.loads((ROOT / 'motet/TEMPLATE_DIGESTS.json').read_text(encoding='utf-8'))
        self.assertEqual(catalog['schema'], 1)
        for name, expected in catalog['current'].items():
            with self.subTest(name=name):
                self.assertEqual(hashlib.sha256((ROOT / 'motet' / name).read_bytes()).hexdigest(), expected)
                self.assertIn(expected, catalog['shipped'][name])
        for name in ('INSTRUCTIONS.md', 'VOCABULARY.md', *['skills/' + n + '.md' for n in ('shift-report','stuck-agent','conflict-check','handover','watch-rule')]):
            expected = hashlib.sha256((ROOT / 'motet/legacy' / name).read_bytes()).hexdigest()
            self.assertIn(expected, catalog['shipped'][name])
        built_path = ROOT / 'motet/BUILT.md'
        built = built_path.read_text(encoding='utf-8') if built_path.exists() else 'Active cards: shift-report, stuck-agent, conflict-check, handover, watch-rule\n'
        for card in officer_prompt.parse_active_cards(built): self.assertIn('skills/' + card + '.md', catalog['current'])

    @unittest.skipUnless(shutil.which('git'), 'Git checkout test')
    def test_autocrlf_checkout_retains_digests_built_and_legacy_lf(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            shutil.copytree(ROOT / 'motet', folder / 'motet')
            shutil.copyfile(ROOT / '.gitattributes', folder / '.gitattributes')
            built = folder / 'motet/BUILT.md'
            if not built.exists():
                built.write_bytes(b'Built powers\nActive cards: shift-report, stuck-agent, conflict-check, handover, watch-rule\n')
            before = {p.relative_to(folder): p.read_bytes() for p in (folder / 'motet').rglob('*') if p.is_file()}
            def git(*args):
                value = subprocess.run(['git','-C',str(folder),*args],capture_output=True,timeout=30)
                self.assertEqual(value.returncode,0,value.stderr.decode(errors='replace'))
            git('init','-q'); git('config','core.autocrlf','true'); git('add','.gitattributes','motet')
            shutil.rmtree(folder / 'motet'); git('checkout-index','--all','--force')
            for name, raw in before.items():
                with self.subTest(name=str(name)): self.assertEqual((folder / name).read_bytes(), raw)
            self.assertEqual(officer_prompt.parse_active_cards(built.read_text(encoding='utf-8')),
                             ('shift-report', 'stuck-agent', 'conflict-check', 'handover', 'watch-rule'))


if __name__ == '__main__': unittest.main()
