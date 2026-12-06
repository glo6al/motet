"""Pinned startup self snapshots and read-only activation diagnostics.

Only startup lazily invokes activation recovery under the shared writer locks.
Diagnostics and status perform no writes, locks or syncs. Runtime pins use only
already verified bytes and never reread a candidate independently.
"""
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
import os
from pathlib import Path
import time
import threading
from types import MappingProxyType

import private_storage
from motet_self_history import (ActivationView, CHECKPOINT, WRITER_LOCK, SelfError,
                                digest, parse_checkpoint, read_at, read_manifest)

LOCK_WAIT_SECONDS = 5.0
LOCK_POLL_SECONDS = 0.05
_RUNTIME_HINT = 'Runtime state: ask the running Motet'


def _validation():
    from officer_prompt import empty_validation
    return empty_validation()


def _reason(error):
    if isinstance(error, (SelfError, ValueError)):
        return str(error)
    return 'The self-file storage could not be read safely.'


def _runtime_reason(reason):
    if '.history/' in reason or '~/.live-room/' in reason:
        return 'The installed self records could not be read; run motet_self.py check.'
    return reason


def _freeze(value):
    if isinstance(value, dict):
        return MappingProxyType({key: _freeze(item) for key, item in value.items()})
    if isinstance(value, list):
        return tuple(_freeze(item) for item in value)
    return value


def _release_root(value):
    return Path(value) if value is not None else Path(__file__).resolve().parents[1]


def read_built(release_root=None):
    """Plain release input, read once for a candidate or startup snapshot."""
    root = _release_root(release_root)
    with private_storage.open_folder(str(root)) as held:
        with held.folder('motet') as templates:
            fd = templates.open('BUILT.md', single_link=True)
            try:
                raw = bytearray()
                while len(raw) <= 256 * 1024:
                    part = os.read(fd, 65536)
                    if not part:
                        break
                    raw.extend(part)
                if len(raw) > 256 * 1024:
                    raise SelfError('The release BUILT.md is too large.')
            finally:
                os.close(fd)
    try:
        return bytes(raw).decode('utf-8')
    except UnicodeError:
        raise SelfError('The release BUILT.md is not UTF-8 text.') from None


@contextmanager
def _held_live(home=None, writable=False):
    home = os.path.abspath(home or os.path.expanduser('~'))
    live_path = private_storage.anchored(os.path.join(home, '.live-room'))
    with private_storage.open_folder(os.path.dirname(live_path), writable=writable) as parent:
        try:
            parent.child_stat('.live-room')
        except FileNotFoundError:
            yield parent, None
            return
        with parent.folder('.live-room', private=True, listing=True, writable=writable) as live:
            yield parent, live


def _candidate(view, generation, release_root=None):
    import motet_self_changes as changes
    manifest, manifest_sha, texts = read_manifest(view.manifests, view.sealed, generation)
    built = read_built(release_root)
    pending = None
    # Read-only eligibility for a saved current server checkpoint: recovery
    # may finish its marker, but this diagnostic never creates one.
    view.checkpoint
    if view.checkpoint_value == {'generation': generation, 'manifest_sha256': manifest_sha}:
        with changes.folder(view) as folder:
            if folder is not None:
                try:
                    folder.child_stat('c%d.json' % generation)
                except FileNotFoundError:
                    marker_absent = True
                else:
                    marker_absent = False
                try:
                    folder.child_stat('g%d.json' % generation)
                except FileNotFoundError:
                    change_present = False
                else:
                    change_present = True
                if change_present:
                    changes.verify_change(view, generation, committed=not marker_absent)
                    if marker_absent:
                        pending = generation
                elif not marker_absent:
                    raise SelfError('The current self-change record is missing or damaged; run repair.')
    owned = changes.read_ownership(view, generation, texts, pending_generation=pending)
    snapshot = snapshot_from_verified(generation, manifest_sha, texts, built, owned=owned)
    return manifest, manifest_sha, texts, built, snapshot.validation, snapshot.bundle


def _verify(view, generation, release_root=None):
    report = {'generation': generation, 'manifest_sha256': None, 'valid': False,
              'reason': '', 'validation': _validation()}
    try:
        # Preserve a readable manifest's digest even when its contents fail.
        if view.manifests is not None:
            report['manifest_sha256'] = digest(read_at(view.manifests, 'm%d.json' % generation))
        _, manifest_sha, _, _, validation, _ = _candidate(view, generation, release_root)
        report.update(manifest_sha256=manifest_sha, valid=True, validation=_thaw(validation))
    except (OSError, SelfError, ValueError, TypeError, UnicodeError) as error:
        report['reason'] = _reason(error)
    return report


