"""End-to-end owner consent and immutable startup generations in disposable homes."""
from contextlib import contextmanager
import json
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
import officer_self
import officer_prompt
import motet_self_history as history
import test_motet_self as fixtures


@contextmanager
def installation():
    fixture = fixtures.WriterTests('runTest'); fixture.setUp()
    try: yield fixture
    finally: fixture.doCleanups()


class LifecycleTests(unittest.TestCase):
    def test_process_stays_legacy_then_pins_each_generation_until_restart(self):
        with installation() as f:
            running = officer_self.load(home=str(f.home), release_root=str(f.release))
            self.assertEqual(running.state, 'legacy')
            preview = f.plan(); self.assertEqual(running.state, 'legacy')
            f.confirm(preview); self.assertEqual(running.state, 'legacy')
            one = officer_self.load(home=str(f.home), release_root=str(f.release))
            self.assertEqual(one.running_generation, 1)
            one_text = one.bundle.system
            f.edit('IDENTITY.md', 'Fictional identity: amber lantern.\n'); f.scan()
            plan = f.plan('activate', {'changes': {'IDENTITY.md': 2}}); f.confirm(plan)
            self.assertEqual(one.bundle.system, one_text)
            self.assertEqual(one.status()['waiting_generation'], 2)
            two = officer_self.load(home=str(f.home), release_root=str(f.release))
            self.assertEqual(two.running_generation, 2); self.assertIn('amber lantern', two.bundle.system)
            f.confirm(f.plan('repair', {'to': 1}))
            self.assertIn('amber lantern', two.bundle.system)
            three = officer_self.load(home=str(f.home), release_root=str(f.release))
            self.assertEqual(three.running_generation, 3); self.assertEqual(three.bundle.system, one_text)

    def test_real_current_bundle_validates_for_both_engine_transports(self):
        with installation() as f:
            catalog = json.loads((ROOT / 'motet/TEMPLATE_DIGESTS.json').read_text(encoding='utf-8'))
            f.files = {n: (ROOT / 'motet' / n).read_bytes().decode() for n in catalog['current']}
            f.catalog['current'] = {n: history.sha256(text) for n, text in f.files.items()}
            f.catalog['shipped'] = {n: [sha] for n, sha in f.catalog['current'].items()}
            f.write_release()
            (f.source / 'BUILT.md').write_text('Built powers\nActive cards: shift-report, stuck-agent, conflict-check, handover, watch-rule\n')
            f.install()
            snapshot = officer_self.load(home=str(f.home), release_root=str(f.release))
            self.assertEqual(snapshot.state, 'active', snapshot.reason)
            self.assertEqual(len(snapshot.bundle.skills), 5)
            self.assertEqual(len(snapshot.texts), len(catalog['current']))
            for windows in (False, True):
                self.assertTrue(officer_prompt.validate_candidate(snapshot.texts, snapshot.built_text, windows=windows)['ok'])
            self.assertIn("BUILT.md decides which powers exist; if anything above describes one it doesn't list, say it isn't built yet.", snapshot.bundle.system)
            self.assertIn('Anything about the stage still needs its evidence.', snapshot.bundle.system)
            self.assertEqual(officer_self.check(home=str(f.home), release_root=str(f.release))['disk_state'], 'active')


if __name__ == '__main__': unittest.main()
