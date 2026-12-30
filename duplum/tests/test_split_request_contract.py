"""Finite dormant split-request authorities; no module-wide SQL permission."""
import ast
from functools import lru_cache
import importlib.util
from pathlib import Path
import sys
import unittest

from duplum import storage_access as access

path = Path(__file__).with_name('test_delivery_storage_contract.py')
spec = importlib.util.spec_from_file_location('_split_request_storage_checker', path)
checker = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = checker
spec.loader.exec_module(checker)

PACKAGE = Path(__file__).resolve().parents[1]
ROOT = PACKAGE.parent
UNIT = 'duplum/src/duplum/split_requests.py'

EXPECTED = {
    'CLOSED_READERS': frozenset({
        'SplitNotReady.__init__', 'SplitRequestStore.__init__',
        'SplitRequestStore._facts', 'SplitRequestStore._historical',
        'SplitRequestStore._payload', 'SplitRequestStore._provenance',
        'SplitRequestStore._read_rows', 'SplitRequestStore._reserved',
        'SplitRequestStore._snapshot', 'SplitRequestStore._snapshot_one',
        'SplitRequestStore.owner', 'SplitRequestStore.rows',
        '_ProgressReservation.__init__', '_ProgressReservation.host_scope',
        '_ProgressReservation.reserved', '_ProgressStore.__init__',
        '_unavailable', 'SplitRequestStore._skippable_peer',
        'SplitRequestStore._retention_expired', 'SplitRequestStore._retention_one',
        'SplitRequestStore._retention_shared_one',
    }),
    'CLOSED_WRITERS': frozenset({'SplitRequestStore.write_in', 'SplitRequestStore._retention_after_delete', 'SplitRequestStore._retention_holds', 'SplitRequestStore.prune_in'}),
    'CLOSED_BOUNDARIES': frozenset({'SplitRequestStore._held', 'SplitRequestStore.save', 'SplitRequestStore.prune'}),
}
EXPECTED_HOST = {
    (UNIT, 'SplitRequestStore._facts'): frozenset({'self.protection.classify_request_ids'}),
    (UNIT, 'SplitRequestStore._snapshot'): frozenset({'self.protection.classified_rows'}),
    (UNIT, 'SplitRequestStore._snapshot_one'): frozenset({'self.protection.point'}),
    (UNIT, 'SplitRequestStore._payload'): frozenset({'self.protection._captured'}),
}


@lru_cache(maxsize=None)
def _tree(source):
    # Pure read-only inspections share trees by exact source text. A planted
    # edit has different bytes and therefore receives its own parsed tree.
    return ast.parse(source)


@lru_cache(maxsize=None)
def _captured_owners(source):
    result = set()
    def walk(node, prefix=()):
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            prefix += (node.name,)
        if isinstance(node, ast.Attribute) and node.attr == '_captured':
            result.add('.'.join(prefix) if prefix else '<module>')
        for child in ast.iter_child_nodes(node):
            walk(child, prefix)
    walk(_tree(source))
    return frozenset(result)


def capture_sites(sources):
    """Literal captured-cell access, including a captured bound-method reference."""
    return {(path, owner) for path, source in sources.items()
            for owner in _captured_owners(source)}


# Error-only imports do not select or construct the dormant ownership unit.
SPLIT_ERROR_IMPORT_PATHS = frozenset({'src/officer_messaging.py', 'src/server.py', 'src/managed_claude_http.py'})
SPLIT_ERROR_CONSTRUCTORS = {
    ('src/officer_messaging.py', 'MessagingStore._split_unavailable'): (1, None),
    ('src/officer_messaging.py', 'MessagingStore._count_split_result'): (1, None),
    ('src/officer_messaging.py', 'MessagingStore._split_requests'): (2, None),
    ('src/officer_messaging.py', '_Requests.write_in'): (1, None),
    ('src/officer_messaging.py', '_Reservation.owner_slots'): (1, 'store'),
    ('src/officer_messaging.py', 'MessagingStore._save'): (2, 'self'),
    ('src/officer_messaging.py', 'MessagingStore.submit'): (1, 'self'),
    ('src/officer_messaging.py', 'MessagingStore._existing_control'): (1, 'self'),
    ('src/officer_messaging.py', 'MessagingStore.submit_control'): (1, 'self'),
    ('src/officer_messaging.py', 'MessagingStore._reconcile_fulfillments'): (1, 'self'),
    ('src/server.py', 'officer_record_unsent'): (1, 'MESSAGING'),
    ('src/server.py', 'officer_retry_admission'): (1, 'MESSAGING'),
    ('src/managed_claude_http.py', 'handle_http'): (2, 'owner_store'),
    ('src/officer_messaging.py', 'MessagingStore._worker_current'): (1, 'self'),
    ('src/officer_messaging.py', 'MessagingStore._prune_split'): (2, None),
    ('src/officer_messaging.py', 'MessagingStore._prune_split_host'): (1, None),
    ('src/officer_messaging.py', 'MessagingStore._prune_split_host.cleanup'): (1, None),
}


