"""Separate user-scoped message helper installation; never edit native settings."""
from contextlib import contextmanager, ExitStack
import hashlib
import json
import os
from pathlib import Path
import re
import secrets

from duplum import private_storage as storage

SIDECAR = 'motet-messages'
ASSETS = ('helper.py', 'sidecar.json', 'README.md', 'private_storage.py')
LIMIT = 256 * 1024


class InstallError(ValueError):
    pass


@contextmanager
def _folder(home, parts, create=False):
    with ExitStack() as stack:
        folder = stack.enter_context(storage.open_folder(os.fspath(home), writable=True, listing=True))
        for index, name in enumerate(parts):
            if create:
                try:
                    folder.mkdir(name)
                except FileExistsError:
                    pass
            private = parts[0] == '.live-room' or index == len(parts) - 1
            folder = stack.enter_context(folder.folder(name, private=private, writable=True, listing=True))
        yield folder


def _read(folder, name, limit=LIMIT):
    try:
        fd = folder.open(name, single_link=True, private=True)
    except FileNotFoundError:
        return None
    try:
        raw = os.read(fd, limit + 1)
        if len(raw) > limit:
            raise InstallError('Messaging files are unavailable.')
        return raw
    finally:
        os.close(fd)


def _write(folder, name, raw, before):
    if _read(folder, name) != before:
        raise InstallError('Messaging setup changed.')
    temporary = '.messages-' + secrets.token_hex(12)
    fd = folder.create(temporary)
    try:
        try:
            view = memoryview(raw)
            while view:
                count = os.write(fd, view)
                if count <= 0:
                    raise OSError('Messaging files are unavailable.')
                view = view[count:]
            storage.sync_file(fd)
        finally:
            os.close(fd)
        if _read(folder, name) != before:
            raise InstallError('Messaging setup changed.')
        publish = storage.publish_no_replace if before is None else storage.replace_child
        publish(folder, temporary, folder, name)
        folder.sync()
    finally:
        folder.remove(temporary, lambda candidate: True)


def _remove(folder, name, before):
    result = folder.remove(name, lambda fd: os.read(fd, LIMIT + 1) == before)
    if result not in ('removed', 'absent'):
        raise InstallError('Messaging setup changed.')
    folder.sync()


def _encoded(value):
    return (json.dumps(value, ensure_ascii=True, indent=2) + '\n').encode()


def _decoded(raw):
    def unique(pairs):
        value = dict(pairs)
        if len(value) != len(pairs):
            raise InstallError('Messaging files are unavailable.')
        return value
    def invalid(value):
        raise InstallError('Messaging files are unavailable.')
    try:
        return json.loads(raw, object_pairs_hook=unique, parse_constant=invalid)
    except RecursionError:
        raise InstallError('Messaging files are unavailable.') from None


def configuration(home):
    try:
        with _folder(home, ('.live-room', 'antigravity-messages')) as folder:
            raw = _read(folder, 'connection.json', 4096)
        value = _decoded(raw) if raw is not None else None
        if (isinstance(value, dict) and set(value) == {'version', 'port', 'key'}
                and type(value['version']) is int and value['version'] == 1
                and type(value['port']) is int and 1 <= value['port'] <= 65535
                and isinstance(value['key'], str) and re.fullmatch('[0-9a-f]{64}', value['key'])):
            return value
    except (OSError, ValueError, TypeError):
        pass
    return None


def _manifest(state, target):
    raw = _read(state, 'installation.json', 4096)
    if raw is None:
        if target.names():
            raise InstallError('Existing messaging files are unavailable.')
        return None
    value = _decoded(raw)
    if (not isinstance(value, dict) or set(value) != {'version', 'files'} or type(value['version']) is not int
            or value['version'] != 1 or not isinstance(value['files'], dict) or set(value['files']) != set(ASSETS)
            or set(target.names()) != set(ASSETS)):
        raise InstallError('Existing messaging files are unavailable.')
    for name, digest in value['files'].items():
        data = _read(target, name)
        if data is None or hashlib.sha256(data).hexdigest() != digest:
            raise InstallError('Existing messaging files changed.')
    return raw


@contextmanager
def _lock(state):
    fd = state.open_or_create('install.lock')
    try:
        if not storage.try_lock(fd):
            raise InstallError('Messaging setup is busy.')
        yield
    finally:
        os.close(fd)


def _assets(repo):
    out = {}
    with storage.open_folder(os.fspath(repo)) as root:
        with root.folder('integrations') as integrations, integrations.folder('antigravity-messages') as source:
            for name in ASSETS[:-1]:
                fd = source.open(name, single_link=True)
                try:
                    out[name] = os.read(fd, LIMIT + 1)
                finally:
                    os.close(fd)
        with root.folder('duplum') as project, project.folder('src') as sources, sources.folder('duplum') as source:
            fd = source.open('private_storage.py', single_link=True)
            try:
                out['private_storage.py'] = os.read(fd, LIMIT + 1)
            finally:
                os.close(fd)
    if any(not data or len(data) > LIMIT for data in out.values()):
        raise InstallError('Messaging release files are unavailable.')
    return out


def install(home, repo, port=8793):
    if type(port) is not int or not 1 <= port <= 65535:
        raise InstallError('The local Motet port is invalid.')
    assets = _assets(repo)
    with _folder(home, ('.live-room', 'antigravity-messages'), True) as state, _lock(state), \
            _folder(home, ('.gemini', 'config', 'sidecars', SIDECAR), True) as target:
        _manifest(state, target)
        previous = configuration(home)
        config = dict(version=1, port=port, key=previous['key'] if previous else secrets.token_hex(32))
        manifest = _encoded(dict(version=1, files={name: hashlib.sha256(raw).hexdigest() for name, raw in assets.items()}))
        journal = []
        try:
            for folder, name, data in ([(target, name, data) for name, data in assets.items()]
                                       + [(state, 'installation.json', manifest), (state, 'connection.json', _encoded(config))]):
                before = _read(folder, name)
                if before != data:
                    journal.append((folder, name, before, data))
                    _write(folder, name, data, before)
        except BaseException:
            for folder, name, before, after in reversed(journal):
                try:
                    if before is None:
                        _remove(folder, name, after)
                    else:
                        _write(folder, name, before, after)
                except (OSError, ValueError):
                    pass
            raise
    return {'installed': True}


def local_state(home):
    try:
        with _folder(home, ('.live-room', 'antigravity-messages')) as state, \
                _folder(home, ('.gemini', 'config', 'sidecars', SIDECAR)) as target:
            installed = _manifest(state, target) is not None and configuration(home) is not None
    except (OSError, ValueError, TypeError):
        installed = False
    return {'installed': installed}


def remove(home):
    try:
        with _folder(home, ('.live-room', 'antigravity-messages')) as state, _lock(state):
            connection = _read(state, 'connection.json', 4096)
            if connection is not None:
                _remove(state, 'connection.json', connection)  # Revoke even when changed assets refuse removal.
            with _folder(home, ('.gemini', 'config', 'sidecars', SIDECAR)) as target:
                manifest = _manifest(state, target)
                if manifest is not None:
                    for name in ASSETS:
                        _remove(target, name, _read(target, name))
                    _remove(state, 'installation.json', manifest)
    except FileNotFoundError:
        pass
    return {'installed': False}
