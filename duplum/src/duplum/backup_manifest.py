"""Content-free backup descriptions, with one strict decoder for backup and restore."""
import datetime
import json
import re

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
        if set(value) != {'version','generation','kind','created','layout','origin','formats','files','ordinal'}: raise ValueError()
        if type(value['ordinal']) is not int or not 0 < value['ordinal'] < 2**63:raise ValueError()
        if type(value['version']) is not int or value['version'] != 1: raise ValueError()
        if not re.fullmatch('[0-9a-f]{32}', value['generation']): raise ValueError()
        if value['kind'] not in ('manual','pre-move') or value['layout'] not in ('unsplit','split'): raise ValueError()
        datetime.datetime.strptime(value['created'], '%Y-%m-%dT%H:%M:%SZ')
        split = value['layout'] == 'split'
        if (split and (type(value['origin']) is not int or not 0 < value['origin'] < 2**31)
                or not split and value['origin'] is not None): raise ValueError()
        databases = {HOST, LEDGER} | ({PARTNER} if split else set())
        required = databases | ({ORIGIN} if split else set())
        if not isinstance(value['files'], dict) or not required <= value['files'].keys(): raise ValueError()
        for name, metadata in value['files'].items():
            if name not in required:
                if not name.startswith('attachments/objects/'): raise ValueError()
                pieces = name[len('attachments/objects/'):].split('/')
                if not pieces or any(not re.fullmatch('[A-Za-z0-9][A-Za-z0-9._-]{0,127}', p) or p in ('.','..') for p in pieces): raise ValueError()
            if not isinstance(metadata,dict) or set(metadata) != {'size','sha256'}: raise ValueError()
            if type(metadata['size']) is not int or metadata['size'] < 0 or not SHA.fullmatch(metadata['sha256']): raise ValueError()
        if not isinstance(value['formats'],dict) or set(value['formats']) != databases: raise ValueError()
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
