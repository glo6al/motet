"""Explicit offline byte backups; ordinary startup never imports this writer."""
from contextlib import ExitStack, closing, contextmanager, nullcontext
import datetime
import errno
import json
import os
import re
import secrets
import shutil
import sqlite3
import uuid
from duplum import private_storage as private, storage
from duplum import backup_files as files
from duplum.backup_manifest import BackupError, decode, encode, name_for, NAME, HOST, LEDGER, PARTNER, ORIGIN
LOCK = '.backup.lock'
OWNED = '.backup-owned-'
REMOVING = '.backup-removing-'
COMMAND_LOCK = '.backup-command.lock'
MANIFEST_TEMP = 'manifest.json.preparing'


def _canonical(path, link_kind='private'):
    path=os.path.abspath(os.fspath(path))
    if os.path.normcase(os.path.realpath(path))!=os.path.normcase(path):raise BackupError(link_kind)
    return path


def read_manifest(path):
    """Read only its description; verify_backup additionally checks every file."""
    path=_canonical(path)
    parent=os.path.dirname(path) if os.path.basename(path)=='manifest.json' else path
    if not NAME.fullmatch(os.path.basename(parent)):raise BackupError('not_backup')
    try:
        with private.open_folder(parent,private=True) as folder:value=decode(files.read(folder,'manifest.json'))
        if name_for(value)!=os.path.basename(parent):raise BackupError('not_backup')
        return value
    except OSError as error:
        if isinstance(error,BackupError):raise
        raise BackupError('not_backup') from None


def list_backups(folder):
    try:
        with private.open_folder(_canonical(folder, 'destination_link'),private=True,listing=True) as held:
            result=[]
            for name in sorted(held.names()):
                if not NAME.fullmatch(name):continue
                try:value=read_manifest(os.path.join(held.path,name))
                except BackupError:continue
                result.append(dict(value,name=name))
            return result
    except FileNotFoundError:
        if not os.path.isdir(os.path.dirname(os.path.abspath(os.fspath(folder)))):
            raise BackupError('destination_missing') from None
        return []
    except OSError as error:
        if isinstance(error,BackupError):raise
        raise BackupError('private') from None


def _header(fd):
    os.lseek(fd,0,os.SEEK_SET);raw=os.read(fd,100)
    if len(raw)!=100 or raw[:16]!=b'SQLite format 3\0' or raw[18:20]!=b'\1\1':raise BackupError('verification')
    return dict(application_id=int.from_bytes(raw[68:72],'big'),user_version=int.from_bytes(raw[60:64],'big'))


def _validate_layout(folder, manifest):
    with ExitStack() as stack:
        snapshot, refs = files.inventory(folder, stack, pin=True, ignore_noise=True)
        expected = set(manifest['files']) | ({'manifest.json'} if 'manifest.json' in refs else set())
        if set(refs) != expected:
            raise BackupError('verification')
        actual = {name for name, value in snapshot.items()
                  if isinstance(value, tuple) and len(value) == 2 and isinstance(value[1], tuple)}
        if actual != set(_manifest_directories(manifest)):
            raise BackupError('verification')
        for name, metadata in manifest['files'].items():
            with ExitStack() as opened:
                fd = files.open_ref(refs[name], opened)
                if os.fstat(fd).st_size != metadata['size'] or files.digest(fd) != metadata['sha256']:
                    raise BackupError('verification')
                if name in manifest['formats']:
                    header = manifest['formats'][name]
                    if _header(fd) != header:
                        raise BackupError('verification')
                    path = os.path.join(folder.path, *name.split('/'))
                    identity = private.file_identity(fd)[:2]
                    if private.path_identity(path) != identity:
                        raise BackupError('changed')
                    with closing(storage._connect(path, readonly=True, immutable=True)) as db:
                        if private.path_identity(path) != identity:
                            raise BackupError('changed')
                        operations = storage.StorageOperations(db)
                        if operations.integrity_check().fetchmany(2) != [('ok',)]:
                            raise BackupError('verification')
                        if operations.application_id_schema().fetchone()[0] & 0xffffffff != header['application_id']:
                            raise BackupError('verification')
                        if operations.user_version_schema().fetchone()[0] & 0xffffffff != header['user_version']:
                            raise BackupError('verification')
                        if name == HOST:
                            marker = storage.read_host_marker(db)
                            if manifest['layout'] == 'split':
                                if marker is None or marker['origin'] != manifest['origin'] or marker['state'] != 'split':
                                    raise BackupError('verification')
                            elif marker is not None:
                                raise BackupError('verification')
                        if name == PARTNER:
                            marker = storage._read_meta(db)
                            if marker['origin'] != manifest['origin'] or marker['state'] != 'split':
                                raise BackupError('verification')
                    if private.path_identity(path) != identity:
                        raise BackupError('changed')
                if name == ORIGIN:
                    os.lseek(fd, 0, os.SEEK_SET)
                    if json.loads(os.read(fd, 513)) != dict(version=1, origin=manifest['origin']):
                        raise BackupError('verification')
        after, _ = files.inventory(folder, stack, ignore_noise=True)
        if after != snapshot:
            raise BackupError('changed')
        return snapshot


