"""Prepared standalone listener. Existing handlers retain their wire contracts."""
from dataclasses import dataclass
from types import MappingProxyType

from duplum.listener import Listener, _Handler
from duplum.peer_bridge import MAX_SHARED_RPC


NOT_READY = b'{"error":"Duplum is starting or stopping, so nothing was changed. Try again in a minute."}'
LEGACY_DISABLED = b'{"error":"Legacy peer endpoints are disabled."}'


@dataclass(frozen=True)
class Route:
    method: str
    path: str
    family: str
    authority: str
    max_body: int
    refusals: tuple


CLAUDE_REFUSALS = (400, 403, 404, 409, 429, 503)
PAGE_BODY = 200000

# Body limits and refusal statuses describe the named route's current handler.
# Motet entries inventory the page proxies; the standalone process does not serve them.
ROUTES = (
    Route('POST', '/bridge/v2/challenge', 'shared', 'agent credential and challenge nonce',
          1024, (400, 403, 409, 413, 429, 503)),
    Route('POST', '/bridge/v2/rpc', 'shared', 'agent signature on the challenge connection',
          MAX_SHARED_RPC, (400, 403, 404, 409, 410, 413, 429, 503)),
    Route('POST', '/claude-mod/setup', 'claude', 'one-time setup code, no Authorization',
          16384, CLAUDE_REFUSALS),
    Route('POST', '/claude-mod/enroll', 'claude', 'one-time pairing code, no Authorization',
          16384, CLAUDE_REFUSALS),
    Route('POST', '/claude-mod/register', 'claude', 'registration grant or enrollment bearer',
          16384, CLAUDE_REFUSALS),
    *(Route('POST', '/claude-mod/' + method, 'claude', 'enrollment bearer and operation binding',
            100000 if method == 'event' else 16384, CLAUDE_REFUSALS)
      for method in ('connect', 'poll', 'event', 'disconnect', 'decision')),
    *(Route('POST', '/antigravity-messages/' + method, 'antigravity', 'helper bearer and bound request',
            1024, (400, 403, 409, 503)) for method in ('poll', 'report')),
    Route('POST', '/peer/challenge', 'legacy', 'retired in shared mode', 1024, (410,)),
    Route('POST', '/peer/rpc', 'legacy', 'retired in shared mode', 16384, (410,)),
    Route('POST', '/peer-reply/v1/challenge', 'reply', 'retired hook credential and challenge nonce',
          1024, (400, 403, 409, 410, 413, 429, 503)),
    Route('POST', '/peer-reply/v1/receipt', 'reply', 'retired hook signature on the challenge connection',
          4096, (400, 403, 409, 410, 413, 429, 503)),
    Route('POST', '/duplum/owner/v1/challenge', 'owner', 'owner credential and challenge nonce',
          1024, (400, 403, 409, 413)),
    Route('POST', '/duplum/owner/v1/status', 'owner', 'owner signature on the challenge connection',
          MAX_SHARED_RPC, (400, 403, 409, 413, 503)),
    Route('POST', '/duplum/owner/v1/rpc', 'owner', 'owner signature and allowlisted operation',
          MAX_SHARED_RPC, (400, 403, 409, 413, 503)),
    *(Route(method, '/bridge-admin/v1/' + operation, 'motet', 'Motet page key',
            4096 if method == 'POST' else 0, (400, 403, 413, 503) if method == 'POST' else (400, 403))
      for operation in ('inspect', 'retire', 'held', 'waiting', 'open-waiting', 'dismiss-waiting')
      for method in ('GET', 'POST')),
    *(Route('GET', path, 'motet', 'Motet page key', 0, (400, 403, 503))
      for path in ('/antigravity-messages/status', '/agent-capabilities', '/agent-messages')),
    *(Route('POST', path, 'motet', 'Motet page key', PAGE_BODY, (400, 403, 409, 410, 503))
      for path in ('/antigravity-messages/setup', '/claude-mod-setup', '/claude-mod-setup-status',
                   '/claude-mod-revoke', '/claude-mod-pair', '/peer-reply-setup', '/peer-reply-status',
                   '/peer-reply-revoke', '/agent-message')),
)

UNKNOWN_POSTS = (
    ('/bridge/v2/', b'{"error":"Invalid shared Motet request."}', MAX_SHARED_RPC),
    ('/claude-mod/', b'{"error": "Invalid Claude mod service request.", "error_code": "invalid_request"}', 16384),
    ('/antigravity-messages/', b'forbidden', 1024),
    ('/peer-reply/v1/', b'{"error":"Invalid reply-hook request."}', 4096),
    ('/peer/', b'{"error":"Invalid peer request."}', 16384),
)
_POSTS = {route.path: route for route in ROUTES if route.method == 'POST'}
_MOTET_PATHS = frozenset(route.path for route in ROUTES if route.family == 'motet')
_HANDLERS = frozenset({'shared', 'claude', 'antigravity', 'reply'})


class _ProductionHandler(_Handler):
    def do_POST(self):
        route = _POSTS.get(self.path)
        if route is None:
            # A page proxy requested with a wrong method does not become a bridge route.
            if self.path in _MOTET_PATHS:
                return self._not_found()
            return self._unknown_post()
        if route.family == 'motet':
            return self._not_found()
        self.request_body_limit = route.max_body
        if route.family == 'owner':
            return self.server.owner.handle(self)
        if route.family == 'legacy':
            self.close_connection = True
            return self.send(410, LEGACY_DISABLED)
        if (self.server.admission_stopped.is_set() or self.server.ready() is not True
                or getattr(self.server.owner, 'stop_requested', False) is True):
            self.close_connection = True
            self.request_body_rejected = True
            return self.send(503, NOT_READY)
        return self.server.handlers[route.family](self)

    def _unknown_post(self):
        for prefix, body, limit in UNKNOWN_POSTS:
            if self.path.startswith(prefix):
                self.close_connection = True
                self.request_body_limit = limit
                if prefix == '/antigravity-messages/':
                    return self.send(403, body, 'text/plain')
                return self.send(403, body)
        return self._not_found()


class ProductionListener(Listener):
    """The prepared listener can run only with explicit stand-ins in this cut."""

    handler_class = _ProductionHandler
    stop_connections_on_admission_stop = False  # Authenticated owner status can still answer.

    def __init__(self, address, handlers, owner, ready):
        if set(handlers) != _HANDLERS or not all(callable(handle) for handle in handlers.values()):
            raise ValueError('Expected the four standalone bridge handlers.')
        self.handlers = MappingProxyType(dict(handlers))
        self.owner = owner
        self.ready = ready
        super().__init__(address, bridge=None)
