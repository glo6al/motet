"""Read-only, digest-bound server transitions and per-generation notes ownership."""
import re
from contextlib import contextmanager

import motet_self_history as history
from motet_self_history import SelfError

_RECORD = re.compile(r'([gco])([1-9][0-9]*)\.json\Z')
_SHA = re.compile(r'[a-f0-9]{64}\Z')
TITLE = "## Motet's own notes"


def section(text):
    """Exact trailing section bytes; parsing its grammar belongs to the shared gate."""
    lines = text.splitlines(keepends=True)
    positions = [i for i, line in enumerate(lines) if line.rstrip('\r\n') == TITLE]
    if len(positions) != 1:
        return None
    return ''.join(lines[positions[0]:])


@contextmanager
def folder(view):
    if view.history is None:
        yield None
        return
    try:
        held = view.history.folder('changes', private=True, listing=True)
    except FileNotFoundError:
        yield None
        return
    with held:
        yield held


def highest_number(view):
    numbers = list(view.numbers)
    with folder(view) as held:
        if held is not None:
            history.verify_leftovers(held, ('.motet-change-',))
            for name in held.names():
                if history._temp_name(name, ('.motet-change-',)):
                    continue
                match = _RECORD.fullmatch(name)
                if not match:
                    raise SelfError('An unrecognized change record was left unchanged.')
                fd = held.open(name, private=True, single_link=True)
                import os
                os.close(fd)
                numbers.append(int(match.group(2)))
    if view.history is not None:
        try:
            held = view.history.folder('writethrough', private=True, listing=True)
        except FileNotFoundError:
            held = None
        if held is not None:
            with held:
                for name in held.names():
                    if not re.fullmatch(r'[1-9][0-9]*', name):
                        raise SelfError('An unrecognized write-through record was left unchanged.')
                    with held.folder(name, private=True):
                        numbers.append(int(name))
    return max(numbers, default=0)


def read(view, prefix, generation, optional=False):
    with folder(view) as held:
        if held is None:
            if optional:
                return None
            raise SelfError('A self-change record is missing.')
        try:
            return history.parse_json(history.read_at(held, '%s%d.json' % (prefix, generation)))
        except FileNotFoundError:
            if optional:
                return None
            raise SelfError('A self-change record is missing.') from None


def _sha(value):
    return isinstance(value, str) and _SHA.fullmatch(value) is not None


def _id(value, nullable=False):
    return (value is None and nullable) or (isinstance(value, str) and 0 < len(value) <= 200
                                            and not any(ord(c) < 32 for c in value))


def _change_value(view, generation):
    with folder(view) as held:
        if held is None:
            raise SelfError('A self-change record is missing.')
        raw = history.read_at(held, 'g%d.json' % generation)
    value = history.parse_json(raw)
    keys = {'schema', 'generation', 'kind', 'manifest_sha256', 'base', 'request_id', 'card_id', 'op_id', 'files'}
    if (not isinstance(value, dict) or set(value) != keys or type(value['schema']) is not int or value['schema'] != 1
            or type(value['generation']) is not int or value['generation'] != generation
            or value['kind'] not in ('change', 'apply', 'undo') or not _sha(value['manifest_sha256'])
            or not _id(value['request_id']) or not _id(value['op_id']) or not _id(value['card_id'], True)
            or not isinstance(value['base'], dict) or set(value['base']) != {'generation', 'manifest_sha256'}
            or type(value['base']['generation']) is not int or not 0 < value['base']['generation'] < generation
            or not _sha(value['base']['manifest_sha256']) or not isinstance(value['files'], dict) or not value['files']):
        raise SelfError('A self-change record is damaged.')
    for name, entry in value['files'].items():
        if (history.check_name(name) != name or not isinstance(entry, dict)
                or set(entry) != {'from', 'to', 'notes_sha256'} or not _sha(entry['from']) or not _sha(entry['to'])
                or entry['notes_sha256'] is not None and not _sha(entry['notes_sha256'])):
            raise SelfError('A self-change has invalid file metadata.')
    return value, raw


