"""Names a bridge may read from its host; this is a dependency contract."""

HOST_MEMBERS = frozenset({
    'db', 'lock', 'state_dir', 'sessions_dir', 'stop', 'available',
    'codex_available', 'worker_failed', 'codex_app_running', 'reservation',
    '_peer_progress_clock', '_metadata', 'mods',
    'antigravity',
})
HOST_CALLS = frozenset({'steered_turns', 'held_acceptance', 'release_eligible'})
SERVICE_MEMBERS = {
    'mods': frozenset({'active_entry', 'get', 'readiness_cause', 'peer_capability', 'peer_ready', 'peer_row', 'rows'}),
    'antigravity': frozenset({'target'}),
    'reservation': frozenset({'reserved', 'payload', 'owner_slots'}),
}
