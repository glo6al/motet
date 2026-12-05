"""Owner-only preview, confirmation and append-only history for Motet's self.

The runtime imports the read-only history/loader modules, never this writer.
All managed writes use held parents; existing working files are never replaced.
"""
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
import copy
import json
import os
from pathlib import Path
import re
import secrets
import stat
import time

import private_storage as storage
import motet_self_history as history
from motet_self_history import SelfError

LOCK = 'motet-self.lock'
CHECKPOINT = 'motet-activation.json'
PREFIXES = {'live': ('.motet-activation-',), 'sealed': ('.motet-sealed-',),
            'manifests': ('.motet-manifest-',), 'history': ('.tmp-',), 'versions': ('.tmp-',)}
ORPHAN = ('An earlier install saved manifest 1 without activating it; run repair --to 1, '
          'then confirm that new preview before restarting Motet.')
MOVE_CHECKPOINT = ('Move ~/.live-room/motet-activation.json aside yourself, then run repair again.')


@dataclass(frozen=True)
class Plan:
    id: str
    operation: str
    args: dict
    base_checkpoint: dict
    highest_manifest: int
    built_sha256: str
    roster: list
    changes: list
    working: dict
    notes: list
    validation: dict
    refusals: list

    def to_dict(self):
        return copy.deepcopy(vars(self))


@dataclass(frozen=True)
class Result:
    generation: int
    manifest_sha256: str
    previous_generation: object
    previous_state: str
    durable: bool

    def to_dict(self):
        return copy.deepcopy(vars(self))


class PlanRefused(SelfError):
    """The rebuilt, under-lock plan has policy refusals and cannot be published."""
    def __init__(self, plan):
        self.plan = plan
        self.refusals = tuple(plan.refusals)
        super().__init__('\n'.join(self.refusals))


def _json(raw):
    def pairs(items):
        value = {}
        for key, item in items:
            if key in value:
                raise ValueError('Duplicate JSON key')
            value[key] = item
        return value
    return json.loads(raw.decode('utf-8'), object_pairs_hook=pairs,
                      parse_constant=lambda value: (_ for _ in ()).throw(ValueError('Invalid JSON number')))


def _raw_fd(fd, limit):
    chunks, total = [], 0
    while True:
        chunk = os.read(fd, min(65536, limit + 1 - total))
        if not chunk:
            break
        chunks.append(chunk); total += len(chunk)
        if total > limit:
            raise SelfError('A self file is larger than Motet allows.')
    return b''.join(chunks)


def _raw(parent, name, limit=history.MAX_RECORD_BYTES, private=True):
    fd = parent.open(name, single_link=True, private=private)
    try:
        return _raw_fd(fd, limit)
    finally:
        os.close(fd)


def _exists(parent, name):
    try:
        parent.child_stat(name)
        return True
    except FileNotFoundError:
        return False


def _folder(stack, parent, name, create=False, writable=False):
    if create:
        try:
            parent.mkdir(name)
        except FileExistsError:
            pass
        parent.sync()
    try:
        return stack.enter_context(parent.folder(name, private=True, listing=True, writable=writable))
    except FileNotFoundError:
        return None


def _path_folder(stack, parent, parts, create=False, writable=False):
    current = parent
    for part in parts:
        current = _folder(stack, current, part, create=create, writable=writable)
        if current is None:
            return None
    return current


def _names(root, hist):
    """Observed working/history names and unexpected working roster entries."""
    names, extra = set(), []
    if root is None:
        return names, extra
    for name in root.names():
        if name in ('.history', 'skills'):
            continue
        try:
            names.add(history.check_name(name))
        except SelfError:
            extra.append(name)
    with ExitStack() as stack:
        for parent in (root, hist):
            if parent is None:
                continue
            if parent is hist:
                for name in history.CORE_FILES:
                    if _exists(parent, name): names.add(name)
            child = _folder(stack, parent, 'skills')
            if child is not None:
                for name in child.names():
                    try: names.add(history.check_name('skills/' + name))
                    except SelfError: extra.append('skills/' + name)
    return names, sorted(set(extra))


def _working_bytes(root, name):
    if root is None:
        return None
    with ExitStack() as stack:
        parts = name.split('/')
        folder = _path_folder(stack, root, parts[:-1])
        if folder is None:
            return None
        try: raw = _raw(folder, parts[-1], history.MAX_FILE_BYTES)
        except FileNotFoundError: return None
        return raw


