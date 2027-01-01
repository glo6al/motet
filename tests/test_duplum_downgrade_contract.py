"""Qualify the way back to the released version, per ID, against its exact code.

Fixtures are written by today's code. The released code (0.6.8) runs only in a
child process with only the released tree on its import path, only against
those fixture folders. The contract itself is docs/DUPLUM_DOWNGRADE_CONTRACT.md
and tests/fixtures/duplum_downgrade_contract.json; each of its rules names one
direct test below.
"""
from contextlib import closing, nullcontext
import ast
import copy
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import runpy
import sqlite3
import subprocess
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
import uuid
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'tests'), str(ROOT / 'src')]
import downgrade_fixtures as fixtures
import export_released_tree
import ledger_write_trace as trace
from duplum import owner_protocol, row_import

RELEASE = '86e51dd266cd477db656cff76f1ff9d74f27d730'
EXPIRED = 'This control request has expired and cannot be replayed. Issue a new explicit request; nothing was sent.'
PROTECTED = 'That identifier is protected by owner attachment storage.'
UNCERTAIN = 'The stored owner request could not be safely classified. Owner messaging recovery is required.'
ROUTES = ('page', 'retry', 'direct', 'control')
CONTRACT = json.loads((ROOT / 'tests' / 'fixtures' / 'duplum_downgrade_contract.json').read_text(encoding='utf-8'))
# A removal proof points this at a copy of the helper with one rule taken out.
HELPER = Path(os.environ.get('DUPLUM_DOWNGRADE_ARCHIVE_HELPER') or ROOT / 'tests' / 'downgrade_archive.py').resolve()
archive = SimpleNamespace(**{name: value for name, value in runpy.run_path(str(HELPER)).items()
                             if not name.startswith('__')})
_RELEASE = None


def released_tree():
    """No network fallback: use an externally supplied or local-Git exact export."""
    global _RELEASE
    if _RELEASE is not None:
        return _RELEASE
    supplied = os.environ.get('DUPLUM_RELEASED_TREE')
    cleanup = None
    if supplied:
        tree = Path(supplied).resolve(strict=True)
    else:
        cleanup = tempfile.TemporaryDirectory(prefix='duplum-released-')
        # Resolved: a temporary folder may sit behind a symbolic link (macOS).
        tree = Path(cleanup.name).resolve() / 'released'
        try:
            export_released_tree.export(tree)
        except BaseException:
            cleanup.cleanup()
            raise RuntimeError('Exact released code is unavailable; set DUPLUM_RELEASED_TREE or retain its local Git object.') from None
    try:
        manifest = json.loads(Path(str(tree) + '.manifest.json').read_text(encoding='utf-8'))
        if manifest.get('commit') != RELEASE or not manifest.get('files'):
            raise AssertionError('The supplied release manifest is not the exact released commit.')
        for name, expected in manifest['files'].items():
            relative = PurePosixPath(name)
            if relative.is_absolute() or '..' in relative.parts or '\\' in name:
                raise AssertionError('The released manifest contains an invalid file name.')
            path = tree.joinpath(*relative.parts)
            path.resolve(strict=True).relative_to(tree)
            if path.is_symlink() or hashlib.sha256(path.read_bytes()).hexdigest() != expected:
                raise AssertionError('The released export differs from its pinned manifest.')
    except BaseException:
        if cleanup is not None:
            cleanup.cleanup()
        raise
    _RELEASE = tree, manifest, cleanup
    return _RELEASE


def rows(database, sql, parameters=()):
    with closing(sqlite3.connect(database)) as db:
        return db.execute(sql, parameters).fetchall()


def every_row(database):
    """Every row of every table: the archive, the bindings, the expired entries and the rest."""
    with closing(sqlite3.connect(database)) as db:
        names = [row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
        return {name: sorted(map(repr, db.execute('SELECT * FROM "' + name + '"'))) for name in names}


class ContractHarness(unittest.TestCase):
    guarded = False

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix='duplum-return-')
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        self.release, self.release_manifest, _ = released_tree()

    def child(self, command, config, *, failure=False, raw=False, timeout=300):
        value = copy.deepcopy(config)
        value['archive_helper'] = str(HELPER)
        env = os.environ.copy()
        env['DUPLUM_RELEASED_TREE'] = str(self.release)
        home = self.root / 'child-home'
        home.mkdir(exist_ok=True)
        env.update(HOME=str(home), USERPROFILE=str(home), PYTHONDONTWRITEBYTECODE='1')
        # The child ends before run() returns: no process outlives its test.
        before = every_row(config['database']) if failure else None
        completed = subprocess.run([sys.executable, '-I', '-S', '-B',
            str(ROOT / 'tests' / 'released_downgrade_child.py'), command],
            input=json.dumps(value), text=True, capture_output=True, env=env, timeout=timeout)
        if raw:
            return completed
        if failure:
            self.assertNotEqual(completed.returncode, 0, completed.stdout)
            self.assertIn('ArchiveError', completed.stderr)
            # A refusal moves nothing: archive, bindings, expired entries and every other row as they were.
            self.assertEqual(every_row(config['database']), before)
            return completed
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        result = json.loads(completed.stdout)
        self.assertEqual(result['released_commit'], RELEASE)
        self.assertIn('officer_messaging', result['module_origins'])
        self.assertTrue(all(path.startswith(('src/', 'duplum/src/'))
                            for path in result['module_origins'].values()))
        return result

    def fixture(self, case, *, guarded=None):
        guarded = self.guarded if guarded is None else guarded
        if (guarded or case in fixtures.NATIVE_CASES) and not fixtures.supported_native():
            self.skipTest('The exact SQLite native guard capability is unavailable.')
        if fixtures.PLATFORM_CASES.get(case, sys.platform) != sys.platform:
            self.skipTest('This store can only be written on ' + fixtures.PLATFORM_CASES[case] + '.')
        self.builds = getattr(self, 'builds', 0) + 1  # each build in a folder of its own
        return fixtures.build(self.root / ('%s-%d' % (case, self.builds)), case, guarded=guarded)

    def prepared(self, case='mixed', **kwargs):
        data = self.fixture(case, **kwargs)
        manifest = self.child('prepare', data)['manifest']
        data['expected_anchor'] = manifest['anchor']
        return data, manifest

    def assert_coverage(self, data, manifest):
        """Per ID: exactly one route, and that route really protects the ID."""
        self.assertEqual(manifest['data'], data['expected_data'])
        self.assertEqual(manifest['ids'], data['ids'])
        routes = {}
        for field in archive.ROUTES:
            for ident in manifest[field]:
                self.assertNotIn(ident, routes)
                routes[ident] = field
        self.assertEqual(sorted(routes), data['ids'])
        expiry = {row[0] for row in rows(data['database'], 'SELECT id FROM expired_controls')}
        for ident, field in routes.items():
            self.assertEqual(ident in expiry, field != 'native_exempt_ids', ident)
        return routes

    def assert_repeats(self, data, manifest, exercise):
        """Every bound ID, through every route: the release's refusal, and no change at all."""
        native = set(manifest['native_exempt_ids'])
        repeats = exercise['repeats']
        self.assertEqual(exercise['launches'], 0)
        self.assertEqual([(row['request_id'], row['route']) for row in repeats],
                         [(ident, route) for ident in data['ids'] for route in ROUTES])
        for repeated in repeats:
            ident, route = repeated['request_id'], repeated['route']
            with self.subTest(bound_id=ident, route=route):
                held = repeated['reservation_state'] not in (0, None) and ident not in native
                message, status = ((PROTECTED, 409) if ident in native else
                                   (UNCERTAIN, 503) if held else (EXPIRED, 409))
                self.assertEqual(repeated['result']['body'].get('error'), message)
                self.assertEqual(repeated['result']['status'], None if route == 'retry' else status)
                self.assertEqual(repeated['changed'], [])
                self.assertEqual(repeated['launches'], 0)
                if ident in native:
                    self.assertIs(repeated['native_guard_predicate'], True)
                    self.assertFalse(repeated['expired_entry'])
                else:
                    self.assertTrue(repeated['expired_entry'])
                if route == 'retry':
                    # A genuinely eligible message was waiting, and is still waiting.
                    self.assertTrue(repeated['retry_source'])
                    self.assertEqual(repeated['retry_offered_after'], repeated['retry_source'])
        self.assert_retry(data, exercise)

    def assert_retry(self, data, exercise):
        """The seeded source was live; a bound ID's own message is never offered for resending."""
        control = exercise['retry_control']
        self.assertEqual(control['source_state'], 'retried')
        self.assertEqual(control['retried_by'], control['request_id'])
        self.assertEqual(control['delivered']['request_id'], control['request_id'])
        self.assertEqual(control['changed'], ['asks', 'requests'])
        refused = {row[0] for row in data['expected_data']['admissions'] if row[2] == 'refused'}
        sources = exercise['retry_sources']
        self.assertEqual(sorted(sources), data['ids'])
        for ident, answer in sources.items():
            with self.subTest(retry_source=ident):
                if answer['ask']:
                    self.assertTrue(answer['fenced'])
                    self.assertIsNone(answer['offered'])
                    # Even with its boot fence forced to match, only a message that was never sent.
                    self.assertIn(answer['offered_if_same_boot'], (None, ident))
                    if answer['offered_if_same_boot']:
                        self.assertIn(ident, refused)

    def assert_not_promoted(self, data):
        """Historical bindings come back as the same past-only text, never as admissions."""
        historical = data['expected_data']['historical']
        self.assertEqual([list(row) for row in rows(data['database'],
                         'SELECT id,record FROM owner_historical_bindings ORDER BY id')] if historical else [],
                         historical)
        admitted = {row[0]: row for row in data['expected_data']['admissions']}
        with closing(sqlite3.connect(data['database'])) as db:
            current = {row[0]: list(row) for row in db.execute('SELECT * FROM owner_admissions')}
            bridge = owner_protocol.BridgeAdmissions(db, threading.RLock())
            for ident, record in historical:
                self.assertEqual(current.get(ident), admitted.get(ident))
                self.assertIsNone(bridge.lookup(ident, json.loads(record)['record_hash']))

    def qualify(self, case):
        data = self.fixture(case)
        result = self.child('qualify', data)
        manifest = result['prepare']['manifest']
        self.assertEqual(manifest['data'], data['expected_data'])
        self.assertEqual(manifest['ids'], data['ids'])
        self.assertTrue(data['ids'])
        coverage = [ident for field in archive.ROUTES for ident in manifest[field]]
        self.assertEqual(sorted(coverage), data['ids'])
        self.assertEqual(len(coverage), len(set(coverage)))
        self.assert_repeats(data, manifest, result['exercise'])
        # Retained history is still shown by the release.
        shown = {row['request_id'] for row in result['inspect']['snapshot']['requests']}
        protected = {row['request_id'] for row in result['exercise']['repeats']
                     if row['result']['body'].get('error') in (PROTECTED, UNCERTAIN)}
        for ident in data['payload_ids']:
            if ident not in protected:
                self.assertIn(ident, shown)
        self.assertEqual(result['inspect']['manifest']['anchor'], manifest['anchor'])
        self.assertEqual(result['after_smoke']['manifest']['anchor'], manifest['anchor'])
        # Its own retention runs, removes the old rows, and leaves the archive and coverage whole.
        pruned = {row['request_id'] for row in result['prune']['snapshot']['requests']}
        self.assertTrue(pruned.isdisjoint(set(data['payload_ids']) - protected))
        self.assertEqual(result['prune']['manifest']['data'], data['expected_data'])
        self.assertTrue({ident for field in archive.ROUTES[:3] for ident in manifest[field]}
                        <= set(result['prune']['expiry_ids']))
        # Forward again: every binding back, only the fold-back's own entries gone.
        self.assertEqual(result['forward']['data'], data['expected_data'])
        expiry = {row[0] for row in rows(data['database'], 'SELECT id FROM expired_controls')}
        self.assertTrue(set(manifest['inserted_expiry_ids']).isdisjoint(expiry))
        self.assertTrue(set(manifest['preexisting_expiry_ids'] + manifest['release_held_expiry_ids']) <= expiry)
        self.assert_not_promoted(data)
        # New sends with new IDs work normally on the release.
        smoke = result['smoke']
        self.assertEqual(smoke['owner']['state'], 'sending')
        self.assertNotIn(smoke['owner']['request_id'], data['ids'])
        self.assertTrue(smoke['attachment']['new_admission'])
        self.assertEqual(smoke['attachment']['state'], 'owner_recorded')
        self.assertEqual(smoke['peer']['status'], 'ran')
        self.assertEqual(smoke['peer']['state'], 'answered')
        self.assertEqual(smoke['peer']['reply'], 'Fictional answer.')
        if smoke['peer']['route'] == 'claude_plugin':
            self.assertEqual(smoke['peer']['launches'], 0)
            self.assertFalse(fixtures.intents.messaging.codex_records_checkable())
        else:
            self.assertIn(smoke['peer']['route'], ('shared', 'legacy'))
            self.assertEqual(smoke['peer']['launches'], 1)
        return data, result


