"""Host attachment marker classifiers and the released compatibility notices."""
import _duplum_path
from duplum.attachment_marker import (CLEAR, MARKER, MAX_DEPTH, UNCERTAIN, lexical_payload_state,
                                      sqlite_marker_available, sqlite_payload_state)


SQLITE_UNAVAILABLE_MESSAGE = ('Sending files to agents is unavailable because this Python uses an older database library. '
                              'Install a newer Python and use it to restart Motet.')
LEGACY_MANAGED_UNAVAILABLE_MESSAGE = ("Sending files to agents is unavailable because Motet's Claude chats "
                                      "were first set up with an older Python. Ordinary messages still work.")
