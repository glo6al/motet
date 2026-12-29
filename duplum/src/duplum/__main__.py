"""Read-only storage inspection for the standalone bridge package."""
import argparse
import json
import sqlite3
import sys

from duplum import storage


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    commands = parser.add_subparsers(dest='command', required=True)
    command = commands.add_parser('storage', allow_abbrev=False)
    actions = command.add_subparsers(dest='action', required=True)
    status = actions.add_parser('status', help='Inspect existing private records without changing them', allow_abbrev=False)
    status.add_argument('--state-dir', required=True)
    from duplum.cli import storage_backup
    storage_backup.add_parser(actions)
    args = parser.parse_args(argv)
    if args.action == 'backup':
        return storage_backup.run(args)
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
