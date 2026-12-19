"""User-scoped setup against throwaway homes, including real private-file checks."""
import json
import os
from pathlib import Path
import sys
import subprocess
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
import antigravity_messages_install as installer
import private_storage as storage


class InstallTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name).resolve() / 'home'
        storage.make_private_folder(str(self.home))
        self.target = self.home / '.gemini/config/sidecars' / installer.SIDECAR
        self.state = self.home / '.live-room/antigravity-messages'

    def test_install_status_and_remove_never_change_native_settings_or_reveal_a_key(self):
        self.assertEqual(installer.local_state(self.home), {'installed': False})
        self.assertEqual(installer.install(self.home, ROOT, 12345), {'installed': True})
        config = installer.configuration(self.home)
        self.assertEqual(config['port'], 12345)
        self.assertEqual(len(config['key']), 64)
        storage.check_private(str(self.state / 'connection.json'), single_link=True)
        self.assertEqual(installer.local_state(self.home), {'installed': True})
        native = self.home / '.gemini/config/config.json'
        native.write_text('{"fictional_native_setting":true}')
        before = native.read_bytes()
        self.assertEqual(installer.install(self.home, ROOT, 12345), {'installed': True})
        self.assertEqual(installer.configuration(self.home), config)
        self.assertEqual(native.read_bytes(), before)
        manifest = json.loads((self.target / 'sidecar.json').read_text())
        self.assertEqual(set(manifest), {'command','args','restart_policy','display_name','description'})
        self.assertEqual(manifest['args'], ['-B', 'helper.py'])
        self.assertNotIn(config['key'], json.dumps(installer.local_state(self.home)))
        self.assertEqual(installer.remove(self.home), {'installed': False})
        self.assertIsNone(installer.configuration(self.home))
        self.assertEqual(native.read_bytes(), before)

    def test_installed_helper_imports_from_only_its_own_folder(self):
        installer.install(self.home, ROOT, 12345)
        program = r"""
from pathlib import Path
import sys
folder = Path(sys.argv[1]).resolve()
sys.path.insert(0, str(folder))
import helper
assert Path(helper.storage.__file__).resolve() == folder / 'private_storage.py'
assert 'duplum' not in sys.modules
assert helper.configuration(sys.argv[2])['port'] == 12345
"""
        result = subprocess.run([sys.executable, '-I', '-S', '-B', '-c', program,
                                 str(self.target), str(self.home)], cwd=self.home,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, encoding='utf-8', timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, '')
        # Importing the installed copy creates no files that invalidate setup.
        self.assertEqual(installer.install(self.home, ROOT, 12345), {'installed': True})

    def test_changed_asset_refuses_setup_and_remove_revokes_without_deleting_changes(self):
        installer.install(self.home, ROOT)
        path = self.target / 'helper.py'
        with storage.open_folder(str(self.target), writable=True) as folder:
            fd = folder.open_existing_rw('helper.py')
            try:
                os.lseek(fd, 0, os.SEEK_END); os.write(fd, b'\n# Fictional local edit.\n')
            finally:
                os.close(fd)
        before = path.read_bytes()
        with self.assertRaises(installer.InstallError): installer.install(self.home, ROOT)
        with self.assertRaises(installer.InstallError): installer.remove(self.home)
        self.assertIsNone(installer.configuration(self.home))
        self.assertEqual(path.read_bytes(), before)

    def test_partial_install_rolls_back_its_known_files_and_does_not_grant_a_key(self):
        write = installer._write
        def fail(folder, name, data, before):
            if name == 'installation.json': raise OSError('Fictional unavailable disk')
            return write(folder, name, data, before)
        with patch.object(installer, '_write', side_effect=fail):
            with self.assertRaises(OSError): installer.install(self.home, ROOT)
        self.assertIsNone(installer.configuration(self.home))
        self.assertEqual(list(self.target.iterdir()), [])
        self.assertEqual(installer.install(self.home, ROOT), {'installed': True})

    def test_invalid_port_and_unowned_existing_directory_are_refused(self):
        for port in (True, 0, 65536, '8793'):
            with self.assertRaises(installer.InstallError): installer.install(self.home, ROOT, port)
        installer.install(self.home, ROOT)
        with storage.open_folder(str(self.target), writable=True) as folder:
            fd = folder.create('foreign.txt'); os.close(fd)
        with self.assertRaises(installer.InstallError): installer.install(self.home, ROOT)

    def test_duplicate_descriptor_fields_are_not_authorization(self):
        installer.install(self.home, ROOT)
        with storage.open_folder(str(self.state), writable=True) as folder:
            before = installer._read(folder, 'connection.json')
            ambiguous = before.replace(b'"port": 8793', b'"port": 8793, "port": 8793')
            self.assertNotEqual(ambiguous, before)
            installer._write(folder, 'connection.json', ambiguous, before)
        self.assertIsNone(installer.configuration(self.home))
        self.assertEqual(installer.local_state(self.home), {'installed': False})

    @unittest.skipIf(os.name == 'nt', 'Symlink creation needs separate Windows user rights')
    def test_links_and_nonprivate_descriptors_never_supply_a_configuration(self):
        installer.install(self.home, ROOT)
        path = self.state / 'connection.json'
        path.chmod(0o644)
        self.assertIsNone(installer.configuration(self.home))
        path.chmod(0o600)
        saved = self.state / 'saved.json'; path.rename(saved); path.symlink_to(saved.name)
        self.assertIsNone(installer.configuration(self.home))
        with self.assertRaises(OSError): installer.install(self.home, ROOT)


if __name__ == '__main__':
    unittest.main()
