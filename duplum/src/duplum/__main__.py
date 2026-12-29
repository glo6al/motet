"""Commands for the standalone bridge package."""
import argparse
import json
import sqlite3
import sys

from duplum import storage


def main(argv=None, *, service=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    commands = parser.add_subparsers(dest='command', required=True)
    command = commands.add_parser('storage', allow_abbrev=False)
    actions = command.add_subparsers(dest='action', required=True)
    status = actions.add_parser('status', help='Inspect existing private records without changing them', allow_abbrev=False)
    status.add_argument('--state-dir', required=True)
    command = commands.add_parser('service', allow_abbrev=False)
    actions = command.add_subparsers(dest='action', required=True)
    for action in ('install', 'status', 'remove'):
        actions.add_parser(action, allow_abbrev=False)
    command = commands.add_parser('credentials', allow_abbrev=False)
    actions = command.add_subparsers(dest='action', required=True)
    repoint = actions.add_parser('repoint', allow_abbrev=False)
    repoint.add_argument('--port', type=int)
    repoint.add_argument('--undo', action='store_true')
    args = parser.parse_args(argv)
    if args.command != 'storage':
        from duplum.services import DORMANT

        code, lines = ((1, (DORMANT,)) if service is None or args.command != 'service'
                       else service.run(args.action))
        for line in lines:
            print(line, file=sys.stderr if code else sys.stdout)
        return code
    try:
        report = storage.status(args.state_dir)
    except storage.StorageError as error:
        print(str(error), file=sys.stderr)
        return 1
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error):
        print('Duplum storage status could not verify the private records. Nothing was changed.', file=sys.stderr)
        return 1
    print(json.dumps(report, sort_keys=True))
    return 0


if __name__ == '__main__':
    sys.exit(main())
