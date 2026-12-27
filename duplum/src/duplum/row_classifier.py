"""Pure classification of retained request text; no records are moved here.

Shape rules apply to owner rows; agent rows are owned by admission and the store's peer validation.
"""
from collections import namedtuple
import json
import math
import uuid

Classification = namedtuple('Classification', 'kind reason')
KINDS = frozenset({'attachment', 'peer', 'owner_codex', 'owner_claude',
                   'owner_antigravity', 'legacy', 'unsent', 'refuse'})
REFUSALS = frozenset({'payload_uncertain', 'unreadable', 'invalid_row', 'unknown_fields',
                      'invalid_peer', 'peer_without_admission', 'conflicting_shape', 'unrecognized_shape'})
STATES = frozenset({'sending', 'queued', 'awaiting_reply', 'quarantined', 'unknown', 'expired', 'failed', 'answered'})

# One writing site per field. These are descriptions, never imported dependencies.
# channel is a retained format: the current store reads it in _send_claude /
# _poll_claude; the existing legacy fixture recreates its retired row builder.
_WRITER_GROUPS = (
    ('request_id agent name question state reply error created launched author envelope delivery_warning',
     'officer_messaging.MessagingStore._queue_row'),
    ('runtime path inode device cursor current_turn bound_turn final directory_revision transport mod_enrollment mod_project',
     'officer_messaging.MessagingStore._queue_row'),
    ('origin bridge_version target_identity target_project identity_revision codex_quiet', 'peer_bridge.SharedBridge.send'),
    ('execution_outcome codex_accepted_at', 'codex_delivery.CodexDelivery._queue_codex'),
    ('candidate_reply complete_offset complete_segment quarantined_at peer_turn_starts peer_foreign_turns peer_context_overflow',
     'codex_delivery.CodexDelivery._consume'),
    ('capture_disposition tracking_stopped settled final_turn codex_gap_seen codex_gap_needs_envelope', 'peer_lifecycle.project_terminal'),
    ('codex_abort_seen', 'codex_delivery.CodexDelivery._withhold_codex_peer_end'),
    ('codex_post_gap_start peer_mixed_input', 'codex_delivery.CodexDelivery._codex_gap'),
    ('codex_continuation codex_tracking', 'codex_transcript.tracking_source'),
    ('codex_discard_record codex_tail_wait codex_progress_at codex_peer_terminal_checked', 'codex_delivery.CodexDelivery._poll'),
    ('mod_capacity_generation mod_peer_envelope_limit', 'peer_bridge.SharedBridge._preflight'),
    ('mod_attempt_id mod_generation lifecycle_protocol', 'claude_delivery.ClaudeMod.poll'),
    ('mod_turn completion_event_id completion_fingerprint answer_event_id answer_fingerprint', 'claude_delivery.ClaudeMod.event'),
    ('ag_identity', 'antigravity_delivery.Messages.target'),
    ('ag_bound ag_answer', 'antigravity_delivery.Messages.poll'),
    ('ag_bound_at', 'antigravity_delivery.Messages.capture'),
    ('channel', 'legacy_claude_fixture.seed_legacy_claude (retained format; no current production builder)'),
)
FIELD_WRITERS = {field: writer for fields, writer in _WRITER_GROUPS for field in fields.split()}

_COMMON = frozenset('request_id agent name question state reply error created launched author origin envelope delivery_warning directory_revision'.split())
_CAPTURE = frozenset('candidate_reply capture_disposition execution_outcome settled tracking_stopped bound_turn final final_turn'.split())
_CODEX = frozenset('runtime path device inode cursor current_turn codex_accepted_at codex_abort_seen codex_gap_seen codex_gap_needs_envelope codex_post_gap_start codex_progress_at codex_quiet codex_continuation codex_tracking codex_discard_record codex_tail_wait codex_peer_terminal_checked complete_offset complete_segment quarantined_at peer_turn_starts peer_foreign_turns peer_context_overflow peer_mixed_input'.split())
_CLAUDE = frozenset('runtime transport mod_enrollment mod_project mod_capacity_generation mod_peer_envelope_limit mod_attempt_id mod_generation mod_turn lifecycle_protocol completion_event_id completion_fingerprint answer_event_id answer_fingerprint target_project'.split())
_ANTIGRAVITY = frozenset('runtime transport path device inode cursor ag_identity ag_bound ag_bound_at ag_answer target_project'.split())
_TEXT = frozenset('name question reply error runtime transport author origin envelope delivery_warning current_turn bound_turn final final_turn candidate_reply codex_post_gap_start mod_turn mod_project target_project identity_revision'.split())
_UUID = frozenset('request_id mod_enrollment mod_attempt_id mod_generation mod_capacity_generation completion_event_id answer_event_id'.split())
_FLAGS = frozenset('launched settled tracking_stopped codex_abort_seen codex_gap_seen codex_gap_needs_envelope peer_context_overflow peer_mixed_input'.split())
_INTS = frozenset('device inode cursor complete_offset mod_peer_envelope_limit'.split())
_TIMES = frozenset('created codex_accepted_at codex_progress_at quarantined_at ag_bound_at'.split())
_REQUIRED = frozenset('request_id agent name question state reply error created launched'.split())


