"""Construct SQLite rollback fixtures from committed page images, without opening a store."""
import os
from pathlib import Path
import struct

from duplum import private_storage


MAGIC = bytes.fromhex('d9d505f920a163d7')


def _page_size(raw):
    size = int.from_bytes(raw[16:18], 'big')
    return 65536 if size == 1 else size


def changed_pages(old, new):
    size = _page_size(old)
    return tuple(number for number in range(1, len(old) // size + 1)
                 if old[(number - 1) * size:number * size] != new[(number - 1) * size:number * size])


def write_hot_journal(path, old_bytes, pages=(1,), super_journal=None):
    """Restore the named original pages if SQLite rolls this fixture back."""
    path = Path(path)
    size, sector, nonce = _page_size(old_bytes), 512, 0x1234567
    header = MAGIC + struct.pack('>IIIII', len(pages), nonce, len(old_bytes) // size, sector, size)
    parts = [header, bytes(sector - len(header))]
    for number in pages:
        data = old_bytes[(number - 1) * size:number * size]
        checksum = nonce
        for index in range(size - 200, 0, -200):
            checksum = (checksum + data[index]) & 0xffffffff
        parts.extend((struct.pack('>I', number), data, struct.pack('>I', checksum)))
    if super_journal is not None:
        name = os.fsencode(super_journal)
        used = sum(map(len, parts))
        parts.append(bytes(-used % sector))             # SQLite starts this record on a sector, as with full sync
        parts.extend((struct.pack('>I', 0x40000000 // size + 1), name,
                      struct.pack('>II', len(name), sum(name) & 0xffffffff), MAGIC))
    journal = Path(str(path) + '-journal')
    fd = private_storage.create_private_file(str(journal))
    try:
        raw = b''.join(parts)
        while raw:
            raw = raw[os.write(fd, raw):]
        os.fsync(fd)
    finally:
        os.close(fd)
    return journal
