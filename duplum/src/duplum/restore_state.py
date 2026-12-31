"""Read-only restore intent discovery; never opens record databases."""
from collections import namedtuple
import datetime
import hashlib
import json
import os
import re
import stat
from types import MappingProxyType
from duplum import private_storage as private
NAME = re.compile(r'[0-9]{8}T[0-9]{6}Z-(manual|pre-move)-[0-9a-f]{8}\Z')

JOURNAL='restore.json'
LIMIT=16*1024*1024
MAX_INVENTORY=4096
Pending=namedtuple('Pending','version restore_id revision created backup_name backup_generation backup_manifest_sha256 set_aside stage original planned progress_identity root_identity')
Session=namedtuple('Session','intent digest progress progress_identity root_identity identity pending')
Receipt=namedtuple('Receipt','pending identity digest root_identity')
OPERATIONS=frozenset({'aside.prepare','aside.done','place.prepare','place.done','undo.begin','park.prepare','park.done','undo.prepare','undo.done','placed','undone'})


class RestoreError(OSError):
    def __init__(self,code,**details):
        super().__init__(code)
        self.code,self.details=code,MappingProxyType(details)


def encode(value):
    if hasattr(value,'_asdict'):value=value._asdict()
    return (json.dumps(value,sort_keys=True,separators=(',',':'),allow_nan=False)+'\n').encode('ascii')


def _json(raw):
    def pairs(items):
        result={}
        for key,value in items:
            if key in result:raise ValueError()
            result[key]=value
        return result
    def integer(text):
        if len(text)>20:raise ValueError()
        return int(text)
    if not isinstance(raw,bytes) or len(raw)>LIMIT:raise ValueError()
    return json.loads(raw.decode('ascii'),object_pairs_hook=pairs,parse_int=integer)


def relative(value):
    return isinstance(value,str) and bool(value) and all(re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,127}',part) and part not in ('.','..') for part in value.split('/'))


def _identity(value):
    return isinstance(value,list) and len(value) in (2,5) and all(type(x)is int and x>=0 for x in value)


def decode(raw):
    try:
        value=_json(raw)
        if not isinstance(value,dict) or set(value)!=set(Pending._fields):raise ValueError()
        if type(value['version'])is not int or value['version']!=2 or value['revision']!=1 or type(value['revision'])is not int or value['stage']!='begun':raise ValueError()
        for key,pattern in (('restore_id','[0-9a-f]{32}'),('backup_generation','[0-9a-f]{32}'),('backup_manifest_sha256','[0-9a-f]{64}')):
            if not isinstance(value[key],str) or not re.fullmatch(pattern,value[key]):raise ValueError()
        if not isinstance(value['created'],str) or not re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z',value['created']):raise ValueError()
        datetime.datetime.strptime(value['created'],'%Y-%m-%dT%H:%M:%SZ')
        if not isinstance(value['backup_name'],str) or not NAME.fullmatch(value['backup_name']) or not value['backup_name'].endswith('-'+value['backup_generation'][:8]):raise ValueError()
        datetime.datetime.strptime(value['backup_name'][:16],'%Y%m%dT%H%M%SZ')
        if value['set_aside']!=value['created'].replace('-','').replace(':','')+'-'+value['restore_id']:raise ValueError()
        if any(not _identity(value[key]) or len(value[key])!=2 for key in ('root_identity','progress_identity')):raise ValueError()
        for key in ('original','planned'):
            if not isinstance(value[key],dict) or len(value[key])>MAX_INVENTORY:raise ValueError()
            for path,entry in value[key].items():
                if not relative(path):raise ValueError()
                if entry is None and key=='original':continue
                if not isinstance(entry,dict) or set(entry)!={'kind','identity','size','sha256'} or entry['kind'] not in ('file','directory') or not _identity(entry['identity']) or type(entry['size'])is not int or entry['size']<0 or not isinstance(entry['sha256'],str) or not re.fullmatch('[0-9a-f]{64}',entry['sha256']):raise ValueError()
        if not set(value['planned'])<=set(value['original']):raise ValueError()
        return Pending(**value)
    except (ValueError,TypeError,UnicodeError,KeyError,AttributeError,OverflowError,RecursionError):raise RestoreError('journal') from None


def _read(root,name):
    try:fd=root.open(name,private=True,single_link=True)
    except FileNotFoundError:return None
    try:
        identity=private.file_identity(fd);raw=bytearray()
        while len(raw)<=LIMIT:
            block=os.read(fd,min(65536,LIMIT+1-len(raw)))
            if not block:break
            raw.extend(block)
        if private.file_identity(fd)!=identity or len(raw)>LIMIT:raise RestoreError('changed')
        return bytes(raw),identity
    finally:os.close(fd)


def read_root(root):
    value=_read(root,JOURNAL)
    if value is None:return None
    raw,identity=value
    return Receipt(decode(raw),identity,hashlib.sha256(raw).hexdigest(),root.identity()[:2])


