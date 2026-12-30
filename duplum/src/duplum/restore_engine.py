"""Fixture-activated data mechanics; confirmation waits for the later fence."""
from contextlib import ExitStack, contextmanager
import datetime
import errno
import hashlib
import json
import os
import secrets
import shutil
import stat
import uuid
from duplum import backup, backup_files as files, private_storage as private, storage
from duplum import restore_journal as journal, restore_state as state, backup_layout as layout, backup_namespace as native
from duplum.restore_locks import hold_restore_locks
from duplum.restore_state import RestoreError

OBJECTS = 'attachments/objects'
DATABASES = (backup.HOST, backup.LEDGER, backup.PARTNER)
TEMPORARY = tuple('duplum/'+name for name in (storage.PREPARING_DATABASE, storage.PREPARING_ORIGIN, storage.PREPARING_JOURNAL))
FIXED = DATABASES + (backup.ORIGIN, OBJECTS) + TEMPORARY


def _at(root, relative, stack, create=False, write=False):
    parts = relative.split('/')
    folder = root
    for part in parts[:-1]:
        try:
            child = folder.folder(part, private=True, listing=True, writable=create or write)
        except FileNotFoundError:
            if not create:
                raise
            folder.mkdir(part)
            child = folder.folder(part, private=True, listing=True, writable=True)
        child = stack.enter_context(child)
        if create:
            folder.sync()
        folder = child
    return folder, parts[-1]


def _names(folder):
    names = []
    with folder.iter_names() as entries:
        for name in entries:
            if name == '.DS_Store' or name.startswith('._'):
                if not stat.S_ISREG(folder.child_stat(name).st_mode):
                    raise RestoreError('changed')
                continue
            if len(names) == state.MAX_INVENTORY:
                raise RestoreError('limit')
            names.append(name)
    return sorted(names)


def _file(fd):
    identity = private.file_identity(fd)
    result = dict(kind='file', identity=list(identity[:2]), size=identity[2], sha256=files.digest(fd))
    if private.file_identity(fd) != identity:
        raise RestoreError('changed')
    return result


def _sqlite_companion(relative):
    names = tuple(base+suffix for base in DATABASES for suffix in ('-journal', '-wal', '-shm')) + ('duplum/'+storage.PREPARING_JOURNAL,)
    return any(relative == name or relative.endswith('/'+name) for name in names)


def _measure(root, relative, destination=None, name=None):
    with ExitStack() as stack:
        try:
            parent, leaf = _at(root, relative, stack)
            info = parent.child_stat(leaf)
        except FileNotFoundError:
            return None
        if not stat.S_ISDIR(info.st_mode):
            fd = files.open_source(parent, leaf, 'sqlite_companion' if _sqlite_companion(relative) else 'private')
            try:
                result = _file(fd)
                if destination is not None:
                    files.copy(fd, destination, name)
                    destination.sync()
                return result
            finally:
                os.close(fd)
        source = stack.enter_context(parent.folder(leaf, private=True, listing=True))
        target = None
        if destination is not None:
            destination.mkdir(name)
            target = stack.enter_context(destination.folder(name, private=True, listing=True, writable=True))
        tree = {}
        def walk(folder, prefix):
            if len(tree) == state.MAX_INVENTORY:
                raise RestoreError('limit')
            tree[prefix] = None
            if target is not None:
                with ExitStack() as opened:
                    files.subfolder(target, prefix.split('/') if prefix else [], opened, True).sync()
            for child in _names(folder):
                path = prefix + '/' + child if prefix else child
                if len(tree) == state.MAX_INVENTORY:
                    raise RestoreError('limit')
                if stat.S_ISDIR(folder.child_stat(child).st_mode):
                    with folder.folder(child, private=True, listing=True) as nested:
                        walk(nested, path)
                else:
                    tree[path] = None
                    fd = folder.open(child, private=True, single_link=True)
                    try:
                        measured = _file(fd)
                        tree[path] = dict(size=measured['size'], sha256=measured['sha256'])
                        if target is not None:
                            with ExitStack() as opened:
                                output, filename = _at(target, path, opened, True)
                                files.copy(fd, output, filename)
                                output.sync()
                    finally:
                        os.close(fd)
        walk(source, '')
        if target is not None:
            target.sync()
            destination.sync()
        raw = json.dumps(tree, sort_keys=True, separators=(',', ':')).encode()
        return dict(kind='directory', identity=list(source.identity()[:2]),
                    size=sum(value['size'] for value in tree.values() if value is not None),
                    sha256=hashlib.sha256(raw).hexdigest())


