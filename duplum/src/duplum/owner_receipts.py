"""Pure receipt validation shared by owner admission and namespace facts."""
import copy
import math
import re
import uuid

from duplum.owner_protocol import ProtocolError, Refusal


def _finite(value):
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False

def _receipt_key(ident, digest):
    try:
        valid = type(ident) is str and str(uuid.UUID(ident)) == ident
    except ValueError:
        valid = False
    if not valid or type(digest) is not str or re.fullmatch('[0-9a-f]{64}', digest) is None:
        raise ProtocolError('Invalid owner receipt identity.')

def validate_receipt(value, ident, digest):
    """New dormant boundary validator; no receipt may authorize another intent."""
    _receipt_key(ident, digest)
    fields = {'request_id', 'hash', 'outcome', 'at', 'rev'}
    if (type(value) is not dict or any(type(key) is not str for key in value)
            or type(value.get('outcome')) is not str):
        raise ProtocolError('The owner admission receipt is unavailable.')
    outcome = value['outcome']
    if outcome == 'refused':
        fields.add('refusal')
    if (set(value) != fields or type(value.get('request_id')) is not str
            or type(value.get('hash')) is not str or value.get('request_id') != ident or value.get('hash') != digest
            or outcome not in ('accepted', 'admitted_but_pruned', 'refused')
            or not _finite(value.get('at')) or type(value.get('rev')) is not int
            or value['rev'] > 9223372036854775807
            or (value['rev'] != 0 if outcome == 'refused' else value['rev'] < 1)):
        raise ProtocolError('The owner admission receipt is unavailable.')
    if outcome == 'refused':
        profile = value['refusal']
        if (type(profile) is not dict or any(type(key) is not str for key in profile)
                or set(profile) != {'kind', 'status', 'message'} or type(profile.get('kind')) is not str):
            raise ProtocolError('The confirmed owner refusal is unavailable.')
        Refusal(profile['kind'], profile['status'], profile['message'])
    return copy.deepcopy(value)
