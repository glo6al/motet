"""Byte-format and streaming proofs for the dormant one-file move digest."""
from contextlib import closing
import hashlib
import sqlite3
import unittest

from duplum.move_digest import digest_d


def framed(value):
    if isinstance(value, str):
        value = value.encode('utf-8')
    return len(value).to_bytes(8, 'big') + value


def schema(kind, name, table, sql):
    return b'\x30' + b''.join(b'\x00' if part is None else b'\x03' + framed(part)
                              for part in (kind, name, table, sql))


def table(name, columns):
    return b'\x20\x03' + framed(name) + columns.to_bytes(8, 'big')


def integer(value):
    return b'\x01' + value.to_bytes(8, 'big', signed=True)


def row(rowid, *values):
    return b'\x10' + integer(rowid) + b''.join(values)


class MoveDigestTests(unittest.TestCase):
    def test_exact_stream_includes_every_type_rowid_and_catalogue_object(self):
        alpha = 'CREATE TABLE alpha(label TEXT UNIQUE, number, missing, fraction, payload)'
        omega = 'CREATE TABLE omega(id INTEGER PRIMARY KEY AUTOINCREMENT)'
        index = 'CREATE INDEX alpha_number ON alpha(number)'
        trigger = 'CREATE TRIGGER alpha_deleted AFTER DELETE ON alpha BEGIN SELECT OLD.number; END'
        with closing(sqlite3.connect(':memory:')) as db:
            for declaration in (omega, alpha, trigger, index):
                db.execute(declaration)
            db.execute("INSERT INTO alpha VALUES (CAST(X'66FF006F' AS TEXT), -9223372036854775808, NULL, ?, X'00FF')",
                       (1 / 3,))
            db.execute('UPDATE alpha SET rowid=-13')
            db.execute('INSERT INTO omega VALUES (7)')

            expected = b''.join((
                schema('index', 'alpha_number', 'alpha', index),
                # SQLite stores NULL for the implicit index's SQL.
                schema('index', 'sqlite_autoindex_alpha_1', 'alpha', None),
                schema('table', 'alpha', 'alpha', alpha),
                schema('table', 'omega', 'omega', omega),
                schema('table', 'sqlite_sequence', 'sqlite_sequence', 'CREATE TABLE sqlite_sequence(name,seq)'),
                schema('trigger', 'alpha_deleted', 'alpha', trigger),
                table('alpha', 5),
                row(-13, b'\x03' + framed(b'f\xff\x00o'), integer(-9223372036854775808),
                    b'\x00', bytes.fromhex('023fd5555555555555'), b'\x04' + framed(b'\x00\xff')),
                table('omega', 1), row(7, integer(7)),
                table('sqlite_sequence', 2), row(1, b'\x03' + framed('omega'), integer(7)),
            ))
            expected_digest = hashlib.sha256(expected).hexdigest()
            self.assertEqual(expected_digest, '794c65c9973b872942ede917cdc7b8c57b21edcc00728efe5bfc9bf97aa1de14')
            self.assertEqual(digest_d(db), (expected_digest, 3, 3))
            db.text_factory = bytes
            self.assertEqual(digest_d(db), (expected_digest, 3, 3))

    def test_omits_only_marker_state_and_includes_empty_table_and_sequence(self):
        with closing(sqlite3.connect(':memory:')) as db:
            db.executescript("""
                CREATE TABLE duplum_meta(id INTEGER PRIMARY KEY, version, origin, min_reader, state);
                INSERT INTO duplum_meta VALUES(1, 1, 12, 1, 'prepared');
                CREATE TABLE another(id INTEGER PRIMARY KEY AUTOINCREMENT);
                INSERT INTO another DEFAULT VALUES;
                DELETE FROM another;
                CREATE TEMP TABLE duplum_meta(state);
                INSERT INTO temp.duplum_meta VALUES ('fictional distraction');
            """)
            original = digest_d(db)
            self.assertEqual(original[0], '21c85b95f477e0ab62b488bce44a005593b7e1f45028fdd7446ffb7dc409c8f4')
            self.assertEqual(original[1:], (3, 2))
            db.execute("UPDATE main.duplum_meta SET state='split'")
            self.assertEqual(digest_d(db), original)
            changes = (
                'UPDATE main.duplum_meta SET min_reader=2',
                'UPDATE main.sqlite_sequence SET seq=2',
                'CREATE TABLE empty(value TEXT)',
                'CREATE UNIQUE INDEX another_test ON another(id)',
                'CREATE TRIGGER another_test_insert AFTER INSERT ON another BEGIN SELECT NEW.id; END',
            )
            for sql in changes:
                with self.subTest(sql=sql):
                    db.execute('SAVEPOINT changed_digest')
                    db.execute(sql)
                    self.assertNotEqual(digest_d(db)[0], original[0])
                    db.execute('ROLLBACK TO changed_digest')
                    db.execute('RELEASE changed_digest')

    def test_rowid_is_physical_and_orders_rows_even_if_the_name_is_shadowed(self):
        declaration = 'CREATE TABLE "fictional "" table"(rowid TEXT, body TEXT)'
        with closing(sqlite3.connect(':memory:')) as db:
            db.execute(declaration)
            db.execute("""INSERT INTO "fictional "" table"(_rowid_,rowid,body)
                       VALUES (12,'name','twelve'),(-3,'name','minus three')""")
            name = 'fictional " table'
            stream = b''.join((
                schema('table', name, name, declaration), table(name, 2),
                row(-3, b'\x03' + framed('name'), b'\x03' + framed('minus three')),
                row(12, b'\x03' + framed('name'), b'\x03' + framed('twelve')),
            ))
            expected_digest = hashlib.sha256(stream).hexdigest()
            self.assertEqual(expected_digest, '0d449da3e2a6b07051f687ca22293e00dbb9fabe7ea6544cbe0757859a5439fd')
            self.assertEqual(digest_d(db), (expected_digest, 1, 2))
            db.execute('UPDATE "fictional "" table" SET _rowid_=13 WHERE _rowid_=12')
            self.assertNotEqual(digest_d(db)[0], expected_digest)

    def test_text_keeps_invalid_utf8_nul_and_both_unicode_forms(self):
        declaration = 'CREATE TABLE raw_values(value TEXT)'
        values = [b'\xff', b'a\x00b', 'é'.encode('utf-8'), 'e\u0301'.encode('utf-8')]
        with closing(sqlite3.connect(':memory:')) as db:
            db.execute(declaration)
            db.executemany('INSERT INTO raw_values VALUES(CAST(? AS TEXT))', ((value,) for value in values))
            stream = schema('table', 'raw_values', 'raw_values', declaration) + table('raw_values', 1)
            stream += b''.join(row(ident, b'\x03' + framed(value)) for ident, value in enumerate(values, 1))
            self.assertEqual(digest_d(db), (hashlib.sha256(stream).hexdigest(), 1, len(values)))

    def test_large_cells_are_each_read_once_and_hash_every_byte(self):
        declaration = 'CREATE TABLE long_values(value)'
        # Start with a modest cell above the former slice size so the regression
        # fails quickly even when the original slice reader is restored.
        for size, kind, tag in ((48 * 1024, 'BLOB', b'\x04'), (32 * 1024 * 1024, 'BLOB', b'\x04'),
                                (32 * 1024 * 1024, 'TEXT', b'\x03')):
            payload = b'\xff\x00' * (size // 2)
            with closing(sqlite3.connect(':memory:')) as db:
                db.execute(declaration)
                db.execute(f'INSERT INTO long_values(rowid,value) VALUES(19,CAST(? AS {kind}))', (payload,))
                statements = []
                db.set_trace_callback(statements.append)
                result = digest_d(db)
                reads = [statement for statement in statements if 'FROM main."long_values"' in statement]
                self.assertEqual(len(reads), 2, f'number of reads for {size}-byte {kind}')
                self.assertEqual(sum('LIMIT 0' in statement for statement in reads), 1)

                prefix = schema('table', 'long_values', 'long_values', declaration) + table('long_values', 1)
                reference = hashlib.sha256(prefix + row(19, tag, len(payload).to_bytes(8, 'big')))
                reference.update(payload)
                self.assertEqual(result, (reference.hexdigest(), 1, 1))

    def test_non_utf8_file_is_refused_before_reading_rows(self):
        with closing(sqlite3.connect(':memory:')) as db:
            db.execute("PRAGMA encoding='UTF-16le'")
            db.execute('CREATE TABLE fiction(data)')
            changes = db.total_changes
            with self.assertRaisesRegex(ValueError, 'requires UTF-8'):
                digest_d(db)
            self.assertEqual(db.total_changes, changes)


if __name__ == '__main__':
    unittest.main()