def _text(value, nonempty=False):
    if not isinstance(value, str) or '\x00' in value or nonempty and not value.strip():
        return False
    try:
        value.encode('utf-8')
        return True
    except UnicodeError:
        return False


def _uuid(value):
    try:
        return isinstance(value, str) and str(uuid.UUID(value)) == value
    except (ValueError, AttributeError):
        return False


def _time(value):
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def _integer(value):
    return type(value) is int and value >= 0


def _digest(value):
    return isinstance(value, str) and len(value) == 64 and all(c in '0123456789abcdef' for c in value)


def _segment(value, length):
    return (isinstance(value, list) and len(value) == length and _text(value[0], True)
            and all(_integer(item) for item in value[1:]))


def _pin(value, extras=()):
    if not isinstance(value, dict) or not {'path', 'device', 'inode'} <= set(value) <= {'path', 'device', 'inode'} | set(extras):
        return False
    return (_text(value['path'], True) and _integer(value['device']) and _integer(value['inode'])
            and all(_uuid(value[key]) for key in ('instance_id', 'mod_enrollment') if key in value)
            and ('project_id' not in value or _text(value['project_id'], True))
            and ('cursor' not in value or _integer(value['cursor'])))


def _field(field, value):
    if field == 'execution_outcome':
        return isinstance(value, str) and value in ('', 'completed', 'dropped')
    if field == 'capture_disposition':
        return isinstance(value, str) and value in ('', 'pending', 'captured', 'unusable', 'withheld')
    if field in ('mod_project', 'target_project', 'identity_revision'):
        return _text(value, True)
    if field in _TEXT:
        return value is None and field == 'origin' or _text(value)
    if field in _UUID:
        return _uuid(value)
    if field in _FLAGS:
        return type(value) is bool
    if field in _INTS:
        return _integer(value)
    if field in _TIMES:
        return _time(value)
    if field == 'agent':
        return isinstance(value, str) and value[:2] in ('x:', 'c:', 'a:') and _uuid(value[2:])
    if field == 'state':
        return isinstance(value, str) and value in STATES
    if field in ('path', 'directory_revision'):
        return field == 'directory_revision' and value is None or _text(value, True)
    if field in ('bridge_version', 'lifecycle_protocol'):
        return type(value) is int and value in ((1, 2) if field == 'bridge_version' else (0, 2))
    if field in ('completion_fingerprint', 'answer_fingerprint'):
        return _digest(value)
    if field in ('peer_turn_starts', 'peer_foreign_turns'):
        return isinstance(value, list) and all(_text(item, True) for item in value)
    if field in ('complete_segment', 'codex_discard_record'):
        return _segment(value, 3)
    if field == 'codex_tail_wait':
        # The native mtime_ns is signed; the pin, cursor and file size are not.
        return (isinstance(value, list) and len(value) == 6 and _segment(value[:5], 5)
                and type(value[5]) is int)
    if field == 'codex_peer_terminal_checked':
        return isinstance(value, list) and len(value) == 3 and all(_integer(item) for item in value)
    if field == 'codex_quiet':
        return isinstance(value, dict) and set(value) == {'checked_at'} and _time(value['checked_at'])
    if field == 'codex_tracking':
        return _pin(value, ('cursor',)) and set(value) == {'path', 'device', 'inode', 'cursor'}
    if field == 'codex_continuation':
        return (isinstance(value, dict) and set(value) == {'signature', 'offset', 'ordinal'}
                and _segment(value['signature'], 6) and _integer(value['offset']) and _integer(value['ordinal']))
    if field in ('target_identity', 'ag_identity'):
        return _pin(value, ('instance_id', 'mod_enrollment', 'project_id'))
    if field == 'ag_bound':
        return value is None or _integer(value)
    if field == 'ag_answer':
        return value is None or _text(value)
    if field == 'channel':
        required = {'session_id', 'instance_id', 'port', 'token_hash'}
        if not isinstance(value, dict):
            return False
        version = value.get('version', 1)
        extra = {'version', 'peer_protocol', 'project'} if version == 2 else {'version'}
        return (required <= set(value) <= required | extra
                and (version != 2 or extra <= set(value))
                and _uuid(value['session_id']) and _uuid(value['instance_id'])
                and type(value['port']) is int and 0 < value['port'] < 65536
                and _digest(value['token_hash'])
                and type(version) is int and version in (1, 2)
                and ('peer_protocol' not in value or type(value['peer_protocol']) is int and value['peer_protocol'] == 1)
                and ('project' not in value or _text(value['project'], True)))
    return False