def verify_backup(folder, name=None):
    """Verify a complete published backup, including all digests and databases."""
    path = _canonical(folder)
    if name is None:
        path, name = os.path.dirname(path), os.path.basename(path)
    if not isinstance(name, str) or not NAME.fullmatch(name):
        raise BackupError('not_backup')
    try:
        with private.open_folder(path, private=True) as parent:
            with parent.folder(name, private=True, listing=True) as child:
                manifest = decode(files.read(child, 'manifest.json'))
                if name_for(manifest) != name:
                    raise BackupError('verification')
                _validate_layout(child, manifest)
                if not os.path.samestat(parent.child_stat(name), child.stat()):
                    raise BackupError('changed')
                return dict(manifest, name=name)
    except (OSError, ValueError, sqlite3.Error) as error:
        if isinstance(error, BackupError):
            raise
        if isinstance(error, storage.StorageError) and error.kind == 'reader':
            raise BackupError('reader') from None
        raise BackupError('verification') from None


def restorable_for(folder, origin):
    """Choose a checked backup name and its wording kind, without changing files."""
    try:
        listed = sorted(list_backups(folder), key=lambda item: item['name'], reverse=True)
    except BackupError:
        return None
    matching = [item for item in listed if item['layout'] == 'split'
                and type(origin) is int and item['origin'] == origin]
    before_move = [item for item in listed if item['kind'] == 'pre-move']
    checked = {}
    # Eight per pass, at most sixteen checks: bad split backups must not hide
    # the pre-move fallback. A name present in both passes is checked once.
    for candidates, kind in ((matching, 'newer'), (before_move, 'pre-move')):
        for item in candidates[:8]:
            name = item['name']
            if name not in checked:
                try:
                    checked[name] = verify_backup(folder, name)
                except BackupError:
                    checked[name] = None
            verified = checked[name]
            if verified is None:
                continue
            # Recheck the verified description; the listing may have changed.
            if kind == 'newer':
                if verified['layout'] != 'split' or verified['origin'] != origin:
                    continue
            elif verified['kind'] != 'pre-move':
                continue
            return name, kind
    return None


def _verified(folder):
    result=[]
    for item in list_backups(folder.path):
        try:
            with folder.folder(item['name'],private=True,listing=True) as child:_validate_layout(child,item)
        except (OSError,ValueError,sqlite3.Error):continue
        result.append(item)
    return result


@contextmanager
def _locked_destination(path, create=False):
    path=_canonical(path, 'destination_link')
    if not os.path.isdir(os.path.dirname(path)):
        raise BackupError('destination_missing')
    with ExitStack() as stack:
        try:
            parent=stack.enter_context(private.open_folder(os.path.dirname(path),private=False,writable=True))
            try:folder=parent.folder(os.path.basename(path),private=True,listing=True,writable=True)
            except FileNotFoundError:
                if not create:raise BackupError('not_backup') from None
                parent.mkdir(os.path.basename(path))
                folder=parent.folder(os.path.basename(path),private=True,listing=True,writable=True)
            stack.enter_context(folder)
            parent.sync()
            files.local_disk(folder)
            fd=folder.open_or_create(LOCK)
        except private.PrivateStorageError:
            raise BackupError('private' if create else 'not_backup') from None
        try:
            if not private.try_lock(fd):raise BackupError('backup_busy')
            yield folder
        finally:private.close_lock(fd)


