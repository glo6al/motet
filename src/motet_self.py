"""Owner-only preview, confirmation and append-only history for Motet's self.

Server transitions and owner confirmations share activation-only recovery.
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
import motet_self_changes as change_records
import motet_self_gate as gate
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
    highest_number: int
    highest_manifest: int
    built_sha256: str
    roster: list
    changes: list
    working: dict
    notes: list
    validation: dict
    owned: dict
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


def _is_committed_motet_text(view, name, digest):
    """Attribute wording only to a verified change's own matching file text."""
    try:
        with change_records.folder(view) as place:
            if place is None:
                return False
            numbers = []
            with place.iter_names() as entries:
                for count, entry in enumerate(entries, 1):
                    if count > 10000:
                        return False
                    match = re.fullmatch(r'c([1-9][0-9]*)\.json', entry)
                    if match is not None:
                        numbers.append(int(match.group(1)))
        for number in sorted(numbers, reverse=True):
            try:
                record = change_records.verify_change(view, number, committed=True, payload=False)
                if record['files'].get(name, {}).get('to') == digest:
                    return True
            except (OSError, SelfError, ValueError, TypeError, UnicodeError):
                continue  # Incomplete provenance never supplies an author label.
    except (OSError, SelfError, ValueError, TypeError, UnicodeError):
        pass
    return False


def _preview(operation, args, home, release_root):
    import officer_prompt
    catalog, built_raw, built = _read_release(release_root)
    refusals, notes, texts, roster, recorded_owned = [], [], {}, [], {}
    validation = officer_prompt.empty_validation()
    with history.ActivationView(home) as view:
        base_checkpoint, base, base_texts = _base(view)
        highest = change_records.highest_number(view)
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
                            if active is not None and active not in shipped and _is_committed_motet_text(view, name, active):
                                refusals.append('%s holds a change Motet made; Undo it or activate a version before refreshing.' % name)
                            else:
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
            try:
                import officer_self
                if operation == 'repair':
                    candidate_owned = change_records.read_ownership(view, args['to'], texts)
                    recorded_owned = change_records.recorded_ownership(view, args['to'], texts)
                else:
                    candidate_owned = change_records.read_ownership(view, base['generation'], base_texts) if base else {}
                    recorded_owned = change_records.recorded_ownership(view, base['generation'], base_texts) if base else {}
                    recorded_owned = {name: recorded_owned.get(name) for name in texts}
                    candidate_owned = {name: candidate_owned.get(name) for name in texts}
                    for name in (texts if operation == 'install' else args['changes']):
                        if name in candidate_owned:
                            candidate_owned[name] = None
                            recorded_owned[name] = None
                rendered = officer_self.snapshot_from_verified(highest + 1, '0' * 64, texts, built, owned=candidate_owned, home=home)
                validation = officer_self._thaw(rendered.validation)
            except (ValueError, SelfError) as error: refusals.append(str(error))
            for name, text in texts.items():
                sealed_bytes = history.canonical({'schema': 1, 'sha256': history.sha256(text), 'content': text}) + b'\n'
                if len(sealed_bytes) > history.MAX_RECORD_BYTES:
                    refusals.append('%s exceeds the sealed-record size limit.' % name)
            candidate_manifest = {'schema': 1, 'generation': highest + 1,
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
                    highest_number=highest, highest_manifest=highest, built_sha256=history.digest(built_raw),
                    roster=roster, changes=changes, working=working, notes=notes, validation=validation, owned=recorded_owned)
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


def _take_lock(fd, wait):
    deadline = time.monotonic() + (5.0 if wait else 0)
    while not storage.try_lock(fd):
        if time.monotonic() >= deadline:
            raise SelfError('Another self-file command is running.')
        time.sleep(min(0.05, max(0, deadline - time.monotonic())))


