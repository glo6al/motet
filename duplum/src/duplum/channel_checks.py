"""Shared legacy-channel identity refusal and private-file checks."""
import os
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
