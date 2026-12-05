"""Read-only view of Motet's self folder and the version history of its files.

Motet's self lives in ``~/.live-room/motet-self/``: SOUL.md, RULES.md, IDENTITY.md, VOCABULARY.md, ASKING_MOTET.md
and skills/*.md. Every saved version of each file is kept in ``motet-self/.history/<file>/v000001.json`` and so on,
one JSON record per version, never changed or removed once written. Each record holds the sha256 of the record
before it (a chain), and ``.history/<file>/latest.json`` names the newest record and its sha256, so a missing,
changed or extra record is noticed and refused rather than silently skipped.

This module only reads. It has no function that creates, changes or removes anything, so the server can list history
without gaining a way to write it. Only the owner's command (scripts/motet_self.py, through src/motet_self.py)
writes the self folder. Every folder and file read must be private (private_storage): a link, a file with a second
name, or anything another user could change is refused, never repaired.
"""
import hashlib
import json
import os
import re

import private_storage

FOLDER_NAME = 'motet-self'
HISTORY = '.history'
PENDING = '.pending.json'
LATEST = 'latest.json'
CORE_FILES = ('SOUL.md', 'RULES.md', 'IDENTITY.md', 'VOCABULARY.md', 'ASKING_MOTET.md')
SKILLS = 'skills'
AUTHORS = frozenset(('owner', 'motet'))
SCHEMA = 1
MAX_FILE_BYTES = 256 * 1024
MAX_RECORD_BYTES = 2 * MAX_FILE_BYTES
MAX_REASON = 200
MAX_VERSIONS = 999999
_SKILL_NAME = re.compile(r'[a-z0-9][a-z0-9-]{0,63}\.md\Z')
# Windows treats these names as devices whatever their extension, so they never name a skill.
_RESERVED = frozenset(['con', 'prn', 'aux', 'nul'] + ['com%d' % n for n in range(1, 10)] + ['lpt%d' % n for n in range(1, 10)])
_VERSION_NAME = re.compile(r'v([0-9]{6})\.json\Z')
_NUMBER = re.compile(r'[vV]?([0-9]{1,6})\Z')
_AT = re.compile(r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z\Z')
_SHA = re.compile(r'[0-9a-f]{64}\Z')
_KEY_SHAPE = re.compile(r'sk-ant-[A-Za-z0-9_-]{20,}')


class SelfError(Exception):
    """A refusal in plain words. The message never carries file content or system text."""


def self_folder(home=None):
    return os.path.join(home or os.path.expanduser('~'), '.live-room', FOLDER_NAME)


def skill_name(base):
    return bool(_SKILL_NAME.fullmatch(base)) and base.split('.')[0] not in _RESERVED


def check_name(name):
    """The only names the self folder tracks: the five core files and skills/<name>.md. Returns the name with '/'."""
    if not isinstance(name, str):
        raise SelfError('Not a file of Motet\'s self.')
    name = name.replace('\\', '/')
    if name in CORE_FILES:
        return name
    folder, _, base = name.partition('/')
    if folder == SKILLS and skill_name(base):
        return name
    raise SelfError('Not a file of Motet\'s self: use SOUL.md, RULES.md, IDENTITY.md, VOCABULARY.md, '
                    'ASKING_MOTET.md or skills/<name>.md.')


def parse_version(value):
    match = _NUMBER.fullmatch(str(value))
    if not match or not 1 <= int(match.group(1)) <= MAX_VERSIONS:
        raise SelfError('A version is a number such as 3 or v3.')
    return int(match.group(1))


def version_file(number):
    return 'v%06d.json' % number


def _parts(name):
    return check_name(name).split('/')


def working_path(root, name):
    return os.path.join(root, *_parts(name))


def history_dir(root, name):
    return os.path.join(root, HISTORY, *_parts(name))


def check_folders(root, name=None, history=True):
    """Refuse unless the self folder (and the folders on the way to ``name`` and its history) are private."""
    try:
        private_storage.check_private(root, directory=True)
        if history:
            private_storage.check_private(os.path.join(root, HISTORY), directory=True)
        if name is not None and '/' in check_name(name):
            private_storage.check_private(os.path.join(root, SKILLS), directory=True)
            if history and os.path.lexists(os.path.join(root, HISTORY, SKILLS)):
                private_storage.check_private(os.path.join(root, HISTORY, SKILLS), directory=True)
    except private_storage.PrivateStorageError as e:
        raise SelfError('Motet\'s self folder is missing or not private (%s %s); nothing was read or changed.'
                        % (e.subject, e.reason)) from None


def binary(fd):
    """Self files, records and markers are bytes on every system: on Windows a C runtime descriptor in text mode would
    turn LF into CRLF (and stop reading at Ctrl-Z), so every descriptor is put in binary mode before it is used."""
    if os.name == 'nt':
        import msvcrt
        msvcrt.setmode(fd, os.O_BINARY)
    return fd


def read_private(path, limit):
    """Bytes of a private regular file with one name, exactly as stored, or SelfError."""
    try:
        fd, info = private_storage.open_private_file(path, single_link=True)
    except private_storage.PrivateStorageError as e:
        raise SelfError('A self file is missing or not private (%s); nothing was changed.' % e.reason) from None
    try:
        binary(fd)
        if info.st_size > limit:
            raise SelfError('A self file is larger than Motet allows.')
        chunks, total = [], 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            if total > limit:
                raise SelfError('A self file is larger than Motet allows.')
            chunks.append(chunk)
        return b''.join(chunks)
    finally:
        os.close(fd)


def decode_text(raw):
    """Self files are UTF-8 text without NUL. Nothing is normalised: CRLF and LF line endings are kept as written, so a
    version's content is exactly the file's bytes decoded as UTF-8."""
    try:
        text = raw.decode('utf-8')
    except UnicodeError:
        raise SelfError('A self file is not UTF-8 text.') from None
    if '\x00' in text:
        raise SelfError('A self file holds a NUL character.')
    if _KEY_SHAPE.search(text):
        raise SelfError('A self file holds something shaped like an API key; remove it first.')
    return text


def sha256(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def parse_record(raw, name, number):
    """A version record as written by the owner's command, or SelfError."""
    try:
        record = parse_json(raw)
    except (UnicodeError, ValueError, SelfError):
        record = None
    keys = {'schema', 'file', 'version', 'previous', 'author', 'at', 'reason', 'sha256', 'content'}
    if (not isinstance(record, dict) or set(record) != keys or record['schema'] != SCHEMA
            or record['file'] != name or type(record['version']) is not int or record['version'] != number
            or not (record['previous'] is None if number == 1 else isinstance(record['previous'], str)
                    and _SHA.fullmatch(record['previous']))
            or record['author'] not in AUTHORS or not isinstance(record['at'], str) or not _AT.fullmatch(record['at'])
            or not isinstance(record['reason'], str) or not record['reason'] or len(record['reason']) > MAX_REASON
            or not isinstance(record['content'], str) or record['sha256'] != sha256(record['content'])):
        raise SelfError('A history record of %s is damaged; it was left as it is. Nothing was changed.' % name)
    return record


def parse_latest(raw, name):
    try:
        value = parse_json(raw)
    except (UnicodeError, ValueError, SelfError):
        value = None
    if (not isinstance(value, dict) or set(value) != {'file', 'version', 'record'} or value['file'] != name
            or type(value['version']) is not int or not 1 <= value['version'] <= MAX_VERSIONS
            or not isinstance(value['record'], str) or not _SHA.fullmatch(value['record'])):
        raise SelfError('The latest-version marker of %s is damaged; nothing was changed.' % name)
    return value


def _mismatch(name):
    return SelfError('The history of %s does not match its latest-version marker: a record may be missing, '
                     'changed or added by hand. Nothing was changed.' % name)


def _optional_folder(parent, name, stack):
    try:
        parent.child_stat(name)
    except FileNotFoundError:
        return None
    return stack.enter_context(parent.folder(name, private=True, listing=True))


def _root_hold(root):
    """Hold the state root without resolving a link inside the managed tree."""
    from contextlib import ExitStack, contextmanager
    @contextmanager
    def held():
        root_path = os.path.abspath(root)
        with ExitStack() as stack:
            live = stack.enter_context(private_storage.open_folder(
                private_storage.anchored(os.path.dirname(root_path)), private=True))
            own = stack.enter_context(live.folder(os.path.basename(root_path), private=True, listing=True))
            yield own, stack
    return held()


def _history_records(history, name, stack):
    name = check_name(name)
    if history is None:
        return []
    folder = history
    for part in name.split('/'):
        folder = _optional_folder(folder, part, stack)
        if folder is None:
            return []
    verify_leftovers(folder, ('.tmp-',))
    entries = folder.names()
    numbers = sorted(int(m.group(1)) for m in map(_VERSION_NAME.fullmatch, entries) if m)
    if numbers != list(range(1, len(numbers) + 1)):
        raise _mismatch(name)
    if not numbers:
        if LATEST in entries:
            raise _mismatch(name)
        return []
    if LATEST not in entries:
        raise _mismatch(name)
    latest = parse_latest(read_at(folder, LATEST, 4096), name)
    records, previous = [], None
    for number in numbers:
        raw = read_at(folder, version_file(number), MAX_RECORD_BYTES)
        record = parse_record(raw, name, number)
        if record['previous'] != previous:
            raise _mismatch(name)
        previous = digest(raw)
        records.append((record, previous))
    if latest['version'] != numbers[-1] or latest['record'] != previous:
        raise _mismatch(name)
    return records


def pending_change(root):
    with _root_hold(root) as (own, stack):
        history = _optional_folder(own, HISTORY, stack)
        if history is None:
            return False
        try:
            history.child_stat(PENDING)
        except FileNotFoundError:
            return False
        return True


def load_history(root, name):
    """Every version, oldest first, read through held private parent folders."""
    try:
        with _root_hold(root) as (own, stack):
            history = _optional_folder(own, HISTORY, stack)
            if history is not None:
                verify_leftovers(history, ('.tmp-',))
            return _history_records(history, name, stack)
    except OSError:
        raise SelfError('A history folder or file could not be read safely; nothing was changed.') from None


def read_version(root, name, number):
    records = load_history(root, name)
    if not 1 <= number <= len(records):
        raise SelfError('There is no version %d of %s.' % (number, check_name(name)))
    return records[number - 1][0]


def _tracked_at(own, history, stack):
    names = set()
    for name in CORE_FILES:
        for parent in (own, history):
            if parent is None:
                continue
            try:
                parent.child_stat(name)
            except FileNotFoundError:
                continue
            if parent is own:
                fd = parent.open(name, private=True, single_link=True)
                os.close(fd)
            else:
                _optional_folder(parent, name, stack)
            names.add(name)
    for parent in (own, history):
        if parent is None:
            continue
        skills = _optional_folder(parent, SKILLS, stack)
        if skills is None:
            continue
        for base in skills.names():
            if not skill_name(base):
                continue
            if parent is own:
                fd = skills.open(base, private=True, single_link=True)
                os.close(fd)
            else:
                _optional_folder(skills, base, stack)
            names.add(SKILLS + '/' + base)
    return [n for n in CORE_FILES if n in names] + sorted(n for n in names if n not in CORE_FILES)


def tracked_names(root):
    """Tracked working/history names, with no links followed in either tree."""
    try:
        with _root_hold(root) as (own, stack):
            history = _optional_folder(own, HISTORY, stack)
            if history is not None:
                verify_leftovers(history, ('.tmp-',))
            return _tracked_at(own, history, stack)
    except OSError:
        raise SelfError('The self-file names could not be read safely; nothing was changed.') from None


def list_history(home=None, name=None):
    """Versions without content; read-only, refusing pending and unsafe history."""
    try:
        with _root_hold(self_folder(home)) as (own, stack):
            history = _optional_folder(own, HISTORY, stack)
            if history is None:
                raise SelfError('The history folder is missing; nothing was read or changed.')
            verify_leftovers(history, ('.tmp-',))
            try:
                history.child_stat(PENDING)
            except FileNotFoundError:
                pass
            else:
                raise SelfError("A change to Motet's self is pending; run scan to settle it.")
            names = [check_name(name)] if name is not None else _tracked_at(own, history, stack)
            return {each: [{k: record[k] for k in ('version', 'author', 'at', 'reason', 'sha256')}
                           for record, _ in _history_records(history, each, stack)] for each in names}
    except OSError:
        raise SelfError('The self-file history could not be read safely; nothing was changed.') from None


# Activation records are separate from editable working files and version chains.
MANIFESTS = 'manifests'
SEALED = 'sealed'
CHECKPOINT = 'motet-activation.json'
WRITER_LOCK = 'motet-self.lock'
_MANIFEST_NAME = re.compile(r'm([1-9][0-9]*)\.json\Z')
_TEMP_SUFFIX = re.compile(r'[a-z0-9_-]+\Z')
MOVE_CHECKPOINT = ('Move ~/.live-room/motet-activation.json aside yourself, '
                   'then run repair again.')


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False,
                      separators=(',', ':'), allow_nan=False).encode('utf-8')


def _object(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError('Duplicate JSON key')
        value[key] = item
    return value


def parse_json(raw):
    try:
        return json.loads(raw.decode('utf-8'), object_pairs_hook=_object,
                          parse_constant=lambda value: (_ for _ in ()).throw(ValueError('Invalid JSON number')))
    except (UnicodeError, ValueError, TypeError):
        raise SelfError('An activation record is not valid JSON.') from None


def _positive(value):
    return type(value) is int and value > 0


def _sha(value):
    return isinstance(value, str) and _SHA.fullmatch(value) is not None


def parse_checkpoint(raw):
    value = parse_json(raw)
    if (not isinstance(value, dict) or set(value) != {'generation', 'manifest_sha256'}
            or not _positive(value['generation']) or not _sha(value['manifest_sha256'])):
        raise SelfError('The activation checkpoint is damaged; run repair.')
    return value


def parse_manifest(raw, generation):
    value = parse_json(raw)
    keys = {'schema', 'generation', 'roster', 'built_sha256', 'built_release'}
    if (not isinstance(value, dict) or set(value) != keys or type(value['schema']) is not int
            or value['schema'] != 1 or not _positive(value['generation'])
            or value['generation'] != generation or not _sha(value['built_sha256'])
            or not isinstance(value['built_release'], str) or not value['built_release'].strip()
            or not isinstance(value['roster'], list) or not value['roster']):
        raise SelfError('Manifest %s is damaged; nothing was changed.' % generation)
    names = set()
    for item in value['roster']:
        if not isinstance(item, dict) or set(item) != {'name', 'sha256'} or not _sha(item['sha256']):
            raise SelfError('Manifest %s has an invalid roster.' % generation)
        name = check_name(item['name'])
        if name != item['name'] or name.casefold() in names:
            raise SelfError('Manifest %s has duplicate or aliased file names.' % generation)
        names.add(name.casefold())
    if not set(CORE_FILES) <= {item['name'] for item in value['roster']}:
        raise SelfError('Manifest %s is missing a core self file.' % generation)
    return value


def parse_sealed(raw, expected_sha):
    value = parse_json(raw)
    if (not _sha(expected_sha) or not isinstance(value, dict)
            or set(value) != {'schema', 'sha256', 'content'}
            or type(value['schema']) is not int or value['schema'] != 1
            or value['sha256'] != expected_sha or not isinstance(value['content'], str)):
        raise SelfError('A sealed self record is damaged.')
    try:
        encoded = value['content'].encode('utf-8')
    except UnicodeError:
        raise SelfError('A sealed self record is not UTF-8 text.') from None
    if len(encoded) > MAX_FILE_BYTES or digest(encoded) != expected_sha:
        raise SelfError('A sealed self record does not match its digest.')
    decode_text(encoded)
    return value['content']


def read_at(parent, name, limit=MAX_RECORD_BYTES):
    """Read a private single-link child through its held parent, sharing delete."""
    fd = parent.open(name, single_link=True, private=True)
    try:
        binary(fd)
        if os.fstat(fd).st_size > limit:
            raise SelfError('An activation record is larger than Motet allows.')
        chunks, total = [], 0
        while True:
            chunk = os.read(fd, min(65536, limit + 1 - total))
            if not chunk:
                return b''.join(chunks)
            chunks.append(chunk)
            total += len(chunk)
            if total > limit:
                raise SelfError('An activation record is larger than Motet allows.')
    finally:
        os.close(fd)


def _temp_name(name, prefixes):
    return any(name.startswith(prefix) and _TEMP_SUFFIX.fullmatch(name[len(prefix):])
               for prefix in prefixes)


def verify_leftovers(parent, prefixes, directory_prefixes=()):
    """Ignore partial bytes, but never ignore an unsafe name masquerading as a temp."""
    import stat
    for name in parent.names():
        if not _temp_name(name, prefixes + directory_prefixes):
            continue
        info = parent.child_stat(name)
        if getattr(info, 'st_file_attributes', 0) & 0x400 or stat.S_ISLNK(info.st_mode):
            raise SelfError('A self-file temporary entry is a link; nothing was changed.')
        if _temp_name(name, directory_prefixes):
            with parent.folder(name, private=True):
                pass
        else:
            fd = parent.open(name, private=True, single_link=True)
            os.close(fd)


def manifest_numbers(parent):
    if parent is None:
        return []
    verify_leftovers(parent, ('.motet-manifest-',))
    numbers = []
    for name in parent.names():
        if _temp_name(name, ('.motet-manifest-',)):
            continue
        match = _MANIFEST_NAME.fullmatch(name)
        if not match:
            raise SelfError('An unrecognized manifest entry was found; nothing was changed.')
        # Even a damaged manifest must be a private plain single-link file.
        fd = parent.open(name, private=True, single_link=True)
        os.close(fd)
        numbers.append(int(match.group(1)))
    return sorted(numbers)


def read_manifest(manifests_parent, sealed_parent, generation):
    if not _positive(generation):
        raise ValueError('A manifest generation must be a positive integer.')
    if manifests_parent is None or sealed_parent is None:
        raise SelfError('The manifest or sealed-record folder is missing.')
    raw = read_at(manifests_parent, 'm%d.json' % generation)
    value = parse_manifest(raw, generation)
    texts = {}
    for item in value['roster']:
        filename = item['sha256'] + '.json'
        try:
            texts[item['name']] = parse_sealed(read_at(sealed_parent, filename), item['sha256'])
        except (OSError, SelfError):
            raise SelfError('Sealed record .history/sealed/%s is unavailable or damaged; '
                            'move that entry aside manually before a fresh preview and confirmation.' % filename) from None
    return value, digest(raw), texts


class ActivationView:
    """Held read-only activation walk; writable holds permit startup's strict sync."""
    def __init__(self, home=None, writable=False, held_home=None, held_live=None):
        from contextlib import ExitStack
        self._stack = ExitStack()
        self.home_path = os.path.abspath(home or os.path.expanduser('~'))
        self.live = self.self_folder = self.history = self.manifests = self.sealed = None
        self._checkpoint = None
        self.checkpoint_value = None
        try:
            if held_home is not None:
                self.home, self.live = held_home, held_live
            else:
                live_path = private_storage.anchored(os.path.join(self.home_path, '.live-room'))
                self.home = self._stack.enter_context(private_storage.open_folder(
                    os.path.dirname(live_path), writable=writable))
                self.live = self._child(self.home, '.live-room', writable)
            if self.live is not None:
                verify_leftovers(self.live, ('.motet-activation-',), ('.motet-self-install-',))
                self.self_folder = self._child(self.live, FOLDER_NAME, writable)
            if self.self_folder is not None:
                self.history = self._child(self.self_folder, HISTORY, writable)
            if self.history is not None:
                verify_leftovers(self.history, ('.tmp-',))
                self.manifests = self._child(self.history, MANIFESTS, writable)
                self.sealed = self._child(self.history, SEALED, writable)
            if self.sealed is not None:
                verify_leftovers(self.sealed, ('.motet-sealed-',))
            self.numbers = manifest_numbers(self.manifests)
            self.highest_manifest = self.numbers[-1] if self.numbers else 0
        except BaseException:
            self._stack.close()
            raise

    def _child(self, parent, name, writable):
        try:
            parent.child_stat(name)
        except FileNotFoundError:
            return None
        return self._stack.enter_context(parent.folder(name, private=True, listing=True, writable=writable))

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self._stack.close()

    def refresh_checkpoint(self):
        self.checkpoint_value = None
        self._checkpoint = {'kind': 'absent', 'generation': None, 'sha256': None, 'reason': ''}
        if self.live is None:
            return self._checkpoint
        try:
            self.live.child_stat(CHECKPOINT)
        except FileNotFoundError:
            return self._checkpoint
        try:
            raw = read_at(self.live, CHECKPOINT, 4096)
        except (OSError, SelfError):
            self._checkpoint = {'kind': 'blocked', 'generation': None, 'sha256': None,
                                'reason': MOVE_CHECKPOINT}
            return self._checkpoint
        self._checkpoint = {'kind': 'file', 'generation': None, 'sha256': digest(raw), 'reason': ''}
        try:
            self.checkpoint_value = parse_checkpoint(raw)
            self._checkpoint['generation'] = self.checkpoint_value['generation']
        except SelfError as error:
            self._checkpoint['reason'] = str(error)
        return self._checkpoint

    @property
    def checkpoint(self):
        if self._checkpoint is None:
            self.refresh_checkpoint()
        return self._checkpoint

    def sync_present(self):
        for folder in (self.sealed, self.manifests, self.history, self.self_folder, self.live):
            if folder is not None:
                folder.sync()
