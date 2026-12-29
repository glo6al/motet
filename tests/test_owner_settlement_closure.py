"""Dormant authority and damaged display paths on fixture stores."""
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import officer_owner_admission as admission
from officer_owner_mirror import MirrorError, InvalidLocalCopy
from duplum.owner_protocol import Identity, ProtocolError, Refusal
from test_owner_intents import fixture, ident, NOW, native_supported

class SettlementClosureTests(unittest.TestCase):
    def snapshot(self, f):
        return {name: f.store.db.execute('SELECT * FROM ' + name + ' ORDER BY 1').fetchall()
                for name in ('owner_intents', 'owner_copies', 'owner_mirror_reports', 'asks')}

    def test_unbound_receipt_precedes_compensation(self):
        with fixture() as f:
            f.seed_unsent(); host, identity, _ = f.prepare(retry=True)
            receipt = f.bridge.admit(identity, now=NOW, refusal=Refusal('not_submitted', 409, 'Fictional refusal.'))
            before = self.snapshot(f)
            for value in (dict(receipt, request_id=ident(9)), dict(receipt, hash='f'*64), dict(receipt, at=float('nan')), dict(receipt, rev=1)):
                with self.subTest(value=value), patch.object(f.bridge, 'lookup', return_value=value), patch.object(host, '_writer', side_effect=AssertionError('Unbound compensation.')):
                    with self.assertRaises(ProtocolError): host.settle(identity.id, f.bridge, now=NOW+1)
                self.assertEqual(self.snapshot(f), before)

    def test_record_binding_precedes_compensation(self):
        with fixture() as f:
            f.seed_unsent(); host, identity, _ = f.prepare(retry=True)
            f.bridge.admit(identity, now=NOW)
            updated = identity.row; updated['state'] = 'queued'
            f.bridge.save(identity.id, identity.digest, updated)
            record = f.bridge.record(identity.id, identity.digest)
            before = self.snapshot(f)
            for value in (dict(record, request_id=ident(9)), dict(record, hash='f'*64), dict(record, rev=0), dict(record, rev=1), dict(record, kind='delete'), dict(record, extra=True)):
                with self.subTest(value=value), patch.object(f.bridge, 'record', return_value=value), patch.object(host, '_writer', side_effect=AssertionError('Unbound record compensation.')):
                    with self.assertRaises((ProtocolError, MirrorError)): host.settle(identity.id, f.bridge, now=NOW+1)
                self.assertEqual(self.snapshot(f), before)

    def test_pruned_receipt_cannot_be_projected_as_a_retained_record(self):
        with fixture() as f:
            host, identity, _ = f.prepare(); f.bridge.admit(identity, now=NOW)
            record = f.bridge.record(identity.id, identity.digest)
            f.bridge.prune(identity.id, identity.digest)
            record['rev'] = f.bridge.lookup(identity.id, identity.digest)['rev']
            before = self.snapshot(f)
            with patch.object(f.bridge, 'record', return_value=record), patch.object(host, '_writer', side_effect=AssertionError('Pruned authority regained a body.')):
                with self.assertRaises(ProtocolError): host.settle(identity.id, f.bridge, now=NOW+1)
            self.assertEqual(self.snapshot(f), before)

    def test_hash_authority_is_not_masked_by_local_content_on_any_entry(self):
        for route in ('accepted', 'pruned', 'transport'):
            with self.subTest(route=route), fixture() as f:
                f.seed_unsent(); host, identity, _ = f.prepare(retry=True)
                f.bridge.admit(identity, now=NOW)
                if route == 'pruned': f.bridge.prune(identity.id, identity.digest)
                with f.store.lock, f.store.db:
                    f.store.db.execute('UPDATE owner_copies SET hash=?,data=? WHERE id=?', ('f'*64, '{', identity.id))
                before = self.snapshot(f)
                with self.assertRaises(MirrorError):
                    if route == 'transport': host.transport_failed(identity.id, now=NOW+1)
                    else: host.settle(identity.id, f.bridge, now=NOW+1)
                self.assertEqual(self.snapshot(f), before)
                self.assertEqual(host.mirror.reports(NOW+1), [])

    def test_pruned_and_transport_content_damage_is_reported(self):
        for route in ('pruned', 'transport'):
            for content in ('{', b'\x80'):
                with self.subTest(route=route, content=content), fixture() as f:
                    f.seed_unsent(); host, identity, _ = f.prepare(retry=True)
                    f.bridge.admit(identity, now=NOW)
                    if route == 'pruned': f.bridge.prune(identity.id, identity.digest)
                    with f.store.lock, f.store.db:
                        f.store.db.execute('UPDATE owner_copies SET data=CAST(? AS TEXT) WHERE id=?', (content, identity.id))
                    query = 'SELECT CAST(data AS BLOB) FROM owner_copies WHERE id=?'
                    raw = f.store.db.execute(query, (identity.id,)).fetchone(); reserved = f.source_raw()
                    if route == 'transport':
                        self.assertEqual(host.transport_failed(identity.id, now=NOW+1), {'error': admission.UNCERTAIN})
                        self.assertEqual(f.source_raw(), reserved)
                        self.assertEqual(host._intent(identity.id)['phase'], 'pending')
                    else:
                        self.assertEqual(host.settle(identity.id, f.bridge, now=NOW+1)['outcome'], 'admitted_but_pruned')
                        self.assertEqual(host._intent(identity.id)['phase'], 'admitted_but_pruned')
                        self.assertEqual(json.loads(f.source_raw())['unsent']['state'], 'retried')
                        self.assertEqual(f.bridge_db.execute('SELECT count(*) FROM requests').fetchone(), (0,))
                        self.assertEqual(host.recover(f.bridge, now=NOW+2), [])
                    self.assertEqual(f.store.db.execute(query, (identity.id,)).fetchone(), raw)
                    reports = host.mirror.reports(NOW+1); self.assertEqual(len(reports), 1)
                    self.assertTrue(all(r['request_id'] == identity.id and r['hash'] == identity.digest and r['reason'] == 'invalid_record' for r in reports))
                    self.assertFalse(f.store.db.in_transaction)

    def test_changed_intent_id_or_hash_never_reaches_bridge(self):
        for route in ('settle', 'recover', 'transport_failed'):
            for mismatch in ('id', 'hash'):
                with self.subTest(route=route, mismatch=mismatch), fixture() as f:
                    host, identity, _ = f.prepare()
                    other = Identity(f.row(ident(8), 'Another fictional question.')) if mismatch == 'id' else identity
                    digest = other.digest if mismatch == 'id' else 'f'*64
                    with f.store.lock, f.store.db:
                        f.store.db.execute('UPDATE owner_intents SET hash=?,identity=? WHERE id=?', (digest, json.dumps(other.dump()), identity.id))
                    before = self.snapshot(f)
                    with patch.object(f.bridge, 'lookup', side_effect=AssertionError('Changed source reached bridge.')), patch.object(f.bridge, 'admit', side_effect=AssertionError('Changed source admitted.')):
                        if route == 'recover':
                            with patch.object(host, 'transport_failed', side_effect=AssertionError('Invalid identity became a transport attempt.')):
                                self.assertEqual(host.recover(f.bridge, now=NOW+1),
                                    [dict(request_id=identity.id, error=admission.UNAPPLIED)])
                        else:
                            with self.assertRaises(ProtocolError):
                                if route == 'settle': host.settle(identity.id, f.bridge, now=NOW+1)
                                else: host.transport_failed(identity.id, now=NOW+1)
                    self.assertEqual(self.snapshot(f), before)

    def test_invalid_stored_intent_is_unapplied_and_healthy_companion_settles(self):
        for mismatch in ('id', 'hash'):
            with self.subTest(mismatch=mismatch), fixture() as f:
                host, broken, _ = f.prepare()
                healthy = Identity(f.row(ident(3), 'Fictional healthy companion.'))
                host.begin(healthy, now=NOW)
                other = Identity(f.row(ident(8), 'Another fictional question.')) if mismatch == 'id' else broken
                digest = other.digest if mismatch == 'id' else 'f' * 64
                with f.store.lock, f.store.db:
                    f.store.db.execute('UPDATE owner_intents SET hash=?,identity=? WHERE id=?',
                        (digest, json.dumps(other.dump()), broken.id))
                before = f.store.db.execute('SELECT * FROM owner_intents WHERE id=?', (broken.id,)).fetchone()
                lookup, admit = f.bridge.lookup, f.bridge.admit
                def checked_lookup(ident, digest):
                    self.assertEqual(ident, healthy.id, 'Damaged identity reached bridge lookup.')
                    return lookup(ident, digest)
                def checked_admit(identity, **kwargs):
                    self.assertEqual(identity.id, healthy.id, 'Damaged identity reached bridge admission.')
                    return admit(identity, **kwargs)
                with patch.object(f.bridge, 'lookup', side_effect=checked_lookup), patch.object(f.bridge, 'admit', side_effect=checked_admit), patch.object(host, 'transport_failed', side_effect=AssertionError('Invalid identity became a transport attempt.')):
                    result = host.recover(f.bridge, now=NOW+1)
                self.assertEqual(result[0], dict(request_id=broken.id, error=admission.UNAPPLIED))
                self.assertEqual(result[1]['outcome'], 'accepted')
                self.assertEqual(host._intent(healthy.id)['phase'], 'accepted')
                self.assertEqual(f.store.db.execute('SELECT * FROM owner_intents WHERE id=?', (broken.id,)).fetchone(), before)
                self.assertIsNone(lookup(broken.id, broken.digest))
                self.assertEqual(lookup(healthy.id, healthy.digest)['outcome'], 'accepted')
                self.assertFalse(f.store.db.in_transaction)
                self.assertFalse(f.bridge_db.in_transaction)

    def test_whole_recovery_bound_and_exact_256(self):
        for count in (256, 257):
            with self.subTest(count=count), fixture() as f:
                host, _, _ = f.prepare()
                template = f.store.db.execute('SELECT * FROM owner_intents').fetchone()
                with f.store.lock, f.store.db:
                    f.store.db.execute('DELETE FROM owner_intents')
                    for number in range(count):
                        item = Identity(f.row(ident(1000+number), 'Fictional retained intent '+str(number)))
                        values = list(template); values[:4] = [item.id, item.digest, 'pending', json.dumps(item.dump())]
                        f.store.db.execute('INSERT INTO owner_intents VALUES (?,?,?,?,?,?,?,?,?,?)', values)
                with patch.object(f.bridge, 'lookup', return_value={'known': True}) as lookup, patch.object(f.bridge, 'admit', side_effect=AssertionError('Known intent readmitted.')), patch.object(host, 'settle', return_value={'outcome':'accepted'}) as settle:
                    if count == 257:
                        with self.assertRaisesRegex(ProtocolError, 'exceeds its retained bound'): host.recover(f.bridge, now=NOW+1)
                        lookup.assert_not_called(); settle.assert_not_called()
                    else:
                        self.assertEqual(len(host.recover(f.bridge, now=NOW+1)), 256)
                        self.assertEqual(lookup.call_count, 256); self.assertEqual(settle.call_count, 256)

    def test_opposite_settled_receipt_refuses_before_host_writer(self):
        for original in ('accepted', 'refused', 'admitted_but_pruned'):
            with self.subTest(original=original), fixture() as f:
                host, identity, _ = f.prepare()
                refusal = Refusal('generic', 409, 'Fictional refusal.') if original == 'refused' else None
                f.bridge.admit(identity, now=NOW, refusal=refusal)
                if original == 'admitted_but_pruned': f.bridge.prune(identity.id, identity.digest)
                host.settle(identity.id, f.bridge, now=NOW+1)
                bad = dict(request_id=identity.id, hash=identity.digest, at=NOW, rev=1, outcome='accepted')
                record = dict(request_id=identity.id, hash=identity.digest, rev=1, kind='update', row=identity.row)
                if original == 'accepted': bad.update(outcome='refused', rev=0, refusal={'kind':'generic','status':409,'message':'Fictional opposite refusal.'})
                before = self.snapshot(f)
                with patch.object(f.bridge, 'lookup', return_value=bad), patch.object(f.bridge, 'record', return_value=record), patch.object(host, '_writer', side_effect=AssertionError('Contradictory outcome entered writer.')):
                    with self.assertRaises(ProtocolError): host.settle(identity.id, f.bridge, now=NOW+2)
                self.assertEqual(self.snapshot(f), before)

    def test_settlement_rechecks_current_phase_inside_its_writer(self):
        with fixture() as f:
            host, identity, _ = f.prepare(); f.bridge.admit(identity, now=NOW)
            read, calls = host._intent, []
            before = self.snapshot(f)
            def changed(ident_value):
                calls.append(ident_value)
                if len(calls) == 2:
                    f.store.db.execute('UPDATE owner_intents SET phase=?,identity=NULL,result=? WHERE id=?',
                                       ('refused', json.dumps({'error':'Fictional prior refusal.'}), ident_value))
                return read(ident_value)
            with patch.object(host, '_intent', side_effect=changed):
                with self.assertRaises(ProtocolError): host.settle(identity.id, f.bridge, now=NOW+1)
            self.assertEqual(self.snapshot(f), before)
            self.assertEqual(len(calls), 2)

    def test_receipt_text_values_and_keys_are_plain_strings(self):
        class Text(str): pass
        with fixture() as f:
            host, identity, _ = f.prepare(); receipt = f.bridge.admit(identity, now=NOW)
            bad = [dict(receipt, **{key: Text(receipt[key])}) for key in ('request_id','hash','outcome')]
            bad.append({Text(key): value for key, value in receipt.items()})
            for value in bad:
                with self.assertRaises(ProtocolError): admission.validate_receipt(value, identity.id, identity.digest)
            for args in ((Text(identity.id),identity.digest),(identity.id,Text(identity.digest))):
                with self.assertRaises(ProtocolError): admission.validate_receipt(receipt, *args)
            refused = dict(request_id=identity.id,hash=identity.digest,outcome='refused',at=NOW,rev=0,
                           refusal={'kind':Text('generic'),'status':409,'message':'Fictional refusal.'})
            with self.assertRaises(ProtocolError): admission.validate_receipt(refused,identity.id,identity.digest)
            refused['refusal']={Text(key):value for key,value in dict(kind='generic',status=409,message='Fictional refusal.').items()}
            with self.assertRaises(ProtocolError): admission.validate_receipt(refused,identity.id,identity.digest)

    def test_receipt_upper_revision_and_projection_context(self):
        value = dict(request_id=ident(2),hash='ab'*32,outcome='accepted',at=NOW,rev=2**63-1)
        self.assertEqual(admission.validate_receipt(value,ident(2),'ab'*32), value)
        for outcome in ('accepted','admitted_but_pruned'):
            with self.subTest(outcome=outcome), self.assertRaises(ProtocolError):
                admission.validate_receipt(dict(value,outcome=outcome,rev=2**63),ident(2),'ab'*32)
        for decision in ([],0,False,'untrusted'):
            with self.subTest(decision=decision), self.assertRaises(ProtocolError):
                admission.project_receipt(value,ident(2),'ab'*32,decision)

    def test_report_exact_object_and_finite_expiry_boundary(self):
        class Derived(dict): pass
        with fixture() as f:
            host, identity, _ = f.prepare()
            descriptor = dict(request_id=identity.id,hash=identity.digest,rev=0,reason='invalid_record')
            with host._writer() as proof:
                with self.assertRaises(MirrorError): host.mirror.report(Derived(descriptor),NOW,proof)
                near = 2**1024 - 2**970 - 1
                self.assertTrue(admission._finite(near))
                self.assertFalse(admission._finite(near+86400))
                with self.assertRaises(MirrorError): host.mirror.report(descriptor,near,proof)
            self.assertEqual(host.mirror.reports(NOW), [])

    def test_admission_record_is_distinct_and_refuses_a_host_writer(self):
        with fixture() as f:
            host, identity, _ = f.prepare(); f.bridge.admit(identity, now=NOW)
            with f.store.lock, f.bridge.lock:
                self.assertEqual(host.admission_record(identity.id,identity.digest,f.bridge), f.bridge.record(identity.id,identity.digest))
                self.assertFalse(f.store.db.in_transaction)
            with host._writer(), patch.object(f.bridge,'record',side_effect=AssertionError('Receipt transaction inside host writer.')):
                with self.assertRaises(ProtocolError): host.admission_record(identity.id,identity.digest,f.bridge)

    def test_captured_cell_tags_and_encoding_are_checked(self):
        from types import SimpleNamespace
        from test_owner_mirror_reports import MirrorReportTests
        class Text(str): pass
        case = MirrorReportTests('runTest'); case.setUp()
        try:
            identity = case.admitted(); real = type(case.host).execute
            for mode in ('unknown-encoding','typed-encoding','unknown-cell'):
                def execute(conn,sql,*args,**kwargs):
                    cursor = real(conn,sql,*args,**kwargs)
                    if sql == 'PRAGMA encoding' and mode != 'unknown-cell':
                        value = 'unsupported' if mode == 'unknown-encoding' else Text('UTF-8')
                        return SimpleNamespace(fetchone=lambda:(value,))
                    if sql.startswith('SELECT id,hash,created,expiry,rev,CAST') and mode == 'unknown-cell':
                        row=list(cursor.fetchone()); row[8]='unsupported'
                        return SimpleNamespace(fetchone=lambda:tuple(row))
                    return cursor
                with self.subTest(mode=mode), patch.object(type(case.host),'execute',execute):
                    expected = InvalidLocalCopy if mode == 'unknown-cell' else MirrorError
                    with self.assertRaises(expected): case.mirror.raw(identity.id)
        finally:
            case.doCleanups()

    def test_report_tie_eviction_is_independent_of_insertion_order(self):
        import officer_owner_mirror as mirror
        with fixture() as f:
            host, identity, _ = f.prepare()
            base = dict(request_id=identity.id,hash=identity.digest,rev=0,reason='identity_mismatch')
            for change in ({'request_id':ident(90)},{'hash':'f'*64},{'rev':1},{'reason':'invalid_record'}):
                pair = [base,dict(base,**change)]
                expected = max(pair,key=lambda row:(row['request_id'],row['hash'],row['rev'],row['reason']))
                for values in (pair,list(reversed(pair))):
                    with self.subTest(change=change,values=values), patch.object(mirror,'MAX_RETAINED',1), host._writer():
                        f.store.db.execute('DELETE FROM owner_mirror_reports')
                        for value in values: host.mirror.report(value,NOW)
                        found=host.mirror.reports(NOW)
                        self.assertEqual([{key:row[key] for key in base} for row in found],[expected])

    @unittest.skipUnless(native_supported(), 'Installed native safeguard is unavailable.')
    def test_real_native_writer_counts_report_and_settlement_together(self):
        from attachments_owner_transport import OrdinaryChanges
        with fixture(guarded=True) as f:
            f.seed_unsent(); host, identity, _ = f.prepare(retry=True); f.bridge.admit(identity,now=NOW)
            damaged=identity.row; damaged['delivery_warning']=None
            with f.bridge_db: f.bridge_db.execute('UPDATE requests SET data=? WHERE id=?',(json.dumps(damaged),identity.id))
            old=OrdinaryChanges.record; counts=[]
            def counted(proof,cursor):
                counts.append(cursor.rowcount); return old(proof,cursor)
            with patch.object(OrdinaryChanges,'record',counted):
                self.assertEqual(host.settle(identity.id,f.bridge,now=NOW+1)['outcome'],'accepted')
            self.assertTrue(counts)
            self.assertTrue(f.native.directory.matches(f.native.directory.epoch()))
            self.assertEqual(host._intent(identity.id)['phase'],'accepted')
            self.assertEqual(len(host.mirror.reports(NOW+1)),1)
            self.assertFalse(f.store.db.in_transaction)

if __name__ == '__main__': unittest.main()