def _commit_marker(view, generation, value, raw):
    marker = read(view, 'c', generation)
    expected = {'schema': 1, 'generation': generation, 'manifest_sha256': value['manifest_sha256'],
                'change_sha256': history.digest(raw)}
    if marker != expected or type(marker.get('schema')) is not int or type(marker.get('generation')) is not int:
        raise SelfError('A self-change commit marker is damaged.')


def committed_binding(view, generation):
    """Historical outcome proof only; never supplies an activation or Undo payload."""
    value, raw = _change_value(view, generation)
    _commit_marker(view, generation, value, raw)
    return value


def verify_change(view, generation, committed=False, *, payload=True):
    value, raw = _change_value(view, generation)
    base_raw = history.read_at(view.manifests, 'm%d.json' % value['base']['generation'])
    base, base_sha = history.parse_manifest(base_raw, value['base']['generation']), history.digest(base_raw)
    manifest_raw = history.read_at(view.manifests, 'm%d.json' % generation)
    manifest, manifest_sha = history.parse_manifest(manifest_raw, generation), history.digest(manifest_raw)
    texts = history.read_manifest(view.manifests, view.sealed, generation)[2] if payload else {}
    if base_sha != value['base']['manifest_sha256'] or manifest_sha != value['manifest_sha256']:
        raise SelfError('A self-change does not match its manifests.')
    before = {item['name']: item['sha256'] for item in base['roster']}
    after = {item['name']: item['sha256'] for item in manifest['roster']}
    if set(before) != set(after) or set(value['files']) != {name for name in before if before[name] != after[name]}:
        raise SelfError('A self-change has an invalid file roster.')
    for name, entry in value['files'].items():
        if (not isinstance(entry, dict) or set(entry) != {'from', 'to', 'notes_sha256'}
                or entry['from'] != before.get(name) or entry['to'] != after.get(name)
                or entry['notes_sha256'] is not None and not _sha(entry['notes_sha256'])):
            raise SelfError('A self-change has an invalid file digest.')
        if payload and entry['notes_sha256'] is not None:
            notes = section(texts[name])
            if notes is None or history.sha256(notes) != entry['notes_sha256']:
                raise SelfError('A self-change has invalid notes provenance.')
    if committed:
        _commit_marker(view, generation, value, raw)
    return value


def recorded_ownership(view, generation, texts):
    value = read(view, 'o', generation, optional=True)
    if value is None:
        return {name: None for name in texts}
    if (not isinstance(value, dict) or set(value) != {'schema', 'generation', 'owned'}
            or type(value['schema']) is not int or value['schema'] != 1 or type(value['generation']) is not int
            or value['generation'] != generation or not isinstance(value['owned'], dict) or set(value['owned']) != set(texts)):
        raise SelfError('The notes ownership record is damaged.')
    for number in value['owned'].values():
        if number is not None and (type(number) is not int or not 0 < number <= generation):
            raise SelfError('The notes ownership record is damaged.')
    return dict(value['owned'])


def read_ownership(view, generation, texts, *, pending_generation=None):
    value = {'owned': recorded_ownership(view, generation, texts)}
    for name, number in value['owned'].items():
        if number is None:
            continue
        if type(number) is not int or not 0 < number <= generation:
            raise SelfError('The notes ownership record is damaged.')
        change = verify_change(view, number, committed=number != pending_generation, payload=False)
        entry = change['files'].get(name)
        notes = section(texts[name])
        if (not entry or entry['notes_sha256'] is None
                or notes is None or history.sha256(notes) != entry['notes_sha256']):
            value['owned'][name] = None
    return value['owned']


def orphan_numbers(view):
    checkpoint = view.checkpoint_value
    if checkpoint is None:
        return ()
    found = []
    for number in view.numbers:
        if number <= checkpoint['generation']:
            continue
        try:
            if read(view, 'c', number, optional=True) is not None:
                continue
            change = verify_change(view, number)
            if change['base'] == checkpoint:
                found.append(number)
        except (SelfError, OSError, ValueError):
            continue
    return tuple(found)
