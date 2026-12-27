"""Names a bridge may read from its host; this is a dependency contract."""

HOST_MEMBERS = frozenset({
    'db', 'lock', 'state_dir', 'sessions_dir', 'stop', 'available',
    'worker_failed', 'reservation',
    '_peer_progress_clock', '_metadata', 'mods',
    'requests',
})
HOST_CALLS = frozenset({'steered_turns', 'held_acceptance', 'release_eligible'})
SERVICE_MEMBERS = {
    'mods': frozenset({'active_entry', 'get', 'readiness_cause', 'peer_capability', 'peer_ready', 'peer_row', 'rows'}),
    'requests': frozenset({'rows', 'save', 'writer'}),
    'reservation': frozenset({'reserved', 'payload', 'owner_slots'}),
}


class RequestStorageError(ValueError):
    """A temporary refusal from the host's request storage."""
