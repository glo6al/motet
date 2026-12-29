"""Prepared connector credential repoint, with one durable undo record."""
from dataclasses import dataclass, field, replace
from hashlib import sha256
import json
import os
from pathlib import Path

from duplum.credential_repoint_files import FileChanged, LockBusy, RepointFiles, SweepUnavailable
from duplum.peer_bridge import HEX, is_uuid
from duplum.service_config import COMMAND_DISABLED


APPS = ('Claude Code', 'Codex', 'Antigravity')
ALREADY = 'Your apps already connect to Duplum. Nothing was changed.'
PARTIAL = 'The change stopped part-way. Run the same command again to finish it, or put everything back with:'
UNDO = 'duplum credentials repoint --undo'
EDITED_FORWARD = "{}'s connection changed while this ran, so it was left alone."
EDITED_UNDO = "{}'s connection was changed afterwards, so it was not put back."
UNREADABLE_APP = "{}'s saved connection could not be read, so nothing was changed."
UNREADABLE_RECORD = "Duplum's record of the last change could not be read, so nothing was changed."
NO_WAY_BACK = 'Duplum could not save a way back, so nothing was changed.'
NO_CHANGE = 'There is no earlier change to put back. Nothing was changed.'
NOT_READY = 'Duplum is not ready, so nothing was changed.'
LOCKED = "Another change to your apps' connections is still running, so nothing was changed."
MANUAL = {
    'Claude Code': 'Claude Code needs one more step: run the set-up command once in a Claude chat, then restart Claude Code.',
    'Antigravity': 'Antigravity needs its messaging helper installed again.',
}
PREVIOUS, DUPLUM, EDITED, UNKNOWN = 'previous', 'duplum', 'edited', 'unknown'


class InvalidRepoint(ValueError):
    pass


class UnreadableApp(InvalidRepoint):
    def __init__(self, app):
        self.app = app


@dataclass(frozen=True)
class Entry:
    app: str
    path: Path
    port: int
    before: bytes = field(repr=False)
    source: bytes = field(repr=False)
    after: bytes = field(repr=False)
    from_motet: bool = False
    source_owned: bool = False

    def encode(self):
        return dict(app=self.app, path=str(self.path), port=self.port,
                    before=self.before.decode('utf-8'), source=self.source.decode('utf-8'),
                    before_digest=sha256(self.before).hexdigest(), source_digest=sha256(self.source).hexdigest(),
                    after_digest=sha256(self.after).hexdigest(), from_motet=self.from_motet,
                    source_owned=self.source_owned)

    def owns(self, path, raw):
        return self.path == path and (raw == self.after or (self.source_owned and raw == self.source))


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


def _credential(raw):
    value = _decode(raw)
    if (len(raw) > 8192 or type(value) is not dict or set(value) != {'version', 'credential_id', 'secret', 'port'}
            or type(value['version']) is not int or value['version'] != 2 or not is_uuid(value['credential_id'])
            or not _port(value['port']) or type(value['secret']) is not str or not HEX.fullmatch(value['secret'])):
        raise InvalidRepoint()
    return value


def _entry(app, path, port, before, source, from_motet=False, source_owned=False):
    _credential(before)
    fields = _credential(source)
    if fields['port'] == port:
        raise InvalidRepoint()
    return Entry(app, path, port, before, source, _encode(dict(fields, port=port)), from_motet, source_owned)


def _app_list(apps):
    ordered = [app for app in APPS if app in apps]
    return ' and '.join((', '.join(ordered[:-1]), ordered[-1])) if len(ordered) > 1 else ordered[0]


def _restart(apps):
    return 'Restart ' + _app_list(apps) + ' once.'


def _locations(locations, named):
    lines = []
    for state in (DUPLUM, PREVIOUS, EDITED, UNKNOWN):
        apps = [app for app in APPS if locations.get(app) == state and app not in named]
        if not apps:
            continue
        if state == DUPLUM:
            lines.append(_app_list(apps) + (' connects to Duplum.' if len(apps) == 1 else ' connect to Duplum.'))
        elif state == PREVIOUS:
            lines.append(_app_list(apps) + (' is as it was before the change.' if len(apps) == 1
                                           else ' are as they were before the change.'))
        else:
            text = ("{}'s connection was changed by something else, so it was left alone." if state == EDITED
                    else "{}'s connection could not be read.")
            lines.extend(text.format(app) for app in apps)
    return tuple(lines)


