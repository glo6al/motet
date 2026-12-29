"""Backup command adapter; storage code supplies fixed result kinds only."""
from datetime import datetime
import json
import os
import re
import shlex
import sqlite3
import subprocess
import sys
from types import SimpleNamespace

from duplum.cli import backup_wording as wording


_USAGE = ('usage: duplum storage backup [-h] --state-dir FOLDER [--to FOLDER]\n'
          '                             [--remove NAME | --list] [--json]')


def _write_parser_text(text, error=False):
    streams = (sys.stderr, sys.stdout) if error else (sys.stdout, sys.stderr)
    for stream in streams:
        try:
            print(text, file=stream, flush=True)
            return True
        except (OSError, ValueError):
            pass
    return False


def _argument_error(message):
    _write_parser_text(_USAGE + '\nduplum storage backup: error: ' + message, error=True)
    raise SystemExit(2)


def parse_args(argv):
    """Parse this fixed command without constructing a library parser."""
    args = SimpleNamespace(state_dir=None, to=None, remove=None, list=False, json=False)
    values = {'--state-dir': 'state_dir', '--to': 'to', '--remove': 'remove'}
    flags = {'--list': 'list', '--json': 'json'}
    arguments = list(argv)
    action = None
    index = 0
    while index < len(arguments):
        token = arguments[index]
        index += 1
        option, separator, supplied = token.partition('=')
        if token in ('-h', '--help'):
            lines = [_USAGE, '', wording.I33, '', 'options:',
                     '  -h, --help          show this help message and exit',
                     '  --state-dir FOLDER  ' + wording.I33_STATE,
                     '  --to FOLDER         ' + wording.I33_TO,
                     '  --remove NAME       ' + wording.I33_REMOVE,
                     '  --list              ' + wording.I33_LIST,
                     '  --json              ' + wording.I33_JSON]
            raise SystemExit(0 if _write_parser_text('\n'.join(lines)) else 1)
        if token == '--' and index == len(arguments):
            break
        if option in values:
            if separator:
                value = supplied
            else:
                if index == len(arguments):
                    _argument_error('argument ' + option + ': expected one argument')
                value = arguments[index]
                if value != '-' and value.startswith('-') and not re.fullmatch(r'-(?:[0-9]+|[0-9]*\.[0-9]+)', value):
                    _argument_error('argument ' + option + ': expected one argument')
                index += 1
            if option == '--remove':
                if action is not None and action != option:
                    _argument_error('argument ' + option + ': not allowed with argument ' + action)
                action = option
            setattr(args, values[option], value)
        elif option in flags and not separator:
            if option == '--list':
                if action is not None and action != option:
                    _argument_error('argument ' + option + ': not allowed with argument ' + action)
                action = option
            setattr(args, flags[option], True)
        else:
            _argument_error('unrecognized arguments: ' + token)
    if args.state_dir is None:
        _argument_error('the following arguments are required: --state-dir')
    return args


def entrypoint(argv):
    return run(parse_args(argv))


