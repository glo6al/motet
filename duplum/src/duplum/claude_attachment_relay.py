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


OFFER_LIFE, POLL_WINDOW, CALLBACK_BACKOFF = 900, 28, 10
PENDING_BODY_BYTES = 262144
CHAT_BODIES, CHAT_BYTES, TOTAL_BYTES = 4, 524288, 33554432
CONFLICT_CODES = frozenset({'protected_claude_conflict', 'mirror_conflict'})


class RelayConflict(ValueError):
    def __init__(self):
        super().__init__('This Claude attachment request does not match.')


def _time(value):
    return type(value) in (int, float) and 0 <= value <= 2**53 / 1000 and math.isfinite(value)


def _digest(value):
    return type(value) is str and len(value) == 64 and all(c in '0123456789abcdef' for c in value)


def _ids(*values):
    return all(claude_delivery.ident(value) for value in values)


def _chat(value):
    return isinstance(value, str) and value.startswith('c:') and _ids(value[2:])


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
                yield
        except (sqlite3.Error, json.JSONDecodeError):
            raise RelayUnavailable() from None

    def initialize(self):
        with self._writer(create=True):
            self.records.upkeep(self.clock())

    def upkeep(self):
        with self._writer():
            self.records.upkeep(self.clock())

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
                if hold['facts']['offer'] == facts:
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
