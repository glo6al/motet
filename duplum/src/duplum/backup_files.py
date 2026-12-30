"""Held-folder backup I/O; no SQL, product startup or source-file writes."""
import ctypes
import errno
import hashlib
import os
import re
import stat
import sys
from collections import namedtuple
from contextlib import ExitStack, contextmanager
from duplum import private_storage as private
from duplum.backup_manifest import BackupError

BLOCK = 1024*1024
FileRef = namedtuple('FileRef', 'root parts identity parents policy', defaults=('private',))
DirectoryRef = namedtuple('DirectoryRef', 'root name facts')


@contextmanager
def open_directory(reference):
    """Borrow a pinned folder or check one run folder without retaining it."""
    if not isinstance(reference, DirectoryRef):
        yield reference
        return
    with reference.root.folder(reference.name,private=True,listing=True) as folder:
        if folder.identity()[:2]!=reference.facts[:2]:
            raise BackupError('changed')
        yield folder


def open_source(folder, name, policy='private'):
    """Use the same held-descriptor rule for SQLite's generated companions."""
    if policy == 'sqlite_companion':
        from duplum.storage import _private_companion
        return _private_companion(folder, name)
    if policy != 'private':
        raise BackupError('changed')
    return folder.open(name, private=True, single_link=True)


def open_ref(value, stack):
    """Borrow a database descriptor, or open one metadata-attested object."""
    if isinstance(value, int):return value
    folder=value.root
    if folder.identity()[:2]!=value.parents[0]:raise BackupError('changed')
    for part,identity in zip(value.parts[:-1],value.parents[1:]):
        folder=stack.enter_context(folder.folder(part,private=True,listing=True))
        if folder.identity()[:2]!=identity:raise BackupError('changed')
    fd=open_source(folder,value.parts[-1],value.policy)
    stack.callback(os.close,fd)
    if private.file_identity(fd)!=value.identity:raise BackupError('changed')
    return fd


def blocks(fd):
    size=os.fstat(fd).st_size
    os.lseek(fd,0,os.SEEK_SET)
    while size:
        block=os.read(fd,min(BLOCK,size))
        if not block:raise BackupError('changed')
        size-=len(block)
        yield block
    if os.read(fd,1):raise BackupError('changed')


def digest(fd):
    value=hashlib.sha256()
    for block in blocks(fd):value.update(block)
    return value.hexdigest()


def write_all(fd,raw):
    view=memoryview(raw)
    while view:
        count=os.write(fd,view)
        if count<=0:raise OSError(errno.EIO,'backup write failed')
        view=view[count:]


def read(folder,name,limit=16*1024*1024):
    fd=folder.open(name,private=True,single_link=True)
    try:
        chunks=[];size=0
        while True:
            block=os.read(fd,min(BLOCK,limit+1-size))
            if not block: return b''.join(chunks)
            chunks.append(block);size+=len(block)
            if size>limit: raise BackupError('not_backup')
    finally:os.close(fd)


def write(folder,name,raw):
    fd=folder.create(name)
    try:
        write_all(fd,raw)
        os.fsync(fd)
    finally:os.close(fd)


def copy(fd,folder,name):
    target=folder.create(name)
    try:
        for block in blocks(fd):write_all(target,block)
        os.fsync(target)
    finally:os.close(target)


def subfolder(root,parts,stack,create=False):
    folder=root
    for part in parts:
        try:child=folder.folder(part,private=True,listing=True,writable=create)
        except FileNotFoundError:
            if not create:raise
            folder.mkdir(part);folder.sync()
            child=folder.folder(part,private=True,listing=True,writable=True)
        folder=stack.enter_context(child)
    return folder


def _clutter(name):
    return name=='.DS_Store' or name.startswith('._')


def inventory(root,stack,*,prefix='',pin=False,ignore_noise=False,attachment_names=False,allow_clutter=False):
    """No-follow cohort walk with identities and exact child-name sets."""
    snapshot={};files={}
    def walk(folder,path,parents):
        names=[];strays=[]
        for name in sorted(folder.names()):
            relative=path+'/'+name if path else name
            noise=_clutter(name)
            regular=stat.S_ISREG(folder.child_stat(name).st_mode)
            if noise and (ignore_noise or allow_clutter):
                if not regular:
                    strays.append(relative)
                    continue
                if ignore_noise:continue
            elif attachment_names and (not regular or not re.fullmatch(r'[0-9a-f]{32}',name)):
                strays.append(relative)
                continue
            names.append(name)
        if strays:raise BackupError('stray',paths=tuple(strays))
        identity=folder.identity()
        snapshot[path]=(identity[:2] if attachment_names else identity,tuple(names))
        for name in names:
            info=folder.child_stat(name)
            relative=path+'/'+name if path else name
            if stat.S_ISDIR(info.st_mode):
                with folder.folder(name,private=True,listing=True) as child:
                    walk(child,relative,parents+(child.identity()[:2],))
            else:
                fd=folder.open(name,private=not (allow_clutter and _clutter(name)),single_link=True)
                try:
                    snapshot[relative]=private.file_identity(fd)
                    if pin:
                        local=relative[len(prefix)+1:] if prefix else relative
                        files[relative]=FileRef(root,tuple(local.split('/')),snapshot[relative],parents)
                finally:os.close(fd)
    walk(root,prefix,(root.identity()[:2],))
    return snapshot,files


