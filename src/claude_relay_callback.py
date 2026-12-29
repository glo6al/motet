"""The bridge's claim call into the host, ``POST /attachment-relay/v1/claim`` (contract v1, section 2), as bytes in
and bytes out (dormant: no route serves it before C3).

The request is checked against the per-start key and its closed shape before the adapter sees it. The answer is the
eight-key claim, or an empty body, which the route answers as a refusal; no error text is ever reflected.
"""
import hmac
import json
import math

from claude_relay_bridge_client import BridgeFailure, _closed, _id, entry_facts

MAX_REQUEST = 16384
MAX_ANSWER = 32768
MAX_ENVELOPE = 4000          # code points
REFUSED = b''


def parse_claim(raw):
    if type(raw) is not bytes or not 2 <= len(raw) <= MAX_REQUEST:
        raise BridgeFailure('size')
    try:
        value = json.loads(raw.decode('utf-8'))
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise BridgeFailure('json') from None
    _closed(value, ('call', 'owner_request', 'entry', 'cutoff'))
    _id(value['call'])
    _id(value['owner_request'])
    entry_facts(value['entry'])
    if type(value['cutoff']) not in (int, float) or not math.isfinite(value['cutoff']):
        raise BridgeFailure('cutoff')
    return value


def handle_claim(adapter, expected_key, key, raw):
    """One callback: authenticated, parsed, answered. Any failure is the same refusal, an empty body."""
    if (type(expected_key) is not str or type(key) is not str or not expected_key
            or not hmac.compare_digest(expected_key.encode(), key.encode())):
        return REFUSED
    try:
        value = parse_claim(raw)
    except BridgeFailure:
        return REFUSED
    answer = adapter.claim(value['call'], value['owner_request'], value['entry'], value['cutoff'])
    if answer is None or len(answer.get('envelope', '')) > MAX_ENVELOPE:
        return REFUSED
    encoded = json.dumps(answer, ensure_ascii=False, allow_nan=False, separators=(',', ':')).encode('utf-8')
    if len(encoded) > MAX_ANSWER:
        return REFUSED      # never handed out; the ask's own recording learns that from the bridge and lets go
    return encoded
