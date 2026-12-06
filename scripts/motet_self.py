#!/usr/bin/env python3
"""Preview and confirm Motet's self files, or read their history.

  install --from motet/       preview this release's templates
  activate FILE=N [...]       preview selected recorded versions
  repair --to N               preview a complete saved manifest

Repeat the same command with --confirm PLAN_ID to publish its checked preview.
Restart Motet afterwards to apply it. Existing working files are never replaced.

  sync                        preview separate copies of differing active text
  sync --confirm PLAN_ID      save those copies under .history/sync/ only

Read the copies and copy over what you choose, then run scan. Sync does not
change the active self and does not replace or recreate any working file.

  scan                        record direct edits; does not activate them
  history [FILE]              list versions and server changes without writes
  show FILE VERSION           print exact stored UTF-8 bytes, with no added newline
  check                       inspect disk eligibility, not the running process

FILE is a core .md name or skills/<name>.md. Versions accept 3, v3 or V3.
No command calls a model or restarts Motet.
"""
import argparse
import io
import json
import os
from pathlib import Path
import re
import sys

RELEASE_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(RELEASE_ROOT / 'src'))
import motet_self
import motet_self_changes
import motet_self_history as history
import motet_self_inspect
import officer_self


def _name(value):
    try:
        return history.check_name(value)
    except history.SelfError as error:
        raise argparse.ArgumentTypeError(str(error)) from None


def _version(value):
    try:
        return history.parse_version(value)
    except history.SelfError as error:
        raise argparse.ArgumentTypeError(str(error)) from None


def _assignment(value):
    if '=' not in value:
        raise argparse.ArgumentTypeError('Use FILE=N, such as IDENTITY.md=v2.')
    name, version = value.rsplit('=', 1)
    return _name(name), _version(version)


def _generation(value):
    if not re.fullmatch(r'[0-9]+', value):
        raise argparse.ArgumentTypeError('A manifest generation is a positive number, such as 1.')
    try:
        number = int(value)
    except ValueError:
        number = 0
    if number < 1:
        raise argparse.ArgumentTypeError('A manifest generation is a positive number, such as 1.')
    return number


def _plan_id(value):
    if not re.fullmatch(r'[0-9a-f]{64}', value):
        raise argparse.ArgumentTypeError('Use the complete plan ID printed by a fresh preview.')
    return value


def _source(value):
    if not value:
        raise argparse.ArgumentTypeError('Install needs a template folder.')
    return value


def _parser():
    parser = argparse.ArgumentParser(prog='motet_self.py', description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest='command', metavar='COMMAND', required=True)
    install = commands.add_parser('install', help="preview this release's templates")
    install.add_argument('--from', dest='source', required=True, type=_source, metavar='FOLDER')
    activate = commands.add_parser('activate', help='preview explicit recorded versions')
    activate.add_argument('changes', nargs='+', type=_assignment, metavar='FILE=N')
    repair = commands.add_parser('repair', help='preview a saved manifest as a new generation')
    repair.add_argument('--to', required=True, type=_generation, metavar='N')
    sync = commands.add_parser('sync', help='preview separate copies of differing active self text')
    for command in (install, activate, repair, sync):
        command.add_argument('--confirm', type=_plan_id, metavar='PLAN_ID',
                             help='publish only if the rebuilt preview still has this ID')
    commands.add_parser('scan', help='record direct edits without activating them')
    listing = commands.add_parser('history', help='read recorded versions')
    listing.add_argument('file', nargs='?', type=_name, metavar='FILE')
    show = commands.add_parser('show', help='print exact bytes of a recorded version')
    show.add_argument('file', type=_name, metavar='FILE')
    show.add_argument('version', type=_version, metavar='VERSION')
    commands.add_parser('check', help='read disk eligibility and repair candidates')
    return parser


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _preview(plan, *, home=None, release_root=None):
    data = plan.to_dict()
    one_c = True
    try:
        inspection = motet_self_inspect.check(home=home, release_root=release_root)
        one_c = (inspection.get('has_changes', False)
                 or data['highest_number'] > (inspection['highest_manifest'] or 0))
    except (OSError, history.SelfError, ValueError, TypeError):
        pass  # The general number label remains true when inspection is unavailable.
    committed = set()
    if data['operation'] == 'activate':
        try:
            with history.ActivationView(home) as view:
                view.refresh_checkpoint()
                expected = data['base_checkpoint']
                if (expected.get('kind') == 'file' and view.checkpoint['kind'] == 'file'
                        and view.checkpoint['sha256'] == expected.get('sha256')
                        and view.checkpoint_value is not None):
                    generation = view.checkpoint_value['generation']
                    record = motet_self_changes.verify_change(view, generation, committed=True, payload=False)
                    raw = history.read_at(view.manifests, 'm%d.json' % generation)
                    manifest = history.parse_manifest(raw, generation)
                    if (history.digest(raw) == record['manifest_sha256']
                            == view.checkpoint_value['manifest_sha256']):
                        roster = {item['name']: item['sha256'] for item in manifest['roster']}
                        committed = {(item['name'], item['sha256'], generation) for item in data['roster']
                                     if item['name'] in record['files'] and roster.get(item['name']) == item['sha256']}
                    view.refresh_checkpoint()
                    if view.checkpoint['kind'] != 'file' or view.checkpoint['sha256'] != expected['sha256']:
                        committed.clear()
        except (OSError, history.SelfError, ValueError, TypeError):
            committed.clear()  # Historical metadata alone cannot label current manifest bytes.
    print('Preview: ' + data['operation'])
    print('Plan ID: ' + data['id'])
    print('Arguments: ' + _json(data['args']))
    print('Base checkpoint: ' + _json(data['base_checkpoint']))
    print(('Highest number: ' if one_c else 'Highest manifest: ') + str(data['highest_number']))
    print('BUILT.md SHA-256: ' + data['built_sha256'])
    print('Roster:')
    for item in data['roster']:
        source = item['source']
        match = re.fullmatch(r'manifest ([1-9][0-9]*)', source)
        if match and (item['name'], item['sha256'], int(match.group(1))) in committed:
            source = 'generation %s (Motet)' % match.group(1)
        print('  %s  %s  %s' % (item['name'], item['sha256'], source))
    print('Changes:')
    if not data['changes']:
        print('  None.')
    for change in data['changes']:
        print('  %s %s' % (change['kind'], change['name']))
        print('    from: ' + _json(change['from']))
        print('    to: ' + _json(change['to']))
    print('Working copies:')
    for name, observed in sorted(data['working'].items()):
        print('  %s  %s' % (name, observed))
    print('Validation:')
    print(json.dumps(data['validation'], ensure_ascii=False, sort_keys=True, indent=2))
    for note in data['notes']:
        print(note)
    if data['refusals']:
        for refusal in data['refusals']:
            print(refusal, file=sys.stderr)
        return 1
    print('To confirm, repeat this command with --confirm ' + data['id'])
    return 0


