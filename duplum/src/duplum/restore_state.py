"""Dormant restore marker reader; version one authorizes no record changes."""
from collections import namedtuple
import datetime
import hashlib
import json
import os
import re
from types import MappingProxyType
from duplum import private_storage as private
from duplum.backup_manifest import NAME

JOURNAL = 'restore.json'
LIMIT = 16384
Pending = namedtuple('Pending', 'version restore_id revision created backup_name backup_generation backup_manifest_sha256 set_aside stage')
Receipt = namedtuple('Receipt', 'pending identity digest root_identity')


class RestoreError(OSError):
    def __init__(self, code, **details):
        super().__init__(code)
        self.code, self.details = code, MappingProxyType(details)


def encode(value):
    return (json.dumps(value._asdict(), sort_keys=True, separators=(',', ':')) + '\n').encode('ascii')


def decode(raw):
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError()
            result[key] = value
        return result
    try:
        if not isinstance(raw, bytes) or len(raw) > LIMIT:
            raise ValueError()
        value = json.loads(raw.decode('ascii'), object_pairs_hook=pairs)
        if not isinstance(value, dict) or set(value) != set(Pending._fields):
            raise ValueError()
        result = Pending(**value)
        if type(result.version) is not int or result.version != 1 or result.stage != 'begun':
            raise ValueError()
        if type(result.revision) is not int or result.revision != 1:
            raise ValueError()
        for text, pattern in ((result.restore_id, '[0-9a-f]{32}'),
                              (result.backup_generation, '[0-9a-f]{32}'),
                              (result.backup_manifest_sha256, '[0-9a-f]{64}'),
                              (result.created, r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z')):
            if not isinstance(text, str) or re.fullmatch(pattern, text) is None:
                raise ValueError()
        datetime.datetime.strptime(result.created, '%Y-%m-%dT%H:%M:%SZ')
        if not isinstance(result.backup_name, str) or NAME.fullmatch(result.backup_name) is None:
            raise ValueError()
        datetime.datetime.strptime(result.backup_name[:16], '%Y%m%dT%H%M%SZ')
        if not result.backup_name.endswith('-' + result.backup_generation[:8]):
            raise ValueError()
        expected = result.created.replace('-', '').replace(':', '') + '-' + result.restore_id
        if result.set_aside != expected:
            raise ValueError()
        return result
    except (ValueError, TypeError, UnicodeError, OverflowError, RecursionError):
        raise RestoreError('journal') from None


def read_root(root):
    try:
        fd = root.open(JOURNAL, private=True, single_link=True)
    except FileNotFoundError:
        return None
    except OSError:
        raise RestoreError('journal') from None
    try:
        before = private.file_identity(fd)
        raw = bytearray()
        while len(raw) <= LIMIT:
            part = os.read(fd, min(4096, LIMIT + 1 - len(raw)))
            if not part:
                break
            raw.extend(part)
        if private.file_identity(fd) != before:
            raise RestoreError('changed')
        raw = bytes(raw)
        return Receipt(decode(raw), before, hashlib.sha256(raw).hexdigest(), root.identity()[:2])
    except OSError as error:
        if isinstance(error, RestoreError):
            raise
        raise RestoreError('journal') from None
    finally:
        os.close(fd)


def read_pending(state_dir):
    try:
        path = os.path.abspath(os.fspath(state_dir))
        if os.path.realpath(path) != path:
            raise RestoreError('journal')
        with private.open_folder(path, private=True) as root:
            receipt = read_root(root)
            return receipt.pending if receipt is not None else None
    except FileNotFoundError:
        return None
    except OSError as error:
        if isinstance(error, RestoreError):
            raise
        raise RestoreError('journal') from None