def _working(root, name):
    raw = _working_bytes(root, name)
    return None if raw is None else history.decode_text(raw)


def _records(hist, name):
    if hist is None:
        return []
    with ExitStack() as stack:
        folder = _path_folder(stack, hist, name.split('/'))
        if folder is None:
            return []
        history.verify_leftovers(folder, ('.tmp-',))
        entries = folder.names()
        if any(not (entry == history.LATEST or entry.startswith('.tmp-') or re.fullmatch(r'v[0-9]{6}\.json', entry)) for entry in entries):
            raise SelfError('An unexpected history entry of %s was left unchanged.' % name)
        numbers = sorted(int(name[1:7]) for name in entries if re.fullmatch(r'v[0-9]{6}\.json', name))
        if numbers != list(range(1, len(numbers) + 1)):
            raise SelfError('The history of %s is incomplete; nothing was changed.' % name)
        if not numbers:
            if _exists(folder, history.LATEST):
                raise SelfError('The latest-version marker of %s is damaged.' % name)
            return []
        latest = history.parse_latest(_raw(folder, history.LATEST, 4096), name)
        result, previous = [], None
        for number in numbers:
            raw = _raw(folder, history.version_file(number))
            record = history.parse_record(raw, name, number)
            if record['previous'] != previous:
                raise SelfError('The history of %s is damaged.' % name)
            previous = history.digest(raw)
            result.append((record, previous))
        if latest['version'] != numbers[-1] or latest['record'] != previous:
            raise SelfError('The history of %s does not match its latest-version marker.' % name)
        return result


def _release_root(root):
    return os.path.abspath(os.fspath(root or Path(__file__).resolve().parents[1]))


def _read_release(release_root):
    try:
        with storage.open_folder(os.path.join(release_root, 'motet'), listing=True) as folder:
            raw = _raw(folder, 'TEMPLATE_DIGESTS.json', 4 * 1024 * 1024, private=False)
            catalog = _json(raw)
            if (not isinstance(catalog, dict) or set(catalog) != {'schema', 'release', 'current', 'shipped'}
                    or type(catalog['schema']) is not int or catalog['schema'] != 1
                    or not isinstance(catalog['release'], str) or not catalog['release']
                    or not isinstance(catalog['current'], dict) or not isinstance(catalog['shipped'], dict)):
                raise ValueError('catalog')
            for name, value in catalog['current'].items():
                if history.check_name(name) != name or not re.fullmatch('[0-9a-f]{64}', value):
                    raise ValueError('catalog')
                if value not in catalog['shipped'].get(name, []):
                    raise ValueError('catalog')
            if not set(history.CORE_FILES) <= set(catalog['current']):
                raise ValueError('catalog')
            for values in catalog['shipped'].values():
                if (not isinstance(values, list) or not values
                        or any(not isinstance(x, str) or not re.fullmatch('[0-9a-f]{64}', x) for x in values)):
                    raise ValueError('catalog')
            built = _raw(folder, 'BUILT.md', history.MAX_FILE_BYTES, private=False)
            built_text = history.decode_text(built)
            return catalog, built, built_text
    except (OSError, ValueError, TypeError, KeyError) as error:
        raise SelfError('This release\'s template catalog or BUILT.md cannot be read.') from None


def _source(source, catalog):
    """Read only current template names, never source-supplied metadata."""
    try:
        with storage.open_folder(source, listing=True) as folder:
            names = {name for name in history.CORE_FILES if _exists(folder, name)}
            if _exists(folder, 'skills'):
                with folder.folder('skills', listing=True) as skills:
                    for name in skills.names():
                        if history.skill_name(name): names.add('skills/' + name)
            if names != set(catalog['current']):
                raise SelfError("That isn't this release's template folder.")
            result = {}
            for name in sorted(catalog['current']):
                with ExitStack() as stack:
                    parts = name.split('/')
                    child = folder
                    for part in parts[:-1]:
                        child = stack.enter_context(child.folder(part, listing=True))
                    raw = _raw(child, parts[-1], history.MAX_FILE_BYTES, private=False)
                if history.digest(raw) != catalog['current'][name]:
                    raise SelfError("That isn't this release's template folder.")
                result[name] = history.decode_text(raw)
            return result
    except (OSError, ValueError):
        raise SelfError("That isn't this release's template folder.") from None


