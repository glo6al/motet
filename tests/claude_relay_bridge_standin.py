"""A stand-in for the bridge's Claude file relay, to CONTRACT-duplum-relay-bridge-host v1, for the host's tests.

It keeps starts, offers, live asks (one per request) and holds under its own lock, and runs a poll the way the
contract says: an ask, the host's claim call with no bridge lock held (section 2, with the entry projection of
section 3), then one handout transaction with the cutoff, proof-expiry, enrollment-lease and offer checks, refusing
before it answers "no claim". Answers have the contract's shapes. Fault points: a hook before each operation, a writer
that can be held after the proof, lost answers. ``probe`` records any call made while the host holds its owner lock,
its writer or a claim scope. To be replaced by the contract's shared fixture (relay_contract_v1.json) and the real
bridge modules once both can be read.
"""
import copy
import hashlib
import json
import threading
import time
import uuid

from claude_relay_callback import handle_claim

CUTOFF = 28.0
LEASE = 12.0
ANSWER_KEYS = {'request_id', 'attempt_id', 'native_id', 'generation', 'envelope', 'expires_at', 'lifecycle_protocol',
               'proof_expires_at'}


def _ms(t):
    return int(t * 1000) / 1000


class StandInBridge:
    def __init__(self, clock=time.time):
        self.clock = clock
        self.lock = threading.Lock()
        self.starts, self.retired = {}, set()
        self.offers, self.asks, self.holds = {}, {}, {}
        self.receipts = []         # stored completions, in commit order (C2a.2's receipts)
        self.order = 0
        self.calls, self.violations = [], []
        self.before = {}           # operation -> callable(arguments, timeout), run before it, outside the lock
        self.lose = set()          # operations whose answer is lost after they commit
        self.writer = threading.Lock()   # held by a test to stall the handout transaction
        self.fail_after_delete = False   # the handout transaction fails after deleting the offer, and rolls back
        self.probe = lambda: None
        self.call_host = lambda host, key, raw: handle_claim(host, key, key, raw)
        self.marks = None          # one dict of phase times per poll, for the window measurement

    def transport(self, operation, arguments, timeout):
        held = self.probe()
        if held:
            self.violations.append((operation, held))
        self.calls.append(operation)
        hook = self.before.get(operation)
        if hook is not None:
            hook(arguments, timeout)
        arguments = copy.deepcopy(arguments)
        if operation == 'holds.lookup':
            arguments['wait'] = timeout                      # a busy writer is waited for, within the call's deadline
        answer = getattr(self, operation.replace('.', '_'))(**arguments)
        if operation in self.lose:
            raise ConnectionError('answer lost')
        return answer

    # Section 1 -----------------------------------------------------------------------------------------------
    def starts_register(self, start, port, key):
        with self.lock:
            if start in self.retired:
                return dict(state='refused', reason='retired_start')
            self.starts.setdefault(start, (port, key))
            return dict(state='registered')

    def _check(self, chat):
        if any(h['hold']['chat'] == chat and h['hold']['state'] == 'handed_out' for h in self.holds.values()):
            return dict(state='busy', reason='hold')
        if any(r['chat'] == chat and r['verdict'] is None for r in self.receipts):
            return dict(state='busy', reason='unchecked')
        if any(o['chat'] == chat and o['expires_ms'] > self.clock() * 1000 for o in self.offers.values()):
            return dict(state='busy', reason='offer')
        return dict(state='ready', reason=None)

    def offers_check(self, chat, enrollment, grant, project):
        with self.lock:
            return self._check(chat)

    def offers_put(self, **offer):
        with self.lock:
            rid = offer['request_id']
            if rid in self.holds:
                return dict(state='handed_out', hold=self._hold(rid))
            if offer['start'] in self.retired:
                return dict(state='refused', reason='retired_start')
            if offer['expires_ms'] != offer['created_ms'] + 900000:
                return dict(error='conflict')                  # v1.1: an integer comparison
            if not offer['created_ms'] <= int(self.clock() * 1000) < offer['expires_ms']:
                return dict(state='refused', reason='expired')
            if rid in self.offers:
                return dict(state='replayed') if self.offers[rid] == offer else dict(state='refused', reason='changed')
            check = self._check(offer['chat'])
            if check['state'] != 'ready':
                return dict(state='refused', reason='not_ready', check=check)
            self.offers[rid] = offer
            return dict(state='accepted')

    def offers_clear(self, starts):
        with self.lock:
            gone = [rid for rid, o in self.offers.items() if o['start'] in starts]
            for rid in gone:
                del self.offers[rid]
            asks = [call for call, ask in self.asks.items() if ask['request_id'] in gone]
            for call in asks:
                del self.asks[call]                          # refused, and its reservation returned
            fresh = set(starts) - self.retired
            self.retired |= set(starts)
            return dict(state='cleared', offers=len(gone), asks=len(asks), retired=len(fresh))

    def _hold(self, rid):
        return copy.deepcopy(self.holds[rid]['hold'])

    def holds_lookup(self, request_id, call_id=None, wait=5.0):
        """Read through the writer, as the bridge's lookup is: a busy writer is waited for, never 'unavailable'."""
        if not self.writer.acquire(timeout=wait):
            raise TimeoutError('fictional writer still busy at the deadline')
        try:
            with self.lock:
                return self._lookup(request_id, call_id)
        finally:
            self.writer.release()

    def _lookup(self, request_id, call_id):
        if request_id in self.holds and (call_id is None or self.holds[request_id]['hold']['call_id'] == call_id):
            return self._hold(request_id)
        live = [call for call, ask in self.asks.items() if ask['request_id'] == request_id]
        if call_id is None and live or call_id in live:
            return dict(state='pending')
        return dict(state='none')

    def holds_unrecorded(self, after=0, limit=50):
        with self.lock:
            rows = sorted((h['order'], rid) for rid, h in self.holds.items()
                          if h['hold']['host_recording'] in ('awaiting', 'refused') and h['order'] > after)
            page = rows[:limit]
            return dict(holds=[self._hold(rid) for _, rid in page],
                        next=page[-1][0] if len(rows) > limit else None)

    def holds_recorded(self, request_id, call_id, attempt_id, admission_digest, outcome, code=None):
        with self.lock:
            hold = self.holds[request_id]['hold']
            if (hold['call_id'], hold['attempt_id'], hold['admission_digest']) != (call_id, attempt_id,
                                                                                   admission_digest):
                return dict(error='conflict')
            if outcome == 'refused' and hold['host_recording'] == 'recorded':
                return dict(error='conflict')
            hold.update(host_recording=outcome, recording_code=code,
                        recorded_at=_ms(self.clock()) if outcome == 'recorded' else hold['recorded_at'])
            return dict(state='recorded') if outcome == 'recorded' else dict(state='refused', code=code)

    # Receipts (C2a.2, to the contract) -------------------------------------------------------------------------
    def complete(self, request_id, event):
        """The plugin's authenticated completed report, stored: the hold is released, ordinary work freed."""
        with self.writer, self.lock:
            hold = self.holds[request_id]['hold']
            hold.update(state='released', released_at=_ms(self.clock()))
            key = hashlib.sha256(json.dumps(event, sort_keys=True).encode()).hexdigest()
            self.receipts.append(dict(ordinal=len(self.receipts) + 1, request_id=request_id, key=key,
                chat=hold['chat'], enrollment=hold['enrollment'], entry=copy.deepcopy(hold['entry']),
                committed_at=_ms(self.clock()), body=copy.deepcopy(event), verdict=None, witness=None,
                refusal=None, refused_at=None, body_kept=True))
            return key

    def move_allowed(self, request_id):
        """The bridge's move check, for one request: refused until a first witness is accepted."""
        with self.lock:
            return any(r['request_id'] == request_id and r['verdict'] == 'first' for r in self.receipts)

    def _page(self, after, refused, enrollment):
        if type(after) is not int or after < 0:
            return dict(error='conflict')
        with self.writer, self.lock:
            for r in self.receipts:
                hold = self.holds[r['request_id']]['hold']
                if (r['ordinal'] > after and hold['host_recording'] == 'recorded' and r['body_kept']
                        and r['verdict'] == ('refused' if refused else None)
                        and (enrollment is None or hold['enrollment'] == enrollment)):
                    found = {k: copy.deepcopy(r[k]) for k in ('request_id', 'key', 'ordinal', 'chat', 'enrollment',
                                                              'entry', 'committed_at', 'body')
                             + (('refusal', 'refused_at') if refused else ())}
                    return dict(receipt=dict(found, attempt_id=hold['attempt_id']), next=r['ordinal'])
            return dict(receipt=None, next=None)

    def receipts_pending(self, after=0):
        return self._page(after, False, None)

    def receipts_refused(self, after=0, enrollment=None):
        return self._page(after, True, enrollment)

    def receipts_verdict(self, request_id, attempt_id, key, outcome, witness, repairs=None):
        with self.writer, self.lock:
            held = self.holds.get(request_id)
            r = next((r for r in self.receipts if r['request_id'] == request_id and r['key'] == key), None)
            if (held is None or (held['hold']['attempt_id'], held['hold']['host_recording']) != (attempt_id, 'recorded')
                    or r is None):
                return dict(error='conflict')
            repair = (dict(refusal=r['refusal'], refused_at=r['refused_at'])
                      if outcome in ('first', 'collision') and r['refused_at'] is not None else None)
            if repairs != repair:
                return dict(error='conflict')
            if r['verdict'] == outcome and r['witness'] == witness:
                return dict(state=outcome)                     # the frozen answer
            if outcome == 'refused' and r['refusal'] == witness:
                return dict(state=outcome)                     # the original refusal replayed, repaired or not
            mine = [x for x in self.receipts if x['request_id'] == request_id]
            accepted = sum(x['verdict'] in ('first', 'collision') for x in mine)
            first = any(x['verdict'] == 'first' for x in mine)
            if (r['verdict'] in ('first', 'collision') or (outcome == 'refused' and r['verdict'] is not None)
                    or any(x['ordinal'] < r['ordinal'] and x['verdict'] is None for x in mine)
                    or outcome == 'first' and accepted or outcome == 'collision' and (not first or accepted >= 2)):
                return dict(error='conflict')
            if outcome == 'refused':                           # as the bridge: the refusal is kept apart from
                r.update(verdict=outcome, refusal=witness, refused_at=_ms(self.clock()))   # the witness
            else:
                r.update(verdict=outcome, witness=witness, body_kept=False)               # deleted on acceptance
            return dict(state=outcome)

    @staticmethod
    def claim_ok(answer, offer, entry):
        """Section 2's checks of the host's answer, before the handout transaction's own."""
        return (type(answer) is dict and set(answer) == ANSWER_KEYS and offer is not None
                and answer['request_id'] == offer['request_id'] and answer['native_id'] == entry['agent'][2:]
                and answer['generation'] == entry['generation'] and answer['lifecycle_protocol'] == 2
                and answer['expires_at'] == offer['expires_ms'] / 1000 and type(answer['envelope']) is str
                and 0 < len(answer['envelope']) <= 4000 and '\0' not in answer['envelope']
                and hashlib.sha256(answer['envelope'].encode('utf-8')).hexdigest() == offer['envelope_digest'])

    # The poll (the bridge's own; section 2 is its call into the host) -------------------------------------------
    def poll(self, host, key, entry, *, received=None, after_answer=None):
        received = self.clock() if received is None else received
        entry = dict(entry, receipt_only=False)                # the section 3 projection
        with self.lock:
            offer = next((o for o in self.offers.values() if o['chat'] == entry['agent']
                          and o['enrollment'] == entry['id'] and o['expires_ms'] > self.clock() * 1000), None)
            if (offer is None or offer['request_id'] in self.holds
                    or any(ask['request_id'] == offer['request_id'] for ask in self.asks.values())):
                return None                                    # one live ask per request
            call = str(uuid.uuid4())
            self.asks[call] = dict(request_id=offer['request_id'], cutoff=received + CUTOFF)
        raw = json.dumps(dict(call=call, owner_request=offer['request_id'], entry=entry,
                              cutoff=received + CUTOFF)).encode()
        body = self.call_host(host, key, raw)                  # no bridge lock while it waits
        answer = json.loads(body) if body else None
        mark = dict(received=time.time())
        if after_answer is not None:
            after_answer(answer)
        with self.writer, self.lock:                         # the handout transaction
            mark['writer'] = time.time()
            ask = self.asks.pop(call, None)
            now = self.clock()
            mark.update(check=time.time(), expires=(answer or {}).get('proof_expires_at'))
            if self.marks is not None:
                self.marks.append(mark)
            live = self.offers.get(offer['request_id'])
            if (ask is None or not self.claim_ok(answer, live, entry) or now >= ask['cutoff']
                    or now > answer['proof_expires_at'] or not now - LEASE < entry['last_seen'] <= now):
                return None                                  # refused, committed before "no claim"
            saved = copy.deepcopy((self.offers, self.asks, self.holds))
            del self.offers[offer['request_id']]
            if self.fail_after_delete:                       # a real rollback, then the ask is refused, then no claim
                self.offers, self.asks, self.holds = saved
                self.asks.pop(call, None)
                return None
            self.order += 1
            self.holds[offer['request_id']] = dict(order=self.order, hold=dict(
                request_id=offer['request_id'], state='handed_out', call_id=call, attempt_id=answer['attempt_id'],
                admission_digest=offer['admission_digest'], chat=entry['agent'], enrollment=entry['id'],
                handed_out_at=_ms(now), released_at=None, recorded_at=None, host_recording='awaiting',
                recording_code=None, offer=copy.deepcopy(offer), entry=copy.deepcopy(entry)))
        return {k: v for k, v in answer.items() if k != 'proof_expires_at'}
