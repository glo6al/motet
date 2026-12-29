"""Names a bridge may read from its host; this is a dependency contract."""

REQUEST_LAYOUT_UNAVAILABLE = 'agent messaging is not ready for this record layout'

HOST_MEMBERS = frozenset({
    'db', 'lock', 'state_dir', 'sessions_dir', 'stop', 'available',
    'worker_failed', 'reservation',
    '_peer_progress_clock', '_metadata', 'owner_pin', 'attachments',
    'requests',
})
HOST_CALLS = frozenset({'steered_turns'})
SERVICE_MEMBERS = {
    'owner_pin': frozenset({'prepare', 'check'}),
    'attachments': frozenset({'mount', 'bind', 'current', 'busy', 'event', 'poll'}),
    'requests': frozenset({'rows', 'save', 'put', 'writer', 'mode', 'write_in'}),
    'reservation': frozenset({'reserved', 'payload', 'owner_slots', 'reserve', 'lookup', 'host_scope'}),
}
ADAPTER_MEMBERS = {
    'mods': frozenset({'active_entry', 'get', 'readiness_cause', 'peer_capability', 'peer_ready', 'peer_row', 'rows'}),
    'antigravity': frozenset({'target'}),
}


class RequestStorageError(ValueError):
    """A temporary refusal from the host's request storage."""