SPLIT_PRIVATE_ERROR_SHAPES = {
    '_Requests.write_in': '''def write_in(self, row, *, observations=(), hold_observed=False):
        try:
            views = self.__store._storage_views
            if not views.host.lock._is_owned() or not views.bridge.lock._is_owned():
                raise SplitNotReady()
            result = self.__store._split_requests.write_in(row, observations=observations,
                                                          hold_observed=hold_observed)
            return self.__store._count_split_result(result)
        except SplitNotReady:
            raise self.__store._split_unavailable() from None
        except OwnerGuardError as error:
            raise RequestStorageError(str(error)) from None''',
    'MessagingStore._split_requests': '''@property
def _split_requests(self):
        """One explicitly split participant, bound lazily for this store's life."""
        views = self._storage_views
        if views.mode != 'split':
            raise SplitNotReady()
        with views.host.lock, views.bridge.lock:
            entry = self._split_requests_entry
            if entry is None:
                from duplum.split_requests import SplitRequestStore
                from host_protection import HostProtection
                entry = SplitRequestStore(views, HostProtection(self, views))
                self._split_requests_entry = entry
            elif (entry.views.host.db is not views.host.db
                    or entry.views.host.lock is not views.host.lock
                    or entry.views.bridge.db is not views.bridge.db
                    or entry.views.bridge.lock is not views.bridge.lock):
                raise SplitNotReady()
            return entry''',
    'MessagingStore._count_split_result': '''def _count_split_result(self, result):
        """Fixed operation counts only; never IDs or record content."""
        if result not in ('saved', 'pruned', 'unchanged', 'not_saved', 'refused', 'prune_skipped', 'unavailable'):
            raise SplitNotReady()
        counts = self._split_request_counts
        counts[result] = counts.get(result, 0) + 1
        return result''',
    'MessagingStore._split_unavailable': '''def _split_unavailable(self):
        self._count_split_result('unavailable')
        return peer_admin.ReadUnavailable(str(SplitNotReady()))''',
    'MessagingStore._prune_split': "def _prune_split(self, rows, now, *, ordinary_only=False):\n        views = self._storage_views\n        if views.bridge.lock._is_owned() and not views.host.lock._is_owned():\n            raise SplitNotReady()\n        with views.host.lock, views.bridge.lock:\n            if self.db.in_transaction or views.bridge.db.in_transaction:\n                raise SplitNotReady()\n            guard = self._attachment_guard\n            if guard is not None:\n                guard.require_unshadowed()\n                guard.require_schema()\n                guard.require_neutral()\n            retained, expired = self._split_requests.prune(rows, now, ordinary_only=ordinary_only)\n            # This receipt is deliberately not durable. After a lost D answer,\n            # the confirmation-age sweep below is the conservative repair.\n            fulfillments = self.db.execute(\n                'SELECT request_id,control_request_id,confirmed_at FROM request_fulfillments').fetchall()\n            ids = tuple(dict.fromkeys(ident for ident, _, _ in fulfillments))\n            present = DeliveryRecords(views.bridge.db, views.bridge.lock).retention_request_ids(ids)\n            from duplum.namespace import Namespace\n            namespace = Namespace(views.bridge.db, views.bridge.lock)\n            candidates = {row['request_id'] for row in retained}\n            candidates.update(ident for item in fulfillments for ident in item[:2])\n            protected = {ident for ident in candidates if namespace.foreign_class(ident) is not None}\n            return self._prune_split_host(retained, now, expired, fulfillments, present, protected)",
    'MessagingStore._prune_split_host': 'def _prune_split_host(self, rows, now, expired, fulfillments, present, protected):\n        """Own only H\'s writer, consuming D observations captured before it.\n\n        Both locks stay held by the sole caller. No D query or callback runs\n        inside this writer, and no D cursor enters its ordinary-change proof.\n        """\n        if self.db.in_transaction:\n            raise SplitNotReady()\n        host_ids = {ident for ident, in self.db.execute(\'SELECT id FROM requests\')}\n\n        def cleanup(proof):\n            from duplum import row_classifier\n            removed, hidden = set(), set()\n            for value in rows:\n                ident = value[\'request_id\']\n                if ident not in host_ids:\n                    continue\n                if ident in protected:\n                    hidden.add(ident)\n                    continue\n                clear = self._unreserved(\'requests.id\')\n                kept = self.db.execute(f\'SELECT data FROM requests WHERE id=? AND {clear}\', (ident,)).fetchone()\n                if kept is None:\n                    hidden.add(ident)\n                    continue\n                classification = row_classifier.classify_row(ident, kept[0], payload_state=CLEAR)\n                if classification.kind not in (\'legacy\', \'unsent\'):\n                    raise SplitNotReady()\n                current = json.loads(kept[0])\n                if now - current[\'created\'] <= RETENTION:\n                    continue\n                deleted = self.db.execute(f\'DELETE FROM requests WHERE id=? AND data=? AND {clear}\', (ident, kept[0]))\n                if proof is not None:\n                    proof.record(deleted)\n                if deleted.rowcount:\n                    removed.add(ident)\n            request = self._unreserved(\'request_fulfillments.request_id\')\n            control = self._unreserved(\'request_fulfillments.control_request_id\')\n            for ident, control_id, confirmed in fulfillments:\n                if ident in present or ident in protected or control_id in protected:\n                    continue\n                if (ident not in expired and ident not in removed\n                        and (not self._timestamp(confirmed) or confirmed >= now - RETENTION)):\n                    continue\n                deleted = self.db.execute(f\'\'\'DELETE FROM request_fulfillments\n                    WHERE request_id=? AND control_request_id=? AND confirmed_at=? AND {request} AND {control}\n                    AND NOT EXISTS (SELECT 1 FROM requests WHERE id=request_fulfillments.request_id)\'\'\',\n                    (ident, control_id, confirmed))\n                if proof is not None:\n                    proof.record(deleted)\n            return [row for row in rows if row[\'request_id\'] not in removed | hidden]\n\n        runtime = self._native_owner_runtime\n        if runtime is not None:\n            with runtime.ledger.ordinary_writer() as proof:\n                return cleanup(proof)\n        try:\n            self.db.execute(\'BEGIN IMMEDIATE\')\n            retained = cleanup(None)\n            self.db.commit()\n            return retained\n        except BaseException:\n            self.db.rollback()\n            raise',
    'MessagingStore._prune_split_host.cleanup': "def cleanup(proof):\n            from duplum import row_classifier\n            removed, hidden = set(), set()\n            for value in rows:\n                ident = value['request_id']\n                if ident not in host_ids:\n                    continue\n                if ident in protected:\n                    hidden.add(ident)\n                    continue\n                clear = self._unreserved('requests.id')\n                kept = self.db.execute(f'SELECT data FROM requests WHERE id=? AND {clear}', (ident,)).fetchone()\n                if kept is None:\n                    hidden.add(ident)\n                    continue\n                classification = row_classifier.classify_row(ident, kept[0], payload_state=CLEAR)\n                if classification.kind not in ('legacy', 'unsent'):\n                    raise SplitNotReady()\n                current = json.loads(kept[0])\n                if now - current['created'] <= RETENTION:\n                    continue\n                deleted = self.db.execute(f'DELETE FROM requests WHERE id=? AND data=? AND {clear}', (ident, kept[0]))\n                if proof is not None:\n                    proof.record(deleted)\n                if deleted.rowcount:\n                    removed.add(ident)\n            request = self._unreserved('request_fulfillments.request_id')\n            control = self._unreserved('request_fulfillments.control_request_id')\n            for ident, control_id, confirmed in fulfillments:\n                if ident in present or ident in protected or control_id in protected:\n                    continue\n                if (ident not in expired and ident not in removed\n                        and (not self._timestamp(confirmed) or confirmed >= now - RETENTION)):\n                    continue\n                deleted = self.db.execute(f'''DELETE FROM request_fulfillments\n                    WHERE request_id=? AND control_request_id=? AND confirmed_at=? AND {request} AND {control}\n                    AND NOT EXISTS (SELECT 1 FROM requests WHERE id=request_fulfillments.request_id)''',\n                    (ident, control_id, confirmed))\n                if proof is not None:\n                    proof.record(deleted)\n            return [row for row in rows if row['request_id'] not in removed | hidden]",
}

