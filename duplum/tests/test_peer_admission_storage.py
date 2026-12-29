"""Peer admission storage preserves statements and caller-owned authority."""
from contextlib import nullcontext
import json
import os
import sqlite3
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import uuid

from duplum import delivery_records, peer_bridge as bridge, peer_lifecycle

STATEMENTS = (
('peer_create_payloads', (), 'CREATE TABLE IF NOT EXISTS requests (id TEXT PRIMARY KEY, data TEXT NOT NULL)', None),
('peer_create_principals', (), 'CREATE TABLE IF NOT EXISTS peer_principals (\n        id TEXT PRIMARY KEY, label TEXT NOT NULL, runtime TEXT NOT NULL,\n        session TEXT NOT NULL, project TEXT NOT NULL, binding TEXT NOT NULL,\n        identity TEXT NOT NULL, secret TEXT NOT NULL, active INTEGER NOT NULL,\n        receive INTEGER NOT NULL, created REAL NOT NULL)', None),
('peer_create_ledger', (), 'CREATE TABLE IF NOT EXISTS peer_requests (\n        sender TEXT NOT NULL, client_id TEXT NOT NULL, target TEXT NOT NULL,\n        payload_hash TEXT NOT NULL, transport_id TEXT NOT NULL UNIQUE,\n        created REAL NOT NULL, launched REAL,\n        PRIMARY KEY(sender,client_id))', None),
('peer_create_nonces', (), 'CREATE TABLE IF NOT EXISTS peer_nonces (sender TEXT NOT NULL, nonce TEXT NOT NULL, created REAL NOT NULL, PRIMARY KEY(sender,nonce))', None),
('peer_create_target_index', (), 'CREATE INDEX IF NOT EXISTS peer_requests_target ON peer_requests(target,created)', None),
('peer_create_created_index', (), 'CREATE INDEX IF NOT EXISTS peer_requests_created ON peer_requests(created)', None),
('peer_create_session_index', (), 'CREATE INDEX IF NOT EXISTS peer_principals_session ON peer_principals(session,runtime)', None),
('shared_create_service', (), 'CREATE TABLE IF NOT EXISTS shared_bridge_service (\n        singleton INTEGER PRIMARY KEY CHECK(singleton=1), ledger_key TEXT NOT NULL,\n        policy TEXT NOT NULL, created REAL NOT NULL)', None),
('shared_create_credentials', (), 'CREATE TABLE IF NOT EXISTS shared_bridge_credentials (\n        id TEXT PRIMARY KEY, secret TEXT NOT NULL, active INTEGER NOT NULL, created REAL NOT NULL)', None),
('shared_create_ledger', (), 'CREATE TABLE IF NOT EXISTS shared_bridge_requests (\n        client_id TEXT PRIMARY KEY, target TEXT NOT NULL, target_snapshot TEXT NOT NULL,\n        payload_hash TEXT NOT NULL, transport_id TEXT NOT NULL UNIQUE,\n        credential_id TEXT NOT NULL, created REAL NOT NULL, launched REAL, preview TEXT NOT NULL)', None),
('peer_create_reply_admissions', (), 'CREATE TABLE IF NOT EXISTS peer_reply_admissions (request_id TEXT PRIMARY KEY,args_sha256 TEXT NOT NULL)', None),
('shared_create_target_index', (), 'CREATE INDEX IF NOT EXISTS shared_bridge_requests_target ON shared_bridge_requests(target,created)', None),
('shared_create_created_index', (), 'CREATE INDEX IF NOT EXISTS shared_bridge_requests_created ON shared_bridge_requests(created)', None),
('shared_create_nonces', (), 'CREATE TABLE IF NOT EXISTS shared_bridge_nonces (\n        credential_id TEXT NOT NULL, nonce TEXT NOT NULL, created REAL NOT NULL,\n        PRIMARY KEY(credential_id,nonce))', None),
('shared_insert_credential', (b'opaque\x00-\x01', b'opaque\x00-\x02', b'opaque\x00-\x03'), 'INSERT INTO shared_bridge_credentials VALUES (?,?,1,?)', (b'opaque\x00-\x01', b'opaque\x00-\x02', b'opaque\x00-\x03')),
('peer_begin', (), 'BEGIN IMMEDIATE', None),
('peer_insert_principal', (b'opaque\x00-\x01', b'opaque\x00-\x02', b'opaque\x00-\x03', b'opaque\x00-\x04', b'opaque\x00-\x05', b'opaque\x00-\x06', b'opaque\x00-\x07', b'opaque\x00-\x08', b'opaque\x00-\t', b'opaque\x00-\n', b'opaque\x00-\x0b'), 'INSERT INTO peer_principals VALUES (?,?,?,?,?,?,?,?,?,?,?)', (b'opaque\x00-\x01', b'opaque\x00-\x02', b'opaque\x00-\x03', b'opaque\x00-\x04', b'opaque\x00-\x05', b'opaque\x00-\x06', b'opaque\x00-\x07', b'opaque\x00-\x08', b'opaque\x00-\t', b'opaque\x00-\n', b'opaque\x00-\x0b')),
('shared_insert_service', (b'opaque\x00-\x01', b'opaque\x00-\x02', b'opaque\x00-\x03'), 'INSERT INTO shared_bridge_service VALUES (1,?,?,?)', (b'opaque\x00-\x01', b'opaque\x00-\x02', b'opaque\x00-\x03')),
('shared_set_launched', (b'opaque\x00-\x01', b'opaque\x00-\x02'), 'UPDATE shared_bridge_requests SET launched=? WHERE transport_id=?', (b'opaque\x00-\x01', b'opaque\x00-\x02')),
('peer_principal', (b'opaque\x00-\x01',), 'SELECT * FROM peer_principals WHERE id=?', (b'opaque\x00-\x01',)),
('peer_revoke_endpoint', (b'opaque\x00-\x01',), 'UPDATE peer_principals SET active=0,receive=0 WHERE id=?', (b'opaque\x00-\x01',)),
('peer_expire_nonces', (b'opaque\x00-\x01',), 'DELETE FROM peer_nonces WHERE created < ?', (b'opaque\x00-\x01',)),
('peer_insert_admission', (b'opaque\x00-\x01', b'opaque\x00-\x02', b'opaque\x00-\x03', b'opaque\x00-\x04', b'opaque\x00-\x05', b'opaque\x00-\x06'), 'INSERT INTO peer_requests VALUES (?,?,?,?,?,?,NULL)', (b'opaque\x00-\x01', b'opaque\x00-\x02', b'opaque\x00-\x03', b'opaque\x00-\x04', b'opaque\x00-\x05', b'opaque\x00-\x06')),
('insert_delivery_request', (b'opaque\x00-\x01', b'opaque\x00-\x02'), 'INSERT INTO requests VALUES (?,?)', (b'opaque\x00-\x01', b'opaque\x00-\x02')),
('peer_set_launched', (b'opaque\x00-\x01', b'opaque\x00-\x02'), 'UPDATE peer_requests SET launched=? WHERE transport_id=?', (b'opaque\x00-\x01', b'opaque\x00-\x02')),
('update_delivery_request', (b'opaque\x00-\x01', b'opaque\x00-\x02'), 'UPDATE requests SET data=? WHERE id=?', (b'opaque\x00-\x01', b'opaque\x00-\x02')),
('shared_credential', (b'opaque\x00-\x01',), 'SELECT secret,active FROM shared_bridge_credentials WHERE id=?', (b'opaque\x00-\x01',)),
('shared_expire_nonces', (b'opaque\x00-\x01',), 'DELETE FROM shared_bridge_nonces WHERE created < ?', (b'opaque\x00-\x01',)),
('shared_insert_admission', (b'opaque\x00-\x01', b'opaque\x00-\x02', b'opaque\x00-\x03', b'opaque\x00-\x04', b'opaque\x00-\x05', b'opaque\x00-\x06', b'opaque\x00-\x07', b'opaque\x00-\x08'), 'INSERT INTO shared_bridge_requests VALUES (?,?,?,?,?,?,?,NULL,?)', (b'opaque\x00-\x01', b'opaque\x00-\x02', b'opaque\x00-\x03', b'opaque\x00-\x04', b'opaque\x00-\x05', b'opaque\x00-\x06', b'opaque\x00-\x07', b'opaque\x00-\x08')),
('peer_active_session', (b'opaque\x00-\x01',), 'SELECT 1 FROM peer_principals WHERE session=? AND active=1', (b'opaque\x00-\x01',)),
('peer_set_receiving', (b'opaque\x00-\x01', b'opaque\x00-\x02'), 'UPDATE peer_principals SET receive=? WHERE id=?', (b'opaque\x00-\x01', b'opaque\x00-\x02')),
('peer_insert_nonce', (b'opaque\x00-\x01', b'opaque\x00-\x02', b'opaque\x00-\x03'), 'INSERT INTO peer_nonces VALUES (?,?,?)', (b'opaque\x00-\x01', b'opaque\x00-\x02', b'opaque\x00-\x03')),
('peer_request_result', (b'opaque\x00-\x01', b'opaque\x00-\x02'), 'SELECT target,transport_id,created FROM peer_requests WHERE sender=? AND client_id=?', (b'opaque\x00-\x01', b'opaque\x00-\x02')),
('shared_service_present', (), 'SELECT 1 FROM shared_bridge_service WHERE singleton=1', None),
('shared_update_policy', (b'opaque\x00-\x01',), 'UPDATE shared_bridge_service SET policy=? WHERE singleton=1', (b'opaque\x00-\x01',)),
('shared_insert_nonce', (b'opaque\x00-\x01', b'opaque\x00-\x02', b'opaque\x00-\x03'), 'INSERT INTO shared_bridge_nonces VALUES (?,?,?)', (b'opaque\x00-\x01', b'opaque\x00-\x02', b'opaque\x00-\x03')),
('shared_request_hash', (b'opaque\x00-\x01',), 'SELECT payload_hash FROM shared_bridge_requests WHERE client_id=?', (b'opaque\x00-\x01',)),
('shared_request_result', (b'opaque\x00-\x01',), 'SELECT target,target_snapshot,transport_id,created,preview FROM shared_bridge_requests WHERE client_id=?', (b'opaque\x00-\x01',)),
('shared_request_page', ((),), 'SELECT client_id FROM shared_bridge_requests  ORDER BY created DESC,client_id DESC LIMIT 51', ()),
('shared_request_page', ((100.25, 100.25, b'opaque-id'),), 'SELECT client_id FROM shared_bridge_requests WHERE (created < ? OR (created = ? AND client_id < ?)) ORDER BY created DESC,client_id DESC LIMIT 51', (100.25, 100.25, b'opaque-id')),
('shared_mod_claim', (b'opaque\x00-\x01',), 'SELECT target,credential_id,launched,target_snapshot,created FROM shared_bridge_requests WHERE transport_id=?', (b'opaque\x00-\x01',)),
('peer_visible_ids', (b'opaque\x00-\x01', b'opaque\x00-\x02'), 'SELECT id FROM peer_principals WHERE active=1 AND project=? AND id<>? ORDER BY label LIMIT 100', (b'opaque\x00-\x01', b'opaque\x00-\x02')),
('peer_request_hash', (b'opaque\x00-\x01', b'opaque\x00-\x02'), 'SELECT payload_hash FROM peer_requests WHERE sender=? AND client_id=?', (b'opaque\x00-\x01', b'opaque\x00-\x02')),
('peer_recent_requests', (b'opaque\x00-\x01',), 'SELECT p.sender,p.target,p.created,r.data,p.transport_id FROM peer_requests p LEFT JOIN requests r ON p.transport_id=r.id WHERE p.created>?', (b'opaque\x00-\x01',)),
('peer_launch_endpoints', (b'opaque\x00-\x01',), 'SELECT sender,target FROM peer_requests WHERE transport_id=?', (b'opaque\x00-\x01',)),
('shared_service_policy', (), 'SELECT policy FROM shared_bridge_service WHERE singleton=1', None),
('shared_capacity_request', (b'opaque\x00-\x01', b'opaque\x00-\x02'), 'SELECT client_id,target_snapshot,created FROM shared_bridge_requests\n                                             WHERE transport_id=? AND target=?', (b'opaque\x00-\x01', b'opaque\x00-\x02')),
('shared_request_created', (b'opaque\x00-\x01',), 'SELECT created FROM shared_bridge_requests WHERE client_id=?', (b'opaque\x00-\x01',)),
('shared_launch_credential', (b'opaque\x00-\x01',), 'SELECT credential_id FROM shared_bridge_requests WHERE transport_id=?', (b'opaque\x00-\x01',)),
('peer_principal_count', (), 'SELECT COUNT(*) FROM peer_principals', None),
('peer_sent_ids', (b'opaque\x00-\x01',), 'SELECT client_id FROM peer_requests WHERE sender=? ORDER BY created DESC LIMIT 100', (b'opaque\x00-\x01',)),
('peer_nonce_count', (), 'SELECT COUNT(*) FROM peer_nonces', None),
('peer_ledger_count', (), 'SELECT COUNT(*) FROM peer_requests', None),
('shared_nonce_count', (), 'SELECT COUNT(*) FROM shared_bridge_nonces', None),
('shared_ledger_count', (), 'SELECT COUNT(*) FROM shared_bridge_requests', None),
)


