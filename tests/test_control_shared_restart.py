"""Real shared-store restart matches the pre-piece constructor and reconciliation."""
import ast
import hashlib
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import officer_messaging as messaging
from test_worker_wake_ordered_regions import worker_fixture


class SharedControlRestartTests(unittest.TestCase):
    def test_construct_close_construct_matches_eac3f72_bytes_and_statements(self):
        fixture = Path(__file__).parent / 'fixtures/control_restart_eac3.py.txt'
        self.assertEqual(hashlib.sha256(fixture.read_bytes()).hexdigest(), 'b192dfa6029150d5050df5b4bc62a2b294863cb43e4fc3fc0ba32c6750bce1b4')
        source = fixture.read_text()
        scope = dict(vars(messaging))
        exec(compile(ast.parse(source), 'reviewed-shared-constructor', 'exec'), scope)
        baseline_init = scope['MessagingStore'].__init__
        reconciliation = Path(__file__).parent / 'fixtures/control_reconcile_02aecf66.py.txt'
        self.assertEqual(hashlib.sha256(reconciliation.read_bytes()).hexdigest(), '13aa1229274663a4f86b61469a0ca3059f0b1e39a131acf176e2d986c4409f24')
        old_scope = dict(vars(messaging))
        exec(compile(ast.parse(reconciliation.read_text()), 'pre-piece-shared-reconciliation', 'exec'), old_scope)
        baseline_reconcile = old_scope['MessagingStore']._reconcile_fulfillments
        candidate_init = messaging.MessagingStore.__init__
        candidate_reconcile = messaging.MessagingStore._reconcile_fulfillments
        with worker_fixture(False, 'U6-rows') as f, tempfile.TemporaryDirectory() as folder:
            state, sessions, cli, channels = (str(Path(folder) / 'host'), f.store.sessions_dir,
                                             f.store.cli, f.store.channel_root)
            with f.store.db:
                f.store.db.execute('DELETE FROM request_fulfillments')
            seed = messaging.MessagingStore(state, sessions, cli=cli, channel_root=channels)
            try:
                f.store.db.backup(seed.db)
            finally:
                seed.close()
            dbfile = Path(state) / 'officer-messages.sqlite3'
            original = dbfile.read_bytes()
            observations = []
            connect = messaging.sqlite3.connect
            for initializer, reconcile in ((baseline_init, baseline_reconcile),
                                           (candidate_init, candidate_reconcile)):
                dbfile.write_bytes(original)
                statements = []
                def traced(*args, **kwargs):
                    connection = connect(*args, **kwargs)
                    connection.set_trace_callback(statements.append)
                    return connection
                with patch.object(messaging.MessagingStore, '__init__', initializer), \
                        patch.object(messaging.MessagingStore, '_reconcile_fulfillments', reconcile), \
                        patch.object(messaging.sqlite3, 'connect', side_effect=traced):
                    first = messaging.MessagingStore(state, sessions, cli=cli, channel_root=channels)
                    self.assertEqual(first.db.execute(
                        'SELECT request_id,control_request_id,confirmed_at FROM request_fulfillments').fetchall(),
                        [(f.ident, f.control_id, f.now - 1)])
                    retained = first.db.execute('SELECT data FROM controls WHERE id=?', (f.control_id,)).fetchone()
                    first.close()
                    second = messaging.MessagingStore(state, sessions, cli=cli, channel_root=channels)
                    rows = tuple(second.db.iterdump())
                    second.close()
                observations.append((dbfile.read_bytes(), rows, retained, statements))
            self.assertEqual(observations[0], observations[1])


if __name__ == '__main__':
    unittest.main()