def _directories(names, recorded=()):
    result={'','attachments','attachments/objects'}
    result.update(recorded)
    for name in names:
        parts=name.split('/')[:-1]
        result.update('/'.join(parts[:n]) for n in range(1,len(parts)+1))
    return sorted(result)


def _manifest_directories(manifest):
    return _directories(manifest['files'], manifest.get('directories', ()))


def _directory_identities(source):
    result={}
    for relative,reference in source['directories'].items():
        with files.open_directory(reference) as held:
            result[relative]=list(held.identity()[:2])
    return result


def _lock_identities(source):
    return {relative:list(private.file_identity(fd)[:2]) for relative,fd in source['locks'].items()}


def _source_metadata(source, cohort):
    identities, metadata, formats = {}, {}, {}
    for relative,reference in cohort.items():
        with ExitStack() as opened:
            fd=files.open_ref(reference,opened)
            identities[relative]=private.file_identity(fd)
            metadata[relative]=dict(size=os.fstat(fd).st_size,sha256=files.digest(fd),
                                    identity=list(identities[relative][:2]))
            if relative in source['databases']:formats[relative]=_header(fd)
            if private.file_identity(fd)!=identities[relative]:raise BackupError('changed')
    return identities,metadata,formats

def _unique_pairs(pairs):
    value={}
    for key,item in pairs:
        if key in value:raise ValueError('duplicate')
        value[key]=item
    return value


def _source_pins(source, cohort, stack):
    for relative, reference in cohort.items():
        with ExitStack() as opened:
            fd = files.open_ref(reference, opened)
            parent = files.subfolder(source['folder'], relative.split('/')[:-1], opened)
            policy = (reference.policy if isinstance(reference, files.FileRef) else
                      'sqlite_companion' if relative == 'managed-claude/registry.sqlite3-journal' else 'private')
            checked = files.open_source(parent, relative.split('/')[-1], policy)
            try:
                if private.file_identity(checked) != private.file_identity(fd):
                    raise BackupError('changed')
            finally:
                os.close(checked)


def _ownership_integer(text):
    if len(text)>40:raise ValueError('integer')
    return int(text)

def _owned_record(folder,name):
    try:
        value=json.loads(files.read(folder,name,16*1024*1024),object_pairs_hook=_unique_pairs,parse_int=_ownership_integer)
        if (set(value)!={'version','generation','name','identity','ordinal','files','directories'} or type(value['version']) is not int or value['version'] not in (1,2)
            or not re.fullmatch('[0-9a-f]{32}',value['generation'])
            or not isinstance(value['identity'],list) or len(value['identity'])!=2
            or any(type(part) is not int or part<0 for part in value['identity'])
            or type(value['ordinal']) is not int or not 0 < value['ordinal'] < 2**63
            or not isinstance(value['files'],list) or not isinstance(value['directories'],list)
            or name!=OWNED+value['generation']+'.json' or not NAME.fullmatch(value['name'])
            or not value['name'].endswith('-'+value['generation'][:8])):raise ValueError()
        if value['files']!=sorted(set(value['files'])) or value['directories']!=_directories(value['files'],value['directories'] if value['version']==2 else ()):raise ValueError()
        probe=dict(version=value['version'],ordinal=value['ordinal'],generation=value['generation'],kind='pre-move' if '-pre-move-' in value['name'] else 'manual',
                   created=value['name'][:8][:4]+'-'+value['name'][4:6]+'-'+value['name'][6:8]+'T'+value['name'][9:11]+':'+value['name'][11:13]+':'+value['name'][13:15]+'Z',
                   layout='split' if PARTNER in value['files'] else 'unsplit',origin=1 if PARTNER in value['files'] else None,
                   files={name:dict(size=0,sha256='0'*64) for name in value['files']},
                   formats={name:dict(application_id=0,user_version=0) for name in value['files'] if name in (HOST,LEDGER,PARTNER)})
        if value['version']==2:
            from duplum import backup_layout as layout
            for metadata in probe['files'].values():metadata['identity']=[0,0]
            probe.update(directories={path:[0,0] for path in value['directories']},locks={},skipped=[])
            if layout.ANCHOR in probe['files']:probe['locks'][layout.MANAGED_LOCK]=[0,0]
            journal=layout.NEW_CHAT+'/'+layout.NEW_CHAT_DATABASE
            if journal in probe['files']:probe['formats'][journal]=dict(application_id=0,user_version=0)
        decode(encode(probe))
        return value
    except (ValueError,TypeError,KeyError,AttributeError,RecursionError):raise BackupError('not_backup') from None


