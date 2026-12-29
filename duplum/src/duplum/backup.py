"""Explicit offline byte backups; ordinary startup never imports this writer."""
from contextlib import ExitStack, closing, contextmanager, nullcontext
import datetime
import errno
import json
import os
import re
import shutil
import sqlite3
import uuid
from duplum import private_storage as private, storage
from duplum import backup_files as files
from duplum.backup_manifest import BackupError, decode, encode, name_for, NAME, HOST, LEDGER, PARTNER, ORIGIN
LOCK = '.backup.lock'
OWNED = '.backup-owned-'
MANIFEST_TEMP = 'manifest.json.preparing'


def _canonical(path):
    path=os.path.abspath(os.fspath(path))
    if os.path.realpath(path)!=path:raise BackupError('private')
    return path


def read_manifest(path):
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
        with private.open_folder(_canonical(folder),private=True,listing=True) as held:
            result=[]
            for name in sorted(held.names()):
                if not NAME.fullmatch(name):continue
                try:value=read_manifest(os.path.join(held.path,name))
                except BackupError:continue
                result.append(dict(value,name=name))
            return result
    except FileNotFoundError:return []
    except OSError as error:
        if isinstance(error,BackupError):raise
        raise BackupError('private') from None


def _header(fd):
    os.lseek(fd,0,os.SEEK_SET);raw=os.read(fd,100)
    if len(raw)!=100 or raw[:16]!=b'SQLite format 3\0' or raw[18:20]!=b'\1\1':raise BackupError('verification')
    return dict(application_id=int.from_bytes(raw[68:72],'big'),user_version=int.from_bytes(raw[60:64],'big'))


def _validate_layout(folder, manifest):
    with ExitStack() as stack:
        snapshot,pins=files.inventory(folder,stack,pin=True)
        expected=set(manifest['files'])|({'manifest.json'} if 'manifest.json' in pins else set())
        if set(pins)!=expected:raise BackupError('verification')
        dirs={'','attachments','attachments/objects'}|({'duplum'} if manifest['layout']=='split' else set())
        for name in manifest['files']:
            parts=name.split('/')[:-1]
            dirs.update('/'.join(parts[:n]) for n in range(1,len(parts)+1))
        actual={name for name,value in snapshot.items() if isinstance(value,tuple) and len(value)==2 and isinstance(value[1],tuple)}
        if actual!=dirs:raise BackupError('verification')
        for name,metadata in manifest['files'].items():
            fd=pins[name]
            if os.fstat(fd).st_size!=metadata['size'] or files.digest(fd)!=metadata['sha256']:raise BackupError('verification')
        for name,header in manifest['formats'].items():
            if _header(pins[name])!=header:raise BackupError('verification')
            path=os.path.join(folder.path,*name.split('/'))
            identity=private.file_identity(pins[name])[:2]
            if private.path_identity(path)!=identity:raise BackupError('changed')
            with closing(storage._connect(path,readonly=True,immutable=True)) as db:
                if private.path_identity(path)!=identity:raise BackupError('changed')
                operations=storage.StorageOperations(db)
                if operations.integrity_check().fetchmany(2)!=[('ok',)]:raise BackupError('verification')
                if operations.application_id_schema().fetchone()[0] & 0xffffffff != header['application_id']:raise BackupError('verification')
                if operations.user_version_schema().fetchone()[0] & 0xffffffff != header['user_version']:raise BackupError('verification')
                if name==HOST:
                    marker=storage.read_host_marker(db)
                    if manifest['layout']=='split':
                        if marker is None or marker['origin']!=manifest['origin'] or marker['state']!='split':raise BackupError('verification')
                    elif marker is not None:raise BackupError('verification')
                if name==PARTNER:
                    marker=storage._read_meta(db)
                    if marker['origin']!=manifest['origin'] or marker['state']!='split':raise BackupError('verification')
        if manifest['layout']=='split':
            os.lseek(pins[ORIGIN],0,os.SEEK_SET)
            if json.loads(os.read(pins[ORIGIN],513))!=dict(version=1,origin=manifest['origin']):raise BackupError('verification')
        return snapshot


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
    path=_canonical(path)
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


def _directories(names):
    result={'','attachments','attachments/objects'}
    for name in names:
        parts=name.split('/')[:-1]
        result.update('/'.join(parts[:n]) for n in range(1,len(parts)+1))
    return sorted(result)

def _unique_pairs(pairs):
    value={}
    for key,item in pairs:
        if key in value:raise ValueError('duplicate')
        value[key]=item
    return value


