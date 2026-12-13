"""Offline recovery uses fresh native proof, never an audit report's claims."""
import copy
import builtins
import importlib.util
import json
import os
from pathlib import Path
import secrets
import sqlite3
import sys
import tempfile
import time
import unittest
import uuid
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import claude_mod
import officer_messaging
import peer_bridge
import peer_lifecycle
import peer_recovery as recovery


def ident():
    return str(uuid.uuid4())


def jsonl(path, records):
    path.write_text(''.join(json.dumps(r) + '\n' for r in records))


class EnvelopeEncodingTests(unittest.TestCase):
    def test_old_ascii_and_new_unicode_envelopes_require_same_immutable_hash(self):
        key='a'*64;tid=ident();target='x:'+ident();revision='b'*64
        for text in ('😀'*16000, '\x01'*16000, 'Fictional \x85\u2028\u2029<> line'):
            sender='Fictional 😀 sender'
            ledger=dict(transport_id=tid,target=target,snapshot={'identity_revision':revision},
                payload_hash=peer_bridge.mac(key,'watch-bridge-dedupe-v2',json.dumps([target,revision,text,sender],ensure_ascii=True)))
            current=recovery.compact_envelope(tid,sender,text)
            original_watch = recovery.compact_envelope(tid, sender, text, legacy_brand=True)
            self.assertIn('this Motet MCP', current)
            self.assertIn('this WATCH MCP', original_watch)
            for envelope in (current, original_watch):
                self.assertEqual(recovery.envelope_proof(ledger, key, envelope), envelope)
                historical_rule = envelope.replace('Do not call send_message or send_inbox_message,',
                                                   'Do not call send_message,')
                self.assertEqual(recovery.envelope_proof(ledger, key, historical_rule), historical_rule)
            # Historical ASCII envelopes were admitted under the old 2000-point raw cap.
            old_text=text[:1000]
            old=dict(ledger,payload_hash=peer_bridge.mac(key,'watch-bridge-dedupe-v2',json.dumps([target,revision,old_text,sender],ensure_ascii=True)))
            historical=recovery.compact_envelope(tid,sender,old_text,ensure_ascii=True,legacy_brand=True)
            self.assertEqual(recovery.envelope_proof(old,key,historical),historical)
            with self.assertRaises(recovery.RecoveryError):
                recovery.envelope_proof(dict(ledger,payload_hash='c'*64),key,current)


class PlatformTests(unittest.TestCase):
    def test_this_system_reports_recovery_truthfully(self):
        self.assertEqual(recovery.recovery_available(), os.name == 'posix')
        with patch.object(recovery.private_storage, 'folder_walk_available', return_value=False):
            self.assertFalse(recovery.recovery_available())

    def test_system_without_recovery_refuses_before_state_access(self):
        with patch.object(recovery, 'recovery_available', return_value=False), \
                patch.object(recovery, 'private_directory', side_effect=AssertionError('State accessed')), \
                patch.object(recovery.sqlite3, 'connect', side_effect=AssertionError('Database opened')):
            for apply in (False, True):
                with self.subTest(apply=apply), self.assertRaises(recovery.RecoveryError) as raised:
                    recovery.recover('fictional-state', selected=[ident()], apply=apply)
                self.assertEqual(str(raised.exception), recovery.UNAVAILABLE)
                self.assertIn('not available on Windows yet', str(raised.exception))
                self.assertIn('Chats on hold', str(raised.exception))

    def test_imports_without_fcntl_and_refuses_with_its_reason_on_windows(self):
        original_import = builtins.__import__
        def without_fcntl(name, *args, **kwargs):
            if name == 'fcntl':
                raise ModuleNotFoundError('Simulated unavailable POSIX module')
            return original_import(name, *args, **kwargs)
        spec = importlib.util.spec_from_file_location('recovery_without_fcntl', recovery.__file__)
        module = importlib.util.module_from_spec(spec)
        with patch.object(builtins, '__import__', side_effect=without_fcntl):
            spec.loader.exec_module(module)
        self.assertFalse(hasattr(module, 'fcntl'))
        with patch.object(module, 'recovery_available', return_value=False), \
                patch.object(module, 'private_directory', side_effect=AssertionError('State accessed')):
            with self.assertRaisesRegex(module.RecoveryError, '^Offline bridge recovery is not available on Windows yet'):
                module.recover('fictional-state')

    @unittest.skipUnless(os.name == 'nt', 'real Windows')
    def test_windows_refuses_cleanly(self):
        with self.assertRaisesRegex(recovery.RecoveryError, '^Offline bridge recovery is not available on Windows yet'):
            recovery.recover(tempfile.gettempdir(), selected=[ident()], apply=True)


