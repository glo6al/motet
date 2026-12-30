"""Disposable records and synchronous production entry points for D0."""
from contextlib import ExitStack, closing
from datetime import datetime, timezone
import importlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
from unittest.mock import patch
import uuid

ROOT = Path(__file__).resolve().parents[1]
NOW = 1_800_000_000
TITLE = 'Fictional Orchard'
NATIVE = str(uuid.UUID(int=1))
OTHER = str(uuid.UUID(int=2))
REQUEST = str(uuid.UUID(int=0xabc123, version=4))
PORT = 41001
sys.path.insert(0, str(ROOT / 'src'))


class ForbiddenIO(BaseException):
    """Do not let broad production exception handlers swallow an isolation failure."""


class EndOfPass(BaseException):
    pass


def prohibit_io(event, args):
    if event.startswith('socket.') or event in ('subprocess.Popen', 'os.system', 'os.spawn', 'os.posix_spawn'):
        raise ForbiddenIO(event)


def stamp(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat()


def lines(*records):
    return b''.join(json.dumps(record).encode('utf-8') + b'\n' for record in records)


class Fixture:
    def __init__(self, case, stack: ExitStack):
        self.case, self.stack = case, stack
        self.home = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix='d0-', dir=ROOT))).resolve()
        stack.enter_context(patch.dict(os.environ, {
            key: str(self.home) for key in ('HOME', 'USERPROFILE', 'APPDATA', 'LOCALAPPDATA',
                                            'XDG_CONFIG_HOME', 'XDG_DATA_HOME', 'TMPDIR', 'TEMP', 'TMP')
        }))
        stack.enter_context(patch.dict(os.environ, PORT=str(PORT), WINDOW_MIN='20'))
        self.host = importlib.import_module('server')
        self.directory_api = importlib.import_module('duplum.chat_directory')
        self.peer = importlib.import_module('duplum.peer_bridge')
        self.mod = importlib.import_module('duplum.claude_delivery')
        self.codex = importlib.import_module('duplum.codex_delivery')
        self.ag = importlib.import_module('duplum.antigravity')
        self.storage = importlib.import_module('duplum.private_storage')
        self.wall = NOW
        self.mono = 100
        stack.enter_context(patch.multiple(time, time=lambda: self.wall, monotonic=lambda: self.mono))
        stack.enter_context(patch.object(self.host, 'time', SimpleNamespace(
            time=time.time, sleep=lambda _: self.stop_pass())))
        self.stage, self.scan = {}, {'ready': case.scan}
        stack.enter_context(patch.multiple(self.host, HOME=str(self.home), AGENTS=self.stage,
                                           SCAN=self.scan, KEEP={}, WINDOW=1200, ROOM_QUIET=7200))
        self.codex_root = self.home / '.codex'
        self.sessions = self.codex_root / 'sessions'
        self.claude_root = self.home / '.claude' / 'projects'
        self.project = self.home / 'fictional-project'
        self.inside, self.outside = self.project / 'notes', self.home / 'elsewhere'
        for path in (self.sessions, self.claude_root, self.inside, self.outside):
            path.mkdir(parents=True)
        self.aid = {'codex': 'x:', 'claude': 'c:', 'antigravity': 'a:'}[case.provider] + NATIVE
        self.item = dict(runtime={'codex': 'Codex', 'claude': 'Claude', 'antigravity': 'Antigravity'}[case.provider],
                         cwd=str(self.project), name=TITLE)
        self.policy = {'providers': [case.provider], 'history_days': 'all'}
        self.store = self.host.MessagingStore(str(self.home / 'state'), str(self.sessions), cli='fictional-executable')
        stack.callback(self.store.close)
        with patch.object(sys, 'platform', 'darwin'), patch.object(subprocess, 'run', self.process_result):
            self.store.codex_available, _ = self.store.codex.probe('fictional-executable')
        self.store.codex.app_running = self.desktop_running
        stack.enter_context(patch.object(self.host, 'codex_desktop_running', self.desktop_running))
        self.store.worker_failed = case.worker_failed
        self.receiver = self.store.antigravity
        self.receiver._configured_key = self.receiver.key = 'fictional-helper'
        self.receiver.seen = self.mono if case.helper else self.mono - 30
        self.capture = {}
        self.directory = self.directory_api.ChatDirectory(
            str(self.codex_root), str(self.claude_root), policy=self.policy, now=lambda: self.wall,
            codex_sessions=str(self.sessions), antigravity_home=str(self.home), live_snapshot=lambda: self.capture,
            cache_seconds=0)
        self.store.shared.directory = self.directory
        credential = self.peer.initialize_service(self.store.db, self.policy)
        self.credential = self.peer.service_credential(self.store.db, credential['credential_id'])

    @staticmethod
    def stop_pass():
        raise EndOfPass

    def process_result(self, args, **kwargs):
        if args[0] == '/usr/bin/pgrep':
            if self.case.desktop == 'unreadable':
                raise OSError('fixture process table is unreadable')
            return SimpleNamespace(returncode=int(self.case.desktop != 'running'))
        if args == ['fictional-executable', '--version']:
            return SimpleNamespace(returncode=0, stdout='codex 1.2')
        if args == ['fictional-executable', 'queue', '--help']:
            return SimpleNamespace(returncode=0, stdout='--thread --message' if self.case.probe else '')
        raise ForbiddenIO('unexpected process arguments')

    def desktop_running(self):
        with patch.object(sys, 'platform', 'darwin'), patch.object(subprocess, 'run', self.process_result):
            return self.codex.codex_desktop_running()

    def private_write(self, path, data, age):
        path.parent.mkdir(parents=True, exist_ok=True)
        with os.fdopen(self.storage.open_private_rw(str(path), True), 'wb') as stream:
            stream.truncate(0)
            stream.write(data)
        os.utime(path, (self.wall - age,) * 2)

    def rollout(self, ident=NATIVE):
        case = self.case
        path = self.sessions / '2027' / '01' / '15' / ('rollout-' + ident + '.jsonl')
        head = dict(id=ident, cwd=str(self.project), source='vscode')
        if case.native_mark == 'sub':
            head.update(is_subagent=True, parent_thread_id=OTHER)
        self.private_write(path, lines(dict(type='session_meta', payload=head),
            dict(timestamp=stamp(self.wall - case.record_age), type='event_msg', payload={'type': 'task_complete'})), case.file_age)
        title = self.codex_root / 'session_index.jsonl'
        prior = title.read_bytes() if title.exists() else b''
        self.private_write(title, prior + lines(dict(id=ident, thread_name=TITLE)), 0)
        with closing(sqlite3.connect(self.codex_root / 'state_5.sqlite')) as db, db:
            db.execute('CREATE TABLE IF NOT EXISTS threads (id TEXT, rollout_path TEXT, cwd TEXT, archived INTEGER, source TEXT)')
            db.execute('INSERT INTO threads VALUES (?, ?, ?, ?, ?)',
                       (ident, str(path), str(self.project), int(case.native_mark == 'archived'), 'vscode'))
        return path

    def follow(self):
        """One or two real watcher passes, with only a fictional tail and bookkeeping boundaries."""
        case = self.case
        path, item, aid = str(self.path), self.item, self.aid
        if self.host.WIN:
            path = path.replace('\\', '/')
        stage = self.stage

        class Tail:
            caught_up, replaced = True, False

            def __init__(self, unused):
                self.aid = aid
                stage[aid] = dict(item)

            def poll(self):
                pass

        with ExitStack() as scopes:
            host = self.host
            def advance():
                self.wall += 6
                self.private_write(self.path, original, case.file_age)
                if case.pin_age is not None:
                    host.KEEP[aid] = {'fixture-window': self.wall - case.pin_age}
            scopes.enter_context(patch.multiple(
                host, native_sources=lambda: [(path, Tail)] if case.scan else [],
                managed_source_allowed=lambda *args: True, refresh_fix_labels=lambda: None,
                officer_erasure_notice=lambda: None, load_titles=lambda: None, desktop_scan=lambda: None,
                continuation_snapshot=lambda: {}, apply_continuations=lambda _: None, NEW_CHAT=None,
                drop_agent=lambda key, _: stage.pop(key, None), prune_links=lambda _: None,
                LAST_PRUNE=[self.wall], IDLE_FENCE={}, FIRST_PROMPT={}, EXEC_KIDS={}, HUNTED=set(), HUNT_FAIL={}))
            if case.followed:
                original = self.path.read_bytes()
                boot = lines(dict(timestamp=stamp(self.wall - 1), type='event_msg'))
                self.private_write(self.path, boot, 1)
                self.scan['ready'] = False
                passes = iter((advance, self.stop_pass))
                scopes.enter_context(patch.object(host.time, 'sleep', lambda _: next(passes)()))
            elif case.pin_age is not None:
                host.KEEP[aid] = {'fixture-window': self.wall - case.pin_age}
            try:
                host.watch()
            except EndOfPass:
                pass
        self.scan['ready'] = case.scan
        if self.aid in self.stage:
            self.stage[self.aid].update(case.stage_flags)
        if self.scan.get('failing') or self.scan.get('err'):
            raise AssertionError(self.scan)

    def claude_record(self):
        self.stage[self.aid] = dict(self.item)
        mods = self.store.mods
        setup = mods.setup_code(PORT, peer_receive=True)
        grant = mods.call('setup', {'code': setup['pair_code']}, port=PORT)
        self.client = OTHER
        data = dict(native_id=NATIVE, client_id=self.client, project=str(self.project), connection_seq=0, peer_protocol=1)
        self.connection = mods.call('register', data, token=grant['grant'], agents=lambda: self.stage)
        base = self.claude_root / 'fictional'
        if self.case.native_mark == 'sub':
            base = base / OTHER / 'subagents'
        self.path = base / (NATIVE + '.jsonl')
        self.private_write(self.path, lines(dict(type='custom-title', customTitle=TITLE, sessionId=NATIVE,
                                                cwd=str(self.project), timestamp=stamp(self.wall))), 0)
        folder = {'inside': self.inside, 'outside': self.outside}.get(self.case.stage)
        if folder is not None:                  # the native file holds the folder the stage reports
            self.claude_folder(folder)

    def claude_folder(self, folder):
        """The chat's latest native cwd record: where it is working now."""
        with self.path.open('ab') as target:
            target.write(lines(dict(type='user', sessionId=NATIVE, cwd=str(folder), timestamp=stamp(self.wall))))
        os.utime(self.path, (self.wall,) * 2)

    def antigravity_record(self):
        base = Path(self.ag.roots(str(self.home))[0])
        self.path = base / 'brain' / NATIVE / Path(*self.ag.TRANSCRIPT)
        self.private_write(self.path, lines(dict(step_index=0, created_at=stamp(self.wall - 60))), 60)
        running = self.case.activity == 'running'
        with closing(sqlite3.connect(base / 'conversation_summaries.db')) as db, db:
            db.execute('''CREATE TABLE conversation_summaries (
                conversation_id TEXT PRIMARY KEY, title TEXT, workspace_uris TEXT, status TEXT,
                agent_name TEXT, parent_conversation_id TEXT, not_fully_idle INTEGER,
                project_id TEXT, nesting_depth INTEGER, last_modified_time TEXT)''')
            db.execute('INSERT INTO conversation_summaries VALUES (?,?,?,?,?,?,?,?,?,?)',
                       (NATIVE, TITLE, json.dumps([self.project.as_uri()]),
                        'CASCADE_RUN_STATUS_RUNNING' if running else 'CASCADE_RUN_STATUS_IDLE',
                        '', OTHER if self.case.native_mark == 'sub' else '', int(running), 'fictional', 0, stamp(self.wall - 60)))

    def capture_now(self):
        self.capture = self.host.shared_directory_snapshot(self.store)

    def refresh(self):
        for _ in range(32):
            result = self.directory.refresh(force=True)
            if result['complete']:
                return
        raise AssertionError(result)

    def poll(self, cwd=None):
        payload = dict(native_id=NATIVE, project=str(self.project), client_id=self.client,
                       generation=self.connection['generation'], accept=True)
        if cwd is not None:
            payload['cwd'] = str(cwd)
        return self.store.mods.call('poll', payload, token=self.connection['token'], agents=lambda: self.stage)

    def append(self, kind, age=0):
        with self.path.open('ab') as target:
            target.write(lines(dict(timestamp=stamp(self.wall - age), type='event_msg', payload={'type': kind})))
        os.utime(self.path, (self.wall - age,) * 2)
