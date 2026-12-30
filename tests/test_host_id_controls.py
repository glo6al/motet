"""Real split control and fulfilment paths, with no desktop or helper process."""
from contextlib import closing
import json,sqlite3,sys,unittest,uuid
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
import officer_messaging as m
from duplum.namespace import Namespace
from duplum.host_ids import HostIdStatus,HostIdState
from test_split_refusals_until_5c import refusal_fixture

def uid():return str(uuid.uuid4())
def snap(db):return tuple(db.iterdump()),db.total_changes,db.in_transaction
class ControlIdTests(unittest.TestCase):
 def test_existing_replay_avoids_d_and_new_control_reserves(self):
  with refusal_fixture(region='U6-rows') as f, f.h:
   before=snap(f.db)
   with patch.object(type(f.store.bridge_host),'reserve_host_id',side_effect=AssertionError('Replay read D')):
    self.assertEqual(f.store._existing_control('interrupt',f.row['agent'],'',f.control_id,'owner')['request_id'],f.control_id)
   self.assertEqual(snap(f.db),before)
   fresh=uid();self.assertIsNone(f.store._existing_control('interrupt',f.row['agent'],'',fresh,'owner'))
   self.assertEqual(f.db.execute('SELECT class FROM foreign_ids WHERE id=?',(fresh,)).fetchone(),('control',))
   self.assertFalse(f.store.db.in_transaction);self.assertFalse(f.db.in_transaction)
 def test_delivery_or_other_reservations_refuse_without_h_writes(self):
  with refusal_fixture() as f:
   ids=[f.ident]
   for category in ('attachment','managed'):
    ident=uid();Namespace(f.db,f.d).reserve(ident,category);ids.append(ident)
   h,d=snap(f.store.db),snap(f.db)
   with f.h:
    for ident in ids:
     with self.assertRaises(m.MessagingError) as caught:f.store._existing_control('interrupt',f.row['agent'],'',ident,'owner')
     self.assertEqual(caught.exception.status,409)
   self.assertEqual(snap(f.store.db),h);self.assertEqual(snap(f.db),d)
 def test_interrupt_prepares_d_reads_before_the_existing_final_h_commit(self):
  with refusal_fixture(region='U6-rows') as f:
   with f.store.db:f.store.db.execute('DELETE FROM controls WHERE id=?',(f.control_id,))
   ident=uid();seen=[];path=Path(f.control_transcript['path'])
   def execute(*args,**kw):
    self.assertEqual((f.h.depth,f.d.depth),(0,0));return {'state':'interrupted'}
   f.db.set_trace_callback(lambda sql:seen.append(f.store.db.in_transaction))
   try:
    with patch.object(m.sys,'platform','darwin'),patch.object(m.time,'time',return_value=f.now+10),patch.object(f.store,'_control_target',return_value=(f.control_turn,str(f.root),f.control_transcript)),patch.object(f.store,'_metadata',return_value=path.stat()):
     result=f.store.submit_control('interrupt',f.row['agent'],'',ident,f.agents,author='owner',execute=execute)
   finally:f.db.set_trace_callback(None)
   self.assertEqual(result['state'],'interrupted');self.assertTrue(seen);self.assertFalse(any(seen),'D statement inside H writer')
   self.assertEqual(f.db.execute('SELECT class FROM foreign_ids WHERE id=?',(ident,)).fetchone(),('control',))
   hp=next(r[2] for r in f.store.db.execute('PRAGMA database_list') if r[1]=='main')
   with closing(sqlite3.connect(hp,timeout=.02)) as other:
    self.assertEqual(json.loads(other.execute('SELECT data FROM controls WHERE id=?',(ident,)).fetchone()[0])['state'],'interrupted')
    self.assertEqual(other.execute('SELECT control_request_id FROM request_fulfillments WHERE request_id=?',(f.ident,)).fetchone(),(ident,))
   self.assertFalse(f.store.db.in_transaction);self.assertFalse(f.db.in_transaction)
 def test_fulfilment_requires_present_delivery_and_reads_before_h_write(self):
  for present in (True,False):
   with self.subTest(present=present),refusal_fixture(region='U6-rows') as f:
    h,d=snap(f.store.db),snap(f.db);seen=[];original=f.store.bridge_host.host_id_status
    def status(ident):return original(ident) if present else HostIdStatus(HostIdState.FREE)
    f.db.set_trace_callback(lambda sql:seen.append(f.store.db.in_transaction))
    try:
     with f.h,patch.object(type(f.store.bridge_host),'host_id_status',side_effect=status):
      if present:
       with f.store.db:f.store._reconcile_fulfillments()
      else:
       with self.assertRaises(m.peer_admin.ReadUnavailable):
        with f.store.db:f.store._reconcile_fulfillments()
    finally:f.db.set_trace_callback(None)
    self.assertTrue(seen);self.assertFalse(any(seen));self.assertEqual(snap(f.db),d)
    if present:self.assertEqual(f.store.db.execute('SELECT COUNT(*) FROM request_fulfillments').fetchone()[0],1)
    else:self.assertEqual(snap(f.store.db),h)
 def test_failed_host_control_insert_keeps_the_reservation_and_never_dispatches(self):
  with refusal_fixture() as f:
   ident=uid();calls=[]
   with f.store.db:
    f.store.db.execute("CREATE TRIGGER fictional_control_failure BEFORE INSERT ON controls BEGIN SELECT RAISE(ABORT,'fictional H failure'); END")
   with patch.object(m.sys,'platform','darwin'),patch.object(f.store,'_control_target',side_effect=m.MessagingError(409,'Fictional preflight refusal.')):
    with self.assertRaisesRegex(sqlite3.IntegrityError,'fictional H failure'):
     f.store.submit_control('interrupt',f.row['agent'],'',ident,f.agents,author='owner',execute=lambda *a,**k:calls.append(True))
   self.assertEqual(calls,[])
   self.assertIsNone(f.store.db.execute('SELECT 1 FROM controls WHERE id=?',(ident,)).fetchone())
   self.assertEqual(f.db.execute('SELECT class FROM foreign_ids WHERE id=?',(ident,)).fetchone(),('control',))
   self.assertFalse(f.store.db.in_transaction);self.assertFalse(f.db.in_transaction)

 def test_reconciliation_refuses_a_preexisting_host_writer_before_any_d_read(self):
  with refusal_fixture(region='U6-rows') as f, f.h:
   f.store.db.execute('BEGIN IMMEDIATE');seen=[]
   f.db.set_trace_callback(seen.append)
   try:
    with self.assertRaises(m.peer_admin.ReadUnavailable):f.store._reconcile_fulfillments()
    self.assertEqual(seen,[]);self.assertTrue(f.store.db.in_transaction)
   finally:
    f.db.set_trace_callback(None);f.store.db.rollback()

if __name__=='__main__':unittest.main()