_RELEASED_WRITE = __import__('re').compile(
    r'\b(insert|replace|update|delete)\b(?:\s+or\s+\w+)?(?:\s+into|\s+from)?\s+(?:main\.)?(expired_controls|controls)\b',
    __import__('re').I)


def released_writers_in_source(name, text):
    """(file, function, verb, table) for each string that writes expired_controls or deletes controls."""
    import ast
    sites = set()

    class Sites(ast.NodeVisitor):
        stack = ['<module>']

        def visit_FunctionDef(self, node):
            self.stack.append(node.name)
            self.generic_visit(node)
            self.stack.pop()

        visit_AsyncFunctionDef = visit_FunctionDef

        def visit_Constant(self, node):
            if isinstance(node.value, str):
                for verb, table in _RELEASED_WRITE.findall(node.value):
                    verb, table = verb.lower(), table.lower()
                    verb = 'insert' if verb == 'replace' else verb
                    # Writes to the expired list; rows leaving controls. New controls are records the rule already holds.
                    if table == 'expired_controls' or verb == 'delete':
                        sites.add((name, self.stack[-1], verb, table))
    Sites().visit(ast.parse(text))
    return sites


def released_writers(tree):
    sites = set()
    for folder in ('src', 'duplum/src'):
        for path in sorted((tree / folder).rglob('*.py')):
            text = path.read_text(encoding='utf-8')
            if 'controls' in text.lower():
                sites |= released_writers_in_source(path.relative_to(tree).as_posix(), text)
    return sites


def bridge_records(data):
    """Today's bridge reading every accepted admission's record."""
    with closing(sqlite3.connect(data['database'])) as db:
        bridge = owner_protocol.BridgeAdmissions(db, threading.RLock())
        return {ident: bridge.record(ident, digest) for ident, digest, outcome, _, _ in
                db.execute('SELECT * FROM owner_admissions').fetchall() if outcome == 'accepted'}


def current_repeats(data, ident, agent, question):
    """Repeat an ID through today's code after going forward: page, retry, direct and control."""
    import officer_actions
    import officer_conversation
    import server
    from unittest.mock import patch
    import released_downgrade_child as routes
    messaging = fixtures.intents.messaging
    executed = []
    def execute(*args, **kwargs):
        executed.append(args)
        return {'state': 'acknowledged'}
    agents = {agent: dict(runtime='Codex', name='Fictional control target')}
    env = SimpleNamespace(server=server, actions=officer_actions, conversation=officer_conversation)
    store = messaging.MessagingStore(data['state_dir'], data['sessions_dir'])
    results = []
    try:
        store.available, store.codex_available, store.reason = True, True, ''
        with patch.multiple(server, MESSAGING=store, HISTORY=None, AGENTS=dict(agents)), \
                patch('time.time', return_value=data['now'] + 10):
            calls = (('page', lambda: routes.page_call(env, store, agent, question, ident)),
                     ('retry', lambda: routes.session_call(env, ident, 'retry_unsent', {}, text='try again')),
                     ('direct', lambda: routes.outcome(lambda: store.submit(agent, question, ident, dict(agents), author='owner'))),
                     ('control', lambda: routes.outcome(lambda: store.submit_control(
                         'steer', agent, question, ident, dict(agents), execute=execute))))
            for route, call in calls:
                before = every_row(data['database'])
                result = call()
                after = every_row(data['database'])
                results.append((route, result, sorted(name for name in after if after[name] != before.get(name)),
                                len(executed)))
    finally:
        store.close()
    return results


