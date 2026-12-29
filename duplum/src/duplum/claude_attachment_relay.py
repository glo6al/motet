"""Dormant Claude attachment handout, for explicit fixture composition only."""
from contextlib import contextmanager
from dataclasses import asdict, dataclass
import json
import math
import sqlite3
import time
from uuid import uuid4

from duplum import claude_delivery
from duplum.claude_attachment_callback import CALLBACK_BYTES, CallbackUnavailable
from duplum.claude_attachment_records import RelayRecords, RelayUnavailable, encode
from duplum.delivery_records import DeliveryRecords
from duplum.peer_bridge import transaction
from duplum.storage import StorageOperations


OFFER_LIFE, POLL_WINDOW, CALLBACK_BACKOFF = 900, 28, 10
PENDING_BODY_BYTES = 262144
CHAT_BODIES, CHAT_BYTES, TOTAL_BYTES = 4, 524288, 33554432
CONFLICT_CODES = frozenset({'protected_claude_conflict', 'mirror_conflict'})
REFUSAL_CODES = CONFLICT_CODES | {'claude_attachment_conflict'}
REFUSED_KEYS, OWNER_PAGE_BYTES = 8, 278528
EVENT_FIELDS = frozenset({'generation', 'client_id', 'native_id', 'request_id', 'attempt_id', 'kind'})
EVENT_EXTRAS = {
    'submitted': (), 'started': ('turn_id',), 'unknown': (), 'dropped': (),
    'completed': ('turn_id', 'outcome', 'answer', 'event_id', 'occurred_at'),
}


class RelayConflict(ValueError):
    def __init__(self):
        super().__init__('This Claude attachment request does not match.')


class ReceiptRejected(ValueError):
    def __init__(self, status=409, code='receipt_rejected'):
        self.status, self.code = status, code
        super().__init__(code)


class ReceiptDeferred(RelayUnavailable):
    status = 503


def _time(value):
    return type(value) in (int, float) and 0 <= value <= 2**53 / 1000 and math.isfinite(value)


def _digest(value):
    return type(value) is str and len(value) == 64 and all(c in '0123456789abcdef' for c in value)


def _ids(*values):
    return all(claude_delivery.ident(value) for value in values)


def _chat(value):
    return isinstance(value, str) and value.startswith('c:') and _ids(value[2:])


def _text(value, limit, *, empty=False):
    return (type(value) is str and (empty or bool(value)) and len(value) <= limit
            and '\x00' not in value and len(value.encode('utf-8')) <= 4 * limit)


def _receipt(data):
    kind = data.get('kind')
    if (type(kind) is not str or kind not in EVENT_EXTRAS
            or set(data) != EVENT_FIELDS.union(EVENT_EXTRAS[kind])
            or not _ids(*(data[field] for field in ('request_id', 'attempt_id', 'native_id', 'generation', 'client_id')))):
        raise ReceiptRejected()
    try:
        if kind in ('started', 'completed') and (
                not _text(data['turn_id'], 128) or any(ord(char) < 32 for char in data['turn_id'])):
            raise ReceiptRejected()
        if kind == 'completed':
            occurred, outcome, answer = data['occurred_at'], data['outcome'], data['answer']
            if (not _ids(data['event_id']) or type(occurred) is not int or not 0 <= occurred < 2**53
                    or outcome not in ('answered', 'unusable', 'aborted', 'withheld')
                    or not _text(answer, 16000, empty=True) or (outcome != 'answered' and answer)):
                raise ReceiptRejected()
    except UnicodeError:
        raise ReceiptRejected() from None
    return {field: value for field, value in data.items() if field not in ('generation', 'client_id')}


@dataclass(frozen=True)
class Offer:
    owner: str
    start: str
    request_id: str
    chat: str
    enrollment: str
    grant: str
    project: str
    admission_digest: str
    envelope_digest: str
    created_at: float

    @property
    def expires_at(self):
        return int((self.created_at + OFFER_LIFE) * 1000) / 1000

    def valid(self):
        return (_ids(self.owner, self.start, self.request_id, self.enrollment, self.grant)
                and _chat(self.chat) and claude_delivery.project_text(self.project)
                and _digest(self.admission_digest) and _digest(self.envelope_digest) and _time(self.created_at))


