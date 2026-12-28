"""Pure plans for carrying retained owner rows into a separate record file.

This is not admission. A historical binding describes kept evidence, not an
original admission-time identity, and grants no authority to accept or send.
The later archive must include these bindings as well as admission records.
"""
import copy
import hashlib
import json

from duplum import owner_protocol, row_classifier


OWNER_KINDS = frozenset(('owner_codex', 'owner_claude', 'owner_antigravity'))
HISTORICAL_PROFILE = 'historical-owner-row-v1'
HISTORICAL_TABLE = 'owner_historical_bindings'
HISTORICAL_SQL = ('CREATE TABLE owner_historical_bindings '
                  '(id TEXT PRIMARY KEY NOT NULL, record TEXT NOT NULL)')
REPEAT_POLICY = 'retained-row'


class ImportRefused(ValueError):
    """A content-free refusal to construct an import plan."""
    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


def _json(value):
    try:
        return json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(',', ':'), allow_nan=False)
    except (TypeError, ValueError, OverflowError, RecursionError):
        raise ImportRefused('unreadable') from None


class HistoricalBinding:
    """Immutable retained evidence; never an admission Identity or permission.

    No deadline or original transport pin is manufactured from today's row.
    The hash identifies this import evidence, not an earlier admission.
    BridgeAdmissions.admit rejects this type before opening a transaction.
    """
    __slots__ = ('_record',)

    def __init__(self, stored_id, stored_text):
        record = dict(profile=HISTORICAL_PROFILE, request_id=stored_id,
                      authority='past-only', stored_text=stored_text,
                      record_hash=hashlib.sha256(('duplum-historical-owner-row-v1\0' + stored_text).encode('utf-8')).hexdigest())
        object.__setattr__(self, '_record', _json(record))

    def __setattr__(self, name, value):
        raise AttributeError('Historical bindings are immutable.')

    def dump(self):
        return json.loads(self._record)


def _existing(row, binding, identity):
    if (type(binding) is not dict or set(binding) != {'id', 'hash', 'outcome', 'at', 'rev'}
            or binding['id'] != row['request_id'] or binding['outcome'] != 'accepted'
            or not owner_protocol._timestamp(binding['at'])
            or type(binding['rev']) is not int or not 1 <= binding['rev'] <= 9223372036854775807):
        raise ImportRefused('invalid_admission')
    try:
        parsed = json.loads(identity) if isinstance(identity, str) else identity
        saved = owner_protocol.Identity.load(parsed)
        keys = (*owner_protocol.IDENTITY_FIELDS, 'runtime', 'transport')
        if (saved.id != row['request_id'] or saved.digest != binding['hash']
                or any(row.get(key) != saved.row.get(key) for key in keys)):
            raise ValueError()
    except (owner_protocol.ProtocolError, ValueError, TypeError, UnicodeError, RecursionError):
        raise ImportRefused('invalid_admission') from None
    return dict(admission=copy.deepcopy(binding), identity=copy.deepcopy(identity), historical_binding=None)


def _host(row, host_copy, binding):
    """Preserve host retention/notes; delivery fields always come from D."""
    if host_copy is None:
        return dict(copy=None, retained_row=copy.deepcopy(row), annotations=None,
                    retention=dict(created=row['created'], seconds=owner_protocol.RETENTION,
                                   expired_when='age-greater-than-retention'),
                    dispatchable=False)
    if (type(host_copy) is not dict or host_copy.get('id') != row['request_id']
            or type(host_copy.get('annotations')) is not dict
            or type(host_copy['annotations'].get('warnings')) is not list
            or any(type(item) is not str for item in host_copy['annotations']['warnings'])
            or type(host_copy['annotations'].get('opened')) is not list
            or not owner_protocol._timestamp(host_copy.get('created'))
            or host_copy['created'] != row['created']
            or not owner_protocol._timestamp(host_copy.get('expiry'))
            or host_copy['expiry'] < host_copy['created']
            or binding is not None and host_copy.get('hash') != binding['hash']):
        raise ImportRefused('invalid_host_copy')
    _json(host_copy)
    return dict(copy=copy.deepcopy(host_copy), retained_row=copy.deepcopy(row),
                annotations=copy.deepcopy(host_copy['annotations']),
                retention=dict(created=host_copy['created'], expiry=host_copy['expiry'],
                               expired_when='now-at-or-after-expiry'), dispatchable=False)


def plan_owner_import(stored_id, stored_text, *, payload_state, admission=None,
                      binding=None, identity=None, host_copy=None):
    """Return proposed records, without accessing a store or calling admission.

    D receives the exact stored text and its original binding if present.
    Otherwise a past-only binding keeps the evidence exactly as retained.
    H keeps its existing copy, retention and notes; it never dispatches that
    copy. Existing H delivery fields cannot override D's authoritative result.

    While its row is kept, repeating a historical ID returns that row subject
    to today's question/chat/author checks, with no fresh admission. After
    retention removes the row, today's ordinary path may accept a new send
    using the same ID under all current checks. The historical binding grants
    no authority in either case and does not change that existing behavior.
    An original admission binding, when present, keeps its own replay policy.
    """
    kind = row_classifier.classify_row(stored_id, stored_text,
                                       payload_state=payload_state, admission=admission)
    if kind.kind not in OWNER_KINDS:
        raise ImportRefused(kind.reason or 'not_owner')
    if (binding is None) != (identity is None):
        raise ImportRefused('incomplete_admission')
    value = json.loads(stored_text)
    saved = (_existing(value, binding, identity) if binding is not None else
             dict(admission=None, identity=None, historical_binding=HistoricalBinding(stored_id, stored_text)))
    host = _host(value, host_copy, binding)
    repeat_row = copy.deepcopy(value)
    if host['annotations'] is not None:
        warnings = []
        for text in (value.get('delivery_warning', ''), *host['annotations']['warnings']):
            for line in text.splitlines():
                if line and line not in warnings:
                    warnings.append(line)
        if warnings:
            repeat_row['delivery_warning'] = '\n'.join(warnings)
        repeat_row['host_annotations'] = copy.deepcopy(host['annotations'])
    return dict(request_id=stored_id, kind=kind.kind,
                bridge=dict(stored_text=stored_text, row=value, **saved), host=host,
                repeat=dict(policy=REPEAT_POLICY, row=repeat_row,
                            checks=('same-chat', 'same-question', 'compatible-author'), fresh_admission=False,
                            after_retention=dict(policy='ordinary-new-send-under-current-checks' if binding is None
                                                 else 'original-admission-replay',
                                                 historical_binding_authorizes=False)))
