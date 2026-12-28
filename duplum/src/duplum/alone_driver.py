"""A Codex-only delivery loop over the proof's own locked record file."""
import json
import math
import sqlite3
import sys

from duplum import codex_transcript, peer_bridge, private_storage
from duplum.proof_records import ProofOperations


DEFAULT_CLI = '/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex'
ACTIVE = ('sending', 'queued', 'awaiting_reply', 'unknown', 'expired')


def _outgoing(row):
    return row['envelope']


class Driver:
    def __init__(self, ledger, cli=None, *, max_read=2_000_000, max_line=codex_transcript.MAX_RECORD, interval=1):
        if (type(max_read) is not int or max_read <= 0 or type(max_line) is not int or max_line <= 0
                or type(interval) not in (int, float) or not math.isfinite(interval) or interval <= 0):
            raise ValueError('The Duplum driver needs positive read bounds and a finite polling interval.')
        self.ledger = ledger
        self.cli = DEFAULT_CLI if cli is None else cli
        self.max_read, self.max_line, self.interval = max_read, max_line, interval

    def _current(self, row):
        with self.ledger.lock:
            saved = ProofOperations(self.ledger.db).payload(row['request_id']).fetchone()
            return saved is not None and json.loads(saved[0]) == row

    def tick(self):
        ledger = self.ledger
        # Codex transcript checks use POSIX owner and mode rules, as in the host's worker.
        if private_storage.WIN or not private_storage.folder_walk_available():
            return
        with ledger.lock:
            try:
                rows = ledger._rows()
            except sqlite3.OperationalError:
                ProofOperations(ledger.db).driver_rollback()
                return
        for row in rows:
            if ledger.stop.is_set():
                break
            observations = []
            try:
                if not self._current(row):
                    continue
                if row['state'] == 'sending' and not row['launched']:
                    # Its fresh preflight runs off the outer writer. Authorization itself commits both markers.
                    ledger.shared.authorize(row)
                    if not self._current(row):
                        continue
                    row['state'], row['error'] = ledger.codex._queue_codex(
                        row, _outgoing(row), cli=self.cli, observations=observations)
                elif row['state'] == 'sending' and row['launched']:
                    row.update(state='unknown', error='Delivery outcome could not be persisted. Motet will not resend.')
                if row['state'] in ACTIVE and row['state'] != 'sending' and not row.get('tracking_stopped'):
                    observed = ledger.codex._poll(row, MAX_READ=self.max_read, MAX_LINE=self.max_line,
                                                  outgoing_message=_outgoing)
                    if observed:
                        observations.extend(observed)
            except sqlite3.OperationalError:
                with ledger.lock:
                    ProofOperations(ledger.db).driver_rollback()
                continue
            except peer_bridge.PeerRetry:
                continue
            except Exception as error:
                reason = 'Peer delivery could not be safely completed. Motet will not resend.'
                if not row.get('launched'):
                    reason = (str(error) if isinstance(error, peer_bridge.PeerError) else reason) + ' Nothing was sent.'
                row.update(state='unknown' if row.get('launched') else 'failed', reply='', candidate_reply='',
                           tracking_stopped=True, error=reason)
            try:
                with peer_bridge.transaction(ledger.db, ledger.lock):
                    ledger._write_request(row, observations, hold_observed=True)
            except sqlite3.OperationalError:
                with ledger.lock:
                    ProofOperations(ledger.db).driver_rollback()
        try:
            with peer_bridge.transaction(ledger.db, ledger.lock):
                current = ledger._rows()
                ledger.peers.reconcile(current)
                for row in current:
                    ledger._write_request(row)
        except sqlite3.OperationalError:
            with ledger.lock:
                ProofOperations(ledger.db).driver_rollback()

    def run(self):
        with self.ledger.lock:
            if self.ledger._driver_started:
                raise RuntimeError('The Duplum driver has already started for this store.')
            self.ledger._driver_started = True
        while not self.ledger.stop.is_set():
            try:
                self.tick()
            except sqlite3.OperationalError:
                with self.ledger.lock:
                    ProofOperations(self.ledger.db).driver_rollback()
            except Exception:
                self.ledger.worker_failed = True
                self.ledger.available = False
                print('Duplum delivery worker stopped; new sends are refused.', file=sys.stderr, flush=True)
                return
            self.ledger.stop.wait(self.interval)
