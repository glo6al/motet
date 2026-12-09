"""Read-only discovery and bounded metadata for Antigravity's local transcripts.

This module never opens a transcript body. The server's normal bounded tailer
reads those records after discovery. Metadata is optional and grants no actions.
"""
import json
from datetime import datetime
import math
import os
import re
import sqlite3
import stat
import time
import urllib.parse
from pathlib import Path


UUID = re.compile(r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z')
TRANSCRIPT = ('.system_generated', 'logs', 'transcript.jsonl')
ROOT_NAMES = ('antigravity', 'antigravity-cli', 'antigravity-ide')


def user_text(content):
    """Extract only the person's native request, without provider prompt data.

    User prose is not XML. Plain text, including literal wrapper-like markup,
    remains unchanged unless the native opening and provider suffix markers are
    both present. Recognized but malformed/ambiguous envelopes are omitted.
    Candidate scans are bounded and never interpret embedded instructions.
    """
    if not isinstance(content, str):
        return None
    opening, closing = '<USER_REQUEST>', '</USER_REQUEST>'
    sections = (('ADDITIONAL_METADATA', False), ('USER_SETTINGS_CHANGE', True))
    markers = tuple('<' + slash + name + '>' for name, _ in sections for slash in ('', '/'))
    if not content.startswith(opening) or not any(marker in content for marker in markers):
        return content
    if len(content) > 1000000:
        return None

    def suffix_valid(suffix):
        rest = suffix.strip()
        for name, optional in sections:
            if optional and not rest:
                return True
            start, end = '<' + name + '>', '</' + name + '>'
            if not rest.startswith(start):
                return False
            stop = rest.find(end, len(start))
            if stop < 0 or start in rest[len(start):stop]:
                return False
            rest = rest[stop + len(end):].strip()
        return not rest

    candidates, position, examined = [], len(opening), 0
    while True:
        stop = content.find(closing, position)
        if stop < 0:
            break
        examined += 1
        if examined > 16:
            return None
        if suffix_valid(content[stop + len(closing):]):
            candidates.append(stop)
        position = stop + len(closing)
    if len(candidates) != 1:
        return None
    request = content[len(opening):candidates[0]]
    # A malformed earlier boundary may already have started provider metadata.
    # Never reinterpret that prefix as human prose by choosing a later close.
    return None if any(marker in request for marker in markers) else request


def roots(home):
    return tuple(os.path.join(home, '.gemini', name) for name in ROOT_NAMES)


def identity(path, home):
    """Accept only one direct UUID transcript below a fixed native source root."""
    absolute = os.path.abspath(os.fspath(path))
    for root in roots(home):
        brain = os.path.abspath(os.path.join(root, 'brain'))
        try:
            relative = os.path.relpath(absolute, brain)
        except ValueError:
            continue
        parts = relative.split(os.sep)
        if len(parts) != 4 or not UUID.fullmatch(parts[0]) or tuple(parts[1:]) != TRANSCRIPT:
            continue
        if os.path.realpath(absolute) != absolute or os.path.realpath(brain) != brain:
            return None
        try:
            info = os.stat(absolute)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                return None
        except OSError:
            return None
        return parts[0], root
    return None


def inventory(home):
    """Duplicate native UUIDs are ambiguous: exclude every copy, never pick one."""
    candidates = {}
    for root in roots(home):
        try:
            with os.scandir(os.path.join(root, 'brain')) as items:
                for index, item in enumerate(items):
                    if index >= 10000:
                        break
                    if not UUID.fullmatch(item.name) or not item.is_dir(follow_symlinks=False):
                        continue
                    path = os.path.join(item.path, *TRANSCRIPT)
                    proof = identity(path, home)
                    if proof:
                        candidates.setdefault(proof[0], []).append(path)
        except OSError:
            continue
    return [paths[0] for paths in candidates.values() if len(paths) == 1]


def _plain(value, cap):
    return value.strip() if isinstance(value, str) and len(value) <= cap and not any(ord(c) < 32 for c in value) else ''


def _workspace(value):
    if not isinstance(value, str) or len(value) > 8192:
        return ''
    try:
        uris = json.loads(value)
        if not isinstance(uris, list) or len(uris) != 1 or not isinstance(uris[0], str):
            return ''
        uri = urllib.parse.urlsplit(uris[0])
        if uri.scheme != 'file' or uri.netloc not in ('', 'localhost') or uri.query or uri.fragment:
            return ''
        path = urllib.parse.unquote(uri.path, errors='strict')
        if path.startswith('//') or '\\' in path:
            return ''
        if os.name == 'nt' and re.match(r'^/[A-Za-z]:/', path):
            path = path[1:]
        return path if _plain(path, 4096) and os.path.isabs(path) else ''
    except (ValueError, UnicodeError):
        return ''


def metadata(path, home):
    return _metadata(path, home)


def messaging_metadata(path, home):
    """Fresh bounded native identity and eligibility; never read transcript text."""
    return _metadata(path, home, messaging=True)


def _metadata(path, home, messaging=False):
    """Read only allowlisted scalar columns for this exact native UUID.

    Read-only WAL access needs existing shared memory. Refuse a missing sidecar
    instead of letting SQLite create one in the application's storage directory.
    Errors and optional/unknown schemas yield no metadata, never raw diagnostics.
    """
    proof = identity(path, home)
    if not proof:
        return {}
    ident, root = proof
    failed = {}
    if messaging:
        try:
            info = os.stat(path)
        except OSError:
            return {}
        failed = dict(native_id=ident, path=os.path.abspath(os.fspath(path)), device=info.st_dev,
                      inode=info.st_ino, project='', project_id='', name='Antigravity ' + ident[:8],
                      parent='', nesting_depth=None, agent_name='', idle=None, last_modified=None,
                      last_seen=info.st_mtime,
                      reason='Antigravity chat metadata is unavailable.')
    database = os.path.join(root, 'conversation_summaries.db')
    conn = None
    try:
        for candidate in (database, database + '-wal', database + '-shm'):
            if candidate != database and not os.path.lexists(candidate):
                continue
            info = os.lstat(candidate)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or os.path.realpath(candidate) != os.path.abspath(candidate):
                return failed
        if os.path.exists(database + '-wal') and not os.path.exists(database + '-shm'):
            return failed
        conn = sqlite3.connect(Path(database).as_uri() + '?mode=ro', uri=True, timeout=.05)
        conn.execute('PRAGMA query_only=ON')
        deadline = time.monotonic() + .1
        conn.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
        extra = ', substr(project_id,1,201), nesting_depth, substr(last_modified_time,1,81)' if messaging else ''
        rows = conn.execute('SELECT substr(title,1,201), substr(workspace_uris,1,8193), '
                            'substr(status,1,129), substr(agent_name,1,121), '
                            'substr(parent_conversation_id,1,65), not_fully_idle' + extra +
                            ' FROM conversation_summaries WHERE conversation_id=? LIMIT 2', (ident,)).fetchall()
        if len(rows) != 1:
            return failed
        title, workspaces, status, agent, parent, busy = rows[0][:6]
        out = {}
        name = _plain(title, 200) or _plain(agent, 120)
        if name:
            out['name'] = name
        cwd = _workspace(workspaces)
        if cwd:
            out['cwd'] = cwd
        if isinstance(parent, str) and UUID.fullmatch(parent) and parent != ident:
            out['parent'] = 'a:' + parent
        # This is native activity metadata, not a tool-result/success signal.
        if type(busy) is int:
            if status == 'CASCADE_RUN_STATUS_IDLE' and busy == 0:
                out['idle'] = True
            elif status == 'CASCADE_RUN_STATUS_RUNNING' and busy == 1:
                out['idle'] = False
        if not messaging:
            return out
        project_id, depth, modified = rows[0][6:]
        fresh = os.stat(path)
        if (fresh.st_dev, fresh.st_ino) != (failed['device'], failed['inode']) or identity(path, home) != proof:
            return {}
        result = dict(failed, name=out.get('name', failed['name']), project=os.path.realpath(cwd) if cwd else '',
                      project_id=_plain(project_id, 200), parent=parent, nesting_depth=depth,
                      agent_name=agent, idle=out.get('idle'))
        try:
            parsed = datetime.fromisoformat(modified.replace('Z', '+00:00')) if isinstance(modified, str) else None
            stamp = parsed.timestamp() if parsed is not None and parsed.tzinfo is not None else None
            if stamp is not None and math.isfinite(stamp) and stamp > 0:
                result['last_modified'] = stamp
        except (ValueError, OSError, OverflowError):
            pass
        copies = sum(os.path.lexists(os.path.join(candidate, 'brain', ident, *TRANSCRIPT)) for candidate in roots(home))
        if copies != 1:
            reason = 'Multiple local metadata files claim this native chat identity.'
        elif root != roots(home)[0]:
            reason = 'Only Antigravity desktop chats support messaging.'
        elif not isinstance(parent, str) or parent:
            reason = 'Antigravity chats with a parent cannot receive messages.'
        elif type(depth) is not int or depth != 0:
            reason = 'Antigravity nested chats cannot receive messages.'
        elif not isinstance(agent, str) or agent:
            reason = 'Antigravity named workers cannot receive messages.'
        elif not cwd or not result['project_id']:
            reason = 'Antigravity needs one verified workspace and project.'
        elif result['idle'] is None or result['last_modified'] is None:
            reason = 'Antigravity activity metadata cannot be verified.'
        else:
            reason = ''
        result['reason'] = reason
        return result
    except (OSError, sqlite3.Error, ValueError):
        return failed
    finally:
        if conn is not None:
            conn.close()