@unittest.skipUnless(recovery.recovery_available(), 'Recovery checks proof files with POSIX owner and mode rules: macOS and Linux only')
class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.state = self.root / 'state'; self.state.mkdir(mode=0o700)
        self.codex = self.root / 'sessions'; self.codex.mkdir()
        self.claude = self.root / 'projects'; self.claude.mkdir()
        (self.claude / 'fictional').mkdir()
        self.store_path = self.root / 'plugin-store.json'
        self.store_path.write_text('{}'); self.store_path.chmod(0o600)
        self.lock_path = self.state / 'officer-messages.lock'
        self.lock_path.touch(mode=0o600)
        self.dbpath = self.state / 'officer-messages.sqlite3'
        self.db = sqlite3.connect(self.dbpath)
        self.dbpath.chmod(0o600)
        peer_bridge.shared_schema(self.db)
        self.key = secrets.token_hex(32)
        self.db.execute('INSERT INTO shared_bridge_service VALUES (1,?,?,?)', (self.key, '{}', 1))
        self.db.execute('''CREATE TABLE claude_mod_enrollments (id TEXT PRIMARY KEY, token_hash TEXT,
            agent TEXT, project TEXT, generation TEXT, last_seen REAL, active INTEGER,
            grant_id TEXT, client_id TEXT, connection_seq INTEGER, peer_protocol INTEGER,
            reply_notice_protocol INTEGER, lifecycle_protocol INTEGER)''')
        self.db.commit()
        self.kwargs = dict(codex_sessions=str(self.codex), claude_projects=str(self.claude), claude_store=str(self.store_path))

    def tearDown(self):
        self.db.close(); self.tmp.cleanup()

    def ledger(self, provider='codex', *, legacy=False):
        native, tid, cid = ident(), ident(), ident()
        target = ('x:' if provider == 'codex' else 'c:') + native
        path = self.codex / ('rollout-fictional-' + native + '.jsonl') if provider == 'codex' else self.claude / 'fictional' / (native + '.jsonl')
        path.touch(); project = str(self.root / 'fictional-project')
        enrollment, attempt, generation, turn = ident(), ident(), ident(), ident()
        grant, namespace = ident(), 'watch-owner-runtime-v2:' + native + ':' + ident()
        identity = dict(path=str(path), device=path.stat().st_dev, inode=path.stat().st_ino)
        if provider == 'claude': identity['mod_enrollment'] = enrollment
        revision = recovery.directory_hash([provider, native, project, 'Fictional Agent', identity] + (['claude_mod'] if provider == 'claude' else []))
        snap = dict(agent_id=target, name='Fictional Agent', provider=provider,
                    project_id=recovery.directory_hash(['watch-project-v1', project]), project_label='fictional', identity_revision=revision)
        text, sender = 'Reply with a fictional number.', 'Fictional sender'
        envelope = (recovery.legacy_envelope if legacy else recovery.compact_envelope)(tid, sender, text)
        digest = peer_bridge.mac(self.key, 'watch-bridge-dedupe-v2', json.dumps([target, revision, text, sender], ensure_ascii=True))
        self.db.execute('INSERT INTO shared_bridge_requests VALUES (?,?,?,?,?,?,?,?,?)', (cid,target,json.dumps(snap),digest,tid,ident(),1.,2.,''))
        if provider == 'codex':
            records = [dict(type='session_meta', payload=dict(id=native,cwd=project,source='cli')),
                       dict(type='event_msg',timestamp='1970-01-01T00:00:03Z',payload=dict(type='task_started',turn_id=turn)),
                       dict(type='response_item',timestamp='1970-01-01T00:00:04Z',payload=dict(type='message',role='user',turn_id=turn,content=[dict(type='input_text',text=envelope)])),
                       dict(type='event_msg',timestamp='1970-01-01T00:00:05Z',payload=dict(type='task_complete',turn_id=turn))]
        else:
            token = secrets.token_hex(32)
            self.db.execute('INSERT INTO claude_mod_enrollments VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (enrollment,recovery.sha(token),target,project,generation,time.time(),1,grant,ident(),1,1,0,2))
            p_id, a_id = ident(), ident()
            records = [dict(type='user',uuid=p_id,parentUuid=None,sessionId=native,cwd=project,isSidechain=False,
                       timestamp='1970-01-01T00:00:04Z',origin=dict(kind='plugin',name='watch-owner'),
                       pluginPrompt=dict(name='watch-owner',text=envelope),message=dict(role='user',content=envelope)),
                       dict(type='assistant',uuid=a_id,parentUuid=p_id,sessionId=native,isSidechain=False,
                       timestamp='1970-01-01T00:00:05Z',message=dict(role='assistant',stop_reason='end_turn',content=[dict(type='text',text='WATCH_REPLY '+tid+'\n42')])),
                       dict(type='system',subtype='stop_hook_summary',uuid=ident(),parentUuid=a_id,sessionId=native,isSidechain=False,preventedContinuation=False)]
            receipt = dict(request_id=tid,attempt_id=attempt,generation=generation,turn_id=turn,phase='answered',completed=True,attempted=True,
                           envelope_digest=recovery.sha(json.dumps(envelope,ensure_ascii=False,separators=(',',':'))),events=[],expires_at=901.)
            store = json.loads(self.store_path.read_text())
            store[namespace] = dict(version=2,mode='derived',grant_id=grant,active=True,acknowledged={},native_id=native,project=project,enrollment_id=enrollment,token=token,requests={tid:receipt})
            self.store_path.write_text(json.dumps(store))
        jsonl(path, records); self.db.commit()
        return dict(namespace=namespace,cid=cid,tid=tid,target=target,path=path,records=records,turn=turn,native=native,enrollment=enrollment,attempt=attempt,generation=generation,project=project,envelope=envelope)

    def run_recovery(self, *rows, apply=False):
        return recovery.recover(str(self.state), [r['cid'] for r in rows] if rows else None, apply=apply, **self.kwargs)

    def assert_excluded(self, row):
        result = self.run_recovery(row)
        self.assertEqual(result['requests'][0]['status'], 'excluded', result)
        with self.assertRaises(recovery.RecoveryError): self.run_recovery(row, apply=True)
        self.assertIsNone(peer_lifecycle.get(self.db,row['tid']))

    def lifecycle_receipt(self, row):
        store = json.loads(self.store_path.read_text())
        shard = store.pop(row['namespace'])
        shard['version'] = 3
        receipt = shard['requests'][row['tid']]
        receipt.update(phase='completed', lifecycle_protocol=2, execution_completed=True,
                       capture='answered', origin='peer')
        receipt['events'] = [dict(request_id=row['tid'], attempt_id=row['attempt'],
                                  kind='completed', turn_id=row['turn'], outcome='answered',
                                  event_id=ident(), occurred_at=5000, answer='WATCH_REPLY '+row['tid']+'\n42')]
        store[row['namespace'].replace('runtime-v2:', 'runtime-v3:', 1)] = shard
        return store, receipt

    def test_current_claude_receipt_can_verify_pruned_execution_without_restoring_reply(self):
        row = self.ledger('claude')
        row['turn'] = 'fictional-opaque-turn-😀'
        store, receipt = self.lifecycle_receipt(row)
        receipt['turn_id'] = row['turn']
        self.store_path.write_text(json.dumps(store))
        self.assertEqual(self.run_recovery(row)['requests'][0]['status'], 'eligible')
        receipt['events'] = []  # An acknowledged receipt still requires the same native proof.
        self.store_path.write_text(json.dumps(store))
        self.assertEqual(self.run_recovery(row, apply=True)['requests'][0]['status'], 'recovered')
        record = peer_lifecycle.get(self.db, row['tid'])
        self.assertEqual((record['execution'], record['capture']), ('completed', 'withheld'))
        self.assertEqual(record['evidence']['mod_turn'], row['turn'])

    def test_current_claude_recovery_rejects_uncertain_and_conflicting_receipts(self):
        row = self.ledger('claude')
        original = self.store_path.read_text()
        for field, value in (('generation', ident()), ('turn_id', ident()), ('answer', 'No marker'),
                             ('outcome', 'withheld'), ('occurred_at', False), ('event_id', 'invalid')):
            store, receipt = self.lifecycle_receipt(row)
            target = receipt if field == 'generation' else receipt['events'][0]
            target[field] = value
            if field == 'generation':
                self.db.execute('INSERT OR REPLACE INTO peer_execution VALUES (?,?,?,?,?,?)',
                                (row['tid'], row['target'], 1., 'uncertain', 'pending',
                                 json.dumps({'mod_generation':row['generation']})))
                self.db.commit()
                self.store_path.write_text(json.dumps(store))
                self.assertEqual(self.run_recovery(row)['requests'][0]['status'], 'excluded')
                self.db.execute('DELETE FROM peer_execution WHERE request_id=?', (row['tid'],))
                self.db.commit()
            else:
                self.store_path.write_text(json.dumps(store))
                self.assert_excluded(row)
            # Restore the original fixture for the next mutation.
            self.store_path.write_text(original)

    def test_current_claude_recovery_rejects_malformed_opaque_turns(self):
        row = self.ledger('claude')
        original = self.store_path.read_text()
        for turn in ('', 'x'*129, 'opaque\x00turn', 'opaque\ud800turn'):
            store, receipt = self.lifecycle_receipt(row)
            receipt['turn_id'] = receipt['events'][0]['turn_id'] = turn
            self.store_path.write_text(json.dumps(store))
            self.assert_excluded(row)
            self.store_path.write_text(original)

    def test_dry_run_is_read_only_then_apply_is_withheld_idempotent(self):
        a,b = self.ledger(),self.ledger('claude',legacy=True)
        before = self.dbpath.read_bytes(),self.lock_path.read_bytes(),self.store_path.read_bytes()
        report = self.run_recovery(a,b)
        self.assertEqual([r['status'] for r in report['requests']], ['eligible','eligible'])
        self.assertEqual(before,(self.dbpath.read_bytes(),self.lock_path.read_bytes(),self.store_path.read_bytes()))
        original = list(self.db.execute('SELECT * FROM shared_bridge_requests'))
        self.assertEqual([r['status'] for r in self.run_recovery(a,b,apply=True)['requests']],['recovered','recovered'])
        for row in (a,b):
            saved = peer_lifecycle.get(self.db,row['tid'])
            self.assertEqual((saved['execution'],saved['capture']),('completed','withheld'))
            encoded=json.dumps(saved['evidence'])
            for forbidden in (row['project'],str(row['path']),row['envelope'],'Reply with a fictional number.'):
                self.assertNotIn(forbidden,encoded)
            self.assertFalse(peer_lifecycle.blockers(self.db,row['target']))
        self.assertEqual(list(self.db.execute('SELECT * FROM shared_bridge_requests')),original)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM requests').fetchone()[0],0)
        self.assertEqual([r['status'] for r in self.run_recovery(a,b,apply=True)['requests']],['already_recovered','already_recovered'])
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM peer_execution_events').fetchone()[0],2)

    def test_unknown_claude_receipt_excluded_even_with_final_and_stop_hook(self):
        row=self.ledger('claude');store=json.loads(self.store_path.read_text());rc=store[row['namespace']]['requests'][row['tid']]
        rc['phase']='unknown';rc.pop('completed');self.store_path.write_text(json.dumps(store));self.assert_excluded(row)

    def test_wrong_ledger_hash_or_target_revision_excluded(self):
        for field,value in [('payload_hash','0'*64),('target','x:'+ident())]:
            with self.subTest(field=field):
                row=self.ledger();self.db.execute('UPDATE shared_bridge_requests SET '+field+'=? WHERE client_id=?',(value,row['cid']));self.db.commit();self.assert_excluded(row)

    def test_wrong_attempt_or_turn_against_existing_reservation_rejected(self):
        for field in ('mod_attempt_id','mod_turn','mod_generation'):
            with self.subTest(field=field):
                row=self.ledger('claude')
                self.db.execute('INSERT INTO peer_execution VALUES (?,?,?,?,?,?)',(row['tid'],row['target'],1.,'uncertain','pending',json.dumps({field:ident()})));self.db.commit()
                with self.assertRaises(recovery.RecoveryError):self.run_recovery(row,apply=True)
                self.assertEqual(peer_lifecycle.get(self.db,row['tid'])['execution'],'uncertain')

    def test_codex_missing_start_wrong_turn_duplicate_input_and_gap(self):
        changes=[lambda rs:rs.pop(1),lambda rs:rs[-1]['payload'].update(turn_id=ident()),
                 lambda rs:rs.insert(3,copy.deepcopy(rs[2])),lambda rs:rs.insert(3,dict(type='compacted',payload={})),
                 lambda rs:rs[2]['payload'].pop('turn_id'),
                 lambda rs:rs[2]['payload']['content'].append(dict(type='input_image',image_url='fictional'))]
        for change in changes:
            row=self.ledger();change(row['records']);jsonl(row['path'],row['records']);self.assert_excluded(row)

    def test_dirty_json_and_incomplete_tail_rejected(self):
        for suffix in ('not json\n','{"type":"event_msg"}'):
            row=self.ledger();row['path'].write_text(row['path'].read_text()+suffix);self.assert_excluded(row)

    def test_claude_missing_final_or_stop_or_bad_ancestry_rejected(self):
        changes=[lambda rs:rs.pop(2),lambda rs:rs[1]['message'].update(stop_reason='tool_use'),
                 lambda rs:rs[1].update(parentUuid=ident()),lambda rs:rs[0].update(message=None),
                 lambda rs:rs[1].update(parentUuid={}),lambda rs:rs[2].update(parentUuid=[])]
        for change in changes:
            row=self.ledger('claude');change(row['records']);jsonl(row['path'],row['records']);self.assert_excluded(row)

    def test_malformed_store_receipt_and_native_identity_rejected(self):
        for change in (lambda s,r:s[r['namespace']]['requests'].update({r['tid']:[]}),
                       lambda s,r:s[r['namespace']].update(native_id=ident()),
                       lambda s,r:s[r['namespace']]['requests'][r['tid']].update(completed='true'),
                       lambda s,r:s[r['namespace']]['requests'][r['tid']].update(envelope_digest='0'*64)):
            row=self.ledger('claude');store=json.loads(self.store_path.read_text());change(store,row);self.store_path.write_text(json.dumps(store));self.assert_excluded(row)

    def test_active_writer_and_missing_lock_refuse_apply(self):
        row=self.ledger()
        import fcntl
        with self.lock_path.open('rb') as lock:
            fcntl.flock(lock.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
            with self.assertRaisesRegex(recovery.RecoveryError,'writer is active'):self.run_recovery(row,apply=True)
        # The lock exactly as Motet's messaging store takes it for its lifetime.
        held=recovery.private_storage.open_lock_file(str(self.lock_path))
        try:
            self.assertTrue(recovery.private_storage.try_lock(held))
            with self.assertRaisesRegex(recovery.RecoveryError,'writer is active'):self.run_recovery(row,apply=True)
        finally:
            recovery.private_storage.close_lock(held)
        self.lock_path.unlink()
        with self.assertRaises(recovery.RecoveryError):self.run_recovery(row,apply=True)
        self.assertFalse(self.lock_path.exists())

    def test_one_invalid_selection_rolls_back_entire_apply(self):
        a,b=self.ledger(),self.ledger('claude');b['records'][0]['message']=None;jsonl(b['path'],b['records'])
        with self.assertRaises(recovery.RecoveryError):self.run_recovery(a,b,apply=True)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM peer_execution').fetchone()[0],0)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM peer_execution_events').fetchone()[0],0)

    def test_fresh_source_mutation_rolls_back(self):
        row=self.ledger();original=recovery.Sources.revalidate
        def change(sources):
            row['path'].write_text(row['path'].read_text()+json.dumps(row['records'][2])+'\n'+json.dumps(row['records'][3])+'\n')
            return original(sources)
        with patch.object(recovery.Sources,'revalidate',change),self.assertRaises(recovery.RecoveryError):self.run_recovery(row,apply=True)
        self.assertIsNone(peer_lifecycle.get(self.db,row['tid']))

    def test_append_during_revalidation_hash_rolls_back(self):
        row=self.ledger();original=recovery.codex_transcript.open_regular;changed=False
        def source(root,path):
            nonlocal changed
            fd,st=original(root,path)
            if path==str(row['path']):
                read=fd.read
                def append_on_read(size=-1):
                    nonlocal changed
                    data=read(size)
                    if not changed:
                        changed=True
                        with row['path'].open('a') as out:out.write(json.dumps(row['records'][2])+'\n'+json.dumps(row['records'][3])+'\n')
                    return data
                fd.read=append_on_read
            return fd,st
        with patch.object(recovery.codex_transcript,'open_regular',source),self.assertRaises(recovery.RecoveryError):
            self.run_recovery(row,apply=True)
        self.assertTrue(changed)
        self.assertIsNone(peer_lifecycle.get(self.db,row['tid']))

    def test_receipt_store_timestamp_touch_with_identical_bytes_is_safe(self):
        row=self.ledger('claude');before=self.store_path.read_bytes();original=recovery.Sources.revalidate
        def touch(sources):
            st=self.store_path.stat();os.utime(self.store_path,ns=(st.st_atime_ns,st.st_mtime_ns+1000000))
            return original(sources)
        with patch.object(recovery.Sources,'revalidate',touch):result=self.run_recovery(row,apply=True)
        self.assertEqual(result['requests'][0]['status'],'recovered')
        self.assertEqual(self.store_path.read_bytes(),before)

    def test_receipt_store_same_length_change_swap_or_privacy_weakening_refused(self):
        for change in ('bytes','swap','permissions'):
            with self.subTest(change=change):
                row=self.ledger('claude');original=recovery.Sources.revalidate
                def mutate(sources):
                    if change=='bytes':self.store_path.write_text(self.store_path.read_text().replace('"answered"','"unknown "'))
                    elif change=='swap':
                        fresh=self.store_path.with_suffix('.new');fresh.write_bytes(self.store_path.read_bytes());fresh.chmod(0o600);fresh.replace(self.store_path)
                    else:self.store_path.chmod(0o644)
                    return original(sources)
                with patch.object(recovery.Sources,'revalidate',mutate),self.assertRaises(recovery.RecoveryError):self.run_recovery(row,apply=True)
                self.assertIsNone(peer_lifecycle.get(self.db,row['tid']))
                self.store_path.chmod(0o600)

    def test_receipt_mutation_during_initial_or_final_hash_rolls_back(self):
        for when in (2,3):  # First read parses; subsequent reads revalidate bytes.
            with self.subTest(read=when):
                row=self.ledger('claude');original=recovery.codex_transcript.open_regular;reads=0
                def source(root,path):
                    fd,st=original(root,path)
                    if path==str(self.store_path):
                        read=fd.read
                        def mutate_on_read(size=-1):
                            nonlocal reads
                            data=read(size);reads+=1
                            if reads==when:self.store_path.write_text(self.store_path.read_text().replace('"answered"','"unknown "'))
                            return data
                        fd.read=mutate_on_read
                    return fd,st
                with patch.object(recovery.codex_transcript,'open_regular',source),self.assertRaises(recovery.RecoveryError):self.run_recovery(row,apply=True)
                self.assertGreaterEqual(reads,when)
                self.assertIsNone(peer_lifecycle.get(self.db,row['tid']))

    def test_no_retained_payload_and_no_apply_without_allowlist(self):
        row=self.ledger();self.db.execute('INSERT INTO requests VALUES (?,?)',(row['tid'],'{}'));self.db.commit();self.assert_excluded(row)
        with self.assertRaises(recovery.RecoveryError):recovery.recover(str(self.state),apply=True,**self.kwargs)

    def test_private_dir_symlink_store_and_source_rejected(self):
        row=self.ledger('claude');self.state.chmod(0o755)
        with self.assertRaises(recovery.RecoveryError):self.run_recovery(row)
        self.state.chmod(0o700)
        other=self.root/'actual-store.json';self.store_path.rename(other);self.store_path.symlink_to(other);self.assert_excluded(row)

    def test_late_claude_events_cannot_publish_or_reacquire_capacity(self):
        row=self.ledger('claude');self.run_recovery(row,apply=True)
        store=officer_messaging.MessagingStore(str(self.state),str(self.codex))
        try:
            store.db.execute('UPDATE claude_mod_enrollments SET generation=?,last_seen=? WHERE id=?',(row['generation'],time.time(),row['enrollment']));store.db.commit()
            entry=store.mods.get(row['enrollment'])
            common=dict(client_id=entry['client_id'],generation=entry['generation'],native_id=row['native'],request_id=row['tid'],attempt_id=row['attempt'])
            for kind in ('started','unknown','answered'):
                args=dict(common,kind=kind)
                if kind in ('started','answered'):args['turn_id']=row['turn']
                if kind=='answered':args['answer']='WATCH_REPLY '+row['tid']+'\n42'
                with store.db:store.mods.event(entry,args)
                saved=peer_lifecycle.get(store.db,row['tid'])
                self.assertEqual((saved['execution'],saved['capture']),('completed','withheld'))
                self.assertEqual(store.db.execute('SELECT COUNT(*) FROM requests').fetchone()[0],0)
            # Old historical receipts never negotiate v2 retroactively.
            with self.assertRaises(claude_mod.ModError):
                with store.db:store.mods.event(entry,dict(common,kind='completed',turn_id=row['turn'],outcome='answered',answer='WATCH_REPLY '+row['tid']+'\n42',event_id=ident(),occurred_at=5000))
            self.assertFalse(peer_lifecycle.blockers(store.db,row['target']))
        finally:store.close()

    def test_earlier_terminal_and_later_abort_are_not_original_completion(self):
        for position, kind in ((2,'task_complete'), (4,'turn_aborted'), (4,'task_complete')):
            row=self.ledger()
            row['records'].insert(position,dict(type='event_msg',timestamp='1970-01-01T00:00:05Z',
                                               payload=dict(type=kind,turn_id=row['turn'])))
            jsonl(row['path'],row['records']);self.assert_excluded(row)

    def test_receipt_namespace_mode_grant_and_conflicts_are_checked(self):
        changes=[lambda s,r:s.update({'unrelated':s.pop(r['namespace'])}),
                 lambda s,r:s[r['namespace']].update(mode='manual'),
                 lambda s,r:s[r['namespace']].update(grant_id=ident()),
                 lambda s,r:s[r['namespace']]['requests'][r['tid']].update(events=[{'kind':'invented'}])]
        for change in changes:
            row=self.ledger('claude');store=json.loads(self.store_path.read_text());change(store,row);self.store_path.write_text(json.dumps(store));self.assert_excluded(row)
        row=self.ledger('claude');store=json.loads(self.store_path.read_text());other=copy.deepcopy(store[row['namespace']])
        other['requests'][row['tid']]['attempt_id']=ident()
        store['watch-owner-runtime-v2:'+row['native']+':'+ident()]=other
        self.store_path.write_text(json.dumps(store));self.assert_excluded(row)

    def test_same_path_replacement_cannot_supply_original_pin(self):
        row=self.ledger();other=row['path'].with_suffix('.new');jsonl(other,row['records']);other.replace(row['path']);self.assert_excluded(row)

    def test_recovery_provenance_survives_migration_and_conflicting_reapply_fails(self):
        row=self.ledger();self.run_recovery(row,apply=True)
        before=peer_lifecycle.get(self.db,row['tid']);peer_lifecycle.migrate(self.db);self.db.commit()
        self.assertEqual(peer_lifecycle.get(self.db,row['tid']),before)
        row['records'][-1]['timestamp']='1970-01-01T00:00:06Z';jsonl(row['path'],row['records'])
        with self.assertRaises(recovery.RecoveryError):self.run_recovery(row,apply=True)
        self.assertEqual(peer_lifecycle.get(self.db,row['tid']),before)

    def test_explicit_retirement_is_separate_unknown_policy_and_idempotent(self):
        row=self.ledger('claude');store=json.loads(self.store_path.read_text())
        store[row['namespace']]['requests'][row['tid']].update(phase='unknown',completed=False);self.store_path.write_text(json.dumps(store))
        self.assertEqual(self.run_recovery(row)['requests'][0]['status'],'excluded')
        before=self.dbpath.read_bytes()
        kwargs=dict(retire_selected=[row['cid']],**self.kwargs)
        result=recovery.recover(str(self.state),**kwargs)
        self.assertEqual(result['requests'][0]['status'],'retirement_eligible');self.assertEqual(before,self.dbpath.read_bytes())
        result=recovery.recover(str(self.state),apply=True,**kwargs)
        self.assertEqual(result['requests'][0]['status'],'retired')
        saved=peer_lifecycle.get(self.db,row['tid'])
        self.assertEqual((saved['execution'],saved['capture']),('retired','withheld'))
        self.assertEqual(saved['evidence']['owner_retirement']['provider_outcome'],'unknown')
        self.assertNotIn('historical_completion',saved['evidence'])
        self.assertEqual(recovery.recover(str(self.state),apply=True,**kwargs)['requests'][0]['status'],'already_retired')
        self.assertFalse(peer_lifecycle.blockers(self.db,row['target']))

    def test_proof_and_retirement_batch_is_atomic_and_cannot_overlap(self):
        row=self.ledger()
        with self.assertRaises(recovery.RecoveryError):
            recovery.recover(str(self.state),[row['cid']],retire_selected=[ident()],apply=True,**self.kwargs)
        self.assertIsNone(peer_lifecycle.get(self.db,row['tid']))
        with self.assertRaises(recovery.RecoveryError):
            recovery.recover(str(self.state),[row['cid']],retire_selected=[row['cid']],apply=True,**self.kwargs)

    def test_retirement_can_handle_retained_unknown_without_restoring_reply(self):
        row=self.ledger('claude')
        data=dict(request_id=row['tid'],agent=row['target'],created=1.,launched=True,origin='peer',bridge_version=2,
                  runtime='claude',transport='claude_mod',state='unknown',reply='',mod_enrollment=row['enrollment'],
                  mod_attempt_id=row['attempt'],mod_generation=row['generation'],mod_turn=row['turn'],
                  mod_project=row['project'],target_project=row['project'])
        self.db.execute('INSERT INTO requests VALUES (?,?)',(row['tid'],json.dumps(data)));self.db.commit()
        result=recovery.recover(str(self.state),retire_selected=[row['cid']],apply=True,**self.kwargs)
        self.assertEqual(result['requests'][0]['provider_outcome'],'unknown')
        data=json.loads(self.db.execute('SELECT data FROM requests WHERE id=?',(row['tid'],)).fetchone()[0])
        self.assertEqual(data['state'],'unknown');self.assertEqual(data['reply'],'')
        self.assertNotEqual(data.get('execution_outcome'),'completed')

    def test_proof_never_relabels_owner_retirement_completed(self):
        row=self.ledger();recovery.recover(str(self.state),retire_selected=[row['cid']],apply=True,**self.kwargs)
        with self.assertRaises(recovery.RecoveryError):self.run_recovery(row,apply=True)
        self.assertEqual(peer_lifecycle.get(self.db,row['tid'])['execution'],'retired')




