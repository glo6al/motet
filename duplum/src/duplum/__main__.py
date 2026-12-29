"""Read-only storage inspection for the standalone bridge package."""
import argparse
import json
import sqlite3
import sys

from duplum import storage


class _BackupFormatter(argparse.HelpFormatter):
    def __init__(self, *args, **kwargs):
        if sys.version_info >= (3, 14):
            kwargs['color'] = False
        super().__init__(*args, **kwargs)


class _BackupParser(argparse.ArgumentParser):
    def __init__(self, *args, **kwargs):
        if sys.version_info >= (3, 14):
            kwargs['color'] = False
        kwargs['formatter_class'] = _BackupFormatter
        super().__init__(*args, **kwargs)


def main(argv=None):
    arguments = list(sys.argv[1:] if argv is None else argv)
    if arguments[:2] == ['storage', 'backup']:
        from duplum.cli import storage_backup
        backup_parser = _BackupParser(description=__doc__, allow_abbrev=False)
        backup_commands = backup_parser.add_subparsers(dest='command', required=True)
        backup_storage = backup_commands.add_parser('storage', allow_abbrev=False)
        backup_actions = backup_storage.add_subparsers(dest='action', required=True)
        storage_backup.add_parser(backup_actions)
        return storage_backup.run(backup_parser.parse_args(arguments))
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    commands = parser.add_subparsers(dest='command', required=True)
    command = commands.add_parser('storage', allow_abbrev=False)
    actions = command.add_subparsers(dest='action', required=True)
    status = actions.add_parser('status', help='Inspect existing private records without changing them', allow_abbrev=False)
    status.add_argument('--state-dir', required=True)
    args = parser.parse_args(argv)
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