class PutBackParityTests(ContractHarness):
    def test_carried_rows_match_never_moved_control_in_both_one_file_readers(self):
        self._carried_parity(linked_unfinished=False)

    def test_unfinished_linked_row_matches_never_moved_control_in_both_one_file_readers(self):
        self._carried_parity(linked_unfinished=True)

    def _carried_parity(self, *, linked_unfinished):
        import officer_actions
        import officer_conversation
        import officer_move_preflight
        import released_downgrade_child as probe
        import server
        from duplum import move_preflight, namespace, storage
        from duplum.downgrade_archive import ARCHIVE_SQL, seal_archive
        from duplum.fold_back import RequestRow, request_order
        from duplum.fold_back_tables import RETURNED_ROW_TABLES, table_back_plan

        config = self.fixture('accepted_retained', guarded=True)
        database = Path(config['database'])
        cross = str(uuid.UUID(int=909))
        refused = str(uuid.UUID(int=910))
        ordinary = str(uuid.UUID(int=911))
        target = fixtures.intents.AGENT
        body = dict(request_id=refused, agent=target, author='owner', name='Fictional chat',
                    question='Fictional retained question.', state='answered', launched=True,
                    reply='Fictional retained answer.', error='', created=True)
        retained = dict(body, request_id=ordinary, question='A distinct fictional request.', created=100.0)
        host_kept, control_id, managed = (str(uuid.UUID(int=number)) for number in (912, 913, 914))
        split_only = ((host_kept, 'host_kept'), (control_id, 'control'), (managed, 'managed'))
        host_row = dict(body, request_id=host_kept,
                        question='A fictional host request.', created=config['now'] + 2)
        original_text = json.dumps(body, ensure_ascii=False, indent=1)
        unfinished_id = str(uuid.UUID(int=915))
        unfinished = dict(body, request_id=unfinished_id, question='Was the fictional request delivered?',
            state='unknown', launched=True, reply='', created=25.0, runtime='codex',
            path=str(Path(config['sessions_dir']) / 'fictional.jsonl'), device=1, inode=2,
            cursor=0, envelope='A fictional ordinary request.')
        unfinished_text = json.dumps(unfinished, ensure_ascii=False, indent=1) if linked_unfinished else None
        guard_store = fixtures.intents.messaging.MessagingStore(config['state_dir'], config['sessions_dir'])
        try:
            ledger = fixtures.native.OwnerAttachmentLedger(guard_store.db, guard_store.lock,
                                                           guard=guard_store._attachment_guard)
            envelope = 'Fictional attachment envelope.'
            attachment = fixtures.native.Admission(cross, 'fictional-attachment', 'fictional-claim', 'e' * 64,
                'f' * 64, hashlib.sha256(envelope.encode()).hexdigest(), 'codex', 'fictional-profile',
                'v1', 'd' * 64, target, 'Read the fictional attachment.', envelope, 'Fictional chat')
            ledger.admit(attachment, now_ms=int(config['now'] * 1000))
            if linked_unfinished:
                linked = fixtures.native.Admission(unfinished_id, 'fictional-linked-attachment',
                    'fictional-linked-claim', '1' * 64, '2' * 64, hashlib.sha256(envelope.encode()).hexdigest(),
                    'codex', 'fictional-profile', 'v1', 'd' * 64, target, 'Read the other fictional attachment.',
                    envelope, 'Fictional chat')
                self.assertTrue(ledger.admit(linked, now_ms=int(config['now'] * 1000))['new_admission'])
            with guard_store.lock, guard_store.db as db:
                db.execute('BEGIN IMMEDIATE')
                if db.execute('SELECT 1 FROM requests WHERE id=?', (cross,)).fetchone():
                    # This conflict survives without an attachment payload marker.
                    guard_store._attachment_guard.write_payload('D', cross)
                peer_inserts = self._take_triggers(db, 'peer_reply_admissions', insert_only=True)
                db.execute('INSERT INTO peer_reply_admissions VALUES (?,?)', (cross, 'a' * 64))
                for sql in peer_inserts:
                    db.execute(sql)
                db.executemany('INSERT INTO requests VALUES (?,?)',
                               ((host_row['request_id'], json.dumps(host_row)), (refused, original_text),
                                (ordinary, json.dumps(retained))))
                if linked_unfinished:
                    # Preserve the real attachment link but replace its marker with
                    # the contradictory ordinary row from the review's scenario.
                    guard_store._attachment_guard.write_payload('U', unfinished_id, unfinished_text)
                # A retired control retains its own protection in the shared file.
                db.execute('INSERT INTO expired_controls VALUES (?)', (control_id,))
                if not db.execute("SELECT 1 FROM sqlite_master WHERE name='owner_historical_bindings'").fetchone():
                    db.execute(namespace.HISTORICAL_SQL)
            with officer_move_preflight.inspection_window(guard_store, nullcontext()) as evidence:
                options = dict(payload_sql=guard_store.host_protection,
                               host_reader=lambda kinds: officer_move_preflight.read_host_facts(db, kinds))
                forward = move_preflight.quiet_check(db, evidence, **options)
                self.assertEqual(forward.reasons, (('cross_column_quarantine', 2 if linked_unfinished else 1),))
                self.assertEqual(move_preflight.put_back_quiet_check(db, evidence, **options),
                                 move_preflight.QuietResult(True, ()))
            self.assertTrue(guard_store._attachment_reserved(cross))
        finally:
            guard_store.close()

        never_moved = database.read_bytes()
        manifest = self.child('prepare', config, timeout=30)['manifest']
        config['expected_anchor'] = manifest['anchor']
        approved_archive = database.read_bytes()
        config.update(ids=[refused, cross, host_kept, control_id], compare_put_back=True, fresh_id=managed,
                      now=config['now'] + 10, retention_times=[1 + 86400, 2 + 86400, 100 + 86400, 101 + 86400])
        config['repeat_rows'][refused] = {'agent': target, 'question': body['question']}
        config['repeat_rows'][cross] = {'agent': target, 'question': 'Fictional protected request.'}
        config['repeat_rows'][host_kept] = {'agent': target, 'question': host_row['question']}
        config['repeat_rows'][control_id] = {'agent': target, 'question': 'Fictional retired control.'}
        if linked_unfinished:
            config['ids'].append(unfinished_id)
            config['repeat_rows'][unfinished_id] = {'agent': target, 'question': unfinished['question']}

        # Build the candidate archive using the pure implementation. The release
        # oracle owns the probe on the untouched control and verifies the result.
        routes = {ident: route for field, route in zip(archive.ROUTES, ('insert', 'preexisting', 'insert', 'native'))
                  for ident in manifest[field]}
        planned = seal_archive(manifest['data'], config['cohort'], routes,
            expiry_ids=set(manifest['preexisting_expiry_ids']), native_ids=set(manifest['native_exempt_ids']),
            live_control_ids=set(manifest['release_held_expiry_ids']))
        self.assertEqual(planned.seal, manifest['anchor'])
        with closing(sqlite3.connect(database)) as db, db:
            db.execute('DROP TABLE duplum_downgrade_archive')
            db.execute(ARCHIVE_SQL)
            db.execute('INSERT INTO duplum_downgrade_archive VALUES (1,?,?)', (planned.body, planned.seal))
            db.executemany('INSERT INTO foreign_ids(id,class) VALUES (?,?)', split_only)
            schema = storage.StorageOperations(db).schema_rows()
            contents = {table: tuple(db.execute('SELECT rowid,* FROM ' + table + ' ORDER BY rowid'))
                        for table in RETURNED_ROW_TABLES}
            plan = table_back_plan(schema, contents,
                                   db.execute("SELECT seq FROM sqlite_sequence WHERE name='owner_changes'"))
            self.assertEqual({kind: count for kind, count, _ in plan.omitted_reservations},
                             {kind: 1 for _, kind in split_only})
            reservations = next(table for table in plan.tables if table.name == 'foreign_ids')
            self.assertEqual(reservations.rows, tuple(row for row in contents['foreign_ids'] if row[2] == 'attachment'))
            db.execute('DELETE FROM foreign_ids')
            db.executemany('INSERT INTO foreign_ids(rowid,id,class) VALUES (?,?,?)', reservations.rows)
            peer_rows = next(table for table in plan.tables if table.name == 'peer_reply_admissions')
            triggers = self._take_triggers(db, 'peer_reply_admissions')
            db.execute('DROP TABLE peer_reply_admissions')
            db.execute(peer_rows.declaration)
            db.executemany('INSERT INTO peer_reply_admissions (rowid,request_id,args_sha256) VALUES (?,?,?)',
                           peer_rows.rows)
            for _, statement in peer_rows.indexes:
                db.execute(statement)
            for statement in triggers:
                db.execute(statement)

            original = tuple(RequestRow(*row) for row in db.execute(
                'SELECT rowid,id,data FROM requests ORDER BY rowid'))
            moved = {refused, ordinary, unfinished_id}
            host = tuple(row for row in original if row.request_id not in moved)
            bridge = tuple(row for row in original if row.request_id in moved)
            rebuilt = request_order(host, bridge, owner_changes_frontier=0, frontier_verified=True,
                                    latest_owner_writes={})
            self.assertNotEqual([row.original.request_id for row in rebuilt.rows],
                                [row.request_id for row in original])
            self.assertEqual(rebuilt.tied_groups, 0)
            triggers = self._take_triggers(db, 'requests')
            db.execute('DELETE FROM requests')
            db.executemany('INSERT INTO requests (rowid,id,data) VALUES (?,?,?)',
                           ((row.rowid, row.original.request_id, row.original.data) for row in rebuilt.rows))
            for statement in triggers:
                db.execute(statement)
            self.assertEqual(dict(db.execute('SELECT id,data FROM requests')),
                             {row.request_id: row.data for row in original})
            self.assertEqual(db.execute('SELECT * FROM peer_reply_admissions WHERE request_id=?', (cross,)).fetchall(),
                             [(cross, 'a' * 64)])

        returned = database.read_bytes()
        env = SimpleNamespace(m=fixtures.intents.messaging, server=server, actions=officer_actions,
            conversation=officer_conversation, owner=fixtures.native, guards=fixtures.guards)

        verified = self.child('inspect', config, timeout=30)['manifest']
        self.assertEqual(verified, manifest)
        for observation in ('retention', 'routes'):
            config['observation'] = observation
            with self.subTest(reader='current', observation=observation):
                def current(image):
                    database.write_bytes(image)
                    with patch('time.time', return_value=config['now']), patch.multiple(
                            server, MESSAGING=None, HISTORY=None, AGENTS={}):
                        return probe.put_back_parity(env, config)
                expected = current(never_moved)
                actual = current(returned)
                self.assertEqual(actual, expected)
                self._assert_carried_outcomes(expected, refused, cross, ordinary, original_text, split_only)
                if linked_unfinished:
                    for observed in (expected, actual):
                        self._assert_unfinished_linked_outcomes(observed, unfinished_id, unfinished_text)
            with self.subTest(reader='0.6.8', observation=observation):
                database.write_bytes(approved_archive)
                expected = self.child('put_back_parity', config, timeout=30)
                database.write_bytes(returned)
                actual = self.child('put_back_parity', config, timeout=30)
                self.assertEqual(actual, expected)
                self._assert_carried_outcomes(expected, refused, cross, ordinary, original_text, split_only)
                if linked_unfinished:
                    for observed in (expected, actual):
                        self._assert_unfinished_linked_outcomes(observed, unfinished_id, unfinished_text)

    def _assert_unfinished_linked_outcomes(self, observed, ident, original_text):
        if 'retention' in observed:
            for snapshot in observed['retention']:
                retained = snapshot['requests'][ident]
                self.assertEqual(retained.encode('utf-8'), original_text.encode('utf-8'))
                row = json.loads(retained)
                self.assertEqual((row['state'], row['launched']), ('unknown', True))
                self.assertNotIn(ident, {row['request_id'] for row in snapshot['snapshot']['requests']})
                self.assertEqual(sum(row[0] == ident for row in snapshot['protection']), 1)
            return
        repeats = {row['route']: row for row in observed['repeats'] if row['request_id'] == ident}
        self.assertEqual(set(repeats), {*ROUTES, 'changed_words'})
        for row in repeats.values():
            self.assertEqual(row['result']['body']['error'], PROTECTED)
            self.assertEqual(row['rows_with_id']['requests'], 1)
            self.assertEqual(row['rows_with_id']['owner_attachment_links'], 1)
            self.assertTrue({'requests', 'owner_attachment_links', 'owner_attachment_outcomes'}.isdisjoint(row['changed']))
        self.assertTrue(repeats['retry']['retry_source'])
        self.assertEqual(repeats['retry']['retry_offered_after'], repeats['retry']['retry_source'])

    def test_tied_owner_writes_list_in_the_same_order_in_both_readers(self):
        from duplum.fold_back import RequestRow, request_order

        config = self.fixture('accepted_retained')
        manifest = self.child('prepare', config, timeout=30)['manifest']
        config['expected_anchor'] = manifest['anchor']
        database = Path(config['database'])
        archived = database.read_bytes()
        first, second = (str(uuid.UUID(int=number)) for number in (921, 922))
        tied = {first, second}
        created = config['now'] + 10
        base = dict(name='Fictional chat', created=created, author='owner', runtime='codex',
                    path=str(Path(config['sessions_dir']) / 'fictional.jsonl'), device=1, inode=2,
                    cursor=0, envelope='Fictional envelope', state='sending', launched=False,
                    reply='', error='')
        pending = (dict(base, request_id=first, question='First fictional request.',
                        agent='x:' + str(uuid.UUID(int=923))),
                   dict(base, request_id=second, question='Second fictional request.',
                        agent='x:' + str(uuid.UUID(int=924))))
        completed = tuple(dict(row, state='answered', launched=True, reply='Fictional reply.') for row in pending)

        def listing(snapshot):
            return [row for row in snapshot['requests'] if row['request_id'] in tied]

        def current_listing():
            with closing(fixtures.intents.messaging.MessagingStore(config['state_dir'], config['sessions_dir'])) as store:
                return listing(store.snapshot())

        # The shared writer really moves the updated row past its same-time neighbour.
        with closing(fixtures.intents.messaging.MessagingStore(config['state_dir'], config['sessions_dir'])) as store:
            for row in (pending[0], completed[1], completed[0]):
                store._save(dict(row))
        current_control = current_listing()
        released_control = listing(self.child('inspect', config, timeout=30)['snapshot'])
        for observed in (current_control, released_control):
            self.assertEqual([row['request_id'] for row in observed], [second, first])
            self.assertEqual([row['created'] for row in observed], [created, created])

        with closing(sqlite3.connect(':memory:')) as db:
            db.execute('CREATE TABLE requests (id TEXT PRIMARY KEY, data TEXT NOT NULL)')
            owner_protocol.initialize(db)
            bridge = owner_protocol.BridgeAdmissions(db, threading.RLock())
            admitted = [bridge.admit(owner_protocol.Identity(row), now=created + 1) for row in pending]
            self.assertTrue(all(receipt['outcome'] == 'accepted' for receipt in admitted))
            bridge.save(second, admitted[1]['hash'], completed[1])
            frontier = db.execute("SELECT seq FROM sqlite_sequence WHERE name='owner_changes'").fetchone()[0]
            bridge.save(first, admitted[0]['hash'], completed[0])
            rows = tuple(RequestRow(*row) for row in db.execute('SELECT rowid,id,data FROM requests ORDER BY rowid'))
            writes = dict(db.execute('SELECT id,MAX(seq) FROM owner_changes GROUP BY id'))
        self.assertEqual([row.request_id for row in rows], [first, second])

        returned = request_order((), rows, owner_changes_frontier=frontier,
                                 frontier_verified=True, latest_owner_writes=writes)
        self.assertEqual(returned.tied_groups, 1)
        self.assertEqual([row.original.request_id for row in returned.rows], [second, first])
        self.assertEqual({row.original for row in returned.rows}, set(rows))

        database.write_bytes(archived)
        with closing(sqlite3.connect(database)) as db, db:
            offset = db.execute('SELECT COALESCE(MAX(rowid),0) FROM requests').fetchone()[0]
            db.executemany('INSERT INTO requests (rowid,id,data) VALUES (?,?,?)',
                           ((offset + row.rowid, row.original.request_id, row.original.data) for row in returned.rows))
        self.assertEqual(current_listing(), current_control)
        self.assertEqual(listing(self.child('inspect', config, timeout=30)['snapshot']), released_control)

    @staticmethod
    def _take_triggers(db, table, *, insert_only=False):
        selected = []
        for name, sql in db.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger' AND tbl_name=?",
                                    (table,)).fetchall():
            if not insert_only or 'BEFORE INSERT' in sql.upper():
                # Keep the fixture's exact guard declarations for the returned file.
                db.execute('DROP TRIGGER "' + name.replace('"', '""') + '"')
                selected.append(sql)
        return selected

    def _assert_carried_outcomes(self, observed, refused, cross, ordinary, original_text, split_only):
        if 'retention' in observed:
            snapshots = observed['retention']
            self.assertEqual(snapshots[0]['requests'][refused], original_text)
            self.assertIn(refused, {row['request_id'] for row in snapshots[0]['snapshot']['requests']})
            self.assertNotIn(refused, snapshots[1]['requests'])
            self.assertIn(ordinary, snapshots[2]['requests'])
            self.assertNotIn(ordinary, snapshots[3]['requests'])
            for snapshot in snapshots:
                self.assertNotIn(cross, snapshot['requests'])
                self.assertTrue(any(row[0] == cross for row in snapshot['conflicts']))
                self.assertTrue(any(row[0] == cross for row in snapshot['protection']))
            return
        repeated = observed['repeats']
        self.assertEqual(observed['launches'], 0)
        self.assertTrue(all(row['launches'] == 0 for row in repeated))
        by_case = {(row['request_id'], row['route']): row for row in repeated}
        self.assertEqual(by_case[refused, 'direct']['result']['body']['request_id'], refused)
        self.assertFalse(by_case[refused, 'direct']['changed'])
        self.assertEqual(by_case[refused, 'changed_words']['result']['status'], 409)
        self.assertTrue(all(by_case[cross, route]['result']['body']['error'] == PROTECTED
                            for route in (*ROUTES, 'changed_words')))
        host_kept, control_id, managed = (ident for ident, _ in split_only)
        self.assertEqual(by_case[host_kept, 'direct']['result']['body']['request_id'], host_kept)
        self.assertEqual(by_case[host_kept, 'changed_words']['result']['status'], 409)
        self.assertTrue(all(by_case[control_id, route]['result']['body']['error'] == EXPIRED
                            for route in (*ROUTES, 'changed_words')))
        for ident in (refused, cross, host_kept, control_id):
            for route in (*ROUTES, 'changed_words'):
                self.assertNotIn('requests', by_case[ident, route]['changed'])
        protected_retry = by_case[cross, 'retry']
        self.assertEqual(protected_retry['retry_offered_after'], protected_retry['retry_source'])
        control = observed['retry_control']
        self.assertEqual(control['source_state'], 'retried', control)
        self.assertEqual(control['delivered']['request_id'], control['request_id'])
        self.assertEqual((control['fresh']['status'], control['fresh']['body']['state'],
                          control['fresh']['body']['request_id']), (200, 'sending', managed))


