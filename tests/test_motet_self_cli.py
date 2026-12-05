"""Owner CLI consent and byte-preserving output against fictional private homes."""
import contextlib
import dataclasses
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
import motet_self as writer
import motet_self_history as history
import officer_prompt
import officer_self
import private_storage as storage
import test_motet_self as fixtures


def load_cli():
    spec = importlib.util.spec_from_file_location('motet_self_owner_cli_tests', ROOT / 'scripts' / 'motet_self.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class CapturedOutput(io.StringIO):
    def __init__(self):
        super().__init__()
        self.buffer = io.BytesIO()


class SelfCliTests(unittest.TestCase):
    setUp = fixtures.WriterTests.setUp
    write_release = fixtures.WriterTests.write_release
    plan = fixtures.WriterTests.plan
    confirm = fixtures.WriterTests.confirm
    install = fixtures.WriterTests.install
    edit = fixtures.WriterTests.edit
    scan = fixtures.WriterTests.scan
    tree = fixtures.WriterTests.tree
    manifest = fixtures.WriterTests.manifest
    activation = fixtures.WriterTests.activation
    refresh = fixtures.WriterTests.refresh

    def invoke(self, args, *, stdout=None, cli=None, inject_release=True):
        cli = cli or load_cli()
        stdout = stdout if stdout is not None else CapturedOutput()
        stderr = io.StringIO()
        kwargs = {'home': str(self.home)}
        if inject_release:
            kwargs['release_root'] = str(self.release)
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            try:
                code = cli.main(args, **kwargs)
            except SystemExit as error:
                code = error.code
        return code, stdout, stderr.getvalue()

    def assert_preview(self, args, plan):
        before = self.tree()
        code, output, error = self.invoke(args)
        self.assertEqual((code, error), (0, ''))
        text = output.getvalue()
        self.assertIn(plan.id, text)
        for item in plan.roster:
            self.assertIn(item['name'], text)
            self.assertIn(item['sha256'], text)
            self.assertIn(item['source'], text)
        for change in plan.changes:
            self.assertIn(change['kind'] + ' ' + change['name'], text)
            if change['from']:
                self.assertIn(change['from']['sha256'], text)
        self.assertIn(plan.built_sha256, text)
        self.assertIn('Validation:', text)
        for key in ('codex', 'claude', 'api', 'cards'):
            self.assertIn('"' + key + '"', text)
        for note in plan.notes:
            self.assertIn(note, text)
        self.assertEqual(self.tree(), before)
        return text

    def test_install_preview_and_confirmation_bind_the_real_plan(self):
        args = ['install', '--from', str(self.source)]
        plan = self.plan()
        text = self.assert_preview(args, plan)
        self.assertIn('--confirm', text)
        self.assertFalse(self.live.exists())
        code, output, error = self.invoke(args + ['--confirm', plan.id])
        self.assertEqual((code, error), (0, ''))
        self.assertEqual(self.activation()['generation'], 1)
        self.assertIn('Restart Motet to apply.', output.getvalue())
        self.assertIn('Before this, Motet used its built-in prompt', output.getvalue())
        self.assertNotIn('To go back:', output.getvalue())

    def test_activate_and_repair_require_their_own_preview_ids(self):
        self.install()
        self.edit('RULES.md', 'Fictional owner rules.\n')
        self.scan()
        plan = self.plan('activate', {'changes': {'RULES.md': 2}})
        self.assert_preview(['activate', 'RULES.md=V2'], plan)
        code, output, error = self.invoke(['activate', 'RULES.md=v2', '--confirm', plan.id])
        self.assertEqual((code, error), (0, ''))
        self.assertEqual(self.activation()['generation'], 2)
        self.assertIn('To go back: repair --to 1', output.getvalue())
        repair = self.plan('repair', {'to': 1})
        self.assert_preview(['repair', '--to', '1'], repair)
        code, _, error = self.invoke(['repair', '--to', '1', '--confirm', repair.id])
        self.assertEqual((code, error), (0, ''))
        self.assertEqual(self.activation()['generation'], 3)

    def test_stale_confirmation_refuses_without_publishing(self):
        self.install()
        plan = self.plan('repair', {'to': 1})
        checkpoint = self.live / writer.CHECKPOINT
        checkpoint.write_bytes(b' ' + checkpoint.read_bytes())
        before = self.tree()
        code, _, error = self.invoke(['repair', '--to', '1', '--confirm', plan.id])
        self.assertEqual(code, 1)
        self.assertIn('preview', error.lower())
        self.assertNotIn('Traceback', error)
        self.assertEqual(self.tree(), before)

    def test_plan_refused_prints_each_sentence_unchanged_and_exits_one(self):
        cli = load_cli()
        refusals = ['Fictional first refusal.', 'Fictional second refusal.']
        refused = dataclasses.replace(self.plan(), refusals=refusals)
        with patch.object(cli.motet_self, 'confirm', side_effect=writer.PlanRefused(refused)):
            code, output, error = self.invoke(
                ['install', '--from', str(self.source), '--confirm', refused.id], cli=cli)
        self.assertEqual(code, 1)
        self.assertEqual(error, '\n'.join(refusals) + '\n')
        self.assertEqual(output.getvalue(), '')
        self.assertFalse(self.live.exists())

    def test_bad_arguments_are_usage_errors_before_any_library_write(self):
        cli = load_cli()
        cases = [[], ['activate'], ['activate', 'RULES.md=1', 'RULES.md=v1'],
                 ['activate', 'skills/shift-report.md=1', 'skills\\shift-report.md=V1'],
                 ['activate', 'RULES.md=0'], ['activate', 'RULES.md=-1'],
                 ['activate', 'RULES.md= 1'], ['activate', 'RULES.md=1000000'],
                 ['activate', 'RULES.md=latest'], ['activate', 'RULES.md'],
                 ['activate', '../RULES.md=1'], ['repair', '--to', '0'],
                 ['show', 'RULES.md', '0'], ['install'], ['install', '--from', ''],
                 ['init'], ['restore'], ['install', '--from', str(self.source), '--use-template'],
                 ['show', 'RULES.md', '1', '--out', 'fictional.txt'],
                 ['check', '--release-root', str(self.release)]]
        before = self.tree()
        with patch.object(cli.motet_self, 'preview', side_effect=AssertionError('Unexpected preview')), \
                patch.object(cli.motet_self, 'confirm', side_effect=AssertionError('Unexpected confirmation')):
            for args in cases:
                with self.subTest(args=args):
                    code, _, error = self.invoke(args, cli=cli)
                    self.assertEqual(code, 2)
                    self.assertTrue(error)
                    self.assertNotIn('Traceback', error)
        self.assertEqual(self.tree(), before)

    def test_source_catalog_cannot_override_the_cli_release_catalog(self):
        foreign = self.directory / 'fictional-source'
        shutil.copytree(self.source, foreign)
        text = b'Fictional substituted release rules.\n'
        (foreign / 'RULES.md').write_bytes(text)
        catalog = json.loads((foreign / 'TEMPLATE_DIGESTS.json').read_bytes())
        catalog['current']['RULES.md'] = history.digest(text)
        catalog['shipped']['RULES.md'] = [history.digest(text)]
        (foreign / 'TEMPLATE_DIGESTS.json').write_text(json.dumps(catalog))
        code, _, error = self.invoke(['install', '--from', str(foreign)])
        self.assertEqual(code, 1)
        self.assertIn("isn't this release", error)
        self.assertFalse(self.live.exists())

    def test_normal_cli_release_root_is_its_own_checkout_not_the_source(self):
        cli = load_cli()
        plan = self.plan()
        with patch.object(cli.motet_self, 'preview', return_value=plan) as preview:
            code, _, error = self.invoke(['install', '--from', str(self.source)], cli=cli, inject_release=False)
        self.assertEqual((code, error), (0, ''))
        supplied = preview.call_args.kwargs.get('release_root')
        self.assertTrue(supplied is None or Path(supplied).resolve() == ROOT)
        self.assertNotEqual(supplied, str(self.source))

    def test_scan_records_a_working_edit_without_activating_it(self):
        self.install()
        checkpoint = (self.live / writer.CHECKPOINT).read_bytes()
        self.edit('RULES.md', 'Fictional scanned rules.\n')
        code, output, error = self.invoke(['scan'])
        self.assertEqual((code, error), (0, ''))
        self.assertIn('RULES.md', output.getvalue())
        self.assertEqual(history.read_version(str(self.root), 'RULES.md', 2)['content'], 'Fictional scanned rules.\n')
        self.assertEqual((self.live / writer.CHECKPOINT).read_bytes(), checkpoint)
        self.assertFalse(self.manifest(2).exists())

    def test_history_and_check_are_read_only_and_do_not_claim_runtime_generation(self):
        self.install()
        before = self.tree()
        for args in (['history'], ['history', 'RULES.md'], ['check']):
            with self.subTest(args=args):
                cli = load_cli()
                with patch.object(cli.motet_self, 'scan', side_effect=AssertionError('Unexpected scan')), \
                        patch.object(cli.motet_self, 'confirm', side_effect=AssertionError('Unexpected confirmation')), \
                        patch.object(storage.NoLinkFolder, 'sync', side_effect=AssertionError('Unexpected flush')):
                    code, output, error = self.invoke(args, cli=cli)
                self.assertEqual((code, error), (0, ''))
                if args == ['check']:
                    self.assertIn('active', output.getvalue())
                    self.assertIn('Runtime state: ask the running Motet', output.getvalue())
                else:
                    self.assertIn('RULES.md', output.getvalue())
                self.assertEqual(self.tree(), before)

    def test_history_and_show_refuse_pending_history_without_settling_it(self):
        self.install()
        pending = self.root / '.history' / history.PENDING
        pending.write_bytes(b'Fictional interrupted pending record.\n')
        before = self.tree()
        for args in (['history'], ['show', 'RULES.md', '1']):
            with self.subTest(args=args):
                code, output, error = self.invoke(args)
                self.assertEqual(code, 1)
                self.assertIn('scan', error)
                self.assertEqual(output.getvalue(), '')
                self.assertEqual(output.buffer.getvalue(), b'')
                self.assertEqual(self.tree(), before)

    def test_show_writes_exact_utf8_crlf_bytes_with_no_added_newline(self):
        self.install()
        text = 'Fictional first line.\r\nFictional café, second line.'
        self.edit('RULES.md', text)
        self.scan()
        before = self.tree()
        code, output, error = self.invoke(['show', 'RULES.md', 'v2'])
        self.assertEqual((code, error), (0, ''))
        self.assertEqual(output.buffer.getvalue(), text.encode('utf-8'))
        self.assertEqual(output.getvalue(), '')
        self.assertEqual(self.tree(), before)

    def test_show_refuses_a_text_only_stdout_instead_of_rewriting_bytes(self):
        self.install()
        before = self.tree()
        code, output, error = self.invoke(['show', 'RULES.md', '1'], stdout=io.StringIO())
        self.assertEqual(code, 1)
        self.assertEqual(output.getvalue(), '')
        self.assertTrue(error)
        self.assertNotIn('Traceback', error)
        self.assertEqual(self.tree(), before)

    def test_show_completes_short_binary_writes_and_refuses_a_stalled_stream(self):
        self.install()
        expected = fixtures.FILES['RULES.md'].encode('utf-8')
        class ShortOutput(io.BytesIO):
            def write(self, raw):
                return super().write(raw[:3])
        output = CapturedOutput(); output.buffer = ShortOutput()
        code, _, error = self.invoke(['show', 'RULES.md', '1'], stdout=output)
        self.assertEqual((code, error), (0, ''))
        self.assertEqual(output.buffer.getvalue(), expected)
        class StalledOutput(io.BytesIO):
            def write(self, raw):
                return 0
        output = CapturedOutput(); output.buffer = StalledOutput()
        code, _, error = self.invoke(['show', 'RULES.md', '1'], stdout=output)
        self.assertEqual(code, 1)
        self.assertNotIn('Traceback', error)

    def test_show_refuses_a_closed_binary_stream_without_a_traceback(self):
        self.install()
        output = CapturedOutput(); output.buffer.close()
        code, _, error = self.invoke(['show', 'RULES.md', '1'], stdout=output)
        self.assertEqual(code, 1)
        self.assertTrue(error)
        self.assertNotIn('Traceback', error)

    def test_show_uses_binary_mode_for_a_windows_descriptor(self):
        self.install()
        cli = load_cli()
        class DescriptorOutput(io.BytesIO):
            def fileno(self):
                return 12345  # recorder only; never used as an OS descriptor
        output = CapturedOutput(); output.buffer = DescriptorOutput()
        platform = types.SimpleNamespace(name='nt', fspath=os.fspath)
        original = cli.history.binary
        def binary_mode(fd):
            return fd if fd == 12345 else original(fd)
        with patch.object(cli, 'os', platform), patch.object(cli.history, 'binary', side_effect=binary_mode) as binary:
            code, _, error = self.invoke(['show', 'RULES.md', '1'], stdout=output, cli=cli)
        self.assertEqual((code, error), (0, ''))
        self.assertEqual(binary.call_args.args, (12345,))
        self.assertEqual(output.buffer.getvalue(), fixtures.FILES['RULES.md'].encode())

    def test_check_exit_codes_distinguish_legacy_active_and_suspended(self):
        self.assertEqual(self.invoke(['check'])[0], 0)
        self.assertFalse(self.live.exists())
        self.install()
        self.assertEqual(self.invoke(['check'])[0], 0)
        (self.live / writer.CHECKPOINT).write_bytes(b'Fictional damaged checkpoint.\n')
        before = self.tree()
        code, output, error = self.invoke(['check'])
        self.assertEqual(code, 1)
        self.assertIn('suspended', output.getvalue() + error)
        self.assertEqual(self.tree(), before)

    def test_rollback_advice_requires_a_verified_previous_manifest(self):
        cli = load_cli()
        result = writer.Result(9, 'a' * 64, 4, 'valid', True)
        with patch.object(cli.motet_self, 'confirm', return_value=result), \
                patch.object(cli.officer_self, 'verify_manifest', return_value={'valid': False}) as verify:
            code, output, error = self.invoke(['repair', '--to', '1', '--confirm', 'b' * 64], cli=cli)
        self.assertEqual((code, error), (0, ''))
        verify.assert_called_once_with(4, home=str(self.home), release_root=str(self.release))
        self.assertNotIn('To go back:', output.getvalue())
        self.assertIn("The earlier setting couldn't be read; `check` lists the manifests you can repair to.", output.getvalue())

    def test_unreadable_previous_state_never_offers_rollback_even_if_generation_is_known(self):
        cli = load_cli()
        for previous in (4, None):
            with self.subTest(previous=previous):
                result = writer.Result(9, 'a' * 64, previous, 'unreadable', True)
                with patch.object(cli.motet_self, 'confirm', return_value=result), \
                        patch.object(cli.officer_self, 'verify_manifest', return_value={'valid': True}):
                    code, output, error = self.invoke(['repair', '--to', '1', '--confirm', 'b' * 64], cli=cli)
                self.assertEqual((code, error), (0, ''))
                self.assertNotIn('To go back:', output.getvalue())
                self.assertNotIn('Before this, Motet used its built-in prompt', output.getvalue())
                self.assertIn("The earlier setting couldn't be read", output.getvalue())

    def test_repair_generation_is_not_limited_to_per_file_version_numbers(self):
        cli = load_cli()
        plan = self.plan('repair', {'to': 1})
        plan = dataclasses.replace(plan, refusals=[])
        with patch.object(cli.motet_self, 'preview', return_value=plan) as preview:
            code, _, error = self.invoke(['repair', '--to', '1000000'], cli=cli)
        self.assertEqual((code, error), (0, ''))
        self.assertEqual(preview.call_args.args, ('repair', {'to': 1000000}))

    def test_check_does_not_fail_only_because_an_inactive_manifest_is_invalid(self):
        self.install()
        self.confirm(self.plan('repair', {'to': 1}))
        self.manifest(1).write_bytes(b'Fictional damaged inactive manifest.\n')
        report = officer_self.check(home=str(self.home), release_root=str(self.release))
        self.assertEqual(report['disk_state'], 'active')
        invalid = next(item for item in report['manifests'] if item['generation'] == 1)
        self.assertFalse(invalid['valid'])
        before = self.tree()
        code, output, error = self.invoke(['check'])
        self.assertEqual((code, error), (0, ''))
        self.assertIn(invalid['reason'], output.getvalue())
        self.assertEqual(self.tree(), before)

    def test_durability_unknown_has_distinct_exit_three_and_exact_warning(self):
        cli = load_cli()
        result = writer.Result(2, 'a' * 64, 1, 'valid', False)
        with patch.object(cli.motet_self, 'confirm', return_value=result), \
                patch.object(cli.officer_self, 'verify_manifest', return_value={'valid': True}):
            code, output, error = self.invoke(['repair', '--to', '1', '--confirm', 'b' * 64], cli=cli)
        self.assertEqual((code, error), (3, ''))
        self.assertIn("Saved, but the disk didn't confirm it. Restart Motet; `check` shows which setting is in use.", output.getvalue())
        self.assertIn('To go back: repair --to 1', output.getvalue())
        self.assertNotIn('Restart Motet to apply.', output.getvalue())

    def test_manifest_only_install_requires_fresh_repair_preview_and_confirmation(self):
        plan = self.plan()
        original = storage.replace_child
        def fail_checkpoint(parent, name, target, final):
            if final == writer.CHECKPOINT:
                raise OSError('Fictional interrupted checkpoint publication')
            return original(parent, name, target, final)
        with patch.object(storage, 'replace_child', side_effect=fail_checkpoint):
            code, _, error = self.invoke(['install', '--from', str(self.source), '--confirm', plan.id])
        self.assertEqual(code, 1)
        self.assertIn('repair --to 1', error)
        self.assertTrue(self.manifest(1).exists())
        self.assertFalse((self.live / writer.CHECKPOINT).exists())
        before = self.tree()
        code, output, error = self.invoke(['install', '--from', str(self.source)])
        self.assertEqual(code, 1)
        self.assertIn(writer.ORPHAN, output.getvalue() + error)
        self.assertEqual(self.tree(), before)
        repair = self.plan('repair', {'to': 1})
        self.assertNotEqual(repair.id, plan.id)
        self.assert_preview(['repair', '--to', '1'], repair)
        self.assertEqual(self.invoke(['repair', '--to', '1', '--confirm', repair.id])[0], 0)
        self.assertEqual(self.activation()['generation'], 2)


class ReleaseTemplateTests(unittest.TestCase):
    def assert_catalog(self, root):
        templates = root / 'motet'
        catalog = json.loads((templates / 'TEMPLATE_DIGESTS.json').read_bytes())
        self.assertEqual(catalog['schema'], 1)
        self.assertTrue(catalog['release'])
        for name, digest in catalog['current'].items():
            raw = (templates / name).read_bytes()
            self.assertEqual(history.digest(raw), digest, name)
            self.assertNotIn(b'\r', raw, name)
            self.assertIn(digest, catalog['shipped'][name], name)
            self.assertEqual(history.check_name(name), name)
            history.decode_text(raw)
        actual = {name for name in history.CORE_FILES if (templates / name).is_file()}
        actual.update(path.relative_to(templates).as_posix() for path in (templates / 'skills').glob('*.md'))
        self.assertEqual(set(catalog['current']), actual)
        self.assertTrue(set(history.CORE_FILES) <= actual)
        self.assertFalse((templates / 'VOCABULARY.next.md').exists())
        for path in (templates / 'legacy').rglob('*'):
            if path.is_file():
                name = path.relative_to(templates / 'legacy').as_posix()
                self.assertIn(history.digest(path.read_bytes()), catalog['shipped'].get(name, []), name)
        built = (templates / 'BUILT.md').read_bytes()
        self.assertNotIn(b'\r', built)
        cards = officer_prompt.parse_active_cards(built.decode('utf-8'))
        self.assertEqual(tuple(cards), ('shift-report', 'stuck-agent', 'conflict-check', 'handover', 'watch-rule'))
        for card in cards:
            self.assertIn('skills/' + card + '.md', catalog['current'])
        return catalog, built, cards

    def test_release_catalog_covers_current_legacy_and_active_cards(self):
        self.assert_catalog(ROOT)
        frozen = (ROOT / 'motet/legacy/INSTRUCTIONS.md').read_bytes()
        identity = (ROOT / 'motet/IDENTITY.md').read_bytes()
        self.assertTrue(frozen.startswith(b'\n\n'))
        self.assertTrue(identity.endswith(frozen), 'All frozen instructions must remain verbatim at the end')
        prefix = identity[:-len(frozen)]
        self.assertEqual(prefix, prefix.rstrip(), 'The frozen leading newlines supply the joining paragraph gap')
        self.assertRegex(prefix, rb'[^\n]\n\n### Existing stage-answer contract\n\n[^\n]')

    def test_actual_release_installs_and_validates_both_platform_renderings(self):
        catalog, built, cards = self.assert_catalog(ROOT)
        texts = {name: history.decode_text((ROOT / 'motet' / name).read_bytes())
                 for name in catalog['current']}
        for windows in (False, True):
            report = officer_prompt.validate_candidate(texts, built.decode('utf-8'), windows=windows)
            self.assertTrue(report['ok'])
            self.assertGreater(report['codex']['developer_arg_bytes'], 0)
            self.assertGreater(report['claude']['system_file_bytes'], 0)
            self.assertGreater(report['api']['system_tools_bytes'], 0)
            self.assertEqual(set(report['cards']), set(cards))
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(os.path.realpath(tmp))
            plan = writer.preview('install', {'source': str(ROOT / 'motet')},
                                  home=str(home), release_root=str(ROOT))
            self.assertEqual(plan.refusals, [])
            result = writer.confirm('install', plan.args, plan.id, home=str(home), release_root=str(ROOT))
            self.assertTrue(result.durable)
            self.assertEqual(officer_self.check(home=str(home), release_root=str(ROOT))['disk_state'], 'active')
            snapshot = officer_self.load(home=str(home), release_root=str(ROOT))
            self.assertEqual((snapshot.state, snapshot.running_generation), ('active', result.generation))
            self.assertEqual(tuple(card.skill for card in snapshot.bundle.skills), tuple(cards))

    @unittest.skipUnless(shutil.which('git'), 'Git is required for a real checkout conversion test')
    def test_crlf_converting_git_checkout_keeps_every_digested_release_byte(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(os.path.realpath(tmp))
            repository = base / 'repository'
            checkout = base / 'checkout'
            repository.mkdir()
            checkout.mkdir()
            shutil.copytree(ROOT / 'motet', repository / 'motet')
            shutil.copyfile(ROOT / '.gitattributes', repository / '.gitattributes')
            (repository / 'conversion-control.txt').write_bytes(b'Fictional conversion control.\n')
            def git(*args):
                return subprocess.run(['git', '-c', 'core.autocrlf=true', '-c', 'core.safecrlf=false', *args],
                                      cwd=str(repository), check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE).stdout
            git('init', '--quiet')
            git('add', '.gitattributes', 'motet', 'conversion-control.txt')
            git('checkout-index', '--all', '--force', '--prefix=' + str(checkout) + os.sep)
            self.assertEqual((checkout / 'conversion-control.txt').read_bytes(), b'Fictional conversion control.\r\n')
            original = self.assert_catalog(ROOT)
            self.assertEqual(self.assert_catalog(checkout), original)
            required = [path for path in (ROOT / 'motet').rglob('*') if path.is_file()
                        and (path.name in ('BUILT.md', 'TEMPLATE_DIGESTS.json')
                             or 'legacy' in path.relative_to(ROOT / 'motet').parts
                             or path.relative_to(ROOT / 'motet').as_posix() in original[0]['current'])]
            for path in required:
                relative = path.relative_to(ROOT)
                self.assertEqual((checkout / relative).read_bytes(), path.read_bytes(), str(relative))


if __name__ == '__main__':
    unittest.main()