def _args(operation, args):
    if not isinstance(args, dict): raise SelfError('Command arguments must be an object.')
    if operation == 'install' and set(args) == {'source'}:
        if not isinstance(args['source'], str) or not args['source']:
            raise SelfError('Install needs a template folder.')
        return {'source': os.path.normcase(os.path.abspath(args['source']))}
    if operation == 'activate' and set(args) == {'changes'} and isinstance(args['changes'], dict):
        changes = {}
        for name, number in args['changes'].items():
            normalized = history.check_name(name)
            if normalized in changes:
                raise SelfError('Name each file only once.')
            changes[normalized] = history.parse_version(number)
        return {'changes': changes}
    if operation == 'repair' and set(args) == {'to'} and type(args['to']) is int and args['to'] > 0:
        return {'to': args['to']}
    raise SelfError('Choose install, activate or repair with its exact arguments.')


def _base(view):
    if view.checkpoint['kind'] == 'blocked':
        raise SelfError(MOVE_CHECKPOINT)
    base_checkpoint = ({'kind': 'absent'} if view.checkpoint['kind'] == 'absent'
                       else {'kind': 'file', 'sha256': view.checkpoint['sha256']})
    value = view.checkpoint_value
    if value is None or view.manifests is None or view.sealed is None:
        return base_checkpoint, None, None
    try:
        manifest, digest, texts = history.read_manifest(view.manifests, view.sealed, value['generation'])
        if digest != value['manifest_sha256']:
            raise SelfError('The checkpoint does not match its manifest.')
        return base_checkpoint, manifest, texts
    except (SelfError, OSError, ValueError):
        return base_checkpoint, None, None


