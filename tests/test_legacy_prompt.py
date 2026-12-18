"""Release-byte goldens and local-edit upgrades without provider programs."""
import copy
import hashlib
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import engines
import officer_instructions as instructions
import officer_prompt as prompt

ROOT = Path(__file__).resolve().parents[1]
CLOCK = {'now': '2026-01-02T12:00:00+00:00', 'today': '2026-01-02', 'yesterday': '2026-01-01',
         'timezone': 'UTC', 'basis': 'Motet server OS local calendar'}
CONTEXT = json.dumps({'current': {'scope': 'room'}, 'turn_contexts': []})
HINTS = ['deck:' + 'a' * 64]
CHOICE = dict(model='fictional-orbit', display_name='Fictional Orbit', effort='steady')
BUILT = 'Built powers\nActive cards: shift-report, stuck-agent, conflict-check, handover, watch-rule\n'


class LegacyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / 'motet'
        shutil.copytree(ROOT / 'motet', self.root)
        self.setting = patch.object(instructions, '_OFFICER_DIR', self.root)
        self.setting.start(); self.addCleanup(self.setting.stop)

    def capture(self):
        bundle = instructions.load_instructions()
        system = prompt.render_system(bundle, CLOCK, CONTEXT, HINTS)
        developer = prompt.render_system(bundle, CLOCK, CONTEXT, HINTS, codex=True)
        tools = prompt.tools_for(bundle)
        sub = prompt.tools_for(bundle, subscription=True)
        keys = engines.RunKeys(lambda: 1)
        key, run = keys.open(1, time.monotonic() + 30, sub, lambda *a: None)
        try: listing = keys.dispatch(key, run['id'], 1, 'tools/list', {})
        finally: keys.close(key)
        return {'system': system, 'developer_arg': 'developer_instructions=' + engines.toml_string(developer + engines.choice_identity(CHOICE)),
                'system_file': system + engines.choice_identity(CHOICE), 'tools_list': listing,
                'allowed_tools': ','.join('mcp__motet__' + t['name'] for t in sub), 'api_tools': tools,
                'skills': {s.skill: instructions.load_skill(bundle, {'skill': s.skill}) for s in bundle.skills}}

    def test_release_032_real_prompt_and_mcp_goldens_all_rosters(self):
        expected = json.loads((ROOT / 'tests/fixtures/legacy_prompt_032.json').read_text(encoding='utf-8'))
        # Keep every frozen release byte except the explicitly retired routing
        # paragraph and its replacement conversation/context instructions.
        old_start = 'Explicit requests to ask an agent are handled separately before this log-reading conversation.'
        old_end = 'You cannot approve anything or change project work.'
        old_context = ("unavailable historical station is not the current subject. Never infer action authority or a messaging target from\n"
                       "selection or historical labels. An instruction to 'ask it' still needs an explicit named recipient.")
        new_context = ("unavailable historical station is not the current subject. Selection and historical labels do not grant action\n"
                       "authority. Understand recipient references from the current request and the retained conversation; ask when ambiguous.")
        def overlay(value):
            if isinstance(value, str):
                if old_start not in value:
                    return value
                start = value.index(old_start)
                end = value.index(old_end, start) + len(old_end)
                value = value.replace(value[start:end], 'Messaging follows the conversation rules below.')
                value = value.replace('\nTrusted local calendar metadata:', prompt.CONVERSATION_SYSTEM + '\nTrusted local calendar metadata:')
                value = value.replace('\nThe following JSON envelope', prompt.CONVERSATION_SYSTEM + '\nThe following JSON envelope') if 'Trusted local calendar metadata:' not in value else value
                return value.replace(old_context, new_context)
            if isinstance(value, dict):
                return {key: overlay(item) for key, item in value.items()}
            if isinstance(value, list):
                return [overlay(item) for item in value]
            return value
        # The developer argument is escaped TOML; overlay the decoded original
        # prompt before re-encoding so its original escaping remains exact.
        for mode, golden in expected.items():
            raw = golden['developer_arg'][len('developer_instructions='):]
            golden['developer_arg'] = 'developer_instructions=' + engines.toml_string(overlay(json.loads(raw)))
            expected[mode] = overlay(golden)
        for mode in ('packaged', 'partial', 'zero', 'fallback'):
            if mode == 'partial':
                for name in list(instructions._SKILL_FILES)[1:]: (self.root / 'skills' / (name + '.md')).unlink()
            if mode == 'zero': (self.root / 'skills/shift-report.md').unlink()
            if mode == 'fallback': (self.root / 'VOCABULARY.md').unlink()
            with self.subTest(mode=mode): self.assertEqual(self.capture(), expected[mode])

    def test_upgrade_keeps_uncatalogued_local_vocabulary_and_live_card(self):
        path = self.root / 'VOCABULARY.md'; path.write_text(path.read_text(encoding='utf-8') + '\nFictional local vocabulary.\n', encoding='utf-8')
        card = self.root / 'skills/shift-report.md'; card.write_text(card.read_text(encoding='utf-8') + '\nFictional local card.\n', encoding='utf-8')
        before = {p: p.read_bytes() for p in (path, card)}
        answer = self.capture()
        self.assertIn('Fictional local vocabulary.', answer['system'])
        self.assertIn('Fictional local card.', answer['skills']['shift-report']['instructions'])
        self.assertEqual({p: p.read_bytes() for p in before}, before)

    def test_catalogued_template_refresh_does_not_change_legacy(self):
        before = self.capture()
        catalog_path = self.root / 'TEMPLATE_DIGESTS.json'
        catalog = json.loads(catalog_path.read_text(encoding='utf-8'))
        for name in ('VOCABULARY.md', 'skills/shift-report.md'):
            p = self.root / name; p.write_text(p.read_text(encoding='utf-8') + '\nFictional released refresh.\n', encoding='utf-8')
            catalog['shipped'][name].append(hashlib.sha256(p.read_bytes()).hexdigest())
        catalog_path.write_text(json.dumps(catalog))
        self.assertEqual(self.capture(), before)

    def test_crlf_released_exact_digest_preserves_legacy_with_one_source_open(self):
        before = self.capture()
        catalog_path = self.root / 'TEMPLATE_DIGESTS.json'
        catalog = json.loads(catalog_path.read_text(encoding='utf-8'))
        sources = {}
        for name in ('VOCABULARY.md', 'skills/shift-report.md'):
            path = self.root / name
            text = path.read_text(encoding='utf-8') + '\nFictional released CRLF refresh.\n'
            # Explicit newline translation simulates the unchanged Windows
            # failing test on every platform, without running a provider.
            with path.open('w', encoding='utf-8', newline='\r\n') as stream:
                stream.write(text)
            raw = path.read_bytes()
            exact = hashlib.sha256(raw).hexdigest()
            normalized = hashlib.sha256(raw.decode('utf-8').replace('\r\n', '\n').encode('utf-8')).hexdigest()
            self.assertNotEqual(exact, normalized)
            self.assertNotIn(normalized, catalog['shipped'][name])
            catalog['shipped'][name].append(exact)
            sources[path] = raw
        catalog_path.write_text(json.dumps(catalog), encoding='utf-8')
        opened = {os.fspath(path): 0 for path in sources}
        native_open = os.open

        def counted(path, *args, **kwargs):
            name = os.fspath(path)
            if name in opened:
                opened[name] += 1
            return native_open(path, *args, **kwargs)

        with patch.object(instructions.os, 'open', counted):
            self.assertEqual(self.capture(), before)
        self.assertEqual(list(opened.values()), [1, 1], 'Fingerprinting must not reopen either source')
        self.assertEqual({path: path.read_bytes() for path in sources}, sources)

    def test_local_edits_do_not_match_guessed_newlines_or_other_paths_catalog_entries(self):
        catalog_path = self.root / 'TEMPLATE_DIGESTS.json'
        catalog = json.loads(catalog_path.read_text(encoding='utf-8'))
        sources = {}
        for name in ('VOCABULARY.md', 'skills/shift-report.md'):
            path = self.root / name
            raw = (path.read_text(encoding='utf-8') + '\nFictional private LF edit.\n').encode('utf-8')
            path.write_bytes(raw)
            exact = hashlib.sha256(raw).hexdigest()
            guessed_crlf = hashlib.sha256(raw.replace(b'\n', b'\r\n')).hexdigest()
            self.assertNotEqual(exact, guessed_crlf)
            self.assertNotIn(exact, catalog['shipped'][name])
            catalog['shipped'][name].append(guessed_crlf)
            catalog['shipped']['INSTRUCTIONS.md'].append(exact)
            sources[path] = raw
        catalog_path.write_text(json.dumps(catalog), encoding='utf-8')
        answer = self.capture()
        self.assertIn('Fictional private LF edit.', answer['system'])
        self.assertIn('Fictional private LF edit.', answer['skills']['shift-report']['instructions'])
        self.assertEqual({path: path.read_bytes() for path in sources}, sources)

    def test_exact_released_digest_cannot_bypass_source_text_validation(self):
        catalog_path = self.root / 'TEMPLATE_DIGESTS.json'
        catalog = json.loads(catalog_path.read_text(encoding='utf-8'))
        raw = b'Fictional invalid core\x00\r\n'
        (self.root / 'VOCABULARY.md').write_bytes(raw)
        catalog['shipped']['VOCABULARY.md'].append(hashlib.sha256(raw).hexdigest())
        catalog_path.write_text(json.dumps(catalog), encoding='utf-8')
        bundle = instructions.load_instructions()
        self.assertFalse(bundle.packaged)
        self.assertEqual(bundle.skills, ())
        self.assertIn('built-in', bundle.reason)

    def test_large_catalogued_refresh_does_not_apply_legacy_override_limit(self):
        before = self.capture()
        catalog_path = self.root / 'TEMPLATE_DIGESTS.json'
        catalog = json.loads(catalog_path.read_text(encoding='utf-8'))
        p = self.root / 'VOCABULARY.md'; p.write_bytes(b'Fictional refresh.\n' + b'x' * 65536)
        catalog['shipped']['VOCABULARY.md'].append(hashlib.sha256(p.read_bytes()).hexdigest())
        catalog_path.write_text(json.dumps(catalog))
        self.assertEqual(self.capture(), before)
        catalog['shipped']['VOCABULARY.md'].pop(); catalog_path.write_text(json.dumps(catalog))
        self.assertFalse(instructions.load_instructions().packaged)

    def test_crlf_sources_match_released_normalized_digest(self):
        before = self.capture()
        for name in ('VOCABULARY.md', 'skills/shift-report.md'):
            p = self.root / name; p.write_bytes(p.read_bytes().replace(b'\n', b'\r\n'))
        self.assertEqual(self.capture(), before)

    def test_missing_classifier_uses_explicit_builtin_fallback(self):
        (self.root / 'TEMPLATE_DIGESTS.json').unlink()
        bundle = instructions.load_instructions()
        self.assertFalse(bundle.packaged); self.assertEqual(bundle.skills, ())
        self.assertIn('preserved', bundle.reason)