class PlainContractTests(ContractHarness):
    pass


@unittest.skipUnless(fixtures.supported_native(), 'The exact SQLite native guard capability is unavailable.')
class GuardedContractTests(ContractHarness):
    guarded = True


def fixture_test(case):
    def test(self):
        self.qualify(case)
    test.__name__ = 'test_' + case
    test.__doc__ = 'The released version keeps every promise, per ID and route, for ' + case + '.'
    return test


for _case in fixtures.CASES:
    setattr(PlainContractTests, 'test_' + _case, fixture_test(_case))
    if _case not in fixtures.NATIVE_CASES:
        setattr(GuardedContractTests, 'test_' + _case, fixture_test(_case))


class GeneratorTests(unittest.TestCase):
    """The fixture walk reaches every way the product writes a binding.

    Found by running, not by reading SQL text: tests/ledger_write_trace.py
    records every write to the three tables (however written) and every
    refusal profile built by product code, during the walk and during each of
    the product's own test files for these modules.
    """
    # Product functions that name a binding table only to read it or declare it.
    # A writer moved into a named storage operation needs no entry here: the
    # recorder follows it to its new function. A new function that only reads
    # one of these tables (a named read operation, say) must be added.
    READ_SITES = frozenset({
        ('duplum/src/duplum/fold_back_tables.py', '<module>'),   # excludes binding rows from the pure table plan
        ('duplum/src/duplum/owner_protocol.py', '<module>'),      # table declarations
        ('duplum/src/duplum/owner_records.py', '<module>'),       # table declarations and lookup queries
        ('duplum/src/duplum/owner_records.py', 'binding'),        # SELECT from owner_admissions
        ('duplum/src/duplum/owner_records.py', 'refusal'),        # SELECT from owner_refusals
        ('duplum/src/duplum/owner_records.py', 'identity_blob'),  # reads the identity companion
        ('duplum/src/duplum/owner_records.py', 'identity_exists'),
        ('duplum/src/duplum/owner_records.py', 'historical_binding'),  # SELECT historical provenance
        ('duplum/src/duplum/namespace_records.py', '<module>'),   # the ID-space conflict lookups
        ('duplum/src/duplum/move_records.py', 'owner_admission_ids'),  # SELECT id FROM owner_admissions
        ('duplum/src/duplum/move_records.py', 'admission'),     # read original owner admission
        ('duplum/src/duplum/move_records.py', 'identity'),      # read original owner identity
        ('duplum/src/duplum/move_records.py', 'original_admission_row'),  # read H's complete row with rowid
        ('duplum/src/duplum/move_records.py', 'original_identity_row'),   # read H's complete row with rowid
        ('duplum/src/duplum/move_records.py', 'historical'),    # verify the attached historical record
        ('duplum/src/duplum/move_records.py', 'admissions'),    # verify attached admissions
        ('duplum/src/duplum/move_records.py', 'identities'),    # verify attached original identities
        ('duplum/src/duplum/move_import.py', '_plan'),          # inspect presence of optional admission schema
        ('duplum/src/duplum/move_preflight.py', '<module>'),
        ('duplum/src/duplum/move_preflight.py', 'cross_column_ids'),
        ('duplum/src/duplum/namespace.py', '<module>'),           # the ID-space guard on admissions
        ('duplum/src/duplum/namespace.py', 'schema'),
        ('duplum/src/duplum/row_import.py', '<module>'),          # the historical table declaration
        ('duplum/src/duplum/storage.py', '<module>'),             # the layout map
    })

    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory(prefix='duplum-walk-')
        cls.built = {}
        recorder = trace.Recorder().install()
        try:
            for case in fixtures.CASES:
                if case in fixtures.NATIVE_CASES and not fixtures.supported_native():
                    continue
                if fixtures.PLATFORM_CASES.get(case, sys.platform) != sys.platform:
                    continue
                cls.built[case] = fixtures.build(Path(cls.temporary.name) / case, case)
            # Record the offline writer against the same two-file fixture as
            # its tests. Only the fixture seed writes a host owner binding.
            move_cases = runpy.run_path(str(ROOT / 'duplum' / 'tests' / 'test_move_import.py'))
            move = move_cases['MoveFixture']()
            try:
                move.setUp()
                move.seed(move_cases['owner'](1))
                move.seed_admitted(2)
                move.db.commit()
                split_pair = move.cloned_pair()
                split_digest = move.apply_split_bridge(split_pair)
                move.apply_split_host(split_pair, split_digest)
            finally:
                move.doCleanups()
            cls._walk_coordinator()
        finally:
            recorder.remove()
        cls.walk = recorder.dump()

    @staticmethod
    def _walk_coordinator():
        from duplum import move_coordinator, move_storage, storage

        cases = runpy.run_path(str(ROOT / 'duplum' / 'tests' / 'test_move_coordinator.py'))
        fixture = cases['PartnerBuildTests']()
        try:
            fixture.setUp()
            uid = cases['uid']
            request = cases['owner'](1)
            ident = request['request_id']
            identity = owner_protocol.Identity(request)
            agent = request['agent']
            peer, shared, inbox = uid(71), uid(72), uid(73)
            principal, credential = uid(74), uid(75)
            rows = {
                'shared_bridge_service': (1, 'fictional-key', '{}', 1),
                'shared_bridge_credentials': (credential, 'fictional-credential', 0, 1),
                'shared_bridge_requests': (uid(76), agent, '{}', 'fictional-hash', shared, credential, 1, 1, ''),
                'shared_bridge_nonces': (credential, 'fictional-nonce', 1),
                'peer_principals': (principal, 'Fictional endpoint', 'codex', uid(100), 'fictional-project',
                                    '{}', '{}', 'fictional-peer', 0, 0, 1),
                'peer_requests': (principal, uid(77), principal, 'fictional-hash', peer, 1, 1),
                'peer_nonces': (principal, 'fictional-nonce', 1),
                'peer_reply_admissions': (peer, 'fictional-hash'),
                'peer_execution_events': (uid(78), peer, 'capture', 'fictional', 1, 1, '{}', '{}', 'fictional'),
                'peer_inbox_requests': (inbox, 'fictional-inbox', 'fictional-revision', 'fictional-hash',
                                        credential, 1, 2, 'expired', None, None, None),
                'peer_inbox_payloads': (inbox, 2, 'Fictional request', 'Fictional preview', None, None),
                'claude_mod_pairs': ('fictional-code', agent, 'fictional-project', 2),
                'foreign_ids': (uid(79), 'control'),
                'claude_mod_enrollments': (uid(80), 'fictional-token', agent, 'fictional-project', None, 1, 0),
                'claude_mod_decisions': (agent, 1, 1, 1, 1),
                'claude_mod_decision_counter': (1, 1),
                'claude_mod_reservations': (uid(81), 1, 1),
                'claude_mod_setup_codes': ('fictional-code', 2),
                'claude_mod_grants': (uid(82), 'fictional-token', 1, 0),
                'peer_reply_hook_credentials': (credential, 'fictional-hook', 0, '[]', 1),
                'peer_reply_nonces': (credential, 'fictional-nonce', 1),
                'peer_reply_deliveries': (peer, uid(83), 'failed', 1, 1, '{}', 1),
                'antigravity_message_claims': (shared, 'fictional-claim', 'accepted'),
                'owner_admissions': (ident, identity.digest, 'accepted', 1000, 1),
                'owner_refusals': (uid(84), 'fictional-hash', 'generic', 409, 'Fictional refusal.', 1000),
                'owner_record_identity': (ident, json.dumps(identity.dump())),
                'owner_changes': (cases['OWNER_CHANGE_FRONTIER'] + 1, ident, identity.digest, 1, 'update'),
            }
            whole = {name for name, rule in storage.TABLE_MAP.items() if rule.transfer == 'whole'}
            assert rows.keys() | {'peer_execution'} == whole
            with closing(sqlite3.connect(str(fixture.h))) as db, db:
                db.execute('INSERT INTO requests VALUES (?,?)', (ident, json.dumps(request)))
                db.executemany('INSERT INTO peer_execution VALUES (?,?,?,?,?,?)', (
                    (peer, agent, 1, 'completed', 'captured', '{}'),
                    (shared, agent, 1, 'completed', 'captured', '{}'),
                ))
                for table, values in rows.items():
                    placeholders = ','.join('?' for _ in values)
                    db.execute(f'INSERT INTO main.{table} VALUES ({placeholders})', values)
            with patch.object(move_storage, 'publish_partner', wraps=move_storage.publish_partner) as publish, \
                    patch.object(move_coordinator, '_flush_host', wraps=move_coordinator._flush_host) as flush:
                fixture.assertEqual(fixture.run_move(), 'moved')
            publish.assert_called_once()
            flush.assert_called_once()
        finally:
            fixture.doCleanups()

    @classmethod
    def tearDownClass(cls):
        cls.temporary.cleanup()

    def product(self):
        """Each product test file, run by itself under the recorder, in its own process."""
        writes, refusals = set(), set()
        suites = trace.product_suites()
        self.assertTrue(suites)
        with tempfile.TemporaryDirectory() as folder:
            for number, suite in enumerate(suites):
                out = Path(folder) / ('%d.json' % number)
                done = subprocess.run([sys.executable, str(ROOT / 'tests' / 'ledger_write_trace.py'), str(out), suite],
                                      cwd=str(ROOT), capture_output=True, text=True, timeout=600)
                self.assertEqual(done.returncode, 0, suite + done.stderr[-2000:])
                ran = json.loads(out.read_text(encoding='utf-8'))
                # A failing product suite could hide a writer; its own failure is reported here.
                self.assertTrue(ran['tests'] > 0 and ran['failures'] == 0, suite + ' did not pass under the recorder.')
                writes |= {tuple(item) for item in ran['writes']}
                refusals |= {tuple(item) for item in ran['refusals']}
        return writes, refusals

    def test_generator_reaches_every_product_binding_writer_and_refusal(self):
        walked = {tuple(item) for item in self.walk['writes']}
        walked_refusals = {tuple(item) for item in self.walk['refusals']}
        self.assertTrue(walked and walked_refusals)
        writes, refusals = self.product()
        for site in sorted(writes):
            with self.subTest(writer=site):
                self.assertIn(site, walked)
        for profile in sorted(refusals):
            with self.subTest(refusal=profile):
                self.assertIn(profile, walked_refusals)
        for site in writes | walked:
            self.assertNotIn(tuple(site[3:5]), self.READ_SITES, site)

    def test_every_product_site_naming_a_binding_table_is_walked_or_reads(self):
        writers = {tuple(item[3:5]) for item in self.walk['writes']}
        mentions = trace.mention_sites()
        for site in sorted(mentions):
            with self.subTest(site=site):
                self.assertTrue(site in writers or site in self.READ_SITES)
        # No read site outlives the code it names: a stale entry would excuse a later writer there.
        for site in sorted(self.READ_SITES - mentions):
            with self.subTest(stale_read_site=site):
                self.fail('A listed read site no longer names a binding table.')
        self.assertEqual(trace.refusal_validation_source_failures(), [])
        builders = {tuple(item[3:5]) for item in self.walk['refusals']}
        # Only the unique top-level received-profile validator is not an issuing site.
        sites = trace.refusal_call_sites()
        self.assertTrue(trace.REFUSAL_VALIDATION_SITES <= sites, 'A validation exemption outlived its constructor.')
        for site in sorted(sites - trace.REFUSAL_VALIDATION_SITES):
            with self.subTest(refusal_site=site):
                self.assertIn(site, builders)
        refusals = {(walk['result']['refusal']['kind'], walk['result']['refusal']['status'],
                     walk['result']['refusal']['message'])
                    for built in self.built.values() for walk in built['walk'] if 'refusal' in walk['result']}
        self.assertIn(('generic', 409, 'The fictional send was refused.'), refusals)
        self.assertIn(('not_submitted', 409, 'The fictional send was refused.'), refusals)

    def test_refusal_validation_classification_has_one_exact_site(self):
        expected = frozenset({('src/officer_owner_admission.py', 'validate_receipt')})
        self.assertEqual(trace.REFUSAL_VALIDATION_SITES, expected)
        self.assertEqual(trace.refusal_validation_source_failures(), [])
        self.assertEqual({tuple(item[3:5]) for item in self.walk['validations']}, expected)
        self.assertFalse(expected & {tuple(item[3:5]) for item in self.walk['refusals']})

    def test_recorder_keeps_other_refusal_constructions_authoritative(self):
        import officer_owner_admission as admission
        ident, digest = str(uuid.UUID(int=1)), 'ab' * 32
        value = dict(request_id=ident, hash=digest, outcome='refused', at=100., rev=0,
                     refusal=dict(kind='generic', status=409, message='Fictional validation control.'))
        other_sites = {('src/officer_owner_admission.py', 'fictional_validator'),
                       ('src/fictional_validation.py', 'validate_receipt')}
        recorder = trace.Recorder().install()
        try:
            self.assertEqual(admission.validate_receipt(value, ident, digest), value)
            for relative, function in sorted(other_sites):
                scope = {'Refusal': owner_protocol.Refusal}
                source = ('def ' + function + '():\n'
                          '    Refusal("generic", 409, "Fictional recorder control.")\n')
                exec(compile(source, str(ROOT / relative), 'exec'), scope)
                scope[function]()
            # Same file AND same bare function name, but a class method in the
            # real module globals, must not inherit the top-level exemption.
            source = ('class FictionalReceiptValidator:\n'
                      '    def validate_receipt(self):\n'
                      '        Refusal("generic", 409, "Fictional class control.")\n')
            saved = vars(admission).get('FictionalReceiptValidator')
            try:
                exec(compile(source, str(ROOT / 'src' / 'officer_owner_admission.py'), 'exec'), vars(admission))
                admission.FictionalReceiptValidator().validate_receipt()
            finally:
                if saved is None:
                    vars(admission).pop('FictionalReceiptValidator', None)
                else:
                    admission.FictionalReceiptValidator = saved
        finally:
            recorder.remove()
        found = recorder.dump()
        self.assertEqual(found['writes'], [])
        self.assertEqual({tuple(item[3:5]) for item in found['validations']}, trace.REFUSAL_VALIDATION_SITES)
        self.assertEqual({tuple(item[3:5]) for item in found['refusals']}, other_sites | trace.REFUSAL_VALIDATION_SITES)

    def test_second_refusal_construction_site_fails_the_generator(self):
        target = (ROOT / 'src' / 'officer_owner_admission.py').resolve()
        original = Path.read_text
        base = original(target, encoding='utf-8')
        tree = ast.parse(base)
        validator = next(node for node in tree.body
                         if isinstance(node, ast.FunctionDef) and node.name == 'validate_receipt')
        constructor = next(node for node in ast.walk(validator) if isinstance(node, ast.Call)
                           and getattr(node.func, 'id', None) == 'Refusal')
        lines = base.splitlines(keepends=True)
        second = ' ' * constructor.col_offset + 'Refusal("generic", 409, "Fictional duplicate validation.")\n'
        duplicate_constructor = ''.join(lines[:constructor.end_lineno] + [second] + lines[constructor.end_lineno:])
        cases = (
            ('new-builder', base + '\ndef fictional_refusal_builder():\n'
             '    return Refusal("generic", 409, "Fictional unwalked refusal.")\n',
             'fictional_refusal_builder'),
            ('same-name-class', base + '\nclass FictionalReceiptValidator:\n'
             '    def validate_receipt(self):\n'
             '        return Refusal("generic", 409, "Fictional unwalked class refusal.")\n',
             'ambiguous validation function'),
            ('same-name-nested', base + '\ndef fictional_outer():\n'
             '    def validate_receipt():\n'
             '        return Refusal("generic", 409, "Fictional unwalked nested refusal.")\n',
             'ambiguous validation function'),
            ('duplicate-constructor', duplicate_constructor, 'ambiguous validation constructor'),
        )
        for label, source, expected in cases:
            with self.subTest(plant=label):
                def planted(path, *args, **kwargs):
                    return source if path.resolve() == target else original(path, *args, **kwargs)
                probe = type(self)('test_every_product_site_naming_a_binding_table_is_walked_or_reads')
                result = unittest.TestResult()
                with patch.object(Path, 'read_text', planted):
                    probe.run(result)
                self.assertEqual(len(result.errors), 0)
                self.assertEqual(len(result.failures), 1)
                failed, detail = result.failures[0]
                self.assertIn('test_every_product_site_naming_a_binding_table_is_walked_or_reads', str(failed))
                self.assertIn(expected, str(failed) + detail)

    def test_generator_reaches_every_kind_of_bound_id(self):
        shapes = set()
        for case, built in self.built.items():
            data = built['expected_data']
            admitted = {row[0]: row[2] for row in data['admissions']}
            refused = {row[0] for row in data['refusals']}
            past = {row[0] for row in data['historical']}
            for ident in built['ids']:
                shapes.add((admitted.get(ident), ident in refused, ident in past, ident in built['payload_ids']))
        self.assertLessEqual({
            ('accepted', False, False, True), ('accepted', False, False, False),
            ('accepted', True, False, True), ('refused', True, False, False),
            (None, True, False, False), (None, False, True, True), (None, False, True, False),
            ('accepted', False, True, True)}, shapes)

    def test_failed_authority_reads_add_no_binding(self):
        with tempfile.TemporaryDirectory() as folder:
            rows_ = fixtures.error_walk(folder)
        self.assertEqual({(r['kind'], r['way']) for r in rows_},
            {(kind, way) for kind in ('unbound_payload', 'outstanding_execution')
                         for way in ('admit', 'refuse_missing')})
        self.assertEqual(len(rows_), 4)

    def test_helper_historical_constants_equal_the_import_rules(self):
        self.assertEqual(archive.HISTORICAL_SQL, row_import.HISTORICAL_SQL)
        self.assertEqual(archive.HISTORICAL_TABLE, row_import.HISTORICAL_TABLE)
        self.assertEqual(archive.HISTORICAL_PROFILE, row_import.HISTORICAL_PROFILE)
        binding = row_import.HistoricalBinding(str(uuid.UUID(int=5)), '{"fictional": true}').dump()
        self.assertTrue(archive._historical([binding['request_id'], json.dumps(binding)]))

    def test_split_retention_historical_delete_is_walked_and_has_nothing_to_archive(self):
        built = self.built['historical_split_pruned']
        removed, companion = fixtures.intents.ident(870), fixtures.intents.ident(871)
        self.assertNotIn(removed, built['ids'])
        self.assertNotIn(removed, built['payload_ids'])
        self.assertEqual(built['expected_data']['historical'], [])
        self.assertIn(companion, built['ids'])
        self.assertIn(companion, built['payload_ids'])
        writer = ('duplum/src/duplum/owner_records.py', 'delete_historical_binding')
        self.assertNotIn(writer, self.READ_SITES)
        self.assertTrue(any(tuple(site[:2]) == ('delete', 'owner_historical_bindings')
                            and tuple(site[3:5]) == writer
                            and tuple(site[6:8]) == ('duplum/src/duplum/split_requests.py', 'prune_in')
                            for site in self.walk['writes']),
                        'The real historical binding delete must be reached by a prepared-file path.')