def _preview(operation, args, home, release_root):
    import officer_prompt
    catalog, built_raw, built = _read_release(release_root)
    refusals, notes, texts, roster = [], [], {}, []
    validation = officer_prompt.empty_validation()
    with history.ActivationView(home) as view:
        base_checkpoint, base, base_texts = _base(view)
        old = {entry['name']: entry for entry in base['roster']} if base else {}
        observed, extra = _names(view.self_folder, view.history)
        working_bytes = {name: _working_bytes(view.self_folder, name) for name in sorted(observed | set(old))}
        working = {name: history.digest(raw) if raw is not None else 'absent' for name, raw in working_bytes.items()}
        if extra:
            notes.append('Extra working entries: ' + ', '.join(extra))
        pending = view.history is not None and _exists(view.history, history.PENDING)
        if operation != 'repair' and pending:
            refusals.append('Run scan first to settle the pending history record.')
        if operation == 'install':
            try: texts = _source(args['source'], catalog)
            except SelfError as error: refusals.append(str(error))
            if texts:
                if base is None:
                    if view.highest_manifest:
                        refusals.append(ORPHAN if view.checkpoint_value is None and view.highest_manifest == 1
                                        else 'The earlier setting cannot be read; preview repair --to %d.' % view.highest_manifest)
                    elif view.self_folder is not None:
                        if extra or observed != set(texts):
                            refusals.append('The working roster must exactly match this release\'s templates.')
                        for name, text in texts.items():
                            records = [] if pending else _records(view.history, name)
                            if working.get(name) != history.sha256(text) or not records or records[-1][0]['content'] != text:
                                refusals.append('%s differs from the template or latest recorded version; copy the template and run scan first.' % name)
                else:
                    for name in sorted(set(old) | set(texts)):
                        active = old.get(name, {}).get('sha256')
                        shipped = catalog['shipped'].get(name, [])
                        records = [] if pending else _records(view.history, name)
                        latest = records[-1][0]['sha256'] if records else None
                        current = working.get(name, 'absent')
                        if ((active is not None and active not in shipped)
                                or (current != 'absent' and current not in shipped and current != active)
                                or (latest is not None and latest not in shipped and latest != active)):
                            refusals.append('%s holds an owner edit; the refresh stopped.' % name)
                roster = [{'name': name, 'sha256': history.sha256(text), 'source': 'template'} for name, text in sorted(texts.items())]
        elif operation == 'activate':
            if not args['changes']: refusals.append('Name at least one file and recorded version.')
            if base is None:
                refusals.append('Install before activating recorded versions; repair an unreadable setting first.')
            else:
                texts = dict(base_texts)
                roster = [dict(item, source='manifest %d' % base['generation']) for item in base['roster']]
                for name, number in sorted(args['changes'].items()):
                    if name not in old:
                        refusals.append('%s is outside the installed roster; use install to add a file.' % name); continue
                    records = [] if pending else _records(view.history, name)
                    if number > len(records):
                        refusals.append('There is no version %d of %s.' % (number, name)); continue
                    if working.get(name, 'absent') != 'absent' and (not records or working[name] != records[-1][0]['sha256']):
                        refusals.append('%s has unscanned text; run scan first.' % name); continue
                    text = records[number - 1][0]['content']; texts[name] = text
                    for entry in roster:
                        if entry['name'] == name: entry.update(sha256=history.sha256(text), source='version %d' % number)
        else:
            try:
                if view.manifests is None or view.sealed is None: raise SelfError('There is no manifest to repair.')
                target, _, texts = history.read_manifest(view.manifests, view.sealed, args['to'])
                roster = [dict(entry, source='manifest %d' % args['to']) for entry in target['roster']]
            except (SelfError, OSError) as error:
                refusals.append(str(error) if isinstance(error, SelfError) else 'That manifest cannot be read.')
        for name in sorted(set(texts) - set(working)):
            raw = _working_bytes(view.self_folder, name)
            working[name] = history.digest(raw) if raw is not None else 'absent'
        if texts:
            try: validation = officer_prompt.validate_candidate(texts, built)
            except ValueError as error: refusals.append(str(error))
            for name, text in texts.items():
                sealed_bytes = history.canonical({'schema': 1, 'sha256': history.sha256(text), 'content': text}) + b'\n'
                if len(sealed_bytes) > history.MAX_RECORD_BYTES:
                    refusals.append('%s exceeds the sealed-record size limit.' % name)
            candidate_manifest = {'schema': 1, 'generation': view.highest_manifest + 1,
                                  'roster': [{'name': item['name'], 'sha256': item['sha256']} for item in roster],
                                  'built_sha256': history.digest(built_raw), 'built_release': catalog['release']}
            if len(history.canonical(candidate_manifest)) + 1 > history.MAX_RECORD_BYTES:
                refusals.append('The candidate manifest is larger than Motet allows.')
        new = {entry['name']: entry for entry in roster}
        changes = []
        for name in sorted(set(old) | set(new)):
            before, after = old.get(name), new.get(name)
            if before is not None and after is not None and before['sha256'] == after['sha256']: continue
            def entry(value, source):
                return None if value is None else {'sha256': value['sha256'], 'source': value.get('source', source)}
            changes.append({'name': name, 'kind': 'added' if before is None else 'removed' if after is None else 'changed',
                            'from': entry(before, 'manifest %d' % base['generation'] if base else ''),
                            'to': entry(after, '')})
        for item in roster:
            if working.get(item['name']) not in ('absent', item['sha256']):
                notes.append('Your working %s holds different text from what Motet will use.' % item['name'])
        if refusals:
            validation['ok'] = False
        data = dict(operation=operation, args=args, base_checkpoint=base_checkpoint,
                    highest_manifest=view.highest_manifest, built_sha256=history.digest(built_raw),
                    roster=roster, changes=changes, working=working, notes=notes, validation=validation)
        plan = Plan(id=history.digest(history.canonical(data)), refusals=list(dict.fromkeys(refusals)), **data)
        previous_generation = view.checkpoint_value['generation'] if view.checkpoint_value else None
        previous_state = 'absent' if view.checkpoint['kind'] == 'absent' else 'valid' if base else 'unreadable'
    return plan, texts, catalog, previous_generation, previous_state


def preview(operation, args, *, home=None, release_root=None):
    try:
        args = _args(operation, args)
        return _preview(operation, args, home, _release_root(release_root))[0]
    except (OSError, ValueError, TypeError) as error:
        raise SelfError('The self files or release inputs cannot be read; nothing was changed.') from None


def _remove(parent, name):
    result = parent.remove(name, lambda fd: True)
    if result not in ('removed', 'absent'):
        raise SelfError('A temporary self-file entry could not be removed safely.')