SPLIT_ERROR_CATCHES = {
    ('src/officer_messaging.py', '_Requests.write_in'): 1,
    ('src/officer_messaging.py', 'MessagingStore._worker_maintenance_scope'): 1,
    ('src/officer_messaging.py', 'MessagingStore._rows'): 1,
    ('src/officer_messaging.py', 'MessagingStore._save'): 2,
    ('src/officer_messaging.py', 'MessagingStore.delivery_record'): 1,
    ('src/officer_messaging.py', 'MessagingStore._worker_current'): 1,
    ('src/officer_messaging.py', 'MessagingStore._prune'): 1,
}



@lru_cache(maxsize=None)
def _scope_nodes(tree):
    result = {}
    def visit(node, owner=''):
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            owner = owner + '.' + node.name if owner else node.name
            result[owner] = node
        for child in ast.iter_child_nodes(node): visit(child, owner)
    visit(tree)
    return result


def split_error_permissions(tree, path):
    """Exact import/type/value sites; no module, alias or store permission."""
    # Unrelated trees carry no permission or requirement. Scan for the exact
    # relevant syntax before allocating parent links or visiting every scope.
    if path not in SPLIT_ERROR_IMPORT_PATHS and not any(
            isinstance(node, ast.Name) and node.id == 'SplitNotReady'
            or isinstance(node, ast.ImportFrom) and node.module == 'duplum.split_requests'
            for node in ast.walk(tree)):
        return set(), []
    parents = {id(child): node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
    imports = []; constructors = {}; catches = {}; bad = []
    def split_guard(node, receiver):
        child = node; parent = parents.get(id(child))
        while parent is not None:
            if isinstance(parent, ast.If) and child in parent.body:
                for piece in ast.walk(parent.test):
                    if (isinstance(piece, ast.Compare) and len(piece.ops) == len(piece.comparators) == 1
                            and isinstance(piece.ops[0], ast.Eq)
                            and ast.unparse(piece.left) == receiver + '._storage_views.mode'
                            and isinstance(piece.comparators[0], ast.Constant)
                            and piece.comparators[0].value == 'split'):
                        return True
            child = parent; parent = parents.get(id(child))
        return False
    def visit(node, owner=''):
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            owner = owner + '.' + node.name if owner else node.name
        if (isinstance(node, ast.ImportFrom) and node.module == 'duplum.split_requests'
                and any(item.name == 'SplitNotReady' for item in node.names)):
            imports.append((owner, node))
        if isinstance(node, ast.Name) and node.id == 'SplitNotReady' and isinstance(node.ctx, ast.Load):
            parent = parents.get(id(node)); key = (path, owner or '<module>')
            if path != 'duplum/src/duplum/split_requests.py':
                if (isinstance(parent, ast.Call) and parent.func is node
                        and not parent.args and not parent.keywords):
                    constructors.setdefault(key, []).append(parent)
                elif isinstance(parent, ast.ExceptHandler) and parent.type is node:
                    catches[key] = catches.get(key, 0) + 1
                else:
                    bad.append((key, 'error type capture or changed constructor arity'))
        for child in ast.iter_child_nodes(node): visit(child, owner)
    visit(tree)
    allowed = set()
    if path in SPLIT_ERROR_IMPORT_PATHS:
        if (len(imports) == 1 and imports[0][0] == '' and imports[0][1].level == 0
                and [(item.name, item.asname) for item in imports[0][1].names] == [('SplitNotReady', None)]):
            allowed.add(id(imports[0][1]))
        else:
            bad.append(((path, '<module>'), 'error-only import changed'))
    elif imports:
        bad.append(((path, '<module>'), 'unlisted error import'))
    required = {key: value for key, value in SPLIT_ERROR_CONSTRUCTORS.items() if key[0] == path}
    if set(constructors) != set(required):
        bad.append(((path, '<constructors>'), 'error constructor owner set changed'))
    for key, (count, receiver) in required.items():
        nodes = constructors.get(key, [])
        if receiver is None:
            methods = _scope_nodes(tree)
            actual = methods.get(key[1])
            expected = _tree(SPLIT_PRIVATE_ERROR_SHAPES[key[1]]).body[0]
            valid = actual is not None and ast.dump(actual, include_attributes=False) == ast.dump(expected, include_attributes=False)
        else:
            valid = all(split_guard(node, receiver) for node in nodes)
        if len(nodes) != count or not valid:
            bad.append((key, 'error constructor count or split guard changed'))
    expected_catches = {key: count for key, count in SPLIT_ERROR_CATCHES.items() if key[0] == path}
    if catches != expected_catches:
        bad.append(((path, '<catches>'), 'error catch owner or count changed'))
    return allowed, bad



SPLIT_FACTORY_READS = {
    ('src/officer_messaging.py', '_Requests.write_in'): ('self.__store', 'write_in'),
    ('src/officer_messaging.py', 'MessagingStore._rows'): ('self', 'rows'),
    ('src/officer_messaging.py', 'MessagingStore._save'): ('self', ('save', 'write_in')),
    ('src/officer_messaging.py', 'MessagingStore.delivery_record'): ('self', 'rows'),
    ('src/officer_messaging.py', 'MessagingStore._prune_split'): ('self', 'prune'),
}


SPLIT_FACTORY_PRUNE_ROUTE = "if self._storage_views.mode == 'split':\n            try:\n                return self._prune_split(rows, now, ordinary_only=ordinary_only)\n            except SplitNotReady:\n                raise self._split_unavailable() from None"


SPLIT_FACTORY_PARTICIPANT_SAVE = "def _save(self, row, *, commit=True, ordinary_proof=None, observations=(), hold_observed=False, admission=None):\n    if not commit and self._storage_views.mode == 'split':\n        if not getattr(self._split_request_writer, 'active', False) or admission is not None:\n            raise SplitNotReady()\n        try:\n            result = self._split_requests.write_in(row, observations=observations, hold_observed=hold_observed)\n        except SplitNotReady:\n            raise RequestStorageError(REQUEST_LAYOUT_UNAVAILABLE) from None\n        if result != 'saved':\n            raise RequestStorageError(REQUEST_LAYOUT_UNAVAILABLE)\n        self._count_split_result(result)\n        return result\n    if self._storage_views.mode == 'split':\n        try:\n            if admission is not None:\n                raise SplitNotReady()\n            result = self._split_requests.save(row, observations=observations, hold_observed=hold_observed)\n            self._count_split_result(result)\n            if result == 'saved':\n                self._history_outcome(row)\n            return result\n        except SplitNotReady:\n            raise self._split_unavailable() from None\n    runtime = self._native_owner_runtime\n    progress = {'observations': observations} if observations else {}\n    if hold_observed:\n        progress['hold_observed'] = True\n    if commit and runtime is not None and (not self.db.in_transaction):\n        with ExitStack() as held:\n            with runtime.ledger.ordinary_writer() as proof:\n                if admission is not None:\n                    held.enter_context(admission())\n                self._write_request(row, proof, **progress)\n        self._history_outcome(row)\n        return\n    try:\n        with ExitStack() as held:\n            if admission is not None:\n                held.enter_context(admission())\n            self._write_request(row, ordinary_proof, **progress)\n            if commit:\n                self.db.commit()\n        if commit:\n            self._history_outcome(row)\n    except BaseException:\n        self.db.rollback()\n        raise"


def split_factory_reader_failures(tree, path):
    parents = {id(child): node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
    found = {}; members = {}; bad = []
    def visit(node, owner=''):
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            owner = owner + '.' + node.name if owner else node.name
        if isinstance(node, ast.Attribute) and node.attr == '_split_requests':
            key = path, owner; found[key] = found.get(key, 0) + 1
            wanted = SPLIT_FACTORY_READS.get(key)
            member = parents.get(id(node)); call = parents.get(id(member))
            expected = () if wanted is None else ((wanted[1],) if isinstance(wanted[1], str) else wanted[1])
            if isinstance(member, ast.Attribute): members.setdefault(key, []).append(member.attr)
            if (wanted is None or ast.unparse(node.value) != wanted[0]
                    or not isinstance(member, ast.Attribute) or member.value is not node or member.attr not in expected
                    or not isinstance(call, ast.Call) or call.func is not member):
                bad.append((owner, 'unlisted split factory read or captured value'))
            elif owner == 'MessagingStore._save':
                actual = _scope_nodes(tree).get(owner)
                expected = _tree(SPLIT_FACTORY_PARTICIPANT_SAVE).body[0]
                if actual is None or ast.dump(actual) != ast.dump(expected):
                    bad.append((owner, 'participant active-marker, strict saved result or shared save shape changed'))
            elif owner == 'MessagingStore._prune_split':
                methods = _scope_nodes(tree)
                actual = methods.get(owner)
                route = methods.get('MessagingStore._prune')
                expected = _tree(SPLIT_PRIVATE_ERROR_SHAPES[owner]).body[0]
                entrance = _tree(SPLIT_FACTORY_PRUNE_ROUTE).body[0]
                valid = (actual is not None and ast.dump(actual) == ast.dump(expected)
                         and route is not None and route.body
                         and ast.dump(route.body[0]) == ast.dump(entrance))
                if not valid: bad.append((owner, 'split retention factory lost its exact caller entrance or body'))
            elif owner != '_Requests.write_in':
                condition = "views.mode == 'split'" if owner == 'MessagingStore.delivery_record' else "self._storage_views.mode == 'split'"
                child = node; parent = parents.get(id(child)); guarded = False
                while parent is not None:
                    if isinstance(parent, ast.If) and child in parent.body and ast.unparse(parent.test) == condition:
                        guarded = True
                    child = parent; parent = parents.get(id(child))
                if not guarded: bad.append((owner, 'split factory read lost its explicit mode branch'))
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in ('getattr', 'hasattr')
                and len(node.args) >= 2 and isinstance(node.args[1], ast.Constant)
                and node.args[1].value == '_split_requests'):
            bad.append((owner, 'split factory obtained through reflection'))
        for child in ast.iter_child_nodes(node): visit(child, owner)
    visit(tree)
    counts = {key: (1 if isinstance(value[1], str) else len(value[1]))
              for key, value in SPLIT_FACTORY_READS.items() if key[0] == path}
    if found != counts:
        bad.append(('<factory readers>', 'split factory caller set or count changed'))
    for key, value in SPLIT_FACTORY_READS.items():
        if key[0] != path: continue
        expected = [value[1]] if isinstance(value[1], str) else list(value[1])
        if sorted(members.get(key, [])) != sorted(expected):
            bad.append((key, 'split factory destination multiplicity changed'))
    return bad


def split_factory_permissions(tree, path):
    if path != 'src/officer_messaging.py':
        return set(), set()
    methods = _scope_nodes(tree)
    actual = methods.get('MessagingStore._split_requests')
    expected = _tree(SPLIT_PRIVATE_ERROR_SHAPES['MessagingStore._split_requests']).body[0]
    if actual is None or ast.dump(actual, include_attributes=False) != ast.dump(expected, include_attributes=False):
        return set(), set()
    imports = {id(node) for node in ast.walk(actual) if isinstance(node, ast.ImportFrom)
               and node.module == 'duplum.split_requests' and node.level == 0
               and [(item.name, item.asname) for item in node.names] == [('SplitRequestStore', None)]}
    constructors = {id(node) for node in ast.walk(actual) if isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Name) and node.func.id == 'SplitRequestStore'}
    # IDs must refer to the caller's tree, not the source_facts copy.
    original = next((node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)
                     and node.name == '_split_requests'), None)
    if len(imports) != 1 or len(constructors) != 1 or original is None:
        return set(), set()
    return ({id(node) for node in ast.walk(original) if isinstance(node, ast.ImportFrom)
             and node.module == 'duplum.split_requests'},
            {id(node) for node in ast.walk(original) if isinstance(node, ast.Call)
             and isinstance(node.func, ast.Name) and node.func.id == 'SplitRequestStore'})