def verify_manifest(generation, *, home=None, release_root=None):
    """Independently validate one repair/rollback candidate; never write or lock."""
    if type(generation) is not int or generation < 1:
        raise ValueError('A manifest generation must be a positive integer.')
    try:
        with ActivationView(home) as view:
            return _verify(view, generation, release_root)
    except (OSError, SelfError, ValueError, TypeError, UnicodeError) as error:
        return {'generation': generation, 'manifest_sha256': None, 'valid': False,
                'reason': _reason(error), 'validation': _validation()}


def _disk_state(view, reports):
    checkpoint = view.checkpoint
    if checkpoint['kind'] == 'absent' and not view.numbers:
        return 'legacy', ''
    if checkpoint['kind'] == 'blocked':
        return 'suspended', checkpoint['reason']
    if view.checkpoint_value is None:
        return 'suspended', checkpoint['reason'] or 'An activation manifest exists without its checkpoint; run repair.'
    generation = view.checkpoint_value['generation']
    import motet_self_changes as changes
    orphans = set(changes.orphan_numbers(view))
    if any(number > generation and number not in orphans for number in view.numbers):
        return 'suspended', 'A newer self manifest exists than the checkpoint; run repair.'
    selected = next((report for report in reports if report['generation'] == generation), None)
    if selected is None or not selected['valid']:
        return 'suspended', selected['reason'] if selected else 'The checkpoint names a missing manifest; run repair.'
    if selected['manifest_sha256'] != view.checkpoint_value['manifest_sha256']:
        return 'suspended', 'The checkpoint does not match its manifest; run repair.'
    return 'active', ''


def check(*, home=None, release_root=None):
    """Report disk eligibility without pretending to know a running process."""
    result = {'disk_state': 'suspended', 'reason': '',
              'checkpoint': {'kind': 'blocked', 'generation': None, 'sha256': None, 'reason': ''},
              'highest_manifest': None, 'manifests': [], 'runtime_state': _RUNTIME_HINT}
    try:
        with ActivationView(home) as view:
            result['checkpoint'] = dict(view.checkpoint)
            result['highest_manifest'] = view.highest_manifest
            result['manifests'] = [_verify(view, n, release_root) for n in view.numbers]
            result['disk_state'], result['reason'] = _disk_state(view, result['manifests'])
    except (OSError, SelfError, ValueError, TypeError, UnicodeError) as error:
        result['reason'] = _reason(error)
    return result


@dataclass(frozen=True)
class Snapshot:
    state: str
    reason: str = ''
    running_generation: object = None
    texts: object = field(default_factory=lambda: MappingProxyType({}))
    built_text: str = ''
    bundle: object = None
    validation: object = None
    _home: object = field(default=None, repr=False, compare=False)
    bodies: object = field(default_factory=lambda: MappingProxyType({}))
    notes: object = field(default_factory=lambda: MappingProxyType({}))
    owned: object = field(default_factory=lambda: MappingProxyType({}))
    manifest_sha256: object = None

    def status(self, home=None):
        waiting = None
        try:
            with _held_live(self._home if home is None else home) as (_, live):
                if live is not None:
                    current = parse_checkpoint(read_at(live, CHECKPOINT, 4096))['generation']
                    if current != self.running_generation:
                        waiting = current
        except (OSError, SelfError, ValueError, TypeError, UnicodeError):
            pass
        return {'state': self.state, 'reason': self.reason,
                'running_generation': self.running_generation, 'waiting_generation': waiting}