class HarnessSanityTests(ContractHarness):
    def test_export_holds_the_committed_bytes_whatever_the_line_ending_setting(self):
        """Git for Windows turns core.autocrlf on; the export and its manifest must not follow it."""
        from unittest.mock import patch
        crlf = dict(GIT_CONFIG_COUNT='1', GIT_CONFIG_KEY_0='core.autocrlf', GIT_CONFIG_VALUE_0='true')
        with patch.dict(os.environ, crlf):
            manifest = export_released_tree.export(self.root / 'crlf-setting')
            self.assertEqual(manifest['files'], self.release_manifest['files'])
            # Without the override the same setting changes text files, and the export refuses.
            with patch.object(export_released_tree, 'COMMITTED_BYTES', ()), \
                    self.assertRaisesRegex(ValueError, 'differs from the committed bytes'):
                export_released_tree.export(self.root / 'converted')

    def test_without_coverage_the_release_would_admit_a_bound_id_again(self):
        """The harness sees a second admission when the ledger is simply discarded."""
        data = self.fixture('mixed')
        with closing(sqlite3.connect(data['database'])) as db, db:
            for table in ('owner_admissions', 'owner_refusals', 'owner_historical_bindings', 'owner_record_identity'):
                db.execute('DELETE FROM ' + table)
        exercise = self.child('exercise', data)
        taken = {row['request_id'] for row in exercise['repeats'] if row['changed']}
        admissions = data['expected_data']['admissions']
        unkept = [row[0] for row in admissions if row[0] not in data['payload_ids']]
        foreign = [row[0] for row in data['expected_data']['refusals']
                   if row[0] not in {admission[0] for admission in admissions}]
        self.assertTrue(any(row[2] == 'accepted' for row in admissions if row[0] in unkept))
        self.assertTrue(any(row[2] == 'refused' for row in admissions if row[0] in unkept))
        self.assertTrue(foreign)
        # Each such ID is taken into a new record by at least one route.
        self.assertLessEqual(set(unkept) | set(foreign), taken)
        if fixtures.intents.messaging.codex_records_checkable():
            # A pruned or refused owner ID becomes a fresh send: a second delivery.
            sent = {row['request_id'] for row in exercise['repeats']
                    if row['result']['status'] == 200 and 'requests' in row['changed']}
            self.assertLessEqual(set(unkept), sent)


