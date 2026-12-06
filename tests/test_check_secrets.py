#!/usr/bin/env python3
"""The release checker can scan plain review exports without consulting Git."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import check_secrets as scanner


class SecretExportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.export = self.root / 'export'
        self.export.mkdir()
        self.secret = 'sk-ant-' + 'x' * 30

    def test_plain_export_scans_every_file_without_running_git(self):
        for folder, filename in (('node_modules', 'sample.js'), ('__pycache__', 'sample.pyc')):
            (self.export / folder).mkdir()
            (self.export / folder / filename).write_text(self.secret, encoding='utf-8')
        with patch.object(scanner, 'git_index', side_effect=AssertionError('export called Git')):
            hits, unread, icons = scanner.run(str(self.export), export=True)
        self.assertEqual({p for p, _ in hits}, {os.path.join('node_modules', 'sample.js'),
                                               os.path.join('__pycache__', 'sample.pyc')})
        self.assertEqual(unread, [])
        self.assertEqual(icons, [])

    def test_root_cli_never_scans_the_parent_repository_index(self):
        env = dict(os.environ, HOME=str(self.root), GIT_CONFIG_NOSYSTEM='1')
        subprocess.run(['git', '-c', 'core.hooksPath=' + os.devnull, 'init', '-q', str(self.root)],
                       check=True, env=env)
        (self.root / 'outside.txt').write_text(self.secret, encoding='utf-8')
        subprocess.run(['git', '-C', str(self.root), 'add', 'outside.txt'], check=True, env=env)
        script = str(Path(scanner.__file__).resolve())
        def check():
            return subprocess.run([sys.executable, script, '--root', str(self.export)], env=env,
                                  cwd=str(self.root), capture_output=True, text=True, timeout=10)
        clean = check()
        self.assertEqual(clean.returncode, 0, clean.stdout + clean.stderr)
        (self.export / 'review.txt').write_text(self.secret, encoding='utf-8')
        leaked = check()
        self.assertEqual(leaked.returncode, 1, leaked.stdout + leaked.stderr)
        self.assertIn('SECRET  review.txt', leaked.stdout)
        self.assertNotIn('outside.txt', leaked.stdout)
        self.assertNotIn(self.secret, leaked.stdout + leaked.stderr)

    def test_export_root_must_be_an_existing_plain_directory(self):
        for root in (self.root / 'missing', self.root / 'file.txt'):
            if root.name == 'file.txt':
                root.write_text('plain', encoding='utf-8')
            hits, unread, icons = scanner.run(str(root), export=True)
            self.assertEqual(hits, [])
            self.assertTrue(unread)
            self.assertEqual(icons, [])
        if os.name != 'nt' and hasattr(os, 'symlink'):
            linked = self.root / 'linked'
            linked.symlink_to(self.export, target_is_directory=True)
            self.assertTrue(scanner.run(str(linked), export=True)[1])


if __name__ == '__main__':
    unittest.main()
