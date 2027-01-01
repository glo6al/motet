"""Commands for the standalone bridge package."""
import argparse
import json
import sqlite3
import sys

from duplum import storage
from duplum.service_config import OnlineStatusError



def main(argv=None, *, service=None, repoint=None, production=None, online=None):
    arguments = list(sys.argv[1:] if argv is None else argv)
    if arguments[:2] == ['storage', 'backup']:
        from duplum.cli import storage_backup
        return storage_backup.entrypoint(arguments[2:])
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    active_service = getattr(service, 'fixture', False) is True
    active_repoint = getattr(repoint, 'fixture', False) is True
    active_production = getattr(production, 'fixture', False) is True
    visible = ['storage']
    if active_service:
        visible.append('service')
    if active_repoint:
        visible.append('credentials')
    if active_production:
        visible.append('serve')
    commands = parser.add_subparsers(dest='command', required=True, metavar='{' + ','.join(visible) + '}')
    command = commands.add_parser('storage', allow_abbrev=False)
    actions = command.add_subparsers(dest='action', required=True)
    status = actions.add_parser('status', help='Inspect existing private records without changing them', allow_abbrev=False)
    status.add_argument('--state-dir', required=True)
    command = commands.add_parser('service', allow_abbrev=False)
    actions = command.add_subparsers(dest='action', required=True)
    for action in ('install', 'status', 'remove', 'stop', 'start'):
        actions.add_parser(action, allow_abbrev=False)
    command = commands.add_parser('credentials', allow_abbrev=False)
    actions = command.add_subparsers(dest='action', required=True)
    action = actions.add_parser('repoint', allow_abbrev=False)
    action.add_argument('--port', type=int)
    action.add_argument('--undo', action='store_true')
    command = commands.add_parser('serve', allow_abbrev=False)
    command.add_argument('--state-dir')
    command.add_argument('--port', type=int)
    args = parser.parse_args(argv)
    if args.command != 'storage':
        from duplum.service_config import COMMAND_DISABLED

        if args.command == 'service' and active_service:
            code, lines = service.run(args.action)
        elif args.command == 'credentials' and active_repoint:
            code, lines = repoint.run(args.port, undo=args.undo)
        elif args.command == 'serve' and active_production:
            code, lines = production.run(args.state_dir, args.port)
        else:
            code, lines = 1, (COMMAND_DISABLED,)
        status = active_service and args.command == 'service' and args.action == 'status'
        for line in lines:
            print(line, file=sys.stdout if status or not code else sys.stderr)
        return code
    try:
        try:
            report = storage.status(args.state_dir)
        except BlockingIOError:
            if online is None:
                raise
            report = online.records()
    except OnlineStatusError as error:
        print(str(error), file=sys.stderr)
        return 1
    except storage.StorageError as error:
        print(str(error), file=sys.stderr)
        return 1
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error):
        print('Duplum storage status could not verify the private records. Nothing was changed.', file=sys.stderr)
        return 1
    if report.get('move_row') == 'E16':
        print("Duplum's records are still kept with Motet's. They move at a later start.")
    elif report.get('move_row') == 'E32':
        print("The move of Duplum's records did not finish cleanly. They are checked when Motet next starts, "
              'and agent messaging is off until then.')
        if 'backup' in report:
            print('The backup made before the move is kept in:')
            print(report['backup'])
    else:
        print(json.dumps(report, sort_keys=True))
    return 0


if __name__ == '__main__':
    sys.exit(main())
