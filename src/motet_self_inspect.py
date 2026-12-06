"""Read-only self history and disk diagnostics; never imports the writer."""
from contextlib import ExitStack
import os
import re
import stat

import motet_self_changes as changes
import motet_self_history as history
import officer_self

MAX_ENTRIES = 10000
_SYNC = re.compile(r'[1-9][0-9]*(?:-(?:[2-9]|[1-9][0-9]+))?\Z')
_RECORD = re.compile(r'([gco])([1-9][0-9]*)\.json\Z')
_UNAVAILABLE = 'The change record could not be verified.'
_MEMBERSHIP = 'File membership unavailable; this change may or may not include the selected file.'
_UNFINISHED = 'An unfinished change by Motet was left out.'
_SAVED = 'Saved; it finishes at the next start.'
_CHANGES_NOTICE = 'Motet change history is unavailable; per-file versions are still shown.'


def _names(folder):
    names = []
    with folder.iter_names() as stream:
        for index, name in enumerate(stream, 1):
            if index > MAX_ENTRIES:
                raise history.SelfError('Too many self inspection entries to read safely.')
            names.append(name)
    return sorted(names)


def _exists(parent, name):
    if parent is None:
        return False
    try:
        parent.child_stat(name)
        return True
    except FileNotFoundError:
        return False


def _change_rows(view, name=None, release_root=None):
    view.checkpoint
    with changes.folder(view) as folder:
        if folder is None:
            return []
        generations, present = set(), set()
        for entry in _names(folder):
            if history._temp_name(entry, ('.motet-change-',)):
                descriptor = folder.open(entry, private=True, single_link=True)
                os.close(descriptor)
                continue
            match = _RECORD.fullmatch(entry)
            if match is None:
                raise history.SelfError('An unrecognized self-change entry could not be inspected safely.')
            present.add(entry)
            if match.group(1) in ('g', 'c'):
                generations.add(int(match.group(2)))
        rows = []
        for generation in sorted(generations):
            row = {'generation': generation, 'kind': 'unknown', 'status': 'unavailable',
                   'files': [], 'reason': _MEMBERSHIP if name is not None else _UNAVAILABLE}
            try:
                if 'c%d.json' % generation in present:
                    record = changes.committed_binding(view, generation)
                    status, reason = 'committed', ''
                else:
                    record, _ = changes._change_value(view, generation)
                    # A g may have survived before m was published. It is
                    # unfinished metadata, never proof that anything committed.
                    if _exists(view.manifests, 'm%d.json' % generation):
                        changes.verify_change(view, generation)
                    status, reason = 'unfinished', _UNFINISHED
                    if view.checkpoint_value is not None and view.checkpoint_value['generation'] == generation:
                        if view.checkpoint_value['manifest_sha256'] != record['manifest_sha256']:
                            raise history.SelfError('The saved checkpoint does not match its change.')
                        _, manifest_sha, _, _, _, _ = officer_self._candidate(view, generation, release_root)
                        if manifest_sha != record['manifest_sha256']:
                            raise history.SelfError('The saved checkpoint does not match its change.')
                        orphans = set(changes.orphan_numbers(view))
                        if any(number > generation and number not in orphans for number in view.numbers):
                            raise history.SelfError('A newer ordinary manifest prevents finishing the saved change.')
                        status, reason = 'saved', _SAVED
                files = sorted(record['files'])
                if name is not None and name not in files:
                    continue
                row.update(kind=record['kind'], status=status, files=files, reason=reason)
            except (OSError, history.SelfError, ValueError, TypeError, UnicodeError):
                pass                       # Never infer metadata from a damaged proof.
            rows.append(row)
        return rows


def list_history(*, home=None, name=None):
    name = history.check_name(name) if name is not None else None
    versions = history.list_history(home=home, name=name)
    records, notice, has_changes = [], '', False
    try:
        with history.ActivationView(home) as view:
            records = _change_rows(view, name)
            with changes.folder(view) as folder:
                has_changes = folder is not None and any(
                    re.fullmatch(r'[gc][1-9][0-9]*\.json', entry) for entry in _names(folder))
    except (OSError, history.SelfError, ValueError, TypeError, UnicodeError):
        notice, has_changes = _CHANGES_NOTICE, True
    return {'versions': versions, 'changes': records, 'changes_notice': notice, 'has_changes': has_changes}