def _clean(parent, prefixes, stage=False):
    for name in parent.names():
        match = next((prefix for prefix in prefixes if name.startswith(prefix)), None)
        if match is None: continue
        suffix = name[len(match):]
        if not re.fullmatch('[a-z0-9_-]+', suffix):
            raise SelfError('An unsafe temporary self-file name was left unchanged.')
        info = parent.child_stat(name)
        if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400:
            raise SelfError('A temporary self-file link was left unchanged.')
        if stage:
            with parent.folder(name, private=True, listing=True, writable=True) as folder:
                _remove_tree(folder)
            parent.rmdir(name)
        else:
            fd = parent.open(name, single_link=True, private=True); os.close(fd)
            _remove(parent, name)
    parent.sync()


def _remove_tree(folder):
    for name in folder.names():
        info = folder.child_stat(name)
        if stat.S_ISDIR(info.st_mode) and not getattr(info, 'st_file_attributes', 0) & 0x400:
            with folder.folder(name, private=True, listing=True, writable=True) as child:
                _remove_tree(child)
            folder.rmdir(name)
        else:
            fd = folder.open(name, private=True, single_link=True); os.close(fd)
            _remove(folder, name)
    folder.sync()


@contextmanager
def _writer(home, activation=True):
    home = os.fspath(home or os.path.expanduser('~'))
    anchor = storage.anchored(os.path.join(home, '.live-room'))
    with ExitStack() as stack:
        parent = stack.enter_context(storage.open_folder(os.path.dirname(anchor), listing=True, writable=True))
        live = _folder(stack, parent, '.live-room', create=True, writable=True)
        parent.sync()
        lock = live.open_or_create(LOCK)
        stack.callback(storage.close_lock, lock)
        if not storage.try_lock(lock): raise SelfError('Another self-file command is running.')
        root = _folder(stack, live, 'motet-self', writable=True)
        hist = _folder(stack, root, '.history', create=True, writable=True) if root is not None else None
        if hist is not None:
            old_lock = hist.open_or_create('.lock'); stack.callback(storage.close_lock, old_lock)
            if not storage.try_lock(old_lock): raise SelfError('Another self-file command is running.')
        _clean(live, PREFIXES['live'])
        _clean(live, ('.motet-self-install-',), stage=True)
        sealed = manifests = None
        if hist is not None:
            _clean(hist, PREFIXES['history'])
            tracked, _ = _names(root, hist)
            for name in sorted(tracked):
                version_folder = _path_folder(stack, hist, name.split('/'), writable=True)
                if version_folder is not None: _clean(version_folder, PREFIXES['versions'])
            sealed = _folder(stack, hist, 'sealed', create=activation, writable=True)
            manifests = _folder(stack, hist, 'manifests', create=activation, writable=True)
            if sealed is not None: _clean(sealed, PREFIXES['sealed'])
            if manifests is not None: _clean(manifests, PREFIXES['manifests'])
        yield parent, live, root, hist, sealed, manifests


def _sync_chain(parent, live, root, hist, sealed=None, manifests=None, root_name='motet-self'):
    for owner, name, child in ((parent, '.live-room', live), (live, root_name, root),
                               (root, '.history', hist), (hist, 'sealed', sealed), (hist, 'manifests', manifests)):
        if owner is not None and child is not None:
            if not os.path.samestat(owner.child_stat(name), child.stat()):
                raise SelfError('A self-file parent moved during the command; nothing was redirected.')
    for folder in (sealed, manifests, hist, root, live, parent):
        if folder is not None: folder.sync()


def _publish(parent, name, data, prefix, replace=False, published=None):
    fd, temporary = storage.create_temp(parent, prefix)
    try:
        try:
            history.binary(fd)
            view = memoryview(data)
            while view: view = view[os.write(fd, view):]
            storage.sync_file(fd)
        finally:
            os.close(fd)
        if replace:
            storage.replace_child(parent, temporary, parent, name)
        else:
            try: storage.publish_no_replace(parent, temporary, parent, name)
            except FileExistsError:
                try: fd = parent.open_existing_rw(name)
                except (SelfError, OSError):
                    raise SelfError('A stored record at %s is damaged; move that entry aside manually before a fresh preview.' %
                                    ('.history/sealed/' + name if prefix == '.motet-sealed-' else name)) from None
                try:
                    try: existing = _raw_fd(fd, max(len(data), history.MAX_RECORD_BYTES))
                    except (SelfError, OSError):
                        raise SelfError('A stored record at %s is damaged; move that entry aside manually before a fresh preview.' %
                                        ('.history/sealed/' + name if prefix == '.motet-sealed-' else name)) from None
                    if existing != data:
                        raise SelfError('A stored record at %s is damaged; move that entry aside manually before a fresh preview.' %
                                        ('.history/sealed/' + name if prefix == '.motet-sealed-' else name))
                    if published is not None:
                        published()                          # this complete final name is already visible
                        published = None
                    storage.sync_file(fd)
                finally:
                    os.close(fd)
                _remove(parent, temporary)
        temporary = None
        if published is not None: published()
        parent.sync()
    finally:
        if temporary is not None:
            try: _remove(parent, temporary)
            except (OSError, SelfError): pass