def _thaw(value):
    if isinstance(value, MappingProxyType):
        return {key: _thaw(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [_thaw(item) for item in value]
    return value


def _notes_bundle(bodies, notes, built):
    """Owned notes cannot be selected by a reference inside a file or card."""
    from officer_prompt import active_bundle
    from officer_instructions import CORE_AUTHORITY_ACTIVE
    import motet_self_gate as gate
    bundle = active_bundle(bodies, built)
    if not notes:
        return bundle                  # Preserve every legacy and ordinary 1b byte.
    labelled = []
    active_cards = {card.skill for card in bundle.skills}
    for name, section in notes.items():
        if name.startswith('skills/') and name[len('skills/'):-len('.md')] not in active_cards:
            continue
        label = ('for the ' + name[len('skills/'):-len('.md')] + ' skill'
                 if name.startswith('skills/') else name)
        content = section[len(gate.NOTES_HEADING):].lstrip('\r\n')
        labelled.append(label + ':\n' + content.replace('\r\n', '\n'))
    if not labelled:
        return bundle
    block = gate.NOTES_TITLE + '\n\n' + '\n\n'.join(labelled)
    normalized = lambda text: text.replace('\r\n', '\n')
    system = '\n\n'.join(normalized(bodies[name])
                          for name in ('IDENTITY.md', 'SOUL.md', 'VOCABULARY.md'))
    system += '\n\n' + block + '\n\n' + normalized(bodies['RULES.md'])
    system += '\n\n' + normalized(built) + CORE_AUTHORITY_ACTIVE
    return replace(bundle, system=system)


def snapshot_from_verified(generation, manifest_sha256, texts, built, *, owned=None, home=None):
    """Render and freeze bytes already verified by the held activation reader.

    ``owned`` is the result of changes.read_ownership, not inferred from content.
    This function performs no disk reads, marker recovery or writer imports.
    """
    from officer_prompt import validate_candidate, parse_active_cards
    import motet_self_gate as gate
    if type(generation) is not int or generation < 1:
        raise SelfError('The verified self generation is invalid.')
    if (not isinstance(manifest_sha256, str) or len(manifest_sha256) != 64
            or any(character not in '0123456789abcdef' for character in manifest_sha256)):
        raise SelfError('The verified self manifest digest is invalid.')
    texts = dict(texts)
    ownership = dict.fromkeys(texts, None) if owned is None else dict(owned)
    if set(ownership) != set(texts):
        raise SelfError('The self notes ownership roster does not match its manifest.')
    bodies, notes = dict(texts), {}
    for name, owner in ownership.items():
        if owner is None:
            continue
        if type(owner) is not int or owner < 1:
            raise SelfError('The self notes ownership generation is invalid.')
        body, _ = gate.split_notes(texts[name])
        section = texts[name][len(body):]
        if not section.startswith(gate.NOTES_HEADING):
            raise SelfError('Verified self notes are missing from their file.')
        bodies[name], notes[name] = body, section
    bundle = _notes_bundle(bodies, notes, built)
    validation = validate_candidate(texts, built, bundle=bundle)
    if validation.get('ok') is not True:
        raise SelfError('The installed self does not fit this release.')
    missing = [card for card in parse_active_cards(built) if 'skills/' + card + '.md' not in texts]
    reason = '; '.join('run install to add ' + card for card in missing)
    return Snapshot('active', reason, generation, _freeze(texts), built, bundle,
                    _freeze(validation), home, _freeze(bodies), _freeze(notes),
                    _freeze(ownership), manifest_sha256)


class Runtime:
    """Atomic in-process pin; a command-line generation still waits for restart."""
    def __init__(self, snapshot):
        self._snapshot = snapshot
        self._lock = threading.RLock()

    @property
    def snapshot(self):
        with self._lock:
            return self._snapshot

    def pin_verified(self, snapshot, record):
        with self._lock:
            current = self._snapshot
            if (not isinstance(snapshot, Snapshot) or snapshot.state != 'active'
                    or current.state != 'active' or not isinstance(record, dict)
                    or record.get('kind') not in ('change', 'apply', 'undo')
                    or record.get('generation') != snapshot.running_generation
                    or record.get('manifest_sha256') != snapshot.manifest_sha256
                    or record.get('base') != {'generation': current.running_generation,
                                              'manifest_sha256': current.manifest_sha256}):
                return False
            self._snapshot = snapshot
            return True


def load(home=None, release_root=None):
    """Recover under the writer's locks, then pin its verified startup bytes."""
    try:
        # A clean home is read-only and does not import or invoke the writer.
        with _held_live(home) as (_, live):
            if live is None:
                return Snapshot('legacy', _home=home)
        from motet_self import reconcile
        report = reconcile(home=home, release_root=release_root)
        snapshot = report.get('snapshot')
        if isinstance(snapshot, Snapshot) and (report.get('valid') is True or snapshot.state == 'legacy'):
            return snapshot
        return Snapshot('suspended', _runtime_reason(report.get('reason') or
                        'The installed self records could not be read; run motet_self.py check.'), _home=home)
    except (OSError, SelfError, ValueError, TypeError, UnicodeError) as error:
        reason = _reason(error)
        if reason == 'Another self-file command is running.':
            reason = 'A self-file command was running at start-up; restart Motet when it finishes.'
        return Snapshot('suspended', _runtime_reason(reason), _home=home)