def _same(actual, expected, identity=True):
    if actual is None or expected is None:
        return actual is expected
    return all(actual[key] == expected[key] for key in ('kind', 'size', 'sha256')) and (
        not identity or actual['identity'][1] == expected['identity'][1])


def _authority_guard(source, manifest):
    metadata = manifest['files'].get(layout.AUTHORITY)
    if metadata is None:
        return
    measured = _measure(source, layout.AUTHORITY)
    if measured is None or measured['kind'] != 'file' or any(measured[key] != metadata[key] for key in ('size', 'sha256')):
        raise RestoreError('changed')
    fd = source.open(layout.AUTHORITY, private=True, single_link=True)
    try:
        try:
            mode = native.authority_state(fd)
        except native.CaptureError:
            raise RestoreError('changed') from None
    finally:
        os.close(fd)
    registry = layout.MANAGED+'/'+layout.REGISTRY
    if ((mode == 'initialized' and (registry+'-journal' in manifest['files'] or registry not in manifest['formats']))
            or (mode == 'creating' and registry in manifest['formats'])):
        raise RestoreError('changed')


def _expected(source, manifest):
    files_expected = (backup.HOST, backup.LEDGER) + ((backup.PARTNER, backup.ORIGIN) if manifest['layout'] == 'split' else ())
    measured = {key: _measure(source, key) for key in files_expected + (OBJECTS,)}
    if any(value is None or value['kind'] != ('directory' if key == OBJECTS else 'file') for key, value in measured.items()):
        raise RestoreError('changed')
    tree = {'': None}
    for path, metadata in manifest['files'].items():
        if not path.startswith(OBJECTS + '/'):
            continue
        relative = path[len(OBJECTS) + 1:]
        tree[relative] = {key: metadata[key] for key in ('size', 'sha256')}
        parts = relative.split('/')[:-1]
        tree.update(('/'.join(parts[:end]), None) for end in range(1, len(parts) + 1))
    if len(tree) > state.MAX_INVENTORY:
        raise RestoreError('limit')
    expected = {key: dict(measured[key], size=manifest['files'][key]['size'],
                         sha256=manifest['files'][key]['sha256']) for key in files_expected}
    expected[OBJECTS] = dict(measured[OBJECTS], size=sum(value['size'] for value in tree.values() if value is not None),
        sha256=hashlib.sha256(json.dumps(tree, sort_keys=True, separators=(',', ':')).encode()).hexdigest())
    if any(not _same(measured[key], expected[key]) for key in expected):
        raise RestoreError('changed')
    return expected


def _roster(root):
    paths = {backup.HOST, backup.LEDGER, OBJECTS}
    for database in DATABASES:
        with ExitStack() as stack:
            try:
                parent, leaf = _at(root, database, stack)
                names = _names(parent)
            except FileNotFoundError:
                continue
            if database == backup.PARTNER:
                paths.update((backup.PARTNER, backup.ORIGIN))
                paths.update(path for path in TEMPORARY if path.rsplit('/', 1)[1] in names)
            prefix = os.path.dirname(database)
            paths.update((prefix + '/' if prefix else '') + name for name in names if name.startswith(leaf + '-'))
    if len(paths) > state.MAX_INVENTORY:
        raise RestoreError('limit')
    return {path: _measure(root, path) for path in sorted(paths)}


def _allowed(path):
    return path in FIXED or any(os.path.dirname(path) == os.path.dirname(base)
        and os.path.basename(path).startswith(os.path.basename(base) + '-') for base in DATABASES)


def _format_guard(root):
    try:
        fd = root.open(backup.HOST, private=True, single_link=True)
    except FileNotFoundError:
        return
    try:
        try:
            storage.read_host_header(fd)
        except storage.StorageError as error:
            if error.kind == 'reader':
                raise RestoreError('reader') from None
    finally:
        os.close(fd)


def _entries(held, session):
    return {(entry['operation'], entry['relative']): entry['metadata'] for entry in journal.receipts(held, session)}


def _record(source, target, expected):
    return dict(source=source, target=target, **(expected if expected is not None else
        dict(kind='absent', identity=None, size=0, sha256=None)))


