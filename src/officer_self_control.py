"""Server publication gate and owner-only control of managed self transitions."""
from contextlib import contextmanager
from dataclasses import dataclass
import threading
import sqlite3
import copy
import uuid

import motet_self
import motet_self_changes
import motet_self_history as history
import officer_self
from officer_self_staging import Stage
from officer_self_store import StoreError


@dataclass(frozen=True)
class AnswerCapture:
    selection: tuple
    snapshot: object = None
    stage: object = None
    reply: object = None
    bug_stage: object = None


class PublicationGate:
    def __init__(self):
        self.lock = threading.RLock()
        self.condition = threading.Condition(self.lock)
        self.in_flight = False

    def wait_idle(self):
        with self.condition:
            while self.in_flight:
                self.condition.wait()

    def begin(self):
        with self.condition:
            while self.in_flight:
                self.condition.wait()
            self.in_flight = True

    def end(self):
        with self.condition:
            self.in_flight = False
            self.condition.notify_all()

    @contextmanager
    def publication(self):
        self.begin()
        try:
            yield
        finally:
            self.end()


def identity(snapshot):
    return {'generation': snapshot.running_generation, 'manifest_sha256': snapshot.manifest_sha256}


def metadata(record):
    files = sorted(record['files'])
    durable = record.get('durable', True)
    return {'generation': record['generation'], 'kind': record['kind'], 'files': files,
            'request_id': record['request_id'], 'durable': durable,
            'undo_available': durable, 'not_in_your_copy': True,
            'line': ('Changed: ' + ', '.join(files) + ' (not in your copy yet). Undo') if durable else
                    "Saved, but the disk didn't confirm it. Restart Motet; check shows which version is in use."}


