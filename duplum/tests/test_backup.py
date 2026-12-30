"""Byte backups on private fictional cohorts only."""
import datetime,errno,json,os
from contextlib import contextmanager,ExitStack
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import runpy
fixture=SimpleNamespace(CohortTests=runpy.run_path(str(Path(__file__).with_name('test_backup_cohort.py')))['CohortTests'])
from duplum import backup,backup_files as files,private_storage as private,storage
@contextmanager
def backup_boundaries(fail_at=None):
    events=[]
    def step(label):
        events.append(label)
        if len(events)==fail_at:os._exit(73)
    def wrap(label,native):
        def call(*args,**kwargs):
            step(label+':before');result=native(*args,**kwargs);step(label+':after');return result
        return call
    saved=[]
    try:
        for owner,name,label in ((files,'copy','copy'),(files,'write','write'),(os,'fsync','fsync'),(private,'publish_no_replace','publish')):
            native=getattr(owner,name);saved.append((owner,name,native));setattr(owner,name,wrap(label,native))
        yield events
    finally:
        for owner,name,native in reversed(saved):setattr(owner,name,native)


class BackupTests(unittest.TestCase):
    setUp=fixture.CohortTests.setUp
    mkdir=fixture.CohortTests.mkdir
    write=fixture.CohortTests.write
    database=fixture.CohortTests.database
    split=fixture.CohortTests.split
    def make(self,**kw):return Path(backup.make_backup(str(self.root),**kw))
    def day(self,n):return datetime.datetime(2026,12,n,tzinfo=datetime.timezone.utc)
    def object(self,name='a'*32):
        path=self.root/'attachments'/'objects'/name;self.write(path,b'fictional object');return path
    def test_exact_unsplit(self):
        obj=self.object('b'*32);path=self.make();m=backup.read_manifest(path)
        self.assertEqual(m['layout'],'unsplit');self.assertIsNone(m['origin'])
        self.assertEqual(set(m['formats']),{backup.HOST,backup.LEDGER})
        for rel,meta in m['files'].items():self.assertEqual((path/rel).read_bytes(),(self.root/rel).read_bytes())
        self.assertEqual((path/'attachments/objects'/obj.name).read_bytes(),b'fictional object')
    def test_split(self):
        self.split();m=backup.read_manifest(self.make());self.assertEqual(m['origin'],173117)
    def test_low_space_before_destination(self):
        with patch.object(backup.shutil,'disk_usage',return_value=SimpleNamespace(free=0)):
            with self.assertRaises(backup.BackupError) as e:self.make()
        self.assertEqual(e.exception.kind,'space');self.assertFalse((self.root/'backups').exists())
    def test_enospc_midcopy(self):
        with patch.object(files,'copy',side_effect=OSError(errno.ENOSPC,'fictional full disk')):
            with self.assertRaises(backup.BackupError) as e:self.make()
        self.assertEqual(e.exception.kind,'space')
        self.assertEqual([p.name for p in (self.root/'backups').iterdir()],[backup.LOCK])
    def test_copy_corruption(self):
        original=files.copy
        def corrupt(fd,parent,name):
            original(fd,parent,name)
            if name=='ledger.sqlite3':
                with open(os.path.join(parent.path,name),'r+b') as f:f.write(b'X')
        with patch.object(files,'copy',corrupt):
            with self.assertRaises(backup.BackupError):self.make()
        self.assertFalse(backup.list_backups(self.root/'backups'))
    def test_source_change(self):
        obj=self.object();original=files.copy
        def changed(fd,parent,name):
            original(fd,parent,name)
            if name==obj.name:obj.write_bytes(b'changed source')
        with patch.object(files,'copy',changed):
            with self.assertRaises(backup.BackupError):self.make()
    def test_membership_change(self):
        original=files.copy;done=[]
        def changed(fd,parent,name):
            original(fd,parent,name)
            if not done:done.append(1);self.object()
        with patch.object(files,'copy',changed):
            with self.assertRaises(backup.BackupError):self.make()
    def test_strict_manifest_and_partial(self):
        path=self.make();raw=(path/'manifest.json').read_bytes();m=json.loads(raw);m['unknown']=1
        (path/'manifest.json').write_text(json.dumps(m))
        with self.assertRaises(backup.BackupError):backup.read_manifest(path)
        (path/'manifest.json').write_bytes(raw);partial=path.with_name(path.name+'.partial');os.rename(path,partial)
        with self.assertRaises(backup.BackupError):backup.read_manifest(partial)
    def test_only_backup_protected(self):
        path=self.make()
        with self.assertRaises(backup.BackupError) as e:backup.remove_backup(path.parent,path.name)
        self.assertEqual(e.exception.kind,'only_backup')
    def test_newest_premove_protected(self):
        first=self.make(now=self.day(1),kind='pre-move');second=self.make(now=self.day(2),kind='pre-move')
        with self.assertRaises(backup.BackupError) as e:backup.remove_backup(second.parent,second.name)
        self.assertEqual(e.exception.kind,'newest_pre_move');self.assertTrue(backup.remove_backup(first.parent,first.name))
    def test_pruning_three_manual_oldest_first(self):
        events=[];paths=[]
        def event(kind,data):
            if kind=='removed_backup':self.assertFalse((self.root/'backups'/data['name']).exists())
            events.append((kind,data))
        for n in range(1,6):paths.append(self.make(now=self.day(n),on_event=event))
        self.assertEqual([p.exists() for p in paths],[False,False,True,True,True])
        self.assertEqual([d['name'] for k,d in events if k=='removed_backup'],[paths[0].name,paths[1].name])
    def test_list_reads_only_manifest(self):
        path=self.make()
        with patch.object(storage,'_connect',side_effect=AssertionError('list opened DB')):
            self.assertEqual(len(backup.list_backups(path.parent)),1)
    def test_unknown_files_and_bad_backups_never_count_for_removal(self):
        first=self.make(now=self.day(1));second=self.make(now=self.day(2));self.write(second/'unknown',b'keep')
        with self.assertRaises(backup.BackupError) as e:backup.remove_backup(first.parent,first.name)
        self.assertEqual(e.exception.kind,'only_backup')
        with self.assertRaises(backup.BackupError):backup.remove_backup(second.parent,second.name)
        self.assertTrue((second/'unknown').exists())
    def test_unowned_partial_is_untouched(self):
        path=self.make();partial=path.with_name(path.name+'.partial');self.mkdir(partial);self.write(partial/'unknown',b'keep')
        self.make();self.assertEqual((partial/'unknown').read_bytes(),b'keep')
    def test_nonlocal_and_source_overlap_refuse_before_creation(self):
        with patch.object(files,'local_disk',side_effect=backup.BackupError('local_disk')):
            with self.assertRaises(backup.BackupError) as e:self.make()
        self.assertEqual(e.exception.kind,'local_disk')
        before=sorted(p.name for p in (self.root/'attachments'/'objects').iterdir())
        with self.assertRaises(backup.BackupError):self.make(to=self.root/'attachments'/'objects'/'bad')
        self.assertEqual(sorted(p.name for p in (self.root/'attachments'/'objects').iterdir()),before)
    def test_mask_at_copy_is_private_and_restored(self):
        original=files.copy;seen=[]
        def copy(*args):
            mask=os.umask(0o022);os.umask(mask);seen.append(mask);return original(*args)
        previous=os.umask(0o022)
        effective=os.umask(0o022)
        try:
            with patch.object(files,'copy',copy):path=self.make()
            mask=os.umask(effective);self.assertEqual(mask,effective)
        finally:os.umask(previous)
        self.assertTrue(seen)
        if os.name!='nt':self.assertEqual(set(seen),{0o077})
        with private.open_folder(str(path),private=True,listing=True) as folder:
            with __import__('contextlib').ExitStack() as stack:files.inventory(folder,stack,pin=True)
    def test_effective_windows_umask_is_not_the_requested_posix_mask(self):
        real_os=os
        state=[0]
        def effective_umask(requested):
            previous=state[0];state[0]=requested & 0o600;return previous
        class Platform:
            name='nt'
            def __getattr__(self,name):return getattr(real_os,name)
        # Exercise the actual restoration/privacy test under Windows' effective
        # mask semantics without changing the process's real platform.
        with patch.dict(self.test_mask_at_copy_is_private_and_restored.__globals__, {'os':Platform()}), \
                patch.object(real_os,'umask',effective_umask):
            self.test_mask_at_copy_is_private_and_restored()
        self.assertEqual(state,[0])

    def test_zero_write_and_growing_source_fail_boundedly(self):
        with private.open_folder(str(self.root),private=True,writable=True) as folder:
            with patch.object(os,'write',return_value=0):
                with self.assertRaises(OSError):files.write(folder,'failed-write',b'fictional')
        path=self.object();fd=private.open_private_rw(str(path));native=os.read;done=[]
        original_size=os.fstat(fd).st_size
        def growing(descriptor,count):
            raw=native(descriptor,count)
            if descriptor==fd and not done:
                done.append(1)
                position=os.lseek(fd,0,os.SEEK_CUR)
                try:
                    os.lseek(fd,0,os.SEEK_END);os.write(fd,b'growth')
                finally:os.lseek(fd,position,os.SEEK_SET)
            return raw
        try:
            with patch.object(os,'read',growing), patch('builtins.open',side_effect=AssertionError('Growth must use the held descriptor')):
                with self.assertRaises(backup.BackupError):files.digest(fd)
            self.assertEqual(done,[1])
            self.assertEqual(os.fstat(fd).st_size,original_size+len(b'growth'))
        finally:os.close(fd)
    def test_postpublication_maintenance_failure_keeps_success(self):
        with patch.object(backup,'_prune',side_effect=OSError('fictional maintenance failure')):path=self.make()
        self.assertTrue(path.exists());self.assertEqual(backup.read_manifest(path)['kind'],'manual')
    def test_destination_lock_serializes_writers(self):
        path=self.make();fd=private.open_private_rw(str(path.parent/backup.LOCK))
        try:
            self.assertTrue(private.try_lock(fd))
            with self.assertRaises(backup.BackupError) as e:self.make()
            self.assertEqual(e.exception.kind,'backup_busy')
        finally:private.close_lock(fd)
    def test_external_active_cohort_keeps_locks(self):
        with storage.check_pair_offline(str(self.root)) as cohort:
            path=self.make(cohort=cohort);fd=private.open_private_rw(str(self.root/storage.HOST_LOCK))
            try:self.assertFalse(private.try_lock(fd))
            finally:private.close_lock(fd)
        self.assertTrue(path.exists())
        with self.assertRaises(backup.BackupError):self.make(cohort=cohort)
    def test_forced_prefix_collision_does_not_claim_foreign_partial(self):
        path=self.make(now=self.day(1));manifest=backup.read_manifest(path)
        partial=path.with_name(path.name+'.partial');self.mkdir(partial);self.write(partial/'unknown',b'keep')
        with patch.object(backup.uuid,'uuid4',return_value=SimpleNamespace(hex=manifest['generation'])):
            with self.assertRaises(backup.BackupError):self.make(now=self.day(1))
        self.assertEqual((partial/'unknown').read_bytes(),b'keep')
        self.assertFalse((path.parent/(backup.OWNED+manifest['generation']+'.json')).exists())
    def test_owned_partial_with_manifest_cleans_and_unowned_partial_stays(self):
        path=self.make(now=self.day(1));manifest=backup.read_manifest(path)
        with private.open_folder(str(path.parent),private=True,writable=True) as folder:
            files.write(folder,backup.OWNED+manifest['generation']+'.json',backup.encode(dict(version=1,
                generation=manifest['generation'],name=path.name,identity=list(private.path_identity(str(path))),ordinal=manifest['ordinal'],files=sorted(manifest['files']),directories=backup._directories(manifest['files']))))
        partial=path.with_name(path.name+'.partial');os.rename(path,partial);events=[]
        self.make(now=self.day(2),on_event=lambda k,d:events.append(k))
        self.assertFalse(partial.exists());self.assertIn('cleared_partial',events)
        self.mkdir(partial);self.write(partial/'unknown',b'keep');self.make(now=self.day(3))
        self.assertTrue((partial/'unknown').exists())
    @unittest.skipIf(os.name=='nt','Windows directory holds refuse a moved destination')
    def test_moved_destination_never_returns_a_replacement_path(self):
        native=files.copy;done=[];destination=self.root/'backups';moved=self.root/'backups-moved'
        def move(fd,parent,name):
            native(fd,parent,name)
            if not done:
                done.append(1);os.rename(destination,moved);private.make_private_folder(str(destination))
        with patch.object(files,'copy',move):
            with self.assertRaises(backup.BackupError):self.make()
        self.assertEqual(list(destination.iterdir()),[])
    def test_publish_folder_sync_failure_rolls_back_without_reporting_done(self):
        native=private.NoLinkFolder.sync;failed=[]
        def sync(folder):
            if folder.path==str(self.root/'backups') and any(backup.NAME.fullmatch(n) for n in folder.names()) and not failed:
                failed.append(1);raise OSError('fictional publish flush failure')
            return native(folder)
        with patch.object(private.NoLinkFolder,'sync',sync):
            with self.assertRaises(backup.BackupError):self.make()
        self.assertFalse(backup.list_backups(self.root/'backups'))
    def test_failed_reverse_publish_reports_unconfirmed_machine_state(self):
        native_sync=private.NoLinkFolder.sync;native_rename=private.publish_no_replace
        def sync(folder):
            if folder.path==str(self.root/'backups') and any(backup.NAME.fullmatch(n) for n in folder.names()):
                raise OSError('fictional publish flush failure')
            return native_sync(folder)
        def rename(src,old,dst,new):
            if new.endswith('.partial'):raise OSError('fictional reverse failure')
            return native_rename(src,old,dst,new)
        with patch.object(private.NoLinkFolder,'sync',sync),patch.object(private,'publish_no_replace',rename):
            with self.assertRaises(backup.BackupError) as e:self.make()
        self.assertEqual(e.exception.kind,'published_unconfirmed')
        self.assertTrue(Path(e.exception.details['folder']).exists())
    def test_real_death_at_copy_sync_manifest_and_publish(self):
        import subprocess,sys
        script="""
import os,sys,stat
sys.path.insert(0,sys.argv[2])
from duplum import backup,backup_files as f,private_storage as p
phase=sys.argv[3]
if phase=='copy':
 original=f.copy
 def copy(*a):original(*a);os._exit(73)
 f.copy=copy
elif phase=='sync':
 original=os.fsync
 def sync(fd):
  original(fd)
  if stat.S_ISREG(os.fstat(fd).st_mode):os._exit(73)
 os.fsync=sync
elif phase=='manifest':
 original=f.write
 def write(folder,name,raw):
  original(folder,name,raw)
  if name==backup.MANIFEST_TEMP:os._exit(73)
 f.write=write
elif phase=='publish':
 original=p.publish_no_replace
 def rename(*a):original(*a);os._exit(73)
 p.publish_no_replace=rename
backup.make_backup(sys.argv[1],to=sys.argv[4])
"""
        before={p:p.read_bytes() for p in (self.root/storage.HOST_DATABASE,self.root/'attachments'/'ledger.sqlite3')}
        for phase in ('copy','sync','manifest','publish'):
            with self.subTest(phase=phase):
                destination=self.root/('backups-'+phase)
                child=subprocess.run([sys.executable,'-I','-S','-c',script,str(self.root),
                    str(Path(backup.__file__).resolve().parents[1]),phase,str(destination)],capture_output=True,timeout=30)
                self.assertEqual(child.returncode,73,child.stderr)
                unknown=destination/'unknown';self.write(unknown,b'preserve')
                path=self.make(to=destination)
                self.assertTrue((path/'manifest.json').exists());self.assertEqual(unknown.read_bytes(),b'preserve')
                self.assertFalse(any(p.name.endswith('.partial') for p in destination.iterdir()))
                self.assertEqual({p:p.read_bytes() for p in before},before)
    def test_same_second_retention_uses_creation_ordinal_not_uuid_order(self):
        tokens=[SimpleNamespace(hex=c*32) for c in ('a','b','c','0')]
        with patch.object(backup.uuid,'uuid4',side_effect=tokens):
            paths=[self.make(now=self.day(1)) for _ in tokens]
        self.assertEqual([p.exists() for p in paths],[False,True,True,True])
        self.assertEqual(backup.read_manifest(paths[-1])['ordinal'],4)
    def test_same_second_newest_premove_means_actual_latest_call(self):
        with patch.object(backup.uuid,'uuid4',side_effect=[SimpleNamespace(hex='f'*32),SimpleNamespace(hex='0'*32)]):
            old=self.make(now=self.day(1),kind='pre-move');new=self.make(now=self.day(1),kind='pre-move')
        with self.assertRaises(backup.BackupError) as e:backup.remove_backup(new.parent,new.name)
        self.assertEqual(e.exception.kind,'newest_pre_move');self.assertTrue(backup.remove_backup(old.parent,old.name))
    def test_unplanned_object_inside_owned_partial_is_never_deleted(self):
        path=self.make();m=backup.read_manifest(path)
        with private.open_folder(str(path.parent),private=True,writable=True) as folder:
            files.write(folder,backup.OWNED+m['generation']+'.json',backup.encode(dict(version=1,generation=m['generation'],
                name=path.name,identity=list(private.path_identity(str(path))),ordinal=m['ordinal'],files=sorted(m['files']),directories=backup._directories(m['files']))))
        partial=path.with_name(path.name+'.partial');os.rename(path,partial)
        (partial/'manifest.json').unlink();unknown=partial/'attachments'/'objects'/'intruder';self.write(unknown,b'keep')
        with self.assertRaises(backup.BackupError):self.make()
        self.assertEqual(unknown.read_bytes(),b'keep')
    @unittest.skipIf(os.name=='nt','POSIX mode refusal; Windows layer checks access lists')
    def test_nonprivate_destination_refuses_without_repair(self):
        destination=self.root/'external';destination.mkdir();destination.chmod(0o755)
        with self.assertRaises(backup.BackupError) as e:self.make(to=destination)
        self.assertEqual(e.exception.kind,'private');self.assertEqual(destination.stat().st_mode&0o777,0o755)
        self.assertFalse(list(destination.iterdir()))
    def test_partial_identity_mismatch_never_authorizes_cleanup(self):
        path=self.make();m=backup.read_manifest(path);identity=list(private.path_identity(str(path)));identity[1]+=1
        with private.open_folder(str(path.parent),private=True,writable=True) as folder:
            files.write(folder,backup.OWNED+m['generation']+'.json',backup.encode(dict(version=1,generation=m['generation'],name=path.name,
                identity=identity,ordinal=m['ordinal'],files=sorted(m['files']),directories=backup._directories(m['files']))))
        partial=path.with_name(path.name+'.partial');os.rename(path,partial)
        with self.assertRaises(backup.BackupError):self.make()
        self.assertTrue((partial/'manifest.json').exists())
    def test_half_written_manifest_temp_is_owned_and_cleanable(self):
        original=files.write
        def interrupted(folder,name,raw):
            if name==backup.MANIFEST_TEMP:
                original(folder,name,raw[:9]);raise OSError(errno.ENOSPC,'fictional half manifest')
            return original(folder,name,raw)
        with patch.object(files,'write',interrupted):
            with self.assertRaises(backup.BackupError):self.make()
        path=self.make();self.assertTrue((path/'manifest.json').exists())
        self.assertFalse(any(p.name.endswith('.partial') for p in path.parent.iterdir()))
    def test_deep_json_and_oversized_integer_are_plain_manifest_refusals(self):
        from duplum import backup_manifest
        for raw in (b'['*2000+b'0'+b']'*2000,b'{"version":'+b'9'*10000+b'}'):
            with self.assertRaises(backup.BackupError):backup_manifest.decode(raw)
    def test_actual_death_before_and_after_each_durable_boundary(self):
        import subprocess,sys
        with backup_boundaries() as events:self.make(to=self.root/'baseline')
        self.assertTrue(any(e.startswith('copy:') for e in events));self.assertTrue(any(e.startswith('publish:') for e in events))
        import inspect
        script=("import os,sys\nsys.path.insert(0,sys.argv[2])\n"
                "from contextlib import contextmanager\n"
                "from duplum import backup,backup_files as files,private_storage as private\n"
                +inspect.getsource(backup_boundaries)
                +"\nwith backup_boundaries(int(sys.argv[4])):\n backup.make_backup(sys.argv[1],to=sys.argv[5])\n")
        # Child writers use independent cohorts and processes. Only subprocess
        # launch/wait is parallel; all parent writes/umask changes remain serial.
        from concurrent.futures import ThreadPoolExecutor
        tasks=[]
        for number,event in enumerate(events,1):
            source=fixture.CohortTests();source.setUp();self.addCleanup(source.doCleanups)
            tasks.append((number,event,source.root,source.root/'backups'))
        def die(task):
            number,event,home,destination=task
            child=subprocess.run([sys.executable,'-I','-S','-c',script,str(home),
                str(Path(backup.__file__).resolve().parents[1]),str(Path(__file__).resolve()),str(number),str(destination)],
                capture_output=True,timeout=30)
            return task,child
        with ThreadPoolExecutor(max_workers=4) as workers:results=list(workers.map(die,tasks))
        for (number,event,home,destination),child in results:
            with self.subTest(boundary=number,event=event):
                self.assertEqual(child.returncode,73,child.stderr)
                path=Path(backup.make_backup(str(home),to=destination))
                self.assertTrue((path/'manifest.json').exists())

    @unittest.skipIf(os.name=='nt','POSIX public-parent modes; shared Windows layer checks access lists')
    def test_public_parent_allows_private_or_new_destination_leaf(self):
        parent=self.root/'public-parent';parent.mkdir();parent.chmod(0o755)
        for existing in (False,True):
            with self.subTest(existing=existing):
                destination=parent/('private-leaf-'+str(existing))
                if existing:self.mkdir(destination)
                path=self.make(to=destination)
                self.assertTrue((path/'manifest.json').exists())
                self.assertEqual(destination.stat().st_mode&0o777,0o700)
                self.assertEqual(parent.stat().st_mode&0o777,0o755)
                self.assertEqual(backup.read_manifest(path)['layout'],'unsplit')

    @unittest.skipIf(os.name=='nt','POSIX public-parent modes; shared Windows layer checks access lists')
    def test_public_parent_does_not_weaken_leaf_privacy(self):
        parent=self.root/'public-parent';parent.mkdir();parent.chmod(0o755)
        destination=parent/'public-leaf';destination.mkdir();destination.chmod(0o755)
        with self.assertRaises(backup.BackupError) as error:self.make(to=destination)
        self.assertEqual(error.exception.kind,'private')
        self.assertEqual(destination.stat().st_mode&0o777,0o755)
        self.assertFalse(list(destination.iterdir()))
