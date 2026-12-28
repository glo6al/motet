"""Historical notices keep their existing maintenance and acknowledgment boundaries."""
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import uuid

from duplum import delivery_records, peer_bridge as bridge, peer_reply_delivery as replies


class Connection(sqlite3.Connection):
    failure = None
    failure_prefix = None
    entry_failure = None
    def execute(self,sql,params=()):
        if self.failure is not None and sql.startswith(self.failure_prefix):
            raise self.failure
        return super().execute(sql,params)
    def __enter__(self):
        if self.entry_failure is not None:
            raise self.entry_failure
        return super().__enter__()


class ReplyCases(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = sqlite3.connect(str(Path(self.temp.name)/'records.sqlite3'),factory=Connection)
        self.addCleanup(self.db.close)
        bridge.shared_schema(self.db)
        self.db.commit()
        self.host = SimpleNamespace(db=self.db,lock=threading.RLock())
        self.manager = replies.ReplyDelivery(self.host)
        self.observer = sqlite3.connect(str(Path(self.temp.name)/'records.sqlite3'))
        self.addCleanup(self.observer.close)
        self.now = 1_700_000_000.25
        clock = patch.object(replies.time,'time',return_value=self.now)
        clock.start()
        self.addCleanup(clock.stop)
        self.eid,self.agent = str(uuid.uuid4()),'c:'+str(uuid.uuid4())
        self.entry = dict(id=self.eid,agent=self.agent,project='fictional-project',grant_id=None)
        self.key = dict(id=str(uuid.uuid4()),secret='a'*64,providers=['codex'],created=self.now-10)

    def seed(self,*,state='pending',old=True):
        # No current writer creates notices; these are retained historical shapes.
        row = dict(request_id=str(uuid.uuid4()),notice_id=str(uuid.uuid4()),hook_id=self.key['id'],
            state=state,attempt_id=str(uuid.uuid4()),attempted_at=self.now-1,mod_enrollment=self.eid,
            source=dict(agent_id=self.agent,project=self.entry['project']),error='',
            receipt_hash='b'*64,text='Fictional retained content.')
        created = self.now-bridge.RETENTION-.25 if old else self.now
        with self.db:
            self.db.execute('INSERT OR IGNORE INTO peer_reply_hook_credentials VALUES (?,?,1,?,?)',
                (self.key['id'],self.key['secret'],json.dumps(self.key['providers']),self.key['created']))
            self.db.execute('INSERT INTO peer_reply_deliveries VALUES (?,?,?,?,?,?,0)',
                (row['request_id'],row['notice_id'],state,created,created,json.dumps(row)))
        return row

    def stored(self,row,observer=False):
        db = self.observer if observer else self.db
        return db.execute('SELECT state,data,pruned FROM peer_reply_deliveries WHERE request_id=?',(row['request_id'],)).fetchone()

    def test_tick_success_commits_revocation_and_private_tombstone_to_another_connection(self):
        row = self.seed()
        self.manager.tick()
        state,raw,pruned = self.stored(row,observer=True)
        tombstone = json.loads(raw)
        self.assertEqual((state,pruned),('failed',1))
        self.assertNotIn('text',tombstone)
        self.assertNotIn('source',tombstone)
        self.assertEqual(tombstone['ack_binding'],bridge.digest((self.eid+'\0'+row['attempt_id']).encode()))
        self.assertEqual(self.observer.execute('SELECT active FROM peer_reply_hook_credentials').fetchall(),[(0,)])
        self.assertFalse(self.db.in_transaction)
        self.assertEqual(self.manager.status()['notices'],{'failed':1})
        self.assertEqual(self.manager.statuses(self.entry),[])

    def test_tick_statement_error_rolls_back_all_maintenance_before_the_extra_rollback(self):
        row = self.seed()
        before = self.stored(row,observer=True)
        failure = sqlite3.OperationalError('Fictional mark-pruned failure.')
        self.db.failure,self.db.failure_prefix = failure,'UPDATE peer_reply_deliveries SET pruned=1'
        calls = []
        original = delivery_records.DeliveryRecords.reply_tick_rollback
        def rollback(view):
            calls.append(view.db.in_transaction)
            return original(view)
        try:
            with patch.object(delivery_records.DeliveryRecords,'reply_tick_rollback',rollback):
                self.assertIsNone(self.manager.tick())
        finally:
            self.db.failure = None
        self.assertEqual(calls,[False])
        self.assertEqual(self.stored(row,observer=True),before)
        self.assertEqual(self.observer.execute('SELECT active FROM peer_reply_hook_credentials').fetchall(),[(1,)])
        self.assertFalse(self.db.in_transaction)

    def test_tick_entry_error_rolls_back_the_original_pending_transaction_durably(self):
        self.db.execute('CREATE TABLE fixture (value TEXT)')
        self.db.commit()
        self.db.execute('INSERT INTO fixture VALUES (?)',('must roll back',))
        self.db.entry_failure = sqlite3.OperationalError('Fictional connection-entry failure.')
        try:
            self.assertIsNone(self.manager.tick())
        finally:
            self.db.entry_failure = None
        self.db.commit()
        self.assertEqual(self.observer.execute('SELECT value FROM fixture').fetchall(),[])
        self.assertFalse(self.db.in_transaction)

    def test_pruned_acknowledgment_keeps_its_original_binding_and_cannot_reopen_content(self):
        row = self.seed(state='unknown')
        self.manager.tick()
        before = self.stored(row,observer=True)
        data = dict(generation=str(uuid.uuid4()),native_id=self.agent[2:],request_id=row['notice_id'],
                    attempt_id=row['attempt_id'],kind='submitted')
        with bridge.transaction(self.db,self.host.lock):
            result = self.manager.event_in_transaction(self.entry,data)
        self.assertEqual(result,dict(request_id=row['notice_id'],state='unknown',turn_id=''))
        self.assertEqual(self.stored(row,observer=True),before)
        with self.assertRaises(bridge.PeerError) as caught:
            with bridge.transaction(self.db,self.host.lock):
                self.manager.event_in_transaction(dict(self.entry,id=str(uuid.uuid4())),data)
        self.assertEqual(caught.exception.status,409)
        self.assertEqual(self.stored(row,observer=True),before)

    def test_retained_acknowledgment_uses_live_get_and_put_routes_without_new_claims(self):
        row = self.seed(state='unknown',old=False)
        data = dict(generation=str(uuid.uuid4()),native_id=self.agent[2:],request_id=row['notice_id'],
                    attempt_id=row['attempt_id'],kind='submitted')
        calls = []
        original = self.manager.put
        def put(current):
            calls.append(current['request_id'])
            return original(current)
        with patch.object(self.manager,'put',put),bridge.transaction(self.db,self.host.lock):
            result = self.manager.event_in_transaction(self.entry,data)
        self.assertEqual(result['state'],'queued')
        self.assertEqual(calls,[row['request_id']])
        self.assertEqual(self.manager.statuses(self.entry)[0]['request_id'],row['notice_id'])
        self.assertIsNone(self.manager.claim_in_transaction(self.entry,{}))

    def test_retired_authentication_refuses_before_its_nonce_storage(self):
        ident,nonce = self.key['id'],'c'*64
        raw,at = b'{"fictional":true}',str(int(self.now))
        signature = bridge.mac(self.key['secret'],'watch-peer-reply-request-v1',1234,'POST',
            '/peer-reply/v1/receipt',at,nonce,self.manager.run_id,bridge.digest(raw))
        headers = {'X-Watch-Reply':ident,'X-Watch-Time':at,'X-Watch-Nonce':nonce,
                   'X-Watch-Run':self.manager.run_id,'X-Watch-Signature':signature}
        with self.assertRaises(bridge.PeerError) as caught:
            self.manager.authenticate(headers,raw,ident,1234)
        self.assertEqual(caught.exception.status,410)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM peer_reply_nonces').fetchone(),(0,))
        # A historical credential stand-in exercises the retained nonce path only.
        with patch.object(self.manager,'credential',return_value=self.key):
            self.assertEqual(self.manager.authenticate(headers,raw,ident,1234),(self.key,nonce))
            with self.assertRaises(bridge.PeerError) as repeated:
                self.manager.authenticate(headers,raw,ident,1234)
        self.assertEqual(repeated.exception.status,403)
        self.assertFalse(self.db.in_transaction)

    def test_original_admission_ledger_keeps_the_exact_receipt_and_credential_binding(self):
        request_id,tid,target,credential = str(uuid.uuid4()),str(uuid.uuid4()),'x:'+str(uuid.uuid4()),str(uuid.uuid4())
        receipt = dict(request_id=request_id,provider='codex',target_agent_id=target,
                       created_at=self.now-1,args_sha256='b'*64,target_identity_revision='c'*64)
        with self.db:
            self.db.execute('INSERT INTO shared_bridge_credentials VALUES (?,?,1,?)',(credential,'d'*64,self.now-2))
            self.db.execute('INSERT INTO shared_bridge_requests VALUES (?,?,?,?,?,?,?,NULL,?)',
                (request_id,target,json.dumps({'identity_revision':'c'*64}),'e'*64,tid,credential,self.now-1,'Fictional preview.'))
            self.db.execute('INSERT INTO peer_reply_admissions VALUES (?,?)',(request_id,'b'*64))
        with patch.object(self.manager,'credential',return_value=self.key):
            stored = self.manager.ledger(self.key,receipt)
            self.assertEqual((stored[0],stored[2],stored[3],stored[4]),(target,self.now-1,credential,'b'*64))
            with self.assertRaises(bridge.PeerError) as caught:
                self.manager.ledger(self.key,dict(receipt,args_sha256='f'*64))
        self.assertEqual(caught.exception.status,409)

    def test_offline_specific_revocation_keeps_its_nested_action_and_install_order(self):
        row = self.seed(old=False)
        calls = []
        def offline(state,action):
            self.assertEqual(state,'fictional-state')
            with bridge.transaction(self.db,self.host.lock):
                result,undo = action('fictional-directory',self.db)
                self.assertIsNone(undo)
            return result
        def install():
            calls.append(self.manager.get(row['request_id'])['state'])
        with patch.object(replies,'_offline',offline):
            self.assertEqual(replies.revoke_offline('fictional-state',self.key['id'],install=install),{'revoked':True})
        self.assertEqual(calls,['failed'])
        self.assertEqual(self.stored(row,observer=True)[0],'failed')
        self.assertEqual(self.observer.execute('SELECT active FROM peer_reply_hook_credentials').fetchall(),[(0,)])


class BoundaryCases(unittest.TestCase):
    def test_tick_context_returns_the_original_connection_without_work(self):
        calls = []
        class Database:
            def execute(self,*args):
                calls.append('execute')
            def commit(self):
                calls.append('commit')
            def rollback(self):
                calls.append('rollback')
        db = Database()
        self.assertIs(delivery_records.DeliveryRecords._borrowed(db).reply_tick_context(),db)
        self.assertEqual(calls,[])

    def test_extra_tick_rollback_keeps_its_raw_result_and_original_error(self):
        marker,calls = object(),[]
        class Database:
            def rollback(self):
                calls.append('rollback')
                return marker
        view = delivery_records.DeliveryRecords._borrowed(Database())
        self.assertIs(view.reply_tick_rollback(),marker)
        self.assertEqual(calls,['rollback'])
        failure = sqlite3.OperationalError('Fictional extra rollback failure.')
        with patch.object(Database,'rollback',side_effect=failure):
            with self.assertRaises(sqlite3.OperationalError) as caught:
                view.reply_tick_rollback()
        self.assertIs(caught.exception,failure)


if __name__ == '__main__':
    unittest.main()