def _unlink(folder,name,expected=None):
    fd=folder.open(name,private=True,single_link=True)
    try:identity=expected if expected is not None else private.file_identity(fd)[:2]
    finally:os.close(fd)
    if folder.remove(name,lambda fd:private.file_identity(fd)[:len(identity)]==identity) not in ('removed','absent'):raise BackupError('changed')
    folder.sync()


def _cleanup(folder,on_event):
    for name in sorted(folder.names()):
        if not name.startswith(OWNED):continue
        try:record=_owned_record(folder,name)
        except BackupError:continue  # An unproven reservation remains untouched.
        partial=record['name']+'.partial'
        try:child=folder.folder(partial,private=True,listing=True)
        except FileNotFoundError:child=None
        if child is not None:
            with child,ExitStack() as stack:
                if child.identity()[1]!=record['identity'][1]:raise BackupError('not_backup')
                snapshot,pins=files.inventory(child,stack,pin=True)
                allowed=set(record['files'])|{'manifest.json',MANIFEST_TEMP}
                if not set(pins)<=allowed:raise BackupError('not_backup')
                for path,value in snapshot.items():
                    if isinstance(value,tuple) and len(value)==2 and isinstance(value[1],tuple):
                        if path not in record['directories']:
                            raise BackupError('not_backup')
                if 'manifest.json' in pins:
                    manifest=decode(files.read(child,'manifest.json'))
                    if (manifest['generation']!=record['generation'] or name_for(manifest)!=record['name'] or manifest['ordinal']!=record['ordinal'] or sorted(manifest['files'])!=record['files'] or _manifest_directories(manifest)!=record['directories']):raise BackupError('not_backup')
                    snapshot=_validate_layout(child,manifest)
            files.remove_tree(folder,partial,expected_snapshot=snapshot)
            if on_event:on_event('cleared_partial',{'name':record['name']})
        _unlink(folder,name)


def _removal_record(folder, receipt):
    fd = folder.open(receipt, private=True, single_link=True)
    try:
        identity = private.file_identity(fd)
        raw = os.read(fd, 16 * 1024 * 1024 + 1)
        if len(raw) > 16 * 1024 * 1024 or private.file_identity(fd) != identity:
            raise BackupError('not_backup')
    finally:
        os.close(fd)
    try:
        record = json.loads(raw, object_pairs_hook=_unique_pairs, parse_int=_ownership_integer)
        if set(record) != {'version', 'manifest', 'snapshot', 'pruning'} or type(record['version']) is not int or record['version'] != 1:
            raise ValueError()
        if type(record['pruning']) is not bool:
            raise ValueError()
        manifest = decode(encode(record['manifest']))
        if receipt != REMOVING + manifest['generation'] + '.json':
            raise ValueError()
        directories = set(_manifest_directories(manifest))
        paths = directories | set(manifest['files']) | {'manifest.json'}
        if not isinstance(record['snapshot'], dict) or set(record['snapshot']) != paths:
            raise ValueError()
        children = {path: set() for path in directories}
        for path in paths - {''}:
            children[os.path.dirname(path)].add(os.path.basename(path))
        snapshot = {}
        for path, value in record['snapshot'].items():
            file_identity = value[0] if path in directories else value
            if (not isinstance(file_identity, list) or len(file_identity) != 5
                    or any(type(part) is not int or part < 0 for part in file_identity)):
                raise ValueError()
            if path in directories:
                if not isinstance(value, list) or len(value) != 2 or value[1] != sorted(children[path]):
                    raise ValueError()
                snapshot[path] = (tuple(file_identity), tuple(value[1]))
            else:
                snapshot[path] = tuple(file_identity)
        return record, snapshot, identity
    except (ValueError, TypeError, KeyError, AttributeError, IndexError, RecursionError):
        raise BackupError('not_backup') from None


