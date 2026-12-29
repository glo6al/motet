"""A stand-in for the bridge's Claude file relay, exactly the C2a contract the host builds against (tests only).

It keeps offers, live asks and holds under its own lock, runs a poll the way the contract says (an ask row, the host's
claim call with no bridge lock held, then one handout transaction with the cutoff, proof-expiry, enrollment-lease and
offer checks), and refuses before it answers "no claim". Fault points: a hook before each operation, a writer that
can be held after the proof, lost answers. Every call through ``transport`` is checked by ``probe``: a call made while
the host holds its owner lock, its writer or a claim scope is recorded as a violation. Replaced, for the contract
tests, by the real C2a modules once they can be read.
"""
import copy
import json
import threading
import time
import uuid

from claude_relay_callback import handle_claim

CUTOFF = 28.0
LEASE = 12.0


class StandInBridge:
    def __init__(self, clock=time.time):
        self.clock = clock
        self.lock = threading.Lock()
        self.offers, self.asks, self.holds = {}, {}, {}
        self.retired, self.calls, self.violations = set(), [], []
        self.before = {}           # operation -> callable(payload) run before it, outside the lock
        self.lose = set()          # operations whose answer is lost after they commit
        self.writer = threading.Lock()   # held by a test to stall the handout transaction
        self.probe = lambda: None  # returns a description when the calling thread holds a host lock
        self.call_host = lambda host, credential, raw: handle_claim(host, credential, credential, raw)
        self.marks = None          # a list: one dict of phase times per poll, for the window measurement

    # The transport the host's client uses ---------------------------------------------------------------------
    def transport(self, operation, payload, timeout):
        held = self.probe()
        if held:
            self.violations.append((operation, held))
        self.calls.append(operation)
        hook = self.before.get(operation)
        if hook is not None:
            hook(payload, timeout)
        answer = getattr(self, operation.replace('.', '_'))(copy.deepcopy(payload))
        if operation in self.lose:
            raise ConnectionError('answer lost')
        return answer

    # Offers --------------------------------------------------------------------------------------------------
    def offers_check(self, p):
        with self.lock:
            if any(h['chat'] == p['chat'] and h['state'] == 'handed_out' for h in self.holds.values()):
                return dict(state='busy', reason='hold')
            if any(o['chat'] == p['chat'] and o['expires_ms'] > self.clock() * 1000 for o in self.offers.values()):
                return dict(state='busy', reason='offer')
            return dict(state='ready')

    def offers_put(self, p):
        with self.lock:
            rid = p['owner_request_id']
            if rid in self.holds:
                return dict(result='hold')
            if p['host_start'] in self.retired or p['expires_ms'] <= self.clock() * 1000:
                return dict(result='refused', code='offer_refused')
            if rid in self.offers:
                return dict(result='replayed' if self.offers[rid] == p else 'refused', **(
                    {} if self.offers[rid] == p else dict(code='offer_changed')))
            if any(o['chat'] == p['chat'] and o['expires_ms'] > self.clock() * 1000 for o in self.offers.values()):
                return dict(result='refused', code='offer_present')
            self.offers[rid] = p
            return dict(result='accepted')

    def offers_clear(self, p):
        with self.lock:
            starts = set(p['starts'])
            gone = [rid for rid, o in self.offers.items() if o['host_owner'] == p['host_owner']
                    and o['host_start'] in starts]
            for rid in gone:
                del self.offers[rid]
            for call, ask in list(self.asks.items()):
                if ask['owner_request_id'] in gone or ask['host_start'] in starts:
                    del self.asks[call]                         # refused, and its reservation returned
            self.retired |= starts
            return dict(cleared=len(gone))

    # Holds ---------------------------------------------------------------------------------------------------
    def holds_lookup(self, p):
        with self.lock:
            rid = p['owner_request_id']
            if rid in self.holds:
                hold = self.holds[rid]
                return dict(state=hold['state'], facts=copy.deepcopy(hold['facts']), recording=hold['recording'])
            if any(ask['owner_request_id'] == rid for ask in self.asks.values()):
                return dict(state='pending')
            return dict(state='none')

    def holds_unrecorded(self, p):
        with self.lock:
            items = sorted(rid for rid, h in self.holds.items() if h['recording'] != 'recorded' and rid > p['after'])
            page = items[:p['limit']]
            return dict(items=page, next=page[-1] if len(items) > p['limit'] else None)

    def holds_recorded(self, p):
        with self.lock:
            hold = self.holds[p['owner_request_id']]
            facts = hold['facts']
            if (facts['call_id'], facts['attempt_id'], facts['admission_digest']) != (
                    p['call_id'], p['attempt_id'], p['admission_digest']):
                raise ValueError('recorded does not match the handout')
            hold['recording'] = p['outcome']
            return dict(recording=p['outcome'])

    # The poll ------------------------------------------------------------------------------------------------
    def poll(self, host, credential, entry, *, received=None, after_answer=None):
        """One accepting poll of a chat with no ordinary work: ask, call the host, then the handout transaction."""
        received = self.clock() if received is None else received
        with self.lock:
            offer = next((o for o in self.offers.values() if o['chat'] == entry['agent']
                          and o['enrollment'] == entry['id'] and o['expires_ms'] > self.clock() * 1000), None)
            if offer is None or offer['owner_request_id'] in self.holds:
                return None
            call = str(uuid.uuid4())
            self.asks[call] = dict(owner_request_id=offer['owner_request_id'], host_start=offer['host_start'],
                                   cutoff=received + CUTOFF, entry=copy.deepcopy(entry))
        raw = json.dumps(dict(call_id=call, owner_request_id=offer['owner_request_id'], entry=entry,
                              cutoff=received + CUTOFF)).encode()
        answer = json.loads(self.call_host(host, credential, raw))   # no bridge lock while it waits
        mark = dict(received=time.time())
        if after_answer is not None:
            after_answer(answer)
        with self.writer, self.lock:                         # the handout transaction
            mark['writer'] = time.time()
            ask = self.asks.pop(call, None)
            now = self.clock()
            mark.update(check=time.time(), expires=answer.get('proof_expires_at'))
            if self.marks is not None:
                self.marks.append(mark)
            live = self.offers.get(offer['owner_request_id'])
            if (ask is None or answer.get('refused') or now >= ask['cutoff'] or now > answer['proof_expires_at']
                    or not now - LEASE < entry['last_seen'] <= now or live is None
                    or live['envelope_digest'] != _sha256(answer['envelope'])):
                return None                                  # refused, committed before "no claim"
            del self.offers[offer['owner_request_id']]
            self.holds[offer['owner_request_id']] = dict(chat=entry['agent'], state='handed_out',
                recording='awaiting', facts=dict(owner_request_id=offer['owner_request_id'], call_id=call,
                    attempt_id=answer['attempt_id'], admission_digest=offer['admission_digest'],
                    envelope_digest=offer['envelope_digest'], entry=copy.deepcopy(entry),
                    expires_ms=offer['expires_ms'], handed_out_ms=int(now * 1000)))
        return {k: v for k, v in answer.items() if k != 'proof_expires_at'}


def _sha256(text):
    import hashlib
    return hashlib.sha256(text.encode('utf-8')).hexdigest()
