"""Activation readers, pinned startup and disk diagnostics in fictional homes only."""
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import motet_self_history as history
import officer_self
import private_storage


class SelfTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(os.path.realpath(self.temp.name))
        self.home = self.root / 'fictional-home'; self.home.mkdir()
        self.release = self.root / 'fictional-release'; self.release.mkdir()
        (self.release / 'motet').mkdir()
        self.built = 'Fictional available powers.\nActive cards: shift-report\n'
        (self.release / 'motet' / 'BUILT.md').write_text(self.built, encoding='utf-8')
        self.texts = {name: 'Fictional ' + name + '\n' for name in history.CORE_FILES}
        self.texts['skills/shift-report.md'] = ('Name: Shift report\nUse when: Asked what happened\n'
                                               'Tools: room_snapshot\n\nRead the stage.\n')

    def directory(self, path):
        if not path.exists():
            self.directory(path.parent)
            private_storage.make_private_folder(str(path))
        return path

    def write(self, path, raw):
        self.directory(path.parent)
        if path.exists(): path.unlink()
        fd = private_storage.create_private_file(str(path))
        with os.fdopen(fd, 'wb') as target: target.write(raw)

    def tree(self):
        return self.home / '.live-room' / 'motet-self' / '.history'

    def seed(self, generation=1, texts=None, checkpoint=True):
        texts = self.texts if texts is None else texts
        base = self.tree()
        self.directory(base / 'manifests'); self.directory(base / 'sealed')
        roster = []
        for name, text in texts.items():
            sha = history.sha256(text)
            raw = history.canonical({'schema':1,'sha256':sha,'content':text}) + b'\n'
            self.write(base / 'sealed' / (sha + '.json'), raw)
            roster.append({'name':name,'sha256':sha})
        manifest = {'schema':1,'generation':generation,'roster':roster,
                    'built_sha256':hashlib.sha256(b'Old BUILT bytes').hexdigest(), 'built_release':'fictional-previous'}
        raw = history.canonical(manifest) + b'\n'
        self.write(base / 'manifests' / ('m%d.json' % generation), raw)
        if checkpoint:
            self.write(self.home / '.live-room' / history.CHECKPOINT,
                       history.canonical({'generation':generation,'manifest_sha256':history.digest(raw)}) + b'\n')
        return manifest, raw

    def load(self): return officer_self.load(str(self.home), str(self.release))
    def check(self): return officer_self.check(home=str(self.home), release_root=str(self.release))
    def verify(self, n): return officer_self.verify_manifest(n, home=str(self.home), release_root=str(self.release))

    def test_clean_home_is_legacy_and_diagnostics_create_nothing(self):
        before = list(self.home.iterdir())
        self.assertEqual(self.load().state, 'legacy')
        self.assertEqual(self.check()['disk_state'], 'legacy')
        self.assertEqual(list(self.home.iterdir()), before)

    def test_phase_one_startup_flushes_present_chain_without_creating_activation_folders(self):
        self.directory(self.tree())
        working = self.home / '.live-room' / 'motet-self' / 'RULES.md'
        self.write(working, b'Fictional unactivated owner rules.\r\n')
        before = (working.read_bytes(), working.stat().st_mtime_ns)
        seen = []
        original = private_storage.NoLinkFolder.sync
        def sync(folder):
            seen.append(Path(folder.path))
            return original(folder)
        with patch.object(private_storage.NoLinkFolder, 'sync', sync):
            self.assertEqual(self.load().state, 'legacy')
        live, own = self.home / '.live-room', self.home / '.live-room' / 'motet-self'
        self.assertEqual(seen, [self.home, self.home, live, self.tree(), own, live, self.home])
        self.assertFalse((self.tree() / 'sealed').exists())
        self.assertFalse((self.tree() / 'manifests').exists())
        self.assertFalse((self.tree() / 'changes').exists())
        self.assertEqual((working.read_bytes(), working.stat().st_mtime_ns), before)

    def test_startup_pins_bundle_and_status_only_observes_waiting_generation(self):
        self.seed(); snapshot = self.load()
        self.assertEqual(snapshot.state, 'active'); self.assertEqual(snapshot.running_generation,1)
        original = snapshot.bundle.system
        changed=dict(self.texts, **{'IDENTITY.md':'Fictional next identity\n'})
        self.seed(2,changed)
        self.assertEqual(snapshot.bundle.system, original)
        self.assertEqual(snapshot.status()['running_generation'],1)
        self.assertEqual(snapshot.status()['waiting_generation'],2)
        self.assertEqual(self.load().running_generation,2)
        with self.assertRaises(TypeError): snapshot.texts['IDENTITY.md']='changed'
        with self.assertRaises(TypeError): snapshot.validation['codex']['developer_arg_bytes']=0

    def test_newer_manifest_without_checkpoint_suspends(self):
        self.seed(); self.seed(2, checkpoint=False)
        self.assertEqual(self.load().state,'suspended')
        self.assertEqual(self.check()['disk_state'],'suspended')
        self.assertIn('newer',self.check()['reason'])

    def test_orphan_first_manifest_suspends(self):
        self.seed(checkpoint=False)
        self.assertEqual(self.load().state,'suspended')
        self.assertEqual(self.check()['checkpoint']['kind'],'absent')
        self.assertEqual(self.check()['highest_manifest'],1)

    def test_startup_flushes_the_complete_held_parent_chain_before_reading_checkpoint(self):
        own, text = self.seed_history()
        working = own / 'RULES.md'
        before = (working.read_bytes(), working.stat().st_mtime_ns)
        synced, checkpoint_reads = [], []
        original_sync, original_read = private_storage.NoLinkFolder.sync, history.read_at
        live = self.home / '.live-room'
        expected = [self.home, self.home, self.tree() / 'sealed', self.tree() / 'manifests', live,
                    self.tree() / 'sealed', self.tree() / 'manifests', self.tree(), own, live, self.home]
        def sync(folder):
            synced.append(Path(folder.path))
            return original_sync(folder)
        def read(parent, name, *args):
            if name == history.CHECKPOINT:
                if not checkpoint_reads:
                    self.assertEqual(synced, expected)
                checkpoint_reads.append(True)
            return original_read(parent, name, *args)
        def no_publication(*args, **kwargs):
            self.fail('Startup of an ordinary command-line generation must not publish working or activation text')
        with patch.object(private_storage.NoLinkFolder, 'sync', sync), \
                patch.object(officer_self, 'read_at', read), patch.object(history, 'read_at', read), \
                patch.object(private_storage, 'publish_no_replace', no_publication), \
                patch.object(private_storage, 'replace_child', no_publication):
            self.assertEqual(self.load().running_generation, 1)
        self.assertTrue(checkpoint_reads)
        self.assertEqual(synced, expected)
        self.assertEqual((working.read_bytes(), working.stat().st_mtime_ns), before)
        self.assertEqual(working.read_bytes(), text.encode())

    def test_each_startup_flush_failure_suspends(self):
        self.seed(); original=private_storage.NoLinkFolder.sync
        for name in ('sealed','manifests','.history','motet-self','.live-room'):
            def sync(folder):
                if Path(folder.path).name==name: raise OSError('fictional flush refusal')
                return original(folder)
            with self.subTest(folder=name), patch.object(private_storage.NoLinkFolder,'sync',sync):
                self.assertEqual(self.load().state,'suspended')
        self.assertEqual(self.load().state,'active')

    def test_lock_busy_suspends_without_waiting_forever(self):
        self.seed(); live=self.home/'.live-room'
        fd=private_storage.open_lock_file(str(live/history.WRITER_LOCK))
        self.addCleanup(private_storage.close_lock,fd); self.assertTrue(private_storage.try_lock(fd))
        with patch.object(officer_self,'LOCK_WAIT_SECONDS',0):
            self.assertEqual(self.load().state,'suspended')

    def test_diagnostics_do_not_lock_flush_or_recover_pending(self):
        self.seed(); pending=self.tree()/history.PENDING; self.write(pending,b'not a journal')
        with patch.object(private_storage.NoLinkFolder,'sync',side_effect=AssertionError('flush')), \
             patch.object(private_storage.NoLinkFolder,'open_or_create',side_effect=AssertionError('lock')):
            self.assertEqual(self.check()['disk_state'],'active')
            self.assertTrue(self.verify(1)['valid'])
        self.assertEqual(pending.read_bytes(),b'not a journal')

    def test_changed_historical_built_digest_is_not_a_startup_comparison(self):
        self.seed(); self.assertEqual(self.load().state,'active')
        (self.release/'motet/BUILT.md').write_text(self.built+'New release prose.\n')
        self.assertEqual(self.load().state,'active')

    def test_added_card_missing_from_manifest_is_unavailable_not_suspended(self):
        self.seed(); (self.release/'motet/BUILT.md').write_text('Active cards: shift-report, handover\n')
        snapshot=self.load(); self.assertEqual(snapshot.state,'active')
        self.assertIn('run install to add handover',snapshot.reason)
        self.assertEqual([s.skill for s in snapshot.bundle.skills],['shift-report'])

    def test_dropped_card_is_not_in_active_bundle(self):
        self.seed(); (self.release/'motet/BUILT.md').write_text('Active cards: handover\n')
        snapshot=self.load(); self.assertEqual(snapshot.state,'active'); self.assertEqual(snapshot.bundle.skills,())

    def test_dormant_record_is_still_checked(self):
        texts=dict(self.texts);texts['skills/dormant.md']='Fictional dormant text\n';manifest,_=self.seed(texts=texts)
        item=next(x for x in manifest['roster'] if x['name']=='skills/dormant.md')
        (self.tree()/'sealed'/(item['sha256']+'.json')).unlink()
        self.assertEqual(self.load().state,'suspended')

    def test_missing_or_corrupt_sealed_record_never_falls_back(self):
        manifest,_=self.seed(); filename=manifest['roster'][0]['sha256']+'.json'
        self.write(self.tree()/'sealed'/filename,b'{}')
        report=self.verify(1);self.assertFalse(report['valid']);self.assertIn(filename,report['reason'])
        self.assertEqual(self.load().state,'suspended')
        self.assertNotIn('.history/',self.load().reason)

    @unittest.skipIf(os.name=='nt','POSIX hard-link fixture')
    def test_sealed_record_with_second_name_is_refused(self):
        manifest,_=self.seed(); path=self.tree()/'sealed'/(manifest['roster'][0]['sha256']+'.json')
        os.link(path,self.root/'fictional-second-name')
        self.assertEqual(self.load().state,'suspended')

    def test_checkpoint_digest_mismatch_suspends(self):
        self.seed(); self.write(self.home/'.live-room'/history.CHECKPOINT,
                               history.canonical({'generation':1,'manifest_sha256':'0'*64})+b'\n')
        self.assertEqual(self.load().state,'suspended')

    def test_malformed_checkpoint_can_be_diagnosed_and_manifest_verified(self):
        self.seed(); self.write(self.home/'.live-room'/history.CHECKPOINT,b'{invalid')
        report=self.check();self.assertEqual(report['checkpoint']['kind'],'file')
        self.assertIsNotNone(report['checkpoint']['sha256']);self.assertIsNone(report['checkpoint']['generation'])
        self.assertEqual(report['disk_state'],'suspended');self.assertTrue(self.verify(1)['valid'])

    def test_checkpoint_folder_gets_manual_move_instruction(self):
        self.seed(); path=self.home/'.live-room'/history.CHECKPOINT;path.unlink();self.directory(path)
        report=self.check();self.assertEqual(report['checkpoint']['kind'],'blocked')
        self.assertIn('Move ~/.live-room/motet-activation.json aside',report['checkpoint']['reason'])
        self.assertEqual(self.load().state,'suspended')

    @unittest.skipIf(os.name=='nt','POSIX link creation fixture')
    def test_each_managed_link_suspends_without_following(self):
        self.seed()
        for relative in ('.live-room','motet-self','.history','manifests','sealed'):
            path=(self.home/'.live-room' if relative=='.live-room' else
                  self.home/'.live-room/motet-self' if relative=='motet-self' else
                  self.tree() if relative=='.history' else self.tree()/relative)
            aside=path.with_name(path.name+'-held');path.rename(aside);path.symlink_to(aside,target_is_directory=True)
            try:
                with self.subTest(path=relative): self.assertEqual(self.load().state,'suspended')
            finally:path.unlink();aside.rename(path)
        self.assertEqual(self.load().state,'active')

    def test_diagnostics_leave_temps_untouched_and_startup_cleans_only_activation_temps(self):
        self.seed()
        temporary = [self.tree() / 'manifests/.motet-manifest-abc',
                     self.tree() / 'sealed/.motet-sealed-abc',
                     self.home / '.live-room/.motet-activation-abc']
        for path in temporary:
            self.write(path, b'Fictional incomplete activation record')
        staging = self.home / '.live-room/.motet-self-install-abc'
        self.directory(staging)
        self.write(staging / 'fictional-partial.txt', b'Fictional staged owner text')
        working = self.home / '.live-room/motet-self/RULES.md'
        self.write(working, b'Fictional owner working copy.\r\n')
        owner_before = (working.read_bytes(), working.stat().st_mtime_ns)
        before = {path.relative_to(self.home): path.read_bytes()
                  for path in self.home.rglob('*') if path.is_file()}
        with patch.object(private_storage.NoLinkFolder, 'sync', side_effect=AssertionError('Diagnostic flush')), \
                patch.object(private_storage.NoLinkFolder, 'open_or_create', side_effect=AssertionError('Diagnostic lock')):
            self.assertEqual(self.check()['highest_manifest'], 1)
            self.assertTrue(self.verify(1)['valid'])
        self.assertEqual({path.relative_to(self.home): path.read_bytes()
                          for path in self.home.rglob('*') if path.is_file()}, before)
        self.assertEqual(self.load().state, 'active')
        for path in temporary:
            self.assertFalse(path.exists(), str(path.relative_to(self.home)))
        self.assertTrue(staging.is_dir())
        self.assertEqual((staging / 'fictional-partial.txt').read_bytes(), b'Fictional staged owner text')
        self.assertEqual((working.read_bytes(), working.stat().st_mtime_ns), owner_before)

    @unittest.skipIf(os.name=='nt','POSIX link creation fixture')
    def test_temp_link_is_not_ignored_as_partial_bytes(self):
        self.seed();(self.tree()/'manifests/.motet-manifest-abc').symlink_to(self.root/'missing')
        self.assertEqual(self.load().state,'suspended')

    def test_unknown_final_manifest_name_is_not_silently_skipped(self):
        self.seed();self.write(self.tree()/'manifests/m01.json',b'{}')
        self.assertEqual(self.load().state,'suspended')

    def test_latest_history_damage_does_not_change_active_manifest(self):
        self.seed();self.write(self.tree()/'RULES.md/latest.json',b'broken history')
        self.assertEqual(self.load().state,'active')

    def test_status_ignores_bad_waiting_pointer_without_mutating_snapshot(self):
        self.seed();snapshot=self.load();self.write(self.home/'.live-room'/history.CHECKPOINT,b'bad')
        self.assertEqual(snapshot.status(),{'state':'active','reason':'','running_generation':1,'waiting_generation':None})
        self.assertEqual(snapshot.running_generation,1)

    def test_whole_backup_limit_can_admit_an_older_complete_generation(self):
        self.seed();_,old=(None,(self.home/'.live-room'/history.CHECKPOINT).read_bytes())
        self.seed(2);(self.tree()/'manifests/m2.json').unlink()
        self.write(self.home/'.live-room'/history.CHECKPOINT,old)
        self.assertEqual(self.load().running_generation,1)

    def test_duplicate_json_keys_boolean_generations_and_schema_are_refused(self):
        for raw in (b'{"generation":1,"generation":2,"manifest_sha256":"'+b'a'*64+b'"}',
                    history.canonical({'generation':True,'manifest_sha256':'a'*64})):
            with self.subTest(raw=raw[:30]),self.assertRaises(history.SelfError):history.parse_checkpoint(raw)
        manifest,raw=self.seed();manifest['schema']=True
        with self.assertRaises(history.SelfError): history.parse_manifest(history.canonical(manifest),1)

    def test_report_shapes_and_bad_generation_argument(self):
        report=self.check();self.assertEqual(set(report),{'disk_state','reason','checkpoint','highest_manifest','manifests','runtime_state'})
        self.assertEqual(report['runtime_state'],'Runtime state: ask the running Motet')
        report=self.verify(1);self.assertEqual(set(report),{'generation','manifest_sha256','valid','reason','validation'})
        self.assertFalse(report['valid']);self.assertIn('codex',report['validation'])
        for n in (True,0,-1,'1'):
            with self.assertRaises(ValueError):self.verify(n)

    @unittest.skipIf(os.name=='nt','POSIX modes; Windows checks access lists')
    def test_nonprivate_checkpoint_is_blocked_without_repair(self):
        self.seed();path=self.home/'.live-room'/history.CHECKPOINT;path.chmod(0o644)
        before=path.read_bytes();self.assertEqual(self.check()['checkpoint']['kind'],'blocked')
        self.assertEqual(self.load().state,'suspended');self.assertEqual(path.read_bytes(),before)
        self.assertEqual(path.stat().st_mode & 0o777,0o644)

    @unittest.skipIf(os.name=='nt','POSIX modes; Windows checks access lists')
    def test_nonprivate_sealed_record_is_not_admitted(self):
        manifest,_=self.seed();path=self.tree()/'sealed'/(manifest['roster'][0]['sha256']+'.json')
        path.chmod(0o644);self.assertFalse(self.verify(1)['valid'])
        self.assertEqual(self.load().state,'suspended')

    def test_lstat_failure_is_not_verified_absence(self):
        self.directory(self.tree());original=private_storage.NoLinkFolder.child_stat
        def unavailable(parent,name):
            if name=='manifests':raise PermissionError('fictional metadata refusal')
            return original(parent,name)
        with patch.object(private_storage.NoLinkFolder,'child_stat',unavailable):
            self.assertEqual(self.load().state,'suspended')
            self.assertEqual(self.check()['disk_state'],'suspended')

    def test_manifest_missing_nonrendered_core_file_suspends(self):
        manifest,_=self.seed();manifest['roster']=[item for item in manifest['roster'] if item['name']!='ASKING_MOTET.md']
        raw=history.canonical(manifest)+b'\n'
        self.write(self.tree()/'manifests/m1.json',raw)
        self.write(self.home/'.live-room'/history.CHECKPOINT,
                   history.canonical({'generation':1,'manifest_sha256':history.digest(raw)})+b'\n')
        self.assertEqual(self.load().state,'suspended')

    def seed_history(self):
        self.seed();text='Fictional owner rules\n';own=self.home/'.live-room/motet-self'
        self.write(own/'RULES.md',text.encode())
        record={'schema':1,'file':'RULES.md','version':1,'previous':None,'author':'owner',
                'at':'2026-01-01T00:00:00Z','reason':'fictional history','sha256':history.sha256(text),'content':text}
        raw=history.canonical(record)+b'\n'
        self.write(self.tree()/'RULES.md/v000001.json',raw)
        self.write(self.tree()/'RULES.md/latest.json',history.canonical({'file':'RULES.md','version':1,'record':history.digest(raw)})+b'\n')
        return own,text

    def test_history_readers_ignore_partial_temps_without_changing_them(self):
        own,text=self.seed_history();partial=self.tree()/'RULES.md/.tmp-abc';self.write(partial,b'partial')
        self.write(self.tree()/'.tmp-abc',b'partial pending')
        self.assertEqual(history.read_version(str(own),'RULES.md',1)['content'],text)
        self.assertIn('RULES.md',history.list_history(str(self.home)))
        self.assertEqual(partial.read_bytes(),b'partial')

    @unittest.skipIf(os.name=='nt','POSIX link creation fixture')
    def test_history_reader_refuses_a_managed_parent_link(self):
        own,_=self.seed_history();path=self.tree()/'RULES.md';saved=path.with_name('saved-rules');path.rename(saved)
        path.symlink_to(saved,target_is_directory=True)
        with self.assertRaises(history.SelfError):history.read_version(str(own),'RULES.md',1)
        with self.assertRaises(history.SelfError):history.list_history(str(self.home))

    @unittest.skipIf(os.name=='nt','POSIX link creation fixture')
    def test_history_temporary_link_is_not_ignored(self):
        own,_=self.seed_history();(self.tree()/'RULES.md/.tmp-abc').symlink_to(self.root/'missing')
        with self.assertRaises(history.SelfError):history.read_version(str(own),'RULES.md',1)

    @unittest.skipIf(os.name=='nt','Windows holds prevent this parent rename')
    def test_history_read_stays_with_held_parent_after_rename(self):
        own,text=self.seed_history();original=history.read_at;moved=[]
        def read(parent,name,*args):
            if name=='v000001.json' and not moved:
                aside=own.with_name('fictional-moved-self');own.rename(aside);self.directory(own);moved.append(aside)
            return original(parent,name,*args)
        with patch.object(history,'read_at',read):
            self.assertEqual(history.read_version(str(own),'RULES.md',1)['content'],text)
        self.assertEqual(list(own.iterdir()),[])

    def test_loader_imports_only_startup_reconcile_and_clean_legacy_imports_no_writer(self):
        import ast
        import builtins
        loader = ast.parse(Path(officer_self.__file__).read_text())
        history_tree = ast.parse(Path(history.__file__).read_text())
        load_function = next(node for node in loader.body
                             if isinstance(node, ast.FunctionDef) and node.name == 'load')
        imports = []
        for node in ast.walk(loader):
            if isinstance(node, ast.Import):
                self.assertNotIn('motet_self', [item.name for item in node.names])
            elif isinstance(node, ast.ImportFrom) and node.module == 'motet_self':
                self.assertEqual([item.name for item in node.names], ['reconcile'])
                self.assertIn(node, list(ast.walk(load_function)))
                imports.append(node)
        self.assertEqual(len(imports), 1)
        for node in ast.walk(history_tree):
            if isinstance(node, ast.Import):
                self.assertNotIn('motet_self', [item.name for item in node.names])
            elif isinstance(node, ast.ImportFrom):
                self.assertNotEqual(node.module, 'motet_self')
        original_import = builtins.__import__
        def without_writer(name, *args, **kwargs):
            if name == 'motet_self':
                self.fail('A clean legacy home must not import the writer')
            return original_import(name, *args, **kwargs)
        with patch.object(builtins, '__import__', without_writer), \
                patch.object(private_storage.NoLinkFolder, 'sync', side_effect=AssertionError('Clean-home flush')), \
                patch.object(private_storage.NoLinkFolder, 'open_or_create', side_effect=AssertionError('Clean-home lock')):
            self.assertEqual(self.load().state, 'legacy')
        self.assertEqual(list(self.home.iterdir()), [])


if __name__=='__main__':unittest.main()
