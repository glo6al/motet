"""Detached bounded callback for one registered host start."""
from dataclasses import asdict
import re
import time

from duplum.claude_attachment_records import encode


CALLBACK_BYTES = 32768
CLAIM_PATH = '/attachment-relay/v1/claim'


class CallbackUnavailable(Exception):
    """The callback transport could not reach its registered host."""


class CallbackClient:
    def __init__(self, endpoint, exchange, clock=time.time):
        """Resolve (owner, start) to (port, key).

        The injected exchange enforces the absolute deadline and byte cap
        and follows no redirects. It returns response bytes or a refusal.
        """
        self.endpoint, self.exchange, self.clock = endpoint, exchange, clock

    def __call__(self, offer, call_id, entry, cutoff):
        if self.clock() >= cutoff:
            return None
        address = self.endpoint(offer.owner, offer.start)
        if address is None:
            raise CallbackUnavailable()
        port, key = address
        if type(port) is not int or not 1 <= port <= 65535 or not isinstance(key, str) or not re.fullmatch(r'[0-9a-f]{64}', key):
            raise CallbackUnavailable()
        body = encode(dict(call=call_id, owner_request=offer.request_id, entry=asdict(entry), cutoff=cutoff))
        try:
            return self.exchange('127.0.0.1', port, CLAIM_PATH, key, body.encode('utf-8'), cutoff, CALLBACK_BYTES)
        except OSError:
            raise CallbackUnavailable() from None
