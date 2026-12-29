"""Held-folder backup I/O; no SQL, product startup or source-file writes."""
import ctypes
import errno
import hashlib
import os
import stat
import sys
from contextlib import ExitStack
from duplum import private_storage as private
from duplum.backup_manifest import BackupError

BLOCK = 1024*1024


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


def inventory(root,stack,*,prefix='',pin=False):
    """No-follow cohort walk with identities and exact child-name sets."""
    snapshot={};files={}
    def walk(folder,path):
        names=sorted(folder.names())
        snapshot[path]=(folder.identity(),tuple(names))
        for name in names:
            info=folder.child_stat(name)
            relative=path+'/'+name if path else name
            if stat.S_ISDIR(info.st_mode):
                child=stack.enter_context(folder.folder(name,private=True,listing=True))
                walk(child,relative)
            else:
                fd=folder.open(name,private=True,single_link=True)
                snapshot[relative]=private.file_identity(fd)
                if pin:
                    files[relative]=fd;stack.callback(os.close,fd)
                else:os.close(fd)
    walk(root,prefix)
    return snapshot,files


def remove_tree(parent, name, *, expected_snapshot):
    """Delete only the caller's validated entries, after holding their whole tree."""
    if not isinstance(expected_snapshot, dict) or '' not in expected_snapshot:
        raise BackupError('changed')
    with ExitStack() as stack:
        root = stack.enter_context(parent.folder(name, private=True, listing=True, writable=True))
        directories = {}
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
            directories[relative] = folder
            observed.add(relative)
            for entry in names:
                path = relative + '/' + entry if relative else entry
                value = expected_snapshot.get(path)
                if value is None:
                    raise BackupError('changed')
                if is_directory(value):
                    child = stack.enter_context(folder.folder(entry, private=True, listing=True, writable=True))
                    hold(child, path)
                else:
                    fd = folder.open(entry, private=True, single_link=True)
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

        def delete(folder, relative):
            for entry in expected_snapshot[relative][1]:
                path = relative + '/' + entry if relative else entry
                value = expected_snapshot[path]
                if is_directory(value):
                    child = directories[path]
                    delete(child, path)
                    if not os.path.samestat(folder.child_stat(entry), child.stat()):
                        raise BackupError('changed')
                    child.close()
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