def _source_pins(source,cohort,stack):
    for relative,fd in cohort.items():
        parent=files.subfolder(source['folder'],relative.split('/')[:-1],stack)
        checked=parent.open(relative.split('/')[-1],private=True,single_link=True)
        try:
            if private.file_identity(checked)!=private.file_identity(fd):raise BackupError('changed')
        finally:os.close(checked)


def _ownership_integer(text):
    if len(text)>40:raise ValueError('integer')
    return int(text)

def _owned_record(folder,name):
    try:
        value=json.loads(files.read(folder,name,16*1024*1024),object_pairs_hook=_unique_pairs,parse_int=_ownership_integer)
        if (set(value)!={'version','generation','name','identity','ordinal','files','directories'} or type(value['version']) is not int or value['version']!=1
            or not re.fullmatch('[0-9a-f]{32}',value['generation'])
            or not isinstance(value['identity'],list) or len(value['identity'])!=2
            or any(type(part) is not int or part<0 for part in value['identity'])
            or type(value['ordinal']) is not int or not 0 < value['ordinal'] < 2**63
            or not isinstance(value['files'],list) or not isinstance(value['directories'],list)
            or name!=OWNED+value['generation']+'.json' or not NAME.fullmatch(value['name'])
            or not value['name'].endswith('-'+value['generation'][:8])):raise ValueError()
        if value['files']!=sorted(set(value['files'])) or value['directories']!=_directories(value['files']):raise ValueError()
        probe=dict(version=1,ordinal=value['ordinal'],generation=value['generation'],kind='pre-move' if '-pre-move-' in value['name'] else 'manual',
                   created=value['name'][:8][:4]+'-'+value['name'][4:6]+'-'+value['name'][6:8]+'T'+value['name'][9:11]+':'+value['name'][11:13]+':'+value['name'][13:15]+'Z',
                   layout='split' if PARTNER in value['files'] else 'unsplit',origin=1 if PARTNER in value['files'] else None,
                   files={name:dict(size=0,sha256='0'*64) for name in value['files']},
                   formats={name:dict(application_id=0,user_version=0) for name in value['files'] if name in (HOST,LEDGER,PARTNER)})
        decode(encode(probe))
        return value
    except (ValueError,TypeError,KeyError,AttributeError,RecursionError):raise BackupError('not_backup') from None


def _unlink(folder,name):
    fd=folder.open(name,private=True,single_link=True)
    try:identity=private.file_identity(fd)[:2]
    finally:os.close(fd)
    if folder.remove(name,lambda fd:private.file_identity(fd)[:2]==identity) not in ('removed','absent'):raise BackupError('changed')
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
                if list(child.identity()[:2])!=record['identity']:raise BackupError('not_backup')
                snapshot,pins=files.inventory(child,stack,pin=True)
                allowed=set(record['files'])|{'manifest.json',MANIFEST_TEMP}
                if not set(pins)<=allowed:raise BackupError('not_backup')
                for path,value in snapshot.items():
                    if isinstance(value,tuple) and len(value)==2 and isinstance(value[1],tuple):
                        if path not in record['directories']:
                            raise BackupError('not_backup')
                if 'manifest.json' in pins:
                    manifest=decode(files.read(child,'manifest.json'))
                    if (manifest['generation']!=record['generation'] or name_for(manifest)!=record['name'] or manifest['ordinal']!=record['ordinal'] or sorted(manifest['files'])!=record['files']):raise BackupError('not_backup')
                    snapshot=_validate_layout(child,manifest)
            files.remove_tree(folder,partial,expected_snapshot=snapshot)
            if on_event:on_event('cleared_partial',{'name':record['name']})
        _unlink(folder,name)


def _remove_checked(folder,item):
    with folder.folder(item['name'],private=True,listing=True) as child:snapshot=_validate_layout(child,item)
    files.remove_tree(folder,item['name'],expected_snapshot=snapshot)


def _prune(folder,on_event):
    good=_verified(folder)
    manual=sorted((x for x in good if x['kind']=='manual'),key=lambda x:x['ordinal'])
    for item in manual[:-3]:
        _remove_checked(folder,item)
        if on_event:on_event('removed_backup',{'name':item['name']})


def remove_backup(folder,name):
    if not isinstance(name,str) or not NAME.fullmatch(name):raise BackupError('not_backup')
    with _locked_destination(folder) as held:
        good=_verified(held);item=next((v for v in good if v['name']==name),None)
        if item is None:raise BackupError('not_backup')
        if len(good)==1:raise BackupError('only_backup')
        premove=sorted((v for v in good if v['kind']=='pre-move'),key=lambda v:v['ordinal'])
        if premove and item['name']==premove[-1]['name']:raise BackupError('newest_pre_move')
        _remove_checked(held,item)
        return True