@contextmanager
def _writer(home, activation=True, wait=False, cleanup=True):
    home = os.fspath(home or os.path.expanduser('~'))
    anchor = storage.anchored(os.path.join(home, '.live-room'))
    with ExitStack() as stack:
        parent = stack.enter_context(storage.open_folder(os.path.dirname(anchor), listing=True, writable=True))
        live = _folder(stack, parent, '.live-room', create=True, writable=True)
        parent.sync()
        lock = live.open_or_create(LOCK)
        stack.callback(storage.close_lock, lock)
        _take_lock(lock, wait)
        root = _folder(stack, live, 'motet-self', writable=True)
        hist = _folder(stack, root, '.history', create=activation or cleanup, writable=True) if root is not None else None
        if hist is not None:
            old_lock = hist.open_or_create('.lock'); stack.callback(storage.close_lock, old_lock)
            _take_lock(old_lock, wait)
        if cleanup:
            _clean(live, PREFIXES['live'])
            _clean(live, ('.motet-self-install-',), stage=True)
        sealed = manifests = None
        if hist is not None:
            if cleanup:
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
        changes = _folder(stack, hist, 'changes', create=True, writable=True)
        _publish(changes, 'o%d.json' % manifest['generation'],
                 history.canonical({'schema': 1, 'generation': manifest['generation'],
                                    'owned': {name: None for name in texts}}) + b'\n', '.motet-change-')
        changes.sync(); hist.sync()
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
            _reconcile_held(held, home=home, release_root=release_root)
            plan, texts, catalog, previous, previous_state = _preview(operation, args, home, release_root)
            if plan.refusals: raise PlanRefused(plan)
            if not isinstance(plan_id, str) or plan.id != plan_id:
                raise SelfError('The preview changed; preview this command again before confirming.')
            generation = plan.highest_number + 1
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
                _publish_owned(hist, generation, plan.owned)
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
            _reconcile_held(held, home=home)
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


def _publish_owned(hist, generation, owned):
    with ExitStack() as stack:
        place = _folder(stack, hist, 'changes', create=True, writable=True)
        _publish(place, 'o%d.json' % generation,
                 history.canonical({'schema': 1, 'generation': generation, 'owned': owned}) + b'\n', '.motet-change-')
        if not os.path.samestat(hist.child_stat('changes'), place.stat()):
            raise SelfError('The change-record folder moved; nothing was redirected.')
        place.sync(); hist.sync()


def _change_record(hist, prefix, generation, value):
    with ExitStack() as stack:
        place = _folder(stack, hist, 'changes', create=True, writable=True)
        if not os.path.samestat(hist.child_stat('changes'), place.stat()):
            raise SelfError('The change-record folder moved; nothing was redirected.')
        raw = history.canonical(value) + b'\n'
        if len(raw) > history.MAX_RECORD_BYTES:
            raise SelfError('The self-change record is larger than Motet allows.')
        _publish(place, '%s%d.json' % (prefix, generation), raw, '.motet-change-')
        if not os.path.samestat(hist.child_stat('changes'), place.stat()):
            raise SelfError('The change-record folder moved; nothing was redirected.')
        place.sync(); hist.sync()
        return history.digest(raw)


def _marker(held, view, generation):
    change = change_records.verify_change(view, generation)
    with change_records.folder(view) as place:
        raw = history.read_at(place, 'g%d.json' % generation)
    marker = {'schema': 1, 'generation': generation, 'manifest_sha256': change['manifest_sha256'],
              'change_sha256': history.digest(raw)}
    _change_record(held[3], 'c', generation, marker)
    return change


def _committed_records(view, damaged=None):
    with change_records.folder(view) as place:
        numbers = [] if place is None else sorted(int(name[1:-5]) for name in place.names()
                                                 if re.fullmatch(r'c[1-9][0-9]*\.json', name))
    records = []
    for number in numbers:
        try:
            records.append(change_records.committed_binding(view, number))
        except (SelfError, OSError, ValueError, UnicodeError):
            if damaged is None:
                raise  # Replay callers still need complete historical outcome proof.
            # Historical outcomes are not activation proof. A damaged entry
            # must not block a confirmed repair of an unrelated generation.
            damaged.append(number)
    return records


