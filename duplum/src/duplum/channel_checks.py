"""Shared legacy-channel identity refusal and private-file checks."""
import os
import json
import re
import uuid
from duplum import private_storage
import stat

PEER_IDENTITY_REASON = 'Claude peer receiving is unavailable: native conversation identity can change while its channel remains connected.'

START_HINT = ('Start a new owner-connected Claude session with python3 scripts/watch_claude.py; already-open sessions cannot attach. '
              'After /clear, /resume or a fork, owner messages go to the conversation currently open in that process; close and relaunch to restore targeting.')

class ChannelError(Exception):
    pass

def _private(st, directory=False):
    kind = stat.S_ISDIR(st.st_mode) if directory else stat.S_ISREG(st.st_mode) and st.st_nlink == 1
    if not kind or st.st_uid != os.getuid() or st.st_mode & 0o077:
        raise ChannelError('Claude channel discovery must be private and owned by you. ' + START_HINT)


CHANNEL_UNAVAILABLE = ('Claude channel sessions started with scripts/watch_claude.py need macOS or Linux. On Windows '
                       'the channel\'s files are written by Node, which cannot make a file private to you there, so '
                       'Motet would not trust them. On this system, message Claude chats through the Motet plugin instead.')


def is_uuid(value):
    try:
        return isinstance(value, str) and str(uuid.UUID(value)) == value
    except (ValueError, AttributeError):
        return False


def channel_available():
    """The channel's discovery is read only where its files can be private by owner and mode: macOS and Linux."""
    return not private_storage.WIN and private_storage.folder_walk_available()


def discover(root, session_id):
    if not is_uuid(session_id):
        raise ChannelError('Invalid Claude session identifier.')
    if not channel_available():
        raise ChannelError(CHANNEL_UNAVAILABLE)
    folder = session = fd = None
    try:
        folder = private_storage.open_folder(root)
        _private(folder.stat(), True)
        session = folder.folder(session_id)
        _private(session.stat(), True)
        fd = session.open('connection.json')
        _private(os.fstat(fd))
        raw = os.read(fd, 8193)
        if len(raw) > 8192:
            raise ChannelError('Claude channel discovery is too large.')
        d = json.loads(raw)
        if (not isinstance(d, dict) or type(d.get('version')) is not int or d['version'] not in (1, 2) or d.get('session_id') != session_id
                or not is_uuid(d.get('instance_id')) or type(d.get('port')) is not int or not 1 <= d['port'] <= 65535
                or not isinstance(d.get('token'), str) or not re.fullmatch(r'[0-9a-f]{64}', d['token'])):
            raise ChannelError('Claude channel discovery has invalid identity or connection fields. ' + START_HINT)
        if d['version'] == 2 and (type(d.get('peer_protocol')) is not int or d['peer_protocol'] != 1
                or not isinstance(d.get('project'), str) or not os.path.isabs(d['project'])
                or os.path.realpath(d['project']) != d['project']):
            raise ChannelError('Claude peer channel has invalid project or protocol.')
        keys = ('version', 'session_id', 'instance_id', 'port', 'token') + (('peer_protocol', 'project') if d['version'] == 2 else ())
        return {k: d[k] for k in keys}
    except (OSError, ValueError, TypeError):
        raise ChannelError('No readable private Claude channel is connected. ' + START_HINT) from None
    finally:
        if fd is not None:
            os.close(fd)
        for held in (session, folder):
            if held is not None:
                held.close()
