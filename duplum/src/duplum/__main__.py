"""Standalone storage commands."""
import argparse
import json
import sqlite3
import sys

from duplum import storage


class CommandParser(argparse.ArgumentParser):
    def format_help(self):
        return self.format_usage()

    def error(self, message):
        self.print_usage(sys.stderr)
        self.exit(2, 'invalid_arguments\n')


def main(argv=None):
    parser = CommandParser(prog='duplum', allow_abbrev=False)
    commands = parser.add_subparsers(dest='command', required=True)
    command = commands.add_parser('storage', allow_abbrev=False)
    actions = command.add_subparsers(dest='action', required=True)
    status = actions.add_parser('status', allow_abbrev=False)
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
