"""The host's client for the bridge's Claude file relay operations (dormant: nothing in the product builds it).

Every call goes through an injected transport, ``transport(operation, payload, timeout) -> payload``, and every
answer is checked against a closed shape before it is used. Nothing here imports the bridge, so no product path can
reach it through this module. A call that fails, times out or answers in an unexpected shape raises BridgeFailure:
the caller treats that as "not known", never as success.
"""
import math
import uuid

DEFAULT_TIMEOUT = 5.0
MIN_TIMEOUT = 0.2
PAGE = 50
CHECK_STATES = ('ready', 'busy', 'uncertain', 'blocked')
BUSY_REASONS = ('hold', 'offer', 'unchecked')
PUT_RESULTS = ('accepted', 'replayed', 'hold', 'refused')
LOOKUP_STATES = ('none', 'pending', 'handed_out', 'released', 'compact')
RECORDINGS = ('awaiting', 'recorded', 'refused')
FACT_KEYS = frozenset(('owner_request_id', 'call_id', 'attempt_id', 'admission_digest', 'envelope_digest',
                       'entry', 'expires_ms', 'handed_out_ms'))
ENTRY_KEYS = frozenset(('id', 'grant_id', 'agent', 'project', 'generation', 'client_id', 'lifecycle_protocol',
                        'active', 'last_seen'))


class BridgeFailure(Exception):
    """The bridge's answer is not known: it failed, timed out or did not have the agreed shape."""


def _uuid(value):
    try:
        if type(value) is str and str(uuid.UUID(value)) == value:
            return value
    except ValueError:
        pass
    raise BridgeFailure('identifier')


def _text(value, limit=4096):
    if type(value) is not str or not value or len(value) > limit or '\0' in value:
        raise BridgeFailure('text')
    return value


def _ms(value):
    if type(value) is not int or not 0 <= value <= 2**53 - 1:
        raise BridgeFailure('time')
    return value


def _closed(answer, required, optional=()):
    if type(answer) is not dict or not set(required) <= set(answer) <= set(required) | set(optional):
        raise BridgeFailure('shape')
    return answer


def handout_facts(value):
    """The facts the bridge recorded at a handout, checked before the host writes anything from them."""
    _closed(value, FACT_KEYS)
    for key in ('owner_request_id', 'call_id', 'attempt_id'):
        _uuid(value[key])
    for key in ('admission_digest', 'envelope_digest'):
        if type(value[key]) is not str or len(value[key]) != 64 or value[key].strip('0123456789abcdef'):
            raise BridgeFailure('digest')
    entry = _closed(value['entry'], ENTRY_KEYS)
    for key in ('id', 'grant_id', 'generation', 'client_id'):
        _uuid(entry[key])
    _text(entry['agent'], 64)
    _text(entry['project'])
    if entry['lifecycle_protocol'] != 2 or type(entry['lifecycle_protocol']) is not int or entry['active'] != 1:
        raise BridgeFailure('entry')
    if type(entry['last_seen']) not in (int, float) or not math.isfinite(entry['last_seen']):
        raise BridgeFailure('entry')
    _ms(value['expires_ms'])
    _ms(value['handed_out_ms'])
    return value


class BridgeClient:
    def __init__(self, transport, host_owner, host_start):
        if not callable(transport):
            raise TypeError('transport')
        self._transport = transport
        self.host_owner = _uuid(host_owner)
        self.host_start = _uuid(host_start)

    def _call(self, operation, payload, timeout):
        timeout = DEFAULT_TIMEOUT if timeout is None else max(MIN_TIMEOUT, min(DEFAULT_TIMEOUT, timeout))
        try:
            return self._transport(operation, payload, timeout)
        except BridgeFailure:
            raise
        except Exception as error:     # any transport error, a timeout included, is "not known"
            raise BridgeFailure(type(error).__name__) from None

    def offers_check(self, chat, enrollment, grant, project, *, timeout=None):
        answer = _closed(self._call('offers.check', dict(chat=chat, enrollment=enrollment, grant=grant,
                                                         project=project), timeout), ('state',), ('reason',))
        if answer['state'] not in CHECK_STATES:
            raise BridgeFailure('state')
        if (answer['state'] == 'busy') != (answer.get('reason') in BUSY_REASONS):
            raise BridgeFailure('reason')
        return answer['state'], answer.get('reason')

    def offers_put(self, *, owner_request_id, chat, enrollment, grant, project, admission_digest, envelope_digest,
                   created_ms, expires_ms, timeout=None):
        answer = _closed(self._call('offers.put', dict(
            owner_request_id=owner_request_id, chat=chat, enrollment=enrollment, grant=grant, project=project,
            admission_digest=admission_digest, envelope_digest=envelope_digest, created_ms=created_ms,
            expires_ms=expires_ms, host_owner=self.host_owner, host_start=self.host_start), timeout),
            ('result',), ('code',))
        if answer['result'] not in PUT_RESULTS:
            raise BridgeFailure('result')
        return answer['result']

    def offers_clear(self, starts, *, timeout=None):
        """Clear this host's offers of the named starts: its earlier, abandoned starts at start-up, or its own
        retiring start at the end of a drain."""
        starts = [_uuid(start) for start in starts]
        answer = _closed(self._call('offers.clear', dict(host_owner=self.host_owner, starts=starts), timeout),
                         ('cleared',))
        if type(answer['cleared']) is not int or answer['cleared'] < 0:
            raise BridgeFailure('cleared')
        return answer['cleared']

    def holds_lookup(self, owner_request_id, *, timeout=None):
        answer = _closed(self._call('holds.lookup', dict(owner_request_id=owner_request_id), timeout),
                         ('state',), ('facts', 'recording'))
        state = answer['state']
        if state not in LOOKUP_STATES:
            raise BridgeFailure('state')
        if state in ('none', 'pending'):
            if set(answer) != {'state'}:
                raise BridgeFailure('shape')
            return state, None, None
        if answer.get('recording') not in RECORDINGS or (state == 'compact') != ('facts' not in answer):
            raise BridgeFailure('shape')
        facts = None if state == 'compact' else handout_facts(answer['facts'])
        if facts is not None and facts['owner_request_id'] != owner_request_id:
            raise BridgeFailure('owner')
        return state, facts, answer['recording']

    def holds_unrecorded(self, after='', *, limit=PAGE, timeout=None):
        answer = _closed(self._call('holds.unrecorded', dict(after=after, limit=limit), timeout), ('items', 'next'))
        items = answer['items']
        if type(items) is not list or len(items) > limit or answer['next'] not in (None, *items[-1:]):
            raise BridgeFailure('page')
        return [_uuid(item) for item in items], answer['next']

    def holds_recorded(self, *, owner_request_id, call_id, attempt_id, admission_digest, outcome='recorded',
                       code='', timeout=None):
        if outcome not in ('recorded', 'refused') or (outcome == 'refused') != bool(code):
            raise ValueError('outcome')
        answer = _closed(self._call('holds.recorded', dict(
            owner_request_id=owner_request_id, call_id=call_id, attempt_id=attempt_id,
            admission_digest=admission_digest, outcome=outcome, code=code), timeout), ('recording',))
        if answer['recording'] != outcome:
            raise BridgeFailure('recording')
        return outcome