class StatementCases(unittest.TestCase):
    def test_all_peer_statements_preserve_sql_parameter_positions_and_raw_cursors(self):
        seen, cursor = [], object()
        class Connection:
            def execute(self,*args):
                seen.append(args)
                return cursor
            def commit(self):
                raise AssertionError('The statement does not own commit.')
            def rollback(self):
                raise AssertionError('The statement does not own rollback.')
        view = delivery_records.DeliveryRecords._borrowed(Connection())
        for name,values,sql,parameters in STATEMENTS:
            with self.subTest(operation=name,values=values):
                seen.clear()
                self.assertIs(getattr(view,name)(*values),cursor)
                self.assertEqual(seen,[(sql,) if parameters is None else (sql,parameters)])

    def test_all_peer_statements_preserve_the_database_exception_identity(self):
        failure = sqlite3.OperationalError('Fictional statement failure.')
        class Connection:
            def execute(self,*args):
                raise failure
            def commit(self):
                raise AssertionError('No commit on a statement failure.')
            def rollback(self):
                raise AssertionError('No rollback on a statement failure.')
        view = delivery_records.DeliveryRecords._borrowed(Connection())
        for name,values,sql,parameters in STATEMENTS:
            with self.subTest(operation=name):
                with self.assertRaises(sqlite3.OperationalError) as caught:
                    getattr(view,name)(*values)
                self.assertIs(caught.exception,failure)

    def test_shared_page_has_only_the_original_two_literal_query_shapes(self):
        choices = tuple(sql for name,values,sql,parameters in STATEMENTS if name=='shared_request_page')
        self.assertEqual(delivery_records.DeliveryRecords._PEER_SHARED_PAGES,choices)
        self.assertEqual(len(choices),2)


