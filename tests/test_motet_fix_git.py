"""Local bare-repository boundary proofs; no provider or remote host is used."""
from contextlib import contextmanager
import hashlib
import getpass
import json
import os
from pathlib import Path
import shutil
import shlex
import stat
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
import motet_fix_git as fix_git
import private_storage as ps


class GitBackendTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.home = self.root / 'home'; ps.make_private_folder(str(self.home))
        self.state = self.root / 'state'
        self.owner = self.root / 'owner'; self.owner.mkdir()
        self.origin = self.root / 'origin.git'
        self.other = self.root / 'other.git'
        self.env = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}
        self.env.update(HOME=str(self.home), USERPROFILE=str(self.home),
                        XDG_CONFIG_HOME=str(self.home / '.config'), GIT_CONFIG_NOSYSTEM='1')
        self.env.pop('SSH_AUTH_SOCK', None)
        self.git('init', '--bare', str(self.origin))
        self.git('init', '--bare', str(self.other))
        self.git('init', str(self.owner))
        self.git('checkout', '-b', 'dev', cwd=self.owner)
        (self.owner / 'src').mkdir()
        (self.owner / 'src/server.py').write_text('# A fictional server.\n')
        self.git('add', '.', cwd=self.owner)
        self.git('commit', '-m', 'Add a fictional server', cwd=self.owner)
        self.first = self.git('rev-parse', 'HEAD', cwd=self.owner).strip()
        self.commit(self.owner, 'baseline.txt', 'A fictional baseline.\n', 'Add a baseline')
        self.base = self.git('rev-parse', 'HEAD', cwd=self.owner).strip()
        self.git('remote', 'add', 'origin', '../origin.git', cwd=self.owner)
        self.git('push', 'origin', 'dev', cwd=self.owner)
        self.git('push', str(self.other), 'dev', cwd=self.owner)
        self.backend = fix_git.GitBackend(self.state, ROOT, env=self.env, temp_root=self.root)
        self.binding = self.backend.bind(self.owner)
        self.assertEqual(self.backend.base(self.binding), self.base)
        self.folders = []
        self.addCleanup(self.discard)

    def discard(self):
        for kind, path in self.folders:
            if Path(path).exists():
                getattr(self.backend, 'discard_' + kind)(path)

    def git(self, *args, cwd=None, input=None, check=True):
        result = subprocess.run(['git', '-c', 'core.hooksPath=' + os.devnull,
                                 '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
                                 *map(str, args)], cwd=str(cwd or self.root), env=self.env, input=input,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
        if check and result.returncode:
            self.fail('Fictional Git setup failed: ' + result.stderr.decode('utf-8', 'replace'))
        return result.stdout.decode('utf-8', 'replace')

    def commit(self, folder, name, text, message='Change an example'):
        path = Path(folder) / name; path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding='utf-8')
        self.git('add', name, cwd=folder)
        self.git('commit', '-m', message, cwd=folder)
        return self.git('rev-parse', 'HEAD', cwd=folder).strip()

    def deliver(self, *, name='example.txt', text='A clean fictional change.\n', message='Change an example'):
        folder = self.backend.make_fix('12345678', self.base); self.folders.append(('fix', folder))
        commit = self.commit(folder, name, text, message)
        taken = self.backend.take_in(folder, '12345678', commit, self.binding)
        return folder, commit, taken

    def export(self, commit):
        folder = self.backend.export_review(commit); self.folders.append(('export', folder))
        return Path(folder)

    def refs(self, path):
        return self.git('--git-dir', path, 'for-each-ref', '--format=%(refname):%(objectname)').splitlines()

    def test_git_executable_is_pinned_before_entering_a_fix_folder(self):
        folder = Path(self.backend.make_fix('12345678', self.base)); self.folders.append(('fix', str(folder)))
        pinned = self.backend.git
        sentinel = self.root / 'relative-git-was-run'
        fake = folder / ('git.exe' if os.name == 'nt' else 'git')
        fake.write_text('#!' + sys.executable + '\nfrom pathlib import Path\nimport sys\nPath('
                        + repr(str(sentinel)) + ').write_text("ran")\nsys.exit(1)\n')
        fake.chmod(0o700)
        self.backend._inherited['PATH'] = '.' + os.pathsep + self.env.get('PATH', os.defpath)
        original = self.backend.runner
        executables = []
        def observe(argv, **kwargs):
            executables.append(argv[0])
            # A native PE fixture is unnecessary: this models Windows' current-
            # directory lookup only when a relative Git name is actually used.
            if os.name == 'nt' and not os.path.isabs(argv[0]) and Path(kwargs['cwd']) == folder:
                sentinel.write_text('ran')
                return subprocess.CompletedProcess(argv, 1, b'', b'')
            return original(argv, **kwargs)
        self.backend.runner = observe
        try:
            self.backend.place_base(folder, self.base)
        finally:
            self.backend.runner = original
        self.assertFalse(sentinel.exists())
        self.assertTrue(os.path.isabs(pinned))
        self.assertTrue(executables)
        self.assertEqual(set(executables), {pinned})
        current = self.backend._run(['rev-parse', 'refs/motet/base'], cwd=folder).stdout.decode('ascii').strip()
        self.assertEqual(current, self.base)

    def test_missing_git_is_refused_before_creating_backend_state(self):
        state = self.root / 'missing-program-state'
        with self.assertRaises(fix_git.GitError):
            fix_git.GitBackend(state, ROOT, git=str(self.root / 'no-such-git'), env=self.env, temp_root=self.root)
        self.assertFalse(state.exists())

    def test_environment_discards_all_inherited_git_configuration_and_tokens(self):
        inherited = dict(self.env, GIT_CONFIG_COUNT='2', GIT_CONFIG_KEY_0='url.bad.pushInsteadOf',
                         GIT_CONFIG_VALUE_0=str(self.origin), GIT_CONFIG_PARAMETERS='malformed',
                         GIT_DIR='/fictional/wrong', GIT_WORK_TREE='/fictional/wrong',
                         GH_TOKEN='fictional', GITHUB_TOKEN='fictional', UNRELATED_SETTING='fictional')
        backend = fix_git.GitBackend(self.root / 'state-env', ROOT, env=inherited, temp_root=self.root)
        env = backend.environment()
        self.assertEqual({k for k in env if k.startswith('GIT_')},
                         {'GIT_NO_REPLACE_OBJECTS', 'GIT_CONFIG_NOSYSTEM', 'GIT_CONFIG_GLOBAL', 'GIT_TERMINAL_PROMPT'})
        for name in ('GH_TOKEN', 'GITHUB_TOKEN', 'UNRELATED_SETTING'):
            self.assertNotIn(name, env)
        self.assertEqual(backend.base(backend.bind(self.owner)), self.base)

    def test_relative_origin_is_absolute_and_password_or_external_helper_urls_refuse(self):
        self.assertEqual(self.binding['U'], str(self.origin))
        self.assertEqual(fix_git.GitBackend.resolve_origin(self.owner, 'fixture@host.invalid:repo'),
                         'fixture@host.invalid:repo')
        self.assertEqual(fix_git.GitBackend.resolve_origin(self.owner, 'host.invalid:repo'), 'host.invalid:repo')
        for url in ('https://fixture:password@host.invalid/repo', 'ext::fictional command', 'unknown://host.invalid/repo'):
            with self.subTest(url=url), self.assertRaises(fix_git.GitError):
                fix_git.GitBackend.resolve_origin(self.owner, url)

    def test_settings_checks_order_worktree_origin_dev_server(self):
        plain = self.root / 'plain'; plain.mkdir()
        with self.assertRaises(fix_git.GitError) as error: self.backend.validate_folder(plain)
        self.assertEqual(error.exception.code, 'not_worktree')
        self.git('init', str(plain))
        with self.assertRaises(fix_git.GitError) as error: self.backend.validate_folder(plain)
        self.assertEqual(error.exception.code, 'no_origin')
        empty = self.root / 'empty.git'; self.git('init', '--bare', str(empty))
        self.git('remote', 'add', 'origin', str(empty), cwd=plain)
        with self.assertRaises(fix_git.GitError) as error: self.backend.validate_folder(plain)
        self.assertEqual(error.exception.code, 'no_dev')
        self.git('remote', 'set-url', 'origin', str(self.origin), cwd=plain)
        with self.assertRaises(fix_git.GitError) as error: self.backend.validate_folder(plain)
        self.assertEqual(error.exception.code, 'no_server')
        self.assertEqual(self.backend.validate_folder(self.owner)['D'], self.base)

    def test_generic_and_matching_helpers_are_only_carried_configuration(self):
        config = self.home / '.gitconfig'
        config.write_text('[credential]\n\thelper = fictional-generic\n[credential "https://host.invalid"]\n\thelper = fictional-specific\n[url "https://other.invalid"]\n\tinsteadOf = https://host.invalid\n')
        values = self.backend._helper_values('https://host.invalid/repo')
        self.assertEqual(values, [['credential.helper', 'fictional-generic'], ['credential.helper', 'fictional-specific']])
        with self.assertRaises(fix_git.GitError):
            self.backend._helpers({'helpers': [['url.bad.pushInsteadOf', 'other']]})

    def test_global_and_environment_url_rewrites_cannot_change_destination_or_refs(self):
        config = self.home / '.gitconfig'
        for kind in ('insteadOf', 'pushInsteadOf'):
            self.git('config', '--file', config, '--add', 'url.' + str(self.other) + '.' + kind,
                     str(self.origin))
        self.backend._inherited.update(GIT_CONFIG_COUNT='2', GIT_CONFIG_KEY_0='url.' + str(self.other) + '.pushInsteadOf',
                                     GIT_CONFIG_VALUE_0=str(self.origin), GIT_CONFIG_KEY_1='push.followTags', GIT_CONFIG_VALUE_1='true')
        folder, commit, taken = self.deliver()
        self.git('--git-dir', self.backend.repo, 'tag', '-a', 'fictional-tag', commit, '-m', 'A fictional tag')
        self.git('--git-dir', self.origin, 'update-ref', 'refs/heads/keep', self.base)
        other_before = self.refs(self.other)
        origin_before = self.refs(self.origin)
        self.assertEqual(self.backend.push(self.binding, taken['D'], commit), 'merged')
        self.assertEqual(self.refs(self.other), other_before)
        expected = [row.replace('refs/heads/dev:' + self.base, 'refs/heads/dev:' + commit) for row in origin_before]
        self.assertEqual(self.refs(self.origin), expected)
        self.assertNotIn('refs/tags/fictional-tag', '\n'.join(self.refs(self.origin)))

    @staticmethod
    def _stat_with(value, **changed):
        fields = {key: getattr(value, key) for key in
                  ('st_mode', 'st_nlink', 'st_dev', 'st_ino', 'st_size', 'st_mtime_ns', 'st_ctime_ns')}
        return SimpleNamespace(**dict(fields, **changed))

    def test_new_fix_accepts_path_and_descriptor_timestamp_disagreement(self):
        original = os.lstat
        observed = []
        def named_stat(path, *args, **kwargs):
            value = original(path, *args, **kwargs)
            name = Path(path)
            if (name.name == 'config' and name.parent.name == '.git'
                    and name.parent.parent.name.startswith('motet-fix-')):
                observed.append(str(name))
                return self._stat_with(value, st_ctime_ns=value.st_ctime_ns - 100)
            return value
        with patch.object(os, 'lstat', side_effect=named_stat):
            folder = self.backend.make_fix('12345678', self.base)
            self.folders.append(('fix', folder))
            current = self.backend._run(['rev-parse', 'HEAD'], cwd=folder).stdout.decode('ascii').strip()
        self.assertTrue(observed, 'The named config timestamp seam was not exercised')
        self.assertEqual(current, self.base)

    def test_fix_config_rejects_each_changed_descriptor_stamp_field(self):
        folder = Path(self.backend.make_fix('12345678', self.base))
        self.folders.append(('fix', str(folder)))
        config = folder / '.git' / 'config'
        entry, original = os.lstat(config), os.fstat
        for field in ('st_size', 'st_mtime_ns', 'st_ctime_ns'):
            with self.subTest(field=field):
                reads = []
                def descriptor_stat(fd):
                    value = original(fd)
                    if os.path.samestat(entry, value):
                        reads.append(fd)
                        if len(reads) == 2:
                            return self._stat_with(value, **{field: getattr(value, field) + 1})
                    return value
                with patch.object(os, 'fstat', side_effect=descriptor_stat):
                    with self.assertRaises(fix_git.GitError) as error:
                        self.backend._validate_fix_config(folder)
                self.assertEqual(error.exception.code, 'fix_folder')
                self.assertEqual(len(reads), 2)

    def test_fix_config_name_must_still_identify_the_opened_file(self):
        folder = Path(self.backend.make_fix('12345678', self.base))
        self.folders.append(('fix', str(folder)))
        config, original = folder / '.git' / 'config', os.lstat
        reads = []
        def named_stat(path, *args, **kwargs):
            value = original(path, *args, **kwargs)
            if Path(path) == config:
                reads.append(path)
                if len(reads) == 2:
                    return self._stat_with(value, st_ino=value.st_ino + 1)
            return value
        with patch.object(os, 'lstat', side_effect=named_stat):
            with self.assertRaises(fix_git.GitError) as error:
                self.backend._validate_fix_config(folder)
        self.assertEqual(error.exception.code, 'fix_folder')
        self.assertEqual(len(reads), 2)

    def test_fix_config_rejects_a_new_link_seen_by_either_query(self):
        folder = Path(self.backend.make_fix('12345678', self.base))
        self.folders.append(('fix', str(folder)))
        config = folder / '.git' / 'config'
        entry = os.lstat(config)
        for query in ('lstat', 'fstat'):
            with self.subTest(query=query):
                original = getattr(os, query)
                reads = []
                def changed_link(value, *args, **kwargs):
                    info = original(value, *args, **kwargs)
                    relevant = Path(value) == config if query == 'lstat' else os.path.samestat(entry, info)
                    if relevant:
                        reads.append(value)
                        if len(reads) == 2:
                            return self._stat_with(info, st_nlink=2)
                    return info
                with patch.object(os, query, side_effect=changed_link):
                    with self.assertRaises(fix_git.GitError) as error:
                        self.backend._validate_fix_config(folder)
                self.assertEqual(error.exception.code, 'fix_folder')
                self.assertEqual(len(reads), 2)

    def test_fix_local_config_is_data_and_cannot_redirect_a_base_handoff(self):
        folder = Path(self.backend.make_fix('12345678', self.base)); self.folders.append(('fix', str(folder)))
        before = self.refs(self.backend.repo)
        sentinel = self.root / 'config-command-ran'
        config = folder / '.git/config'
        original = config.read_text()
        probe = self.root / 'ssh-probe.py'
        probe.write_text('from pathlib import Path\nimport sys\nPath(' + repr(str(sentinel)) + ').write_text("ran")\nsys.exit(1)\n')
        command = shlex.quote(Path(sys.executable).as_posix()) + ' ' + shlex.quote(probe.as_posix())
        cases = (
            '[url "ssh://host.invalid/repo"]\n\tinsteadOf = ' + json.dumps(str(self.backend.repo), ensure_ascii=False) + '\n'
            '\tinsteadOf = ' + json.dumps(self.backend.repo.as_posix(), ensure_ascii=False) + '\n'
            '[core]\n\tsshCommand = ' + json.dumps(command, ensure_ascii=False) + '\n',
            '[include]\n\tpath = ' + str(self.root / 'untrusted-config') + '\n',
            '[credential]\n\thelper = !touch ' + str(sentinel) + '\n',
            '[alias]\n\tfetch = !touch ' + str(sentinel) + '\n',
        )
        for extra in cases:
            with self.subTest(kind=extra.splitlines()[0]):
                config.write_text(original + extra)
                with self.assertRaises(fix_git.GitError):self.backend.place_base(folder, self.base)
                self.assertFalse(sentinel.exists())
                self.assertEqual(self.refs(self.backend.repo), before)
        config.write_text(original)
        self.backend.place_base(folder, self.base)
        self.assertEqual(self.git('rev-parse', 'refs/motet/base', cwd=folder).strip(), self.base)

    def test_fix_objects_are_independent_and_no_remote_or_alternate_exists(self):
        folder = Path(self.backend.make_fix('12345678', self.base)); self.folders.append(('fix', str(folder)))
        self.assertEqual(self.git('remote', cwd=folder).strip(), '')
        self.assertFalse((folder / '.git/objects/info/alternates').exists())
        object_files = [p for p in (folder / '.git/objects').rglob('*') if p.is_file()]
        self.assertTrue(object_files)
        self.assertTrue(all(p.stat().st_nlink == 1 for p in object_files))
        pack = next((p for p in object_files if p.suffix == '.pack'), object_files[0])
        pack.chmod(0o600); pack.write_bytes(b'A deliberately damaged fictional object.')
        result = self.git('--git-dir', self.backend.repo, 'fsck', '--full')
        self.assertNotIn('error:', result)

    def test_alternates_and_hardlinks_are_refused_before_take_in(self):
        folder = Path(self.backend.make_fix('12345678', self.base)); self.folders.append(('fix', str(folder)))
        alternate = folder / '.git/objects/info/alternates'; alternate.write_text(str(self.backend.repo / 'objects'))
        with self.assertRaises(fix_git.GitError): self.backend.verify_fix(folder)
        alternate.unlink()
        if os.name != 'nt':
            source = next(p for p in (folder / '.git/objects').rglob('*') if p.is_file())
            link = folder / '.git/objects/info/linked'
            os.link(source, link)
            with self.assertRaises(fix_git.GitError): self.backend.verify_fix(folder)

    def test_one_parent_must_equal_fresh_dev_and_real_rebase_handoff_works(self):
        folder, commit, _taken = self.deliver()
        advanced = self.commit(self.owner, 'upstream.txt', 'An upstream change.\n')
        self.git('push', 'origin', 'dev', cwd=self.owner)
        stale = self.backend.take_in(folder, '12345678', commit, self.binding)
        self.assertFalse(stale['parent_matches']); self.assertEqual(stale['D'], advanced)
        self.backend.place_base(folder, advanced)
        self.assertEqual(self.git('rev-parse', 'refs/motet/base', cwd=folder).strip(), advanced)
        self.git('rebase', 'refs/motet/base', cwd=folder)
        rebased = self.git('rev-parse', 'HEAD', cwd=folder).strip()
        taken = self.backend.take_in(folder, '12345678', rebased, self.binding)
        self.assertTrue(taken['parent_matches'])
        self.assertEqual(taken['D'], advanced)
        self.assertIn('example.txt', taken['diff']); self.assertNotIn('upstream.txt', taken['diff'])
        self.assertIn('Change an example', taken['message'])
        second = self.commit(folder, 'second.txt', 'A second commit.\n')
        self.assertFalse(self.backend.take_in(folder, '12345678', second, self.binding)['parent_matches'])

    def test_marker_commit_must_equal_the_actual_fix_branch_tip(self):
        folder, commit, _taken = self.deliver()
        self.commit(folder, 'second.txt', 'A later change.\n')
        with self.assertRaises(fix_git.GitError): self.backend.take_in(folder, '12345678', commit, self.binding)

    def test_lease_rejects_deleted_rewound_and_advanced_dev_at_the_push(self):
        for mutation in ('delete', 'rewind', 'advance'):
            with self.subTest(mutation=mutation):
                self.git('--git-dir', self.origin, 'update-ref', 'refs/heads/dev', self.base)
                folder, commit, taken = self.deliver()
                advanced = None
                if mutation == 'advance':
                    self.git('reset', '--hard', self.base, cwd=self.owner)
                    advanced = self.commit(self.owner, 'raced.txt', 'A concurrent change.\n')
                original = self.backend.runner
                invoked = []
                def race(argv, **kwargs):
                    if 'push' in argv:
                        invoked.append(argv)
                        if mutation == 'delete': self.git('--git-dir', self.origin, 'update-ref', '-d', 'refs/heads/dev')
                        else:
                            oid = self.first if mutation == 'rewind' else advanced
                            if mutation == 'advance': self.git('push', str(self.origin), advanced + ':refs/heads/race', cwd=self.owner)
                            self.git('--git-dir', self.origin, 'update-ref', 'refs/heads/dev', oid)
                    return original(argv, **kwargs)
                self.backend.runner = race
                try: outcome = self.backend.push(self.binding, taken['D'], commit)
                finally: self.backend.runner = original
                self.assertEqual(outcome, 'moved')
                self.assertEqual(len(invoked), 1)
                tail = invoked[0][invoked[0].index('push'):]
                self.assertEqual(tail, ['push', '--porcelain', '--no-verify', '--no-follow-tags',
                    '--force-with-lease=refs/heads/dev:' + self.base, str(self.origin), commit + ':refs/heads/dev'])
                value = self.git('--git-dir', self.origin, 'rev-parse', '--verify', 'refs/heads/dev', check=False).strip()
                self.assertEqual(value, '' if mutation == 'delete' else self.first if mutation == 'rewind' else advanced)

    def test_old_value_change_prevents_any_push_and_policy_rejection_is_distinct(self):
        folder, commit, taken = self.deliver()
        advanced = self.commit(self.owner, 'advanced.txt', 'A fresh upstream change.\n')
        self.git('push', 'origin', 'dev', cwd=self.owner)
        self.assertEqual(self.backend.push(self.binding, taken['D'], commit), 'moved')
        self.git('--git-dir', self.origin, 'update-ref', 'refs/heads/dev', self.base)
        original = self.backend.runner
        def rejected(argv, **kwargs):
            if 'push' in argv:
                return subprocess.CompletedProcess(argv, 1, ('!\t' + commit + ':refs/heads/dev\t[remote rejected] (policy)\n').encode(), b'')
            return original(argv, **kwargs)
        self.backend.runner = rejected
        try:self.assertEqual(self.backend.push(self.binding, taken['D'], commit), 'rejected')
        finally:self.backend.runner = original

    def test_uncertain_push_and_failed_settlement_remain_unconfirmed_then_ancestry_proves_landed(self):
        folder, commit, taken = self.deliver()
        original = self.backend.runner
        def timeout(argv, **kwargs):
            if 'push' in argv:raise subprocess.TimeoutExpired(argv, 120)
            return original(argv, **kwargs)
        self.backend.runner = timeout
        try:self.assertEqual(self.backend.push(self.binding, taken['D'], commit), 'unknown')
        finally:self.backend.runner = original
        self.assertFalse(self.backend.landed(self.binding, commit))
        self.assertEqual(self.backend.push(self.binding, taken['D'], commit), 'merged')
        self.assertTrue(self.backend.landed(self.binding, commit))
        self.git('fetch', str(self.origin), 'dev', cwd=self.owner)
        self.git('reset', '--hard', commit, cwd=self.owner)
        tip = self.commit(self.owner, 'later.txt', 'A later upstream change.\n')
        self.git('push', 'origin', 'dev', cwd=self.owner)
        self.assertTrue(self.backend.landed(self.binding, commit))
        with patch.object(self.backend, '_ls_dev', side_effect=fix_git.GitError()):
            self.assertIsNone(self.backend.landed(self.binding, commit))

    def test_export_is_plain_exact_and_attributes_or_hooks_do_not_hide_files(self):
        folder, commit, _taken = self.deliver()
        self.commit(folder, '.gitattributes', 'example.txt export-ignore\n')
        commit = self.commit(folder, 'AGENTS.md', 'A fictional instruction that is data, never loaded by the reviewer.\n')
        taken = self.backend.take_in(folder, '12345678', commit, self.binding)
        # Export works for any stored commit; the controller separately refuses
        # this multi-commit shape before review.
        marker = self.root / 'hook-was-run'
        hook = Path(folder) / '.git/hooks/post-checkout'; hook.parent.mkdir(exist_ok=True)
        hook.write_text('#!/bin/sh\ntouch "' + str(marker) + '"\n'); hook.chmod(0o700)
        export = self.export(commit)
        self.assertFalse((export / '.git').exists()); self.assertFalse((export / 'files/.git').exists())
        self.assertEqual((export / 'files/example.txt').read_text(), 'A clean fictional change.\n')
        self.assertTrue((export / 'files/AGENTS.md').is_file()); self.assertFalse(marker.exists())
        rows = [json.loads(line) for line in (export / 'MOTET-TREE.txt').read_text().splitlines()]
        for row in rows:self.assertEqual(fix_git._blob_id((export / 'files' / row['path']).read_bytes()), row['oid'])
        self.assertEqual(len(rows), len([p for p in (export / 'files').rglob('*') if p.is_file()]))

    def test_export_symlink_is_a_plain_target_text_file_and_manifest_name_cannot_clash(self):
        folder, commit, _taken = self.deliver(name='MOTET-TREE.txt', text='A repository file with the manifest name.\n')
        target = b'example-target.txt'
        oid = self.git('hash-object', '-w', '--stdin', cwd=folder, input=target).strip()
        self.git('update-index', '--add', '--cacheinfo', '120000,' + oid + ',example-link', cwd=folder)
        self.git('commit', '-m', 'Add a fictional link', cwd=folder)
        commit = self.git('rev-parse', 'HEAD', cwd=folder).strip()
        self.backend.take_in(folder, '12345678', commit, self.binding)
        export = self.export(commit)
        self.assertFalse((export / 'files/example-link').is_symlink())
        self.assertEqual((export / 'files/example-link').read_bytes(), target)
        self.assertEqual((export / 'files/MOTET-TREE.txt').read_text(), 'A repository file with the manifest name.\n')
        self.assertTrue((export / 'MOTET-TREE.txt').read_text().startswith('{'))

    def test_all_export_paths_validate_before_any_blob_or_manifest_is_written(self):
        for path in ('../outside', '/absolute', 'safe/../outside', 'C:/outside', 'safe\\outside', 'nul\0name', 'CON.txt', 'nested/LPT1', 'thing:stream'):
            with self.subTest(path=path):
                folder = self.backend._temp('motet-review-')
                row = {'path':'good.txt','mode':'100644','kind':'blob','oid':self.base}
                bad = dict(row, path=path)
                with patch.object(self.backend, '_tree', return_value=[row, bad]), \
                     patch.object(self.backend, '_temp', return_value=folder), \
                     patch.object(self.backend, '_run') as runner:
                    with self.assertRaises(fix_git.GitError):self.backend.export_review(self.base)
                    runner.assert_not_called()
                self.assertFalse(folder.exists()); self.assertFalse((self.root / 'outside').exists())

    def test_export_case_unicode_prefix_collisions_and_submodules_refuse(self):
        row = {'path':'Example.txt','mode':'100644','kind':'blob','oid':self.base}
        cases = ([row, dict(row,path='example.txt')],
                 [dict(row,path='caf\u00e9.txt'), dict(row,path='cafe\u0301.txt')],
                 [dict(row,path='dir'), dict(row,path='DIR/child')],
                 [dict(row,path='submodule',mode='160000',kind='commit')])
        for rows in cases:
            with self.subTest(rows=rows), patch.object(self.backend,'_tree',return_value=rows):
                with self.assertRaises(fix_git.GitError):self.backend.export_review(self.base)

    def test_names_use_the_release_loader_and_refuse_non_words_and_links(self):
        path = self.owner / '.git/motet-private-names'
        self.assertEqual(self.backend.names(self.owner), [])
        path.write_text('FictionalPrivate\nCaf\u00e9\n', encoding='utf-8')
        self.assertEqual(self.backend.names(self.owner), ['FictionalPrivate', 'Caf\u00e9'])
        path.write_bytes('Caf\u00e9\n'.encode('cp1252'))
        with self.assertRaises(fix_git.GitError):self.backend.names(self.owner)
        for value in ('two words\n', 'punctuation-name\n'):
            path.write_text(value, encoding='utf-8')
            with self.assertRaises(fix_git.GitError):self.backend.names(self.owner)
        path.unlink()
        if os.name != 'nt':
            path.symlink_to(self.owner / 'baseline.txt')
            with self.assertRaises(fix_git.GitError):self.backend.names(self.owner)

    def test_scans_clean_export_and_reject_chosen_private_name_or_commit_message(self):
        folder, commit, taken = self.deliver()
        export = self.export(commit)
        self.backend.scan_review(taken['D'], commit, export, self.owner)
        names = self.owner / '.git/motet-private-names'; names.write_text('FictionalPrivate\n', encoding='utf-8')
        self.git('reset', '--hard', self.base, cwd=folder)
        commit = self.commit(folder, 'example.txt', 'FictionalPrivate\n')
        taken = self.backend.take_in(folder, '12345678', commit, self.binding); export = self.export(commit)
        with self.assertRaises(fix_git.GitError) as error:self.backend.scan_review(taken['D'],commit,export,self.owner)
        self.assertEqual(error.exception.code,'scan')
        self.git('reset', '--hard', self.base, cwd=folder)
        commit = self.commit(folder, 'example.txt', 'A clean change.\n', 'Mention FictionalPrivate')
        taken = self.backend.take_in(folder, '12345678', commit, self.binding); export = self.export(commit)
        with self.assertRaises(fix_git.GitError):self.backend.scan_review(taken['D'],commit,export,self.owner)

    def test_scan_environment_keeps_windows_owner_identity_without_a_pwd_database(self):
        folder, commit, taken = self.deliver()
        export = self.export(commit)
        self.backend._inherited['USERNAME'] = 'FictionalAccount'
        original_runner, original_import = self.backend.runner, __import__
        checked = []
        def without_pwd(name, *args, **kwargs):
            if name == 'pwd':
                raise ImportError('Windows has no password database module')
            return original_import(name, *args, **kwargs)
        def observe(argv, **kwargs):
            if len(argv) > 1 and Path(argv[1]).name == 'check_privacy.py':
                # getpass on Windows depends on USERNAME. Exercise that exact
                # requirement even on hosts that have a password database.
                with patch.dict(os.environ, kwargs['env'], clear=True), \
                        patch('builtins.__import__', side_effect=without_pwd):
                    try:
                        owner = getpass.getuser()
                    except (OSError, ImportError):
                        self.fail('The scan environment cannot identify the Windows owner')
                self.assertEqual(owner, 'FictionalAccount')
                checked.append(True)
            return original_runner(argv, **kwargs)
        self.backend.runner = observe
        try:self.backend.scan_review(taken['D'], commit, export, self.owner)
        finally:self.backend.runner = original_runner
        self.assertEqual(checked, [True])

    def test_secret_scan_uses_the_plain_export_and_stops_on_nonzero(self):
        folder, commit, taken = self.deliver(text='token = "' + 'sk-ant-' + 'x' * 30 + '"\n')
        export = self.export(commit)
        with self.assertRaises(fix_git.GitError) as error:self.backend.scan_review(taken['D'],commit,export,self.owner)
        self.assertEqual(error.exception.code,'scan')

    def test_export_unicode_names_and_readonly_temporary_cleanup(self):
        folder, commit, _taken = self.deliver(name='caf\u00e9.txt', text='A fictional accented filename.\n')
        export = self.export(commit)
        self.assertEqual((export / 'files/caf\u00e9.txt').read_text(), 'A fictional accented filename.\n')
        readonly = export / 'files/caf\u00e9.txt'; readonly.chmod(0o400)
        self.backend.discard_export(export)
        self.assertFalse(export.exists())
        self.backend.discard_fix(folder)
        self.assertFalse(Path(folder).exists())

    def test_diff_size_limit_and_cleanup_never_touch_an_unowned_folder(self):
        folder = self.backend.make_fix('12345678', self.base); self.folders.append(('fix', folder))
        commit = self.commit(folder, 'large.txt', 'x' * 210000 + '\n')
        with self.assertRaises(fix_git.GitError) as error:
            self.backend.take_in(folder, '12345678', commit, self.binding)
        self.assertEqual(error.exception.code, 'too_large')
        unowned = self.root / 'motet-fix-unowned'; unowned.mkdir()
        (unowned / 'keep.txt').write_text('Keep this fictional owner file.\n')
        with self.assertRaises(fix_git.GitError):self.backend.discard_fix(unowned)
        with self.assertRaises(fix_git.GitError):self.backend.discard_export(unowned)
        self.assertTrue((unowned / 'keep.txt').is_file())


if __name__ == '__main__':unittest.main()
