"""Names a bridge may read from its host; this is a dependency contract."""

HOST_MEMBERS = frozenset({
    'db', 'lock', 'state_dir', 'sessions_dir', 'stop', 'available',
    'worker_failed', 'reservation',
    '_peer_progress_clock', '_metadata', 'owner_pin', 'attachments',
    'requests',
})
HOST_CALLS = frozenset({'steered_turns', 'held_acceptance', 'release_eligible'})
SERVICE_MEMBERS = {
    'owner_pin': frozenset({'prepare', 'check'}),
    'attachments': frozenset({'mount', 'bind', 'current', 'busy', 'event', 'poll'}),
    'requests': frozenset({'rows', 'save', 'put', 'writer'}),
    'reservation': frozenset({'reserved', 'payload', 'owner_slots'}),
}
ADAPTER_MEMBERS = {
    'mods': frozenset({'active_entry', 'get', 'readiness_cause', 'peer_capability', 'peer_ready', 'peer_row', 'rows'}),
    'antigravity': frozenset({'target'}),
}


class RequestStorageError(ValueError):
    """A temporary refusal from the host's request storage."""