def _unique(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError('Repeated field.')
        value[key] = item
    return value


def _constant(value):
    raise ValueError('Non-finite JSON number.')


def _answer(kind, reason=None):
    return Classification(kind, reason)


def classify_row(stored_id, stored_text, *, payload_state, admission=None):
    """Classify original text using the host's payload verdict and immutable admission tuple.

    Payload verdicts are the guard's CLEAR=0, MARKER=1, UNCERTAIN=2. Admission,
    when present, is (target, created, launched_at, version), never parsed JSON.
    The peer branch deliberately follows store enumeration, not the stricter
    modern lifecycle predicate: admitted legacy channel rows remain peers.
    """
    if type(payload_state) is not int or payload_state not in (0, 1, 2) or payload_state == 2:
        return _answer('refuse', 'payload_uncertain')
    if payload_state == 1:
        return _answer('attachment')
    try:
        if not isinstance(stored_text, str):
            raise ValueError()
        row = json.loads(stored_text, object_pairs_hook=_unique, parse_constant=_constant)
    except (ValueError, TypeError, UnicodeError, RecursionError):
        return _answer('refuse', 'unreadable')
    if not isinstance(row, dict) or not _uuid(stored_id) or row.get('request_id') != stored_id:
        return _answer('refuse', 'invalid_row')
    if 'channel' in row and 'transport' in row:
        return _answer('refuse', 'conflicting_shape')
    if set(row) - FIELD_WRITERS.keys():
        return _answer('refuse', 'unknown_fields')
    if any(not _field(field, value) for field, value in row.items()):
        return _answer('refuse', 'invalid_row')
    if admission is not None:
        if (not isinstance(admission, tuple) or len(admission) != 4 or row.get('origin') != 'peer'
                or not all(key in row for key in ('agent', 'created', 'launched', 'state'))
                or row.get('agent') != admission[0] or not _time(admission[1]) or row.get('created') != admission[1]
                or admission[2] is not None and not _time(admission[2])
                or row.get('launched') != (admission[2] is not None)
                or type(admission[3]) is not int or admission[3] not in (1, 2)
                or row.get('bridge_version', 1) != admission[3]):
            return _answer('refuse', 'invalid_peer')
        return _answer('peer')
    if row.get('origin') == 'peer':
        return _answer('refuse', 'peer_without_admission')
    if (not _REQUIRED <= set(row) or row.get('origin') not in (None, 'owner')
            or not _text(row['name'], True) or not _text(row['question'], True)
            or 'author' in row and row['author'] not in ('owner', 'motet')):
        return _answer('refuse', 'invalid_row')
    runtime, transport = row.get('runtime'), row.get('transport')
    expected = {'codex': 'x:', 'claude': 'c:', 'antigravity': 'a:'}.get(runtime)
    if expected is not None and row['agent'][:2] != expected:
        return _answer('refuse', 'conflicting_shape')
    if runtime == 'codex' and 'channel' not in row:
        kind, allowed, required = 'owner_codex', _CODEX, {'path', 'inode', 'cursor', 'envelope'}
    elif runtime == 'claude' and transport == 'claude_mod' and 'channel' not in row:
        kind, allowed, required = 'owner_claude', _CLAUDE, {'mod_enrollment', 'mod_project', 'envelope'}
    elif runtime == 'antigravity' and transport == 'antigravity_messages' and 'channel' not in row:
        kind, allowed, required = 'owner_antigravity', _ANTIGRAVITY, {'path', 'device', 'inode', 'ag_identity', 'target_project', 'envelope'}
    elif runtime == 'claude' and 'channel' in row:
        kind, allowed, required = 'legacy', {'runtime', 'channel'}, {'envelope'}
    elif runtime is None and 'runtime' not in row and 'transport' not in row and 'channel' not in row and row['state'] == 'failed' and row['launched'] is False:
        kind, allowed, required = 'unsent', set(), set()
    else:
        return _answer('refuse', 'unrecognized_shape')
    if set(row) - (_COMMON | _CAPTURE | set(allowed)):
        return _answer('refuse', 'conflicting_shape')
    if not required <= set(row) or 'envelope' in required and not _text(row['envelope'], True):
        return _answer('refuse', 'invalid_row')
    return _answer(kind)
