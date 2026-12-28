"""Removal proofs for the way-back contract; run by hand, not in CI.

Part 1 takes each contract rule out of a copy of tests/downgrade_archive.py and
runs that rule's direct test, which must fail. Part 2 adds one new product
writer of the binding tables or identity companions (or one new refusal) in
each form a text scan could miss, in a copy of the tree with a product test
that exercises it; the completeness tests must fail. Part 3 moves an existing
writer into a named operation in delivery_records.py, as later storage cuts
will; the completeness tests must still pass.

    python tests/downgrade_removal_proofs.py <released export> <result.json>
"""
import json
import os
import re
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
SUITE = 'tests/test_duplum_downgrade_contract.py'

HELPER = [
    ('archive-every-binding', 'historical-not-read', "        if _has_historical(conn) else [],", "        if False else [],"),
    ('cover-every-id', 'admitted-ids-only', "            for ident in ids:\n                if routes[ident] == 'insert':",
     "            for ident in [i for i in ids if any(r[0] == i for r in data['admissions'])]:\n                if routes[ident] == 'insert':"),
    ('release-held-not-owned', 'held-counted-as-own', "body['release_held_expiry_ids' if ident in held else 'inserted_expiry_ids']",
     "body['inserted_expiry_ids']"),
    # On the second fold-back the release-held entry is one that was already there.
    ('release-held-not-owned', 'held-entry-owned-on-second-trip', "        return 'preexisting' if existed else 'insert'",
     "        return 'insert'"),
    ('identities-kept', 'identities-not-archived',
     "        identities=[list(row) for row in conn.execute(\n            'SELECT id,identity FROM main.owner_record_identity ORDER BY id')]))",
     "        identities=[]))"),
    ('fold-back-is-one-transaction', 'entries-committed-before-the-archive', "            anchor = digest(body)\n",
     "            anchor = digest(body)\n            conn.commit()\n            conn.execute('BEGIN IMMEDIATE')\n"),
    ('fold-back-is-one-transaction', 'probe-keeps-its-entry', "        return 'preexisting' if existed else 'insert'",
     "        conn.commit()\n        return 'preexisting' if existed else 'insert'"),
    ('native-only-when-protected', 'predicate-ignored', "    if not callable(predicate) or predicate(conn, ident) is not True:",
     "    if not callable(predicate):"),
    ('native-only-on-the-guard-message', 'any-integrity-error', "            if str(error) != GUARD_MESSAGE:", "            if False:"),
    ('owned-entries-only', 'earlier-counted-as-own', "        return 'preexisting' if existed else 'insert'", "        return 'insert'"),
    ('recheck-expiry', 'expiry-not-rechecked', "        if not _expiry(conn, ident):\n            raise ArchiveError('An archived expiry guard is missing.')", "        pass"),
    ('recheck-native', 'native-not-rechecked',
     "            raise ArchiveError('A native exception changed its selected coverage route.')\n        _protected(conn, ident, predicate)",
     "            raise ArchiveError('A native exception changed its selected coverage route.')"),
    ('seal-anchor-cohort', 'seal-ignored', "or digest(body) != rows[0][2] or", "or"),
    ('seal-anchor-cohort', 'anchor-ignored', "or rows[0][2] != expected_anchor):", "):"),
    ('seal-anchor-cohort', 'cohort-ignored', " or body['cohort'] != cohort\n", "\n"),
    ('ids-complete', 'id-list-ignored', "    if body['ids'] != ids or body['snapshot_digest'] != digest(data):",
     "    if body['snapshot_digest'] != digest(data):"),
    ('snapshot-digest', 'digest-ignored', "    if body['ids'] != ids or body['snapshot_digest'] != digest(data):", "    if body['ids'] != ids:"),
    ('row-shape', 'admission-shape-ignored', "            raise ArchiveError('Invalid archived admission.')", "            pass"),
    ('row-shape', 'identity-shape-ignored', "        raise ArchiveError('Invalid archived identity companion.')", "        pass"),
    ('refused-has-its-profile', 'refused-without-profile-allowed', "        if (outcome == 'refused') != ((ident, bound_hash) in profiles):",
     "        if outcome == 'accepted' and (ident, bound_hash) in profiles:"),
    ('accepted-has-no-profile', 'accepted-with-profile-allowed', "        if (outcome == 'refused') != ((ident, bound_hash) in profiles):",
     "        if outcome == 'refused' and (ident, bound_hash) not in profiles:"),
    ('historical-record-valid', 'authority-ignored', "            and record['authority'] == 'past-only'", "           "),
    ('historical-record-valid', 'row-id-ignored', " and record['request_id'] == row[0]", ""),
    ('historical-record-valid', 'hash-ignored',
     "\n            and record['record_hash'] == hashlib.sha256(\n                (HISTORICAL_HASH_PREFIX + record['stored_text']).encode('utf-8')).hexdigest())",
     ")"),
    ('no-live-ledger-while-back', 'rows-left-in-place',
     "            conn.execute('DELETE FROM main.owner_record_identity')\n            conn.execute('DELETE FROM main.owner_refusals')\n"
     "            conn.execute('DELETE FROM main.owner_admissions')\n", ""),
    ('no-live-ledger-while-back', 'check-ignores-live-rows',
     "        if _read_bindings(conn) != EMPTY:\n"
     "            raise ArchiveError('While back, bindings live only in the sealed archive.')\n", ""),
    ('restore-exactly', 'result-not-compared',
     "        if _json(_read_bindings(conn)) != _json(data):\n            raise ArchiveError('Forward restoration did not preserve every binding.')", "        pass"),
    ('forward-is-one-transaction', 'commit-before-retiring',
     "        conn.execute('DROP TABLE main.duplum_downgrade_archive')",
     "        conn.commit()\n        conn.execute('BEGIN IMMEDIATE')\n        conn.execute('DROP TABLE main.duplum_downgrade_archive')"),
    ('forward-is-one-transaction', 'commit-after-restoring-rows',
     "        # Exactly the archived rows and nothing else",
     "        conn.commit()\n        conn.execute('BEGIN IMMEDIATE')\n        # Exactly the archived rows and nothing else"),
    ('remove-only-owned', 'earlier-removed-too', "        for ident in manifest['inserted_expiry_ids']:\n            if conn.execute('DELETE",
     "        for ident in manifest['inserted_expiry_ids'] + manifest['preexisting_expiry_ids']:\n            if conn.execute('DELETE"),
    ('historical-stays-historical', 'promoted-to-admission',
     "            conn.executemany('INSERT INTO main.owner_historical_bindings(id,record) VALUES (?,?)', data['historical'])",
     "            conn.executemany('INSERT INTO main.owner_historical_bindings(id,record) VALUES (?,?)', data['historical'])\n"
     "            conn.executemany(\"INSERT OR IGNORE INTO main.owner_admissions(id,hash,outcome,at,rev) VALUES (?,?,'accepted',0,1)\", "
     "[(i, json.loads(r)['record_hash']) for i, r in data['historical']])\n"
     "            data = dict(data, admissions=_read_bindings(conn)['admissions'])"),
    ('retire-on-forward', 'archive-kept', "        conn.execute('DROP TABLE main.duplum_downgrade_archive')\n", ""),
    ('one-archive-at-a-time', 'archive-replaced', "    if _json(snapshot(conn)) != _json(data) or _archive_exists(conn):",
     "    if _json(snapshot(conn)) != _json(data):"),
]
HELPER_EXTRA = {'archive-replaced': [
    ("            if _json(_read_bindings(conn)) != _json(data) or _archive_exists(conn):", "            if _json(_read_bindings(conn)) != _json(data):"),
    ("            conn.execute(ARCHIVE_SQL)\n            conn.execute('INSERT INTO main.duplum_downgrade_archive VALUES (1,?,?)', (_json(body), anchor))",
     "            conn.execute(ARCHIVE_SQL.replace('CREATE TABLE', 'CREATE TABLE IF NOT EXISTS'))\n"
     "            conn.execute('INSERT OR REPLACE INTO main.duplum_downgrade_archive VALUES (1,?,?)', (_json(body), anchor))")],
    # An earlier entry recorded as the fold-back's own: the probe says insert, and the write tolerates it.
    'held-entry-owned-on-second-trip': [
    ("'INSERT INTO main.expired_controls(id) VALUES (?)', (ident,)).rowcount != 1:",
     "'INSERT OR IGNORE INTO main.expired_controls(id) VALUES (?)', (ident,)).rowcount not in (0, 1):")],
    'earlier-counted-as-own': [
    ("'INSERT INTO main.expired_controls(id) VALUES (?)', (ident,)).rowcount != 1:",
     "'INSERT OR IGNORE INTO main.expired_controls(id) VALUES (?)', (ident,)).rowcount not in (0, 1):")]}