def _working_digest(root, name):
    with ExitStack() as stack:
        parent = root
        parts = history.check_name(name).split('/')
        for part in parts[:-1]:
            parent = stack.enter_context(parent.folder(part, private=True))
        descriptor = parent.open(parts[-1], private=True, single_link=True)
        try:
            raw = bytearray()
            while len(raw) <= history.MAX_FILE_BYTES:
                part = os.read(descriptor, min(65536, history.MAX_FILE_BYTES + 1 - len(raw)))
                if not part:
                    break
                raw.extend(part)
            if len(raw) > history.MAX_FILE_BYTES:
                raise history.SelfError('The working copy is too large to inspect safely.')
            return history.digest(bytes(raw))
        finally:
            os.close(descriptor)


def _sync_folders(view):
    if view.history is None or not _exists(view.history, 'sync'):
        return [], []
    with view.history.folder('sync', private=True, listing=True) as folder:
        result, ignored = [], []
        for name in _names(folder):
            info = folder.child_stat(name)
            if getattr(info, 'st_file_attributes', 0) & 0x400:
                raise history.SelfError('An unsafe sync entry could not be inspected safely.')
            if not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
                raise history.SelfError('An unsafe sync entry could not be inspected safely.')
            if not _SYNC.fullmatch(name):
                # Finder metadata and manually named copies have no authority.
                # Inspect only their no-follow type; never open or descend.
                ignored.append({'name': '.history/sync/' + name,
                                'reason': 'Not a numbered sync folder; left untouched.'})
                continue
            if stat.S_ISREG(info.st_mode):
                descriptor = folder.open(name, private=True, single_link=True)
                os.close(descriptor)
            else:
                with folder.folder(name, private=True):
                    result.append('.history/sync/' + name)
        return result, ignored


def _active_texts(view, release_root):
    checkpoint = view.checkpoint_value
    if checkpoint is None:
        raise history.SelfError('The active checkpoint could not be verified.')
    generation = checkpoint['generation']
    _, manifest_sha, texts, _, _, _ = officer_self._candidate(view, generation, release_root)
    if manifest_sha != checkpoint['manifest_sha256']:
        raise history.SelfError('The checkpoint does not match its manifest; run repair.')
    with changes.folder(view) as folder:
        g_exists = _exists(folder, 'g%d.json' % generation)
        c_exists = _exists(folder, 'c%d.json' % generation)
    if g_exists:
        changes.verify_change(view, generation, committed=c_exists)
    elif c_exists:
        raise history.SelfError('The current self-change record is missing or damaged; run repair.')
    return texts


def check(*, home=None, release_root=None):
    result = officer_self.check(home=home, release_root=release_root)
    result.update(working_differences=[], sync_folders=[], sync_ignored=[], unfinished_changes=[], highest_number=None, has_changes=False)
    try:
        with history.ActivationView(home) as view:
            view.refresh_checkpoint()
            if result['disk_state'] == 'active' and any(
                    view.checkpoint.get(key) != result['checkpoint'].get(key)
                    for key in ('kind', 'generation', 'sha256')):
                result.update(disk_state='suspended',
                              reason='The active self changed during inspection; run check again.')
                return result
            try:
                result['highest_number'] = changes.highest_number(view)
            except (OSError, history.SelfError, ValueError, TypeError, UnicodeError):
                result.update(disk_state='suspended', has_changes=True,
                              reason='The highest reserved generation could not be inspected safely.')
                return result
            result['sync_folders'], result['sync_ignored'] = _sync_folders(view)
            rows = _change_rows(view, release_root=release_root)
            result['has_changes'] = bool(rows)
            result['unfinished_changes'] = [
                {'generation': row['generation'], 'reason': row['reason']}
                for row in rows if row['status'] != 'committed']
            if any(row['status'] == 'saved' for row in rows):
                result['reason'] = (result['reason'] + ' ' if result['reason'] else '') + _SAVED
            if result['disk_state'] == 'active':
                try:
                    texts = _active_texts(view, release_root)
                except (OSError, history.SelfError, ValueError, TypeError, UnicodeError):
                    result.update(disk_state='suspended',
                                  reason='The current self-change records could not be verified; run repair.')
                    return result
                for name in sorted(texts):
                    try:
                        digest = _working_digest(view.self_folder, name)
                        if digest == history.sha256(texts[name]):
                            continue
                        status, reason = 'different', 'Your working copy differs from the active text.'
                    except FileNotFoundError:
                        status, reason = 'missing', 'Your working copy is missing.'
                    except (OSError, history.SelfError, ValueError, TypeError, UnicodeError):
                        status, reason = 'unavailable', 'The working copy could not be read safely.'
                    result['working_differences'].append({'name': name, 'status': status, 'reason': reason})
    except (OSError, ValueError, TypeError, UnicodeError):
        raise history.SelfError('The self-file inspection could not be completed safely.') from None
    return result