def _amount(value, up, megabytes=False):
    unit = 1_000_000 if megabytes or value < 1_000_000_000 else 100_000_000
    count = (value + unit - 1) // unit if up else value // unit
    return '{} MB'.format(count) if unit == 1_000_000 else '{}.{} GB'.format(count // 10, count % 10)


def _space_lines(details):
    needed, free = details.get('needed'), details.get('free')
    if type(needed) is not int or needed < 0:
        return [wording.I3]
    amount = _amount(needed, True)
    if details.get('filled'):
        return [wording.I3, wording.SPACE_FILLED.format(needed=amount)]
    if type(free) is not int or free < 0:
        return [wording.I3]
    available = _amount(free, False)
    if amount == available:
        amount, available = _amount(needed, True, True), _amount(free, False, True)
    line = wording.SPACE_LOW.format(needed=amount) if free < 1_000_000 else wording.SPACE_LINE.format(needed=amount, free=available)
    return [wording.I3, line]


def _list_command(args):
    words = ['duplum', 'storage', 'backup', '--state-dir', args.state_dir, '--list']
    if args.to is not None:
        words.extend(['--to', args.to])
    return subprocess.list2cmdline(words) if os.name == 'nt' else shlex.join(words)


def _sentences(kind, details, args):
    if kind == 'restore_pending':
        return [wording.I25]
    if kind == 'running':
        names = tuple(name for name in ('Motet', 'Duplum') if name in details.get('running', ()))
        return [wording.I5[names]] if names else [wording.I8]
    if kind == 'journal':
        return [wording.I7.get(details.get('program'), wording.I8)]
    if kind == 'space':
        return _space_lines(details)
    if kind in ('missing', 'origin', 'marker', 'reader'):
        return [{'missing': wording.E14, 'origin': wording.E15, 'marker': wording.E15, 'reader': wording.E31}[kind], wording.I9]
    if kind == 'attachments_incomplete':
        return [wording.I36]
    if kind == 'only_backup':
        return [wording.I14]
    if kind == 'newest_pre_move':
        return [wording.I15]
    if kind == 'interrupted':
        return [wording.I11]
    fixed = {'source_overlap': wording.I16D, 'destination_missing': wording.I16E,
             'destination_link': wording.I16F, 'backup_busy': wording.I18,
             'destination_backup': wording.I16G, 'destination_inside_backup': wording.I16H}
    if kind in fixed:
        line = fixed[kind]
        if kind in ('destination_backup', 'destination_inside_backup'):
            return [line]
        ending = 'so nothing was removed.' if args.remove is not None else 'so it was not read.' if args.list else 'so no backup was made.'
        return [line.replace('so no backup was made.', ending)]
    if kind == 'managed_limit':
        return [wording.I37]
    if kind == 'managed_stray':
        paths = details.get('paths', ())
        return [wording.I17B] + [os.path.normpath(os.path.join(args.state_dir, *path.split('/'))) for path in paths[:1]]
    if kind == 'stray':
        paths = details.get('paths', ())
        return [wording.I17 if len(paths) == 1 else wording.I17_MANY] + [os.path.normpath(os.path.join(args.state_dir, *path.split('/'))) for path in paths]
    if kind == 'published_unconfirmed':
        return [wording.I30, _list_command(args)]
    if kind == 'remove_interrupted':
        return [wording.I31, _list_command(args)]
    if kind == 'damaged_backup':
        return [wording.I32, details['path']]
    if kind in ('private', 'local_disk'):
        line = wording.I16[kind]
        ending = 'so nothing was removed.' if args.remove is not None else 'so it was not read.' if args.list else 'so no backup was made.'
        return [line.replace('so no backup was made.', ending)]
    return [wording.I16['not_backup'] if kind == 'not_backup' and args.remove is not None else wording.I8]


def _safe_name(name):
    return isinstance(name, str) and re.fullmatch(r'[0-9]{8}T[0-9]{6}Z-(?:manual|pre-move)-[0-9a-f]{8}', name) is not None


def _listing(backup, folder, manifests):
    if not manifests:
        return [wording.I19B, folder]
    lines = [wording.I19_ONE if len(manifests) == 1 else wording.I19_MANY]
    months = ('Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec')
    for record in sorted(manifests, key=lambda item: item['ordinal'], reverse=True):
        damaged = ''
        try:
            backup.verify_backup(folder, record['name'])
        except backup.BackupError:
            damaged = wording.I19_DAMAGED
        date = datetime.fromisoformat(record['created'].replace('Z', '+00:00')).astimezone()
        when = '{} {} {} at {:02d}:{:02d}'.format(date.day, months[date.month - 1], date.year, date.hour, date.minute)
        if record.get('version') == 1:
            damaged = ''
        line = wording.I19_LINE.format(when=when, kind=wording.I19_PRE_MOVE if record['kind'] == 'pre-move' else wording.I19_MANUAL, damaged=damaged, name=record['name'])
        if record.get('version') == 1:
            line += ', ' + wording.I35_SUFFIX
        lines.append(line)
    return lines + [wording.I19_LOCATION_ONE if len(manifests) == 1 else wording.I19_LOCATION_MANY, folder]


def run(args):
    from duplum import backup
    events = []
    output_failed = False

    def emit(lines, error=False):
        nonlocal output_failed
        try:
            print('\n'.join(lines), file=sys.stderr if error else sys.stdout, flush=True)
        except (OSError, ValueError):
            output_failed = True
            if not error:
                try:
                    print('\n'.join(lines), file=sys.stderr, flush=True)
                except (OSError, ValueError):
                    pass

    def event(kind, details):
        if kind == 'cleared_partial':
            events.append({'event': kind})
            if not args.json:
                emit([wording.I10])
        elif kind in ('removed_backup', 'remove_interrupted') and _safe_name(details.get('name')):
            events.append({'event': kind, 'name': details['name']})

    try:
        folder = args.to if args.to is not None else os.path.normpath(os.path.join(args.state_dir, 'backups'))
        if args.list:
            result = {'backups': backup.list_backups(folder)}
            lines = [] if args.json else _listing(backup, folder, result['backups'])
        elif args.remove is not None:
            if not _safe_name(args.remove):
                raise backup.BackupError('not_backup')
            backup.remove_backup(folder, args.remove, state_dir=args.state_dir)
            result = {'removed': args.remove}
            lines = [wording.I13.format(name=args.remove)]
        else:
            path = backup.make_backup(args.state_dir, to=args.to, on_event=event)
            result = {'backup': path, 'events': events}
            lines = [wording.I1, path]
            for item in events:
                if item['event'] == 'removed_backup':
                    lines.append(wording.I12.format(name=item['name']))
                elif item['event'] == 'remove_interrupted':
                    lines.extend([wording.I31, _list_command(args)])
        emit([json.dumps(result, sort_keys=True)] if args.json else lines)
        return 1 if output_failed else 0
    except KeyboardInterrupt:
        kind, details = ('remove_interrupted' if args.remove is not None else 'interrupted'), {}
    except backup.BackupError as error:
        kind, details = error.kind, error.details
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error):
        kind, details = ('remove_interrupted' if args.remove is not None else 'verification'), {}
    if args.json:
        result = {'error': kind, 'events': events}
        if kind == 'published_unconfirmed':
            result['folder'] = details.get('folder')
        elif kind == 'space':
            result['details'] = {key: details[key] for key in ('needed', 'free') if type(details.get(key)) is int and details[key] >= 0}
        elif kind == 'running':
            result['details'] = {'running': [name for name in ('Motet', 'Duplum') if name in details.get('running', ())]}
        elif kind == 'journal' and details.get('program') in ('Motet', 'Duplum'):
            result['details'] = {'program': details['program']}
        emit([json.dumps(result, sort_keys=True)], error=True)
    else:
        emit(_sentences(kind, details, args), error=True)
    return 1