# New product writers, each in a form a text scan of SQL literals could miss.
WRITERS = {
    'double-quoted': '    conn.execute("DELETE FROM owner_refusals WHERE id=?", (ident,))',
    'triple-quoted-multiline-lowercase': "    conn.execute('''delete\n        from owner_refusals\n        where id = ?''', (ident,))",
    'built-from-pieces': "    conn.execute('DELETE FROM ' + 'owner_' + 'refusals WHERE id=?', (ident,))",
    'executemany': ('    conn.executemany("INSERT INTO owner_refusals VALUES (?,?,?,?,?,?)", '
                    "[(ident, 'c' * 64, 'generic', 409, 'A fictional copy.', 1.0)])"),
    'insert-select': ('    conn.execute("INSERT INTO owner_refusals SELECT id, hash, \'generic\', 409, '
                      '\'A fictional copy.\', at FROM owner_admissions WHERE id=?", (ident,))'),
    'helper-in-another-module': '    from duplum import ledger_extra\n    ledger_extra.forget(conn, ident)',
    'trigger': ("    conn.execute('CREATE TEMP TRIGGER fictional_forget AFTER INSERT ON requests BEGIN DELETE FROM ' + "
                "'owner_' + 'refusals WHERE id=new.id; END')\n    conn.execute('INSERT INTO requests VALUES (?,?)', (ident, '{}'))"),
    'same-text-second-site': ("    conn.execute('INSERT INTO owner_refusals VALUES (?,?,?,?,?,?)', "
                              "(ident, 'd' * 64, 'generic', 409, 'A fictional copy.', 1.0))"),
    'new-refusal-keyword-form': "    return Refusal(kind='generic', status=410, message='A fictional extra refusal.')",
    'identity-companion': '    conn.execute("DELETE FROM owner_record_identity WHERE id=?", (ident,))',
}
# Part 3: an existing writer moved into a named operation, as later storage cuts
# will do. Nothing new is written, so the completeness tests must keep passing.
MOVE_FROM = ("        self.conn.execute('INSERT INTO owner_refusals VALUES (?,?,?,?,?,?)',\n",
             "        DeliveryRecords(self.conn, self.lock).owner_refusal(\n")
