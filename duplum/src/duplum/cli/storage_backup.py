"""Backup command adapter; storage code supplies fixed result kinds only."""
import json
import os
import re
import sqlite3
import sys

from duplum.cli import backup_wording as wording


def add_parser(actions):
    parser = actions.add_parser('backup', allow_abbrev=False)
    parser.add_argument('--state-dir', required=True)
    parser.add_argument('--to')
    choices = parser.add_mutually_exclusive_group()
    choices.add_argument('--remove')
    choices.add_argument('--list', action='store_true')
    parser.add_argument('--json', action='store_true')
    return parser


def _sentences(kind, details):
    if kind == 'running':
        names = tuple(name for name in ('Motet', 'Duplum') if name in details.get('running', ()))
        return [wording.I5[names]] if names else [wording.I8]
    if kind == 'journal':
        return [wording.I7.get(details.get('program'), wording.I8)]
    if kind == 'space':
        values = [details.get('needed'), details.get('free')]
        return [wording.I3] + ([str(value) for value in values] if all(type(value) is int and value >= 0 for value in values) else [])
    if kind in ('missing', 'origin', 'marker', 'reader'):
        return [{'missing': wording.E14, 'origin': wording.E15, 'marker': wording.E15, 'reader': wording.E31}[kind], wording.I9]
    if kind == 'only_backup':
        return [wording.I14]
    if kind == 'newest_pre_move':
        return [wording.I15]
    if kind == 'interrupted':
        return [wording.I11]
    return [wording.I16.get(kind, wording.I8)]


def _safe_name(name):
    return isinstance(name, str) and re.fullmatch(r'[0-9]{8}T[0-9]{6}Z-(?:manual|pre-move)-[0-9a-f]{8}', name) is not None


def run(args):
    from duplum import backup
    events = []
    completed = None

    def event(kind, details):
        if kind == 'cleared_partial':
            events.append({'event': kind})
            if not args.json:
                print(wording.I10)
        elif kind == 'removed_backup' and _safe_name(details.get('name')):
            events.append({'event': kind, 'name': details['name']})
            if not args.json:
                print(wording.I12.format(name=details['name']))

    try:
        folder = args.to if args.to is not None else os.path.join(args.state_dir, 'backups')
        if args.list:
            # Listing has no approved prose yet; emit only manifest data.
            result = {'backups': backup.list_backups(folder)}
            completed = {'operation': 'list'}
        elif args.remove is not None:
            if not _safe_name(args.remove):
                raise backup.BackupError('not_backup')
            backup.remove_backup(folder, args.remove)
            result = {'removed': args.remove}
            completed = {'name': args.remove}
            if not args.json:
                print(wording.I13.format(name=args.remove))
        else:
            path = backup.make_backup(args.state_dir, to=args.to, on_event=event)
            result = {'backup': path, 'events': events}
            completed = {'backup': path}
            if not args.json:
                print(wording.I1)
                print(path)
        if args.json or args.list:
            print(json.dumps(result, sort_keys=True))
        return 0
    except KeyboardInterrupt:
        kind, details = 'interrupted', {}
    except backup.BackupError as error:
        kind, details = error.kind, error.details
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error):
        kind, details = 'verification', {}
    if completed is not None:
        print(json.dumps(dict(completed, error='output_unavailable', events=events), sort_keys=True), file=sys.stderr)
        return 1
    if kind == 'published_unconfirmed':
        print(json.dumps({'error': kind, 'folder': details.get('folder'), 'events': events}, sort_keys=True), file=sys.stderr)
        return 1
    if args.json:
        # Exception text and record contents are never output.
        result = {'error': kind, 'events': events}
        if kind == 'space':
            result['details'] = {key: details[key] for key in ('needed', 'free') if type(details.get(key)) is int and details[key] >= 0}
        elif kind == 'running':
            result['details'] = {'running': [name for name in ('Motet', 'Duplum') if name in details.get('running', ())]}
        elif kind == 'journal' and details.get('program') in ('Motet', 'Duplum'):
            result['details'] = {'program': details['program']}
        print(json.dumps(result, sort_keys=True), file=sys.stderr)
    else:
        for sentence in _sentences(kind, details):
            print(sentence, file=sys.stderr)
    return 1
