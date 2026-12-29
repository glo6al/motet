"""Separate hook credentials, atomic publication and real installed-hook round trips.

Only synthetic homes and loopback fixtures; never installed provider programs.
"""
import contextlib
import http.client
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
sys.path.insert(1, str(ROOT / 'scripts'))
import server
import install_hooks


class Fixture:

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.home = Path(os.path.realpath(self.temp.name))
        self.saved = patch.multiple(server, HOME=str(self.home), KEY='', HOOK_KEY='', PORT=0)
        self.saved.start()
        self.addCleanup(self.saved.stop)
        self.addCleanup(self.temp.cleanup)

    def files(self):
        directory = self.home / '.live-room'
        return {p.name: p.read_bytes() for p in directory.iterdir()
                if p.name in ('key', 'hook-key', 'header')}


class KeyTests(Fixture, unittest.TestCase):
    def test_upgrade_preserves_room_bytes_and_owner_epoch_across_restart(self):
        d = Path(server.key_directory())
        original = b'fictional-room-key-unchanged-0123456789\n'
        fd = server.private_storage.create_private_file(str(d / 'key'))
        with os.fdopen(fd, 'wb') as stream: stream.write(original)
        room = server.load_key()
        before = self.files()
        import hashlib
        epoch = hashlib.sha256(room.encode()).hexdigest()
        self.assertEqual(before['key'], original)
        self.assertNotEqual(room, server.HOOK_KEY)
        self.assertEqual(before['header'], ('X-Live-Room-Key: ' + server.HOOK_KEY + '\n').encode())
        self.assertEqual(server.load_key(), room)
        self.assertEqual(self.files(), before)
        self.assertEqual(hashlib.sha256(server.load_key().encode()).hexdigest(), epoch)

    def test_transient_existing_room_read_failure_does_not_rotate_or_publish(self):
        room = server.load_key(); before = self.files()
        import hashlib
        from attachments_store import AttachmentStore
        epoch = hashlib.sha256(room.encode()).hexdigest()
        store = AttachmentStore(str(self.home / '.live-room'), enabled=True, owner_epoch=epoch)
        capability = store._token('draft', 'a' * 32, 1)
        store.close()
        # Refuse the open each system makes for the page pass: on Windows load_key opens it with os.open, since
        # older Windows page passes keep the folder's access list (server.load_key); elsewhere through
        # private_storage.open_private_file.
        owner, name = (server.os, 'open') if server.WIN else (server.private_storage, 'open_private_file')
        real = getattr(owner, name)
        def transient(path, *args, **kwargs):
            if Path(path).name == 'key':
                raise PermissionError('fictional sharing refusal')
            return real(path, *args, **kwargs)
        with patch.object(owner, name, transient):
            with self.assertRaises(OSError): server.load_key()
        self.assertEqual(self.files(), before)
        self.assertEqual(server.load_key(), room)
        self.assertEqual(self.files(), before)
        store = AttachmentStore(str(self.home / '.live-room'), enabled=True,
                                owner_epoch=hashlib.sha256(server.load_key().encode()).hexdigest())
        try:
            self.assertEqual(store.db.execute("SELECT value FROM meta WHERE key='owner_epoch'").fetchone()[0], epoch)
            self.assertEqual(store._token('draft', 'a' * 32, 1), capability)
        finally: store.close()

    def test_invalid_existing_key_stops_without_changing_any_key_file(self):
        server.load_key()
        for name in ('key', 'hook-key'):
            with self.subTest(name=name):
                path = self.home / '.live-room' / name
                old = path.read_bytes(); path.write_bytes(b'broken')
                before = self.files()
                with self.assertRaises(ValueError): server.load_key()
                self.assertEqual(self.files(), before)
                path.write_bytes(old)

    @unittest.skipIf(os.name == 'nt', 'POSIX mode checks; Windows creation uses protected ACL helpers')
    def test_wrong_permissions_do_not_repair_or_replace_existing_room_key(self):
        server.load_key(); p = self.home / '.live-room' / 'key'; p.chmod(0o644)
        before = self.files()
        with self.assertRaises(OSError): server.load_key()
        self.assertEqual(self.files(), before); self.assertEqual(p.stat().st_mode & 0o777, 0o644)

    def test_only_missing_key_creates_and_failed_publication_recovers(self):
        real = os.replace
        def before_hook(source, target):
            if Path(target).name == 'hook-key': raise OSError('fictional interrupted rename')
            return real(source, target)
        with patch.object(server.os, 'replace', before_hook):
            with self.assertRaises(OSError): server.load_key()
        room = (self.home / '.live-room' / 'key').read_bytes()
        self.assertNotIn('hook-key', self.files())
        self.assertEqual(server.load_key().encode(), room)
        self.assertIn('header', self.files())

    def test_crash_between_hook_and_header_repairs_header_and_cleans_temporary(self):
        room = server.load_key(); directory = self.home / '.live-room'
        (directory / 'hook-key').unlink()
        real = os.replace
        def header_failure(source, target):
            if Path(target).name == 'header': raise OSError('fictional interrupted header')
            return real(source, target)
        with patch.object(server.os, 'replace', header_failure):
            with self.assertRaises(OSError): server.load_key()
        hook = (directory / 'hook-key').read_bytes()
        (directory / '.motet-header-leftover').write_text('fictional partial')
        self.assertEqual(server.load_key(), room)
        self.assertEqual((directory / 'hook-key').read_bytes(), hook)
        self.assertEqual((directory / 'header').read_text(), 'X-Live-Room-Key: ' + hook.decode() + '\n')
        self.assertFalse(list(directory.glob('.motet-*-*')))

    def test_windows_upgrade_accepts_old_inherited_page_pass(self):
        directory = Path(server.key_directory())
        original = b'fictional-old-page-pass-0123456789\n'
        fd, temporary = tempfile.mkstemp(dir=str(directory))
        with os.fdopen(fd, 'wb') as stream: stream.write(original)
        os.replace(temporary, directory / 'key')
        real = server.private_storage.open_private_file
        def checked(path, **kwargs):
            self.assertNotEqual(Path(path).name, 'key', 'Old Windows page pass must not need a private access list')
            return real(path, **kwargs)
        load = server.load_key
        def windows_load():
            with patch.object(server, 'WIN', True): return load()
        with patch.object(server, 'load_key', windows_load), patch.object(server.private_storage, 'open_private_file', checked):
            listener, lock = server.prepare_server()
            listener.server_close(); server.private_storage.close_lock(lock)
        self.assertEqual((directory / 'key').read_bytes(), original)
        self.assertEqual(server.KEY, original.decode().strip())

    def test_windows_hook_pass_still_requires_its_private_access_list(self):
        server.load_key()
        before = self.files()
        hook = str(self.home / '.live-room' / 'hook-key')
        with patch.object(server, 'WIN', True), patch.object(
                server.private_storage, 'open_private_file',
                side_effect=OSError('Fictional hook pass access list refusal')) as strict:
            with self.assertRaisesRegex(OSError, 'hook pass access list refusal'):
                server.load_key()
        strict.assert_called_once_with(hook, single_link=True)
        self.assertEqual(self.files(), before)

    def test_cleanup_keeps_self_init_folder_and_unrelated_files(self):
        directory = Path(server.key_directory())
        leftover = directory / '.motet-self-init-abc123'; leftover.mkdir()
        (leftover / 'keep').write_text('fictional unfinished init')
        unrelated = directory / '.motet-other-temp'; unrelated.write_text('keep')
        matching_folder = directory / '.motet-header-folder'; matching_folder.mkdir()
        for prefix in ('.motet-key-', '.motet-hook-key-', '.motet-header-'):
            (directory / (prefix + 'stale')).write_text('partial')
        server.load_key()
        self.assertEqual((leftover / 'keep').read_text(), 'fictional unfinished init')
        self.assertEqual(unrelated.read_text(), 'keep')
        self.assertTrue(matching_folder.is_dir())
        for prefix in ('.motet-key-', '.motet-hook-key-', '.motet-header-'):
            self.assertFalse((directory / (prefix + 'stale')).exists())

    def test_startup_refusals_have_plain_messages(self):
        for error in (OSError('Another Motet is running'), OSError('Port is busy'), ValueError('Invalid page pass')):
            with self.subTest(error=str(error)), patch.object(server, 'prepare_server', side_effect=error):
                with self.assertRaises(SystemExit) as refusal: server.start_server()
                self.assertIn(str(error), str(refusal.exception))

    def test_private_creators_are_used_for_every_published_file(self):
        real = server.private_storage.create_private_temp
        with patch.object(server.private_storage, 'create_private_temp', wraps=real) as create:
            server.load_key()
        self.assertEqual([c.args[1] for c in create.call_args_list],
                         ['.motet-key-', '.motet-hook-key-', '.motet-header-'])
        if os.name != 'nt':
            for name in self.files():
                self.assertEqual((self.home / '.live-room' / name).stat().st_mode & 0o777, 0o600)

    def test_private_creation_failure_stops_startup(self):
        with patch.object(server.private_storage, 'create_private_temp', side_effect=OSError('not private')):
            with self.assertRaises(OSError): server.load_key()
        self.assertEqual(self.files(), {})

    def test_port_busy_preserves_published_hook_header_for_rollback(self):
        server.load_key(); before = self.files()
        with socket.socket() as busy:
            busy.bind(('127.0.0.1', 0)); busy.listen()
            with patch.object(server, 'PORT', busy.getsockname()[1]):
                with patch.object(server, 'load_key', wraps=server.load_key) as load:
                    with self.assertRaisesRegex(OSError, 'Port .* is unavailable'): server.prepare_server()
                    load.assert_not_called()
        self.assertEqual(self.files(), before)

    def test_lifetime_lock_refuses_second_start_before_key_publication(self):
        listener, lock = server.prepare_server()
        try:
            before = self.files()
            with patch.object(server, 'load_key', wraps=server.load_key) as load:
                with self.assertRaisesRegex(OSError, 'Another Motet is running'): server.prepare_server()
                load.assert_not_called()
            self.assertEqual(self.files(), before)
        finally:
            listener.server_close(); server.private_storage.close_lock(lock)