MOVE_IMPORT = ("import uuid\n", "import uuid\n\nfrom duplum.delivery_records import DeliveryRecords\n")
MOVE_OPERATION = ('\n    def owner_refusal(self, values):\n'
                  "        return self.db.execute('INSERT INTO owner_refusals VALUES (?,?,?,?,?,?)', values)\n")
EXTRA_MODULE = ('"""A fictional extra writer, for a removal proof only."""\n\n\ndef forget(conn, ident):\n'
                "    conn.execute(' '.join(('DELETE FROM', 'owner' + '_refusals', 'WHERE id=?')), (ident,))\n")
EXTRA_TEST = '''import sqlite3
import unittest

from duplum import owner_protocol


class FictionalExtraTests(unittest.TestCase):
    def test_extra_writer(self):
        conn = sqlite3.connect(':memory:')
        owner_protocol.initialize(conn)
        conn.execute("INSERT INTO owner_admissions VALUES ('a', 'b', 'accepted', 1.0, 1)")
        conn.commit()
        owner_protocol.fictional_extra(conn, 'a')
        conn.commit()
        conn.close()


if __name__ == '__main__':
    unittest.main()
'''
COMPLETENESS = ('test_generator_reaches_every_product_binding_writer_and_refusal',
                'test_every_product_site_naming_a_binding_table_is_walked_or_reads')


def run(tree, test, released, helper=None):
    env = dict(os.environ, DUPLUM_RELEASED_TREE=released)
    env.pop('DUPLUM_DOWNGRADE_ARCHIVE_HELPER', None)
    if helper:
        env['DUPLUM_DOWNGRADE_ARCHIVE_HELPER'] = helper
    done = subprocess.run([sys.executable, SUITE, test], cwd=str(tree), env=env,
                          capture_output=True, text=True, timeout=1800)
    return done.returncode, done.stderr