@lru_cache(maxsize=None)
def _activation_reasons(source, path=''):
    # Every literal syntax form this check models contains one of these seeds.
    # Runtime-built names remain outside its explicitly bounded claim.
    if path not in SPLIT_ERROR_IMPORT_PATHS and not any(
            token in source for token in ('SplitNotReady', 'SplitRequestStore',
                                          'split_requests', 'split_fixture_support')):
        return frozenset()
    failures = set()
    dormant = {'split_requests', 'split_fixture_support'}
    allowed, errors = split_error_permissions(_tree(source), path)
    factory_imports, factory_calls = split_factory_permissions(_tree(source), path)
    if split_factory_reader_failures(_tree(source), path): failures.add('factory_value')
    allowed |= factory_imports
    if errors: failures.add('error_value')
    for node in ast.walk(_tree(source)):
        imports = []
        if isinstance(node, ast.Import):
            imports = [item.name for item in node.names]
        elif isinstance(node, ast.ImportFrom):
            imports = [node.module or ''] + [item.name for item in node.names]
        if any(name.rsplit('.', 1)[-1] in dormant for name in imports) and id(node) not in allowed:
            failures.add('import')
        if isinstance(node, ast.Call):
            callee = checker._call_name(node.func) or ''
            if callee.rsplit('.', 1)[-1] == 'SplitRequestStore' and id(node) not in factory_calls:
                failures.add('construct')
    return frozenset(failures)


