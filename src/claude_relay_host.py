"""The host's side of the Claude file relay, C2b.1 (dormant: no product module imports or builds it before C3).

The bridge asks for a file inside the chat's own poll. The host runs today's checks and file proof, keeps the
resource lease, and answers; it writes nothing. It records the claim only after the bridge confirms the handout,
from the bridge's handout facts, and only then lets go of the files. Rules kept throughout:

- No bridge call while the host holds its owner lock, its writer, or a claim scope's fence.
- No lease outlives its bound (the cutoff plus 10 s, on the monotonic clock): a watchdog armed before the lease is
  taken fences an answered request, then closes the lease. One lock holds an ask's admission, registration, the
  publication of its lease and its release; an ask is marked done only once its lease has actually been released.
- Until start-up recovery has run, and for every request whose outcome is not known, ``fenced()`` is true: clean-up
  and expiry leave such a request alone.
"""
from dataclasses import dataclass, field
import sqlite3
import threading
import time
import uuid

import attachments_bridge_namespace
from attachments_claude_service import ClaudeAttachmentService, EARLIER_DELIVERY_UNRESOLVED, conflict
from attachments_types import AttachmentError
from claude_attachment_adapter import (ClaudeAttachmentAdapter, LedgerError, _Enrollment, _Offer, _encoded,
                                       _profile_ids, _unavailable, protected_busy)
from claude_relay_bridge_client import (CONFLICT_CODES, PAGE, REFUSAL_CODES, BridgeConflict, BridgeFailure,
                                        BridgeUnavailable)

LEASE_GRACE = 10.0
CHECK_BOUND = 5.0                                         # the verdict pass inside the check before copying
BACKOFF = (.1, .2, .5, 1.0)
CADENCE = 2.0
FOR_GOOD = frozenset(CONFLICT_CODES)
SETTLED = ('recorded', 'refused')                         # a conflicting acknowledgement stays fenced
FAILURES = (AttachmentError, LedgerError, OSError, sqlite3.Error)


@dataclass(eq=False)
class _Ask:
    """One call's ask. Under the adapter's lock: whether its lease is being taken, the published lease, whether its
    closure has begun; ``released`` is set once its lease is actually let go (or was never taken)."""
    owner_id: str
    call: str
    agent: str
    deadline: float              # the lease bound: the bridge's cutoff plus 10 s, on the monotonic clock
    attempt: str = ''
    state: str = 'checking'      # checking -> answered -> done; an answered ask past its bound -> unknown -> done
    taking: bool = False         # the callback is acquiring the lease outside the lock
    held: object = None          # the published lease's context manager
    closing: bool = False
    finishing: bool = False      # done is due as soon as the lease is released
    consumed: bool = False
    released: threading.Event = field(default_factory=threading.Event)


