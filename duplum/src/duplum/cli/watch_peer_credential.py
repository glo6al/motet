#!/usr/bin/env python3
"""Print one Motet bridge credential for the bridge adapter, after Motet's own privacy checks. Windows only in use.

Node cannot read a Windows access list, so on Windows duplum/connector/peer.mjs runs this script (with ``-I``)
instead of opening its credential file itself. The file is read through watch_peer.read_credential, which on Windows
uses private_storage's no-link walk: the folders above Motet's state folder are resolved once, then the state
folder, the credential folder and the file are opened by handle, each relative to the folder above, never through a
link or junction, and the folders' and the file's owner and protected this-user/SYSTEM access list (and the file's
single name) are checked on the opened handles. On macOS and Linux it checks owner and mode instead. Only a
shared-service credential (version 2) is printed, as one line of JSON on standard output. A refusal prints one
fixed line on standard error, never a path or the file's contents.

Usage: python -I duplum/src/duplum/cli/watch_peer_credential.py <absolute path to the credential file>
"""
import json
import os
from pathlib import Path
import sys

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    __package__ = "duplum.cli"

REFUSED = 'Motet bridge credential refused: it must be a private shared-service credential file owned by you.'


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    try:
        if len(argv) != 1 or not os.path.isabs(argv[0]) or os.path.abspath(argv[0]) != argv[0]:
            raise ValueError()
        from duplum.cli import watch_peer
        credential = watch_peer.read_credential(argv[0])
        if credential.get('version') != 2:
            raise ValueError()
    except Exception:
        print(REFUSED, file=sys.stderr)
        return 1
    sys.stdout.write(json.dumps(credential, sort_keys=True, separators=(',', ':')) + '\n')
    return 0


if __name__ == '__main__':
    sys.exit(main())