class ContractRuleTests(ContractHarness):
    """One direct test per rule; the removal proofs take each rule out in turn."""

    def test_rules_each_name_one_direct_test(self):
        names = [rule['test'] for rule in CONTRACT['rules']]
        self.assertEqual(len(names), len(set(names)))
        self.assertEqual(len({rule['id'] for rule in CONTRACT['rules']}), len(names))
        for name in names:
            owner, method = name.split('.')
            self.assertTrue(callable(getattr(globals()[owner], method, None)), name)

    def test_rule_archive_every_binding(self):
        data, manifest = self.prepared('historical_then_admitted')
        self.assertEqual(manifest['data'], data['expected_data'])
        self.assertTrue(all(data['expected_data'][table] for table in ('admissions', 'historical')))
        data, manifest = self.prepared('refused_then_conflicting')
        self.assertEqual(manifest['data'], data['expected_data'])

    def test_rule_cover_every_id(self):
        case = 'mixed_late_guard' if fixtures.supported_native() else 'mixed'
        data = self.fixture(case)
        result = self.child('prepare_and_exercise', data)
        routes = self.assert_coverage(data, result['prepare']['manifest'])
        self.assertIn('inserted_expiry_ids', routes.values())
        if case == 'mixed_late_guard':
            self.assertIn('native_exempt_ids', routes.values())
        self.assert_repeats(data, result['prepare']['manifest'], result['exercise'])

    def test_rule_native_route_needs_the_guard_and_its_predicate(self):
        data = self.fixture('accepted_pruned', guarded=True)
        refused = self.child('blocked_expiry', dict(data, expiry_failure='native_message'))
        self.assertEqual(refused['result']['result_kind'], 'ArchiveError')
        self.assertEqual(set(refused['native_guard_predicates'].values()), {False})
        self.assertEqual(refused['facts']['owner_admissions'], [list(row) for row in data['expected_data']['admissions']])

    def test_rule_other_refusals_stop_the_fold_back(self):
        # A protected ID whose expiry write fails for another reason: SQLite runs
        # the temporary trigger before the release's own, so the guard never speaks.
        data = self.fixture('attachment')
        refused = self.child('blocked_expiry', dict(data, expiry_failure='unrelated'))
        self.assertEqual(set(refused['native_guard_predicates'].values()), {True})
        self.assertEqual(refused['result']['result_kind'], 'ArchiveError')
        self.assertEqual(refused['facts']['owner_refusals'], [list(row) for row in data['expected_data']['refusals']])
        self.assertNotIn('duplum_downgrade_archive', refused['facts'])

    def test_rule_owned_entries_only(self):
        data = self.fixture('accepted_pruned')
        preexisting, = data['ids']
        later = str(uuid.UUID(int=900))
        with closing(sqlite3.connect(data['database'])) as db, db:
            db.execute('INSERT INTO expired_controls VALUES (?)', (preexisting,))
        manifest = self.child('prepare', data)['manifest']
        self.assertEqual(manifest['preexisting_expiry_ids'], [preexisting])
        self.assertEqual(manifest['inserted_expiry_ids'], [])
        data['expected_anchor'] = manifest['anchor']
        with closing(sqlite3.connect(data['database'])) as db, db:
            db.execute('INSERT INTO expired_controls VALUES (?)', (later,))
        self.assertEqual(self.child('forward', data)['data'], data['expected_data'])
        self.assertEqual({row[0] for row in rows(data['database'], 'SELECT id FROM expired_controls')},
                         {preexisting, later})

    def test_rule_routes_rechecked_expiry(self):
        data, manifest = self.prepared('mixed')
        removed = self.child('remove_expiry', dict(data, remove_id=manifest['inserted_expiry_ids'][0]))
        self.assertEqual(removed['removed'], 1)
        self.assertEqual(removed['result']['result_kind'], 'ArchiveError')
        self.assertIs(removed['unchanged'], True)  # every row of every table, before and after the refusal

    def test_rule_routes_rechecked_native(self):
        data, manifest = self.prepared('attachment')
        self.assertEqual(manifest['native_exempt_ids'], data['ids'])
        lost = self.child('lose_native_protection', data)
        self.assertEqual(set(lost['native_guard_predicates'].values()), {False})
        self.assertEqual(lost['result']['result_kind'], 'ArchiveError')
        self.assertEqual(lost['facts']['owner_refusals'], [])
        self.assertIs(lost['unchanged'], True)  # every row of every table, before and after the refusal

    def corrupt(self, change, *, reseal=True, case='mixed'):
        """A wrong archive. Resealed, it arrives with a matching anchor, as if the
        fold-back itself had written it wrong: only the content rules can refuse it."""
        data, _ = self.prepared(case)
        with closing(sqlite3.connect(data['database'])) as db, db:
            body, seal = db.execute('SELECT body,seal FROM duplum_downgrade_archive').fetchone()
            value = json.loads(body)
            change(value)
            encoded = json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=True, allow_nan=False)
            if reseal:
                seal = data['expected_anchor'] = archive.digest(value)
            db.execute('UPDATE duplum_downgrade_archive SET body=?,seal=?', (encoded, seal))
        self.child('inspect', data, failure=True)
        self.child('forward', data, failure=True)

    def test_rule_wrong_archive_missing_id(self):
        self.corrupt(lambda body: body['ids'].pop())

    def test_rule_wrong_archive_changed_hash(self):
        def change(body):
            row = next(row for row in body['data']['admissions'] if row[2] == 'accepted')
            row[1] = '9' * 64
        self.corrupt(change)

    def test_rule_wrong_archive_dropped_outcome(self):
        self.corrupt(lambda body: body['data']['admissions'][0].__delitem__(2))
        def identity(body):
            body['data']['identities'][0][1] = 5  # not its stored text
            body['snapshot_digest'] = archive.digest(body['data'])
        self.corrupt(identity)

    def test_rule_wrong_archive_refusal_without_its_outcome(self):
        def change(body):
            refused = next(row for row in body['data']['admissions'] if row[2] == 'refused')
            body['data']['refusals'] = [row for row in body['data']['refusals']
                                        if (row[0], row[1]) != (refused[0], refused[1])]
            body['snapshot_digest'] = archive.digest(body['data'])
        self.corrupt(change)

    def test_rule_wrong_archive_accepted_with_a_refusal_profile(self):
        def change(body):
            accepted = next(row for row in body['data']['admissions'] if row[2] == 'accepted')
            body['data']['refusals'] = sorted(body['data']['refusals'] + [
                [accepted[0], accepted[1], 'generic', 409, 'A fictional refusal.', accepted[3]]],
                key=lambda row: (row[0], row[1]))
            body['snapshot_digest'] = archive.digest(body['data'])
        self.corrupt(change)

    def test_rule_wrong_archive_changed_historical_text(self):
        def edit(field, value):
            def change(body):
                row = body['data']['historical'][0]
                record = json.loads(row[1])
                record[field] = value(record)
                row[1] = json.dumps(record)
                body['snapshot_digest'] = archive.digest(body['data'])
            return change
        for field, value in (('authority', lambda record: 'present'),
                             ('request_id', lambda record: str(uuid.UUID(int=904))),
                             ('record_hash', lambda record: hashlib.sha256(b'another fictional text').hexdigest()),
                             ('stored_text', lambda record: record['stored_text'] + ' ')):
            with self.subTest(field=field):
                self.corrupt(edit(field, value))

    def test_rule_seal_and_anchor(self):
        def change(body):
            body['data']['admissions'][0][3] += 1
            body['snapshot_digest'] = archive.digest(body['data'])
        self.corrupt(change, reseal=False)
        data, _ = self.prepared('accepted_pruned')
        marker = Path(data['fixture_root']) / '.downgrade-fixture.json'
        original = marker.read_text(encoding='utf-8')
        supplied = json.loads(original)
        supplied['cohort'] = 'another-fictional-cohort'
        marker.write_text(json.dumps(supplied), encoding='utf-8')
        try:
            self.child('inspect', dict(data, cohort=supplied['cohort']), failure=True)
        finally:
            marker.write_text(original, encoding='utf-8')
        self.child('inspect', dict(data, expected_anchor='9' * 64), failure=True)

    def test_rule_no_live_ledger_while_back(self):
        data, manifest = self.prepared('mixed')
        for table in ('owner_admissions', 'owner_refusals', 'owner_historical_bindings', 'owner_record_identity'):
            self.assertEqual(rows(data['database'], 'SELECT * FROM ' + table), [], table)
        self.assertEqual(len(rows(data['database'], 'SELECT * FROM duplum_downgrade_archive')), 1)
        self.child('inspect', data)
        with closing(sqlite3.connect(data['database'])) as db, db:
            db.execute('INSERT INTO owner_admissions VALUES (?,?,?,?,?)',
                       (str(uuid.UUID(int=903)), 'b' * 64, 'accepted', 1.0, 1))
        self.child('inspect', data, failure=True)

    def test_rule_restore_into_empty_tables_only(self):
        data, manifest = self.prepared('mixed')
        with closing(sqlite3.connect(data['database'])) as db, db:
            db.execute('INSERT INTO owner_refusals VALUES (?,?,?,?,?,?)',
                       (str(uuid.UUID(int=901)), 'a' * 64, 'generic', 409, 'A fictional later refusal.', 1.0))
        self.child('forward', data, failure=True)

    def test_rule_forward_is_one_transaction(self):
        for fault in ('expiry', 'drop'):
            with self.subTest(fault=fault):
                data, manifest = self.prepared('mixed')
                self.assertTrue(manifest['inserted_expiry_ids'])
                before = every_row(data['database'])
                result = self.child('forward_with_fault', dict(data, fault=fault))
                self.assertNotEqual(result['result']['result_kind'], 'return')
                self.assertEqual(every_row(data['database']), before)
                # Nothing was lost by the fault: the move then goes through.
                self.assertEqual(self.child('forward', data)['data'], data['expected_data'])

    def stop_everywhere(self, data, stage):
        """End the process before each statement in turn; each stop leaves every row as it was."""
        # The release's own start-up writes happen on opening, before any helper statement.
        self.child('open', data)
        before = every_row(data['database'])
        stop = 1
        while True:
            done = self.child('stop_at', dict(data, stage=stage, stop_at=stop), raw=True)
            if done.returncode == 0:
                result = json.loads(done.stdout)
                self.assertEqual(result['statements'], stop - 1)
                return stop - 1, result['manifest']
            self.assertEqual(done.returncode, 77, done.stderr[-2000:])
            with self.subTest(stage=stage, stopped_before_statement=stop):
                self.assertEqual(every_row(data['database']), before)
            stop += 1

    def test_rule_fold_back_is_one_transaction(self):
        data = self.fixture('every_route')
        statements, manifest = self.stop_everywhere(data, 'prepare')
        self.assertGreater(statements, 2 * len(data['ids']))
        # The run that finished after every stop is a correct fold-back.
        self.assertEqual(manifest['data'], data['expected_data'])
        routes = self.assert_coverage(data, manifest)
        self.assertEqual(manifest['preexisting_expiry_ids'], [fixtures.intents.ident(801)])
        if sys.platform == 'darwin':
            self.assertEqual(manifest['release_held_expiry_ids'], [fixtures.intents.ident(802)])
        if fixtures.supported_native():
            self.assertEqual(manifest['native_exempt_ids'], [fixtures.intents.ident(860)])
        self.assertIn('inserted_expiry_ids', routes.values())

    def test_rule_forward_stops_anywhere_without_change(self):
        data, manifest = self.prepared('every_route')
        statements, restored = self.stop_everywhere(data, 'forward')
        self.assertGreater(statements, 5)
        self.assertEqual(restored['data'], data['expected_data'])
        self.assertEqual([list(row) for row in rows(data['database'], 'SELECT id,identity FROM owner_record_identity ORDER BY id')],
                         data['expected_data']['identities'])

    def test_rule_release_held_entries_stay(self):
        """An ID the release may expire itself: its entry outlives back, forward, back, forward."""
        data = self.fixture('bound_live_control')
        ident, = data['ids']
        self.assertEqual(rows(data['database'], 'SELECT id FROM controls'), [(ident,)])
        manifest = self.child('prepare', data)['manifest']
        data['expected_anchor'] = manifest['anchor']
        self.assertEqual(manifest['release_held_expiry_ids'], [ident])
        self.assertEqual(manifest['inserted_expiry_ids'], [])
        # While back, the release's own control retention expires the control.
        expired = self.child('expire_controls', dict(data, agent=fixtures.CONTROL_AGENT))
        self.assertIn(ident, expired['expired'])
        self.assertNotIn(ident, expired['controls'])
        data['now'] = expired['now']
        self.assertEqual(self.child('forward', data)['data'], data['expected_data'])
        self.assertEqual(rows(data['database'], 'SELECT id FROM expired_controls WHERE id=?', (ident,)), [(ident,)])
        self.assert_today_refuses(data, ident)
        # Back a second time: the kept entry is now one that was already there.
        second = self.child('prepare_and_exercise', data)
        self.assertEqual(second['prepare']['manifest']['data'], manifest['data'])
        self.assertEqual(second['prepare']['manifest']['preexisting_expiry_ids'], [ident])
        self.assertEqual(second['prepare']['manifest']['inserted_expiry_ids'], [])
        self.assertEqual(second['prepare']['manifest']['release_held_expiry_ids'], [])
        data['expected_anchor'] = second['prepare']['manifest']['anchor']
        for repeated in second['exercise']['repeats']:
            with self.subTest(second_trip_route=repeated['route']):
                self.assertEqual(repeated['result']['body'].get('error'), EXPIRED)
                self.assertEqual(repeated['changed'], [])
                self.assertEqual(repeated['launches'], 0)
        # And forward again: the entry still stays, and today's code still refuses.
        self.assertEqual(self.child('forward', data)['data'], data['expected_data'])
        self.assertEqual(rows(data['database'], 'SELECT id FROM expired_controls WHERE id=?', (ident,)), [(ident,)])
        self.assert_today_refuses(data, ident)

    def assert_today_refuses(self, data, ident):
        """Today's code, every route: refused, no new row, nothing executed."""
        for route, result, changed, executed in current_repeats(data, ident, fixtures.CONTROL_AGENT, 'A fictional control.'):
            with self.subTest(route=route):
                self.assertEqual(result['body'].get('error'), EXPIRED)
                self.assertEqual(changed, [])
                self.assertEqual(executed, 0)

    def test_rule_identity_companions_round_trip(self):
        for case in ('accepted_retained', 'unknown', 'historical_then_admitted', 'accepted_aged_out',
                     'inflight_launched', 'mixed'):
            with self.subTest(case=case):
                data = self.fixture(case)
                before = bridge_records(data)
                self.assertTrue(any(record['kind'] == 'update' for record in before.values()))
                manifest = self.child('prepare', data)['manifest']
                data['expected_anchor'] = manifest['anchor']
                self.assertEqual(rows(data['database'], 'SELECT * FROM owner_record_identity'), [])
                self.assertEqual(self.child('forward', data)['data'], data['expected_data'])
                after = bridge_records(data)
                self.assertEqual(sorted(after), sorted(before))
                for ident, record in after.items():
                    self.assertNotEqual(record['kind'], 'invalid', ident)
                    if record['row'] == before[ident]['row']:
                        self.assertEqual(record, before[ident])
                    else:
                        # The release's own opener marked a row still sending as interrupted:
                        # the record is still valid, under the same kind, binding and identity.
                        self.assertEqual((record['kind'], record['hash']), (before[ident]['kind'], before[ident]['hash']))
                        self.assertEqual(before[ident]['row']['state'], 'sending')

    def test_rule_remove_only_owned_entries_on_forward(self):
        data = self.fixture('mixed')
        earlier = data['ids'][0]
        with closing(sqlite3.connect(data['database'])) as db, db:
            db.execute('INSERT INTO expired_controls VALUES (?)', (earlier,))
        manifest = self.child('prepare', data)['manifest']
        data['expected_anchor'] = manifest['anchor']
        self.assertTrue(manifest['inserted_expiry_ids'])
        later = str(uuid.UUID(int=902))
        with closing(sqlite3.connect(data['database'])) as db, db:
            db.execute('INSERT INTO expired_controls VALUES (?)', (later,))
        self.assertEqual(self.child('forward', data)['data'], data['expected_data'])
        expiry = {row[0] for row in rows(data['database'], 'SELECT id FROM expired_controls')}
        self.assertEqual(expiry & set(data['ids']), {earlier})
        self.assertIn(later, expiry)

    def test_rule_historical_stays_historical(self):
        for case in ('historical_retained', 'historical_then_admitted'):
            with self.subTest(case=case):
                data, manifest = self.prepared(case)
                self.child('forward', data)
                self.assert_not_promoted(data)

    def test_rule_back_forward_back(self):
        case = 'mixed_late_guard' if fixtures.supported_native() else 'mixed'
        data, first = self.prepared(case)
        self.assertEqual(self.child('forward', data)['data'], data['expected_data'])
        self.assert_not_promoted(data)
        expiry = {row[0] for row in rows(data['database'], 'SELECT id FROM expired_controls')}
        self.assertTrue(set(first['inserted_expiry_ids']).isdisjoint(expiry))
        self.assertEqual(rows(data['database'], "SELECT name FROM sqlite_master WHERE name='duplum_downgrade_archive'"), [])
        second = self.child('prepare', data)['manifest']
        for field in ('data', 'ids', 'inserted_expiry_ids', 'preexisting_expiry_ids', 'native_exempt_ids'):
            self.assertEqual(second[field], first[field], field)
        data['expected_anchor'] = second['anchor']
        expiry = {row[0] for row in rows(data['database'], 'SELECT id FROM expired_controls')}
        self.assertTrue(set(first['inserted_expiry_ids']) <= expiry)
        self.assertEqual(self.child('forward', data)['data'], first['data'])
        self.assert_not_promoted(data)

    def test_rule_one_archive_at_a_time(self):
        data, manifest = self.prepared('accepted_pruned')
        self.child('prepare', data, failure=True)