class Repoint:
    """The caller supplies a fixture home, exact supported files and a readiness check."""

    def __init__(self, home, state, targets, ready, *, fixture=False, log=None, motet_ports=()):
        self.home, self.state = Path(home), Path(state)
        self.targets = {name: Path(path) if path is not None else None for name, path in targets.items()}
        self.ready, self.fixture = ready, fixture is True
        self.log = log or (lambda reason: None)
        # Only caller-verified Motet origins qualify for the Motet undo sentence.
        self.motet_ports = frozenset(motet_ports)

    def _inventory(self):
        names = tuple(app for app in APPS if app in self.targets)
        if not names or len(names) != len(self.targets):
            raise InvalidRepoint()
        seen = set()
        for name in names:
            path = self.targets[name]
            if path is None:
                if name not in MANUAL:
                    raise UnreadableApp(name)
                continue
            key = os.path.normcase(str(path))
            if key in seen:
                raise UnreadableApp(name)
            seen.add(key)
        return names

    def _decode_entry(self, row, legacy_port, legacy_origin):
        old_fields = {'app', 'path', 'before', 'before_digest', 'after_digest'}
        extra_fields = {'port', 'source', 'source_digest', 'from_motet', 'source_owned'}
        if type(row) is not dict or set(row) != (old_fields if legacy_port is not None else old_fields | extra_fields):
            raise InvalidRepoint()
        app = row['app']
        if app not in APPS or type(row['path']) is not str or type(row['before']) is not str:
            raise InvalidRepoint()
        path = Path(row['path'])
        current = self.targets.get(app)
        if (not path.is_absolute() or str(path) != row['path'] or '..' in path.parts
                or path.parent.name != 'bridge-credentials' or path.suffix != '.json' or not is_uuid(path.stem)
                or current is not None and current.parent != path.parent):
            raise InvalidRepoint()
        if legacy_port is not None:
            port, owned, source = legacy_port, False, row['before']
            origin = not legacy_origin and _credential(source.encode('utf-8'))['port'] in self.motet_ports
        else:
            port, origin, owned, source = (row[key] for key in ('port', 'from_motet', 'source_owned', 'source'))
        if not _port(port) or type(origin) is not bool or type(owned) is not bool or type(source) is not str:
            raise InvalidRepoint()
        entry = _entry(app, path, port, row['before'].encode('utf-8'), source.encode('utf-8'), origin, owned)
        if (row['before_digest'] != sha256(entry.before).hexdigest()
                or row['after_digest'] != sha256(entry.after).hexdigest()
                or legacy_port is None and row['source_digest'] != sha256(entry.source).hexdigest()):
            raise InvalidRepoint()
        return entry

    def _load(self, snapshot):
        if snapshot is None:
            return {}, False, set()
        data = _decode(snapshot.raw)
        if type(data) is not dict or type(data.get('version')) is not int or type(data.get('entries')) is not list:
            raise InvalidRepoint()
        legacy_port, legacy_origin, undoing, pending = None, False, False, []
        if data['version'] == 1:
            if (set(data) != {'version', 'port', 'undo', 'from_duplum', 'entries'} or not _port(data['port'])
                    or type(data['undo']) is not bool or type(data['from_duplum']) is not bool):
                raise InvalidRepoint()
            legacy_port, legacy_origin, undoing = data['port'], data['from_duplum'], data['undo']
        elif (data['version'] != 2 or set(data) != {'version', 'entries', 'undo', 'pending'}
                or type(data['undo']) is not bool or type(data['pending']) is not list):
            raise InvalidRepoint()
        else:
            undoing, pending = data['undo'], data['pending']
        if len(data['entries']) > len(APPS):
            raise InvalidRepoint()
        entries = {}
        for row in data['entries']:
            entry = self._decode_entry(row, legacy_port, legacy_origin)
            if entry.app in entries:
                raise InvalidRepoint()
            entries[entry.app] = entry
        if len(pending) > len(APPS) or any(type(app) is not str or app not in entries for app in pending):
            raise InvalidRepoint()
        return entries, undoing, set(pending)

    def _save(self, files, snapshot, entries, *, undo=False, pending=()):
        raw = _encode({
            'version': 2, 'entries': [entries[app].encode() for app in APPS if app in entries],
            'undo': undo, 'pending': [app for app in APPS if app in pending],
        })
        files.save_journal(snapshot, raw)
        return raw

    def _saved_snapshot(self, files, expected):
        snapshot = files.journal()
        if snapshot is None or snapshot.raw != expected:
            raise FileChanged()
        return snapshot

    def _read(self, files, app):
        try:
            snapshot = files.credential(self.targets[app])
            _credential(snapshot.raw)
            return snapshot
        except (OSError, InvalidRepoint) as error:
            self.log(type(error).__name__)
            raise UnreadableApp(app) from None

    def _preflight(self, files, names, *, entries=None):
        snapshots, seen = {}, set()
        for app in names:
            path = self.targets.get(app)
            if path is None or entries is not None and path != entries[app].path:
                continue
            snapshot = self._read(files, app)
            if snapshot.identity[:2] in seen:
                raise UnreadableApp(app)
            snapshots[app] = snapshot
            seen.add(snapshot.identity[:2])
        return snapshots

    def _observe(self, files, snapshots, wanted, edited, *, undo, port):
        locations = dict.fromkeys(edited, EDITED)
        desired = PREVIOUS if undo else DUPLUM
        for app, before in snapshots.items():
            if app in edited:
                continue
            try:
                current = self._read(files, app)
            except UnreadableApp:
                locations[app] = UNKNOWN
                continue
            if app in wanted and current.raw == wanted[app]:
                locations[app] = desired
            elif current != before:
                locations[app] = EDITED
            elif undo:
                locations[app] = DUPLUM
            else:
                locations[app] = DUPLUM if _credential(current.raw)['port'] == port else PREVIOUS
        return locations

    def _report(self, locations, changed, resumed, from_motet, manual, errors, *, undo):
        edited = {app for app in locations if locations[app] == EDITED}
        named = set()
        if errors or UNKNOWN in locations.values():
            return 1, (PARTIAL, UNDO) + _locations(locations, named) + manual
        if edited:
            wording = EDITED_UNDO if undo else EDITED_FORWARD
            names = [app for app in APPS if app in edited]
            outcome = tuple(wording.format(app) for app in names)
            if len(names) == 1 and changed and changed | edited == locations.keys() and not manual:
                ending = ' The others were.' if undo else ' The others were changed.'
                return 1, (outcome[0] + ending, _restart(changed))
            named = edited
        elif not manual:
            restarted = changed | resumed
            if not restarted:
                return 0, (NO_CHANGE if undo else ALREADY,)
            if undo:
                outcome = ('Your apps connect through Motet again.' if restarted <= from_motet
                           else 'Your apps connect as they did before the change.')
            else:
                outcome = 'Your apps now connect to Duplum.'
            return 0, (outcome + ' ' + _restart(restarted),)
        else:
            outcome = ()
        restart = (_restart(changed),) if changed else ()
        return 1, outcome + _locations(locations, named) + restart + manual

    def _apply(self, files, snapshots, wanted, edited):
        changed, errors = set(), False
        for app, raw in wanted.items():
            before = snapshots[app]
            try:
                if raw == before.raw:
                    # A previous atomic publish may have been interrupted before its directory sync.
                    files.sync_credential(self.targets[app], before)
                else:
                    files.replace_credential(self.targets[app], before, raw)
                    changed.add(app)
            except FileChanged:
                edited.add(app)
            except OSError as error:
                self.log(type(error).__name__)
                errors = True
                break
        return changed, errors

    def _forward(self, files, names, port, snapshot, previous, undoing, pending):
        snapshots = self._preflight(files, names)
        entries, wanted = {}, {}
        for app, current in snapshots.items():
            path, raw = self.targets[app], current.raw
            old = previous.get(app)
            owned = old is not None and old.owns(path, raw)
            if undoing and not owned:
                old = None
            known_port = _credential(raw)['port']
            if known_port == port:
                if old is not None:
                    entries[app] = old
                if owned:
                    wanted[app] = raw
                continue
            before = old.before if old is not None else raw
            origin = old.from_motet if old is not None else known_port in self.motet_ports
            entry = _entry(app, path, port, before, raw, origin, owned)
            if old is not None and old.path == path and old.port == port and old.source == raw:
                entry = old  # Resume the same journaled step after a pre-publication interruption.
            entries[app], wanted[app] = entry, entry.after
        for app, entry in previous.items():
            if app not in snapshots and not undoing:
                entries[app] = entry
        resumed = {app for app in pending & wanted.keys() if wanted[app] == snapshots[app].raw} if not undoing else set()
        planned = resumed | {app for app, raw in wanted.items() if raw != snapshots[app].raw}
        if entries != previous or planned != pending or undoing:
            try:
                raw = self._save(files, snapshot, entries, pending=planned)
            except OSError as error:
                self.log(type(error).__name__)
                return 1, (NO_WAY_BACK,)
            snapshot = self._saved_snapshot(files, raw)
        edited = set()
        changed, errors = self._apply(files, snapshots, wanted, edited)
        manual = []
        for app in names:
            if self.targets[app] is None:
                manual.append(MANUAL[app])
                if app == 'Antigravity':
                    manual.append(f'python3 scripts/install_antigravity_messages.py install --port {port}')
        locations = self._observe(files, snapshots, wanted, edited, undo=False, port=port)
        changed = {app for app in changed if locations.get(app) == DUPLUM}
        resumed = {app for app in resumed if locations.get(app) == DUPLUM}
        finished = {app: replace(entry, source_owned=False) if locations.get(app) == DUPLUM else entry
                    for app, entry in entries.items()}
        if not errors and UNKNOWN not in locations.values() and (planned or finished != entries):
            try:
                self._save(files, snapshot, finished)
            except OSError as error:
                self.log(type(error).__name__)
                errors = True
        return self._report(locations, changed, resumed, set(), tuple(manual), errors, undo=False)

    def _undo(self, files, snapshot, entries, undoing, pending):
        if not entries:
            return 0, (NO_CHANGE,)
        snapshots = self._preflight(files, entries, entries=entries)
        wanted, edited = {}, set(entries) - snapshots.keys()
        for app, observed in snapshots.items():
            entry = entries[app]
            if observed.raw == entry.before or entry.owns(self.targets[app], observed.raw):
                wanted[app] = entry.before
            else:
                edited.add(app)
        resumed = {app for app in pending & wanted.keys() if wanted[app] == snapshots[app].raw} if undoing else set()
        planned = resumed | {app for app, raw in wanted.items() if raw != snapshots[app].raw}
        if planned and (not undoing or planned != pending):
            try:
                raw = self._save(files, snapshot, entries, undo=True, pending=planned)
            except OSError as error:
                self.log(type(error).__name__)
                return 1, (PARTIAL, UNDO)
            snapshot = self._saved_snapshot(files, raw)
        changed, errors = self._apply(files, snapshots, wanted, edited)
        locations = self._observe(files, snapshots, wanted, edited, undo=True, port=None)
        if not errors and UNKNOWN not in locations.values():
            try:
                self._save(files, snapshot, {})
            except OSError as error:
                self.log(type(error).__name__)
                errors = True
        changed = {app for app in changed if locations.get(app) == PREVIOUS}
        resumed = {app for app in resumed if locations.get(app) == PREVIOUS}
        from_motet = {app for app in changed | resumed if entries[app].from_motet}
        return self._report(locations, changed, resumed, from_motet, (), errors, undo=True)

    def run(self, port=None, *, undo=False):
        if not self.fixture:
            return 1, (COMMAND_DISABLED,)
        try:
            names = self._inventory()
            if not undo:
                try:
                    if not _port(port) or not self.ready(port):
                        return 1, (NOT_READY,)
                except Exception as error:
                    self.log(type(error).__name__)
                    return 1, (NOT_READY,)
            elif port is not None:
                return 1, (NOT_READY,)
            files = RepointFiles(self.home, self.state)
            paths = {self.targets[app]: app for app in names if self.targets[app] is not None}
            with files.locked(paths) as held:
                snapshot = held.journal()
                previous, undoing, pending = self._load(snapshot)
                if undo:
                    return self._undo(held, snapshot, previous, undoing, pending)
                return self._forward(held, names, port, snapshot, previous, undoing, pending)
        except LockBusy:
            return 1, (LOCKED,)
        except (SweepUnavailable, UnreadableApp) as error:
            app = paths.get(error.path) if isinstance(error, SweepUnavailable) else error.app
            return 1, (UNREADABLE_APP.format(app) if app else UNREADABLE_RECORD,)
        except (OSError, InvalidRepoint, UnicodeError) as error:
            self.log(type(error).__name__)
            return 1, (UNREADABLE_RECORD,)