def _record(name, number, previous, content, reason):
    return json.dumps({'schema': 1, 'file': name, 'version': number, 'previous': previous, 'author': 'owner',
                       'at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()), 'reason': reason,
                       'sha256': history.sha256(content), 'content': content}, ensure_ascii=False, indent=1).encode() + b'\n'


def _version_folder(stack, hist, name):
    return _path_folder(stack, hist, name.split('/'), create=True, writable=True)


def _history_write(hist, name, records, content, reason):
    number = len(records) + 1
    if number > history.MAX_VERSIONS: raise SelfError('This file has reached its version limit.')
    data = _record(name, number, records[-1][1] if records else None, content, reason)
    if len(data) > history.MAX_RECORD_BYTES: raise SelfError('That file is larger than Motet allows.')
    with ExitStack() as stack:
        folder = _version_folder(stack, hist, name)
        _publish(hist, history.PENDING, data, '.tmp-')
        _publish(folder, history.version_file(number), data, '.tmp-')
        marker = json.dumps({'file': name, 'version': number, 'record': history.digest(data)}).encode() + b'\n'
        _publish(folder, history.LATEST, marker, '.tmp-', replace=True)
        _remove(hist, history.PENDING); hist.sync()
    return number


def _recover(hist, root):
    if not _exists(hist, history.PENDING): return
    raw = _raw(hist, history.PENDING)
    try:
        value = _json(raw); name = history.check_name(value['file']); number = value['version']
        record = history.parse_record(raw, name, number)
    except (ValueError, KeyError, TypeError, SelfError):
        raise SelfError('The pending record is damaged; move .history/.pending.json aside by hand.') from None
    with ExitStack() as stack:
        folder = _version_folder(stack, hist, name)
        filename = history.version_file(number)
        if _exists(folder, filename):
            if _raw(folder, filename) != raw: raise SelfError('The pending record does not match history.')
            committed = True
        else:
            records = _records(hist, name)
            current = _working(root, name)
            committed = (len(records) == number - 1 and record['previous'] == (records[-1][1] if records else None)
                         and current is not None and history.sha256(current) == record['sha256'])
            if committed: _publish(folder, filename, raw, '.tmp-')
        if committed:
            marker = json.dumps({'file': name, 'version': number, 'record': history.digest(raw)}).encode() + b'\n'
            _publish(folder, history.LATEST, marker, '.tmp-', replace=True)
        _remove(hist, history.PENDING); hist.sync()


def _fresh(parent, live, texts, manifest, manifest_data, published):
    building = '.motet-self-install-' + secrets.token_hex(16)
    live.mkdir(building)
    with ExitStack() as stack:
        root = stack.enter_context(live.folder(building, private=True, listing=True, writable=True))
        hist = _folder(stack, root, '.history', create=True, writable=True)
        initial_lock = hist.open_or_create('.lock'); os.close(initial_lock)
        sealed = _folder(stack, hist, 'sealed', create=True, writable=True)
        manifests = _folder(stack, hist, 'manifests', create=True, writable=True)
        for name, text in texts.items():
            with ExitStack() as working_stack:
                parts = name.split('/')
                place = _path_folder(working_stack, root, parts[:-1], create=True, writable=True)
                _publish(place, parts[-1], text.encode(), '.tmp-')
            _history_write(hist, name, [], text, 'installed by install')
            sealed_data = history.canonical({'schema': 1, 'sha256': history.sha256(text), 'content': text}) + b'\n'
            _publish(sealed, history.sha256(text) + '.json', sealed_data, '.motet-sealed-')
        _publish(manifests, 'm%d.json' % manifest['generation'], manifest_data, '.motet-manifest-')
        # All staging descendants close before the final folder rename (Windows).
        _sync_chain(parent, live, root, hist, sealed, manifests, root_name=building)
    storage.publish_no_replace(live, building, live, 'motet-self')
    published()
    live.sync(); parent.sync()