class ReleasedBehaviourTests(ContractHarness):
    def test_released_pruning_then_forward_loses_no_binding(self):
        data, manifest = self.prepared('mixed')
        data['now'] += 86400 + 1
        pruned = self.child('prune', data)
        self.assertEqual(pruned['manifest']['data'], data['expected_data'])
        self.assertTrue({row['request_id'] for row in pruned['snapshot']['requests']}.isdisjoint(data['payload_ids']))
        self.assertEqual(self.child('forward', data)['data'], data['expected_data'])
        self.assert_not_promoted(data)

    def test_released_retry_would_resend_only_never_sent_words_under_a_new_id(self):
        """Unreachable after a real fold-back (the fence is the writing process's boot);
        forced here to show the resend still never writes a bound ID."""
        retried = []
        for case in ('refused_not_submitted', 'refuse_missing', 'mixed'):
            data, manifest = self.prepared(case)
            result = self.child('retry_same_boot', data)
            profiles = {(row[0]): row[2] for row in data['expected_data']['refusals']}
            outcomes = {row[0]: row[2] for row in data['expected_data']['admissions']}
            for retry in result['retries']:
                with self.subTest(case=case, bound_id=retry['request_id']):
                    ident = retry['request_id']
                    retried.append(ident)
                    self.assertEqual(outcomes.get(ident), 'refused')
                    self.assertEqual(profiles.get(ident), 'not_submitted')
                    self.assertEqual(retry['delivered']['request_id'], retry['retry_id'])
                    self.assertEqual(retry['delivered']['question'], retry['saved_question'])
                    self.assertEqual(retry['rows_with_id']['requests'], 0)
                    self.assertTrue(retry['expired_entry'])
                    self.assertEqual(retry['changed'], ['asks', 'requests'])
                    for table in ('owner_admissions', 'owner_refusals', 'owner_historical_bindings'):
                        self.assertEqual(retry['rows_with_id'].get(table, 0), 0)
        self.assertGreaterEqual(len(retried), 3)

    def test_released_tree_writes_its_expired_list_only_in_control_retention(self):
        """The rule for release-held IDs rests on this: read from the exported release itself."""
        found = released_writers(self.release)
        self.assertEqual(found, {
            ('src/officer_messaging.py', 'submit_control', 'insert', 'expired_controls'),
            ('src/officer_messaging.py', 'submit_control', 'delete', 'controls')})
        # The scan itself sees a writer in any spelling it would meet.
        probe = released_writers_in_source('fictional.py', """
def other(db, name):
    db.execute("delete from main.Controls where id=?", (name,))
    db.execute(f'''INSERT OR REPLACE
        INTO expired_controls VALUES ({name})''')
    db.execute('UPDATE expired_controls SET id=?', (name,))
""")
        self.assertEqual(probe, {('fictional.py', 'other', 'delete', 'controls'),
                                 ('fictional.py', 'other', 'insert', 'expired_controls'),
                                 ('fictional.py', 'other', 'update', 'expired_controls')})

    def test_released_control_writer_expiry_survives_forward_restoration(self):
        data = self.fixture('accepted_pruned')
        old = self.child('control_expiry', dict(data, control_id=data['ids'][0]))
        if old['status'] == 'unsupported':
            self.assertNotEqual(sys.platform, 'darwin')
            self.skipTest('The released live-control retention writer requires macOS.')
        self.assertEqual(old['status'], 'ran')
        self.assertTrue(old['expired'])
        first = old['request_id']
        manifest = self.child('prepare', data)['manifest']
        self.assertEqual(manifest['preexisting_expiry_ids'], [first])
        data['expected_anchor'] = manifest['anchor']
        later = self.child('control_expiry', data)
        self.assertTrue(later['expired'])
        self.assertNotIn(later['request_id'], data['ids'])
        self.assertEqual(self.child('forward', data)['data'], data['expected_data'])
        expiry = {row[0] for row in rows(data['database'], 'SELECT id FROM expired_controls')}
        self.assertIn(first, expiry)
        self.assertIn(later['request_id'], expiry)

    def test_normal_store_schema_does_not_gain_dormant_contract_tables(self):
        state, sessions = self.root / 'ordinary-state', self.root / 'sessions'
        sessions.mkdir()
        def schema():
            store = fixtures.intents.messaging.MessagingStore(str(state), str(sessions))
            try:
                return store.db.execute("SELECT type,name,sql FROM sqlite_master WHERE sql IS NOT NULL ORDER BY type,name").fetchall()
            finally:
                store.close()
        before, after = schema(), schema()
        self.assertEqual(after, before)
        self.assertFalse(any(name.startswith(('owner_intent', 'owner_cop', 'owner_admission', 'owner_refusal',
                                             'owner_historical', 'duplum_downgrade')) for _, name, _ in after))