def _decode_receipt(raw,name,digest,intent):
    entry=_json(raw)
    if not isinstance(entry,dict) or set(entry)!={'intent','operation','relative','metadata'} or entry['intent']!=digest or entry['operation'] not in OPERATIONS or not isinstance(entry['metadata'],dict):raise RestoreError('journal')
    operation,path=entry['operation'],entry['relative']
    if path not in intent['original'] and not (path=='' and operation in ('undo.begin','placed','undone')):raise RestoreError('journal')
    if name!=hashlib.sha256((operation+'\0'+path).encode()).hexdigest()+'.json':raise RestoreError('journal')
    if operation.startswith('place.') and path not in intent['planned']:raise RestoreError('journal')
    metadata=entry['metadata']
    if operation in ('undo.begin','placed','undone'):
        if metadata:raise RestoreError('journal')
    elif set(metadata)!={'source','target','kind','identity','size','sha256'} or not relative(metadata['source']) or not relative(metadata['target']) or metadata['kind'] not in ('file','directory','absent') or (metadata['kind']=='absent' and (metadata['identity'] is not None or type(metadata['size'])is not int or metadata['size']!=0 or metadata['sha256'] is not None)) or (metadata['kind']!='absent' and (not _identity(metadata['identity']) or type(metadata['size'])is not int or metadata['size']<0 or not isinstance(metadata['sha256'],str) or not re.fullmatch('[0-9a-f]{64}',metadata['sha256']))):raise RestoreError('journal')
    return {key:entry[key] for key in ('operation','relative','metadata')}


def decode_receipt(raw,name,digest,intent):
    try:return _decode_receipt(raw,name,digest,intent)
    except RestoreError:raise
    except (ValueError,TypeError,KeyError,UnicodeError,AttributeError,RecursionError):raise RestoreError('journal') from None


def receipt_set(folder,digest,intent):
    result=[]
    try:child=folder.folder('receipts',private=True,listing=True)
    except FileNotFoundError:return ()
    with child:
        for name in _names(child):
            if name.startswith('.receipt-'):continue
            value=_read(child,name)
            if value is None:raise RestoreError('changed')
            result.append(decode_receipt(value[0],name,digest,intent))
    return tuple(result)


def stage(intent,receipts):
    values={(item['operation'],item['relative']):item['metadata'] for item in receipts}
    done=set(values)
    for (operation,path),metadata in values.items():
        if operation.endswith('.done') and values.get((operation[:-5]+'.prepare',path))!=metadata:raise RestoreError('journal')
        if operation=='undo.done' and ('park.done',path) not in done:raise RestoreError('journal')
    if ('undone','') in done and ('undo.begin','') not in done:raise RestoreError('journal')
    if ('placed','') in done and (any(('aside.done',path) not in done for path in intent['original']) or any(('place.done',path) not in done for path in intent['planned'])):raise RestoreError('journal')
    if ('undone','') in done:
        if any(('undo.done',path) not in done for path in intent['original']):raise RestoreError('journal')
        return 'undone'
    if ('undo.begin','') in done:return 'undoing'
    if not intent['original']:return 'begun'
    if any(('aside.done',path) not in done for path in intent['original']):return 'begun'
    if any(('place.done',path) not in done for path in intent['planned']):return 'set_aside'
    return 'placed' if ('placed','') in done else 'set_aside'


def _names(folder):
    result=[]
    for name in folder.names():
        if name == '.DS_Store' or name.startswith('._'):
            if not stat.S_ISREG(folder.child_stat(name).st_mode):raise RestoreError('journal')
            continue
        result.append(name)
    return sorted(result)


def find(root,observed=False):
    marker=read_root(root);sessions=[]
    try:aside=root.folder('restore-set-aside',private=True,listing=True)
    except FileNotFoundError:
        if marker is not None or observed:raise RestoreError('journal')
        return None
    with aside:
        for name in _names(aside):
            with aside.folder(name,private=True,listing=True) as folder:
                item=_read(folder,'intent.json')
                if item is None:
                    # Unpublished setup has no authority to touch any records.
                    if not any(not leaf.startswith('.intent-') for leaf in _names(folder)):
                        continue
                    item=_read(folder,'intent.json')
                    if item is None:raise RestoreError('journal')
                raw,_=item;pending=decode(raw);digest=hashlib.sha256(raw).hexdigest();intent=pending._asdict()
                if name!=pending.set_aside:raise RestoreError('changed')
                retired=_read(folder,'retired.json')
                if retired is not None and retired[0]!=raw:raise RestoreError('journal')
                entries=receipt_set(folder,digest,intent);current=stage(intent,entries)
                if not (current=='undone' and retired is not None):
                    if folder.identity()[1]!=pending.progress_identity[1] or root.identity()[1]!=pending.root_identity[1]:raise RestoreError('changed')
                session=Session(intent,digest,'restore-set-aside/'+name,folder.identity()[:2],root.identity()[:2],marker.identity if marker and marker.digest==digest else None,pending._replace(stage=current))
                if marker is not None and marker.digest==digest or current!='undone' or retired is None:sessions.append(session)
    if len(sessions)>1 or marker is not None and not any(item.digest==marker.digest for item in sessions):raise RestoreError('journal')
    return sessions[0] if sessions else None


def read_pending(state_dir):
    try:
        path=os.path.abspath(os.fspath(state_dir))
        # Absence must retain the ordinary path's privacy/error behavior.
        if not os.path.lexists(os.path.join(path,JOURNAL)) and not os.path.lexists(os.path.join(path,'restore-set-aside')):return None
        if os.path.realpath(path)!=path:raise RestoreError('journal')
        with private.open_folder(path,private=True,listing=True) as root:
            session=find(root,observed=True)
            return session.pending if session else None
    except FileNotFoundError:raise RestoreError('journal') from None
    except OSError as error:
        if isinstance(error,RestoreError):raise
        raise RestoreError('journal') from None
    except (ValueError,TypeError,KeyError,RecursionError,UnicodeError):raise RestoreError('journal') from None
