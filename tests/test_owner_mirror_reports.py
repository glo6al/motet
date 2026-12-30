"""Dormant host reports keep diagnostics separate from admission authority."""
from contextlib import closing, contextmanager
import copy
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import officer_owner_mirror as module
from officer_owner_mirror import HostMirror, InvalidLocalCopy, InvalidMirrorRecord, MirrorError
from duplum.owner_protocol import BridgeAdmissions, Identity, initialize
from attachments_owner_transport import OrdinaryChanges

NOW = 100000


class FaultConnection(sqlite3.Connection):
    fail_sql = None
    failure = None

    def execute(self, sql, *args, **kwargs):
        if self.fail_sql is not None and sql.startswith(self.fail_sql):
            self.fail_sql = None
            raise self.failure
        return super().execute(sql, *args, **kwargs)


class MirrorReportTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(os.path.realpath(temporary.name))
        self.host_path = self.root / 'host.sqlite3'
        self.host = sqlite3.connect(str(self.host_path), isolation_level=None, factory=FaultConnection)
        self.delivery = sqlite3.connect(str(self.root / 'delivery.sqlite3'))
        self.addCleanup(self.host.close)
        self.addCleanup(self.delivery.close)
        self.lock = threading.RLock()
        module.initialize(self.host)
        initialize(self.delivery)
        self.mirror = HostMirror(self.host, self.lock)
        self.bridge = BridgeAdmissions(self.delivery, threading.RLock())
        self.number = 0

    @contextmanager
    def writer(self):
        with self.lock:
            self.host.execute('BEGIN IMMEDIATE')
            try:
                yield
                self.host.commit()
            except BaseException:
                self.host.rollback()
                raise

    def identity(self):
        self.number += 1
        return Identity(dict(request_id=str(uuid.UUID(int=self.number)),
            agent='x:11111111-1111-4111-8111-111111111111', question='Fictional question ' + str(self.number),
            author='motet', envelope='Fictional envelope ' + str(self.number), created=NOW,
            state='sending', reply='', error='', launched=False, runtime='codex',
            path=str(self.root / 'fictional-rollout.jsonl'), inode=1, device=1, cursor=0))

    def admitted(self):
        identity = self.identity()
        with self.writer():
            self.mirror.stage(identity, identity.row)
        self.bridge.admit(identity, now=NOW)
        return identity

    @staticmethod
    def descriptor(number=1, **changes):
        return dict(dict(request_id=str(uuid.UUID(int=number)), hash=format(number, '064x'),
                         rev=0, reason='invalid_record'), **changes)

    def observer(self, sql, parameters=()):
        with closing(sqlite3.connect(str(self.host_path), timeout=.05)) as connection:
            return connection.execute(sql, parameters).fetchall()

    def succeeds(self, operation):
        try:
            return operation()
        except MirrorError as error:
            self.fail('A valid mirror batch was refused: ' + type(error).__name__)

    def test_binding_reads_only_validated_metadata_and_local_content_failure_is_typed(self):
        identity = self.admitted()
        with self.writer():
            self.host.execute('UPDATE owner_copies SET data=?,annotations=? WHERE id=?', ('{', '[]', identity.id))
        statements = []
        self.host.set_trace_callback(statements.append)
        try:
            binding = self.mirror.binding(identity.id)
        finally:
            self.host.set_trace_callback(None)
        self.assertEqual(binding, dict(id=identity.id, hash=identity.digest, created=NOW,
            expiry=NOW + module.RETENTION, rev=0, local_unknown=False))
        self.assertEqual(len(statements), 1)
        self.assertNotIn('data', statements[0])
        self.assertNotIn('annotations', statements[0])
        binding['hash'] = 'f' * 64
        self.assertEqual(self.mirror.binding(identity.id)['hash'], identity.digest)
        with self.assertRaises(InvalidLocalCopy) as caught:
            self.mirror.raw(identity.id)
        self.assertIsInstance(caught.exception, InvalidMirrorRecord)
        expected = dict(request_id=identity.id, hash=identity.digest, rev=0, reason='invalid_record')
        self.assertEqual(caught.exception.descriptor, expected)
        caught.exception.descriptor['reason'] = 'changed'
        self.assertEqual(caught.exception.descriptor, expected)

    def test_metadata_hash_and_sql_failures_are_never_local_content_failures(self):
        identity = self.admitted()
        for field, value in (('hash', 'invalid'), ('rev', -1), ('expiry', NOW - 1)):
            with self.subTest(field=field), self.writer():
                self.host.execute('UPDATE owner_copies SET ' + field + '=?,data=? WHERE id=?', (value, '{', identity.id))
                for read in (self.mirror.binding, self.mirror.raw):
                    with self.assertRaises(MirrorError) as caught:
                        read(identity.id)
                    self.assertNotIsInstance(caught.exception, InvalidLocalCopy)
                # Undo fixture damage before committing this independent case.
                self.host.execute('UPDATE owner_copies SET hash=?,rev=0,expiry=?,data=? WHERE id=?',
                    (identity.digest, NOW + module.RETENTION, json.dumps(dict(identity.row, state='admitting')), identity.id))
        failure = sqlite3.OperationalError('Fictional metadata read failure.')
        self.host.fail_sql, self.host.failure = 'SELECT id,hash', failure
        with self.assertRaises(sqlite3.OperationalError) as caught:
            self.mirror.raw(identity.id)
        self.assertIs(caught.exception, failure)

    def test_each_binding_metadata_guard_refuses_its_own_invalid_field(self):
        identity = self.admitted()
        fields = ('id', 'hash', 'created', 'expiry', 'rev', 'local_unknown')
        stored = dict(zip(fields, self.host.execute('SELECT id,hash,created,expiry,rev,local_unknown '
            'FROM owner_copies WHERE id=?', (identity.id,)).fetchone()))
        self.assertEqual(HostMirror._metadata(stored), self.mirror.binding(identity.id))
        invalid = (('id', ''), ('id', None), ('hash', 'invalid'), ('hash', None),
            ('created', True), ('created', float('nan')), ('created', float('inf')),
            ('expiry', float('inf')), ('expiry', float('nan')), ('expiry', NOW - 1),
            ('rev', True), ('rev', -1), ('rev', 2 ** 63), ('local_unknown', True), ('local_unknown', 2))
        for field, value in invalid:
            with self.subTest(field=field, value_type=type(value).__name__):
                with self.assertRaises(MirrorError) as caught:
                    HostMirror._metadata(dict(stored, **{field: value}))
                self.assertNotIsInstance(caught.exception, InvalidLocalCopy)
        self.assertEqual(HostMirror._metadata(dict(stored, rev=2 ** 63 - 1))['rev'], 2 ** 63 - 1)
        self.assertEqual(self.mirror.binding(identity.id)['rev'], 0)

    def test_content_and_annotation_damage_including_invalid_text_uses_valid_local_descriptor(self):
        identity = self.admitted()
        variants = [('data', "CAST(x'ff' AS TEXT)", ()), ('annotations', "CAST(x'ff' AS TEXT)", ()),
            ('data', '?', ('{',)), ('data', '?', (json.dumps(dict(identity.row, delivery_warning=None)),)),
            ('annotations', '?', ('[]',)),
            ('annotations', '?', (json.dumps(dict(warnings=[], opened=[dict(at=NOW, outcome='invalid')])),))]
        for field, expression, values in variants:
            with self.subTest(field=field, expression=expression):
                self.host.execute('BEGIN IMMEDIATE')
                try:
                    self.host.execute('UPDATE owner_copies SET ' + field + '=' + expression + ' WHERE id=?', values + (identity.id,))
                    with self.assertRaises(InvalidLocalCopy) as caught:
                        self.mirror.raw(identity.id)
                    self.assertEqual(caught.exception.descriptor,
                        dict(request_id=identity.id, hash=identity.digest, rev=0, reason='invalid_record'))
                finally:
                    self.host.rollback()

    def test_text_and_blob_json_keep_distinct_parsing_in_utf8_and_utf16_databases(self):
        for encoding in ('UTF-8', 'UTF-16le', 'UTF-16be'):
            path = self.root / ('typed-cells-' + encoding + '.sqlite3')
            with self.subTest(encoding=encoding), closing(sqlite3.connect(str(path), isolation_level=None)) as connection:
                connection.execute("PRAGMA encoding='" + encoding + "'")
                module.initialize(connection)
                self.assertEqual(connection.execute('PRAGMA encoding').fetchone()[0], encoding)
                mirror = HostMirror(connection, threading.RLock())
                identity = Identity(dict(self.identity().row, question='Fictional \u03a9 parser question.'))
                connection.execute('BEGIN IMMEDIATE')
                mirror.stage(identity, identity.row)
                connection.commit()
                payload = dict(identity.row, state='admitting')
                annotations = dict(warnings=['Fictional \u03a9 warning.'], opened=[])
                for field, expected in (('data', payload), ('annotations', annotations)):
                    text = json.dumps(expected, ensure_ascii=False)
                    variants = (('text', text, True), ('text-bom', '\ufeff' + text, False),
                        ('text-nuls', text.encode('utf-16-le').decode('latin1'), False),
                        ('blob-bom', b'\xef\xbb\xbf' + text.encode('utf-8'), True),
                        ('blob-nuls', text.encode('utf-16-le'), True))
                    for label, value, accepted in variants:
                        with self.subTest(field=field, storage=label):
                            connection.execute('BEGIN IMMEDIATE')
                            try:
                                connection.execute('UPDATE owner_copies SET ' + field + '=? WHERE id=?', (value, identity.id))
                                if accepted:
                                    raw = mirror.raw(identity.id)
                                    self.assertEqual(raw[field], expected)
                                    self.assertEqual(set(raw), {'id', 'hash', 'created', 'expiry', 'rev',
                                                               'data', 'annotations', 'local_unknown'})
                                else:
                                    with self.assertRaises(InvalidLocalCopy):
                                        mirror.raw(identity.id)
                            finally:
                                connection.rollback()

    def test_encoding_probe_sql_failure_is_not_a_local_content_failure(self):
        identity = self.admitted()
        failure = sqlite3.OperationalError('Fictional encoding probe failure.')
        self.host.fail_sql, self.host.failure = 'PRAGMA encoding', failure
        with self.assertRaises(sqlite3.OperationalError) as caught:
            self.mirror.raw(identity.id)
        self.assertIs(caught.exception, failure)

    def test_admitting_and_direct_apply_check_hash_before_damaged_content(self):
        identity = self.admitted()
        self.assertTrue(self.mirror.admitting(identity.id, identity.digest))
        record = self.bridge.record(identity.id, identity.digest)
        with self.writer():
            self.host.execute('UPDATE owner_copies SET data=? WHERE id=?', ('{', identity.id))
        for operation in (lambda: self.mirror.admitting(identity.id, 'f' * 64),
                          lambda: self.mirror.apply_record(dict(record, hash='f' * 64), NOW)):
            with self.writer(), self.assertRaises(MirrorError) as caught:
                operation()
            self.assertNotIsInstance(caught.exception, InvalidMirrorRecord)
        with self.assertRaises(InvalidLocalCopy):
            self.mirror.admitting(identity.id, identity.digest)
        with self.writer(), self.assertRaises(InvalidLocalCopy):
            self.mirror.apply_record(record, NOW)
        self.assertEqual(self.mirror.reports(NOW), [])
        self.assertFalse(self.mirror.admitting(str(uuid.UUID(int=999)), identity.digest))

    def test_admitting_requires_both_zero_revision_and_admitting_state(self):
        identity = self.admitted()
        for rev, state in ((1, 'admitting'), (0, 'unknown')):
            with self.subTest(rev=rev, state=state), self.writer():
                self.host.execute('UPDATE owner_copies SET rev=?,data=? WHERE id=?',
                    (rev, json.dumps(dict(identity.row, state=state)), identity.id))
                self.assertFalse(self.mirror.admitting(identity.id, identity.digest))

    def test_batch_hash_isolation_does_not_decode_or_adopt_another_identity(self):
        identity = self.admitted()
        record = self.bridge.record(identity.id, identity.digest)
        with self.writer():
            self.host.execute('UPDATE owner_copies SET data=? WHERE id=?', ('{', identity.id))
        other = dict(record, hash='f' * 64, seq=1)
        self.assertEqual(self.succeeds(lambda: self.mirror.apply(dict(changes=[other], cursor=1, gap=False), NOW)), 1)
        expected = dict(request_id=identity.id, hash='f' * 64, rev=record['rev'], reason='identity_mismatch')
        self.assertEqual(self.mirror.bad_records, [expected])
        self.assertEqual(self.mirror.reports(NOW), [dict(expected, first_at=NOW, expiry=NOW + module.RETENTION)])
        self.assertEqual(self.host.execute('SELECT data,hash FROM owner_copies WHERE id=?', (identity.id,)).fetchone(),
                         ('{', identity.digest))
        with self.writer():
            self.mirror.remove(identity.id, identity.digest)
        self.mirror.apply(dict(changes=[dict(record, hash='e' * 64, seq=2)], cursor=2, gap=False), NOW)
        self.assertIsNone(self.mirror.raw(identity.id))
        self.assertEqual(len(self.mirror.reports(NOW)), 1)
        self.assertEqual(self.mirror.bad_records, [])

    def test_local_copy_damage_is_reported_with_cursor_and_healthy_copy_commits(self):
        broken, healthy = self.admitted(), self.admitted()
        with self.writer():
            self.host.execute('UPDATE owner_copies SET annotations=? WHERE id=?', ('[]', broken.id))
        row = healthy.row; row.update(state='answered', reply='Fictional healthy answer.')
        self.bridge.save(healthy.id, healthy.digest, row)
        self.succeeds(lambda: self.mirror.refresh(self.bridge, NOW))
        expected = dict(request_id=broken.id, hash=broken.digest, rev=0, reason='invalid_record')
        self.assertEqual(self.mirror.bad_records, [expected])
        self.assertEqual(self.mirror.reports(NOW), [dict(expected, first_at=NOW, expiry=NOW + module.RETENTION)])
        self.assertEqual(self.mirror.copy(healthy.id)['reply'], 'Fictional healthy answer.')
        self.assertEqual(self.host.execute('SELECT cursor FROM owner_mirror_cursor').fetchone()[0], 3)
        with self.assertRaises(InvalidLocalCopy):
            self.mirror.copy(broken.id)

    def test_report_reason_codes_are_the_exact_finite_set(self):
        self.assertEqual(module.REPORT_REASONS, frozenset({'invalid_record', 'identity_mismatch'}))
        self.assertIs(type(module.REPORT_REASONS), frozenset)

    def test_report_with_text_expiry_is_removed_by_the_next_prune(self):
        descriptor = self.descriptor()
        with self.writer():
            self.mirror.report(descriptor, NOW)
            self.host.execute('UPDATE owner_mirror_reports SET expiry=?', ('untrusted',))
        with self.assertRaises(MirrorError):
            self.mirror.reports(NOW)
        before = self.host.total_changes
        with self.writer():
            proof = OrdinaryChanges()
            self.mirror._prune_reports(NOW, proof)
            self.assertEqual(proof.changes, 1)
        self.assertEqual(self.host.total_changes, before + 1)
        self.assertEqual(self.mirror.reports(NOW), [])
        self.assertFalse(self.host.in_transaction)

    def test_upkeep_logs_and_saves_bound_failure_evidence_in_its_own_writer(self):
        identity = self.admitted()
        bad = InvalidMirrorRecord(dict(request_id=identity.id, hash=identity.digest, rev=1))
        with patch.object(self.bridge, 'changes', side_effect=bad):
            with self.assertLogs('officer_owner_mirror', level='WARNING') as lines:
                self.assertIsNone(self.mirror.upkeep(self.bridge, NOW))
        self.assertEqual(lines.output, ['WARNING:officer_owner_mirror:Owner mirror refresh failed.'])
        self.assertFalse(self.host.in_transaction)
        self.assertEqual(self.observer('SELECT id,hash,rev,reason FROM owner_mirror_reports'),
                         [(identity.id, identity.digest, 1, 'invalid_record')])
        self.assertEqual(self.observer('SELECT cursor FROM owner_mirror_cursor'), [(0,)])

    def test_upkeep_report_failure_is_contained_and_releases_the_writer(self):
        identity = self.admitted()
        bad = InvalidMirrorRecord(dict(request_id=identity.id, hash=identity.digest, rev=1))
        self.host.fail_sql = 'INSERT OR IGNORE INTO owner_mirror_reports'
        self.host.failure = sqlite3.OperationalError('Fictional private database information.')
        with patch.object(self.bridge, 'changes', side_effect=bad):
            with self.assertLogs('officer_owner_mirror', level='WARNING') as lines:
                self.assertIsNone(self.mirror.upkeep(self.bridge, NOW))
        self.assertEqual(lines.output, [
            'WARNING:officer_owner_mirror:Owner mirror refresh failed.',
            'WARNING:officer_owner_mirror:Owner mirror refresh report could not be saved.',
        ])
        self.assertFalse(self.host.in_transaction)
        self.assertEqual(self.observer('SELECT cursor FROM owner_mirror_cursor'), [(0,)])
        self.assertEqual(self.observer('SELECT id FROM owner_mirror_reports'), [])
        self.assertEqual(self.mirror.upkeep(self.bridge, NOW + 1), 1)

    def test_report_requires_exact_descriptor_finite_time_and_caller_transaction(self):
        descriptor = self.descriptor()
        with self.assertRaises(MirrorError):
            self.mirror.report(descriptor, NOW)
        variants = [dict(descriptor, rev=True), dict(descriptor, rev=-1), dict(descriptor, rev=2 ** 63),
            dict(descriptor, reason=[]), dict(descriptor, reason='untrusted'), dict(descriptor, hash='invalid'),
            dict(descriptor, request_id=None), dict(descriptor, extra='untrusted')]
        missing = dict(descriptor); missing.pop('reason'); variants.append(missing)
        for damaged in variants:
            with self.subTest(fields=tuple(damaged)), self.writer():
                before = self.host.total_changes
                with self.assertRaises(MirrorError):
                    self.mirror.report(damaged, NOW)
                self.assertEqual(self.host.total_changes, before)
        for now in (True, None, float('nan'), float('inf'), 'invalid', 10 ** 10000):
            with self.subTest(time_type=type(now).__name__), self.writer():
                with self.assertRaises(MirrorError):
                    self.mirror.report(descriptor, now)
                with self.assertRaises(MirrorError):
                    self.mirror.reports(now)
        self.assertEqual(self.mirror.reports(NOW), [])

    def test_report_survives_reopen_repeats_do_not_refresh_and_expiry_is_read_only(self):
        descriptor = self.descriptor()
        with self.writer():
            self.mirror.report(descriptor, NOW)
        with closing(sqlite3.connect(str(self.host_path))) as reopened:
            fresh = HostMirror(reopened, threading.RLock())
            self.assertEqual(fresh.reports(NOW), [dict(descriptor, first_at=NOW, expiry=NOW + 86400)])
        with self.writer():
            self.mirror.report(descriptor, NOW + 10)
        retained = self.mirror.reports(NOW + 86399)
        self.assertEqual(retained, [dict(descriptor, first_at=NOW, expiry=NOW + 86400)])
        retained[0]['reason'] = 'changed'
        before = self.host.total_changes
        self.assertEqual(self.mirror.reports(NOW + 86400), [])
        self.assertEqual(self.host.total_changes, before)
        self.assertFalse(self.host.in_transaction)
        self.mirror.apply(dict(changes=[], cursor=0, gap=False), NOW + 86400)
        self.assertEqual(self.host.execute('SELECT COUNT(*) FROM owner_mirror_reports').fetchone()[0], 0)
        with self.writer():
            self.mirror.report(descriptor, NOW + 86400)
        self.assertEqual(self.mirror.reports(NOW + 86400)[0]['first_at'], NOW + 86400)

    def test_report_cap_is_256_and_evicts_oldest_with_a_deterministic_tie_order(self):
        for distinct in (False, True):
            with self.subTest(distinct=distinct), self.writer():
                self.host.execute('DELETE FROM owner_mirror_reports')
                for number in range(1, 258):
                    self.mirror.report(self.descriptor(number), NOW - 1 if distinct and number == 257 else NOW)
                kept = [row['request_id'] for row in self.mirror.reports(NOW)]
                expected = range(1, 257) if distinct else range(2, 258)
                self.assertEqual(kept, [str(uuid.UUID(int=number)) for number in expected])
                self.assertEqual(len(kept), 256)

    def test_every_report_write_is_counted_and_seen_only_at_the_callers_commit(self):
        identity = self.admitted(); copy_before = self.mirror.raw(identity.id)
        values = []
        for number in range(1, 258):
            descriptor = self.descriptor(number)
            first = NOW - 86400 if number == 1 else NOW
            values.append((descriptor['request_id'], descriptor['hash'], 0, 'invalid_record', first, first + 86400))
        with self.writer():
            self.host.executemany('INSERT INTO owner_mirror_reports VALUES (?,?,?,?,?,?)', values)
        descriptor = self.descriptor(999)
        with self.writer():
            proof, before = OrdinaryChanges(), self.host.total_changes
            self.mirror.report(descriptor, NOW, proof)
            self.assertEqual(proof.changes, 3)
            self.assertEqual(proof.changes, self.host.total_changes - before)
            self.assertEqual(self.observer('SELECT COUNT(*) FROM owner_mirror_reports'), [(257,)])
            self.assertEqual(self.observer('SELECT 1 FROM owner_mirror_reports WHERE id=?', (descriptor['request_id'],)), [])
        self.assertEqual(self.observer('SELECT COUNT(*) FROM owner_mirror_reports'), [(256,)])
        self.assertEqual(self.observer('SELECT 1 FROM owner_mirror_reports WHERE id=?', (descriptor['request_id'],)), [(1,)])
        self.assertEqual(self.mirror.raw(identity.id), copy_before)
        self.assertEqual(self.bridge.lookup(identity.id, identity.digest)['outcome'], 'accepted')
        self.assertEqual(self.host.execute('SELECT cursor FROM owner_mirror_cursor').fetchone()[0], 0)
        with self.assertRaisesRegex(RuntimeError, 'Fictional caller rollback'):
            with self.writer():
                self.mirror.report(self.descriptor(1000), NOW)
                raise RuntimeError('Fictional caller rollback')
        self.assertEqual(self.observer('SELECT 1 FROM owner_mirror_reports WHERE id=?', (str(uuid.UUID(int=1000)),)), [])

    def test_sql_failure_rolls_back_reports_copies_cursor_and_unpublished_bad_records(self):
        broken, healthy = self.admitted(), self.admitted()
        before = [self.mirror.raw(identity.id) for identity in (broken, healthy)]
        damaged = broken.row; damaged['delivery_warning'] = None
        with self.delivery:
            self.delivery.execute('UPDATE requests SET data=? WHERE id=?', (json.dumps(damaged), broken.id))
        row = healthy.row; row.update(state='answered', reply='Fictional healthy answer.')
        self.bridge.save(healthy.id, healthy.digest, row)
        failure = sqlite3.OperationalError('Fictional cursor failure.')
        self.host.fail_sql, self.host.failure = 'UPDATE owner_mirror_cursor', failure
        with self.assertRaises(sqlite3.OperationalError) as caught:
            self.mirror.refresh(self.bridge, NOW)
        self.assertIs(caught.exception, failure)
        self.assertEqual([self.mirror.raw(identity.id) for identity in (broken, healthy)], before)
        self.assertEqual(self.observer('SELECT COUNT(*) FROM owner_mirror_reports'), [(0,)])
        self.assertEqual(self.mirror.bad_records, [])
        self.assertEqual(self.host.execute('SELECT cursor FROM owner_mirror_cursor').fetchone()[0], 0)
        self.mirror.refresh(self.bridge, NOW)
        self.assertEqual(len(self.mirror.reports(NOW)), 1)

    def test_report_statement_failures_propagate_and_do_not_commit_partial_diagnostics(self):
        for sql in ('DELETE FROM owner_mirror_reports WHERE expiry', 'INSERT OR IGNORE INTO owner_mirror_reports',
                    'DELETE FROM owner_mirror_reports WHERE rowid'):
            failure = sqlite3.OperationalError('Fictional report write failure.')
            self.host.fail_sql, self.host.failure = sql, failure
            with self.subTest(sql=sql):
                with self.assertRaises(sqlite3.OperationalError) as caught:
                    with self.writer():
                        self.mirror.report(self.descriptor(), NOW)
                self.assertIs(caught.exception, failure)
                self.assertEqual(self.mirror.reports(NOW), [])
                self.assertFalse(self.host.in_transaction)

    def test_report_reader_validates_stored_rows_and_the_bound_without_writing(self):
        descriptor = self.descriptor()
        with self.writer():
            self.mirror.report(descriptor, NOW)
        before = self.host.total_changes; statements = []
        self.host.set_trace_callback(statements.append)
        try:
            self.assertEqual(len(self.mirror.reports(NOW)), 1)
        finally:
            self.host.set_trace_callback(None)
        self.assertEqual(self.host.total_changes, before)
        self.assertTrue(all(sql.startswith('SELECT ') for sql in statements), statements)
        for column, value in (('rev', -1), ('hash', 'invalid'), ('reason', 'untrusted'),
                              ('first_at', 'untrusted'), ('expiry', NOW + 86399), ('expiry', 'untrusted')):
            with self.subTest(column=column):
                self.host.execute('BEGIN IMMEDIATE')
                try:
                    self.host.execute('UPDATE owner_mirror_reports SET ' + column + '=?', (value,))
                    with self.assertRaises(MirrorError):
                        self.mirror.reports(NOW)
                finally:
                    self.host.rollback()
        with self.writer():
            self.host.execute('DELETE FROM owner_mirror_reports')
            self.host.executemany('INSERT INTO owner_mirror_reports VALUES (?,?,?,?,?,?)',
                [(str(uuid.UUID(int=n)), format(n, '064x'), 0, 'invalid_record', NOW, NOW + 86400) for n in range(1, 258)])
        with self.assertRaises(MirrorError):
            self.mirror.reports(NOW)


if __name__ == '__main__':
    unittest.main()
