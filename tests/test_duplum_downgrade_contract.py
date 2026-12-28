"""Qualify the way back to the released version, per ID, against its exact code.

Fixtures are written by today's code. The released code (0.6.8) runs only in a
child process with only the released tree on its import path, only against
those fixture folders. The contract itself is docs/DUPLUM_DOWNGRADE_CONTRACT.md
and tests/fixtures/duplum_downgrade_contract.json; each of its rules names one
direct test below.
"""
from contextlib import closing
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

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'tests'), str(ROOT / 'src')]
import downgrade_fixtures as fixtures
import export_released_tree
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


class ContractHarness(unittest.TestCase):
    guarded = False

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix='duplum-return-')
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        self.release, self.release_manifest, _ = released_tree()

    def child(self, command, config, *, failure=False):
        value = copy.deepcopy(config)
        value['archive_helper'] = str(HELPER)
        env = os.environ.copy()
        env['DUPLUM_RELEASED_TREE'] = str(self.release)
        home = self.root / 'child-home'
        home.mkdir(exist_ok=True)
        env.update(HOME=str(home), USERPROFILE=str(home), PYTHONDONTWRITEBYTECODE='1')
        # The child ends before run() returns: no process outlives its test.
        completed = subprocess.run([sys.executable, '-I', '-S', '-B',
            str(ROOT / 'tests' / 'released_downgrade_child.py'), command],
            input=json.dumps(value), text=True, capture_output=True, env=env, timeout=300)
        if failure:
            self.assertNotEqual(completed.returncode, 0, completed.stdout)
            self.assertIn('ArchiveError', completed.stderr)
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
        return fixtures.build(self.root / case, case, guarded=guarded)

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
        for field in ('inserted_expiry_ids', 'preexisting_expiry_ids', 'native_exempt_ids'):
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
        coverage = manifest['inserted_expiry_ids'] + manifest['preexisting_expiry_ids'] + manifest['native_exempt_ids']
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
        self.assertTrue(set(manifest['inserted_expiry_ids'] + manifest['preexisting_expiry_ids'])
                        <= set(result['prune']['expiry_ids']))
        # Forward again: every binding back, only the fold-back's own entries gone.
        self.assertEqual(result['forward']['data'], data['expected_data'])
        expiry = {row[0] for row in rows(data['database'], 'SELECT id FROM expired_controls')}
        self.assertTrue(set(manifest['inserted_expiry_ids']).isdisjoint(expiry))
        self.assertTrue(set(manifest['preexisting_expiry_ids']) <= expiry)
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
    """The fixture walk reaches every way today's code writes a binding."""

    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory(prefix='duplum-walk-')
        cls.built = {}
        for case in fixtures.CASES:
            if case in fixtures.NATIVE_CASES and not fixtures.supported_native():
                continue
            cls.built[case] = fixtures.build(Path(cls.temporary.name) / case, case)

    @classmethod
    def tearDownClass(cls):
        cls.temporary.cleanup()

    def test_generator_walks_every_binding_writer_and_refusal(self):
        sites = fixtures.ledger_write_sites()
        self.assertTrue(sites)
        observed = [text for built in self.built.values() for text in built['ledger_statements']]
        for literal in sorted(sites | {fixtures.HISTORICAL_INSERT}):
            with self.subTest(writer=literal):
                pattern = fixtures.site_pattern(literal)
                self.assertTrue(any(pattern.fullmatch(text) for text in observed))
        # Every traced write is one of the known writers: nothing unnamed.
        patterns = [fixtures.site_pattern(literal) for literal in sites | {fixtures.HISTORICAL_INSERT}]
        for text in observed:
            self.assertTrue(any(pattern.fullmatch(text) for pattern in patterns), text)
        refusals = {(walk['result']['refusal']['kind'], walk['result']['refusal']['status'],
                     walk['result']['refusal']['message'])
                    for built in self.built.values() for walk in built['walk'] if 'refusal' in walk['result']}
        self.assertLessEqual(fixtures.protocol_refusals(), refusals)
        self.assertIn(('generic', 409, 'The fictional send was refused.'), refusals)
        self.assertIn(('not_submitted', 409, 'The fictional send was refused.'), refusals)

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


class HarnessSanityTests(ContractHarness):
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

    def test_rule_routes_rechecked_native(self):
        data, manifest = self.prepared('attachment')
        self.assertEqual(manifest['native_exempt_ids'], data['ids'])
        lost = self.child('lose_native_protection', data)
        self.assertEqual(set(lost['native_guard_predicates'].values()), {False})
        self.assertEqual(lost['result']['result_kind'], 'ArchiveError')
        self.assertEqual(lost['facts']['owner_refusals'], [])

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

    def test_rule_wrong_archive_refusal_without_its_outcome(self):
        def change(body):
            refused = next(row for row in body['data']['admissions'] if row[2] == 'refused')
            body['data']['refusals'] = [row for row in body['data']['refusals']
                                        if (row[0], row[1]) != (refused[0], refused[1])]
            body['snapshot_digest'] = archive.digest(body['data'])
        self.corrupt(change)

    def test_rule_wrong_archive_changed_historical_text(self):
        def change(body):
            row = body['data']['historical'][0]
            row[1] = row[1].replace('"past-only"', '"present"')
            body['snapshot_digest'] = archive.digest(body['data'])
        self.corrupt(change)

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
