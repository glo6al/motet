"""Open already accepted Codex messages while the owner is away; never send."""
from contextlib import contextmanager
from datetime import datetime
import math
import os
import re
import sqlite3
import subprocess
import sys
import time

import codex_transcript
import peer_admin
import peer_bridge


TABLE = 'motet_codex_opens'
SCHEMA = ('CREATE TABLE motet_codex_opens (request_id TEXT PRIMARY KEY, chat TEXT NOT NULL, '
          "reserved_at REAL NOT NULL, outcome TEXT NOT NULL CHECK(outcome IN ('attempted','opened')))")
BINDING = ('agent', 'path', 'device', 'inode', 'question', 'origin', 'created', 'target_project',
           'codex_accepted_at', 'identity_revision', 'directory_revision', 'bridge_version', 'envelope')


@contextmanager
def _writer(store):
    with store.lock:
        runtime = getattr(store, '_native_owner_runtime', None)
        if runtime is not None:
            with runtime.ledger.ordinary_writer() as proof:
                yield proof
        else:
            guard = getattr(store, '_attachment_guard', None)
            with peer_bridge.transaction(store.db):
                if guard is not None:
                    guard.require_schema()
                    guard.require_neutral()
                yield None


def _write(store, proof, sql, values=()):
    result = store.db.execute(sql, values)
    if proof is not None:
        proof.record(result)
    return result


def initialize(store):
    """Metadata only, in the existing messaging ledger and its writer boundary."""
    with _writer(store) as proof:
        old = store.db.execute("SELECT type,sql FROM sqlite_master WHERE name=?", (TABLE,)).fetchone()
        if old is None:
            store.db.execute(SCHEMA)
            if proof is not None:
                proof.eligible = False  # A schema change must not rebase a protected source directory.
        elif old != ('table', SCHEMA):
            raise ValueError('Codex opening records are unavailable.')
        if store.db.execute("SELECT 1 FROM sqlite_master WHERE type='trigger' AND tbl_name=?", (TABLE,)).fetchone():
            raise ValueError('Codex opening records are unavailable.')
        _write(store, proof, 'DELETE FROM motet_codex_opens WHERE reserved_at<?', (time.time() - 172800,))


def idle_seconds():
    """Fail closed; no permissions, input capture, or probe outside macOS."""
    if sys.platform != 'darwin':
        return None
    try:
        result = subprocess.run(['/usr/sbin/ioreg', '-c', 'IOHIDSystem'], capture_output=True,
                                text=True, timeout=1, check=True)
        matches = re.findall(r'"HIDIdleTime"\s*=\s*([0-9]+)', result.stdout)
        return int(matches[0]) / 1_000_000_000 if len(matches) == 1 else None
    except (OSError, subprocess.SubprocessError, ValueError, OverflowError):
        return None


def record(store, request_id, chat=None):
    with store.lock:
        if not store.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (TABLE,)).fetchone():
            return None
        row = store.db.execute('SELECT chat,reserved_at,outcome FROM motet_codex_opens WHERE request_id=?', (request_id,)).fetchone()
    if (row and (chat is None or row[0] == chat) and type(row[1]) in (int, float)
            and math.isfinite(row[1]) and 0 < row[1] <= 253402300799 and row[2] in ('attempted', 'opened')):
        return dict(at=row[1], outcome=row[2])
    return None


def owner_warning(store, row):
    if not isinstance(row.get('agent'), str):
        return ''
    opened = record(store, row.get('request_id'), row['agent'])
    if opened is None:
        return ''
    stamp = datetime.fromtimestamp(opened['at']).strftime('%H:%M')
    name = row.get('name') or 'the selected chat'
    if opened['outcome'] == 'opened':
        return f"Motet opened {name}'s chat at {stamp} so your message could start."
    return f"Motet tried to open {name}'s chat at {stamp}."


