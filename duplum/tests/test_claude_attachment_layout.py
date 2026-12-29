"""C2a.1 phase boundaries and fixture-only storage."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

from duplum import alone, storage
from duplum.claude_attachment_callback import CallbackClient, CallbackUnavailable
from duplum.claude_attachment_records import HOLDS, TABLES
from duplum.claude_attachment_relay import Enrollment, Offer, Relay, RelayUnavailable, _wire_time


def layout(db):
    return {name for name, in db.execute("SELECT name FROM main.sqlite_schema WHERE type='table'")}


class RelayLayoutTests(unittest.TestCase):
    def test_wire_time_is_millisecond_precise_even_with_float_roundoff(self):
        self.assertTrue(_wire_time(1.001))
        self.assertFalse(_wire_time(1.0014))

    def test_normal_bootstrap_and_layout_do_not_create_optional_tables(self):
        with tempfile.TemporaryDirectory() as root:
            home = Path(root).resolve()
            state, sessions = home / 'state', home / 'sessions'
            sessions.mkdir()
            alone.initialize(str(state))
            store = alone.AloneStore(str(state), str(sessions))
            try:
                self.assertTrue(TABLES.keys().isdisjoint(storage.PRODUCTION_LAYOUT.tables))
                self.assertTrue(TABLES.keys().isdisjoint(layout(store.db)))
                relay = Relay(store.db, store.lock, None, None, None)
                with self.assertRaises(RelayUnavailable):
                    relay.upkeep()
                self.assertTrue(TABLES.keys().isdisjoint(layout(store.db)))
                relay.initialize()
                self.assertLessEqual(TABLES.keys(), layout(store.db))
                store.db.execute(f'CREATE TEMP TABLE {HOLDS}(id TEXT)')
                with self.assertRaises(RelayUnavailable):
                    relay.upkeep()
                store.db.execute(f'DROP TABLE temp.{HOLDS}')
                store.db.execute(f'DROP TABLE main.{HOLDS}')
                with self.assertRaises(RelayUnavailable):
                    relay.initialize()
                self.assertNotIn(HOLDS, layout(store.db))
            finally:
                store.close()

    def test_callback_uses_only_registered_loopback_route_and_poll_window(self):
        offer = Offer('owner', 'start', 'request', 'chat', 'enrollment', 'grant', '/example', '', '', 5)
        entry = Enrollment('chat', 'enrollment', 'grant', '/example', 'generation', 'client', 20.1239)
        exchange = Mock(return_value=b'answer')
        client = CallbackClient(exchange, clock=lambda: 20)
        address = 9012, 'a' * 64
        self.assertEqual(client(offer, 'call', entry, 21, address), b'answer')
        host, port, path, key, body, cutoff, cap = exchange.call_args.args
        self.assertEqual((host, port, path, key, cutoff, cap),
                         ('127.0.0.1', 9012, '/attachment-relay/v1/claim', 'a' * 64, 21, 32768))
        self.assertEqual(json.loads(body), {
            'call': 'call', 'owner_request': 'request', 'cutoff': 21,
            'entry': {'agent': 'chat', 'id': 'enrollment', 'grant_id': 'grant', 'project': '/example',
                      'generation': 'generation', 'client_id': 'client', 'last_seen': 20.123,
                      'active': 1, 'lifecycle_protocol': 2, 'receipt_only': False},
        })
        exchange.reset_mock()
        self.assertIsNone(client(offer, 'call', entry, 20, address))
        for address in ((0, 'a' * 64), (65536, 'a' * 64), (True, 'a' * 64), (9012, 'bad')):
            with self.subTest(address=address), self.assertRaises(CallbackUnavailable):
                client(offer, 'call', entry, 21, address)
        exchange.assert_not_called()
        exchange.side_effect = ConnectionError()
        with self.assertRaises(CallbackUnavailable):
            client(offer, 'call', entry, 21, (9012, 'a' * 64))
