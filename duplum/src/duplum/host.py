"""Names a bridge may read from its host; this is a dependency contract."""

HOST_MEMBERS = frozenset({
    'db', 'lock', 'state_dir', 'sessions_dir', 'stop', 'available',
    'codex_available', 'worker_failed', 'codex_app_running', '_peer_payload',
    '_attachment_reserved', '_peer_progress_clock', '_metadata', 'mods',
    'peers', 'antigravity',
})
HOST_CALLS = frozenset({'owner_controls', 'held_acceptance', 'release_eligible'})
SERVICE_MEMBERS = {
    'mods': frozenset({'active_entry', 'get', 'readiness_cause', 'peer_capability', 'peer_ready', 'peer_row', 'rows'}),
    'peers': frozenset({'_preflight'}),
    'antigravity': frozenset({'target'}),
}