class Connection(sqlite3.Connection):
    failure = None
    failure_prefix = None
    def execute(self,sql,parameters=()):
        if self.failure is not None and sql.startswith(self.failure_prefix):
            raise self.failure
        return super().execute(sql,parameters)


class AdmissionCases(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:',factory=Connection)
        self.addCleanup(self.db.close)
        bridge.shared_schema(self.db)
        from duplum import peer_inbox
        peer_inbox.schema(self.db)
        self.db.commit()
        self.lock = threading.RLock()
        self.host = SimpleNamespace(db=self.db,lock=self.lock,available=True,worker_failed=False,state_dir=None)
        self.host.reservation = SimpleNamespace(payload=lambda ident:('clear',self.db.execute('SELECT data FROM requests WHERE id=?',(ident,)).fetchone()), host_scope=nullcontext)
        self.legacy = bridge.PeerBridge(self.host)
        self.project = os.path.abspath('fictional-project')
        self.sender = self.enroll('Fictional sender')
        self.recipient = self.enroll('Fictional recipient')
        self.created = bridge.initialize_service(self.db,{'providers':['codex'],'history_days':'all'})
        self.auth = bridge.service_credential(self.db,self.created['credential_id'])
        self.shared = bridge.SharedBridge(self.host,directory=SimpleNamespace())
        native = str(uuid.uuid4())
        self.target = dict(agent_id='x:'+native,native_id=native,provider='codex',name='Fictional target',
            project=self.project,project_id='a'*64,project_label='Fictional project',
            identity_revision='b'*64,identity={'fictional':'identity'},capability='reachable')
        self.now = 1_700_000_000.25
        clock = patch.object(bridge.time,'time',return_value=self.now)
        clock.start()
        self.addCleanup(clock.stop)
        preflight = patch.object(self.legacy,'_preflight',return_value={'runtime':'codex'})
        preflight.start()
        self.addCleanup(preflight.stop)
        resolve = patch.object(self.shared,'_resolve',side_effect=lambda *a,**k:dict(self.target))
        resolve.start()
        self.addCleanup(resolve.stop)
        shared_preflight = patch.object(self.shared,'_preflight',return_value={'runtime':'codex'})
        shared_preflight.start()
        self.addCleanup(shared_preflight.stop)

    def enroll(self,label):
        credential = bridge.enroll(self.db,label,'codex',str(uuid.uuid4()),self.project,{'fictional':'identity'})
        return bridge.principal(self.db,credential['endpoint_id'])

    def request(self,shared=False,ident=None):
        ident = ident or str(uuid.uuid4())
        if shared:
            with patch.object(bridge,'bridge_available',return_value=True):
                result = self.shared.rpc(self.auth['id'],dict(method='send_message',params=dict(
                    agent_id=self.target['agent_id'],identity_revision=self.target['identity_revision'],
                    text='Fictional request.',request_id=ident)))
        else:
            result = self.legacy.rpc(self.sender['id'],dict(method='send_message',params=dict(
                peer_id=self.recipient['id'],text='Fictional request.',request_id=ident)))
        return ident,result

    def payload(self,public,shared=False):
        sql = ('SELECT transport_id FROM shared_bridge_requests WHERE client_id=?' if shared else
               'SELECT transport_id FROM peer_requests WHERE client_id=?')
        tid = self.db.execute(sql,(public,)).fetchone()[0]
        return json.loads(self.db.execute('SELECT data FROM requests WHERE id=?',(tid,)).fetchone()[0])

    def test_enrollment_updates_and_credential_refusals_use_the_original_records(self):
        self.assertEqual(bridge.principal(self.db,self.sender['id']),self.sender)
        bridge.update_endpoint(self.db,self.recipient['id'],receive=False)
        self.assertEqual(bridge.principal(self.db,self.recipient['id'])['receive'],0)
        bridge.update_endpoint(self.db,self.recipient['id'],revoke=True)
        with self.assertRaises(bridge.PeerError) as caught:
            bridge.principal(self.db,self.recipient['id'])
        self.assertEqual(caught.exception.status,403)
        self.assertEqual(bridge.principal(self.db,self.recipient['id'],active=False)['active'],0)
        with self.assertRaises(bridge.PeerError) as duplicate:
            bridge.enroll(self.db,'Another','codex',self.sender['session'],self.project,{})
        self.assertEqual(duplicate.exception.status,409)
        self.assertTrue(self.shared.enabled)
        self.assertEqual(self.shared.policy()['providers'],['codex'])
        with bridge.transaction(self.db):
            extra = bridge.issue_service_credential(self.db)
        self.assertEqual(bridge.service_credential(self.db,extra['credential_id'])['secret'],extra['secret'])
        self.db.execute('UPDATE shared_bridge_credentials SET active=0 WHERE id=?',(extra['credential_id'],))
        self.db.commit()
        with self.assertRaises(bridge.PeerError) as denied:
            bridge.service_credential(self.db,extra['credential_id'])
        self.assertEqual(denied.exception.status,403)

    def test_legacy_rpc_round_trip_repeat_list_and_authorize_keep_the_same_bindings(self):
        ident,first = self.request()
        self.assertEqual(first['state'],'sending')
        before = self.db.execute('SELECT data FROM requests').fetchall()
        self.assertEqual(self.request(ident=ident)[1],first)
        self.assertEqual(self.db.execute('SELECT data FROM requests').fetchall(),before)
        self.assertEqual(self.legacy.rpc(self.sender['id'],dict(method='get_reply',params={'request_id':ident})),first)
        sent = self.legacy.rpc(self.sender['id'],dict(method='list_sent',params={}))
        self.assertEqual([item['request_id'] for item in sent],[ident])
        peers = self.legacy.rpc(self.sender['id'],dict(method='list_peers',params={}))
        self.assertEqual([item['id'] for item in peers],[self.recipient['id']])
        row = self.payload(ident)
        self.assertTrue(self.legacy.authorize(row))
        self.assertTrue(self.payload(ident)['launched'])
        self.assertEqual(self.db.execute('SELECT launched FROM peer_requests WHERE client_id=?',(ident,)).fetchone(),(self.now,))
        self.assertFalse(self.db.in_transaction)

    def test_shared_rpc_round_trip_repeat_and_authorize_keep_the_same_bindings(self):
        ident,first = self.request(shared=True)
        self.assertEqual(first['state'],'sending')
        before = self.db.execute('SELECT data FROM requests').fetchall()
        replay = self.request(shared=True,ident=ident)[1]
        self.assertTrue(replay['duplicate'])
        self.assertEqual(replay['state'],first['state'])
        self.assertEqual(self.db.execute('SELECT data FROM requests').fetchall(),before)
        reply = self.shared.rpc(self.auth['id'],dict(method='get_reply',params={'request_id':ident}))
        self.assertEqual(reply['request_id'],ident)
        listed = self.shared.rpc(self.auth['id'],dict(method='list_requests',params={}))
        self.assertEqual([item['request_id'] for item in listed['requests']],[ident])
        row = self.payload(ident,shared=True)
        self.assertTrue(self.shared.authorize(row))
        self.assertTrue(self.payload(ident,shared=True)['launched'])
        self.assertEqual(self.db.execute('SELECT launched FROM shared_bridge_requests WHERE client_id=?',(ident,)).fetchone(),(self.now,))
        self.assertFalse(self.db.in_transaction)

    def test_shared_pages_keep_equal_time_id_order_and_never_repeat_the_cursor(self):
        ids = sorted((str(uuid.uuid4()) for _ in range(52)),reverse=True)
        snapshot = {key:self.target[key] for key in ('agent_id','name','provider','project_id','project_label','identity_revision')}
        with bridge.transaction(self.db,self.lock):
            for ident in ids:
                self.db.execute('INSERT INTO shared_bridge_requests VALUES (?,?,?,?,?,?,?,?,?)',
                    (ident,self.target['agent_id'],json.dumps(snapshot),'a'*64,str(uuid.uuid4()),self.auth['id'],self.now-1,None,'Fictional preview.'))
        first = self.shared.list_requests()
        self.assertEqual([item['request_id'] for item in first['requests']],ids[:50])
        self.assertEqual(first['next_cursor'],ids[49])
        rest = self.shared.list_requests(first['next_cursor'])
        self.assertEqual([item['request_id'] for item in rest['requests']],ids[50:])
        self.assertIsNone(rest['next_cursor'])

    def test_authentication_keeps_strict_expiry_nonce_replay_and_separate_namespaces(self):
        for shared in (False,True):
            service = self.shared if shared else self.legacy
            credential = self.auth if shared else self.sender
            ident = credential['id']
            table = 'shared_bridge_nonces' if shared else 'peer_nonces'
            key = 'credential_id' if shared else 'sender'
            self.db.execute('INSERT INTO '+table+' VALUES (?,?,?)',(ident,'c'*64,self.now-120))
            self.db.execute('INSERT INTO '+table+' VALUES (?,?,?)',(ident,'d'*64,self.now-120.01))
            self.db.commit()
            raw,stamp,nonce = b'{"fictional":true}',str(int(self.now)),'e'*64
            prefix = 'X-Watch-Bridge' if shared else 'X-Watch-Peer'
            path = '/bridge/v2/rpc' if shared else '/peer/rpc'
            domain = 'watch-bridge-request-v2' if shared else 'watch-peer-request-v1'
            pieces = (domain,1234,'POST',path,stamp,nonce,service.run_id,bridge.digest(raw))
            headers = {prefix:ident,'X-Watch-Time':stamp,'X-Watch-Nonce':nonce,'X-Watch-Run':service.run_id,
                       'X-Watch-Signature':bridge.mac(credential['secret'],*pieces)}
            result,received = service.authenticate(headers,raw,ident,port=1234)
            self.assertEqual((result['id'],received),(ident,nonce))
            self.assertEqual(self.db.execute('SELECT nonce FROM '+table+' WHERE '+key+'=? ORDER BY nonce',(ident,)).fetchall(),[('c'*64,),('e'*64,)])
            with self.assertRaises(bridge.PeerError) as caught:
                service.authenticate(headers,raw,ident,port=1234)
            self.assertEqual(caught.exception.status,403)
            self.assertFalse(self.db.in_transaction)

    def test_both_admissions_roll_back_the_ledger_when_the_payload_insert_fails(self):
        failure = sqlite3.OperationalError('Fictional payload insertion failure.')
        self.db.failure_prefix = 'INSERT INTO requests '
        for shared in (False,True):
            ident = str(uuid.uuid4())
            self.db.failure = failure
            try:
                with self.assertRaises(sqlite3.OperationalError) as caught:
                    self.request(shared=shared,ident=ident)
            finally:
                self.db.failure = None
            self.assertIs(caught.exception,failure)
            table = 'shared_bridge_requests' if shared else 'peer_requests'
            self.assertIsNone(self.db.execute('SELECT 1 FROM '+table+' WHERE client_id=?',(ident,)).fetchone())
            self.assertEqual(self.db.execute('SELECT COUNT(*) FROM requests').fetchone(),(0,))
            self.assertEqual(self.db.execute('SELECT COUNT(*) FROM peer_execution').fetchone(),(0,))
            self.assertFalse(self.db.in_transaction)

    def test_both_authorizations_roll_back_the_launch_when_the_payload_update_fails(self):
        failure = sqlite3.OperationalError('Fictional payload update failure.')
        for shared in (False,True):
            ident,_ = self.request(shared=shared)
            row = self.payload(ident,shared=shared)
            before = self.db.execute('SELECT data FROM requests WHERE id=?',(row['request_id'],)).fetchone()[0]
            self.db.failure_prefix = 'UPDATE requests SET data='
            self.db.failure = failure
            try:
                with self.assertRaises(sqlite3.OperationalError) as caught:
                    (self.shared if shared else self.legacy).authorize(row)
            finally:
                self.db.failure = None
            self.assertIs(caught.exception,failure)
            table = 'shared_bridge_requests' if shared else 'peer_requests'
            self.assertIsNone(self.db.execute('SELECT launched FROM '+table+' WHERE client_id=?',(ident,)).fetchone()[0])
            self.assertEqual(self.db.execute('SELECT data FROM requests WHERE id=?',(row['request_id'],)).fetchone()[0],before)
            self.assertFalse(self.db.in_transaction)

    def test_mod_claim_keeps_its_ledger_write_inside_the_callers_transaction(self):
        agent,eid,generation,tid = 'c:'+str(uuid.uuid4()),str(uuid.uuid4()),str(uuid.uuid4()),str(uuid.uuid4())
        target = dict(self.target,agent_id=agent,provider='claude',identity={'mod_enrollment':eid})
        entry = dict(agent=agent,id=eid,project=self.project,generation=generation,peer_envelope_limit=100000)
        row = dict(request_id=tid,agent=agent,created=self.now-1,launched=False,state='sending',
            mod_enrollment=eid,mod_project=self.project,target_project=self.project,
            target_identity=target['identity'],envelope='Fictional request.')
        prepared = dict(row=dict(row),target=target,transport=dict(mod_enrollment=eid,
            mod_capacity_generation=generation,mod_peer_envelope_limit=100000))
        self.shared.mods = SimpleNamespace(peer_row=lambda current:True,peer_ready=lambda current,item=None:True,rows=lambda:[])
        snapshot = {key:target[key] for key in ('agent_id','name','provider','project_id','project_label','identity_revision')}
        with bridge.transaction(self.db):
            self.db.execute('INSERT INTO shared_bridge_requests VALUES (?,?,?,?,?,?,?,NULL,?)',
                (str(uuid.uuid4()),agent,json.dumps(snapshot),'a'*64,tid,self.auth['id'],row['created'],'Fictional preview.'))
        with self.assertRaises(bridge.PeerError) as outside:
            self.shared.authorize_mod_claim_in_transaction(row,entry,prepared,{})
        self.assertEqual(outside.exception.status,409)
        failure = ValueError('Fictional following attempt-write failure.')
        with self.assertRaises(ValueError) as caught:
            with bridge.transaction(self.db,self.lock):
                self.shared.authorize_mod_claim_in_transaction(row,entry,prepared,{})
                self.assertEqual(self.db.execute('SELECT launched FROM shared_bridge_requests WHERE transport_id=?',(tid,)).fetchone(),(self.now,))
                raise failure
        self.assertIs(caught.exception,failure)
        self.assertIsNone(self.db.execute('SELECT launched FROM shared_bridge_requests WHERE transport_id=?',(tid,)).fetchone()[0])
        with bridge.transaction(self.db,self.lock):
            self.shared.authorize_mod_claim_in_transaction(row,entry,prepared,{})
        self.assertEqual(self.db.execute('SELECT launched FROM shared_bridge_requests WHERE transport_id=?',(tid,)).fetchone(),(self.now,))
        self.assertFalse(self.db.in_transaction)

    def test_named_hash_read_and_old_principal_replacement_reach_the_real_callers(self):
        original = delivery_records.DeliveryRecords.peer_request_hash
        seen = []
        def request_hash(view,*values):
            seen.append(values)
            return original(view,*values)
        with patch.object(delivery_records.DeliveryRecords,'peer_request_hash',request_hash):
            ident,_ = self.request()
            self.request(ident=ident)
        self.assertEqual(seen,[(self.sender['id'],ident)]*3)
        marker = object()
        with patch.object(bridge,'principal',return_value=marker) as principal:
            self.assertIs(self.legacy._endpoint(self.sender['id']),marker)
        principal.assert_called_once_with(self.db,self.sender['id'])
        hashed = self.shared._hash(self.target['agent_id'],self.target['identity_revision'],'Fictional request.',None)
        with patch.object(delivery_records.DeliveryRecords,'shared_envelope_key',return_value=('c'*64,)):
            changed = self.shared._hash(self.target['agent_id'],self.target['identity_revision'],'Fictional request.',None)
        self.assertNotEqual(changed,hashed)


if __name__ == '__main__':
    unittest.main()