def _reconcile_held(held, *, home=None, release_root=None, runtime=None, settle=None):
    """Activation-only recovery. The caller owns both writer locks throughout."""
    import officer_self
    parent, live, root, hist, sealed, manifests = held
    report = {'valid': False, 'valid_active': False, 'snapshot': None, 'generation': None,
              'manifest_sha256': None, 'committed': [], 'damaged_committed': [], 'orphans': [], 'reason': ''}
    _clean(live, PREFIXES['live'])
    _sync_chain(*held)
    if hist is not None:
        from motet_self_sync import cleanup
        cleanup(hist)
        with ExitStack() as stack:
            place = _folder(stack, hist, 'changes', writable=True)
            if place is not None:
                _clean(place, ('.motet-change-',))
                place.sync(); hist.sync()
    with history.ActivationView(home, writable=True, held_home=parent, held_live=live) as view:
        view.refresh_checkpoint()
        change_records.highest_number(view)  # unsafe names never become reusable numbers
        if view.checkpoint['kind'] == 'absent' and not view.numbers:
            report.update(snapshot=officer_self.Snapshot('legacy', _home=home))
            return report
        checkpoint = view.checkpoint_value
        pinnable = False
        try:
            if checkpoint is None:
                raise SelfError(view.checkpoint['reason'] or 'An activation manifest exists without its checkpoint; run repair.')
            generation = checkpoint['generation']
            manifest, manifest_sha, texts = history.read_manifest(view.manifests, view.sealed, generation)
            if manifest_sha != checkpoint['manifest_sha256']:
                raise SelfError('The checkpoint does not match its manifest; run repair.')
            g = change_records.read(view, 'g', generation, optional=True)
            if g is None:
                with change_records.folder(view) as place:
                    if place is not None and any(_exists(place, '%s%d.json' % (prefix, generation)) for prefix in ('g', 'c')):
                        raise SelfError('The current self-change record is missing or damaged; run repair.')
            recovered = None
            needs_marker = False
            if g is not None:
                g = change_records.verify_change(view, generation)
                if g['manifest_sha256'] != manifest_sha:
                    raise SelfError('The checkpoint does not match the self-change record; run repair.')
                marker = change_records.read(view, 'c', generation, optional=True)
                needs_marker = marker is None
                recovered = g if needs_marker else change_records.verify_change(view, generation, committed=True)
            orphans = change_records.orphan_numbers(view)
            ordinary = set(view.numbers) - set(orphans)
            if any(number > generation for number in ordinary):
                raise SelfError('A newer self manifest exists than the checkpoint; run repair.')
            built = runtime.snapshot.built_text if runtime is not None else officer_self.read_built(release_root)
            owned = change_records.read_ownership(view, generation, texts, pending_generation=generation if needs_marker else None)
            snapshot = officer_self.snapshot_from_verified(generation, manifest_sha, texts, built, owned=owned, home=home)
            if needs_marker:
                _marker(held, view, generation)
            report.update(valid=True, valid_active=True, generation=generation, manifest_sha256=manifest_sha,
                          snapshot=snapshot, orphans=list(orphans))
            pinnable = (runtime is not None and recovered is not None and
                        (_base_identity(runtime.snapshot) == recovered['base'] or
                         _base_identity(runtime.snapshot) == checkpoint))
        except (SelfError, FileNotFoundError, ValueError, UnicodeError) as error:
            report.update(valid=False, valid_active=False, snapshot=None)
            pinnable = False
            # Report-only states preserve 1b repair: no marker or pin is made for an invalid checkpoint.
            report['reason'] = str(error)
        # Gather each historical proof once, after recovering any current marker.
        # Invalid history is reported, never supplied to settlement or used to pin.
        report['committed'] = _committed_records(view, report['damaged_committed'])
        if settle is not None:
            settle(report['committed'], report['snapshot'] if pinnable else None)
        if pinnable:
            runtime.pin_verified(report['snapshot'], recovered)
        return report


def reconcile(*, home=None, release_root=None, runtime=None, settle=None):
    """Recover only managed activation records, never editable working/history files."""
    import officer_self
    # Startup in a fresh home is still legacy and performs no writes.
    with officer_self._held_live(home) as (_, live):
        if live is None:
            return {'valid': False, 'valid_active': False, 'snapshot': officer_self.Snapshot('legacy', _home=home),
                    'committed': [], 'orphans': [], 'reason': '', 'generation': None, 'manifest_sha256': None}
    with _writer(home, activation=False, wait=True, cleanup=False) as held:
        return _reconcile_held(held, home=home, release_root=release_root, runtime=runtime, settle=settle)


def _base_identity(base):
    if hasattr(base, 'running_generation'):
        base = {'generation': base.running_generation, 'manifest_sha256': base.manifest_sha256}
    if (not isinstance(base, dict) or set(base) != {'generation', 'manifest_sha256'}
            or type(base['generation']) is not int or base['generation'] < 1 or not change_records._sha(base['manifest_sha256'])):
        raise SelfError('The self-change has no valid pinned base.')
    return dict(base)


