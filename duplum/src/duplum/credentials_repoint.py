"""Prepared connector credential repoint, with one durable undo record."""
from dataclasses import dataclass, field, replace
from hashlib import sha256
import json
import os
from pathlib import Path

from duplum.credential_repoint_files import FileChanged, RepointFiles
from duplum.peer_bridge import HEX, is_uuid
from duplum.service_config import SETUP_UNAVAILABLE


APPS = ('Claude Code', 'Codex', 'Antigravity')
ALREADY = 'Your apps already connect to Duplum. Nothing was changed.'
PARTIAL = 'The change stopped part-way. Run the same command again to finish it, or put everything back with:'
UNDO = 'duplum credentials repoint --undo'
EDITED_FORWARD = "{}'s connection changed while this ran, so it was left alone. The others were changed."
EDITED_UNDO = "{}'s connection was edited after the change, so it was not put back. The others were."
MANUAL = {
    'Claude Code': 'Claude Code needs one more step: run the set-up command once in a Claude chat, then restart Claude Code.',
    'Antigravity': 'Antigravity needs its messaging helper installed again.',
}
PREVIOUS, DUPLUM, EDITED, UNKNOWN = 'Previous connection', 'Duplum', 'Edited connection', 'Unverified'


class InvalidRepoint(ValueError):
    pass


@dataclass(frozen=True)
class Entry:
    app: str
    path: Path
    before: bytes = field(repr=False)
    after: bytes = field(repr=False)


@dataclass(frozen=True)
class Change:
    port: int
    entries: tuple
    undo: bool = False
    from_duplum: bool = False

    def encode(self):
        return _encode({
            'version': 1, 'port': self.port, 'undo': self.undo, 'from_duplum': self.from_duplum,
            'entries': [{'app': e.app, 'path': str(e.path), 'before': e.before.decode('utf-8'),
                         'before_digest': sha256(e.before).hexdigest(), 'after_digest': sha256(e.after).hexdigest()}
                        for e in self.entries],
        })


def _port(value):
    return type(value) is int and 1 <= value <= 65535


