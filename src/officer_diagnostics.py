"""Content-free, bounded diagnostics shared by answer logging and history."""

TOOLS = frozenset(('search_history', 'session_day_summary', 'list_agents',
    'agent_timeline', 'search_events', 'events_since', 'open_session_link',
    'room_snapshot', 'evidence_query', 'evidence_expand', 'finish_answer',
    'officer_spend', 'anthropic_spend', 'load_skill', 'draft_watch_rule',
    'room_filter', 'room_go_to', 'room_dismiss', 'draft_to_clipboard', 'propose_self_change', 'unknown_tool'))
CHECKS = frozenset(('validate_pending', 'prepare_pending_refs', 'current',
                    'evidence_answer', 'publication', 'fallback'))
REASONS = frozenset(('pending_source_unavailable', 'pending_quantity_changed',
    'invalid_pending_results', 'invalid_pending_references', 'archive_input_removed',
    'validate_not_valid', 'dependency_erasure', 'not_valid', 'source_removed',
    'erasure', 'unavailable', 'invalid', 'filtered', 'unknown'))


def diagnostic(reason, tools=()):
    # A regex is insufficient: arbitrary model text can look like an identifier.
    # Accept only code-owned labels, including at the durable storage boundary.
    parts = reason.split(':') if isinstance(reason, str) else []
    code = reason if reason == 'size' else (
        reason if len(parts) == 2 and parts[0] in CHECKS and parts[1] in REASONS
        else 'fallback:unknown')
    names = sorted({name if isinstance(name, str) and name in TOOLS else 'unknown_tool'
                    for name in tools}) if isinstance(tools, (list, tuple, set)) else []
    return dict(reason=code, tools=names[:len(TOOLS)])