class HookHTTPTests(Fixture, unittest.TestCase):
    # Do not inherit/repeat the key tests as additional cases.
    def setUp(self):
        super().setUp()
        self.room = server.load_key(); server.KEY = self.room; self.hook = server.HOOK_KEY
        self.srv = server.Server(('127.0.0.1', 0), server.H)
        server.PORT = self.srv.server_address[1]
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True); self.thread.start()
        self.addCleanup(self.srv.server_close); self.addCleanup(self.srv.shutdown)
        self.state = patch.multiple(server, AGENTS={}, PENDING={}, HOOKED={}, LOG=[],
                                    APPROVER=time.time(), HOLD_SECONDS=8, MESSAGING=None,
                                    CLAUDE_MANAGED=None, CLAUDE_MANAGED_FAILED=False)
        self.state.start(); self.addCleanup(self.state.stop)
        self.ownership = patch.object(server, 'claude_permission_ownership', return_value={'classification': 'unmanaged'})
        self.ownership.start(); self.addCleanup(self.ownership.stop)
        self.payload = {'session_id': '11111111-1111-4111-8111-111111111111', 'hook_event_name': 'PermissionRequest',
                        'tool_name': 'Bash', 'tool_input': {'command': 'echo fictional'}}

    def request(self, route, key, data):
        connection = http.client.HTTPConnection('127.0.0.1', server.PORT, timeout=5)
        try:
            connection.request('POST', route, json.dumps(data), {'X-Live-Room-Key': key, 'Content-Type': 'application/json'})
            response = connection.getresponse(); return response.status, response.read()
        finally: connection.close()

    def test_hook_key_cannot_decide_but_room_key_can(self):
        result = []
        thread = threading.Thread(target=lambda: result.append(self.request('/permission', self.hook, self.payload)))
        thread.start()
        deadline = time.monotonic() + 3
        while not server.PENDING and time.monotonic() < deadline: time.sleep(0.01)
        self.assertTrue(server.PENDING)
        pid = next(iter(server.PENDING))
        self.assertEqual(self.request('/decide', self.hook, {'pid': pid, 'allow': True})[0], 403)
        self.assertIsNone(server.PENDING[pid]['allow'])
        self.assertEqual(self.request('/decide', self.room, {'pid': pid, 'allow': True})[0], 200)
        thread.join(4); self.assertFalse(thread.is_alive())
        self.assertIn(b'allow', result[0][1])

    def test_both_installed_hook_forms_with_old_and_published_headers(self):
        header = self.home / '.live-room' / 'header'
        published = header.read_bytes()
        self.assertEqual(published, ('X-Live-Room-Key: ' + self.hook + '\n').encode())
        self.assertNotEqual(self.hook, self.room)
        tell, ask = install_hooks.shell_commands(server.PORT)
        forms = [('python', [sys.executable, '-I', str(ROOT / 'scripts/motet_hook.py')]),
                 ('curl', None)]
        for form, executable in forms:
            if form == 'curl' and (os.name == 'nt' or not shutil.which('curl')):
                with self.subTest(form=form): self.skipTest('POSIX installed hook form is unavailable here')
                continue
            for old in (True, False):
                with self.subTest(form=form, old=old):
                    server.HOOKED.clear(); server.AGENTS.clear()
                    header.write_bytes(('X-Live-Room-Key: ' + self.room + '\n').encode() if old else published)
                    env = {**os.environ, 'HOME': str(self.home), 'USERPROFILE': str(self.home)}
                    def command(mode):
                        return executable + [mode, str(server.PORT), install_hooks.MARK] if executable else ['/bin/sh', '-c', (tell if mode == 'tell' else ask)['command']]
                    event = dict(self.payload, hook_event_name='Notification', notification_type='idle_prompt', message='Fictional notice')
                    done = subprocess.run(command('tell'), input=json.dumps(event).encode(), capture_output=True, env=env, timeout=5)
                    self.assertEqual(done.returncode, 0)
                    self.assertIn('c:' + self.payload['session_id'], server.HOOKED)
                    proc = subprocess.Popen(command('ask'), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
                    proc.stdin.write(json.dumps(self.payload).encode()); proc.stdin.close(); proc.stdin = None
                    deadline = time.monotonic() + 3
                    while not server.PENDING and time.monotonic() < deadline: time.sleep(0.01)
                    self.assertTrue(server.PENDING)
                    pid = next(iter(server.PENDING))
                    self.assertEqual(self.request('/decide', self.hook, {'pid': pid, 'allow': True})[0], 403)
                    self.assertIsNone(server.PENDING[pid]['allow'])
                    self.assertEqual(self.request('/decide', self.room, {'pid': pid, 'allow': True})[0], 200)
                    stdout, stderr = proc.communicate(timeout=5)
                    self.assertIn(b'allow', stdout); self.assertEqual(proc.returncode, 0, stderr)
        header.write_bytes(published)

    def test_hook_refreshes_only_existing_link_retention(self):
        aid = 'c:' + self.payload['session_id']
        link = {'parent': 'c:22222222-2222-4222-8222-222222222222', 'via': 'fictional', 'seen': 1}
        server.AGENTS[aid] = {'runtime':'Claude','name':'Fictional','parent':link['parent']}
        with patch.multiple(server, LINKS={aid:link}, SEEN_SAVED={aid:time.time()}), patch.object(server, 'save_links') as save:
            event = dict(self.payload, hook_event_name='Notification', notification_type='permission_prompt', message='Fictional event')
            self.assertEqual(self.request('/hook',self.hook,event)[0],200)
            self.assertGreater(link['seen'],1)
            self.assertEqual(link['parent'],'c:22222222-2222-4222-8222-222222222222')
            self.assertEqual(len(server.LINKS),1)
            save.assert_not_called()

    def test_retired_reply_hook_refused_without_delivery_or_state_changes(self):
        from officer_messaging import MessagingStore
        sessions = self.home / 'sessions'; sessions.mkdir()
        store = MessagingStore(str(self.home / 'messages'), str(sessions))
        try:
            store.db.execute("INSERT INTO peer_reply_hook_credentials VALUES (?,?,?,?,?)",
                             ('11111111-1111-4111-8111-111111111111','d'*64,1,'[\"codex\"]',time.time()))
            before = list(store.db.iterdump())
            state = (dict(server.AGENTS), dict(server.PENDING), list(server.LOG))
            with patch.object(server, 'MESSAGING', store):
                for route in ('/peer-reply/v1/challenge','/peer-reply/v1/receipt'):
                    data = {'credential_id':'11111111-1111-4111-8111-111111111111','nonce':'a'*64}
                    self.assertGreaterEqual(self.request(route,self.hook,data)[0],400)
            self.assertEqual(list(store.db.iterdump()),before)
            self.assertEqual((server.AGENTS,server.PENDING,server.LOG),state)
        finally: store.close()


if __name__ == '__main__': unittest.main()
