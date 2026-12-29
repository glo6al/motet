"""The host's client for the Claude file relay, to CONTRACT-duplum-relay-bridge-host v1 (dormant: nothing in the
product builds it). Every bridge call of the host goes through this one class.

Calls go through an injected transport, ``transport(operation, arguments, timeout) -> answer``, and every answer is
checked against the contract's closed shape before it is used. The two error kinds arrive as the answers
``{"error": "conflict"}`` and ``{"error": "unavailable"}`` (the shared fixture's form) and become BridgeConflict and
BridgeUnavailable; a transport failure, a timeout or a malformed answer is also "not known" (BridgeUnavailable).
A refusal is a result, never an error. Nothing here imports the bridge.
"""
import math
import uuid

DEFAULT_TIMEOUT = 5.0
MIN_TIMEOUT = 0.2
PAGE = 50
MAX_MS = 2 ** 53                 # a time is kept exactly as milliseconds in a float; anything larger is malformed
CHECK = {('ready', None), ('busy', 'hold'), ('busy', 'offer'), ('busy', 'unchecked'), ('uncertain', None),
         ('blocked', None), ('refused', 'scope_changed')}
PUT_REFUSALS = ('retired_start', 'expired', 'changed', 'not_protected', 'not_ready')
CONFLICT_CODES = ('protected_claude_conflict', 'mirror_conflict')     # the two the bridge accepts (B3)
REFUSAL_CODES = (*CONFLICT_CODES, 'claude_attachment_conflict')          # a verdict's, as the bridge's (C2a.2)
VERDICTS = ('first', 'collision', 'refused')
HOLD_KEYS = frozenset(('request_id', 'state', 'call_id', 'attempt_id', 'admission_digest', 'chat', 'enrollment', 'handed_out_at',
                       'released_at', 'recorded_at', 'host_recording', 'recording_code', 'offer', 'entry'))
OFFER_KEYS = frozenset(('request_id', 'start', 'chat', 'enrollment', 'grant', 'project', 'admission_digest',
                        'envelope_digest', 'created_ms', 'expires_ms'))
RECEIPT_KEYS = frozenset(('request_id', 'attempt_id', 'key', 'ordinal', 'chat', 'enrollment', 'entry', 'committed_at',
                          'body'))
ENTRY_KEYS = frozenset(('id', 'agent', 'project', 'grant_id', 'generation', 'client_id', 'last_seen', 'active',
                        'lifecycle_protocol', 'receipt_only'))


class BridgeFailure(Exception):
    """The bridge's answer is not usable as it stands."""


class BridgeUnavailable(BridgeFailure):
    """Transient, unknown or malformed: retry with back-off; never taken as success."""


class BridgeConflict(BridgeFailure):
    """The arguments do not match the stored facts: permanent for that call."""


def _bad(what):
    raise BridgeUnavailable(what)


def _id(value):
    try:
        if type(value) is str and str(uuid.UUID(value)) == value:
            return value
    except ValueError:
        pass
    _bad('identifier')


def _chat(value):
    if type(value) is not str or not value.startswith('c:'):
        _bad('chat')
    _id(value[2:])
    return value


def _digest(value):
    if type(value) is not str or len(value) != 64 or value.strip('0123456789abcdef'):
        _bad('digest')
    return value


def _time(value, *, none=False):
    if none and value is None:
        return value
    if type(value) not in (int, float) or not 0 <= value <= MAX_MS / 1000 or not math.isfinite(value):
        _bad('time')                  # compared before isfinite, so an oversized integer is never converted
    return value


def _pair(answer):
    """A (state, reason) pair from the check table; anything else (a list-valued reason included) is malformed."""
    pair = (answer['state'], answer['reason'])
    if not all(value is None or type(value) is str for value in pair) or pair not in CHECK:
        _bad('check')
    return pair


def _closed(answer, required, optional=()):
    if type(answer) is not dict or not set(required) <= set(answer) <= set(required) | set(optional):
        _bad('shape')
    return answer


def entry_facts(value):
    """Section 3: the entry projection, under 0.6.8's names."""
    entry = _closed(value, ENTRY_KEYS)
    for key in ('id', 'grant_id', 'generation', 'client_id'):
        _id(entry[key])
    _chat(entry['agent'])
    if (type(entry['project']) is not str or not entry['project'] or entry['active'] != 1
            or type(entry['active']) is not int or entry['lifecycle_protocol'] != 2
            or type(entry['lifecycle_protocol']) is not int or entry['receipt_only'] is not False):
        _bad('entry')
    _time(entry['last_seen'])
    return entry


