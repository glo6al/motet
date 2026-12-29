"""Storage invariants for the dormant Claude attachment relay."""
import ast
from pathlib import Path
import re
import sqlite3
from types import SimpleNamespace
import unittest

from duplum import claude_attachment_records as attachment


def receipt_body_readers(source):
    """Find body projections in literal receipt queries in the records class."""
    records = next(node for node in ast.parse(source).body
                   if isinstance(node, ast.ClassDef) and node.name == 'RelayRecords')
    readers = set()
    for method in records.body:
        for node in ast.walk(method):
            if isinstance(node, ast.JoinedStr):
                sql = ''.join(value.value if isinstance(value, ast.Constant) else ast.unparse(value.value)
                              for value in node.values)
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                sql = node.value
            else:
                continue
            if not re.search(r'\b(?:RECEIPTS|claude_attachment_receipts)\b', sql, re.I):
                continue
            for projection in re.findall(r'\b(?:SELECT|RETURNING)\b(.*?)(?:\bFROM\b|$)', sql, re.I | re.S):
                columns = re.sub(r'\bcount\s*\(\s*\*\s*\)', '', projection, flags=re.I)
                if re.search(r'\bbody\b|\*', columns, re.I):
                    readers.add(method.name)
    return readers


class AttachmentRecordsTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.records = attachment.RelayRecords(self.db)
        self.records.schema(create=True)

    def test_sole_receipt_body_projection_and_source_guard(self):
        source = Path(attachment.__file__).read_text(encoding='utf-8')
        self.assertEqual(receipt_body_readers(source), {'receipt_page'})
        original = '    def move_blocked(self, chat):\n'
        statements = ('SELECT body FROM {RECEIPTS}', 'SELECT r.* FROM {RECEIPTS} AS r',
                      'SELECT "body" FROM {RECEIPTS}', 'UPDATE {RECEIPTS} SET body=body RETURNING body')
        for sql in statements:
            with self.subTest(sql=sql):
                planted = original + f"        self.db.execute(f'{sql}')\n"
                self.assertEqual(receipt_body_readers(source.replace(original, planted, 1)),
                                 {'receipt_page', 'move_blocked'})

    def test_one_live_ask_per_request_and_exact_owner_scoped_lookup(self):
        self.records.insert_offer(dict(request_id='request', owner='first', start='start', chat='chat'), 80000)
        self.records.ask('call', 'request', 'chat', 40, {})
        with self.assertRaises(sqlite3.IntegrityError):
            self.records.ask('second-call', 'request', 'chat', 42, {})
        self.assertTrue(self.records.pending('request'))
        self.assertTrue(self.records.pending('request', 'call', owner='first'))
        self.assertFalse(self.records.pending('request', 'other', owner='first'))
        self.assertFalse(self.records.pending('request', 'call', owner='other'))
        self.records.refuse('call', 'request')
        self.assertFalse(self.records.pending('request', 'call'))

    def test_clear_counts_only_this_owner_and_does_not_extend_retirement_on_retry(self):
        for owner in ('first', 'second'):
            self.records.insert_offer(dict(request_id=owner, owner=owner, start='start', chat=owner), 1800000)
            self.records.ask(owner, owner, owner, 1500, {})
        self.assertEqual(self.records.clear('first', ['start'], 100), (1, 1, 1))
        self.assertEqual(self.records.clear('first', ['start'], 600), (0, 0, 0))
        self.assertFalse(self.records.pending('first'))
        self.assertTrue(self.records.pending('second'))
        self.records.upkeep(999.999)
        self.assertTrue(self.records.retired('first', 'start'))
        self.assertFalse(self.records.retired('second', 'start'))
        self.records.upkeep(1000.001)
        self.assertFalse(self.records.retired('first', 'start'))

    def test_offer_storage_and_upkeep_use_integer_milliseconds(self):
        offer = dict(request_id='request', owner='owner', start='start', chat='chat',
                     created_ms=124003, expires_ms=1024003)
        self.records.insert_offer(offer, offer['expires_ms'])
        self.records.ask('call', 'request', 'chat', 1050, {})
        self.assertEqual(self.db.execute(f'SELECT expires_ms,typeof(expires_ms) FROM {attachment.OFFERS}').fetchall(),
                         [(1024003, 'integer')])
        self.records.upkeep(1024.0029)
        self.assertEqual(self.records.offer('request', 'request'), (offer, 0))
        self.assertTrue(self.records.pending('request'))
        self.records.upkeep(1024.003)
        self.assertEqual(self.records.offer('request', 'request'), (None, 0))
        self.assertFalse(self.records.pending('request'))

    def handout(self, request, chat):
        offer = SimpleNamespace(request_id=request, owner='owner', chat=chat, enrollment='enrollment',
                                admission_digest='digest')
        self.records.handout(offer, request + '-call', request + '-attempt', {}, 10)

    def test_sql_unique_index_refuses_second_unreleased_hold(self):
        self.handout('first', 'chat')
        with self.assertRaises(sqlite3.IntegrityError):
            self.handout('second', 'chat')
        first = self.records.hold('first')
        self.records.store_receipt(first, 'a' * 64, b'{}', 20)
        self.handout('second', 'chat')
        self.assertEqual(self.records.hold('second')['state'], 'handed_out')

    def test_unrecorded_cursor_survives_pruning_the_last_hold(self):
        self.handout('first', 'chat')
        (after, first_id), = self.records.unrecorded('owner', 0, 1)
        self.assertEqual(first_id, 'first')
        first = self.records.hold('first')
        self.records.store_receipt(first, 'a' * 64, b'{}', 20)
        self.records.recorded('first', 'recorded', None, 25)
        self.records.decide_receipt('first', 'a' * 64, 'first', 'witness', 30)
        self.records.compact(86430)
        self.assertTrue(self.records.prune('owner', 'first'))
        self.handout('second', 'chat')
        page = self.records.unrecorded('owner', after, 1)
        self.assertEqual(len(page), 1)
        (next_after, second_id), = page
        self.assertGreater(next_after, after)
        self.assertEqual(second_id, 'second')