def _remaining_removal(child, planned):
    with ExitStack() as stack:
        current, _ = files.inventory(child, stack, ignore_noise=True)
    for path, value in current.items():
        previous = planned.get(path)
        if previous is None:
            raise BackupError('changed')
        directory = isinstance(value, tuple) and len(value) == 2 and isinstance(value[1], tuple)
        if directory:
            if (not isinstance(previous, tuple) or len(previous) != 2
                    or value[0][1] != previous[0][1] or not set(value[1]) <= set(previous[1])):
                raise BackupError('changed')
        elif value[1:] != previous[1:]:
            raise BackupError('changed')
    with ExitStack() as stack:
        full, _ = files.inventory(child, stack, allow_clutter=True)
    if not set(current) <= set(full):
        raise BackupError('changed')
    for path, value in full.items():
        directory = isinstance(value, tuple) and len(value) == 2 and isinstance(value[1], tuple)
        expected = current.get(path)
        if expected is None:
            name = os.path.basename(path)
            if directory or not (name == '.DS_Store' or name.startswith('._')):
                raise BackupError('changed')
        elif directory:
            names = tuple(name for name in value[1] if (path + '/' + name if path else name) in current)
            if value[0] != expected[0] or names != expected[1]:
                raise BackupError('changed')
        elif value != expected:
            raise BackupError('changed')
    return full


def _finish_removal(folder, receipt):
    record, planned, identity = _removal_record(folder, receipt)
    name = name_for(record['manifest'])
    hidden = name + '.removing'
    try:
        child = folder.folder(hidden, private=True, listing=True)
    except FileNotFoundError:
        try:
            child = folder.folder(name, private=True, listing=True)
        except FileNotFoundError:
            _unlink(folder, receipt, identity)
            return record
        with child:
            _remaining_removal(child, planned)
        private.publish_no_replace(folder, name, folder, hidden)
        folder.sync()
        child = folder.folder(hidden, private=True, listing=True)
    with child:
        snapshot = _remaining_removal(child, planned)
    files.remove_tree(folder, hidden, expected_snapshot=snapshot, allow_clutter=True)
    _unlink(folder, receipt, identity)
    return record


def _cleanup_removals(folder, on_event=None):
    completed = []
    for receipt in sorted(folder.names()):
        if not receipt.startswith(REMOVING):
            continue
        try:
            record, _, _ = _removal_record(folder, receipt)
        except (OSError, ValueError):
            continue
        manifest = record['manifest']
        if (manifest['kind'] == 'pre-move'
                and not any(item['kind'] == 'pre-move' and item['ordinal'] > manifest['ordinal']
                            for item in _verified(folder))):
            continue
        name = name_for(manifest)
        try:
            record = _finish_removal(folder, receipt)
        except (OSError, ValueError):
            if on_event:
                on_event('remove_interrupted', {'name': name, 'path': os.path.join(folder.path, name + '.removing')})
            continue
        completed.append(name)
        if record['pruning'] and on_event:
            on_event('removed_backup', {'name': name})
    return completed


def _remove_checked(folder, item, *, pruning=False):
    with folder.folder(item['name'], private=True, listing=True) as child:
        snapshot = _validate_layout(child, item)
    manifest = {key: value for key, value in item.items() if key != 'name'}
    receipt = REMOVING + manifest['generation'] + '.json'
    record = dict(version=1, manifest=manifest, snapshot=snapshot, pruning=pruning)
    temporary = receipt + '.preparing-' + secrets.token_hex(12)
    files.write(folder, temporary, encode(record))
    private.publish_no_replace(folder, temporary, folder, receipt)
    folder.sync()
    _finish_removal(folder, receipt)

