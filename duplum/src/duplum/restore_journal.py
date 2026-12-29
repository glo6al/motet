"""Immutable restore intents and progress receipts; no record movements."""
from contextlib import ExitStack
import hashlib
import os
from duplum import private_storage as private
from duplum import restore_state as state
from duplum.restore_state import RestoreError

INTENT=frozenset({'restore_id','created','backup_name','backup_generation','backup_manifest_sha256'})


def _publish(folder,name,raw,prefix):
    previous=os.umask(0o077)
    try:
        fd,temporary=private.create_temp(folder,prefix)
        try:
            view=memoryview(raw)
            while view:
                count=os.write(fd,view)
                if count<=0:raise OSError('write')
                view=view[count:]
            os.fsync(fd)
        finally:os.close(fd)
        private.publish_no_replace(folder,temporary,folder,name);folder.sync()
    except OSError as error:
        if isinstance(error,RestoreError):raise
        raise RestoreError('io') from None
    finally:os.umask(previous)


def _folder(held,session,stack):
    folder=held.root
    for part in session.progress.split('/'):folder=stack.enter_context(folder.folder(part,private=True,listing=True,writable=True))
    if folder.identity()[:2]!=session.progress_identity:raise RestoreError('changed')
    return folder


def load(held):
    held.verify();session=state.find(held.root)
    if session is not None:
        _sync_authority(held,session)
    if session and session.identity is None:
        _publish(held.root,state.JOURNAL,state.encode(session.intent),'.restore-journal-')
    if session is not None:
        current=state.find(held.root)
        if (current is None or current.digest!=session.digest
                or session.identity is not None and current.identity!=session.identity):raise RestoreError('changed')
        session=current
    held.verify()
    return session


def _sync_authority(held,session):
    """A visible name left by an interrupted publisher is not yet durable."""
    try:
        with ExitStack() as stack:
            folder=held.root;folder.sync()
            for part in session.progress.split('/'):
                folder=stack.enter_context(folder.folder(part,private=True,listing=True,writable=True))
                if part==session.progress.split('/')[-1] and folder.identity()[:2]!=session.progress_identity:
                    raise RestoreError('changed')
                folder.sync()
            try:child=folder.folder('receipts',private=True,writable=True)
            except FileNotFoundError:return
            with child:child.sync()
    except OSError as error:
        if isinstance(error,RestoreError):raise
        raise RestoreError('io') from None


def begin(held,descriptor):
    held.verify()
    if not isinstance(descriptor,dict) or set(descriptor) not in (INTENT,INTENT|{'original','planned'}):raise RestoreError('journal')
    value=dict(descriptor,version=2,revision=1,stage='begun',original=descriptor.get('original',{}),planned=descriptor.get('planned',{}))
    try:
        value['set_aside']=value['created'].replace('-','').replace(':','')+'-'+value['restore_id']
        state.decode(state.encode(dict(value,root_identity=[0,0],progress_identity=[0,0])))
    except (ValueError,TypeError,AttributeError):raise RestoreError('journal') from None
    if state.find(held.root) is not None:raise RestoreError('changed')
    previous=os.umask(0o077)
    try:
        with ExitStack() as stack:
            try:held.root.mkdir('restore-set-aside');held.root.sync()
            except FileExistsError:pass
            aside=stack.enter_context(held.root.folder('restore-set-aside',private=True,listing=True,writable=True))
            aside.mkdir(value['set_aside']);aside.sync()
            folder=stack.enter_context(aside.folder(value['set_aside'],private=True,listing=True,writable=True))
            value.update(progress_identity=list(folder.identity()[:2]),root_identity=list(held.root.identity()[:2]))
            state.decode(state.encode(value))
            _publish(folder,'intent.json',state.encode(value),'.intent-')
            folder.mkdir('receipts');folder.sync()
            _publish(held.root,state.JOURNAL,state.encode(value),'.restore-journal-')
    finally:os.umask(previous)
    return load(held)


def receipts(held,session):
    held.verify();current=load(held)
    if current is None or current.digest!=session.digest or hashlib.sha256(state.encode(session.intent)).hexdigest()!=session.digest:raise RestoreError('changed')
    with ExitStack() as stack:return state.receipt_set(_folder(held,session,stack),session.digest,session.intent)


def append_receipt(held,session,operation,relative,metadata):
    if not isinstance(operation,str) or not isinstance(relative,str) or not isinstance(metadata,dict):raise RestoreError('journal')
    entries=receipts(held,session)
    key=(operation,relative);existing={(e['operation'],e['relative']):e['metadata'] for e in entries}
    name=hashlib.sha256((operation+'\0'+relative).encode()).hexdigest()+'.json'
    raw=state.encode(dict(intent=session.digest,operation=operation,relative=relative,metadata=metadata))
    entry=state.decode_receipt(raw,name,session.digest,session.intent)
    if key in existing:
        if existing[key]!=metadata:raise RestoreError('changed')
        return entry
    if operation.endswith('.done') and existing.get((operation[:-5]+'.prepare',relative))!=metadata:raise RestoreError('journal')
    if operation=='undo.done' and ('park.done',relative) not in existing:raise RestoreError('journal')
    candidate=entries+(entry,)
    if operation=='undone' and ('undo.begin','') not in existing:raise RestoreError('journal')
    if operation in ('undone','placed') and state.stage(session.intent,candidate)!=operation:raise RestoreError('journal')
    with ExitStack() as stack:
        folder=_folder(held,session,stack)
        try:folder.mkdir('receipts');folder.sync()
        except FileExistsError:pass
        child=stack.enter_context(folder.folder('receipts',private=True,listing=True,writable=True))
        _publish(child,name,raw,'.receipt-')
    held.verify()
    return entry


def retire(held,session):
    current=load(held)
    if current is None or current.digest!=session.digest or current.pending.stage!='undone':raise RestoreError('changed')
    with ExitStack() as stack:
        folder=_folder(held,current,stack)
        private.publish_no_replace(held.root,state.JOURNAL,folder,'retired.json')
        held.root.sync();folder.sync()
        retired=state._read(folder,'retired.json')
        if retired is None or retired[0]!=state.encode(current.intent) or retired[1][:2]!=current.identity[:2]:raise RestoreError('changed')
    held.verify()
