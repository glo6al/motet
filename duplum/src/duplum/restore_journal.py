"""Explicit journal writes only; no cohort movement or stage advancement."""
import os
from duplum import private_storage as private
from duplum.restore_state import JOURNAL, Pending, RestoreError, decode, encode, read_root

INTENT = frozenset({'restore_id', 'created', 'backup_name', 'backup_generation', 'backup_manifest_sha256'})


def _publish(held, pending):
    previous = os.umask(0o077)
    try:
        return _write(held, pending)
    finally:
        os.umask(previous)


def _write(held, pending):
    held.verify()
    root = held.root
    if read_root(root) is not None:
        raise RestoreError('changed')
    try:
        fd, temporary = private.create_temp(root, '.restore-journal-')
        try:
            raw = encode(pending)
            while raw:
                count = os.write(fd, raw)
                if count <= 0:
                    raise OSError('write')
                raw = raw[count:]
            os.fsync(fd)
        finally:
            os.close(fd)
        held.verify()
        if read_root(root) is not None:
            raise RestoreError('changed')
        private.publish_no_replace(root, temporary, root, JOURNAL)
        root.sync()
        held.verify()
        result = read_root(root)
        if result is None or result.pending != pending:
            raise RestoreError('changed')
        return result
    except OSError as error:
        if isinstance(error, RestoreError):
            raise
        raise RestoreError('io') from None


def begin(held, descriptor):
    try:
        if not isinstance(descriptor, dict) or set(descriptor) != INTENT:
            raise ValueError()
        aside = descriptor['created'].replace('-', '').replace(':', '') + '-' + descriptor['restore_id']
        pending = Pending(version=1, revision=1, set_aside=aside, stage='begun', **descriptor)
        pending = decode(encode(pending))
    except (TypeError, ValueError, AttributeError):
        raise RestoreError('journal') from None
    return _publish(held, pending)
