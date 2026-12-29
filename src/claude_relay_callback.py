"""The bridge's claim call into the host, as bytes in and bytes out (dormant: no route serves it before C3).

The request is checked against a closed shape and the per-start credential before the adapter sees it. The answer is
the old claim shape plus the proof's expiry, or a fixed refusal; no error text is ever reflected.
"""
import hmac
import json
import math

from claude_relay_bridge_client import BridgeFailure, ENTRY_KEYS, _closed, _uuid

MAX_REQUEST = 16384
MAX_ANSWER = 32768
REFUSED = b'{"refused":true}'


def parse_claim(raw):
    if type(raw) is not bytes or not 2 <= len(raw) <= MAX_REQUEST:
        raise BridgeFailure('size')
    try:
        value = json.loads(raw.decode('utf-8'))
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise BridgeFailure('json') from None
    _closed(value, ('call_id', 'owner_request_id', 'entry', 'cutoff'))
    _uuid(value['call_id'])
    _uuid(value['owner_request_id'])
    _closed(value['entry'], ENTRY_KEYS)
    if type(value['cutoff']) not in (int, float) or not math.isfinite(value['cutoff']):
        raise BridgeFailure('cutoff')
    return value


def handle_claim(adapter, expected_credential, credential, raw):
    """One callback: authenticated, parsed, answered. Any failure is the same fixed refusal."""
    if (type(expected_credential) is not str or type(credential) is not str or not expected_credential
            or not hmac.compare_digest(expected_credential.encode(), credential.encode())):
        return REFUSED
    try:
        value = parse_claim(raw)
    except BridgeFailure:
        return REFUSED
    answer = adapter.claim(value['call_id'], value['owner_request_id'], value['entry'], value['cutoff'])
    if answer is None:
        return REFUSED
    encoded = json.dumps(answer, ensure_ascii=False, allow_nan=False, separators=(',', ':')).encode('utf-8')
    if len(encoded) > MAX_ANSWER:
        return REFUSED      # never handed out; the ask's own recording learns that from the bridge and lets go
    return encoded