def _unique(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise InvalidRepoint()
    return fields


def _decode(raw):
    try:
        return json.loads(raw.decode('utf-8'), object_pairs_hook=_unique)
    except (ValueError, RecursionError):
        raise InvalidRepoint() from None


def _encode(value):
    return (json.dumps(value, sort_keys=True, separators=(',', ':')) + '\n').encode('ascii')


def _credential(path, raw):
    value = _decode(raw)
    if (len(raw) > 8192 or type(value) is not dict or set(value) != {'version', 'credential_id', 'secret', 'port'}
            or type(value['version']) is not int or value['version'] != 2 or not is_uuid(value['credential_id'])
            or path.name != value['credential_id'] + '.json' or not _port(value['port'])
            or type(value['secret']) is not str or not HEX.fullmatch(value['secret'])):
        raise InvalidRepoint()
    return value


def _entry(app, path, before, port):
    fields = _credential(path, before)
    if fields['port'] == port:
        return None
    return Entry(app, path, before, _encode(dict(fields, port=port)))


def _location(entry, snapshot):
    if snapshot is None:
        return UNKNOWN
    if snapshot.raw == entry.before:
        return PREVIOUS
    if snapshot.raw == entry.after:
        return DUPLUM
    return EDITED


def _restart(apps):
    names = list(apps)
    listed = names[0] if len(names) == 1 else ', '.join(names[:-1]) + ' and ' + names[-1]
    return 'Restart ' + listed + ' once.'


def _require_distinct(snapshots):
    identities = [s.identity[:2] for s in snapshots.values() if s is not None]
    if len(identities) != len(set(identities)):
        raise InvalidRepoint()


class Repoint:
    """The caller supplies a fixture home, exact supported files and a readiness check."""

    def __init__(self, home, state, targets, ready, *, fixture=False, log=None):
        self.home, self.state = Path(home), Path(state)
        self.targets = {name: Path(path) if path is not None else None for name, path in targets.items()}
        self.ready, self.fixture = ready, fixture is True
        self.log = log or (lambda reason: None)

    def _inventory(self):
        names = tuple(app for app in APPS if app in self.targets)
        paths = [os.path.normcase(str(self.targets[app])) for app in names if self.targets[app] is not None]
        if (not names or len(names) != len(self.targets) or len(set(paths)) != len(paths)
                or any(self.targets[name] is None and name not in MANUAL for name in names)):
            raise InvalidRepoint()
        return names

    def _load(self, snapshot):
        if snapshot is None:
            return None
        data = _decode(snapshot.raw)
        if (type(data) is not dict or set(data) != {'version', 'port', 'undo', 'from_duplum', 'entries'}
                or type(data['version']) is not int or data['version'] != 1 or not _port(data['port'])
                or type(data['undo']) is not bool or type(data['from_duplum']) is not bool
                or type(data['entries']) is not list or len(data['entries']) > len(APPS)):
            raise InvalidRepoint()
        entries = {}
        for row in data['entries']:
            if type(row) is not dict or set(row) != {'app', 'path', 'before', 'before_digest', 'after_digest'}:
                raise InvalidRepoint()
            app = row['app']
            if type(app) is not str or app in entries or self.targets.get(app) is None:
                raise InvalidRepoint()
            path = self.targets[app]
            if str(path) != row['path'] or type(row['before']) is not str:
                raise InvalidRepoint()
            entry = _entry(app, path, row['before'].encode('utf-8'), data['port'])
            if (entry is None or row['before_digest'] != sha256(entry.before).hexdigest()
                    or row['after_digest'] != sha256(entry.after).hexdigest()):
                raise InvalidRepoint()
            entries[app] = entry
        return Change(data['port'], tuple(entries[app] for app in APPS if app in entries),
                      data['undo'], data['from_duplum'])

    def _preflight(self, files, names, port):
        snapshots, entries = {}, []
        for app in names:
            path = self.targets[app]
            if path is None:
                continue
            snapshots[app] = files.credential(path)
            entry = _entry(app, path, snapshots[app].raw, port)
            if entry is not None:
                entries.append(entry)
        _require_distinct(snapshots)
        return Change(port, tuple(entries)), snapshots

    def _observe(self, files, change):
        snapshots = {}
        for entry in change.entries:
            try:
                snapshots[entry.app] = files.credential(entry.path)
            except OSError as error:
                self.log(type(error).__name__)
                snapshots[entry.app] = None
        return snapshots

    def _manual(self, names, port):
        lines = []
        for app in names:
            if self.targets[app] is None:
                command = ('/watch-setup ' + (str(port) if port is not None else '<port>') + ':<code>'
                           if app == 'Claude Code' else 'python3 scripts/install_antigravity_messages.py install')
                lines.extend((MANUAL[app], command))
        return tuple(lines)

    def _other_location(self, files, app, change):
        if change.undo:
            return 'Unchanged'
        path = self.targets[app]
        try:
            saved = _credential(path, files.credential(path).raw)
            return DUPLUM if saved['port'] == change.port else 'Unchanged'
        except (OSError, InvalidRepoint) as error:
            self.log(type(error).__name__)
            return UNKNOWN

    def _report(self, files, names, change, changed_during, errors):
        snapshots = self._observe(files, change)
        wanted = PREVIOUS if change.undo else DUPLUM
        locations = {entry.app: _location(entry, snapshots[entry.app]) for entry in change.entries}
        held_back = [app for app, location in locations.items() if location != wanted]
        manual = self._manual(names, None if change.undo else change.port)
        rows = tuple(app + '\t' + locations[app] for app in locations)
        if not held_back and not errors and not manual:
            if not locations:
                return (0, ()) if change.undo else (0, (ALREADY,))
            if change.undo and change.from_duplum:
                return 0, rows + (_restart(locations),)
            message = ('Your apps connect through Motet again.' if change.undo
                       else 'Your apps now connect to Duplum.')
            return 0, (message + ' ' + _restart(locations),)
        rows += tuple(app + '\t' + self._other_location(files, app, change)
                      for app in names if app not in locations and self.targets[app] is not None)
        if len(held_back) == 1 and len(locations) > 1 and not errors and not manual:
            app = held_back[0]
            if locations[app] == EDITED and (change.undo or app in changed_during):
                return 1, ((EDITED_UNDO if change.undo else EDITED_FORWARD).format(app),) + rows
        if held_back or errors:
            return 1, (PARTIAL, UNDO) + rows + manual
        return 1, rows + manual

    def _apply(self, files, names, change, snapshots):
        wanted, eligible = (PREVIOUS, DUPLUM) if change.undo else (DUPLUM, PREVIOUS)
        edited, errors = set(), False
        for entry in change.entries:
            snapshot = snapshots[entry.app]
            location = _location(entry, snapshot)
            try:
                if location == wanted:
                    files.sync_credential(entry.path, snapshot)
                elif location == eligible:
                    raw = entry.before if change.undo else entry.after
                    files.replace_credential(entry.path, snapshot, raw)
            except FileChanged:
                edited.add(entry.app)
            except OSError as error:
                self.log(type(error).__name__)
                errors = True
                break
        return self._report(files, names, change, edited, errors)

    def _forward(self, files, names, port, snapshot, previous):
        prior_duplum = {}
        if previous is not None:
            observed = self._observe(files, previous)
            wanted = PREVIOUS if previous.undo else DUPLUM
            complete = all(_location(e, observed[e.app]) == wanted for e in previous.entries)
            if not previous.undo and previous.port == port:
                if not complete:
                    other_apps = tuple(name for name in names if name not in observed)
                    additional, new_snapshots = self._preflight(files, other_apps, port)
                    observed.update(new_snapshots)
                    _require_distinct(observed)
                    if additional.entries:
                        entries = previous.entries + additional.entries
                        previous = replace(previous, entries=tuple(sorted(entries, key=lambda e: APPS.index(e.app))))
                        files.save_journal(snapshot, previous.encode())
                    return self._apply(files, names, previous, observed)
                for entry in previous.entries:
                    files.sync_credential(entry.path, observed[entry.app])
            if not complete:
                return self._report(files, names, previous, set(), True)
            if not previous.undo or previous.from_duplum:
                prior_duplum = {e.path: e.before if previous.undo else e.after for e in previous.entries}
        change, snapshots = self._preflight(files, names, port)
        change = replace(change, from_duplum=any(prior_duplum.get(e.path) == e.before for e in change.entries))
        if change.entries:
            files.save_journal(snapshot, change.encode())
        return self._apply(files, names, change, snapshots)

    def _undo(self, files, names, snapshot, change):
        if change is None:
            return 0, ()
        observed = self._observe(files, change)
        if change.undo and all(_location(e, observed[e.app]) == PREVIOUS for e in change.entries):
            for entry in change.entries:
                files.sync_credential(entry.path, observed[entry.app])
            return 0, ()
        if not change.undo:
            entries = tuple(e for e in change.entries if _location(e, observed[e.app]) != PREVIOUS)
            change = replace(change, undo=True, entries=entries)
            files.save_journal(snapshot, change.encode())
        return self._apply(files, names, change, observed)

    def run(self, port=None, *, undo=False):
        if not self.fixture:
            return 1, (SETUP_UNAVAILABLE,)
        try:
            names = self._inventory()
            if (undo and port is not None) or (not undo and (not _port(port) or not self.ready(port))):
                return 1, ()
            files = RepointFiles(self.home, self.state)
            snapshot = files.journal()
            prepared = None
            if snapshot is None:
                if undo:
                    return 0, ()
                prepared = self._preflight(files, names, port)
                change, _ = prepared
                if not change.entries:
                    manual = self._manual(names, port)
                    return (1, manual) if manual else (0, (ALREADY,))
            with files.locked() as held:
                snapshot = held.journal()
                previous = self._load(snapshot)
                if undo:
                    return self._undo(held, names, snapshot, previous)
                if previous is None and prepared is not None:
                    change, observed = prepared
                    held.save_journal(snapshot, change.encode())
                    return self._apply(held, names, change, observed)
                return self._forward(held, names, port, snapshot, previous)
        except (OSError, InvalidRepoint, UnicodeError) as error:
            self.log(type(error).__name__)
            return 1, ()