def offer_facts(value):
    offer = _closed(value, OFFER_KEYS)
    for key in ('request_id', 'start', 'enrollment', 'grant'):
        _id(offer[key])
    _chat(offer['chat'])
    _digest(offer['admission_digest'])
    _digest(offer['envelope_digest'])
    for key in ('created_ms', 'expires_ms'):
        if type(offer[key]) is not int or not 0 <= offer[key] <= MAX_MS:
            _bad('offer time')
    if offer['expires_ms'] != offer['created_ms'] + 900000:
        _bad('offer expiry')
    return offer


def hold(value, request_id=None):
    """Section 1, the hold in any state; a compact hold omits offer and entry."""
    if type(value) is not dict or value.get('state') not in ('handed_out', 'released', 'compact'):
        _bad('hold')
    compact = value['state'] == 'compact'
    _closed(value, HOLD_KEYS - ({'offer', 'entry'} if compact else set()))
    for key in ('request_id', 'call_id', 'attempt_id', 'enrollment'):
        _id(value[key])
    if request_id is not None and value['request_id'] != request_id:
        _bad('hold')
    _digest(value['admission_digest'])
    _chat(value['chat'])
    _time(value['handed_out_at'])
    _time(value['released_at'], none=True)
    _time(value['recorded_at'], none=True)
    if value['host_recording'] not in ('awaiting', 'recorded', 'refused') or (
            (value['host_recording'] == 'refused') != (value['recording_code'] in CONFLICT_CODES)
            or value['host_recording'] != 'refused' and value['recording_code'] is not None):
        _bad('recording')
    if not compact:
        offer_facts(value['offer'])
        entry_facts(value['entry'])
        if (value['offer']['admission_digest'] != value['admission_digest'] or value['entry']['agent'] != value['chat']
                or value['offer']['request_id'] != value['request_id']):
            _bad('hold')
    return value


def receipt(value, *, refused=False):
    """Section 1, a stored completion: one per page, its entry facts in section 3's projection. On the refused page
    it also carries the refusal it holds (v1.2), which a repair echoes unchanged."""
    r = _closed(value, RECEIPT_KEYS | ({'refusal', 'refused_at'} if refused else set()))
    if refused and (r['refusal'] not in REFUSAL_CODES or type(r['refusal']) is not str):
        _bad('refusal')
    if refused:
        _time(r['refused_at'])
    for key in ('request_id', 'attempt_id', 'enrollment'):
        _id(r[key])
    _digest(r['key'])
    _chat(r['chat'])
    entry_facts(r['entry'])
    _time(r['committed_at'])
    if (type(r['ordinal']) is not int or not 0 <= r['ordinal'] <= MAX_MS or type(r['body']) is not dict
            or (r['entry']['agent'], r['entry']['id']) != (r['chat'], r['enrollment'])
            or (r['body'].get('request_id'), r['body'].get('attempt_id')) != (r['request_id'], r['attempt_id'])):
        _bad('receipt')
    return r


