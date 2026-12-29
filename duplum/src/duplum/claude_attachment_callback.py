"""Detached bounded callback for one registered host start."""
import re
import time

from duplum.claude_attachment_records import encode


CALLBACK_BYTES = 32768
CLAIM_PATH = '/attachment-relay/v1/claim'


class CallbackUnavailable(Exception):
    """The callback transport could not reach its registered host."""


def milliseconds(value):
    return int(value * 1000) / 1000


def entry_facts(entry):
    return dict(id=entry.enrollment, agent=entry.chat, project=entry.project, grant_id=entry.grant,
                generation=entry.generation, client_id=entry.client, last_seen=milliseconds(entry.last_seen),
                active=1, lifecycle_protocol=entry.lifecycle, receipt_only=entry.receipt_only)


class CallbackClient:
    def __init__(self, exchange, clock=time.time):
        """The injected exchange enforces the deadline and byte cap without redirects."""
        self.exchange, self.clock = exchange, clock

    def __call__(self, offer, call_id, entry, cutoff, address):
        if self.clock() >= cutoff:
            return None
        port, key = address
        if type(port) is not int or not 1 <= port <= 65535 or not isinstance(key, str) or not re.fullmatch(r'[0-9a-f]{64}', key):
            raise CallbackUnavailable()
        body = encode(dict(call=call_id, owner_request=offer.request_id, entry=entry_facts(entry), cutoff=cutoff))
        try:
            return self.exchange('127.0.0.1', port, CLAIM_PATH, key, body.encode('utf-8'), cutoff, CALLBACK_BYTES)
        except OSError:
            raise CallbackUnavailable() from None