@unittest.skipIf(os.name == 'nt', 'POSIX private bridge state')
class CodexWakeRouteTests(unittest.TestCase):
    """Real directory and room snapshot, with fictional native files and a mocked queue."""

    def setUp(self):
        import chat_directory
        import server
        self.directory_module, self.server = chat_directory, server
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(os.path.realpath(self.temp.name))
        self.root.chmod(0o700)
        self.codex = self.root / 'codex'
        self.sessions = self.codex / 'sessions'
        self.claude = self.root / 'fictional-claude-projects'
        self.project = self.root / 'fictional-orchard'
        for folder in (self.sessions, self.claude, self.project):
            folder.mkdir(parents=True)
        self.native = ident()
        self.aid = 'x:' + self.native
        self.path = self.sessions / ('rollout-' + self.native + '.jsonl')
        self.append('session_meta', {'id': self.native, 'cwd': str(self.project), 'source': 'vscode'})
        self.append('event_msg', {'type': 'task_complete', 'turn_id': 'fictional-completed-turn'})
        then = time.time() - 30 * 60
        os.utime(self.path, (then, then))
        jsonl(self.codex / 'session_index.jsonl', [{'id': self.native, 'thread_name': 'Cedar'}])
        with sqlite3.connect(self.codex / 'state_5.sqlite') as db:
            db.execute('CREATE TABLE threads '
                       '(id TEXT PRIMARY KEY, rollout_path TEXT, cwd TEXT, archived INTEGER, source TEXT)')
            db.execute('INSERT INTO threads VALUES (?,?,?,?,?)',
                       (self.native, str(self.path), str(self.project), 0, 'vscode'))
        self.store = officer_messaging.MessagingStore(str(self.root / 'state'), str(self.sessions))
        self.addCleanup(self.store.close)
        self.store.available = True
        self.store.room_quiet = server.ROOM_QUIET
        self.running, self.followed, self.scan_ready = True, False, True
        self.opened = []
        self.store.codex_app_running = lambda: self.running
        self.store.codex_open = self.opened.append
        self.directory = chat_directory.ChatDirectory(
            str(self.codex), str(self.claude), live_snapshot=self.snapshot,
            policy={'history_days': 'all'}, cache_seconds=100)
        self.refresh()
        self.selected = self.selection()
        self.store.shared.directory = self.directory
        credential = peer_bridge.initialize_service(
            self.store.db, {'providers': ['codex', 'claude'], 'history_days': 'all'})
        self.auth = peer_bridge.service_credential(self.store.db, credential['credential_id'])

    def append(self, typ, payload):
        with self.path.open('a', encoding='utf-8') as source:
            source.write(json.dumps({'type': typ, 'payload': payload}) + '\n')

    def snapshot(self):
        agents = {self.aid: {'runtime': 'Codex', 'cwd': str(self.project)}} if self.followed else {}
        with patch.object(self.server, 'AGENTS', agents), \
                patch.dict(self.server.SCAN, {'ready': self.scan_ready}), \
                patch.object(self.server, 'codex_desktop_running', return_value=self.running):
            return self.server.shared_directory_snapshot(self.store)

    def refresh(self):
        for _ in range(200):
            if self.directory.refresh(force=True)['complete']:
                return
        self.fail('Fictional directory discovery did not finish')

    def selection(self):
        return next(entry for entry in self.directory.list_agents()['agents'] if entry['agent_id'] == self.aid)

    def send(self, client=None):
        selection = self.selected
        client = client or ident()
        self.store.shared.send(self.auth, self.aid, selection['identity_revision'],
                               'Fictional Orchard question.', client, 'Fictional sender')
        transport = self.store.db.execute(
            'SELECT transport_id FROM shared_bridge_requests WHERE client_id=?', (client,)).fetchone()[0]
        return client, transport

    def row(self, transport):
        return next(row for row in self.store._rows() if row['request_id'] == transport)

    def tick(self):
        from unittest.mock import Mock
        process = Mock()
        process.wait.return_value = 0
        with patch.object(officer_messaging.subprocess, 'Popen', return_value=process) as launch:
            self.store.tick()
        self.assertEqual(self.opened, [])
        return launch

    def assert_refused(self, expected=None):
        before = self.store.db.execute('SELECT COUNT(*) FROM shared_bridge_requests').fetchone()[0]
        with self.assertRaises(peer_bridge.PeerError) as caught:
            self.send()
        if expected is not None:
            self.assertEqual(str(caught.exception), expected)
        self.assertEqual(self.store.db.execute('SELECT COUNT(*) FROM shared_bridge_requests').fetchone()[0], before)
        return caught.exception

    def test_restart_idle_30_minutes_uses_quiet_route_and_queues_once(self):
        self.assertFalse(self.server.active(str(self.path), time.time()))
        self.assertLess(time.time() - self.path.stat().st_mtime, self.server.ROOM_QUIET)
        self.assertTrue(self.directory._entries[self.aid]['outside_room'])
        client, transport = self.send()
        self.assertIsInstance(self.row(transport)['codex_quiet'], dict)
        self.send(client)
        launch = self.tick()
        self.assertEqual(launch.call_count, 1)
        self.assertEqual(launch.call_args.args[0][1:4], ['queue', '--thread', self.native])
        self.tick().assert_not_called()

    def test_followed_idle_30_minutes_uses_reachable_route_without_quiet_mark(self):
        self.followed = True
        self.refresh()
        self.assertFalse(self.directory._entries[self.aid].get('outside_room', False))
        _, transport = self.send()
        self.assertNotIn('codex_quiet', self.row(transport))
        self.tick().assert_called_once()

    def test_rejoin_between_admission_lookups_keeps_the_original_quiet_row(self):
        original = self.store.shared._resolve
        calls = []
        def resolve(*args, **kwargs):
            if kwargs.get('admission'):
                calls.append(True)
                if len(calls) == 2:
                    self.followed = True
            return original(*args, **kwargs)
        with patch.object(self.store.shared, '_resolve', side_effect=resolve):
            _, transport = self.send()
        self.assertEqual(len(calls), 2)
        self.assertIsInstance(self.row(transport)['codex_quiet'], dict)
        self.tick().assert_called_once()

    def test_rejoin_after_reservation_keeps_the_original_quiet_row(self):
        _, transport = self.send()
        self.followed = True
        self.tick().assert_called_once()
        self.assertIsInstance(self.row(transport)['codex_quiet'], dict)

    def stopped_until_resume(self, kind, resume_type, resume):
        self.append('event_msg', {'type': kind})
        self.append('event_msg', {'type': 'token_count'})
        self.assert_refused("Cedar's last turn was stopped, so Motet didn't send this. Nothing was sent.")
        self.append(resume_type, resume)
        _, transport = self.send()
        self.assertIsInstance(self.row(transport)['codex_quiet'], dict)
        self.tick().assert_called_once()

    def test_turn_aborted_and_heartbeat_stay_stopped_until_task_started(self):
        self.stopped_until_resume('turn_aborted', 'event_msg',
                                 {'type': 'task_started', 'turn_id': 'fictional-new-turn'})

    def test_task_aborted_and_heartbeat_stay_stopped_until_user_message(self):
        self.stopped_until_resume('task_aborted', 'response_item',
                                 {'type': 'message', 'role': 'user', 'content': [
                                     {'type': 'input_text', 'text': 'A new fictional question.'}],
                                  'internal_chat_message_metadata_passthrough': {
                                      'content_item_kinds': ['user.text'],
                                      'content_item_metadata': [{'provenance': {'type': 'user'}}]}})

    def test_unproven_user_record_does_not_clear_a_stop(self):
        self.append('event_msg', {'type': 'turn_aborted'})
        self.append('response_item', {'type': 'message', 'role': 'user',
                                     'content': [{'type': 'input_text', 'text': 'Unproven fictional input.'}]})
        self.assert_refused("Cedar's last turn was stopped, so Motet didn't send this. Nothing was sent.")

    def test_native_user_message_event_clears_a_stop(self):
        self.stopped_until_resume('task_aborted', 'event_msg',
                                 {'type': 'user_message', 'message': 'A new fictional question.'})

    def test_context_injection_does_not_clear_a_stop(self):
        self.append('event_msg', {'type': 'turn_aborted'})
        self.append('response_item', {'type': 'message', 'role': 'user', 'id': ident(),
            'content': [{'type': 'input_text', 'text': 'Fictional injected environment.'}],
            'internal_chat_message_metadata_passthrough': {
                'turn_id': ident(), 'create_time': '2026-01-01T00:00:00Z',
                'content_item_kinds': ['environments.environment_context'],
                'content_item_metadata': [{'provenance': {'type': 'harness', 'hook': False}}]}})
        self.append('event_msg', {'type': 'token_count'})
        self.assert_refused("Cedar's last turn was stopped, so Motet didn't send this. Nothing was sent.")

    def test_worker_rechecks_stop_even_when_the_chat_has_rejoined(self):
        _, transport = self.send()
        self.followed = True
        self.append('event_msg', {'type': 'task_aborted'})
        self.append('event_msg', {'type': 'token_count'})
        self.tick().assert_not_called()
        row = self.row(transport)
        self.assertEqual(row['state'], 'failed')
        self.assertIn("Cedar's last turn was stopped", row.get('error', ''))

    def test_missing_native_archive_evidence_refuses_admission(self):
        (self.codex / 'state_5.sqlite').unlink()
        self.assert_refused("Motet couldn't confirm Cedar is available. Nothing was sent.")

    def test_native_archive_evidence_disappearing_during_check_refuses_admission(self):
        target = self.directory.resolve(self.aid, self.selected['identity_revision'], require_reachable=False)
        original, calls = peer_bridge.codex_transcript.index, []
        def disappears(*args, **kwargs):
            calls.append(True)
            return original(*args, **kwargs) if len(calls) == 1 else None
        with patch.object(peer_bridge.codex_transcript, 'index', side_effect=disappears):
            self.assertIsNone(self.store.shared._quiet_evidence(target, {'complete': True}))
        self.assertGreaterEqual(len(calls), 4)

    def test_wake_evidence_checks_descriptor_against_the_selected_pin(self):
        target = self.directory.resolve(self.aid, self.selected['identity_revision'], require_reachable=False)
        target['identity']['inode'] += 1
        self.assertIsNone(self.store.shared._quiet_evidence(target, {'complete': True}))

    def test_rejoin_stopped_before_reservation_is_refused_without_a_row(self):
        original, calls = self.store.shared._resolve, []
        def resolve(*args, **kwargs):
            if kwargs.get('admission'):
                calls.append(True)
                if len(calls) == 2:
                    self.followed = True
                    self.append('event_msg', {'type': 'turn_aborted'})
                    self.append('event_msg', {'type': 'token_count'})
            return original(*args, **kwargs)
        with patch.object(self.store.shared, '_resolve', side_effect=resolve):
            self.assert_refused("Cedar's last turn was stopped, so Motet didn't send this. Nothing was sent.")

    def test_worker_rechecks_stop_while_still_outside_the_room(self):
        _, transport = self.send()
        self.append('event_msg', {'type': 'turn_aborted'})
        self.append('event_msg', {'type': 'token_count'})
        self.tick().assert_not_called()
        self.assertEqual(self.row(transport)['state'], 'failed')

    def test_stop_more_than_one_read_step_back_is_still_found(self):
        self.append('event_msg', {'type': 'turn_aborted'})
        for _ in range(peer_bridge.QUIET_TAIL // 32):
            self.append('event_msg', {'type': 'token_count'})
        self.assertGreater(self.path.stat().st_size, peer_bridge.QUIET_TAIL)
        self.assert_refused("Cedar's last turn was stopped, so Motet didn't send this. Nothing was sent.")

    def test_no_decision_within_the_read_back_bound_refuses(self):
        self.append('event_msg', {'type': 'turn_aborted'})
        for _ in range(3 * peer_bridge.QUIET_TAIL // 32):
            self.append('event_msg', {'type': 'token_count'})
        with patch.object(peer_bridge, 'QUIET_MAX', 2 * peer_bridge.QUIET_TAIL):
            self.assert_refused('Cedar\u2019s last turn is too long for Motet to check, so nothing was sent. Send any message in Cedar\u2019s chat in Codex, then ask again.')

    def long_tool_outputs(self, count=6):
        for number in range(count):
            self.append('response_item', {'type': 'function_call_output', 'call_id': str(number),
                                         'output': 'x' * (2 * 1024 * 1024)})

    def test_start_over_eight_mib_back_is_admitted_with_the_production_bound(self):
        self.assertEqual(peer_bridge.QUIET_MAX, 64 * 1024 * 1024)
        self.assertEqual(peer_bridge.QUIET_TAIL, 65536)
        self.append('event_msg', {'type': 'task_started', 'turn_id': 'fictional-long-turn'})
        self.long_tool_outputs()
        self.assertGreater(self.path.stat().st_size, 8 * 1024 * 1024)
        _, transport = self.send()
        self.assertIsInstance(self.row(transport)['codex_quiet'], dict)

    def test_stop_inside_a_large_last_turn_is_still_refused(self):
        self.append('event_msg', {'type': 'task_started', 'turn_id': 'fictional-long-turn'})
        self.long_tool_outputs(3)
        self.append('event_msg', {'type': 'task_aborted'})
        self.long_tool_outputs(3)
        self.assert_refused("Cedar's last turn was stopped, so Motet didn't send this. Nothing was sent.")

    def test_one_record_crossing_the_production_bound_has_admission_only_wording(self):
        self.append('event_msg', {'type': 'task_started', 'turn_id': 'fictional-older-turn'})
        with self.path.open('ab') as source:
            source.write(b'{"type":"response_item","payload":{"type":"function_call_output","output":"')
            for _ in range(65):
                source.write(b'x' * (1024 * 1024))
            source.write(b'"}}\n')
        self.assertGreater(self.path.stat().st_size, peer_bridge.QUIET_MAX)
        self.assert_refused('Cedar\u2019s last turn is too long for Motet to check, so nothing was sent. Send any message in Cedar\u2019s chat in Codex, then ask again.')
        target = self.directory.resolve(self.aid, self.selected['identity_revision'], require_reachable=False)
        self.assertIsNone(self.store.shared._quiet_evidence(target, {'complete': True}))
        self.assertEqual(self.store._rows(), [])

    def test_json_escaped_stop_type_is_decoded_before_deciding(self):
        self.append('event_msg', {'type': 'task_started', 'turn_id': 'fictional-older-turn'})
        with self.path.open('ab') as source:
            source.write(b'{"type":"event_msg","payload":{"type":"turn_\\u0061borted"}}\n')
        self.assert_refused("Cedar's last turn was stopped, so Motet didn't send this. Nothing was sent.")

    def test_malformed_record_without_decision_keywords_still_refuses(self):
        self.append('event_msg', {'type': 'task_started', 'turn_id': 'fictional-older-turn'})
        with self.path.open('ab') as source:
            source.write(b'{"unexpected":not_json}\n')
        self.assert_refused("Motet couldn't confirm Cedar is available. Nothing was sent.")

    def test_malformed_decisive_record_still_refuses(self):
        self.append('event_msg', {'type': 'task_started', 'turn_id': 'fictional-older-turn'})
        with self.path.open('ab') as source:
            source.write(b'{"type":"event_msg","payload":{"type":"turn_aborted"}\n')
        self.assert_refused("Motet couldn't confirm Cedar is available. Nothing was sent.")

    def test_tool_output_quoting_a_start_cannot_clear_a_stop(self):
        self.append('event_msg', {'type': 'turn_aborted'})
        self.append('response_item', {'type': 'function_call_output', 'output': 'task_started'})
        self.assert_refused("Cedar's last turn was stopped, so Motet didn't send this. Nothing was sent.")

    def test_worker_bound_refusal_does_not_claim_a_reserved_message_was_unsent(self):
        _, transport = self.send()
        self.long_tool_outputs(1)
        with patch.object(peer_bridge, 'QUIET_MAX', 2 * peer_bridge.QUIET_TAIL):
            self.tick().assert_not_called()
        row = self.row(transport)
        self.assertEqual(row['state'], 'failed')
        self.assertNotIn('last turn is too long', row['error'])
        self.assertEqual(len(self.store._rows()), 1)

    def test_bound_after_rejoining_before_reservation_still_uses_admission_wording(self):
        original, calls = self.store.shared._resolve, []
        def resolve(*args, **kwargs):
            if kwargs.get('admission'):
                calls.append(True)
                if len(calls) == 2:
                    self.followed = True
                    self.long_tool_outputs(1)
            return original(*args, **kwargs)
        with patch.object(self.store.shared, '_resolve', side_effect=resolve), \
                patch.object(peer_bridge, 'QUIET_MAX', 2 * peer_bridge.QUIET_TAIL):
            self.assert_refused('Cedar\u2019s last turn is too long for Motet to check, so nothing was sent. Send any message in Cedar\u2019s chat in Codex, then ask again.')
        self.assertEqual(len(calls), 2)

    def test_stop_split_across_read_steps_with_an_older_start_is_refused_as_stopped(self):
        self.append('event_msg', {'type': 'task_started', 'turn_id': 'fictional-older-turn'})
        before = self.path.stat().st_size
        self.append('event_msg', {'type': 'turn_aborted'})
        stop_length = self.path.stat().st_size - before
        # Size a final record so the first read step's start falls inside the stop line.
        base = len(json.dumps({'type': 'event_msg', 'payload': {'type': 'token_count', 'pad': ''}})) + 1
        target = peer_bridge.QUIET_TAIL + 1 - stop_length // 2
        self.append('event_msg', {'type': 'token_count', 'pad': 'x' * (target - base)})
        size = self.path.stat().st_size
        boundary = size - 1 - peer_bridge.QUIET_TAIL
        self.assertTrue(before < boundary < before + stop_length, 'the stop line must straddle the step boundary')
        self.assert_refused("Cedar's last turn was stopped, so Motet didn't send this. Nothing was sent.")

    def test_decisive_record_in_a_last_partial_step_is_used(self):
        self.append('event_msg', {'type': 'turn_aborted'})
        self.append('event_msg', {'type': 'task_started', 'turn_id': 'fictional-resumed-turn'})
        for _ in range(3 * peer_bridge.QUIET_TAIL // 32):
            self.append('event_msg', {'type': 'token_count'})
        # A bound that ends partway into a step still reads up to the bound.
        size = self.path.stat().st_size
        with patch.object(peer_bridge, 'QUIET_MAX', size - 40):
            _, transport = self.send()
        self.assertIsInstance(self.row(transport)['codex_quiet'], dict)

    def scan_hook(self, action):
        """Run `action` once, from inside the evidence scan's final archive lookup."""
        original_open, original_index = peer_bridge.codex_transcript.open_pinned, peer_bridge.codex_transcript.index
        state = {'scanning': False, 'done': False}

        def opened(*args, **kwargs):
            result = original_open(*args, **kwargs)
            if sys._getframe(1).f_code.co_name == '_quiet_evidence':
                state['scanning'] = True                        # the evidence scan has its snapshot
            return result

        def indexed(*args, **kwargs):
            if state['scanning'] and not state['done']:
                state['done'] = True
                action()
            return original_index(*args, **kwargs)
        return patch.multiple(peer_bridge.codex_transcript, open_pinned=opened, index=indexed), state

    def test_stop_written_during_the_final_archive_lookup_refuses(self):
        self.append('event_msg', {'type': 'task_started', 'turn_id': 'fictional-turn'})
        hook, state = self.scan_hook(lambda: self.append('event_msg', {'type': 'turn_aborted'}))
        with hook:
            self.assert_refused("Motet couldn't confirm Cedar is available. Nothing was sent.")
        self.assertTrue(state['done'], 'the Stop must land inside the scan, after its snapshot')

    def test_archive_changed_during_the_scan_is_refused_by_the_final_lookup(self):
        self.append('event_msg', {'type': 'task_started', 'turn_id': 'fictional-turn'})

        def archive():
            with sqlite3.connect(self.codex / 'state_5.sqlite') as db:
                db.execute('UPDATE threads SET archived=1')
        hook, state = self.scan_hook(archive)
        with hook:
            self.assert_refused("Motet couldn't confirm Cedar is available. Nothing was sent.")
        self.assertTrue(state['done'], 'the archive must change inside the scan, after its snapshot')

    def test_long_completed_turn_after_a_start_is_admitted(self):
        # A working chat's last turn often writes far more than one read step
        # (tool output); its start must still be found and the chat admitted.
        self.append('event_msg', {'type': 'task_started', 'turn_id': 'fictional-long-turn'})
        self.append('event_msg', {'type': 'user_message', 'message': 'Fictional question.'})
        for number in range(40):
            self.append('response_item', {'type': 'function_call_output', 'call_id': str(number), 'output': 'x' * 2000})
        self.append('event_msg', {'type': 'task_complete', 'turn_id': 'fictional-long-turn'})
        self.assertGreater(self.path.stat().st_size, peer_bridge.QUIET_TAIL)
        _, transport = self.send()
        self.assertIsInstance(self.row(transport)['codex_quiet'], dict)

    def test_archived_after_admission_outside_the_room_is_refused_at_the_worker(self):
        _, transport = self.send()
        self.change_evidence('archive')
        self.tick().assert_not_called()
        self.assertEqual(self.row(transport)['state'], 'failed')

    def test_partial_evidence_refuses_admission(self):
        with self.path.open('ab') as source:
            source.write(b'{"type":"event_msg"')
        self.assert_refused("Motet couldn't confirm Cedar is available. Nothing was sent.")

    def test_complete_json_without_its_record_newline_refuses_admission(self):
        with self.path.open('ab') as source:
            source.write(json.dumps({'type': 'event_msg', 'payload': {'type': 'token_count'}}).encode())
        self.assert_refused("Motet couldn't confirm Cedar is available. Nothing was sent.")

    def change_evidence(self, case):
        if case == 'archive':
            with sqlite3.connect(self.codex / 'state_5.sqlite') as db:
                db.execute('UPDATE threads SET archived=1')
        elif case == 'identity':
            replacement = self.path.with_suffix('.replacement')
            replacement.write_bytes(self.path.read_bytes())
            os.replace(replacement, self.path)
        elif case == 'app':
            self.running = False
        elif case == 'discovery':
            self.directory.status = lambda: {'complete': False, 'reasons': [self.directory_module._WALK_PENDING]}
        else:
            (self.codex / 'state_5.sqlite').unlink()

    def worker_refuses_changed_evidence(self, case):
        _, transport = self.send()
        self.followed = True
        self.change_evidence(case)
        self.tick().assert_not_called()
        self.assertEqual(self.row(transport)['state'], 'failed')

    def test_worker_rechecks_native_archive_after_rejoin(self):
        self.worker_refuses_changed_evidence('archive')

    def test_worker_rechecks_pinned_identity_after_rejoin(self):
        self.worker_refuses_changed_evidence('identity')

    def test_worker_rechecks_app_after_rejoin(self):
        self.worker_refuses_changed_evidence('app')

    def test_worker_rechecks_discovery_after_rejoin(self):
        self.worker_refuses_changed_evidence('discovery')

    def test_worker_rechecks_native_index_after_rejoin(self):
        self.worker_refuses_changed_evidence('missing index')

    def test_archived_selection_is_refused_at_admission(self):
        self.change_evidence('archive')
        self.assert_refused()

    def test_changed_pinned_identity_is_refused_at_admission(self):
        self.change_evidence('identity')
        self.assert_refused()

    def test_stopped_app_is_refused_at_admission(self):
        self.change_evidence('app')
        self.assert_refused("Motet couldn't confirm Cedar is available. Nothing was sent.")

    def test_incomplete_discovery_is_named_at_admission(self):
        self.change_evidence('discovery')
        self.assert_refused('Motet is still finding chats, so nothing was sent to Cedar.')


if __name__ == '__main__':
    unittest.main()
