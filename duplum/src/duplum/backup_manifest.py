"""Content-free backup descriptions, with one strict decoder for backup and restore."""
import datetime
import json
import re

from duplum import backup_layout as layout

HOST = 'officer-messages.sqlite3'
LEDGER = 'attachments/ledger.sqlite3'
PARTNER = 'duplum/duplum.sqlite3'
ORIGIN = 'duplum/duplum-origin.json'
NAME = re.compile(r'[0-9]{8}T[0-9]{6}Z-(manual|pre-move)-[0-9a-f]{8}\Z')
SHA = re.compile(r'[0-9a-f]{64}\Z')


class BackupError(OSError):
    def __init__(self, kind, **details):
        super().__init__(kind)
        self.kind, self.details = kind, details


def identity(value):
    return (isinstance(value, list) and len(value) == 2 and
            all(type(part) is int and 0 <= part < 2**64 for part in value))


def file_path(name):
    if not isinstance(name, str):
        return False
    return (name in (HOST, LEDGER, PARTNER, ORIGIN, layout.ANCHOR, layout.AUTHORITY,
                     layout.MANAGED_EXPECTED, layout.READINESS,
                     layout.NEW_CHAT + '/' + layout.NEW_CHAT_DATABASE,
                     layout.NEW_CHAT + '/' + layout.NEW_CHAT_LOCK) or
            re.fullmatch(r'attachments/objects/[0-9a-f]{32}', name) is not None or
            layout.managed_file(name))


def directory_path(name):
    return (isinstance(name, str) and (name in ('', 'attachments', 'attachments/objects',
            'duplum', layout.NEW_CHAT) or layout.managed_directory(name)))


def _v2(value, required, databases):
    directories, locks, skipped = (value[key] for key in ('directories', 'locks', 'skipped'))
    if not isinstance(directories, dict) or not {'', 'attachments', 'attachments/objects'} <= directories.keys():
        raise ValueError()
    if any(not directory_path(path) or not identity(item) for path, item in directories.items()):
        raise ValueError()
    if value['layout'] == 'unsplit' and 'duplum' in directories:
        raise ValueError()
    if not isinstance(locks, dict) or not set(locks) <= {layout.MANAGED_LOCK} or any(not identity(item) for item in locks.values()):
        raise ValueError()
    if not isinstance(skipped, list) or skipped != sorted(set(skipped)):
        raise ValueError()
    for path in skipped:
        parts = path.split('/')
        if len(parts) != 3 or parts[0] != layout.MANAGED or not layout.RUN_ID.fullmatch(parts[1]) or parts[2] != 'control.sock':
            raise ValueError()
        if '/'.join(parts[:2]) + '/control.json' in value['files']:
            raise ValueError()
    for path in set(value['files']) | set(directories) | set(skipped):
        parent = path.rpartition('/')[0]
        if path and parent not in directories:
            raise ValueError()
    managed_count = sum(path == layout.MANAGED or path.startswith(layout.MANAGED + '/')
                        for path in list(value['files']) + list(directories) + skipped)
    if managed_count > layout.MAX_MANAGED_INVENTORY:
        raise ValueError()
    if (layout.ANCHOR in value['files']) != (layout.AUTHORITY in value['files']):
        raise ValueError()
    if layout.ANCHOR in value['files'] and layout.MANAGED_LOCK not in locks:
        raise ValueError()
    optional = {layout.MANAGED + '/' + layout.REGISTRY,
                layout.NEW_CHAT + '/' + layout.NEW_CHAT_DATABASE}
    if not databases <= value['formats'].keys() <= databases | (optional & value['files'].keys()):
        raise ValueError()
    new_chat = layout.NEW_CHAT + '/' + layout.NEW_CHAT_DATABASE
    if new_chat in value['files'] and value['files'][new_chat]['size'] and new_chat not in value['formats']:
        raise ValueError()


def decode(raw):
    if not isinstance(raw,bytes) or len(raw)>16*1024*1024:raise BackupError('not_backup')
    def pairs(values):
        result = {}
        for key, value in values:
            if key in result: raise ValueError('duplicate')
            result[key] = value
        return result
    def integer(text):
        if len(text)>20:raise ValueError('integer')
        return int(text)
    try:
        value = json.loads(raw.decode('utf-8'), object_pairs_hook=pairs,parse_int=integer)
        version = value['version']
        keys = {'version','generation','kind','created','layout','origin','formats','files','ordinal'}
        if version == 2: keys |= {'directories', 'locks', 'skipped'}
        if set(value) != keys: raise ValueError()
        if type(value['ordinal']) is not int or not 0 < value['ordinal'] < 2**63:raise ValueError()
        if type(value['version']) is not int or value['version'] not in (1, 2): raise ValueError()
        if not re.fullmatch('[0-9a-f]{32}', value['generation']): raise ValueError()
        if value['kind'] not in ('manual','pre-move') or value['layout'] not in ('unsplit','split'): raise ValueError()
        if not re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z', value['created']): raise ValueError()
        datetime.datetime.strptime(value['created'], '%Y-%m-%dT%H:%M:%SZ')
        split = value['layout'] == 'split'
        if (split and (type(value['origin']) is not int or not 0 < value['origin'] < 2**31)
                or not split and value['origin'] is not None): raise ValueError()
        databases = {HOST, LEDGER} | ({PARTNER} if split else set())
        required = databases | ({ORIGIN} if split else set())
        if not isinstance(value['files'], dict) or not required <= value['files'].keys(): raise ValueError()
        for name, metadata in value['files'].items():
            if version == 2:
                if not file_path(name) or (not split and name in (PARTNER, ORIGIN)): raise ValueError()
            elif name not in required:
                if not name.startswith('attachments/objects/'): raise ValueError()
                pieces = name[len('attachments/objects/'):].split('/')
                if not pieces or any(not re.fullmatch('[A-Za-z0-9][A-Za-z0-9._-]{0,127}', p) or p in ('.','..') for p in pieces): raise ValueError()
            if not isinstance(metadata,dict) or set(metadata) != ({'size','sha256','identity'} if version == 2 else {'size','sha256'}): raise ValueError()
            if version == 2 and not identity(metadata['identity']): raise ValueError()
            if type(metadata['size']) is not int or metadata['size'] < 0 or not SHA.fullmatch(metadata['sha256']): raise ValueError()
        if not isinstance(value['formats'],dict): raise ValueError()
        if version == 2: _v2(value, required, databases)
        elif set(value['formats']) != databases: raise ValueError()
        for header in value['formats'].values():
            if not isinstance(header,dict) or set(header) != {'application_id','user_version'}: raise ValueError()
            if any(type(v) is not int or not 0 <= v < 2**32 for v in header.values()): raise ValueError()
        return value
    except (ValueError, TypeError, KeyError, AttributeError, UnicodeError, OverflowError, RecursionError):
        raise BackupError('not_backup') from None


def encode(value):
    return (json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(',',':'))+'\n').encode()


def name_for(manifest):
    return manifest['created'].replace('-','').replace(':','')+'-'+manifest['kind']+'-'+manifest['generation'][:8]