def publication_absent(op_id, base, *, home=None, held=None):
    """Read only the failed writer's original held chain; never trust a replacement.

    The seventh member is the pre-authorization changes hold, or an explicit
    None proving that directory was absent. Without this authority, fail closed.
    """
    try:
        base = _base_identity(base)
        if not change_records._id(op_id) or held is None or len(held) != 7:
            return False
        parent, live, root, hist, sealed, manifests, changes = held
        if any(folder is None for folder in (parent, live, root, hist, sealed, manifests)):
            return False
        chain = ((parent, '.live-room', live), (live, 'motet-self', root),
                 (root, '.history', hist), (hist, 'sealed', sealed),
                 (hist, 'manifests', manifests), (hist, 'changes', changes))
        def unchanged():
            for owner, name, child in chain:
                if child is None:
                    if _exists(owner, name):
                        return False
                elif not os.path.samestat(owner.child_stat(name), child.stat()):
                    return False
            return True
        if not unchanged():
            return False
        with history.ActivationView(home, held_home=parent, held_live=live) as view:
            # A transient pathname replacement must not become read authority,
            # even if the original names are restored before the final check.
            for opened, original in ((view.self_folder, root), (view.history, hist),
                                     (view.sealed, sealed), (view.manifests, manifests)):
                if opened is None or not os.path.samestat(opened.stat(), original.stat()):
                    return False
            view.refresh_checkpoint()
            if view.checkpoint_value != base:
                return False
            _, manifest_sha, _ = history.read_manifest(manifests, sealed, base['generation'])
            if manifest_sha != base['manifest_sha256']:
                return False
            if changes is not None:
                history.verify_leftovers(changes, ('.motet-change-',))
                keys = {'schema', 'generation', 'kind', 'manifest_sha256', 'base', 'request_id', 'card_id', 'op_id', 'files'}
                for name in changes.names():
                    if history._temp_name(name, ('.motet-change-',)):
                        continue
                    match = re.fullmatch(r'([gco])([1-9][0-9]*)\.json', name)
                    if match is None:
                        return False
                    if match.group(1) != 'g':
                        descriptor = changes.open(name, private=True, single_link=True)
                        os.close(descriptor)
                        continue
                    # Read the captured changes descriptor, never reopen its name.
                    value = history.parse_json(history.read_at(changes, name))
                    generation = int(match.group(2))
                    if (not isinstance(value, dict) or set(value) != keys
                            or type(value['schema']) is not int or value['schema'] != 1
                            or type(value['generation']) is not int or value['generation'] != generation
                            or value['kind'] not in ('change', 'apply', 'undo')
                            or not change_records._sha(value['manifest_sha256'])
                            or not change_records._id(value['request_id']) or not change_records._id(value['op_id'])
                            or not change_records._id(value['card_id'], True)
                            or not isinstance(value['base'], dict)
                            or set(value['base']) != {'generation', 'manifest_sha256'}
                            or type(value['base']['generation']) is not int
                            or not 0 < value['base']['generation'] < generation
                            or not change_records._sha(value['base']['manifest_sha256'])
                            or not isinstance(value['files'], dict) or not value['files']):
                        return False
                    for file, entry in value['files'].items():
                        if (history.check_name(file) != file or not isinstance(entry, dict)
                                or set(entry) != {'from', 'to', 'notes_sha256'}
                                or not change_records._sha(entry['from']) or not change_records._sha(entry['to'])
                                or entry['notes_sha256'] is not None and not change_records._sha(entry['notes_sha256'])):
                            return False
                    if value['op_id'] == op_id:
                        return False
            return unchanged()
    except (OSError, SelfError, ValueError, TypeError, UnicodeError):
        return False