def _move(held, session, operation, relative, metadata):
    entries = _entries(held, session)
    key = (operation + '.prepare', relative)
    if key in entries and entries[key] != metadata:
        raise RestoreError('changed')
    journal.append_receipt(held, session, key[0], relative, metadata)
    expected = None if metadata['kind'] == 'absent' else {key: metadata[key] for key in ('kind', 'identity', 'size', 'sha256')}
    source, target = metadata['source'], metadata['target']
    actual_source, actual_target = _measure(held.root, source), _measure(held.root, target)
    if (operation + '.done', relative) in entries:
        if not _same(actual_target, expected):
            raise RestoreError('changed')
        return
    if expected is None:
        if actual_source is not None or actual_target is not None:
            raise RestoreError('changed')
    else:
        with ExitStack() as stack:
            destination, leaf = _at(held.root, target, stack, target.startswith(session.progress + '/'), True)
            parent = held.root
            for part in source.split('/')[:-1]:
                try:
                    child = parent.folder(part, private=True, writable=True)
                except FileNotFoundError:
                    break
                parent = stack.enter_context(child)
            if _same(actual_source, expected) and actual_target is None:
                held.verify()
                private.publish_no_replace(parent, source.split('/')[-1], destination, leaf, **({'sqlite_companion': True} if _sqlite_companion(relative) else {}))
            elif actual_source is not None or not _same(actual_target, expected):
                raise RestoreError('changed')
            parent.sync()
            destination.sync()
    if not _same(_measure(held.root, target), expected):
        raise RestoreError('changed')
    journal.append_receipt(held, session, operation + '.done', relative, metadata)


@contextmanager
def _active(state_dir, *, create_partner=False):
    previous = os.umask(0o077)
    try:
        def choose_partner():
            try:
                return create_partner()
            except backup.BackupError as error:
                raise RestoreError(error.kind if error.kind in ('changed', 'reader') else 'backup') from None
        with hold_restore_locks(state_dir, create_partner=choose_partner if callable(create_partner) else create_partner) as held:
            yield held
    except backup.BackupError as error:
        raise RestoreError(error.kind if error.kind in ('changed', 'reader') else 'backup') from None
    except OSError as error:
        if isinstance(error, RestoreError):
            raise
        raise RestoreError('space' if error.errno == errno.ENOSPC else 'changed') from None
    finally:
        os.umask(previous)


