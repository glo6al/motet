#!/usr/bin/env python3
"""Fictional Memory scale fixture and isolated measurements; no provider access.

Run with TMPDIR and SQLITE_TMPDIR pointing at a private directory under the
chosen workspace. Each operation needs a fresh copy of the seed and process.
Pass --module-dir to measure a saved implementation instead of src.
"""
import argparse
import ctypes
import hashlib
import json
import os
from pathlib import Path
import resource
import sys
import threading
import time

NOW = 1800000000.0


def rss():
    if sys.platform == 'darwin':
        # proc_taskinfo: virtual_size, resident_size, followed by CPU counters.
        info = (ctypes.c_uint64 * 12)()
        size = ctypes.CDLL('/usr/lib/libproc.dylib').proc_pidinfo(os.getpid(), 4, 0, info, ctypes.sizeof(info))
        if size:
            return info[1]
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * (1 if sys.platform == 'darwin' else 1024)


def disk(root):
    seen = set()
    total = 0
    for path in root.rglob('*'):
        if path.is_file():
            stat = path.stat()
            seen.add((stat.st_dev, stat.st_ino))
            total += stat.st_blocks * 512
    # SQLite unlinks its temporary files immediately. Include open anonymous
    # files, which a directory-only measurement misses (especially VACUUM).
    for fd in range(3, 256):
        try:
            stat = os.fstat(fd)
        except OSError:
            continue
        if stat.st_nlink == 0 and (stat.st_dev, stat.st_ino) not in seen:
            seen.add((stat.st_dev, stat.st_ino))
            total += stat.st_blocks * 512
    return total


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('operation', choices=('seed', 'drop', 'cleanup', 'search', 'query'))
    parser.add_argument('root', type=Path)
    parser.add_argument('--module-dir', type=Path, default=Path('src'))
    parser.add_argument('--events', type=int, default=640000)
    parser.add_argument('--words', type=int, default=5)
    args = parser.parse_args()
    sys.path.insert(0, str(Path('src').resolve()))
    sys.path.insert(0, str(args.module_dir.resolve()))
    import deck_log
    root = args.root.resolve()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(root, 0o700)
    # Open without startup purge/room-making so the measured operation alone
    # runs against the full seed. Use the real connection settings and schema.
    store = deck_log.DeckLog.__new__(deck_log.DeckLog)
    hidden = root / 'unused'
    deck_log.DeckLog.__init__(store, str(hidden), clock=lambda: NOW)
    store.root = str(root)
    store.path = str(root / 'deck-log.sqlite3')
    store._private_open()
    store.fts = True
    store.settings['retention_days'] = 365
    store.available = True
    if args.operation == 'seed':
        store._schema()
        store.settings['retention_days'] = 365
        store._save_setting('retention_days', 365)
        store.db.commit()
        for start in range(0, args.events, 2000):
            records, events, fts = [], [], []
            for n in range(start, min(args.events, start + 2000)):
                key = hashlib.sha256(('fictional-record-%d' % n).encode()).hexdigest()
                eid = hashlib.sha256(('fictional-event-%d' % n).encode()).hexdigest()
                stamp = NOW - 86400 * 29 + n * 3
                chat = 'x:erase-one' if n == 0 else 'x:orchard-%d' % (n // 8000)
                prose = 'fictionalword%d ' % n + 'orchard harvest plan ' * args.words
                records.append((key, 'b'*64, chat, 'a'*64, stamp, stamp, stamp))
                row = (eid, key, '0', 'codex', chat, 'Orchard', 'a'*64, 'Fictional', stamp, stamp, 'source',
                       'message', 'assistant', prose, '', '', '', 'unknown', '', 0, 'recorded', '')
                events.append(row)
                fts.append((eid, ' '.join(str(row[i]) for i in (13, 11, 14, 17, 18, 5, 7, 20))))
            store.db.executemany('INSERT INTO source_records VALUES (?,?,?,?,?,?,?)', records)
            store.db.executemany('INSERT INTO events VALUES (' + ','.join('?'*22) + ')', events)
            store.db.executemany('INSERT INTO event_ingest(event_id) VALUES (?)', [(r[0],) for r in events])
            store.db.executemany('INSERT INTO event_fts(id,text) VALUES (?,?)', fts)
            store.db.commit()
            if start % 100000 == 0:
                print(json.dumps(dict(seeded=start, bytes=os.path.getsize(store.path))), flush=True)
        print(json.dumps(dict(events=args.events, bytes=os.path.getsize(store.path))), flush=True)
        store.db.close()
        return
    store._evidence_store = 'benchmark'
    store._committed_erasure = 0
    # No prose content retained in measurement results.
    peak = dict(rss=rss(), disk=disk(root))
    initial = dict(peak)
    stop = threading.Event()
    def sample():
        while not stop.wait(.01):
            peak['rss'] = max(peak['rss'], rss())
            peak['disk'] = max(peak['disk'], disk(root))
    worker = threading.Thread(target=sample)
    worker.start()
    holds = []
    class TimedLock:
        def __init__(self):
            self.lock = threading.RLock()
            self.depth = 0
        def __enter__(self):
            self.acquire()
            return self
        def __exit__(self, *exc):
            self.release()
        def acquire(self, *a, **kw):
            ok = self.lock.acquire(*a, **kw)
            if ok:
                if self.depth == 0:
                    self.started = time.monotonic()
                self.depth += 1
            return ok
        def release(self):
            self.depth -= 1
            if self.depth == 0:
                holds.append(time.monotonic() - self.started)
            self.lock.release()
        def _is_owned(self):
            return self.lock._is_owned()
        def locked(self):
            return self.lock.locked()
        def _release_save(self):
            depth = self.depth
            self.depth = 0
            holds.append(time.monotonic() - self.started)
            return self.lock._release_save(), depth
        def _acquire_restore(self, state):
            saved, depth = state
            self.lock._acquire_restore(saved)
            self.depth = depth
            self.started = time.monotonic()
    store.lock = TimedLock()
    if hasattr(store, '_room_changed'):
        store._room_changed = threading.Condition(store.lock)
    begin = time.monotonic()
    try:
        if args.operation == 'drop':
            store.thread = threading.current_thread()
            with store.lock:
                result = dict(dropped=store._make_room(1, 1))
        elif args.operation == 'cleanup':
            # Real owner-delete API; even one removed event runs the full FTS
            # rebuild and VACUUM over all surviving history.
            deleted = store.delete(chat_id='x:erase-one')
            result = dict(ok=deleted['ok'], reason=deleted.get('reason', ''))
        elif args.operation == 'search':
            fence = store.evidence_state()
            found = store.evidence_rows(fence, {}, max_work=800000)
            result = {k:v for k,v in found.items() if k != 'rows'}
            result['rows'] = len(found['rows'])
        else:
            from officer_evidence import EvidenceService
            found = EvidenceService(store, max_work=800000).start().query({'scope':{'sources':['retained']}, 'view':'records'})
            result = dict(rows=len(found['evidence']), coverage=found['coverage']['sources'])
        elapsed = time.monotonic() - begin
    finally:
        stop.set()
        worker.join()
    peak['rss'] = max(peak['rss'], resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * (1 if sys.platform == 'darwin' else 1024))
    print(json.dumps(dict(operation=args.operation, seconds=elapsed, initial=initial, peak=peak,
                         final_rss=rss(), max_lock_seconds=max(holds, default=0), lock_holds=len(holds), result=result)), flush=True)
    store.db.close()


if __name__ == '__main__':
    main()