def _candidate(store, row, now):
    if (not isinstance(row.get('agent'), str) or not row['agent'].startswith('x:')
            or not peer_bridge.is_uuid(row['agent'][2:]) or row.get('runtime') != 'codex'
            or row.get('state') not in ('queued', 'expired') or row.get('launched') is not True
            or any(row.get(key) for key in ('bound_turn', 'current_turn', 'settled', 'execution_outcome',
                'tracking_stopped', 'codex_tracking', 'codex_tail_wait', 'codex_discard_record'))):
        return None
    if row.get('origin') == 'peer':
        item = next((item for item in peer_admin.waiting_items(store.bridge_host, now)[0]
                     if item['transport_id'] == row['request_id']), None)
        accepted = item['accepted_at'] if item else None
    else:
        accepted = row.get('codex_accepted_at')
    if type(accepted) not in (int, float) or not math.isfinite(accepted) or not 120 <= now - accepted < 86400:
        return None
    return accepted


def _ready(store, row):
    """Fresh same-file/archive/Stop proof, even for a currently reachable chat."""
    idle = idle_seconds()
    if idle is None or not math.isfinite(idle) or idle < 900:
        return False
    entries = codex_transcript.index(os.path.dirname(store.sessions_dir), row['agent'][2:])
    entry = entries.get(row['agent'][2:]) if entries is not None else None
    if (entry is None or codex_transcript.selected(entry) != row.get('path')
            or row.get('target_project') is not None and row['target_project'] != entry['cwd']):
        return False
    checked = dict(row, target_project=entry['cwd'])
    target = dict(native_id=row['agent'][2:], name=row.get('name'), project=entry['cwd'],
                  identity=dict(path=row['path'], inode=row['inode'], device=row['device']))
    # The native index is the complete exact-ID inventory used by this owner route.
    return (store.shared._quiet_evidence(target, {'complete': True}) is not None
            and peer_admin._caught_up(store, checked, row.get('name') or 'the selected chat') is None)


def tick(store):
    if sys.platform != 'darwin' or store is None:
        return
    initialize(store)
    idle = idle_seconds()
    if idle is None or not math.isfinite(idle) or idle < 900:
        return
    with store._worker_delivery_scope(), store.lock:
        candidates = [row['request_id'] for row in store._rows() if _candidate(store, row, time.time()) is not None]
    for request_id in candidates:
        try:
            with store._worker_delivery_scope(), _writer(store) as proof:
                now = time.time()
                row = next((row for row in store._rows() if row['request_id'] == request_id), None)
                if row is None or _candidate(store, row, now) is None:
                    continue
                counts = store.db.execute('SELECT COALESCE(SUM(chat=? AND reserved_at>?),0),COUNT(*) FROM motet_codex_opens '
                    'WHERE reserved_at>?', (row['agent'], now - 3600, now - 86400)).fetchone()
                if counts[0] >= 3 or counts[1] >= 20 or record(store, request_id) or not _ready(store, row):
                    continue
                inserted = _write(store, proof, 'INSERT OR IGNORE INTO motet_codex_opens VALUES (?,?,?,?)',
                                  (request_id, row['agent'], now, 'attempted')).rowcount
            if inserted:
                # A crash here consumes the attempt. Nothing sends or opens twice.
                with store._worker_delivery_scope(), store.lock:
                    current = next((item for item in store._rows() if item['request_id'] == request_id), None)
                    if (current is None or any(current.get(key) != row.get(key) for key in BINDING)
                            or _candidate(store, current, time.time()) is None):
                        continue
                    if _ready(store, current) and store.codex_wake_open('codex://threads/' + current['agent'][2:]) is True:
                        with _writer(store) as proof:
                            _write(store, proof, "UPDATE motet_codex_opens SET outcome='opened' WHERE request_id=?", (request_id,))
        except (OSError, subprocess.SubprocessError, sqlite3.Error, ValueError, TypeError, KeyError, peer_bridge.PeerError):
            continue  # No proof means no open; a committed attempt remains consumed.