# The hosted check runs this file in two steps, chosen by DUPLUM_CONTRACT_PART: 'generator' is the walk of every
# product writer, the slow half; 'rest' is every other class. Unset, the whole file runs; any other value is refused
# when the file loads, and with a part set the file runs whole or not at all: tests named one by one never pass
# through load_tests, so setUpModule refuses them.
PARTS = ('rest', 'generator')
PART = os.environ.get('DUPLUM_CONTRACT_PART')
if PART is not None and PART not in PARTS:
    raise ValueError('DUPLUM_CONTRACT_PART must name one of ' + ', '.join(PARTS) + '.')
_SELECTED = None


def each_test(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from each_test(item)
        else:
            yield item


def select(tests, part):
    chosen = unittest.TestSuite(test for test in each_test(tests)
                                if isinstance(test, GeneratorTests) == (part == 'generator'))
    if part not in PARTS or not chosen.countTestCases():
        raise ValueError('DUPLUM_CONTRACT_PART must name one of ' + ', '.join(PARTS) + '.')
    return chosen


def load_tests(loader, tests, pattern):
    global _SELECTED
    if PART is None:
        return tests
    _SELECTED = select(tests, PART)
    return _SELECTED


def setUpModule():
    if PART is not None and _SELECTED is None:
        raise ValueError('With DUPLUM_CONTRACT_PART set, run the whole file: tests named one by one skip the part.')


class PartTests(unittest.TestCase):
    def test_the_two_parts_run_every_test_once(self):
        loader = unittest.TestLoader()
        whole = unittest.TestSuite(loader.loadTestsFromTestCase(value) for value in globals().values()
                                   if isinstance(value, type) and issubclass(value, unittest.TestCase))
        ids = lambda suite: sorted(test.id() for test in each_test(suite))
        self.assertEqual(sorted(ids(select(whole, 'rest')) + ids(select(whole, 'generator'))), ids(whole))
        self.assertEqual(ids(select(whole, 'generator')), ids(loader.loadTestsFromTestCase(GeneratorTests)))
        for part in ('', 'Generator', 'all'):
            with self.subTest(part=part), self.assertRaisesRegex(ValueError, 'must name one of'):
                select(whole, part)

    def test_a_whole_file_run_under_a_part_passes_the_module_check(self):
        loader, module = unittest.TestLoader(), sys.modules[__name__]
        whole = unittest.TestSuite(loader.loadTestsFromTestCase(value) for value in globals().values()
                                   if isinstance(value, type) and issubclass(value, unittest.TestCase))
        with patch.object(module, 'PART', 'generator'), patch.object(module, '_SELECTED', None):
            with self.assertRaisesRegex(ValueError, 'run the whole file'):
                setUpModule()
            chosen = load_tests(loader, whole, None)
            setUpModule()
        self.assertEqual(sorted(test.id() for test in each_test(chosen)),
                         sorted(test.id() for test in each_test(loader.loadTestsFromTestCase(GeneratorTests))))

    def named(self, part):
        env = dict(os.environ, DUPLUM_CONTRACT_PART=part)
        return subprocess.run([sys.executable, __file__, 'PartTests.test_the_two_parts_run_every_test_once'], env=env,
                              cwd=str(ROOT), capture_output=True, text=True, timeout=60)

    def test_a_part_not_on_the_list_is_refused_when_the_file_loads(self):
        for part in ('', 'Generator', 'all'):
            with self.subTest(part=part):
                child = self.named(part)
                self.assertNotEqual(child.returncode, 0)
                self.assertIn('DUPLUM_CONTRACT_PART must name one of rest, generator.', child.stderr)
                self.assertNotIn('Ran 1 test', child.stderr)

    def test_a_test_named_alone_is_refused_while_a_part_is_set(self):
        for part in PARTS:
            with self.subTest(part=part):
                child = self.named(part)
                self.assertNotEqual(child.returncode, 0)
                self.assertIn('run the whole file: tests named one by one skip the part.', child.stderr)
                self.assertNotIn('\nOK', child.stderr)


def tearDownModule():
    global _RELEASE
    if _RELEASE is None:
        return
    tree, manifest, cleanup = _RELEASE
    try:
        for name, expected in manifest['files'].items():
            if hashlib.sha256((tree / name).read_bytes()).hexdigest() != expected:
                raise AssertionError('The released source tree was modified by qualification.')
    finally:
        if cleanup is not None:
            cleanup.cleanup()
        _RELEASE = None


if __name__ == '__main__':
    unittest.main()
