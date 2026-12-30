"""Preparing ownership census for host IDs; no permission to write is granted.

The existing finite SQL collector follows literals, ordinary local aliases,
f-strings and constant format spellings. This check scans src recursively and
records candidate SQL spellings and exact named writer calls by original owner.
It does not resolve arbitrary runtime SQL or arbitrary object/helper aliases;
the delivery census and real-path transaction tests remain separate contracts.
Positions are ordinal within an owner/operation, never physical source lines.
"""
import collections
from functools import lru_cache
import hashlib
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'duplum/tests'))
from test_split_persistence_census import _identifier, _lexical_facts, DML

TABLES = frozenset({'requests', 'controls', 'expired_controls', 'asks', 'request_fulfillments'})
NAMED = frozenset({'replace_request', 'replace_changed_request', 'write_payload'})
REGISTRY = {
    ('src/attachments_owner_guards.py', 'OwnerAttachmentGuard.write_payload', 'DELETE requests', 1): 'attachment exact',
    ('src/attachments_owner_guards.py', 'OwnerAttachmentGuard.write_payload', 'INSERT requests', 1): 'attachment exact',
    ('src/attachments_owner_guards.py', 'OwnerAttachmentGuard.write_payload', 'UPDATE requests', 1): 'attachment exact',
    ('src/attachments_owner_transport.py', 'OwnerAttachmentLedger._admit_reserved', 'CALL self.guard.write_payload', 1): 'attachment exact',
    ('src/attachments_owner_transport.py', 'OwnerAttachmentLedger._admit_reserved', 'INSERT requests', 1): 'attachment exact',
    ('src/attachments_owner_transport.py', 'OwnerAttachmentLedger._write', 'CALL self.guard.write_payload', 1): 'attachment exact',
    ('src/attachments_owner_transport.py', 'OwnerAttachmentLedger._write', 'UPDATE requests', 1): 'attachment exact',
    ('src/attachments_owner_transport.py', 'OwnerAttachmentLedger.prune_payload', 'CALL self.guard.write_payload', 1): 'attachment exact',
    ('src/attachments_owner_transport.py', 'OwnerAttachmentLedger.prune_payload', 'DELETE requests', 1): 'attachment exact',
    ('src/officer_messaging.py', 'MessagingStore.__init__', 'UPDATE controls', 1): 'later: startup8',
    ('src/officer_messaging.py', 'MessagingStore._prune_rows', 'DELETE request_fulfillments', 1): 'retention exact',
    ('src/officer_messaging.py', 'MessagingStore._prune_rows', 'DELETE requests', 1): 'retention exact',
    ('src/officer_messaging.py', 'MessagingStore._prune_rows', 'DELETE requests', 2): 'retention exact',
    ('src/officer_messaging.py', 'MessagingStore._prune_split_host.cleanup', 'DELETE request_fulfillments', 1): 'retention exact',
    ('src/officer_messaging.py', 'MessagingStore._prune_split_host.cleanup', 'DELETE requests', 1): 'retention exact',
    ('src/officer_messaging.py', 'MessagingStore._reconcile_fulfillments', 'INSERT request_fulfillments', 1): '5c1 existing delivery',
    ('src/officer_messaging.py', 'MessagingStore._reconcile_fulfillments', 'INSERT request_fulfillments', 2): '5c1 existing delivery',
    ('src/officer_messaging.py', 'MessagingStore._reconcile_fulfillments', 'INSERT request_fulfillments', 3): '5c1 existing delivery',
    ('src/officer_messaging.py', 'MessagingStore._write_request', 'CALL DeliveryRecords._borrowed().replace_changed_request', 1): 'shared delivery only',
    ('src/officer_messaging.py', 'MessagingStore._write_request', 'CALL DeliveryRecords._borrowed().replace_request', 1): 'shared delivery only',
    ('src/officer_messaging.py', 'MessagingStore.claim_ask', 'DELETE asks', 1): 'qualified: 5c1 non-reserving ask; retained replay first',
    ('src/officer_messaging.py', 'MessagingStore.claim_ask', 'INSERT asks', 1): 'qualified: 5c1 non-reserving ask; retained replay first',
    ('src/officer_messaging.py', 'MessagingStore.decide_ask', 'UPDATE asks', 1): 'retained ask decision',
    ('src/officer_messaging.py', 'MessagingStore.end_chain', 'UPDATE asks', 1): 'later: 5c3',
    ('src/officer_messaging.py', 'MessagingStore.submit_control', 'DELETE asks', 1): 'retained control and retention',
    ('src/officer_messaging.py', 'MessagingStore.submit_control', 'DELETE controls', 1): 'retained control and retention',
    ('src/officer_messaging.py', 'MessagingStore.submit_control', 'INSERT controls', 1): '5c1 control admission',
    ('src/officer_messaging.py', 'MessagingStore.submit_control', 'INSERT controls', 2): '5c1 control admission',
    ('src/officer_messaging.py', 'MessagingStore.submit_control', 'INSERT expired_controls', 1): 'retained control and retention',
    ('src/officer_messaging.py', 'MessagingStore.submit_control', 'UPDATE controls', 1): 'retained control and retention',
    ('src/officer_messaging.py', '_Requests.put', 'CALL DeliveryRecords._borrowed().replace_request', 1): 'shared delivery only',
    ('src/officer_owner_admission.py', 'HostAdmissions._record_unsent', 'UPDATE asks', 1): 'later: 5c2/5c3',
    ('src/officer_owner_admission.py', 'HostAdmissions._record_unsent', 'UPDATE asks', 2): 'later: 5c2/5c3',
    ('src/officer_owner_admission.py', 'HostAdmissions._restore', 'UPDATE asks', 1): 'later: 5c2/5c3',
    ('src/officer_owner_admission.py', 'HostAdmissions._restore', 'UPDATE asks', 2): 'later: 5c2/5c3',
    ('src/officer_owner_admission.py', 'HostAdmissions._stage', 'UPDATE asks', 1): 'later: 5c2/5c3',
    ('src/officer_owner_admission.py', 'HostAdmissions.settle', 'UPDATE asks', 1): 'later: 5c2/5c3',
    ('src/server.py', 'officer_record_unsent', 'UPDATE asks', 1): '5c1 non-reserving ask',
    ('src/server.py', 'officer_record_unsent', 'UPDATE asks', 2): '5c1 non-reserving ask',
    ('src/server.py', 'officer_retry_admission', 'UPDATE asks', 1): 'later: 5c3',
}
SIGNATURE = '930c291f058fe924f732071043a44d5a066aa596f2201e4cf94540d41a6ffea7'