def self_change(kind, files=None, *, base, runtime, request_id, op_id, card_id=None,
                generation=None, conflicts=(), home=None, release_root=None, settle=None, authorize=None, authorize_locked=None):
    """Publish one server transition; the owner-authenticated server supplies Apply consent.

    ``authorize_locked`` receives an absence-proof callback bound to these holds.
    Legacy ``authorize`` returns a reservation context manager yielding True for Apply.
    Its exit settles a definite refusal before the writer locks are released.
    It is the package-2 card reservation/validity boundary, not a model callback.
    ``settle`` atomically settles card/revision/unseen rows before a runtime pin.
    """
    import officer_self
    base = _base_identity(base)
    if kind not in ('change', 'apply', 'undo') or not change_records._id(request_id) or not change_records._id(op_id):
        raise SelfError('The self-change request is invalid.')
    if not change_records._id(card_id, True):
        raise SelfError('The self-change card is invalid.')
    with _writer(home, wait=True, cleanup=False) as held, ExitStack() as reservation:
        parent, live, root, hist, sealed, manifests = held
        report = _reconcile_held(held, home=home, release_root=release_root, runtime=runtime, settle=settle)
        if report['damaged_committed']:
            raise SelfError('The self-change history could not be verified; no change was made.')
        for record in report['committed']:
            if record['op_id'] == op_id:
                return dict(record, durable=True, replay=True)
        if not report['valid_active']:
            raise SelfError(report['reason'] or 'Install before changing the active self.')
        snapshot = report['snapshot']
        current = {'generation': snapshot.running_generation, 'manifest_sha256': snapshot.manifest_sha256}
        if current != base or _base_identity(runtime.snapshot) != base:
            raise SelfError('The self-change base moved; ask again before saving it.')
        texts = dict(snapshot.texts)
        with history.ActivationView(home, held_home=parent, held_live=live) as view:
            owned = change_records.recorded_ownership(view, snapshot.running_generation, texts)
            active_manifest = history.parse_manifest(history.read_at(view.manifests, 'm%d.json' % snapshot.running_generation), snapshot.running_generation)
        resolved_owned = dict(snapshot.owned)
        if kind == 'undo':
            if type(generation) is not int or generation < 1:
                raise SelfError('Name a committed change to undo.')
            with history.ActivationView(home, held_home=parent, held_live=live) as view:
                try:
                    target = change_records.verify_change(view, generation, committed=True)
                except (SelfError, OSError):
                    raise SelfError('That change has missing or damaged records; nothing was undone.') from None
                _, _, old_texts = history.read_manifest(view.manifests, view.sealed, target['base']['generation'])
                old_owned = change_records.recorded_ownership(view, target['base']['generation'], old_texts)
                old_resolved = change_records.read_ownership(view, target['base']['generation'], old_texts)
                files = {}
                for name, entry in target['files'].items():
                    if name not in texts or history.sha256(texts[name]) != entry['to']:
                        raise SelfError('That change has moved; nothing was undone.')
                    files[name] = old_texts[name]
                    owned[name] = old_owned[name]
                    resolved_owned[name] = old_resolved[name]
        if kind == 'apply' and callable(files):
            files = files()  # Resolve only after recovery and the under-lock op_id replay check.
        if not isinstance(files, dict) or not files or len(files) > len(texts):
            raise SelfError('Name the files and exact replacement text.')
        if kind == 'apply':
            if len(files) != 1 or not card_id or (authorize is None and authorize_locked is None):
                raise SelfError('This suggestion needs the owner\'s current Apply confirmation.')
            if authorize_locked is not None:
                if not callable(authorize_locked):
                    raise SelfError('This suggestion needs the owner\'s current Apply confirmation.')
                changes_hold = _folder(reservation, hist, 'changes')
                proof_held = (*held, changes_hold)
                consent = authorize_locked(lambda: publication_absent(op_id, base, home=home, held=proof_held))
            else:
                consent = authorize()
            if not hasattr(consent, '__enter__') or reservation.enter_context(consent) is not True:
                raise SelfError('This suggestion needs the owner\'s current Apply confirmation.')
        for name, text in files.items():
            if (name not in texts or history.check_name(name) != name or not isinstance(text, str)
                    or name.startswith('skills/') and name[7:-3] not in {card.skill for card in snapshot.bundle.skills}):
                raise SelfError('That file is outside the active self.')
            history.decode_text(text.encode('utf-8'))
            if kind == 'change' and (conflicts or not gate.check(name, texts[name], text,
                         owned=snapshot.owned.get(name) is not None, vocabulary=texts['VOCABULARY.md'])):
                raise SelfError('That change needs an Apply card.')
            if name.startswith('skills/'):
                from officer_instructions import _parse_skill
                before_card, after_card = _parse_skill(name[7:-3], texts[name]), _parse_skill(name[7:-3], text)
                if before_card.tools != after_card.tools:
                    raise SelfError('A skill\'s tools cannot change through a self edit.')
            if kind == 'apply':
                try:
                    old_body, _ = gate.split_notes(texts[name])
                    new_body, _ = gate.split_notes(text)
                    same_notes = texts[name][len(old_body):] == text[len(new_body):]
                except ValueError:
                    # The approved text remains body text when its layout is no
                    # longer a notes section; Apply must not acquire direct ownership.
                    same_notes = False
                if not same_notes:
                    owned[name] = None
                    resolved_owned[name] = None
        changed = {name: text for name, text in files.items() if text != texts[name]}
        if not changed:
            raise SelfError('The proposed text is already active.')
        candidate = dict(texts)
        candidate.update(changed)
        if any(len(text.encode('utf-8')) > history.MAX_FILE_BYTES for text in candidate.values()):
            raise SelfError('A self file exceeds the active file size limit.')
        built = runtime.snapshot.built_text
        built_raw = built.encode('utf-8')
        with history.ActivationView(home, held_home=parent, held_live=live) as view:
            number = change_records.highest_number(view) + 1
        for name in changed:
            if kind == 'change':
                owned[name] = number
                resolved_owned[name] = number
        # Use exactly the notes-separated prompt that the loader will pin.
        checked_owned = {name: owner if owner is not None and change_records.section(candidate[name]) else None
                         for name, owner in resolved_owned.items()}
        next_snapshot = officer_self.snapshot_from_verified(number, '0' * 64, candidate, built, owned=checked_owned, home=home)
        manifest = {'schema': 1, 'generation': number, 'roster': [{'name': name, 'sha256': history.sha256(text)}
                    for name, text in sorted(candidate.items())], 'built_sha256': history.digest(built_raw), 'built_release': active_manifest['built_release']}
        manifest_data = history.canonical(manifest) + b'\n'
        manifest_sha = history.digest(manifest_data)
        record = {'schema': 1, 'generation': number, 'kind': kind, 'manifest_sha256': manifest_sha, 'base': base,
                  'request_id': request_id, 'op_id': op_id, 'card_id': card_id,
                  'files': {name: {'from': history.sha256(texts[name]), 'to': history.sha256(text),
                            'notes_sha256': history.sha256(change_records.section(text)) if checked_owned[name] is not None and change_records.section(text) else None}
                            for name, text in changed.items()}}
        sealed_data = {history.sha256(text) + '.json': history.canonical({'schema': 1, 'sha256': history.sha256(text), 'content': text}) + b'\n' for text in candidate.values()}
        owned_data = history.canonical({'schema': 1, 'generation': number, 'owned': owned}) + b'\n'
        if any(len(data) > history.MAX_RECORD_BYTES for data in (*sealed_data.values(), manifest_data, history.canonical(record) + b'\n', owned_data)):
            raise SelfError('The self-change exceeds the managed record size limit.')
        for name, data in sealed_data.items():
            _publish(sealed, name, data, '.motet-sealed-')
        _change_record(hist, 'g', number, record)
        _publish_owned(hist, number, owned)
        _publish(manifests, 'm%d.json' % number, manifest_data, '.motet-manifest-')
        _sync_chain(*held)
        checkpoint = history.canonical({'generation': number, 'manifest_sha256': manifest_sha}) + b'\n'
        durable = _activation(held, checkpoint)
        if not durable:
            return dict(record, durable=False, replay=False)
        with history.ActivationView(home, held_home=parent, held_live=live) as view:
            _marker(held, view, number)
        next_snapshot = officer_self.snapshot_from_verified(number, manifest_sha, candidate, built, owned=checked_owned, home=home)
        if settle is not None:
            settle([record], next_snapshot)
        if runtime.pin_verified(next_snapshot, record) is not True:
            raise SelfError('The running self changed before it could be pinned.')
        return dict(record, durable=True, replay=False)


def _activation(held, data):
    parent, live, root, hist, sealed, manifests = held
    fd, temporary = storage.create_temp(live, '.motet-activation-')
    try:
        try:
            history.binary(fd)
            view = memoryview(data)
            while view: view = view[os.write(fd, view):]
            storage.sync_file(fd)
        finally:
            os.close(fd)
        storage.replace_child(live, temporary, live, CHECKPOINT)
        temporary = None
        try:
            live.sync()
        except OSError:
            return False
        return True
    finally:
        if temporary is not None:
            _remove(live, temporary)


def sync_preview(*, home=None, release_root=None):
    from motet_self_sync import preview
    return preview(home=home, release_root=release_root)


def sync_confirm(plan_id, *, home=None, release_root=None):
    from motet_self_sync import confirm
    return confirm(plan_id, home=home, release_root=release_root)