def copy_tree(target):
    # The whole tracked tree: product test files import from scripts/ and elsewhere.
    listed = subprocess.check_output(['git', 'ls-files', '-z'], cwd=str(ROOT)).split(b'\0')
    for name in filter(None, listed):
        source = ROOT / name.decode('utf-8')
        if source.is_file():
            (target / name.decode('utf-8')).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(str(source), str(target / name.decode('utf-8')))
    # Uncommitted new files of this suite, when run before a commit.
    for name in ('tests/ledger_write_trace.py', 'tests/downgrade_archive.py', 'tests/downgrade_fixtures.py',
                 'tests/released_downgrade_child.py', 'tests/test_duplum_downgrade_contract.py',
                 'tests/export_released_tree.py', 'tests/fixtures/duplum_downgrade_contract.json'):
        (target / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(str(ROOT / name), str(target / name))


def main():
    released, out = sys.argv[1], Path(sys.argv[2])
    contract = json.loads((ROOT / 'tests' / 'fixtures' / 'duplum_downgrade_contract.json').read_text(encoding='utf-8'))
    tests = {rule['id']: rule['test'] for rule in contract['rules']}
    if set(tests) != {item[0] for item in HELPER}:
        raise SystemExit('Every rule needs at least one removal, and every removal a rule.')
    source = (ROOT / 'tests' / 'downgrade_archive.py').read_text(encoding='utf-8')
    results = []
    for rule, name, old, new in HELPER:
        text = source
        for before, after in [(old, new)] + HELPER_EXTRA.get(name, []):
            if text.count(before) != 1:
                raise SystemExit('Removal does not apply exactly once: ' + name)
            text = text.replace(before, after)
        compile(text, name, 'exec')
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'downgrade_archive.py'
            path.write_text(text, encoding='utf-8')
            code, err = run(ROOT, tests[rule], released, str(path))
        kind = 'failure' if 'FAILED (failures' in err else 'error' if 'FAILED (errors' in err else 'none'
        results.append(dict(part='helper', rule=rule, removal=name, test=tests[rule], caught=code != 0, kind=kind))
        print('helper', rule, name, 'caught' if code else 'NOT CAUGHT', kind, flush=True)
    protocol = (ROOT / 'duplum' / 'src' / 'duplum' / 'owner_protocol.py').read_text(encoding='utf-8')
    for form, body in WRITERS.items():
        with tempfile.TemporaryDirectory() as folder:
            tree = Path(folder)
            copy_tree(tree)
            (tree / 'duplum' / 'src' / 'duplum' / 'owner_protocol.py').write_text(
                protocol + '\n\ndef fictional_extra(conn, ident):\n' + body + '\n', encoding='utf-8')
            (tree / 'duplum' / 'src' / 'duplum' / 'ledger_extra.py').write_text(EXTRA_MODULE, encoding='utf-8')
            (tree / 'duplum' / 'tests' / 'test_owner_protocol_extra.py').write_text(EXTRA_TEST, encoding='utf-8')
            code, err = run(tree, 'GeneratorTests', released)
        failed = [name for name in COMPLETENESS if 'FAIL: ' + name in err]
        # Caught only by the new writer itself: every product suite ran and passed,
        # and a failing check names the new writer's function or module.
        product_failed = ('did not pass under the recorder' in err
                          or re.search(r'AssertionError: -?\d+ != 0 : (duplum/)?tests/', err) is not None)
        named = 'fictional_extra' in err or 'ledger_extra' in err
        caught = code != 0 and bool(failed) and named and not product_failed
        results.append(dict(part='writer', form=form, caught=caught, failing_tests=failed,
                            names_the_writer=named, product_suite_failed=product_failed))
        print('writer', form, 'caught' if caught else 'NOT CAUGHT', failed, flush=True)
    with tempfile.TemporaryDirectory() as folder:
        tree = Path(folder)
        copy_tree(tree)
        moved = protocol
        for before, after in (MOVE_FROM, MOVE_IMPORT):
            if moved.count(before) != 1:
                raise SystemExit('The move does not apply exactly once.')
            moved = moved.replace(before, after)
        (tree / 'duplum' / 'src' / 'duplum' / 'owner_protocol.py').write_text(moved, encoding='utf-8')
        records = tree / 'duplum' / 'src' / 'duplum' / 'delivery_records.py'
        records.write_text(records.read_text(encoding='utf-8').rstrip('\n') + '\n' + MOVE_OPERATION, encoding='utf-8')
        code, err = run(tree, 'GeneratorTests', released)
    results.append(dict(part='move', form='writer-moved-into-named-operation', passes=code == 0))
    print('move writer-moved-into-named-operation', 'passes' if code == 0 else 'FAILED', flush=True)
    baseline = {test: run(ROOT, test, released)[0] for test in sorted(set(tests.values())) + ['GeneratorTests']}
    print('baseline exit codes all zero:', all(code == 0 for code in baseline.values()))
    out.write_text(json.dumps(dict(python=sys.executable, results=results, baseline=baseline), indent=2), encoding='utf-8')


if __name__ == '__main__':
    main()
