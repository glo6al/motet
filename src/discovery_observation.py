"""The host's discovery observation for the bridge, one whole frame of the stage's own per-chat facts (D1.2).

Dormant: nothing in daily use imports this before switch-on. At switch-on the host builds a frame about once a second
from a copy of its stage rows, taken under its own lock and released before publication, and sends it on the signed
owner channel; the bridge decides on its side (duplum/discovery_interest.py).

A frame carries facts, never a verdict: for each Codex chat on the stage whether the stage offers it directly
('active'), holds it with an unreadable process list ('stale') or excludes it ('excluded'), by the very conditions of
the host's readiness snapshot (src/server.py, shared_directory_snapshot); for each Claude chat on the stage its folder,
or None where the stage has none, and whether the stage excludes it (claude_delivery.local_parent). A Claude chat
absent from the stage is absent from the frame, which is not the same as present without a folder. No text, title,
message or path other than a Claude folder goes on the wire; the folder stays on this machine, on the signed channel,
and is never logged or stored.

There is no frame until the host's first scan is complete (ruled B1): a host warming up never takes authority, and
the bridge's own rule stays in force. A frame that would hold more than MAX_CHATS chats or encode to more than
MAX_BYTES, or a stage row it cannot carry as it is (not a row, an id that is not canonical, a folder too long or not
text the wire can carry), means no frame at all, never a shorter one: leaving out one Claude row would drop the
stage's veto for it. The bridge's lease then runs out and its own rule applies.
"""
import json
import uuid

import _duplum_path  # noqa: F401  (puts the bridge package on the path, as the host's other modules do)
from duplum import claude_delivery

VERSION = 1
MAX_CHATS = 1000
MAX_BYTES = 262_144                # the owner channel's request limit
FOLDER_MAX = 2000                  # the stage keeps a folder as its first 2,000 characters (text_of)


def native_id(agent_id, prefix):
    """The chat's native id when `agent_id` is `prefix` and a canonical UUID; None otherwise."""
    if not isinstance(agent_id, str) or not agent_id.startswith(prefix):
        return None
    try:
        return agent_id[2:] if str(uuid.UUID(agent_id[2:])) == agent_id[2:] else None
    except ValueError:
        return None


def codex_state(agent, reported_link):
    """The host readiness snapshot's own conditions for a Codex stage row."""
    if (agent.get('runtime') != 'Codex' or agent.get('sub') or agent.get('observed')
            or (claude_delivery.recorded_parent(agent) and not reported_link(agent))):
        return 'excluded'
    return 'stale' if agent.get('stale') else 'active'


def encoded(frame):
    """The frame as it goes on the wire: canonical UTF-8 JSON. UnicodeError for text the wire cannot carry."""
    return json.dumps(frame, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode('utf-8')


def wire(stage, **facts):
    """The bytes of one whole frame (see frame()), or None."""
    built = frame(stage, **facts)
    return None if built is None else encoded(built)


def frame(stage, *, scan_ready, window_minutes, reported_link):
    """One whole frame from a copy of the stage rows ({agent id: row}), or None: before the first complete scan,
    for any Codex or Claude row it cannot carry as it is, or when the frame would exceed its bounds."""
    if not scan_ready:
        return None
    codex, claude = {}, {}
    for agent_id, agent in stage.items():
        if not isinstance(agent_id, str) or agent_id[:2] not in ('x:', 'c:'):
            continue
        native = native_id(agent_id, agent_id[:2])
        if native is None or not isinstance(agent, dict):
            return None                               # never leave a stage row out: no frame at all
        if agent_id.startswith('x:'):
            codex[native] = codex_state(agent, reported_link)
        else:
            folder = agent.get('cwd')
            if not isinstance(folder, str) or not folder:
                folder = None
            elif len(folder) > FOLDER_MAX:
                return None
            claude[native] = {'folder': folder, 'excluded': not claude_delivery.local_parent(agent_id, agent)}
    if len(codex) + len(claude) > MAX_CHATS:
        return None
    result = {'version': VERSION, 'window_minutes': int(window_minutes), 'codex': codex, 'claude': claude}
    try:
        return result if len(encoded(result)) <= MAX_BYTES else None
    except UnicodeError:
        return None                                   # a folder the wire cannot carry: no frame, never a crash