class RelayClaudeAdapter(ClaudeAttachmentAdapter):
    def __init__(self, *args, bridge, **kwargs):
        super().__init__(*args, **kwargs)
        self._bridge = bridge
        self._idle = threading.Condition(self._lock)
        self._asks, self._live, self._fence, self._expires = {}, set(), set(), {}
        self._admission, self._in_flight, self._recovered = False, 0, False
        self._conflicted = set()                              # calls the bridge refused as conflicting
        self._retried = set()
        self._recorders = set()                               # requests with an ask-less recorder running                                 # holds refused for good, retried once this start
        self._receipt = threading.local()                     # the bridge's receipt time, on the verdict thread
        if self._mounted and self._owner.namespace.db is not self._db:
            _unavailable()

    # The fence -------------------------------------------------------------------------------------------------
    def fenced(self, owner_id):
        """True while clean-up and expiry must leave this request alone: before recovery, while an ask for it is
        outstanding, or while its outcome is not known."""
        with self._lock:
            ask = self._asks.get(owner_id)
            return not self._recovered or owner_id in self._fence or ask is not None and ask.state != 'done'

    # Offer -----------------------------------------------------------------------------------------------------
    def register_callback(self, port, key):
        """starts.register: where and with what key the bridge reaches this start's claim callback."""
        return self._bridge.starts_register(port, key)

    def offer(self, request_id, saved_copies, binding, *, enrollment):
        agent = getattr(binding, 'agent', None)
        with self._lock:
            if not self._admission or any(ask.agent == agent and ask.state != 'done' for ask in self._asks.values()):
                return False                                  # an outstanding or unknown ask keeps its offer
        if not self._mounted or self._owner.lock._is_owned():
            return False
        with self._requests.store._gate():
            row = self._requests._request(request_id)
            owner_id, created = row['owner_request_id'], row['created']
        try:                                                  # A8: reserved off the host's lock, then re-checked
            attachments_bridge_namespace.reserve(self._owner, owner_id)          # under it by today's admission
        except (*FAILURES, attachments_bridge_namespace.namespace.NamespaceError):
            return False
        if not super().offer(request_id, saved_copies, binding, enrollment=enrollment):
            return False
        with self._lock:
            kept = self._offers.get(agent)
        if type(kept) is not _Offer or kept.expected.admission.owner_request_id != owner_id:
            return False
        created_ms = int(created * 1000)                      # v1.1: integer milliseconds, truncated, from the
        expires_ms = created_ms + 900000                      # request's own creation, as 0.6.8's expiry
        try:
            state, detail = self._put(kept, created_ms, expires_ms)
        except BridgeFailure:
            state, detail = 'refused', None
        if state in ('accepted', 'replayed'):
            with self._lock:
                self._expires[owner_id] = expires_ms
            return True
        if state == 'handed_out':                             # already handed out under an earlier put
            self._recording(owner_id)
            return True
        with self._lock:
            if self._offers.get(agent) is kept:
                del self._offers[agent]                       # admitted and unclaimed: "unknown", as 0.6.8
        return False

    def _put(self, kept, created_ms, expires_ms):
        a, entry = kept.expected.admission, kept.enrollment
        facts = dict(request_id=a.owner_request_id, chat=entry.agent, enrollment=entry.id, grant=entry.grant,
                     project=entry.project, admission_digest=kept.expected.digest, envelope_digest=a.envelope_sha256,
                     created_ms=created_ms, expires_ms=expires_ms)
        try:
            return self._bridge.offers_put(**facts)
        except BridgeUnavailable:
            return self._bridge.offers_put(**facts)          # one repeat when not known; a conflict is permanent

    def check_before_copy(self, entry):
        """The bridge's word before any file is copied; every answer but ready ends the send before copying. A chat
        busy only with an unchecked completion gets one bounded verdict pass, then the bridge is asked again."""
        scope = entry['agent'], entry['id'], entry['grant_id'], entry['project']
        try:
            state, reason = self._bridge.offers_check(*scope)
            if (state, reason) == ('busy', 'unchecked'):
                self.verdicts(bound=CHECK_BOUND)
                state, _ = self._bridge.offers_check(*scope)
        except BridgeFailure:
            return 'uncertain'
        return state

    # The bridge's claim call -----------------------------------------------------------------------------------
    def claim(self, call, owner_id, entry, cutoff):
        with self._lock:
            if not self._enabled or not self._admission:
                return None
            self._in_flight += 1
        try:
            return self._claim(call, owner_id, entry, cutoff)
        except (*FAILURES, BridgeFailure):
            return None
        finally:
            with self._lock:
                self._in_flight -= 1
                self._idle.notify_all()

    def _claim(self, call, owner_id, entry, cutoff):
        observed = _Enrollment.read(entry)                    # identity only: the bridge owns the 12 s freshness
        with self._lock:
            offer = self._offers.get(observed.agent)
            earlier = self._asks.get(owner_id)
            expires_ms = self._expires.get(owner_id)
        if (type(offer) is not _Offer or not offer.matches(observed) or offer.expires_ms <= int(self._now() * 1000)
                or offer.expected.admission.owner_request_id != owner_id or expires_ms is None):
            return None
        if earlier is not None and not self._settle_earlier(earlier, call):
            return None
        a = offer.expected.admission
        request_id = a.attachment_request_id
        keys_held = self._requests.resource_keys(request_id)
        ask = _Ask(owner_id, call, observed.agent, time.monotonic() + max(0.0, cutoff - time.time()) + LEASE_GRACE)
        with self._lock:                                      # registered only while admission is open
            if not self._enabled or not self._admission:
                return None
            self._live.add(ask)
        threading.Thread(target=self._watch, args=(ask,), name='relay-watch', daemon=True).start()
        try:                                                  # the watchdog is armed before the lease is taken
            lease = self._take(ask, keys_held)
            work = self._work(request_id, lease, keys_held, offer.binding, offer.saved, offer.expected)
            proof = self._verify_files(work, offer.saved, lease)
            with self._requests.store._gate():
                self._check_work(request_id, lease, keys_held, offer.binding, offer.saved, offer.expected, work, proof)
            with self._owner.lock:
                self._require_layout()
                link, _, _, record, _ = self._linked(owner_id, offer.expected)
                busy = record is not None or link['claim'] != 'unclaimed' or protected_busy(self._db, observed.agent)
            with self._lock:                                  # admission rechecked as the ask is registered
                if (busy or ask.closing or not self._enabled or not self._admission or owner_id in self._asks
                        or self._offers.get(observed.agent) is not offer):
                    raise LedgerError('claude_attachment_unavailable')
                ask.attempt, ask.state = str(uuid.uuid4()), 'answered'
                self._asks[owner_id] = ask
        except BaseException:
            self._close(ask)
            raise
        self._recording(owner_id, ask)
        return dict(request_id=owner_id, attempt_id=ask.attempt, native_id=observed.agent[2:],
                    generation=observed.generation, envelope=a.envelope, expires_at=expires_ms / 1000,
                    lifecycle_protocol=2, proof_expires_at=proof.expires_at)

    def _take(self, ask, keys):
        """Take the lease outside the lock; publish it under the lock unless closure has begun, in which case it is
        let go here and the call refused."""
        with self._lock:
            if ask.closing:
                raise LedgerError('claude_attachment_unavailable')
            ask.taking = True
        held = self._resources.hold(keys)
        try:
            lease = held.__enter__()
        except BaseException:
            with self._lock:
                ask.taking = False
            self._released(ask)
            raise
        with self._lock:
            ask.taking = False
            published = not ask.closing
            if published:
                ask.held = held
        if not published:                                     # closure won: let go locally, then refuse
            try:
                held.__exit__(None, None, None)
            finally:
                self._released(ask)
            raise LedgerError('claude_attachment_unavailable')
        return lease

    def _settle_earlier(self, earlier, call):
        """C8: an earlier call for this request is let go only once the bridge says that call is gone with no
        handout (one live ask per request, and lookup by call, so this call's own ask does not hide it)."""
        with self._lock:
            state = earlier.state                             # one read, under the lock
        if state == 'done':
            return True                                       # settled already, by its own recording
        if earlier.call == call or state != 'answered':
            return False
        try:
            state, _ = self._bridge.holds_lookup(earlier.owner_id, earlier.call, timeout=self._left(earlier))
        except BridgeFailure:
            return False
        if state != 'none':
            return False
        self._finish(earlier)
        return True

    def _left(self, ask):
        return max(0.0, ask.deadline - time.monotonic())

    # The lease bound and the end of an ask ---------------------------------------------------------------------
    def _watch(self, ask):
        """Re-armed on the monotonic clock until the lease is released; at the bound, fence first, then close."""
        while not ask.released.wait(self._left(ask)):
            if time.monotonic() >= ask.deadline:
                self._lease_bound(ask)
                return

    def _lease_bound(self, ask):
        with self._lock:
            if ask.closing or ask.state == 'done':
                return
            if ask.state == 'answered':
                ask.state = 'unknown'
                self._fence.add(ask.owner_id)                 # fenced before the files are let go
        self._close(ask)

    def _close(self, ask):
        """Begin closure once: let go the published lease. A lease still being taken is let go by its taker."""
        with self._lock:
            if ask.closing:
                return
            ask.closing = True
            held, ask.held, taking = ask.held, None, ask.taking
        if held is not None:
            try:
                held.__exit__(None, None, None)
            finally:
                self._released(ask)
        elif not taking:
            self._released(ask)                               # nothing was ever published

    def _released(self, ask):
        with self._lock:
            ask.released.set()
            self._live.discard(ask)
            if ask.finishing:
                self._done(ask)
            self._idle.notify_all()

    def _finish(self, ask, *, consumed=False):
        """Close the lease; the ask is marked done when its lease is actually released, by whichever thread
        releases it (this one, or one still letting it go)."""
        with self._lock:
            ask.finishing, ask.consumed = True, ask.consumed or consumed
        self._close(ask)
        with self._lock:
            if ask.released.is_set():
                self._done(ask)

    def _done(self, ask):                                     # under the lock, after the release
        if ask.state == 'done':
            return
        ask.state = 'done'
        self._fence.discard(ask.owner_id)
        if self._asks.get(ask.owner_id) is ask:
            del self._asks[ask.owner_id]
        offer = self._offers.get(ask.agent)
        if ask.consumed and type(offer) is _Offer and offer.expected.admission.owner_request_id == ask.owner_id:
            del self._offers[ask.agent]
        self._idle.notify_all()

    # Recording -------------------------------------------------------------------------------------------------
    def _recording(self, owner_id, ask=None):
        """One recorder per answered ask; without an ask (a put answered with a handout), one per request."""
        if ask is None:
            with self._lock:
                if owner_id in self._recorders:
                    return None
                self._recorders.add(owner_id)
        thread = threading.Thread(target=self._record, args=(owner_id, ask), name='relay-record', daemon=True)
        thread.start()
        return thread

    def _record(self, owner_id, ask):
        try:
            return self.record(owner_id, ask)
        finally:
            if ask is None:
                with self._lock:
                    self._recorders.discard(owner_id)

    def record(self, owner_id, ask=None):
        """Learn what the bridge committed for this ask's own call (or, without one, for the request); record a
        handout in H, confirm it, and only then let the files go. Never acts on another call's ask."""
        step = 0
        while True:
            if ask is not None and ask.state == 'done' or ask is None and not self._enabled:
                return None
            try:
                state, facts = self._bridge.holds_lookup(owner_id, None if ask is None else ask.call,
                    timeout=self._left(ask) if ask is not None and ask.state == 'answered' else None)
            except BridgeFailure:
                state, facts = None, None
            if state == 'none':
                if ask is not None:
                    self._finish(ask)
                return 'none'
            if state in ('handed_out', 'released', 'compact') and (
                    ask is None or (facts['call_id'], facts['attempt_id']) == (ask.call, ask.attempt)):
                outcome = self._commit(owner_id, facts)        # never a handout of an attempt this host did not give
                if outcome == 'conflict':                     # not known, and never sent again as it stands:
                    if ask is not None:                       # fenced, then let go
                        self._lease_bound(ask)
                    else:
                        with self._lock:
                            self._fence.add(owner_id)
                    return outcome
                if outcome is not None:
                    if ask is not None:
                        self._finish(ask, consumed=True)
                    return outcome
            pause = BACKOFF[min(step, len(BACKOFF) - 1)] if ask is not None and ask.state == 'answered' else CADENCE
            step += 1
            time.sleep(pause)

    def _prepare(self, owner_id, facts):
        """Check the hold against H's durable records; the claim record is built from them alone."""
        with self._owner.lock:
            link, _, _, existing, _ = self._linked(owner_id)
        request_id = link['identity']['attachment_request_id']
        expected, context = self._attachment_record(request_id)
        entry = _Enrollment.read(facts['entry'])           # section 3: 0.6.8's names, read without now
        if (facts['admission_digest'] != expected.digest or expected.digest != link['admission_digest']
                or entry.agent != link['identity']['agent_id']):
            raise LedgerError('protected_claude_conflict')
        identity, _ = expected.admission.freeze()
        receipt = dict(version=1, identity=identity, owner_request_id=owner_id, admission_digest=expected.digest,
            attempt_id=facts['attempt_id'], agent_id=entry.agent, native_id=entry.agent[2:], enrollment_id=entry.id,
            grant_id=entry.grant, project_digest=entry.project_digest, workspace_digest=context[0],
            context_digest=context[1], generation=entry.generation, client_id=entry.client, lifecycle_protocol=2,
            expires_ms=facts['offer']['expires_ms'], busy=True, first=None, collision=None, terminal_digest='',
            conflict_digest='')
        if existing is not None and {k: v for k, v in existing.items() if k != 'checksum'} != receipt:
            raise LedgerError('protected_claude_conflict')
        return request_id, expected, receipt, existing

    def _commit(self, owner_id, facts):
        """Write the claim from the handout facts (or find it written), leave the scope, then confirm. None: retry."""
        if facts['state'] == 'compact':                      # recorded already: the claim of this very attempt
            try:
                with self._owner.lock:
                    existing = self._linked(owner_id)[3]
                return 'recorded' if existing is not None and existing['attempt_id'] == facts['attempt_id'] else None
            except Exception:
                return None
        if not self._retry_once(owner_id, facts):
            return 'refused'                                  # as the bridge holds it, until the next start
        try:
            request_id, expected, receipt, existing = self._prepare(owner_id, facts)
            if existing is None:
                self._write_claim(request_id, owner_id, expected, facts, receipt)
            outcome = 'recorded'
        except Exception as error:                            # contained: a failed write is retried, never fatal
            if getattr(error, 'code', '') not in FOR_GOOD or not self._refused_again(owner_id, facts):
                return None                                   # not for good: nothing sent, try again
            outcome = 'refused'
        sent = (owner_id, facts['call_id'], facts['attempt_id'], facts['admission_digest'], outcome)
        with self._lock:
            if sent in self._conflicted:
                return 'conflict'                             # a conflict is permanent for those arguments
        try:                                                  # every scope and lock has been left
            return self._bridge.holds_recorded(request_id=owner_id, call_id=facts['call_id'],
                attempt_id=facts['attempt_id'], admission_digest=facts['admission_digest'], outcome=outcome,
                code=None if outcome == 'recorded' else 'protected_claude_conflict')
        except BridgeConflict:
            with self._lock:
                self._conflicted.add(sent)
            return 'conflict'
        except BridgeFailure:
            return None

    def _retry_once(self, owner_id, facts):
        """B3: a hold refused for good is tried again once in each start, never more."""
        if facts.get('host_recording') != 'refused':
            return True
        tried = (owner_id, facts['call_id'], facts['attempt_id'])
        with self._lock:
            first = tried not in self._retried
            self._retried.add(tried)
        return first

    def _write_claim(self, request_id, owner_id, expected, facts, receipt):
        identity = (owner_id, expected.digest)
        with self._scope('claude_claim', request_id, identity):
            check = self._owner._require_native_writer('claude_claim', *identity)
            with self._owner._transaction(native=check):
                self._require_layout()
                if self._owner.namespace.db is not self._db:
                    _unavailable()
                self._owner._claim_claude_in_transaction(*identity, facts['attempt_id'], _encoded(receipt),
                                                         now_ms=round(facts['handed_out_at'] * 1000))
                _, _, _, retained, _ = self._linked(owner_id, expected)
                if {k: v for k, v in retained.items() if k != 'checksum'} != receipt:
                    _unavailable()

    def _refused_again(self, owner_id, facts):
        """The second of two reads that must agree before a refusal counts for good."""
        try:
            _, _, _, existing = self._prepare(owner_id, facts)
            if existing is not None:
                return False                                  # it is written after all: not refused
            with self._owner.lock:
                link, outcome, _, _, _ = self._linked(owner_id)
        except Exception as error:
            return getattr(error, 'code', '') in FOR_GOOD
        return link['claim'] != 'unclaimed' or outcome['seq'] != 1 or bool(outcome['evidence_sequence'])

    # Start-up and shutdown -------------------------------------------------------------------------------------
    def recover(self, abandoned_starts):
        """Clear earlier starts' offers, record every handout in any state, re-confirm unrecorded holds against exact
        claims, and rebuild the fence; only then open ask admission. A request whose answer is not yet definite stays
        fenced and is retried until it is. Returns the fenced set at opening."""
        if abandoned_starts:                                  # retried with admission still closed
            self._until(lambda: self._bridge.offers_clear(list(abandoned_starts)), BridgeUnavailable)
        fence = set()
        for owner_id in self._until(self._unclaimed, sqlite3.Error):
            if not self._recover_one(owner_id):
                fence.add(owner_id)
        after = 0
        while after is not None:
            try:
                holds, after = self._bridge.holds_unrecorded(after)
            except BridgeFailure:
                fence.add(None)                               # the list itself is not known: retry it
                break
            for facts in holds:
                owner_id = facts['request_id']
                if self._commit(owner_id, facts) not in SETTLED:
                    fence.add(owner_id)
                else:
                    fence.discard(owner_id)
        with self._lock:
            self._fence = fence
            self._recovered = True
        self.verdicts()                                       # on recorded attempts, before any new ask
        self.repair()                                         # once in each start
        with self._lock:
            self._admission = self._enabled
        if fence:
            threading.Thread(target=self._settle_fence, name='relay-settle', daemon=True).start()
        threading.Thread(target=self._wake, name='relay-verdicts', daemon=True).start()
        return set(fence)

    def _until(self, step, transient):
        """Retry one start-up step while its failure is transient; admission stays closed meanwhile."""
        while True:
            try:
                return step()
            except transient:
                if not self._enabled:
                    raise
            time.sleep(CADENCE)

    def _unclaimed(self):
        """The first scan of protected requests: those still unclaimed in H."""
        with self._owner.lock:
            protected = _profile_ids(self._db)
        found = []
        for start in range(0, len(protected), PAGE):
            for owner_id in protected[start:start + PAGE]:
                with self._owner.lock:
                    if self._linked(owner_id)[0]['claim'] == 'unclaimed':
                        found.append(owner_id)
        return found

    def _settle_fence(self):
        """Retry every fenced request (and, if needed, the unrecorded list) until the bridge's answer is definite."""
        while True:
            with self._lock:
                pending = list(self._fence)
                if not self._enabled or not pending:
                    return
            for owner_id in pending:
                if owner_id is None:
                    settled = self._recover_unrecorded()
                else:
                    with self._lock:
                        live = owner_id in self._asks
                    settled = not live and self._recover_one(owner_id)
                if settled:
                    with self._lock:
                        self._fence.discard(owner_id)
            time.sleep(CADENCE)

    def _recover_unrecorded(self):
        after = 0
        while after is not None:
            try:
                holds, after = self._bridge.holds_unrecorded(after)
            except BridgeFailure:
                return False
            for facts in holds:
                if self._commit(facts['request_id'], facts) not in SETTLED:
                    with self._lock:
                        self._fence.add(facts['request_id'])
        return True

    def _recover_one(self, owner_id):
        try:
            state, facts = self._bridge.holds_lookup(owner_id)
        except BridgeFailure:
            return False
        if state == 'none':
            return True
        if state == 'pending':
            return False                                      # impossible after the clear: kept fenced
        return self._commit(owner_id, facts) in SETTLED

    # Verdicts ---------------------------------------------------------------------------------------------------
    def _now(self):
        at = getattr(self._receipt, 'at', None)
        return super()._now() if at is None else at           # the bridge's receipt time, inside a verdict only

    def _wake(self):
        """The verdict wake path: a pass every CADENCE while the relay is on, so a stored completion is never left
        waiting for a send."""
        while True:
            with self._lock:
                if not self._enabled:
                    return
            self.verdicts()
            time.sleep(CADENCE)

    def verdicts(self, *, bound=None):
        """One pass over the bridge's completions that have no verdict, in its order, one body per page (within a
        bound, from the check before copying). Each is decided by today's receipt rules and posted with nothing
        held. Returns the number of verdicts the bridge accepted."""
        end = None if bound is None else time.monotonic() + bound
        after, posted = 0, 0
        while after is not None and (end is None or time.monotonic() < end):
            with self._lock:
                if not self._enabled:
                    break
            try:
                found, after = self._bridge.receipts_pending(
                    after, timeout=None if end is None else max(0.0, end - time.monotonic()))
            except BridgeFailure:
                break                                         # the next pass reads again
            if found is not None:
                posted += self._verdict(found) is not None
        return posted

    def repair(self):
        """Once per start: every kept refused body is decided again by today's rules. An accepted witness repairs
        the refusal its page showed; a refusal again changes nothing. Returns the number repaired."""
        after, repaired = 0, 0
        while after is not None:
            with self._lock:
                if not self._enabled:
                    break
            try:
                found, after = self._bridge.receipts_refused(after)
            except BridgeFailure:
                break                                         # kept, and checked again at the next start
            if found is not None:
                repaired += self._verdict(found) is not None
        return repaired

    def _verdict(self, found):
        """first or collision as H's committed state reads back; refused only on two agreeing conflicting reads;
        anything else posts nothing and is tried at the next pass. A body from the refused page is repaired only
        to an accepted witness, echoing the refusal the page gave."""
        try:
            outcome, witness = self._decide(found)
        except FAILURES as error:
            code = getattr(error, 'code', '')
            if code not in REFUSAL_CODES:
                return None
            try:
                outcome, witness = self._decide(found)
            except FAILURES as again:
                if getattr(again, 'code', '') != code:
                    return None
                outcome, witness = 'refused', code
        repairs = None
        if 'refusal' in found:
            if outcome not in ('first', 'collision'):
                return None                                   # refused already: nothing to change
            repairs = dict(refusal=found['refusal'], refused_at=found['refused_at'])
        if outcome is None:
            return None
        sent = (found['request_id'], found['attempt_id'], found['key'], outcome, witness)
        with self._lock:
            if sent in self._conflicted:
                return None                                   # a conflict is permanent for those arguments
        try:
            return self._bridge.receipts_verdict(request_id=found['request_id'], attempt_id=found['attempt_id'],
                key=found['key'], outcome=outcome, witness=witness, repairs=repairs)
        except BridgeConflict:
            with self._lock:
                self._conflicted.add(sent)
        except BridgeFailure:
            pass
        return None

    def _decide(self, found):
        """Today's receipt path, with the bridge's stored entry facts as the live check and its receipt time as the
        terminal time; then which witness H holds for this body, read back."""
        facts, data = found['entry'], found['body']
        self._receipt.at = found['committed_at']
        try:
            self.event(facts, data, recheck=lambda: facts)
        finally:
            self._receipt.at = None
        with self._owner.lock:
            link, _, _, record, _ = self._linked(found['request_id'])
            witness, _ = self._event(_Enrollment.read(facts), data, link, record)
        for outcome in ('first', 'collision'):
            if witness is not None and record[outcome] == witness:
                return outcome, witness['fingerprint']
        return None, None

    def drain(self, timeout):
        """Close ask admission at once, let every outstanding ask resolve (bounded); then every lease still open is
        fenced (if answered) and closed, and this start is cleared."""
        end = time.monotonic() + timeout
        with self._lock:
            self._admission = False
            while (self._in_flight or any(ask.state == 'answered' for ask in self._asks.values())) \
                    and time.monotonic() < end:
                self._idle.wait(min(.1, max(0, end - time.monotonic())))
            outstanding = list(self._live)
        for ask in outstanding:                               # a drain cut short: fenced, then let go
            self._lease_bound(ask)
        try:
            self._bridge.offers_clear([self._bridge.start])
        except BridgeFailure:
            pass                                              # start-up clears it as an abandoned start
        super().stop()
        return not outstanding


class RelayClaudeService(ClaudeAttachmentService):
    """Today's service, with the bridge's word asked before any file is copied (Claude chats only)."""

    def _refuse_blocked_send(self, request_id, capability, body, destination_id):
        if super()._refuse_blocked_send(request_id, capability, body, destination_id):
            return True
        if not destination_id.startswith('c:'):
            return False
        current = self._current(destination_id)
        entry = current[2] if current is not None else None
        state = 'uncertain' if entry is None else self.adapter.check_before_copy(entry)
        if state == 'ready':
            return False
        with self.store._gate(), self.store._transaction(reclaim=True):
            row = self.requests._authorize(request_id, capability, body['revision'], body['fingerprint'])
            if row['stage'] != 'intent' or row['authorized_at'] is not None:
                conflict()
            self.store.db.execute("UPDATE attachment_requests SET cap_hash='',error=? WHERE id=?",
                                  (EARLIER_DELIVERY_UNRESOLVED.ljust(64), request_id))
        return True
