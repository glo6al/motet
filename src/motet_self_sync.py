"""Owner-confirmed copies of active self text, beside immutable history.

Previews are read-only. The writer is imported only by confirmation; working
files, version records and the activation checkpoint are never written here.
"""
from contextlib import ExitStack
from dataclasses import dataclass
import copy
import os
import re
import stat

import private_storage as storage
import motet_self_history as history
from motet_self_history import SelfError

_TEMP = '.motet-sync-'
_NUMBER = re.compile(r'[1-9][0-9]*(?:-(?:[2-9]|[1-9][0-9]+))?\Z')
_MAX_ENTRIES = 10000


@dataclass(frozen=True)
class SyncPlan:
    id: str
    operation: str
    generation: int
    manifest_sha256: str
    base_checkpoint: dict
    folder: str
    files: list

    def to_dict(self):
        return copy.deepcopy(vars(self))


@dataclass(frozen=True)
class SyncResult:
    generation: int
    folder: str
    files: list
    durable: bool = True

    def to_dict(self):
        return copy.deepcopy(vars(self))


def _child(stack, parent, name, *, writable=False):
    if parent is None:
        return None
    try:
        parent.child_stat(name)
    except FileNotFoundError:
        return None
    return stack.enter_context(parent.folder(name, private=True, listing=True, writable=writable))


def _names(folder):
    if folder is None:
        return set()
    result = set()
    with folder.iter_names() as names:
        for count, name in enumerate(names, 1):
            if count > _MAX_ENTRIES:
                raise SelfError('Too many sync entries to check safely; remove old copies before trying again.')
            result.add(name)
    return result


def _working(root, name):
    with ExitStack() as stack:
        parent = root
        parts = history.check_name(name).split('/')
        for part in parts[:-1]:
            parent = _child(stack, parent, part)
            if parent is None:
                return 'absent'
        try:
            fd = parent.open(parts[-1], single_link=True, private=True)
        except FileNotFoundError:
            return 'absent'
        try:
            raw = bytearray()
            while len(raw) <= history.MAX_FILE_BYTES:
                part = os.read(fd, min(65536, history.MAX_FILE_BYTES + 1 - len(raw)))
                if not part:
                    break
                raw.extend(part)
            if len(raw) > history.MAX_FILE_BYTES:
                raise SelfError('A working copy is too large to compare safely.')
            return history.digest(bytes(raw))
        finally:
            os.close(fd)


def _plan(view, release_root):
    import officer_self
    import motet_self_changes
    checkpoint = view.checkpoint
    value = view.checkpoint_value
    if checkpoint['kind'] != 'file' or value is None:
        raise SelfError('Sync needs a verified active self generation; run check.')
    generation = value['generation']
    allowed = set(motet_self_changes.orphan_numbers(view))
    if any(number > generation and number not in allowed for number in view.numbers):
        raise SelfError('A newer unactivated self manifest exists; run check before syncing.')
    manifest, digest, texts, _, _, _ = officer_self._candidate(view, generation, release_root)
    if digest != value['manifest_sha256']:
        raise SelfError('The checkpoint does not match its manifest; run check before syncing.')
    files = []
    for item in manifest['roster']:
        working = _working(view.self_folder, item['name'])
        if working != item['sha256']:
            files.append(dict(name=item['name'], sha256=item['sha256'], working=working))
    with ExitStack() as stack:
        sync = _child(stack, view.history, 'sync')
        occupied = _names(sync)
    name, suffix = str(generation), 2
    while name in occupied:
        name = '%d-%d' % (generation, suffix)
        suffix += 1
    data = dict(operation='sync', generation=generation, manifest_sha256=digest,
                base_checkpoint={'kind': 'file', 'sha256': checkpoint['sha256']},
                folder='.history/sync/' + name, files=files)
    return SyncPlan(id=history.digest(history.canonical(data)), **data), texts


def preview(*, home=None, release_root=None):
    """List differences and one unused copy folder, without writes or locks."""
    try:
        with history.ActivationView(home) as view:
            return _plan(view, release_root)[0]
    except SelfError:
        raise
    except (OSError, ValueError, TypeError) as error:
        raise SelfError('The active self or its copies cannot be read safely; nothing was changed.') from None