def confirm(operation, args, plan_id, *, home=None, release_root=None):
    args = _args(operation, args); release_root = _release_root(release_root)
    published, fresh_install = None, False
    try:
        with _writer(home) as held:
            parent, live, root, hist, sealed, manifests = held
            plan, texts, catalog, previous, previous_state = _preview(operation, args, home, release_root)
            if plan.refusals: raise PlanRefused(plan)
            if not isinstance(plan_id, str) or plan.id != plan_id:
                raise SelfError('The preview changed; preview this command again before confirming.')
            generation = plan.highest_manifest + 1
            manifest = {'schema': 1, 'generation': generation,
                        'roster': [{'name': e['name'], 'sha256': e['sha256']} for e in plan.roster],
                        'built_sha256': plan.built_sha256, 'built_release': catalog['release']}
            manifest_data = history.canonical(manifest) + b'\n'
            manifest_sha256 = history.digest(manifest_data)
            def manifest_published():
                nonlocal published
                published = generation
            if root is None:
                fresh_install = operation == 'install'
                _fresh(parent, live, texts, manifest, manifest_data, manifest_published)
            else:
                _sync_chain(*held)
                for name, text in texts.items():
                    data = history.canonical({'schema': 1, 'sha256': history.sha256(text), 'content': text}) + b'\n'
                    _publish(sealed, history.sha256(text) + '.json', data, '.motet-sealed-')
                _publish(manifests, 'm%d.json' % generation, manifest_data, '.motet-manifest-', published=manifest_published)
                _sync_chain(*held)
            _sync_chain(*held)
            checkpoint = history.canonical({'generation': generation, 'manifest_sha256': manifest_sha256}) + b'\n'
            # Unlike other publication, the checkpoint sync has an explicit Result.
            fd, temporary = storage.create_temp(live, '.motet-activation-')
            try:
                try:
                    with os.fdopen(fd, 'wb') as stream:
                        stream.write(checkpoint); stream.flush(); storage.sync_file(stream.fileno())
                except BaseException:
                    raise
                storage.replace_child(live, temporary, live, CHECKPOINT)
                temporary = None
                try: live.sync()
                except OSError: return Result(generation, manifest_sha256, previous, previous_state, False)
            finally:
                if temporary is not None:
                    try: _remove(live, temporary)
                    except (OSError, SelfError): pass
            return Result(generation, manifest_sha256, previous, previous_state, True)
    except PlanRefused:
        raise
    except (OSError, ValueError, SelfError) as error:
        message = (str(error) if isinstance(error, SelfError) else
                   'Publication is unsupported on this filesystem.' if isinstance(error, storage.PublicationUnsupported)
                   else 'The self files could not be saved.')
        if published is not None:
            if fresh_install and published == 1:
                message += ' ' + ORPHAN
            else:
                message += (' A manifest was saved but activation did not finish. Before restarting Motet, preview and '
                            'confirm the same command again, or preview and confirm repair --to %d.' % published)
        raise SelfError(message) from None


def scan(home=None):
    """Record owner edits without changing a working file, manifest or checkpoint."""
    results = []
    try:
        with _writer(home, activation=False) as held:
            parent, live, root, hist, sealed, manifests = held
            if root is None: raise SelfError('Install before scanning self files.')
            _recover(hist, root)
            names, extra = _names(root, hist)
            if extra: raise SelfError('Unexpected working entries: ' + ', '.join(extra))
            plan = []
            for name in sorted(names):
                records = _records(hist, name); current = _working(root, name)
                status = 'missing' if current is None else 'new' if not records else ('unchanged' if history.sha256(current) == records[-1][0]['sha256'] else 'recorded')
                plan.append((name, status, records, current))
            _sync_chain(*held)
            for name, status, records, text in plan:
                if status in ('new', 'recorded'):
                    number = _history_write(hist, name, records, text, 'found by scan' if status == 'new' else 'edited directly by the owner')
                    status += ' v%d' % number
                results.append((name, status))
            _sync_chain(*held)
        return results
    except (OSError, ValueError) as error:
        raise SelfError('The self files could not be scanned; earlier completed records were kept.') from None