def _result(result, *, home, release_root):
    data = result.to_dict()
    print('Saved self generation %d.' % data['generation'])
    print('Manifest SHA-256: ' + data['manifest_sha256'])
    if data['durable']:
        print('Restart Motet to apply.')
    else:
        print("Saved, but the disk didn't confirm it. Restart Motet; `check` shows which setting is in use.")
    previous = data['previous_generation']
    if data['previous_state'] == 'absent':
        print('Before this, Motet used its built-in prompt')
    else:
        valid = False
        if data['previous_state'] == 'valid' and type(previous) is int and previous > 0:
            try:
                valid = officer_self.verify_manifest(previous, home=home, release_root=release_root)['valid'] is True
            except (OSError, history.SelfError, ValueError, TypeError):
                pass
        if valid:
            print('To go back: repair --to %d' % previous)
        else:
            print("The earlier setting couldn't be read; `check` lists the manifests you can repair to.")
    return 0 if data['durable'] else 3


def _show(name, version, *, home):
    root = history.self_folder(home)
    if history.pending_change(root):
        raise history.SelfError("A change to Motet's self is pending; run scan to settle it.")
    record = history.read_version(root, name, version)
    output = getattr(sys.stdout, 'buffer', None)
    if output is None and isinstance(sys.stdout, (io.BufferedIOBase, io.RawIOBase)):
        output = sys.stdout
    if output is None:
        raise history.SelfError('This output cannot accept exact bytes; show needs a binary stdout stream.')
    sys.stdout.flush()
    if os.name == 'nt':
        try:
            descriptor = output.fileno()
        except (AttributeError, io.UnsupportedOperation):
            pass
        else:
            history.binary(descriptor)
    remaining = memoryview(record['content'].encode('utf-8'))
    while remaining:
        count = output.write(remaining)
        if type(count) is not int or count <= 0 or count > len(remaining):
            raise history.SelfError('The output did not accept the complete stored bytes.')
        remaining = remaining[count:]
    output.flush()


def _sync_preview(plan, *, home=None):
    data = plan.to_dict()
    print('Preview: sync')
    print('Active self generation: ' + str(data['generation']))
    print('Manifest SHA-256: ' + data['manifest_sha256'])
    if not data['files']:
        print('Nothing to copy. Your working files already match the active text.')
        return 0
    print('Plan ID: ' + data['id'])
    print('Unused copy folder: ' + os.path.abspath(os.path.join(history.self_folder(home), data['folder'])))
    print('Differing working copies:')
    for item in data['files']:
        print('  %s  active: %s  working: %s' % (item['name'], item['sha256'], item['working']))
    print('Your working files will be left untouched.')
    print('To confirm, repeat sync with --confirm ' + data['id'])
    return 0