def _cleanup(writer, hist):
    with ExitStack() as stack:
        sync = _child(stack, hist, 'sync', writable=True)
        if sync is None:
            return
        for name in sorted(_names(sync)):
            if _NUMBER.fullmatch(name) is None:
                continue
            info = sync.child_stat(name)
            if not stat.S_ISDIR(info.st_mode) or getattr(info, 'st_file_attributes', 0) & storage.REPARSE_POINT:
                continue                         # occupied names are never replaced or followed
            with sync.folder(name, private=True, listing=True, writable=True) as output:
                writer._clean(output, (_TEMP,))
                with ExitStack() as inner:
                    skills = _child(inner, output, 'skills', writable=True)
                    if skills is not None:
                        writer._clean(skills, (_TEMP,))
                output.sync()
        sync.sync()


def cleanup(hist):
    """Retire only reserved export temps while the caller holds writer locks.

    Complete copies and partial output folders stay in place. Reconciliation
    uses this same path at startup and before another managed operation.
    """
    import motet_self as writer
    _cleanup(writer, hist)


def _copy(parent, name, raw):
    descriptor, temporary = storage.create_temp(parent, _TEMP)
    try:
        history.binary(descriptor)
        remaining = memoryview(raw)
        while remaining:
            written = os.write(descriptor, remaining)
            if not isinstance(written, int) or written <= 0 or written > len(remaining):
                raise SelfError('A sync copy could not be written completely.')
            remaining = remaining[written:]
        storage.sync_file(descriptor)
    finally:
        os.close(descriptor)
    storage.publish_no_replace(parent, temporary, parent, name)
    parent.sync()


def _same(parent, name, held):
    if not os.path.samestat(parent.child_stat(name), held.stat()):
        raise SelfError('A sync parent moved during the command; no working copy was changed.')


def confirm(plan_id, *, home=None, release_root=None):
    """Rebuild consent under both writer locks and publish only new side copies."""
    import motet_self as writer
    try:
        with writer._writer(home, wait=True, cleanup=False) as held:
            parent, live, root, hist, _, _ = held
            reconciled = writer._reconcile_held(held, home=home, release_root=release_root)
            if reconciled.get('valid_active') is not True:
                raise SelfError('Sync needs a verified active self generation; run check.')
            _cleanup(writer, hist)
            with history.ActivationView(home, held_home=parent, held_live=live) as view:
                plan, texts = _plan(view, release_root)
            if not isinstance(plan_id, str) or plan.id != plan_id:
                raise SelfError('The sync preview changed; preview sync again before confirming.')
            writer._sync_chain(*held)
            with ExitStack() as stack:
                sync = _child(stack, hist, 'sync', writable=True)
                if sync is None:
                    hist.mkdir('sync')
                    hist.sync()
                    sync = _child(stack, hist, 'sync', writable=True)
                name = plan.folder.rsplit('/', 1)[-1]
                sync.mkdir(name)                         # never replace any earlier or partial copy
                sync.sync()
                output = stack.enter_context(sync.folder(name, private=True, listing=True, writable=True))
                for item in plan.files:
                    writer._sync_chain(*held)
                    _same(hist, 'sync', sync)
                    _same(sync, name, output)
                    parts = item['name'].split('/')
                    place = output
                    with ExitStack() as inner:
                        if len(parts) == 2:
                            place = _child(inner, output, 'skills', writable=True)
                            if place is None:
                                output.mkdir('skills'); output.sync()
                                place = _child(inner, output, 'skills', writable=True)
                        _copy(place, parts[-1], texts[item['name']].encode('utf-8'))
                        if len(parts) == 2:
                            _same(output, 'skills', place)
                        output.sync(); sync.sync()
                        writer._sync_chain(*held)
                        _same(hist, 'sync', sync); _same(sync, name, output)
                output.sync(); sync.sync(); writer._sync_chain(*held)
                _same(hist, 'sync', sync); _same(sync, name, output)
            return SyncResult(plan.generation, plan.folder, [item['name'] for item in plan.files])
    except SelfError:
        raise
    except (OSError, ValueError, TypeError):
        raise SelfError('The sync copies could not be completed; working files were not changed. Please preview sync again.') from None
