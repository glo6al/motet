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
            self.assertEqual(digest_d(db), (hashlib.sha256(expected).hexdigest(), 3, 3))
            db.text_factory = bytes
            self.assertEqual(digest_d(db), (hashlib.sha256(expected).hexdigest(), 3, 3))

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
            self.assertEqual(digest_d(db), (hashlib.sha256(stream).hexdigest(), 1, 2))
            db.execute('UPDATE "fictional "" table" SET _rowid_=13 WHERE _rowid_=12')
            self.assertNotEqual(digest_d(db)[0], hashlib.sha256(stream).hexdigest())

    def test_large_cells_are_returned_in_bounded_slices_and_hash_every_byte(self):
        declaration = 'CREATE TABLE long_values(text_value TEXT, blob_value BLOB)'
        text = b'\xff\x00' * 18000 + b'end'
        blob = bytes(range(256)) * 257
        with closing(sqlite3.connect(':memory:')) as db:
            db.execute(declaration)
            db.execute('INSERT INTO long_values(rowid,text_value,blob_value) VALUES(19,CAST(? AS TEXT),?)',
                       (text, blob))
            seen = []

            def bounded(cursor, values):
                sizes = [len(value) for value in values if isinstance(value, bytes)]
                self.assertTrue(all(size <= 16384 for size in sizes))
                seen.extend(sizes)
                return values

            db.row_factory = bounded
            stream = (schema('table', 'long_values', 'long_values', declaration)
                      + table('long_values', 2)
                      + row(19, b'\x03' + framed(text), b'\x04' + framed(blob)))
            first = digest_d(db)
            self.assertEqual(first, (hashlib.sha256(stream).hexdigest(), 1, 1))
            self.assertGreaterEqual(seen.count(16384), 6)
            db.execute('UPDATE long_values SET blob_value=?', (blob[:-1] + b'!',))
            self.assertNotEqual(digest_d(db)[0], first[0])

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