def _sync_result(result):
    data = result.to_dict()
    print('Copy folder: ' + data['folder'])
    print('Files written:')
    for name in data['files']:
        print('  ' + name)
    if not data['files']:
        print('  None.')
    print('Your working files were left untouched.')
    print('Read these copies and copy over only what you choose. Then run scan to record your edits.')
    return 0


def _history(data):
    for name, rows in data['versions'].items():
        print(name)
        for row in rows:
            print('  v%-5d %s  %-5s  %s' % (row['version'], row['at'], row['author'], row['reason']))
    if data['changes'] or data.get('has_changes') or data.get('changes_notice'):
        print('Motet changes:')
    if data.get('changes_notice'):
        print('  ' + data['changes_notice'])
    for row in data['changes']:
        label = 'Generation %d' % row['generation']
        if row['status'] != 'unavailable':
            label += ' (Motet)'
        print('  %s: %s  %s' % (label, row['kind'] or 'self change', row['status']))
        print('    Files: ' + (', '.join(row['files']) or 'unavailable'))
        if row['reason']:
            print('    ' + row['reason'])


def _check(*, home, release_root):
    data = motet_self_inspect.check(home=home, release_root=release_root)
    print('Disk state: ' + data['disk_state'])
    if data['reason']:
        print(data['reason'])
    print('Checkpoint: ' + _json(data['checkpoint']))
    print('Highest manifest: ' + str(data['highest_manifest']))
    if (data.get('has_changes') or data['highest_number'] is None
            or data['highest_number'] > (data['highest_manifest'] or 0)):
        print('Highest number: ' + str(data['highest_number']))
    for item in data['manifests']:
        print('Manifest %d: %s' % (item['generation'], 'valid' if item['valid'] else 'unavailable'))
        print('  SHA-256: ' + str(item['manifest_sha256']))
        if item['reason']:
            print(item['reason'])
        print('  Validation: ' + _json(item['validation']))
    print('Working copies differing from active text:')
    if not data['working_differences']:
        print('  None.')
    for row in data['working_differences']:
        print('  %s  %s' % (row['name'], row['status']))
        if row['reason']:
            print('    ' + row['reason'])
    print('Sync folders:')
    for folder in data['sync_folders']:
        print('  ' + folder)
    if not data['sync_folders']:
        print('  None.')
    if data.get('sync_ignored'):
        print('Other sync entries left untouched:')
        for row in data['sync_ignored']:
            name = row['name']
            if not all(character.isprintable() for character in name):
                name = json.dumps(name, ensure_ascii=True)
            print('  %s: %s' % (name, row['reason']))
    print('Unfinished saves:')
    for row in data['unfinished_changes']:
        print('  Generation %d: %s' % (row['generation'], row['reason']))
    if not data['unfinished_changes']:
        print('  None.')
    print(data['runtime_state'])
    return 1 if data['disk_state'] == 'suspended' else 0


def main(argv=None, *, home=None, release_root=None):
    parser = _parser()
    args = parser.parse_args(argv)
    release_root = os.fspath(RELEASE_ROOT if release_root is None else release_root)
    if args.command == 'activate':
        changes = {}
        for name, number in args.changes:
            if name in changes:
                parser.error('Name each file only once, including equivalent separator spellings.')
            changes[name] = number
        operation_args = {'changes': changes}
    elif args.command == 'install':
        operation_args = {'source': args.source}
    elif args.command == 'repair':
        operation_args = {'to': args.to}
    try:
        if args.command in ('install', 'activate', 'repair'):
            if args.confirm is None:
                return _preview(motet_self.preview(args.command, operation_args, home=home, release_root=release_root),
                                home=home, release_root=release_root)
            return _result(motet_self.confirm(args.command, operation_args, args.confirm,
                                              home=home, release_root=release_root),
                           home=home, release_root=release_root)
        if args.command == 'sync':
            plan = motet_self.sync_preview(home=home, release_root=release_root)
            if args.confirm is not None and not plan.files and args.confirm != plan.id:
                raise history.SelfError('The sync preview changed; preview sync again before confirming.')
            if args.confirm is None or not plan.files:
                return _sync_preview(plan, home=home)
            return _sync_result(motet_self.sync_confirm(args.confirm, home=home, release_root=release_root))
        if args.command == 'scan':
            for name, status in motet_self.scan(home=home):
                print('%-32s %s' % (name, status))
        elif args.command == 'history':
            _history(motet_self_inspect.list_history(home=home, name=args.file))
        elif args.command == 'show':
            _show(args.file, args.version, home=home)
        elif args.command == 'check':
            return _check(home=home, release_root=release_root)
    except motet_self.PlanRefused as error:
        for refusal in error.refusals:
            print(refusal, file=sys.stderr)
        return 1
    except history.SelfError as error:
        print(str(error), file=sys.stderr)
        return 1
    except (OSError, UnicodeError, TypeError, ValueError):
        print('Motet could not finish this command. Run check before repeating a change.', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
