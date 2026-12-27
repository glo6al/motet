"""Disposable SQLite writer stopped by the parent at a named commit boundary."""
import os
from pathlib import Path
import sqlite3
import sys
import threading
import time


def main():
    # SQLite's super-journal uses the process mask, unlike its per-file journals.
    # These fixtures must leave genuinely private companions for recovery.
    main_path, partner_path, signal_path, point = sys.argv[1:]
    os.umask(0o022 if point == 'ordinary_mask' else 0o077)
    db = sqlite3.connect(Path(main_path).as_uri() + '?mode=rw', uri=True)
    try:
        if partner_path != '-':
            db.execute('ATTACH DATABASE ? AS partner', (Path(partner_path).as_uri() + '?mode=rw',))
        schemas = ('main', 'partner') if partner_path != '-' else ('main',)
        for schema in schemas:
            db.execute('PRAGMA %s.synchronous=FULL' % schema)
            # Spill dirty pages before the stop, producing a real hot journal,
            # rather than merely leaving changes in this child's page cache.
            db.execute('PRAGMA %s.cache_size=8' % schema)
            db.execute('PRAGMA %s.cache_spill=8' % schema)
        if point == 'ordinary_mask':
            import signal
            def stop_at_superjournal():
                prefix = Path(main_path).name + '-mj'
                while True:
                    if any(name.startswith(prefix) for name in os.listdir(str(Path(main_path).parent))):
                        os.kill(os.getpid(), signal.SIGSTOP)
                    time.sleep(.0001)
            Path(signal_path).write_bytes(b'ordinary_mask')
            threading.Thread(target=stop_at_superjournal, daemon=True).start()
        number = 0
        while True:
            number += 1
            db.execute('BEGIN IMMEDIATE')
            db.execute('UPDATE main.requests SET value=?,pad=?', (number, bytes([number % 251]) * 8192))
            if point == 'after_first_write':
                Path(signal_path).write_bytes(b'after_first_write')
                while True:
                    time.sleep(1)
            if partner_path != '-':
                db.execute('UPDATE partner.requests SET value=?,pad=?', (number, bytes([number % 251]) * 8192))
            if point == 'before_commit':
                Path(signal_path).write_bytes(b'before_commit')
                while True:
                    time.sleep(1)
            db.commit()
            if point == 'after_commit':
                Path(signal_path).write_bytes(b'after_commit')
                while True:
                    time.sleep(1)
            if point not in ('random', 'ordinary_mask'):
                raise ValueError('Unknown fixture checkpoint.')
            if number == 1 and point == 'random':
                Path(signal_path).write_bytes(b'random')
    finally:
        db.close()


if __name__ == '__main__':
    main()