@dataclass(frozen=True)
class Enrollment:
    chat: str
    enrollment: str
    grant: str
    project: str
    generation: str
    client: str
    last_seen: float
    lifecycle: int = 2
    receipt_only: bool = False

    def binding(self):
        return self.chat, self.enrollment, self.grant, self.project, self.generation, self.client


@dataclass(frozen=True)
class Poll:
    generation: str
    client: str
    native_id: str
    accept: bool
    cwd: str = None


def _unique(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError('Repeated callback field.')
    return fields


def _claim(raw, offer, entry):
    if type(raw) is not bytes or not 0 < len(raw) <= CALLBACK_BYTES:
        return None, None
    try:
        answer = json.loads(raw.decode('utf-8'), object_pairs_hook=_unique)
        if type(answer) is not dict or set(answer) != {
                'request_id', 'attempt_id', 'native_id', 'generation', 'envelope',
                'expires_at', 'lifecycle_protocol', 'proof_expires_at'}:
            return None, None
        expiry = answer.pop('proof_expires_at')
        envelope = answer['envelope']
        if (not _time(expiry) or not _ids(answer['attempt_id']) or not _time(answer['expires_at'])
                or type(answer['lifecycle_protocol']) is not int
                or (answer['request_id'], answer['native_id'], answer['generation'],
                    answer['expires_at'], answer['lifecycle_protocol'])
                != (offer.request_id, entry.chat[2:], entry.generation, offer.expires_at, 2)
                or type(envelope) is not str or not 0 < len(envelope) <= 4000 or '\x00' in envelope
                or claude_delivery.digest(envelope) != offer.envelope_digest):
            return None, None
        return answer, expiry
    except (ValueError, UnicodeError, RecursionError):
        return None, None


class Relay:
    """Authentication and queue checks are D-local, under its writer.

    The detached callback transport is bound to this offer's owner/start. It
    receives the absolute cutoff and must not call back into a host DB lock.
    """

    def __init__(self, db, lock, authenticate, ordinary_blocked, callback, *,
                 clock=time.time, monotonic=time.monotonic):
        self.db, self.lock = db, lock
        self.records = RelayRecords(db)
        self.authenticate, self.ordinary_blocked, self.callback = authenticate, ordinary_blocked, callback
        self.clock, self.monotonic = clock, monotonic
        self.calls = {}   # exact in-process asks for a nonblocking recovery read

    @contextmanager
    def _writer(self, *, create=False):
        try:
            with transaction(self.db, self.lock):
                self.records.schema(create=create)
                StorageOperations(self.db).secure_delete_on()
                yield
        except (sqlite3.Error, json.JSONDecodeError):
            raise RelayUnavailable() from None

    def initialize(self):
        with self._writer(create=True):
            self.records.upkeep(self.clock())

    def upkeep(self):
        with self._writer():
            now = self.clock()
            self.records.upkeep(now)
            self.records.compact(now)

    def _protected(self, request_id):
        return DeliveryRecords._borrowed(self.db).foreign_class(request_id) == 'attachment'

    def _check(self, chat):
        result = self.records.file_gate(chat)
        if result != 'ready':
            return result
        offer, _ = self.records.offer('chat', chat)
        if offer and Offer(**offer).expires_at > self.clock():
            return 'busy'
        return 'uncertain' if self.ordinary_blocked(chat) else 'ready'

    def check(self, chat):
        if not _chat(chat):
            raise RelayConflict()
        with self._writer():
            return self._check(chat)

    def put(self, offer):
        if type(offer) is not Offer or not offer.valid():
            raise RelayConflict()
        facts = asdict(offer)
        with self._writer():
            now = self.clock()
            self.records.upkeep(now)
            if not self._protected(offer.request_id):
                raise RelayConflict()
            hold = self.records.hold(offer.request_id)
            if hold:
                saved = hold['facts']
                if (saved.get('offer') == facts
                        or saved.get('offer_fingerprint') == claude_delivery.digest(encode(facts))):
                    return 'handed_out'
                raise RelayConflict()
            if not offer.created_at <= now < offer.expires_at or self.records.retired(offer.owner, offer.start):
                raise RelayConflict()
            old, _ = self.records.offer('request', offer.request_id)
            if old == facts:
                return 'offered'
            if old or self._check(offer.chat) != 'ready':
                raise RelayConflict()
            self.records.insert_offer(facts, offer.expires_at)
            return 'offered'

    def clear(self, owner, *starts):
        if not _ids(owner, *starts):
            raise RelayConflict()
        with self._writer():
            self.records.clear(owner, starts, self.clock())

    def _entry(self, token, poll, now):
        entry = self.authenticate(token)
        if (type(entry) is Enrollment and entry.lifecycle == 2 and entry.receipt_only is False
                and _chat(entry.chat) and _ids(entry.enrollment, entry.grant, entry.generation, entry.client)
                and _time(entry.last_seen) and now - claude_delivery.LEASE < entry.last_seen <= now
                and (entry.generation, entry.client, entry.chat[2:]) == (poll.generation, poll.client, poll.native_id)
                and (poll.cwd is None or poll.cwd == entry.project)):
            return entry
        return None

    def _prepare(self, call_id, token, poll, cutoff, elapsed):
        with self._writer():
            now = self.clock()
            self.records.upkeep(now)
            entry = self._entry(token, poll, now)
            if entry is None or now >= cutoff or self.monotonic() >= elapsed or self.ordinary_blocked(entry.chat):
                return None
            facts, retry_at = self.records.offer('chat', entry.chat)
            if facts is None or retry_at > now or self.records.file_gate(entry.chat) != 'ready':
                return None
            offer = Offer(**facts)
            if (entry.binding()[:4] != (offer.chat, offer.enrollment, offer.grant, offer.project)
                    or not self._protected(offer.request_id) or self.records.hold(offer.request_id)):
                return None
            count, local, total = self.records.budgets(entry.chat)
            if count >= CHAT_BODIES or local + PENDING_BODY_BYTES > CHAT_BYTES or total + PENDING_BODY_BYTES > TOTAL_BYTES:
                return None
            self.records.ask(call_id, offer.request_id, offer.chat, cutoff, asdict(entry))
            return offer, entry

    def _decide(self, call_id, token, poll, offer, entry, cutoff, elapsed, claim, expiry, backoff):
        with self._writer():
            stored = self.records.live(call_id, offer.request_id)
            if stored is None:
                return False  # A committed clear, timeout or handout already consumed the ask.
            if stored != (cutoff, encode(asdict(entry))):
                raise RelayUnavailable()
            current = self._entry(token, poll, self.clock()) if claim is not None else None
            facts, _ = self.records.offer('request', offer.request_id)
            eligible = (current is not None and current.binding() == entry.binding()
                        and facts == asdict(offer) and self._protected(offer.request_id)
                        and not self.records.hold(offer.request_id)
                        and self.records.file_gate(offer.chat) == 'ready'
                        and not self.ordinary_blocked(offer.chat))
            now = self.clock()
            if (eligible and now < min(cutoff, offer.expires_at) and self.monotonic() < elapsed
                    and now <= expiry and now - claude_delivery.LEASE < entry.last_seen <= now
                    and now - claude_delivery.LEASE < current.last_seen <= now):
                self.records.handout(offer, call_id, claim['attempt_id'],
                                     {'offer': facts, 'entry': asdict(entry)}, now)
                return True
            self.records.refuse(call_id, offer.request_id, now + CALLBACK_BACKOFF if backoff else None)
            return False

    def poll(self, received_at, token, poll, ordinary_result):
        if ordinary_result.get('claim') is not None or poll.accept is not True:
            return ordinary_result
        if not _time(received_at) or received_at > self.clock():
            raise RelayConflict()
        cutoff = received_at + POLL_WINDOW
        elapsed = self.monotonic() + cutoff - self.clock()
        call_id = str(uuid4())
        prepared = self._prepare(call_id, token, poll, cutoff, elapsed)
        if prepared is None:
            return ordinary_result
        offer, entry = prepared
        self.calls[call_id] = offer.request_id
        try:
            backoff = False
            try:
                raw = self.callback(offer, call_id, entry, cutoff)
            except (CallbackUnavailable, OSError):
                raw, backoff = None, True
            except Exception:
                self._decide(call_id, token, poll, offer, entry, cutoff, elapsed, None, None, False)
                raise RelayUnavailable() from None
            claim, expiry = _claim(raw, offer, entry)
            if self._decide(call_id, token, poll, offer, entry, cutoff, elapsed, claim, expiry, backoff):
                return dict(ordinary_result, claim=claim)
            return ordinary_result
        finally:
            self.calls.pop(call_id, None)

    def lookup(self, request_id):
        if not _ids(request_id):
            raise RelayConflict()
        if not self.lock.acquire(blocking=False):
            if request_id in tuple(self.calls.values()):
                return {'state': 'pending'}
            raise RelayUnavailable()
        try:
            with self._writer():
                hold = self.records.hold(request_id)
                if hold:
                    return hold
                self.records.upkeep(self.clock())
                state = 'pending' if self.records.pending(request_id) else 'none'
                return {'state': state}
        finally:
            self.lock.release()

    def recorded(self, owner, request_id, call_id, attempt_id, admission_digest, outcome='recorded', code=None):
        if (not _ids(owner, request_id, call_id, attempt_id) or not _digest(admission_digest)
                or outcome not in ('recorded', 'refused')
                or (code is not None if outcome == 'recorded' else type(code) is not str or code not in CONFLICT_CODES)):
            raise RelayConflict()
        with self._writer():
            hold = self.records.hold(request_id)
            fields = ('owner', 'call_id', 'attempt_id', 'admission_digest')
            if not hold or tuple(hold[key] for key in fields) != (owner, call_id, attempt_id, admission_digest):
                raise RelayConflict()
            if hold['host_recording'] == outcome:
                if hold['recording_code'] != code:
                    raise RelayConflict()
                return outcome
            if hold['host_recording'] == 'recorded':
                raise RelayConflict()
            self.records.recorded(request_id, outcome, code, self.clock())
            return outcome

    def unrecorded(self, owner, after=0):
        """A metadata page for recovery of exact existing host claims."""
        if not _ids(owner) or type(after) is not int or not 0 <= after < 2**63:
            raise RelayConflict()
        with self._writer():
            rows = self.records.unrecorded(owner, after)
            return [self.records.hold(request_id) for _, request_id in rows[:64]], (
                rows[63][0] if len(rows) > 64 else None)

    def event(self, token, data):
        """Submit a protected event, or return None for an ordinary request."""
        try:
            with self._writer():
                entry = self.authenticate(token)
                if type(entry) is not Enrollment:
                    raise ReceiptRejected(403, 'forbidden')
                if type(data) is not dict or not _ids(data.get('request_id')):
                    raise ReceiptRejected()
                request_id = data['request_id']
                hold = self.records.hold(request_id)
                if hold is None:
                    if self._protected(request_id):
                        raise ReceiptRejected()
                    return None
                payload = _receipt(data)
                original = hold['facts']['entry']
                if (entry.binding()[:4] != tuple(original[field] for field in ('chat', 'enrollment', 'grant', 'project'))
                        or (data['native_id'], data['attempt_id']) != (entry.chat[2:], hold['attempt_id'])):
                    raise ReceiptRejected()
                ack = {'request_id': request_id, 'state': 'unknown', 'turn_id': ''}
                completed = payload['kind'] == 'completed'
                key = claude_delivery.digest(encode(payload)) if completed else None
                if completed and self.records.replay(request_id, key):
                    return ack
                now = self.clock()
                if (type(entry.lifecycle) is not int or entry.lifecycle != 2
                        or not _time(entry.last_seen) or not now - claude_delivery.LEASE < entry.last_seen <= now
                        or (data['generation'], data['client_id']) != (entry.generation, entry.client)):
                    raise ReceiptRejected()
                if completed:
                    self._store_completion(hold, key, entry, data, now)
                return ack
        except RelayUnavailable:
            raise ReceiptDeferred() from None

    def _store_completion(self, hold, key, entry, event, now):
        accepted, pending, refused, first = self.records.tally(hold['request_id'])
        if accepted >= 2 or refused >= REFUSED_KEYS:
            raise ReceiptRejected()
        # Each undecided body may need a refused replay key.
        if accepted + pending >= (2 if first else 3) or refused + pending >= REFUSED_KEYS:
            raise ReceiptDeferred()
        body = encode({'entry': asdict(entry), 'event': event}).encode('ascii')
        if len(body) > PENDING_BODY_BYTES:
            raise ReceiptRejected()
        count, local, total = self.records.budgets(hold['chat'])
        reserve = hold['reserved_bytes']
        adjustment = len(body) - reserve
        if ((not reserve and count >= CHAT_BODIES)
                or local + adjustment > CHAT_BYTES or total + adjustment > TOTAL_BYTES):
            raise ReceiptDeferred()
        self.records.store_receipt(hold, key, body, now)

    def receipts(self, owner, after=0, *, refused=False, enrollment=None):
        """Read one stored body for the authenticated owner, in commit order."""
        if (not _ids(owner) or type(after) is not int or not 0 <= after < 2**63
                or type(refused) is not bool or (enrollment is not None and not _ids(enrollment))):
            raise RelayConflict()
        with self._writer():
            row, cursor = self.records.receipt_page(owner, after, refused, enrollment)
            page = [dict(row, body=json.loads(row['body']))] if row else []
            if len(encode((page, cursor)).encode('ascii')) > OWNER_PAGE_BYTES:
                raise RelayUnavailable()
            return page, cursor

    def verdict(self, owner, request_id, attempt_id, key, outcome, witness):
        if (not _ids(owner, request_id, attempt_id) or not _digest(key)
                or outcome not in ('first', 'collision', 'refused')
                or (not _digest(witness) if outcome != 'refused'
                    else type(witness) is not str or witness not in REFUSAL_CODES)):
            raise RelayConflict()
        with self._writer():
            hold = self.records.hold(request_id)
            if (not hold or (hold['owner'], hold['attempt_id'], hold['host_recording'])
                    != (owner, attempt_id, 'recorded')):
                raise RelayConflict()
            receipt = self.records.replay(request_id, key)
            if receipt is None:
                raise RelayConflict()
            previous = receipt['verdict']
            if previous == outcome and receipt['witness'] == witness:
                return outcome
            if outcome == 'refused' and receipt['refusal'] == witness:
                return outcome
            if (previous in ('first', 'collision') or not receipt['body_kept']
                    or (outcome == 'refused' and previous is not None)
                    or self.records.earlier_pending(request_id, receipt['ordinal'])):
                raise RelayConflict()
            accepted, _, refused, first = self.records.tally(request_id)
            if ((outcome == 'first' and accepted)
                    or (outcome == 'collision' and (not first or accepted >= 2))
                    or (outcome == 'refused' and refused >= REFUSED_KEYS)):
                raise RelayConflict()
            self.records.decide_receipt(request_id, key, outcome, witness, self.clock())
            return outcome

    def ordinary_blocked_by_attachment(self, chat):
        if not _chat(chat):
            raise RelayConflict()
        with self._writer():
            return self.records.ordinary_busy(chat)

    def move_check(self, chat, enrollment, from_project, to_project):
        if (not _chat(chat) or not _ids(enrollment)
                or not all(claude_delivery.project_text(p) for p in (from_project, to_project))):
            raise RelayConflict()
        with self._writer():
            return from_project == to_project or not self.records.move_blocked(chat)

    def status(self, chat):
        if not _chat(chat):
            raise RelayConflict()
        with self._writer():
            state = self._check(chat)
            message = None
            if state == 'blocked':
                message = 'unknown, delivery unconfirmed'
            elif self.records.unchecked(chat):
                message = 'Finished. Motet has not read the reply yet.'
            return {'state': state, 'message': message}

    def remove_refused(self, owner, enrollment):
        if not _ids(owner, enrollment):
            raise RelayConflict()
        with self._writer():
            return self.records.remove_refused(owner, enrollment)

    def prune(self, owner, request_id, *, retention_confirmed=False):
        if not _ids(owner, request_id) or retention_confirmed is not True:
            raise RelayConflict()
        with self._writer():
            return self.records.prune(owner, request_id)

    def disk_copy_check(self):
        with self._writer():
            return self.records.disk_copy_allowed()