class BridgeClient:
    def __init__(self, transport, start):
        if not callable(transport):
            raise TypeError('transport')
        self._transport = transport
        self.start = _id(start)

    def _call(self, operation, arguments, timeout):
        timeout = DEFAULT_TIMEOUT if timeout is None else max(MIN_TIMEOUT, min(DEFAULT_TIMEOUT, timeout))
        try:
            answer = self._transport(operation, arguments, timeout)
        except Exception as error:     # any transport error, a timeout or a raised conflict included, is "not known":
            raise BridgeUnavailable(type(error).__name__) from None      # only the wire object is a conflict
        if answer == {'error': 'conflict'}:
            raise BridgeConflict(operation)
        if answer == {'error': 'unavailable'}:
            raise BridgeUnavailable(operation)
        return answer

    def starts_register(self, port, key, *, timeout=None):
        answer = self._call('starts.register', dict(start=self.start, port=port, key=key), timeout)
        if answer == {'state': 'registered'}:
            return 'registered'
        if answer == {'state': 'refused', 'reason': 'retired_start'}:
            return 'refused'
        _bad('register')

    def offers_check(self, chat, enrollment, grant, project, *, timeout=None):
        answer = _closed(self._call('offers.check', dict(chat=chat, enrollment=enrollment, grant=grant,
                                                         project=project), timeout), ('state', 'reason'))
        return _pair(answer)

    def offers_put(self, *, request_id, chat, enrollment, grant, project, admission_digest, envelope_digest,
                   created_ms, expires_ms, timeout=None):
        answer = self._call('offers.put', dict(
            request_id=request_id, start=self.start, chat=chat, enrollment=enrollment, grant=grant, project=project,
            admission_digest=admission_digest, envelope_digest=envelope_digest, created_ms=created_ms,
            expires_ms=expires_ms), timeout)
        if answer in ({'state': 'accepted'}, {'state': 'replayed'}):
            return answer['state'], None
        if type(answer) is dict and answer.get('state') == 'handed_out' and set(answer) == {'state', 'hold'}:
            return 'handed_out', hold(answer['hold'], request_id)
        if type(answer) is dict and answer.get('state') == 'refused' and answer.get('reason') in PUT_REFUSALS:
            if answer['reason'] == 'not_ready':
                _closed(answer, ('state', 'reason', 'check'))
                if _pair(_closed(answer['check'], ('state', 'reason')))[0] == 'ready':
                    _bad('put')
            else:
                _closed(answer, ('state', 'reason'))
            return 'refused', answer['reason']
        _bad('put')

    def offers_clear(self, starts, *, timeout=None):
        """At start-up: every earlier start of this host. At the end of the drain: this start."""
        if type(starts) is not list or not starts:
            raise ValueError('starts')
        answer = _closed(self._call('offers.clear', dict(starts=[_id(s) for s in starts]), timeout),
                         ('state', 'offers', 'asks', 'retired'))
        if answer['state'] != 'cleared' or any(type(answer[k]) is not int or answer[k] < 0
                                               for k in ('offers', 'asks', 'retired')):
            _bad('clear')
        return answer

    def holds_lookup(self, request_id, call_id=None, *, timeout=None):
        """('pending' | 'none', None), or (state, hold) for a hold in any state."""
        answer = self._call('holds.lookup', dict(request_id=request_id, call_id=call_id), timeout)
        if answer in ({'state': 'pending'}, {'state': 'none'}):
            return answer['state'], None
        held = hold(answer, request_id)
        return held['state'], held

    def holds_unrecorded(self, after=0, *, limit=PAGE, timeout=None):
        answer = _closed(self._call('holds.unrecorded', dict(after=after, limit=limit), timeout), ('holds', 'next'))
        if (type(answer['holds']) is not list or len(answer['holds']) > limit
                or answer['next'] is not None and (type(answer['next']) is not int or answer['next'] <= after)):
            _bad('page')
        return [hold(item) for item in answer['holds']], answer['next']

    def receipts_pending(self, after=0, *, timeout=None):
        """('receipt' or None, next): completions without a verdict, one per page, in the bridge's order."""
        return self._receipts('receipts.pending', dict(after=after), after, timeout, False)

    def receipts_refused(self, after=0, enrollment=None, *, timeout=None):
        """Completions whose latest verdict is refused and whose body is kept (repair)."""
        return self._receipts('receipts.refused', dict(after=after, enrollment=enrollment), after, timeout, True)

    def _receipts(self, operation, arguments, after, timeout, refused):
        if type(after) is not int or after < 0:
            raise ValueError('after')
        answer = _closed(self._call(operation, arguments, timeout), ('receipt', 'next'))
        if (answer['next'] is not None and (type(answer['next']) is not int or answer['next'] <= after)
                or (answer['receipt'] is None) != (answer['next'] is None)):
            _bad('receipts')
        return None if answer['receipt'] is None else receipt(answer['receipt'], refused=refused), answer['next']

    def receipts_verdict(self, *, request_id, attempt_id, key, outcome, witness, repairs=None, timeout=None):
        if outcome not in VERDICTS or (witness in REFUSAL_CODES) != (outcome == 'refused'):
            raise ValueError('verdict')
        answer = self._call('receipts.verdict', dict(request_id=request_id, attempt_id=attempt_id, key=key,
                                                     outcome=outcome, witness=witness, repairs=repairs), timeout)
        if answer != {'state': outcome}:
            _bad('verdict')
        return outcome

    def holds_recorded(self, *, request_id, call_id, attempt_id, admission_digest, outcome='recorded', code=None,
                       timeout=None):
        if outcome not in ('recorded', 'refused') or (outcome == 'refused') != (code in CONFLICT_CODES):
            raise ValueError('outcome')
        answer = self._call('holds.recorded', dict(request_id=request_id, call_id=call_id, attempt_id=attempt_id,
                                                   admission_digest=admission_digest, outcome=outcome, code=code),
                            timeout)
        if answer != ({'state': 'recorded'} if outcome == 'recorded' else {'state': 'refused', 'code': code}):
            _bad('recorded')
        return outcome