class Service:
    """The state lock makes database revision updates and runtime pins one step.

    Readers acquire this lock only after engine/officer locks where needed.
    Writers hold neither engine nor officer locks, so a setter waiting on the
    publication gate cannot prevent a writer from finishing.
    """
    def __init__(self, snapshot, store, *, home, release_root=None):
        self.lock = threading.RLock()
        self.runtime = officer_self.Runtime(snapshot)
        self.store = store
        self.home, self.release_root = home, release_root
        self._recovery_pending = True
        self._verified_records = {}
        self.writable, self.notice = False, ''
        try:
            self.store.pin(snapshot)
            self.recover()
        except BaseException:
            try:
                self.store.close()
            except Exception:
                pass
            raise

    @property
    def snapshot(self):
        with self.lock:
            return self.runtime.snapshot

    def recover_if_pending(self):
        with self.lock:
            return self.recover() if self._recovery_pending else None

    def _settle(self, records, snapshot=None):
        self.store.settle(records, snapshot)
        for record in records:
            self._verified_records[record['op_id']] = copy.deepcopy(record)

    def _run_change(self, kind, files, **kwargs):
        # A failed attempt may already have published a checkpoint or commit.
        # Keep recovery armed until a successful write/reconcile settles it.
        self._recovery_pending = True
        result = motet_self.self_change(kind, files, base=self.runtime.snapshot, runtime=self.runtime,
                                       home=self.home, release_root=self.release_root, settle=self._settle, **kwargs)
        self._recovery_pending = not result.get('durable', True)
        return result

    def recover(self):
        with self.lock:
            self._recovery_pending = True
            try:
                report = motet_self.reconcile(home=self.home, release_root=self.release_root,
                                             runtime=self.runtime, settle=self._settle)
                self._recovery_pending = False
                self.writable = report['valid_active'] and report.get('generation') == self.runtime.snapshot.running_generation and report.get('manifest_sha256') == self.runtime.snapshot.manifest_sha256
                self.notice = '' if self.writable else report.get('reason') or 'A command-line self change is waiting for restart.'
                return report
            except (OSError, ValueError, sqlite3.Error, history.SelfError):
                self.writable = False
                self.notice = 'Self changes are unavailable; the confirmed running self has been kept. Run motet_self.py check.'
                raise

    def stage(self, request_id):
        with self.lock:
            snapshot = self.runtime.snapshot
            return Stage(snapshot, request_id) if snapshot.state == 'active' and self.writable else None

    def publish(self, stage):
        with self.lock:
            if not stage.items:
                self.recover_if_pending()
                return {}
            previous = self.replay_request(stage.request_id, verify_history=True)
            if previous is not None:
                return previous
            if dict(stage.base) != identity(self.runtime.snapshot):
                raise history.SelfError('The self-change base moved; ask again before saving it.')
            result = {}
            if stage.direct_files:
                record = self._run_change('change', dict(stage.direct_files),
                                          request_id=stage.request_id, op_id=stage.request_id)
                result['self_change'] = self.describe(record)
                if not record.get('durable', True):
                    return result
            else:
                report = self.recover()
                if not report['valid_active'] or not self.writable or dict(stage.base) != identity(self.runtime.snapshot):
                    raise history.SelfError('The self-change base moved; ask again before saving it.')
            if stage.cards:
                items = [{'file': item.file, 'text': item.text, 'reason': item.reason,
                          'conflicts': [dict(conflict) for conflict in item.conflicts]} for item in stage.cards]
                try:
                    result['self_proposals'] = [self.card_view(row) for row in self.store.admit(items, self.runtime.snapshot, request_id=stage.request_id)]
                except StoreError as error:
                    # A direct change is already durable; a full card drawer cannot undo it.
                    result['self_notice'] = str(error)
            unseen = self.store.unseen()
            if unseen and 'self_change' not in result:
                result['self_change'] = self.describe(unseen[0])
            return result

    def replay(self, op_id):
        saved = self.store.replay(op_id)
        if saved is not None:
            return saved
        # A dropped DB transaction cannot erase an already durable g/c outcome.
        with history.ActivationView(self.home) as view:
            if view.history is None:
                return None
            for record in motet_self._committed_records(view):
                if record['op_id'] == op_id:
                    return dict(record, durable=True, replay=True)
        return None

    def replay_request(self, request_id, *, verify_history=False):
        with self.lock:
            # Ordinary questions use durable DB outcomes plus the verified
            # startup/settlement index, never a scan of every historical record.
            # Actual writes retain the strict fresh-history replay check.
            saved = self.replay(request_id) if verify_history else self.store.replay(request_id)
            if saved is None and not verify_history:
                known = self._verified_records.get(request_id)
                saved = dict(copy.deepcopy(known), durable=True, replay=True) if known is not None else None
            admission = self.store.admission(request_id)
            if saved is None and admission is None:
                return None
            result = {}
            if saved is not None:
                if isinstance(saved.get('files'), dict):
                    result['self_change'] = self.describe(saved)
                else:
                    result['self_proposals'] = [saved]
            if admission is not None:
                if admission['status'] == 'admitted':
                    result['self_proposals'] = [self.card_view(row) for row in admission['cards']]
                else:
                    result['self_notice'] = admission.get('error', 'The earlier suggestions were recorded but are unavailable.')
            return result

    def history_entries(self, request_ids):
        """Rebuild display-only outcomes from fresh committed records, never the DB cache."""
        if not isinstance(request_ids, list) or len(request_ids) > 40:
            raise ValueError('Name at most 40 distinct request identifiers.')
        identifiers = []
        for value in request_ids:
            if not isinstance(value, str):
                raise ValueError('Name valid request identifiers.')
            try:
                normalized = str(uuid.UUID(value))
            except ValueError:
                raise ValueError('Name valid request identifiers.') from None
            if normalized != value.lower() or normalized in identifiers:
                raise ValueError('Name distinct valid request identifiers.')
            identifiers.append(normalized)
        if not identifiers:
            return []
        with self.lock:
            try:
                with history.ActivationView(self.home) as view:
                    records = motet_self._committed_records(view)
                    with motet_self_changes.folder(view) as held:
                        names = [] if held is None else held.names()
                    raw_generations = {int(match.group(2)) for name in names
                        for match in [motet_self_changes._RECORD.fullmatch(name)]
                        if match and match.group(1) == 'g'}
                    complete = raw_generations <= {record['generation'] for record in records}
                # An unreadable committed record may hide a binding or an Undo.
                # The strict read therefore omits the batch instead of guessing.
                bindings = {}
                for record in records:
                    bindings.setdefault(record['request_id'].lower(), []).append(record)
                undone, earlier = set(), {}
                for record in sorted(records, key=lambda item: item['generation']):
                    if complete and record['kind'] == 'undo':
                        inverse = tuple((name, entry['to'], entry['from'])
                                        for name, entry in sorted(record['files'].items()))
                        matches = earlier.get(inverse, [])
                        # Old records do not name the Undo target. Every earlier
                        # transition, including an Undo, is a possible target.
                        if len(matches) == 1 and matches[0]['kind'] != 'undo':
                            undone.add(matches[0]['generation'])
                    signature = tuple((name, entry['from'], entry['to'])
                                      for name, entry in sorted(record['files'].items()))
                    earlier.setdefault(signature, []).append(record)
                entries = []
                for requested, identifier in zip(request_ids, identifiers):
                    matches = bindings.get(identifier, [])
                    if len(matches) != 1 or matches[0]['kind'] == 'undo':
                        continue
                    change = self.describe(matches[0])
                    if change['generation'] in undone:
                        change.update(undone=True, undo_available=False)
                    entries.append({'request_id': requested, 'self_change': change})
                return entries
            except (OSError, ValueError, history.SelfError):
                return []

    def result_for_request(self, request_id):
        saved = self.replay(request_id)
        return self.describe(saved) if saved and isinstance(saved.get('files'), dict) else None

    def card_view(self, row):
        with self.lock:
            value = dict(row)
            text = value.get('base_text')
            if not isinstance(text, str) or history.sha256(text) != row['base_digest']:
                # Earlier cards have no saved display base. Never substitute a
                # newer active text for the original marked-line comparison.
                text = self.runtime.snapshot.texts.get(row['file'])
            value['base_text'] = text if text is not None and history.sha256(text) == row['base_digest'] else None
            value['base_available'] = value['base_text'] is not None
            return value

    def describe(self, record):
        with self.lock:
            value = metadata(record)
            value['undo_available'] = False
            if not record.get('durable', True):
                return value
            try:
                with history.ActivationView(self.home) as view:
                    view.refresh_checkpoint()
                    if view.checkpoint_value != identity(self.runtime.snapshot):
                        return value
                    verified = motet_self_changes.verify_change(view, record['generation'], committed=True)
                    history.read_manifest(view.manifests, view.sealed, verified['base']['generation'])
                    value['undo_available'] = all(name in self.runtime.snapshot.texts and
                        history.sha256(self.runtime.snapshot.texts[name]) == entry['to'] for name, entry in verified['files'].items())
            except (OSError, ValueError, history.SelfError):
                pass
            return value

    def dismiss(self, card_id, sha256, op_id):
        with self.lock:
            saved = self.replay(op_id)
            return saved if saved is not None else self.store.dismiss(card_id, sha256, op_id)

    def apply(self, card_id, sha256, op_id):
        with self.lock:
            saved = self.replay(op_id)
            if saved is not None:
                return saved
            resolved = {}
            def files():
                row = self.store.get(card_id)
                if row is None:
                    raise StoreError('That suggestion has changed; look at it again.')
                resolved.update({row['file']: row['text']})
                return dict(resolved)
            def authorize_locked(proof):
                return self.store.reservation(card_id, sha256, op_id, self.runtime.snapshot, dict(resolved),
                                              publication_absent=proof)
            return self._run_change('apply', files, request_id=op_id, op_id=op_id,
                                    card_id=card_id, authorize_locked=authorize_locked)

    def undo(self, generation, op_id):
        with self.lock:
            saved = self.replay(op_id)
            if saved is not None:
                return saved
            return self._run_change('undo', {}, generation=generation, request_id=op_id, op_id=op_id)

    def status(self):
        with self.lock:
            return {'cards': [self.card_view(row) for row in self.store.active_cards()],
                    'unseen': [self.describe(record) for record in self.store.unseen()],
                    'writable': self.writable, 'notice': self.notice}
