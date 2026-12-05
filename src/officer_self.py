"""Pinned startup self snapshots and read-only activation diagnostics.

This module never imports the writer. Only startup takes the shared lock and
flushes visible directories; diagnostics and status perform no writes or syncs.
"""
from contextlib import contextmanager
from dataclasses import dataclass, field
import os
from pathlib import Path
import time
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
    from officer_prompt import active_bundle, validate_candidate
    manifest, manifest_sha, texts = read_manifest(view.manifests, view.sealed, generation)
    built = read_built(release_root)
    validation = validate_candidate(texts, built)
    if validation.get('ok') is not True:
        raise SelfError('The installed self does not fit this release.')
    bundle = active_bundle(texts, built)
    return manifest, manifest_sha, texts, built, validation, bundle


def _verify(view, generation, release_root=None):
    report = {'generation': generation, 'manifest_sha256': None, 'valid': False,
              'reason': '', 'validation': _validation()}
    try:
        # Preserve a readable manifest's digest even when its contents fail.
        if view.manifests is not None:
            report['manifest_sha256'] = digest(read_at(view.manifests, 'm%d.json' % generation))
        _, manifest_sha, _, _, validation, _ = _candidate(view, generation, release_root)
        report.update(manifest_sha256=manifest_sha, valid=True, validation=validation)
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
    if view.highest_manifest > generation:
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


def load(home=None, release_root=None):
    """Establish durability and pin a single active snapshot for this process."""
    try:
        with _held_live(home, writable=True) as (parent, live):
            if live is None:
                return Snapshot('legacy', _home=home)
            lock = live.open_or_create(WRITER_LOCK)
            try:
                deadline = time.monotonic() + LOCK_WAIT_SECONDS
                while not private_storage.try_lock(lock):
                    if time.monotonic() >= deadline:
                        return Snapshot('suspended', 'A self-file command was running at start-up; restart Motet when it finishes.', _home=home)
                    time.sleep(min(LOCK_POLL_SECONDS, max(0, deadline - time.monotonic())))
                # Reuse the held parents so a moved path cannot select another tree.
                with ActivationView(home, writable=True, held_home=parent, held_live=live) as view:
                    view.sync_present()
                    view.refresh_checkpoint()
                    checkpoint = view.checkpoint
                    if checkpoint['kind'] == 'absent' and not view.numbers:
                        return Snapshot('legacy', _home=home)
                    if checkpoint['kind'] == 'blocked' or view.checkpoint_value is None:
                        return Snapshot('suspended', _runtime_reason(checkpoint['reason']) or 'An activation manifest exists without its checkpoint; run repair.', _home=home)
                    generation = view.checkpoint_value['generation']
                    if view.highest_manifest > generation:
                        return Snapshot('suspended', 'A newer self manifest exists than the checkpoint; run repair.', _home=home)
                    _, manifest_sha, texts, built, validation, bundle = _candidate(view, generation, release_root)
                    if manifest_sha != view.checkpoint_value['manifest_sha256']:
                        return Snapshot('suspended', 'The checkpoint does not match its manifest; run repair.', _home=home)
                    from officer_prompt import parse_active_cards
                    missing = [card for card in parse_active_cards(built) if 'skills/' + card + '.md' not in texts]
                    reason = '; '.join('run install to add ' + card for card in missing)
                    return Snapshot('active', reason, generation, MappingProxyType(dict(texts)), built,
                                    bundle, _freeze(validation), home)
            finally:
                private_storage.close_lock(lock)
    except (OSError, SelfError, ValueError, TypeError, UnicodeError) as error:
        return Snapshot('suspended', _runtime_reason(_reason(error)), _home=home)
