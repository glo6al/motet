"""Bounded-descriptor backup I/O on private fictional files."""
from contextlib import ExitStack
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from duplum import backup_files as files, private_storage as private


class BackupFileTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.path=Path(self.temp.name).resolve()/'fictional-files'
        private.make_private_folder(str(self.path))

    def test_thousand_files_use_metadata_not_a_descriptor_per_file(self):
        if os.name!='nt':
            import resource
            previous=resource.getrlimit(resource.RLIMIT_NOFILE)
            resource.setrlimit(resource.RLIMIT_NOFILE,(min(previous[0],256),previous[1]))
            self.addCleanup(resource.setrlimit,resource.RLIMIT_NOFILE,previous)
        with private.open_folder(self.path,private=True,writable=True,listing=True) as root:
            for number in range(1000):files.write(root,str(number),b'fictional')
            with ExitStack() as stack:
                snapshot,refs=files.inventory(root,stack,pin=True)
                self.assertEqual(len(refs),1000)
                self.assertTrue(all(isinstance(ref,files.FileRef) for ref in refs.values()))
                for ref in refs.values():
                    with ExitStack() as one:self.assertEqual(os.read(files.open_ref(ref,one),20),b'fictional')
            self.assertEqual(len(snapshot),1001)

    def test_copy_is_private_at_first_write_and_fsynced(self):
        with private.open_folder(self.path,private=True,writable=True,listing=True) as root:
            files.write(root,'source',b'fictional payload');source=root.open('source',private=True,single_link=True)
            writes=[];syncs=[];native_write=files.write_all;native_sync=os.fsync
            def write(fd,raw):
                if os.name!='nt':self.assertEqual(os.fstat(fd).st_mode&0o777,0o600)
                else:
                    checked=root.open('copy',private=True,single_link=True);os.close(checked)
                writes.append(private.file_identity(fd)[:2]);return native_write(fd,raw)
            def sync(fd):syncs.append(private.file_identity(fd)[:2]);return native_sync(fd)
            try:
                previous=os.umask(0o022)
                try:
                    with patch.object(files,'write_all',write),patch.object(os,'fsync',sync):files.copy(source,root,'copy')
                finally:os.umask(previous)
            finally:os.close(source)
            self.assertTrue(writes);self.assertTrue(set(writes)<=set(syncs))

    def test_manifest_is_removed_and_synced_before_other_deletions(self):
        with private.open_folder(self.path,private=True,writable=True,listing=True) as parent:
            parent.mkdir('backup')
            with parent.folder('backup',private=True,writable=True,listing=True) as root:
                files.write(root,'a',b'fictional');files.write(root,'manifest.json',b'fictional manifest')
                with ExitStack() as stack:snapshot,_=files.inventory(root,stack)
            events=[];native_remove=private.NoLinkFolder.remove;native_sync=private.NoLinkFolder.sync
            def remove(folder,name,*args,**kwargs):
                if name!='manifest.json':raise InterruptedError('fictional stop')
                events.append(name);return native_remove(folder,name,*args,**kwargs)
            def sync(folder):events.append('sync');return native_sync(folder)
            with patch.object(private.NoLinkFolder,'remove',remove),patch.object(private.NoLinkFolder,'sync',sync),self.assertRaises(InterruptedError):
                files.remove_tree(parent,'backup',expected_snapshot=snapshot)
            self.assertEqual(events,['manifest.json','sync'])
            self.assertFalse((self.path/'backup/manifest.json').exists())
            self.assertEqual((self.path/'backup/a').read_bytes(),b'fictional')

    def test_reference_refuses_replaced_parent(self):
        with private.open_folder(self.path,private=True,writable=True,listing=True) as root:
            root.mkdir('objects')
            with root.folder('objects',private=True,writable=True) as child:files.write(child,'blob',b'fictional')
            with ExitStack() as stack:_,refs=files.inventory(root,stack,pin=True)
            (self.path/'objects').rename(self.path/'kept');root.mkdir('objects')
            with root.folder('objects',private=True,writable=True) as child:files.write(child,'blob',b'fictional')
            with ExitStack() as one,self.assertRaises(OSError):files.open_ref(refs['objects/blob'],one)

    def test_noise_filter_is_source_only_and_rejects_noise_directories(self):
        with private.open_folder(self.path,private=True,writable=True,listing=True) as root:
            for name in ('.DS_Store','._blob','blob'):files.write(root,name,b'fictional')
            with ExitStack() as stack:
                _,plain=files.inventory(root,stack,pin=True)
                _,source=files.inventory(root,stack,pin=True,ignore_noise=True)
            self.assertEqual(set(plain),{'.DS_Store','._blob','blob'});self.assertEqual(set(source),{'blob'})
            with ExitStack() as stack:
                before,_=files.inventory(root,stack,ignore_noise=True);files.write(root,'._new',b'fictional noise')
                after,_=files.inventory(root,stack,ignore_noise=True);self.assertEqual(before,after)
            root.mkdir('._folder')
            with ExitStack() as stack,self.assertRaises(OSError) as caught:files.inventory(root,stack,ignore_noise=True)
            self.assertEqual(caught.exception.kind,'stray')
            files.write(root,'.first',b'fictional stray');files.write(root,'.second',b'fictional stray')
            with ExitStack() as stack,self.assertRaises(OSError) as caught:files.inventory(root,stack,ignore_noise=True)
            self.assertEqual(set(caught.exception.details['paths']),{'.first','.second','._folder'})