def _prune(folder,on_event):
    good=_verified(folder)
    manual=sorted((x for x in good if x['kind']=='manual'),key=lambda x:x['ordinal'])
    for item in manual[:-3]:
        try:
            _remove_checked(folder,item,pruning=True)
        except (OSError, ValueError):
            if on_event:on_event('remove_interrupted',{'name':item['name'],'path':os.path.join(folder.path,item['name']+'.removing')})
            continue
        if on_event:on_event('removed_backup',{'name':item['name']})


def remove_backup(folder, name, *, state_dir=None):
    if not isinstance(name, str) or not NAME.fullmatch(name):
        raise BackupError('not_backup')
    folder = _canonical(folder, 'destination_link')
    state = _canonical(state_dir, 'destination_link') if state_dir is not None else None
    if state is not None:
        _restore_gate(state)
        _destination_preflight(state, folder)
    previous = os.umask(0o077)
    try:
        with (_command_lock(state) if state is not None else nullcontext()), _locked_destination(folder) as held:
            if state is not None:_restore_gate(state)
            good = _verified(held)
            for receipt in sorted(held.names()):
                if not receipt.startswith(REMOVING):
                    continue
                try:
                    record, _, _ = _removal_record(held, receipt)
                except (OSError, ValueError):
                    continue
                if name_for(record['manifest']) != name:
                    continue
                if not any(item['name'] != name for item in good):
                    raise BackupError('only_backup')
                manifest = record['manifest']
                if (manifest['kind'] == 'pre-move'
                        and not any(item['kind'] == 'pre-move' and item['ordinal'] > manifest['ordinal'] for item in good)):
                    raise BackupError('newest_pre_move')
                try:
                    _finish_removal(held, receipt)
                    return True
                except (OSError, KeyboardInterrupt, ValueError):
                    raise BackupError('remove_interrupted', path=os.path.join(folder, name + '.removing')) from None
            item = next((value for value in good if value['name'] == name), None)
            if item is None:
                read_manifest(os.path.join(folder, name))
                raise BackupError('damaged_backup', path=os.path.join(folder, name))
            if len(good) == 1:
                raise BackupError('only_backup')
            premove = sorted((value for value in good if value['kind'] == 'pre-move'), key=lambda value: value['ordinal'])
            if premove and name == premove[-1]['name']:
                raise BackupError('newest_pre_move')
            try:
                _remove_checked(held, item)
                return True
            except (OSError, KeyboardInterrupt, ValueError):
                remaining = name + '.removing' if os.path.isdir(os.path.join(folder, name + '.removing')) else name
                raise BackupError('remove_interrupted', path=os.path.join(folder, remaining)) from None
    finally:
        os.umask(previous)



def _published_path(destination,name,identity):
    try:matches=private.path_identity(destination)==identity
    except OSError:matches=False
    if not matches:raise BackupError('published_unconfirmed',folder=os.path.join(destination,name))
    return os.path.join(destination,name)

def _destination_preflight(state, destination):
    """Compare existing ancestors before any lock or folder creation."""
    try:
        with private.open_folder(state, private=True) as root, ExitStack() as stack:
            protected = []
            for parts in (('attachments',), ('attachments', 'objects'), ('duplum',),
                          ('managed-claude',), ('new-chat',)):
                try:
                    child = files.subfolder(root, parts, stack)
                except FileNotFoundError:
                    continue
                protected.append(child.identity()[:2])
            path = destination
            while True:
                parent = os.path.dirname(path)
                if os.path.basename(path).casefold() in ('attachments', 'duplum', 'managed-claude', 'new-chat'):
                    try:
                        with private.open_folder(parent) as ancestor:
                            if ancestor.identity()[:2] == root.identity()[:2]:
                                raise BackupError('source_overlap')
                    except FileNotFoundError:
                        pass
                try:
                    with private.open_folder(path) as candidate:
                        identity = candidate.identity()[:2]
                    try:
                        read_manifest(path)
                    except BackupError:
                        pass
                    else:
                        raise BackupError('destination_backup' if path == destination else 'destination_inside_backup')
                    if identity in protected or (path == destination and identity == root.identity()[:2]):
                        raise BackupError('source_overlap')
                except FileNotFoundError:
                    pass
                parent = os.path.dirname(path)
                if parent == path:
                    break
                path = parent
        if not os.path.isdir(os.path.dirname(destination)):
            raise BackupError('destination_missing')
    except FileNotFoundError:
        raise BackupError('missing') from None
    except OSError as error:
        if isinstance(error, BackupError):
            raise
        raise BackupError('private') from None