class Engine:
    def __init__(self, state_dir, *, fixture=False):
        if fixture is not True:
            raise RestoreError('activation')
        self.state_dir = os.fspath(state_dir)

    def confirm(self):
        raise RestoreError('fence_required')

    def restore(self, backup_path):
        prepared = {}
        with ExitStack() as stack:
            def prepare_partner():
                path = backup._canonical(backup_path)
                archive = stack.enter_context(backup._locked_destination(os.path.dirname(path)))
                source = stack.enter_context(archive.folder(os.path.basename(path), private=True, listing=True))
                raw = files.read(source, 'manifest.json')
                declared = backup.decode(raw)
                _authority_guard(source, declared)
                manifest = backup.verify_backup(archive.path, os.path.basename(path))
                if files.read(source, 'manifest.json') != raw:
                    raise RestoreError('changed')
                _authority_guard(source, declared)
                if manifest['layout'] not in ('unsplit', 'split'):
                    raise RestoreError('unsupported')
                if declared != {key: value for key, value in manifest.items() if key != 'name'}:
                    raise RestoreError('changed')
                prepared.update(manifest=manifest, source=source,
                                digest=hashlib.sha256(raw).hexdigest(), planned=_expected(source, manifest))
                return manifest['layout'] == 'split'
            with _active(self.state_dir, create_partner=prepare_partner) as held:
                manifest, source = prepared['manifest'], prepared['source']
                digest, planned = prepared['digest'], prepared['planned']
                session = journal.load(held)
                if session is None:
                    _format_guard(held.root)
                    original = _roster(held.root)
                    needed = sum(item['size'] for item in planned.values())
                    needed += (needed + 9) // 10 + 65536 + len(original) * 32768
                    free = shutil.disk_usage(held.root.path).free
                    if free < needed:
                        raise RestoreError('space', needed=needed, free=free)
                    for key in planned:
                        original.setdefault(key, None)
                    descriptor = dict(restore_id=uuid.uuid4().hex,
                        created=datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
                        backup_name=manifest['name'], backup_generation=manifest['generation'],
                        backup_manifest_sha256=digest, original=original, planned=planned)
                    session = journal.begin(held, descriptor)
                intent = session.intent
                if intent['backup_generation'] != manifest['generation'] or intent['backup_manifest_sha256'] != digest:
                    raise RestoreError('pending')
                if any(not _allowed(key) for key in intent['original']) or set(intent['planned']) != set(planned):
                    raise RestoreError('journal')
                if any(not _same(planned[key], intent['planned'][key], False) for key in planned):
                    raise RestoreError('changed')
                if ('undo.begin', '') in _entries(held, session):
                    raise RestoreError('pending')
                progress, _ = _at(held.root, session.progress + '/leaf', stack, write=True)
                if progress.identity()[:2] != session.progress_identity:
                    raise RestoreError('changed')
                for key, expected in intent['planned'].items():
                    prepared = _entries(held, session).get(('place.prepare', key))
                    if prepared is None:
                        temporary = 'stage-' + secrets.token_hex(12)
                        _measure(source, key, progress, temporary)
                        copied = _measure(progress, temporary)
                        if not _same(copied, expected, False):
                            raise RestoreError('changed')
                        prepared = _record(session.progress + '/' + temporary, key, copied)
                        journal.append_receipt(held, session, 'place.prepare', key, prepared)
                    if (prepared['target'] != key or not prepared['source'].startswith(session.progress + '/stage-')
                            or not _same(prepared, expected, False)):
                        raise RestoreError('journal')
                for key, expected in intent['original'].items():
                    _move(held, session, 'aside', key, _record(key, session.progress + '/old/' + key, expected))
                for key in intent['planned']:
                    _move(held, session, 'place', key, _entries(held, session)[('place.prepare', key)])
                actual = {key: value for key, value in _roster(held.root).items() if value is not None}
                if set(actual) != set(planned) or any(not _same(actual[key], planned[key], False) for key in planned):
                    raise RestoreError('changed')
                from duplum.restore_locks import validate_placed
                validate_placed(held)
                journal.append_receipt(held, session, 'placed', '', {})
                return dict(stage='placed', set_aside=os.path.join(self.state_dir, session.progress, 'old'))

    def undo(self):
        with _active(self.state_dir) as held:
            session = journal.load(held)
            if session is None:
                raise RestoreError('missing')
            intent = session.intent
            if any(not _allowed(key) for key in intent['original']):
                raise RestoreError('journal')
            live, entries = _roster(held.root), _entries(held, session)
            if any(value is not None and key not in intent['original'] for key, value in live.items()):
                raise RestoreError('changed')
            for key, original in intent['original'].items():
                aside = _measure(held.root, session.progress + '/old/' + key)
                current, placed = live.get(key), entries.get(('place.prepare', key))
                if (aside is not None and not _same(aside, original)
                        or original is not None and aside is None and not _same(current, original)
                        or current is not None and not _same(current, original)
                        and (placed is None or not _same(current, placed))):
                    raise RestoreError('changed')
            journal.append_receipt(held, session, 'undo.begin', '', {})
            for key, original in intent['original'].items():
                entries = _entries(held, session)
                placed = entries.get(('place.prepare', key))
                parked = entries.get(('park.prepare', key))
                unused = session.progress + '/unused/' + key
                trash = session.progress + '/trash/' + key
                if parked is None:
                    current = _measure(held.root, key)
                    if current is not None and not _same(current, original):
                        if placed is None or not _same(current, placed):
                            raise RestoreError('changed')
                        parked = _record(key, trash, {field: placed[field] for field in ('kind', 'identity', 'size', 'sha256')})
                    else:
                        parked = _record(unused, trash, None)
                if (parked['target'] != trash or parked['source'] not in (key, unused)
                        or (parked['source'] == key and (placed is None or not _same(parked, placed)))
                        or (parked['source'] == unused and parked['kind'] != 'absent')):
                    raise RestoreError('journal')
                _move(held, session, 'park', key, parked)
                _move(held, session, 'undo', key, _record(session.progress + '/old/' + key, key, original))
            actual = {key: value for key, value in _roster(held.root).items() if value is not None}
            original = {key: value for key, value in intent['original'].items() if value is not None}
            if set(actual) != set(original) or any(not _same(actual[key], original[key]) for key in original):
                raise RestoreError('changed')
            journal.append_receipt(held, session, 'undone', '', {})
            journal.retire(held, session)
            return dict(stage='undone', set_aside=os.path.join(self.state_dir, session.progress, 'old'))