def activation_sites(sources):
    """Direct literal imports/constructors, not runtime-created module names."""
    return {(path, reason) for path, source in sources.items()
            for reason in _activation_reasons(source, path)}


class SplitRequestContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = (ROOT / UNIT).read_text(encoding='utf-8')
        cls.facts = checker.source_facts(cls.source, UNIT)
        cls.keys = {(UNIT, name) for names in EXPECTED.values() for name in names}
        cls.options = dict(remaining={}, implementation=set(), closed=cls.keys,
            allowed_calls={key: access.CLOSED_CALLS[key] for key in cls.keys}, include_host=False)
        cls.product_sources = {path.relative_to(ROOT).as_posix(): path.read_text(encoding='utf-8')
            for folder in (PACKAGE / 'src' / 'duplum', ROOT / 'src') if folder.is_dir()
            for path in folder.rglob('*.py')}

    def test_all_unit_methods_have_exact_disjoint_closed_roles_and_finite_calls(self):
        scopes, raw, calls = self.facts
        methods = {name for name in scopes if '.' in name or name == '_unavailable'}
        self.assertEqual(methods, {name for _, name in self.keys})
        seen = set()
        for role, names in EXPECTED.items():
            expected = {(UNIT, name) for name in names}
            actual = {key for key in getattr(access, role) if key[0] == UNIT}
            self.assertEqual(actual, expected)
            self.assertFalse(seen & actual)
            seen |= actual
        self.assertEqual(seen, self.keys)
        self.assertFalse(raw)
        for key in sorted(self.keys):
            with self.subTest(owner=key):
                self.assertEqual(access.CLOSED_CALLS[key], {call for _, call in calls.get(key[1], ())})
        self.assertEqual(checker._raw_call_contract_failures(self.options['allowed_calls']), [])
        self.assertEqual(checker.check_storage_access_cached({UNIT: self.source}, **self.options), [])

    def test_every_unit_owner_refuses_direct_sql_and_an_unlisted_call(self):
        facts = {UNIT: self.facts}
        for statement, reason in (
                ('connection.execute("SELECT 1")', 'closed_reader_raw_access'),
                ('unlisted_split_helper()', 'unlisted_closed_call')):
            changed = checker.isolated_owner_sources(facts, self.keys, statement)
            failures = checker.check_storage_access_cached(changed, **self.options)
            for key in sorted(self.keys):
                with self.subTest(owner=key, statement=statement):
                    self.assertIn(key, checker.failure_owners(failures, reason))

    def test_host_policy_has_only_the_three_exact_consumers_and_one_captured_cell_consumer(self):
        self.assertEqual(access.SPLIT_HOST_PROTECTION_CALLS, EXPECTED_HOST)
        actual = {}
        for owner, calls in self.facts[2].items():
            members = {name for _, name in calls if name and name.startswith('self.protection.')}
            if members:
                actual[(UNIT, owner)] = frozenset(members)
        self.assertEqual(actual, EXPECTED_HOST)
        package_sources = {path: source for path, source in self.product_sources.items()
                           if path.startswith('duplum/src/duplum/')}
        expected = {(UNIT, 'SplitRequestStore._payload')}
        self.assertEqual(capture_sites(package_sources), expected)
        for body in ('return policy._captured((0, None))', 'return policy._captured'):
            planted = dict(package_sources)
            planted['duplum/src/duplum/fictional.py'] = 'def outside(policy):\n    ' + body + '\n'
            self.assertEqual(capture_sites(planted) - expected,
                             {('duplum/src/duplum/fictional.py', 'outside')})
        constructor = self.facts[0]['SplitRequestStore.__init__']
        reflected = [node.args[1].value for node in ast.walk(constructor)
                     if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                     and node.func.id == 'getattr' and len(node.args) >= 2
                     and isinstance(node.args[1], ast.Constant)]
        self.assertEqual(sorted(reflected), ['classify_request_ids', 'views'])
        payload = self.facts[0]['SplitRequestStore._payload']
        captures = [node for node in ast.walk(payload) if isinstance(node, ast.Call)
                    and checker._call_name(node.func) == 'self.protection._captured']
        self.assertEqual(len(captures), 1)
        self.assertEqual([ast.unparse(arg) for arg in captures[0].args],
                         ['(1, payload.encode(_ENCODINGS[h_encoding]))'])
        self.assertEqual(captures[0].keywords, [])

    def test_progress_adapter_keeps_only_its_bridge_connection_and_finite_reservation(self):
        scopes = self.facts[0]
        fields = scopes['_ProgressStore.__init__'].body
        self.assertEqual([ast.unparse(statement) for statement in fields], [
            'self.db = requests.views.bridge.db',
            'self.lock = requests.views.bridge.lock',
            'self.reservation = _ProgressReservation(requests)',
        ])
        self.assertEqual(ast.unparse(scopes['_ProgressReservation.__init__'].body[0]),
                         'self.requests = requests')
        self.assertEqual([ast.unparse(statement) for statement in scopes['_ProgressReservation.host_scope'].body],
                         ['return nullcontext()'])
        self.assertEqual([ast.unparse(statement) for statement in scopes['_ProgressReservation.reserved'].body],
                         ['return self.requests._reserved(ident)'])

    def test_error_only_imports_and_values_have_exact_callers_counts_and_arity(self):
        self.assertEqual(SPLIT_ERROR_IMPORT_PATHS, {'src/officer_messaging.py', 'src/server.py', 'src/managed_claude_http.py'})
        self.assertEqual(SPLIT_ERROR_CONSTRUCTORS, {('src/officer_messaging.py', 'MessagingStore._split_unavailable'): (1, None), ('src/officer_messaging.py', 'MessagingStore._count_split_result'): (1, None), ('src/officer_messaging.py', 'MessagingStore._split_requests'): (2, None), ('src/officer_messaging.py', '_Requests.write_in'): (1, None), ('src/officer_messaging.py', '_Reservation.owner_slots'): (1, 'store'), ('src/officer_messaging.py', 'MessagingStore._save'): (2, 'self'), ('src/officer_messaging.py', 'MessagingStore.submit'): (1, 'self'), ('src/officer_messaging.py', 'MessagingStore._existing_control'): (1, 'self'), ('src/officer_messaging.py', 'MessagingStore.submit_control'): (1, 'self'), ('src/officer_messaging.py', 'MessagingStore._reconcile_fulfillments'): (1, 'self'), ('src/server.py', 'officer_record_unsent'): (1, 'MESSAGING'), ('src/server.py', 'officer_retry_admission'): (1, 'MESSAGING'), ('src/managed_claude_http.py', 'handle_http'): (2, 'owner_store'), ('src/officer_messaging.py', 'MessagingStore._worker_current'): (1, 'self'), ('src/officer_messaging.py', 'MessagingStore._prune_split'): (2, None), ('src/officer_messaging.py', 'MessagingStore._prune_split_host'): (1, None), ('src/officer_messaging.py', 'MessagingStore._prune_split_host.cleanup'): (1, None)})
        self.assertEqual(sum(value[0] for value in SPLIT_ERROR_CONSTRUCTORS.values()), 21)
        self.assertEqual(activation_sites(self.product_sources), set())
        path = 'src/officer_messaging.py'
        original = self.product_sources[path]
        for replacement in ("raise SplitNotReady('extra')", 'return SplitNotReady'):
            with self.subTest(replacement=replacement):
                changed = dict(self.product_sources)
                changed[path] = original.replace('raise SplitNotReady()', replacement, 1)
                self.assertIn((path, 'error_value'), activation_sites(changed))
        for body in ('from duplum.split_requests import SplitNotReady',
                     'SplitNotReady()', 'from duplum.split_requests import SplitNotReady as Error'):
            changed = dict(self.product_sources); changed['src/fictional.py'] = body+'\n'
            self.assertTrue(activation_sites(changed), body)

    def test_unit_imports_no_host_and_only_the_explicit_lazy_factory_can_select_it(self):
        imports = []
        for node in ast.parse(self.source).body:
            if isinstance(node, ast.Import):
                imports.extend(item.name for item in node.names)
            elif isinstance(node, ast.ImportFrom):
                imports.append(node.module or '')
        self.assertTrue(imports)
        self.assertTrue(all(name in {'contextlib', 'copy', 'json', 'sqlite3', 'sys'} or name.startswith('duplum.')
                            or name == 'duplum' for name in imports), imports)
        self.assertEqual(activation_sites(self.product_sources), set())
        for body in ('def other(store): return store._split_requests.rows()',
                     'import duplum.split_requests', 'from duplum import split_requests',
                     'from duplum.split_requests import SplitRequestStore as Entry',
                     'import split_fixture_support', 'SplitRequestStore(views, protection)',
                     'entry.SplitRequestStore(views, protection)'):
            planted = dict(self.product_sources)
            planted['src/fictional.py'] = body + '\n'
            self.assertTrue(activation_sites(planted), body)


if __name__ == '__main__':
    unittest.main()