def _published_path(destination,name,identity):
    try:matches=private.path_identity(destination)==identity
    except OSError:matches=False
    if not matches:raise BackupError('published_unconfirmed',folder=os.path.join(destination,name))
    return os.path.join(destination,name)

def make_backup(state_dir, *, to=None, kind='manual', now=None, on_event=None, cohort=None):
    if kind not in ('manual','pre-move'):raise BackupError('kind')
    state=_canonical(state_dir);destination=_canonical(to if to is not None else os.path.join(state,'backups'))
    if destination==state or any(destination==os.path.join(state,p) or destination.startswith(os.path.join(state,p)+os.sep) for p in ('attachments','duplum')):
        raise BackupError('private')
    current=now if now is not None else datetime.datetime.now(datetime.timezone.utc)
    if not isinstance(current,datetime.datetime) or current.tzinfo is None:raise BackupError('time')
    manifest=dict(version=1,generation=uuid.uuid4().hex,kind=kind,created=current.astimezone(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'))
    previous_mask=os.umask(0o077);published=False
    try:
        with (storage.check_pair_offline(state) if cohort is None else nullcontext(cohort)) as source,ExitStack() as stack:
            if source.get('_offline_active') is not True or _canonical(source['folder'].path)!=state:raise BackupError('verification')
            cohort=dict(source['files'])
            before,objects=files.inventory(source['objects'],stack,prefix='attachments/objects',pin=True)
            cohort.update(objects)
            _source_pins(source,cohort,stack)
            identities={name:private.file_identity(fd) for name,fd in cohort.items()}
            metadata={name:dict(size=os.fstat(fd).st_size,sha256=files.digest(fd)) for name,fd in cohort.items()}
            needed=sum(v['size'] for v in metadata.values());needed+=((needed+9)//10)+16384+len(metadata)*512
            space_path=destination if os.path.isdir(destination) else os.path.dirname(destination)
            try:
                with private.open_folder(space_path,private=space_path==destination) as space:files.local_disk(space)
            except private.PrivateStorageError:raise BackupError('private') from None
            free=shutil.disk_usage(space_path).free
            if free<needed:raise BackupError('space',needed=needed,free=free)
            manifest.update(layout='split' if PARTNER in cohort else 'unsplit',origin=source['report']['origin'],files=metadata,
                            formats={name:_header(fd) for name,fd in cohort.items() if name in (HOST,LEDGER,PARTNER)})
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
                files.write(output,reservation,encode(dict(version=1,generation=manifest['generation'],name=name,identity=partial_identity,ordinal=manifest['ordinal'],files=sorted(manifest['files']),directories=_directories(manifest['files']))));output.sync()
                try:
                    with output.folder(partial,private=True,listing=True,writable=True) as target,ExitStack() as tree:
                        files.subfolder(target,['attachments','objects'],tree,True)
                        for relative,fd in sorted(cohort.items()):
                            parent=files.subfolder(target,relative.split('/')[:-1],tree,True)
                            files.copy(fd,parent,relative.split('/')[-1]);parent.sync()
                        target.sync()
                        if private.path_identity(destination)!=destination_identity:raise BackupError('changed')
                        _validate_layout(target,manifest)
                        after,_=files.inventory(source['objects'],stack,prefix='attachments/objects')
                        if before!=after:raise BackupError('changed')
                        for relative,fd in cohort.items():
                            if identities[relative]!=private.file_identity(fd) or files.digest(fd)!=metadata[relative]['sha256']:
                                raise BackupError('changed')
                        _source_pins(source,cohort,stack)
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
        raise BackupError(error.kind,**{key:getattr(error,key) for key in ('running','program') if hasattr(error,key)}) from None
    except KeyboardInterrupt:
        if published:return _published_path(destination,name,destination_identity)
        raise BackupError('interrupted') from None
    except OSError as error:
        if isinstance(error,BackupError) and error.kind=='published_unconfirmed':raise
        if published:return _published_path(destination,name,destination_identity)
        if isinstance(error,BackupError):raise
        if error.errno==errno.ENOSPC:raise BackupError('space',needed=locals().get('needed',0),free=0) from None
        raise BackupError('verification') from None
    except (ValueError,TypeError,sqlite3.Error):
        if published:return _published_path(destination,name,destination_identity)
        raise BackupError('verification') from None
    except BaseException:
        if published:return _published_path(destination,name,destination_identity)
        raise
    finally:os.umask(previous_mask)