def scan(sources):
    found = {}
    counts = collections.Counter()
    for path, source in sorted(sources.items()):
        _, calls, sql = _lexical_facts(source)
        for owner, items in sql.items():
            for text, _ in items:
                for match in DML.finditer(text):
                    table = _identifier(match.group('table'))
                    if table not in TABLES:
                        continue
                    key = (path, owner, text.split()[0].upper() + ' ' + table)
                    counts[key] += 1
                    found[(*key, counts[key])] = 'sql'
        for owner, items in calls.items():
            for call, _, _ in items:
                if call.rsplit('.', 1)[-1] in NAMED:
                    key = (path, owner, 'CALL ' + call)
                    counts[key] += 1
                    found[(*key, counts[key])] = 'named'
    return found


@lru_cache(maxsize=1)
def sources():
    return {path.relative_to(ROOT).as_posix(): path.read_text(encoding='utf-8')
            for path in (ROOT / 'src').rglob('*.py')}


@lru_cache(maxsize=1)
def current():
    return scan(sources())


def validate(found, expected=REGISTRY):
    if set(found) != set(expected):
        raise AssertionError('Unlisted or missing host ID writer: ' + repr(sorted(set(found) ^ set(expected))))


class HostIdWriteInventoryTests(unittest.TestCase):
    def test_exact_writer_inventory_and_reviewed_assignments(self):
        validate(current())
        self.assertEqual(len(REGISTRY), 40)
        self.assertEqual(hashlib.sha256(repr(sorted(REGISTRY.items())).encode()).hexdigest(), SIGNATURE)
        self.assertEqual(sum(not k[2].startswith('CALL ') for k in REGISTRY), 34)

    def test_an_unlisted_ask_writer_fails_by_original_owner(self):
        extra = {}
        extra['src/new_host_writer.py'] = "def unlisted(db): db.execute('INSERT INTO asks VALUES (1,2,3,4)')\n"
        with self.assertRaisesRegex(AssertionError, 'new_host_writer.*unlisted'):
            validate({**current(), **scan(extra)})

    def test_a_named_payload_writer_requires_its_own_entry(self):
        with self.assertRaisesRegex(AssertionError, 'new_host_writer.*unlisted'):
            validate({**current(), **scan({'src/new_host_writer.py': 'def unlisted(guard): guard.write_payload(1,2)\n'})})

    def test_deleted_existing_write_is_not_silently_dropped(self):
        found = dict(current())
        key = ('src/officer_messaging.py', 'MessagingStore.claim_ask', 'INSERT asks', 1)
        self.assertIn(key, found)
        del found[key]
        with self.assertRaisesRegex(AssertionError, 'claim_ask'):
            validate(found)


if __name__ == '__main__':
    unittest.main()
