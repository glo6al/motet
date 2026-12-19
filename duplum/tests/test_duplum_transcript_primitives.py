"""Transcript primitive cases, independent of the Motet host."""
import io
import sqlite3
import unittest
import uuid
from duplum import codex_transcript as c

class FilenameTests(unittest.TestCase):
    def test_rollout_instance_suffix_is_not_the_thread_identity(self):
        thread, instance = str(uuid.uuid4()), str(uuid.uuid4())
        self.assertEqual(c.filename_id('rollout-' + thread + '.jsonl'), thread)
        self.assertEqual(c.filename_id('rollout-' + thread + '_' + instance + '.jsonl'), thread)
        self.assertIsNone(c.filename_id('not-a-native-rollout.jsonl'))

    def test_native_output_metadata_is_supported_only_on_output(self):
        part = dict(type='output_text', text='Fictional answer.', annotations=[], logprobs=None)
        self.assertEqual(c.pure_text([part], 'assistant'), 'Fictional answer.')
        self.assertIsNone(c.pure_text([dict(part, type='input_text')], 'user'))
        self.assertEqual(c.pure_text([dict(type='input_text', text='Fictional instruction.')], 'developer'), 'Fictional instruction.')
        self.assertIsNone(c.pure_text([dict(part, image_url='fictional')], 'assistant'))
        self.assertIsNone(c.pure_text([dict(part, annotations='malformed')], 'assistant'))



class ReadThroughTests(unittest.TestCase):
    class Counted(io.BytesIO):
        taken = 0
        def readline(self, size=-1):
            line = super().readline(size)
            self.taken += len(line)
            return line

    def read(self, raw, budget, limit):
        source = self.Counted(raw)
        data = source.read(budget)
        return c.read_through(source, data, limit), source.taken

    def test_completes_a_final_record_within_the_limit(self):
        raw = b'{"a":1}\n' + b'{"b":"' + b'x' * 50 + b'"}\n{"c":2}\n'
        data, taken = self.read(raw, 12, 100)
        self.assertEqual(data, raw[:raw.index(b'\n', 12) + 1])
        self.assertLessEqual(taken, 101)

    def test_record_longer_than_the_limit_stays_incomplete_and_bounded(self):
        raw = b'{"a":1}\n' + b'x' * 10_000 + b'\n'
        data, taken = self.read(raw, 20, 100)
        self.assertFalse(data.endswith(b'\n'))
        self.assertEqual(len(data) - data.rfind(b'\n') - 1, 101)
        self.assertLessEqual(taken, 101)
        data, taken = self.read(raw, 500, 100)
        self.assertEqual((len(data), taken), (500, 0))

    def test_complete_or_empty_reads_are_unchanged(self):
        self.assertEqual(self.read(b'{"a":1}\n{"b":2}\n', 8, 100), (b'{"a":1}\n', 0))
        self.assertEqual(self.read(b'', 8, 100), (b'', 0))
        self.assertEqual(self.read(b'{"a":', 8, 100), (b'{"a":', 0))



class IndexErrorTests(unittest.TestCase):
    @unittest.skipUnless(hasattr(sqlite3, 'SQLITE_LOCKED'), 'SQLite exception codes require Python 3.11')
    def test_index_lock_codes_take_precedence_over_messages(self):
        error = sqlite3.OperationalError('Fictional SQLite diagnostic')
        for code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED | 0x100):
            error.sqlite_errorcode = code
            self.assertTrue(c._sqlite_index_locked(error))
        error = sqlite3.OperationalError('database is locked')
        error.sqlite_errorcode = sqlite3.SQLITE_CORRUPT
        self.assertFalse(c._sqlite_index_locked(error))

    def test_index_lock_diagnostics_on_older_python_are_exact(self):
        self.assertTrue(c._sqlite_index_locked(sqlite3.OperationalError('database is locked')))
        self.assertTrue(c._sqlite_index_locked(sqlite3.OperationalError('database table is locked: threads')))
        self.assertFalse(c._sqlite_index_locked(sqlite3.OperationalError('Fictional database is locked label')))
        self.assertFalse(c._sqlite_index_locked(sqlite3.DatabaseError('database is locked')))



if __name__ == '__main__':
    unittest.main()