class PromptTests(unittest.TestCase):
    def files(self):
        files = {n: 'Fictional ' + n + '\n' for n in ('IDENTITY.md', 'SOUL.md', 'RULES.md', 'VOCABULARY.md', 'ASKING_MOTET.md')}
        files.update({'skills/' + p.name: p.read_text(encoding='utf-8') for p in (ROOT / 'motet/legacy/skills').glob('*.md')})
        return files

    def test_active_roster_is_intersection_and_unlisted_cards_have_no_tool_access(self):
        files = self.files(); files['skills/dormant.md'] = 'invalid dormant card'
        bundle = prompt.active_bundle(files, BUILT)
        methods = next(t for t in prompt.tools_for(bundle) if t['name'] == 'load_skill')
        self.assertEqual(methods['input_schema']['properties']['skill']['enum'], list(prompt.parse_active_cards(BUILT)))
        self.assertIn('error', instructions.load_skill(bundle, {'skill': 'dormant'}))
        del files['skills/watch-rule.md']
        self.assertEqual(len(prompt.active_bundle(files, BUILT).skills), 4)
        smaller = prompt.active_bundle(files, BUILT)
        enum = next(t for t in prompt.tools_for(smaller) if t['name'] == 'load_skill')['input_schema']['properties']['skill']['enum']
        self.assertNotIn('watch-rule', enum)
        files['skills/future-card.md'] = files['skills/shift-report.md']
        future = prompt.active_bundle(files, BUILT.rstrip() + ', future-card\n')
        enum = next(t for t in prompt.tools_for(future) if t['name'] == 'load_skill')['input_schema']['properties']['skill']['enum']
        self.assertIn('future-card', enum)

    def test_active_text_normalized_only_for_rendering(self):
        files = self.files(); crlf = {k: v.replace('\n', '\r\n') for k, v in files.items()}
        self.assertEqual(prompt.active_bundle(files, BUILT), prompt.active_bundle(crlf, BUILT.replace('\n', '\r\n')))
        self.assertNotEqual(hashlib.sha256(files['RULES.md'].encode()).digest(), hashlib.sha256(crlf['RULES.md'].encode()).digest())

    def test_validation_real_tools_and_transport_exact_boundaries(self):
        files = self.files(); value = prompt.validate_candidate(files, BUILT, windows=False)
        self.assertTrue(value['ok']); self.assertEqual(len(value['cards']), 5)
        measured = value['codex']['developer_arg_bytes']
        with patch.object(engines, 'MAX_DEVELOPER_ARG_BYTES', measured): self.assertTrue(prompt.validate_candidate(files, BUILT)['ok'])
        with patch.object(engines, 'MAX_DEVELOPER_ARG_BYTES', measured - 1):
            with self.assertRaisesRegex(ValueError, 'Codex'): prompt.validate_candidate(files, BUILT)
        self.assertGreater(prompt.validate_candidate(files, BUILT, windows=True)['claude']['system_file_bytes'], value['claude']['system_file_bytes'])

    def test_request_caps_active_only_exact_and_one_over(self):
        bundle = prompt.active_bundle(self.files(), BUILT)
        prompt.check_request_parts(bundle, {}, 'x' * 65536, [])
        with self.assertRaises(ValueError): prompt.check_request_parts(bundle, {}, 'x' * 65537, [])
        legacy = instructions.InstructionBundle('plain', 'system')
        prompt.check_request_parts(legacy, {}, 'x' * 65537, [])
        prompt.check_request_parts(bundle, {}, 'x' * 33513, [])

    def test_invalid_built_and_oversized_card(self):
        for built in ('No cards', BUILT + BUILT, 'Active cards: ../bad', 'Active cards: shift-report, shift-report'):
            with self.subTest(built=built), self.assertRaises(ValueError): prompt.parse_active_cards(built)
        files = self.files(); files['skills/shift-report.md'] += 'x' * 8000
        with self.assertRaisesRegex(ValueError, 'limit'): prompt.validate_candidate(files, BUILT)

    def test_engine_sizes_count_utf8_escaping_nul_and_windows_newlines(self):
        system = 'A "quoted" line\nA unicode character: λ\n'
        expected = len(('developer_instructions=' + engines.toml_string(system)).encode()) + 1
        self.assertEqual(engines.developer_arg_size(system), expected)
        self.assertEqual(engines.system_file_size(system, windows=True), len(system.encode()) + 2)


if __name__ == '__main__': unittest.main()