@contextmanager
def _command_lock(state):
    """Identify another backup before it is mistaken for a running host."""
    with private.open_folder(state, private=True, writable=True) as root:
        fd = root.open_or_create(COMMAND_LOCK)
        try:
            if not private.try_lock(fd):
                raise BackupError('backup_busy')
            yield
        finally:
            private.close_lock(fd)


def _restore_gate(state):
    try:
        storage.restore_gate(state)
    except storage.StorageError:
        raise BackupError('restore_pending') from None


def make_backup(state_dir, *, to=None, kind='manual', now=None, on_event=None, cohort=None):
    if kind not in ('manual','pre-move'):raise BackupError('kind')
    state = _canonical(state_dir, 'destination_link')
    _restore_gate(state)
    destination = _canonical(to if to is not None else os.path.join(state, 'backups'), 'destination_link')
    _destination_preflight(state, destination)
    current=now if now is not None else datetime.datetime.now(datetime.timezone.utc)
    if not isinstance(current,datetime.datetime) or current.tzinfo is None:raise BackupError('time')
    manifest=dict(version=2,generation=uuid.uuid4().hex,kind=kind,created=current.astimezone(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'))
    previous_mask=os.umask(0o077);published=False
    try:
        with _command_lock(state), (storage.check_pair_offline(state) if cohort is None else nullcontext(cohort)) as source, ExitStack() as stack:
            if source.get('_offline_active') is not True or _canonical(source['folder'].path)!=state:raise BackupError('verification')
            if not callable(source.get('verify')) or not {'directories','locks','databases','skipped'} <= source.keys():raise BackupError('verification')
            source['verify']()
            cohort=dict(source['files'])
            before,objects=files.inventory(source['objects'],stack,prefix='attachments/objects',pin=True,ignore_noise=True,attachment_names=True)
            cohort.update(objects)
            _source_pins(source,cohort,stack)
            directories=_directory_identities(source)
            locks=_lock_identities(source)
            identities,metadata,formats=_source_metadata(source,cohort)
            needed=sum(v['size'] for v in metadata.values());needed+=((needed+9)//10)+16384+len(metadata)*512
            space_path=destination if os.path.isdir(destination) else os.path.dirname(destination)
            try:
                with private.open_folder(space_path,private=space_path==destination) as space:files.local_disk(space)
            except private.PrivateStorageError:raise BackupError('private') from None
            free=shutil.disk_usage(space_path).free
            if free<needed:raise BackupError('space',needed=needed,free=free)
            manifest.update(layout='split' if PARTNER in cohort else 'unsplit',origin=source['report']['origin'],files=metadata,
                            formats=formats,directories=directories,locks=locks,skipped=sorted(source['skipped']))
            name=name_for(manifest);partial=name+'.partial'
            with _locked_destination(destination,True) as output:
                destination_identity=output.identity()[:2]
                if private.path_identity(destination)!=destination_identity:raise BackupError('changed')
                _cleanup(output,on_event)
                manifest['ordinal']=max((item['ordinal'] for item in list_backups(destination)),default=0)+1
                decode(encode(manifest))
                reservation=OWNED+manifest['generation']+'.json'
                output.mkdir(partial);output.sync()
                with output.folder(partial,private=True) as created:
                    partial_identity=list(created.identity()[:2])
                files.write(output,reservation,encode(dict(version=2,generation=manifest['generation'],name=name,identity=partial_identity,ordinal=manifest['ordinal'],files=sorted(manifest['files']),directories=_manifest_directories(manifest))));output.sync()
                try:
                    with output.folder(partial,private=True,listing=True,writable=True) as target:
                        for relative in _manifest_directories(manifest):
                            if relative:
                                with ExitStack() as created:files.subfolder(target,relative.split('/'),created,True)
                        for relative, reference in sorted(cohort.items()):
                            with ExitStack() as opened:
                                fd = files.open_ref(reference, opened)
                                parent = files.subfolder(target, relative.split('/')[:-1], opened, True)
                                files.copy(fd, parent, relative.split('/')[-1])
                                parent.sync()
                        target.sync()
                        if private.path_identity(destination)!=destination_identity:raise BackupError('changed')
                        _validate_layout(target,manifest)
                        after,_=files.inventory(source['objects'],stack,prefix='attachments/objects',ignore_noise=True,attachment_names=True)
                        if before!=after:raise BackupError('changed')
                        for relative, reference in cohort.items():
                            with ExitStack() as opened:
                                fd = files.open_ref(reference, opened)
                                if identities[relative] != private.file_identity(fd) or files.digest(fd) != metadata[relative]['sha256']:
                                    raise BackupError('changed')
                        _source_pins(source,cohort,stack)
                        if directories!=_directory_identities(source):raise BackupError('changed')
                        if locks!=_lock_identities(source):raise BackupError('changed')
                        source['verify']()
                        files.write(target,MANIFEST_TEMP,encode(manifest))
                        private.publish_no_replace(target,MANIFEST_TEMP,target,'manifest.json');target.sync()
                        _validate_layout(target,manifest)
                    if private.path_identity(destination)!=destination_identity:raise BackupError('changed')
                    identity=private.path_identity(os.path.join(output.path,partial))
                    private.publish_no_replace(output,partial,output,name)
                    try:output.sync()
                    except BaseException:
                        try:
                            if private.path_identity(os.path.join(output.path,name))!=identity:raise BackupError('changed')
                            record=_owned_record(output,reservation)
                            if record['generation']!=manifest['generation'] or record['identity']!=list(identity):raise BackupError('changed')
                            private.publish_no_replace(output,name,output,partial)
                            output.sync()
                        except BaseException:
                            published=True
                            raise BackupError('published_unconfirmed',folder=os.path.join(destination,name)) from None
                        raise
                    published=True
                    if private.path_identity(destination)!=destination_identity:raise BackupError('published_unconfirmed',folder=os.path.join(destination,name))
                    try:
                        _unlink(output,reservation)
                        _cleanup_removals(output, on_event)
                        _prune(output,on_event)
                    except BaseException:
                        # The new backup is already verified and durable. Keeping
                        # older backups/ownership metadata is safer than a false refusal.
                        pass
                except BaseException:
                    if not published:
                        try:_cleanup(output,None)
                        except OSError:pass
                    raise
        return _published_path(destination,name,destination_identity)
    except storage.StorageError as error:
        if published:return _published_path(destination,name,destination_identity)
        raise BackupError('restore_pending' if error.kind=='restore' else error.kind,**{key:getattr(error,key) for key in ('running','program','paths') if hasattr(error,key)}) from None
    except KeyboardInterrupt:
        if published:return _published_path(destination,name,destination_identity)
        raise BackupError('interrupted') from None
    except OSError as error:
        if isinstance(error,BackupError) and error.kind=='published_unconfirmed':raise
        if published:return _published_path(destination,name,destination_identity)
        if isinstance(error,BackupError):raise
        if error.errno==errno.ENOSPC:raise BackupError('space',needed=locals().get('needed'),filled=True) from None
        raise BackupError('verification') from None
    except (ValueError,TypeError,sqlite3.Error):
        if published:return _published_path(destination,name,destination_identity)
        raise BackupError('verification') from None
    except BaseException:
        if published:return _published_path(destination,name,destination_identity)
        raise
    finally:os.umask(previous_mask)