def remove_tree(parent, name, *, expected_snapshot, allow_clutter=False):
    """Validate the whole tree, then delete attested entries with bounded handles."""
    if not isinstance(expected_snapshot, dict) or '' not in expected_snapshot:
        raise BackupError('changed')
    with ExitStack() as stack:
        root = stack.enter_context(parent.folder(name, private=True, listing=True, writable=True))
        observed = set()

        def is_directory(value):
            return isinstance(value, tuple) and len(value) == 2 and isinstance(value[1], tuple)

        def hold(folder, relative):
            expected = expected_snapshot.get(relative)
            if not is_directory(expected):
                raise BackupError('changed')
            names = tuple(sorted(folder.names()))
            if folder.identity() != expected[0] or names != expected[1]:
                raise BackupError('changed')
            observed.add(relative)
            for entry in names:
                path = relative + '/' + entry if relative else entry
                value = expected_snapshot.get(path)
                if value is None:
                    raise BackupError('changed')
                if is_directory(value):
                    with folder.folder(entry, private=True, listing=True, writable=True) as child:
                        hold(child, path)
                else:
                    fd = folder.open(entry, private=not (allow_clutter and _clutter(entry)), single_link=True)
                    try:
                        if private.file_identity(fd) != value:
                            raise BackupError('changed')
                    finally:
                        os.close(fd)
                    observed.add(path)

        hold(root, '')
        if observed != set(expected_snapshot):
            raise BackupError('changed')
        if not os.path.samestat(parent.child_stat(name), root.stat()):
            raise BackupError('changed')

        if 'manifest.json' in expected_snapshot:
            result=root.remove('manifest.json',lambda fd:private.file_identity(fd)==expected_snapshot['manifest.json'])
            if result!='removed':raise BackupError('changed')
            root.sync()

        def delete(folder, relative):
            for entry in expected_snapshot[relative][1]:
                path = relative + '/' + entry if relative else entry
                if path=='manifest.json':continue
                value = expected_snapshot[path]
                if is_directory(value):
                    with folder.folder(entry, private=True, listing=True, writable=True) as child:
                        if child.identity()!=value[0] or tuple(sorted(child.names()))!=value[1]:
                            raise BackupError('changed')
                        delete(child, path)
                        if not os.path.samestat(folder.child_stat(entry), child.stat()):
                            raise BackupError('changed')
                    folder.rmdir(entry)
                else:
                    result = folder.remove(entry, lambda fd, identity=value: private.file_identity(fd) == identity)
                    if result != 'removed':
                        raise BackupError('changed')
            folder.sync()

        delete(root, '')
        if not os.path.samestat(parent.child_stat(name), root.stat()):
            raise BackupError('changed')
        root.close()
        parent.rmdir(name)
        parent.sync()


def local_disk(folder):
    if private.WIN:
        if folder.file_system() not in ('NTFS','ReFS','FAT32','exFAT'):raise BackupError('local_disk')
        return
    if sys.platform=='darwin':
        from duplum.continuation_storage import _darwin_facts, _MNT_LOCAL
        try:_, flags=_darwin_facts(folder._fd)
        except OSError:raise BackupError('local_disk') from None
        if not flags & _MNT_LOCAL:raise BackupError('local_disk')
        return
    if not sys.platform.startswith('linux') or ctypes.sizeof(ctypes.c_void_p)!=8:raise BackupError('local_disk')
    library=ctypes.CDLL(None,use_errno=True)
    call=getattr(library,'fstatfs',None)
    if call is None:raise BackupError('local_disk')
    buffer=ctypes.create_string_buffer(4096)
    call.argtypes=[ctypes.c_int,ctypes.c_void_p];call.restype=ctypes.c_int
    if call(folder._fd,buffer):raise BackupError('local_disk')
    kind=int.from_bytes(bytes(buffer)[:ctypes.sizeof(ctypes.c_long)],sys.byteorder)&0xffffffff
    if kind not in (0xEF53,0x58465342,0x9123683e,0x01021994,0x2fc12fc1):raise BackupError('local_disk')
