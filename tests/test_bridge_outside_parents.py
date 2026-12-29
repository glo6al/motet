"""Checked host callers outside delivery regions, not a runtime isolation proof.

Imports, direct assignments, constructor service attributes, literal getattr,
named callbacks and finite SQL-string/table bindings are followed. Returned plain
data is not mistaken for another service. Runtime-built names, arbitrary helper
returns, dynamic callbacks and nonliteral SQL remain outside this bounded check.
Every discovered site has an explicit, reviewed class; no new site is approved
from the code being scanned. The inventory is independent of the lock census.
"""
import ast,re
import unittest
import tempfile
from functools import lru_cache
from collections import Counter
from pathlib import Path
MODULES={
 'peer_admin':'owner','peer_admin_host':'owner_host','duplum.owner_api':'owner',
 'peer_bridge':'peer','duplum.peer_bridge':'peer',
 'claude_mod':'claude','duplum.claude_delivery':'claude',
 'antigravity_messages':'antigravity','duplum.antigravity_delivery':'antigravity',
 'antigravity_messages_install':'antigravity_installer','duplum.antigravity_messages_install':'antigravity_installer',
 'peer_reply_delivery':'reply','duplum.peer_reply_delivery':'reply',
 'peer_lifecycle':'lifecycle','duplum.peer_lifecycle':'lifecycle',
 'peer_progress':'progress','duplum.peer_progress':'progress',
 'peer_inbox':'inbox','duplum.peer_inbox':'inbox',
 'codex_delivery':'codex','duplum.codex_delivery':'codex',
 'duplum.delivery_records':'records','duplum.owner_admin_records':'owner_records',
 'duplum.owner_protocol':'owner_protocol','duplum.owner_admission':'owner_admission',
 'duplum.protection':'protection','duplum.joint_records':'joint',
 'duplum.namespace':'namespace','duplum.namespace_records':'namespace_records',
}
OBJECTS={'mods':'claude','peers':'peer','shared':'shared','antigravity':'antigravity',
 'reply_delivery':'reply','codex':'codex','bridge':'owner_client','namespace':'namespace'}
# Named host relays that can carry bridge work despite having no D-looking name.
RELAYS=frozenset({'_prune','_prune_rows','_unavailable_reason','snapshot','submit','owner_action',
 '_rows','_save','_write_request','_send','_poll','_hold_pruned_codex','_ordinary_row',
 '_is_peer_row','_peer_ids','_archive_officer_outcome','_unsubmitted','_queue_row','_reconcile_fulfillments','_row_block_reason','_peer_payload','_attachment_reserved','_reject_attachment_reservation'})
HOSTS={'store','self.store','self.messaging','MESSAGING','self.MESSAGING','runtime.MESSAGING','self.runtime.MESSAGING','messaging','self.__store','self._store','owner_store'}

def dotted(node):
 if isinstance(node,ast.Name):return node.id
 if isinstance(node,ast.Attribute):
  base=dotted(node.value);return base+'.'+node.attr if base else ''
 if isinstance(node,ast.Call):return dotted(node.func)+'()'
 return ''

def bridge_target(text):
 if ".views.bridge." in text or text.startswith("views.bridge."):return "binding.bridge."+text.split("views.bridge.",1)[1]
 for root,family in sorted(MODULES.items(),key=lambda row:-len(row[0])):
  if text==root:return family+'.<object>'
  if text.startswith(root+'.'):
   tail=text[len(root)+1:]
   while '().' in tail:
    before,after=tail.split('().',1);last=before.rsplit('.',1)[-1]
    if not(last[:1].isupper() or last=='_borrowed'):return None
    tail=after
   return family+'.'+tail
 parts=text.split('.')
 for i,part in enumerate(parts):
  if part in OBJECTS and (i < len(parts)-1 or '.'.join(parts[:i]) in HOSTS or '.'.join(parts[:i])=='self'):
   tail='.'.join(parts[i+1:]) or '<object>'
   if '().' in tail:return None
   return OBJECTS[part]+'.'+tail
 return None

@lru_cache(maxsize=512)
def scan(tree,path,tables,exports=()) :
 exported=dict(exports);sites=[];parents={id(child):node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
 def visit(scope,owner,inherited,constants):
  aliases=dict(inherited);literals=dict(constants);nodes=[];nested=[]
  def collect(node):
   for child in ast.iter_child_nodes(node):
    if isinstance(child,(ast.FunctionDef,ast.AsyncFunctionDef,ast.ClassDef)):nested.append(child)
    else:nodes.append(child);collect(child)
  collect(scope)
  def resolve(node):
   if isinstance(node,ast.Call) and dotted(node.func) in ('getattr','hasattr') and len(node.args)>1 and isinstance(node.args[1],ast.Constant) and isinstance(node.args[1].value,str):return resolve(node.args[0])+'.'+node.args[1].value
   current=dotted(node)
   for _ in range(8):
    found=False
    for prefix in sorted(aliases,key=len,reverse=True):
     if current==prefix or current.startswith(prefix+'.') or current.startswith(prefix+'()'):
      replacement=aliases[prefix]+current[len(prefix):]
      if replacement!=current:current=replacement;found=True;break
    if not found:break
   return current
  def text(node):
   if isinstance(node,ast.Constant) and isinstance(node.value,str):return node.value
   if isinstance(node,ast.Name):return literals.get(node.id,'')
   if isinstance(node,(ast.Tuple,ast.List,ast.Set)):return ' '.join(text(value) for value in node.elts)
   if isinstance(node,ast.Starred):return text(node.value)
   if isinstance(node,(ast.GeneratorExp,ast.ListComp,ast.SetComp)):return text(node.elt)
   if isinstance(node,ast.Call):return ' '.join(text(v) for v in node.args)+' '.join(text(v.value) for v in node.keywords)
   if isinstance(node,ast.BinOp) and isinstance(node.op,ast.Add):return text(node.left)+text(node.right)
   if isinstance(node,ast.JoinedStr):return ''.join(text(v.value) if isinstance(v,ast.FormattedValue) else text(v) for v in node.values)
   return ''
  for node in nodes:
   if isinstance(node,ast.Import):
    for a in node.names:aliases[a.asname or a.name]=a.name
   elif isinstance(node,ast.ImportFrom):
    for a in node.names:
     local=a.asname or a.name;full=(node.module+'.' if node.module else '')+a.name;aliases[local]=full
     if full in exported:literals[local]=exported[full]
   elif isinstance(node,(ast.Assign,ast.AnnAssign)):
    targets=node.targets if isinstance(node,ast.Assign) else [node.target]
    pairs=[(target,node.value) for target in targets]
    if len(targets)==1 and isinstance(targets[0],(ast.Tuple,ast.List)) and isinstance(node.value,(ast.Tuple,ast.List)):pairs=list(zip(targets[0].elts,node.value.elts))
    for target,value in pairs:
     if dotted(target) and resolve(value):aliases[dotted(target)]=resolve(value)
     if isinstance(target,ast.Name) and text(value):literals[target.id]=text(value)
   elif isinstance(node,ast.For) and isinstance(node.target,ast.Name) and text(node.iter):literals[node.target.id]=text(node.iter)
  for _ in range(3):
   for node in nodes:
    if isinstance(node,(ast.Assign,ast.AnnAssign)):
     for target in node.targets if isinstance(node,ast.Assign) else [node.target]:
      if isinstance(target,ast.Name) and text(node.value):literals[target.id]=text(node.value)
    elif isinstance(node,(ast.For,ast.comprehension)) and text(node.iter):
     targets=node.target.elts if isinstance(node.target,(ast.Tuple,ast.List)) else [node.target]
     for target in targets:
      if isinstance(target,ast.Name):literals[target.id]=text(node.iter)
  if isinstance(scope,ast.ClassDef):
   for method in scope.body:
    if isinstance(method,ast.FunctionDef) and method.name=='__init__':
     for node in ast.walk(method):
      if isinstance(node,ast.Assign):
       for target in node.targets:
        if isinstance(target,ast.Attribute) and dotted(target).startswith('self.') and bridge_target(resolve(node.value)):aliases[dotted(target)]=resolve(node.value)
  for node in nodes:
   if isinstance(node,ast.Call):
    callee=resolve(node.func);target=bridge_target(callee)
    if target:sites.append((owner,'call',target,node.lineno))
    if node.args and callee.rsplit('.',1)[-1] in ('execute','executemany','executescript'):
     sql=text(node.args[0])
     if re.match(r'\s*(?:SELECT|INSERT|REPLACE|UPDATE|DELETE|CREATE|ALTER|DROP|WITH)\b',sql,re.I):
      named=sorted(table for table in tables if re.search(r'(?<![\w])'+re.escape(table)+r'(?![\w])',sql,re.I))
      if named:sites.append((owner,'sql',','.join(named),node.lineno))
     if 'sqlite_master' in sql or 'sqlite_schema' in sql or 'sqlite_temp_master' in sql:
      bound=' '.join(text(value) for value in node.args[1:]);names=sorted(table for table in tables if re.search(r'(?<![\w])'+re.escape(table)+r'(?![\w])',bound,re.I))
      if names:sites.append((owner,'schema',','.join(names),node.lineno))
    if isinstance(node.func,ast.Attribute):
     base=resolve(node.func.value);member=node.func.attr
     host=(base in HOSTS or base.endswith(('.MESSAGING','.messaging','.store','.__store','._store')) or base=='self' and path=='src/officer_messaging.py')
     if member in RELAYS and host:sites.append((owner,'relay','MessagingStore.'+member,node.lineno))
   elif isinstance(node,ast.Attribute) and isinstance(node.ctx,ast.Load):
    parent=parents.get(id(node));target=bridge_target(resolve(node))
    if target and not target.endswith(('.<object>','()')) and node.attr not in ('setter','getter','deleter') and not (isinstance(parent,ast.Attribute) and parent.value is node) and not(isinstance(parent,ast.Call) and parent.func is node):sites.append((owner,'reference',target,node.lineno))
   if isinstance(node,(ast.Constant,ast.JoinedStr,ast.BinOp)):
    parent=parents.get(id(node))
    if isinstance(parent,(ast.JoinedStr,ast.FormattedValue,ast.BinOp)):continue
    if isinstance(parent,ast.Call) and resolve(parent.func).rsplit('.',1)[-1] in ('execute','executemany','executescript'):continue
    sql=text(node)
    if re.match(r'\s*(?:SELECT|INSERT|REPLACE|UPDATE|DELETE|CREATE|ALTER|DROP|WITH)\b',sql,re.I):
     named=sorted(table for table in tables if re.search(r'(?<![\w])'+re.escape(table)+r'(?![\w])',sql,re.I))
     if named:sites.append((owner,'sql_definition',','.join(named),node.lineno))
  for node in nested:visit(node,owner+'.'+node.name if owner else node.name,aliases,literals)
 visit(tree,'<module>',{},{});counts=Counter();result=[]
 for owner,kind,target,line in sorted(sites,key=lambda row:(row[3],row[0],row[1],row[2])):
  key=(path,owner.removeprefix('<module>.'),kind,target);counts[key]+=1;result.append((key+(counts[key],),line))
 return tuple(result)

def bridge_tables(root):
 """Read the actual map's literal owner rules; unknown shapes refuse."""
 tree=ast.parse((root/'duplum/src/duplum/storage.py').read_text());env={};mapping=None
 def literal(node):
  if isinstance(node,ast.Name):return env[node.id]
  if isinstance(node,ast.Call) and dotted(node.func)=='frozenset':return frozenset(literal(node.args[0]))
  return ast.literal_eval(node)
 for node in tree.body:
  if not isinstance(node,ast.Assign):continue
  names=[n.id for n in node.targets if isinstance(n,ast.Name)]
  if 'TABLE_MAP' in names:
   if not isinstance(node.value,ast.Call) or dotted(node.value.func)!='MappingProxyType':raise ValueError('Unknown table map wrapper.')
   mapping=node.value.args[0];break
  for key in names:
   try:env[key]=literal(node.value)
   except (ValueError,TypeError,KeyError,AttributeError):pass
 if not isinstance(mapping,ast.Dict):raise ValueError('Missing literal table map.')
 result=set()
 def rule(node):
  if not isinstance(node,ast.Call) or dotted(node.func)!='TableRule' or not node.args:raise ValueError('Unknown table owner rule.')
  owner=literal(node.args[0])
  if owner not in ('bridge','both','host'):raise ValueError('Unknown table owner.')
  return owner
 for key,value in zip(mapping.keys,mapping.values):
  if key is None:
   if not isinstance(value,ast.DictComp) or len(value.generators)!=1 or value.generators[0].ifs:raise ValueError('Unknown table owner expansion.')
   if not isinstance(value.key,ast.Name) or not isinstance(value.generators[0].target,ast.Name) or value.key.id!=value.generators[0].target.id:raise ValueError('Unknown table owner binding.')
   if rule(value.value) in ('bridge','both'):result.update(literal(value.generators[0].iter))
  elif rule(value) in ('bridge','both'):result.add(literal(key))
 if not all(type(name) is str for name in result):raise ValueError('Nontext table name.')
 return frozenset(result)


def literal_exports(trees):
    """Project literal facts only; no module import or expression execution."""
    def flatten(value):
        if isinstance(value, str): return value
        if isinstance(value, dict): return ' '.join(flatten(v) for pair in value.items() for v in pair)
        if isinstance(value, (tuple, list, set, frozenset)): return ' '.join(flatten(v) for v in value)
        return ''
    result = {}
    for path, tree in trees.items():
        module = path.removeprefix('src/').removeprefix('duplum/src/').removesuffix('.py').replace('/', '.')
        for node in tree.body:
            if not isinstance(node, ast.Assign): continue
            value = node.value
            if isinstance(value, ast.Call) and dotted(value.func) == 'frozenset' and len(value.args) == 1: value = value.args[0]
            try: projected = flatten(ast.literal_eval(value))
            except (ValueError, TypeError): continue
            for target in node.targets:
                if isinstance(target, ast.Name) and projected: result[module + '.' + target.id] = projected
    return tuple(sorted(result.items()))


def guard_declarations(tree, tables):
    """Finite declarative roots that a parameter-only template cannot name."""
    values = {}
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id in ('SHARED_KEYS', 'SHARED_DECLARATIONS'):
                    values[target.id] = ast.literal_eval(node.value)
    function = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == '_trigger_definitions')
    loops = [node for node in ast.walk(function) if isinstance(node, ast.For) and isinstance(node.target, ast.Name) and node.target.id == 'event']
    if len(loops) != 1: raise ValueError('Unknown guard event loop.')
    events = ast.literal_eval(loops[0].iter)
    if any(type(event) is not str for event in events): raise ValueError('Unknown guard event.')
    result = []
    for table, columns, unique in values['SHARED_KEYS']:
        if table not in tables or table == 'requests': continue
        if table not in values['SHARED_DECLARATIONS']: raise ValueError('Missing guard table declaration.')
        result.append((('src/attachments_owner_guards.py', '_validate_base_layout', 'guard_schema', table, 1), function.lineno))
        for event in events:
            result.append((('src/attachments_owner_guards.py', '_trigger_definitions', 'guard_trigger', table + ':' + event, 1), function.lineno))
    return tuple(result)


ROOT = Path(__file__).resolve().parents[1]
STATUSES = frozenset({'one-side', 'ordered: 4b', 'ordered: 4c1', 'ordered: 4c2', 'ordered: 4d1', 'ordered: 4d2',
                      'open: 4d1', 'open: 4d2', 'open: 4d3', 'open: 5a', 'open: 5b',
                      'open: later'})

def inventory_failures(rows, expected):
    actual = {key for key, _ in rows}
    return ([(key, 'unlisted') for key in sorted(actual - expected.keys())]
            + [(key, 'missing') for key in sorted(expected.keys() - actual)])


class OutsideScannerTests(unittest.TestCase):
    def sites(self, source, path='src/fictional.py'):
        return scan(ast.parse(source), path, frozenset({'requests', 'peer_execution', 'claude_mod_enrollments'}))

    def test_import_aliases_and_named_nested_callback_references_are_seen(self):
        source = ('from duplum import owner_api as admin\n'
                  'def outer(store):\n    callback = admin.record\n'
                  '    def inner():\n        return callback(store, ident)\n'
                  '    return {"inspect": admin.inspect}\n')
        rows = self.sites(source)
        self.assertIn(('outer', 'reference', 'owner.record'), [key[1:4] for key, _ in rows])
        self.assertIn(('outer.inner', 'call', 'owner.record'), [key[1:4] for key, _ in rows])
        self.assertIn(('outer', 'reference', 'owner.inspect'), [key[1:4] for key, _ in rows])

    def test_constructor_object_alias_and_literal_getattr_calls_are_seen(self):
        source = ('class Adapter:\n    def __init__(self, store):\n        self.delivery = store.mods\n'
                  '    def extra(self):\n        service = self.delivery\n'
                  '        service.maintain()\n        return getattr(service, "get")(ident)\n')
        rows = self.sites(source)
        self.assertIn(('Adapter.extra', 'call', 'claude.maintain'), [key[1:4] for key, _ in rows])
        self.assertIn(('Adapter.extra', 'call', 'claude.get'), [key[1:4] for key, _ in rows])

    def test_named_record_builder_is_seen_but_plain_result_methods_are_not_service_calls(self):
        rows = self.sites('from duplum.delivery_records import DeliveryRecords as Records\n'
                          'def extra(db):\n    Records._borrowed(db).get_request(ident).fetchone()\n')
        targets = [key[3] for key, _ in rows if key[2] == 'call']
        self.assertIn('records.get_request', targets)
        self.assertFalse(any('fetchone' in target for target in targets))

    def test_sql_literal_alias_fstring_and_bound_identifier_are_seen(self):
        source = ('QUERY = "SELECT data FROM requests"\n'
                  'def extra(db):\n    run = db.execute\n    run(QUERY)\n'
                  '    for table in ("peer_execution", "claude_mod_enrollments"):\n'
                  '        db.execute(f"SELECT * FROM {table}")\n')
        rows = self.sites(source)
        self.assertIn(('extra', 'sql', 'requests'), [key[1:4] for key, _ in rows])
        self.assertIn(('extra', 'sql', 'claude_mod_enrollments,peer_execution'), [key[1:4] for key, _ in rows])

    def test_host_relay_and_new_site_never_receive_a_default_classification(self):
        source = 'def extra(store):\n    store.snapshot()\n'
        rows = self.sites(source)
        key = ('src/fictional.py', 'extra', 'relay', 'MessagingStore.snapshot', 1)
        self.assertEqual({row[0] for row in rows}, {key})
        self.assertEqual(inventory_failures(rows, {key: ('open: 4d3', 'Explicit fixture parent.')}), [])
        self.assertEqual(inventory_failures(rows, {}), [(key, 'unlisted')])
        more = self.sites(source + '    store.mods.maintain()\n')
        self.assertTrue(any(reason == 'unlisted' for _, reason in inventory_failures(more, {key: ('open: 4d3', 'Explicit fixture parent.')})))

    def test_imported_schema_names_and_sql_helper_arguments_are_seen(self):
        source = ('from fictional_schema import TABLE\n'
                  'def extra(db):\n    db.execute("SELECT name FROM sqlite_schema WHERE name=?", (TABLE,))\n'
                  '    _write("INSERT INTO requests VALUES (?,?)")\n'
                  "    db.execute(f\"SELECT * FROM {quoted('peer_execution')}\")\n")
        rows = scan(ast.parse(source), 'src/fictional.py', frozenset({'requests', 'peer_execution'}),
                    (('fictional_schema.TABLE', 'requests'),))
        targets = {key[1:4] for key, _ in rows}
        self.assertIn(('extra', 'schema', 'requests'), targets)
        self.assertIn(('extra', 'sql_definition', 'requests'), targets)
        self.assertIn(('extra', 'sql', 'peer_execution'), targets)

    def test_table_map_metadata_cannot_drop_a_new_bridge_table_or_guess_an_owner(self):
        source = ("BRIDGE_TABLES = frozenset({'peer_execution'})\n"
                  "TABLE_MAP = MappingProxyType({**{name: TableRule('bridge', 'whole', 'x') "
                  "for name in BRIDGE_TABLES}, 'requests': TableRule('both', 'split_rows', 'x'), "
                  "'controls': TableRule('host', 'stay', 'x')})\n")
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            path = root / 'duplum/src/duplum/storage.py'
            path.parent.mkdir(parents=True)
            path.write_text(source, encoding='utf-8')
            self.assertEqual(bridge_tables(root), frozenset({'peer_execution', 'requests'}))
            path.write_text(source.replace("{'peer_execution'}", "{'peer_execution', 'future_delivery'}"), encoding='utf-8')
            self.assertIn('future_delivery', bridge_tables(root))
            for damaged in (source.replace("TableRule('bridge'", "TableRule('guessed'"),
                            source.replace('MappingProxyType(', 'UnknownWrapper(')):
                path.write_text(damaged, encoding='utf-8')
                with self.assertRaises(ValueError):
                    bridge_tables(root)


# Reviewed literal sites; never approve or rebuild from test output.
BRIDGE_TABLE_NAMES = frozenset({
    'antigravity_message_claims',
    'claude_mod_decision_counter',
    'claude_mod_decisions',
    'claude_mod_enrollments',
    'claude_mod_grants',
    'claude_mod_pairs',
    'claude_mod_reservations',
    'claude_mod_setup_codes',
    'duplum_meta',
    'foreign_ids',
    'owner_admissions',
    'owner_changes',
    'owner_historical_bindings',
    'owner_record_identity',
    'owner_refusals',
    'peer_execution',
    'peer_execution_events',
    'peer_inbox_payloads',
    'peer_inbox_requests',
    'peer_nonces',
    'peer_principals',
    'peer_reply_admissions',
    'peer_reply_deliveries',
    'peer_reply_hook_credentials',
    'peer_reply_nonces',
    'peer_requests',
    'requests',
    'shared_bridge_credentials',
    'shared_bridge_nonces',
    'shared_bridge_requests',
    'shared_bridge_service',
    'sqlite_sequence',
})

OUTSIDE_PARENTS = {
    # src/attachments_bridge_namespace.py
    ('src/attachments_bridge_namespace.py', 'bootstrap', 'call', 'lifecycle.has_admission', 1):
        ('open: later', 'Native namespace/guard binding stays in builds 6-9; current H admission/startup exclusion remains authoritative.'),
    ('src/attachments_bridge_namespace.py', 'bootstrap', 'call', 'namespace.Namespace', 1):
        ('open: later', 'Native namespace/guard binding stays in builds 6-9; current H admission/startup exclusion remains authoritative.'),
    ('src/attachments_bridge_namespace.py', 'bootstrap', 'call', 'namespace.backfill', 1):
        ('open: later', 'Native namespace/guard binding stays in builds 6-9; current H admission/startup exclusion remains authoritative.'),
    ('src/attachments_bridge_namespace.py', 'bootstrap', 'call', 'namespace.lookup', 1):
        ('open: later', 'Native namespace/guard binding stays in builds 6-9; current H admission/startup exclusion remains authoritative.'),
    ('src/attachments_bridge_namespace.py', 'bootstrap', 'call', 'namespace.schema', 1):
        ('open: later', 'Native namespace/guard binding stays in builds 6-9; current H admission/startup exclusion remains authoritative.'),
    ('src/attachments_bridge_namespace.py', 'bootstrap', 'sql', 'requests', 1):
        ('open: later', 'Native namespace/guard binding stays in builds 6-9; current H admission/startup exclusion remains authoritative.'),
    ('src/attachments_bridge_namespace.py', 'bridge_tables', 'call', 'namespace.lookup', 1):
        ('open: later', 'Native namespace/guard binding stays in builds 6-9; current H admission/startup exclusion remains authoritative.'),
    ('src/attachments_bridge_namespace.py', 'ordinary_history', 'sql', 'requests', 1):
        ('open: later', 'Native namespace/guard binding stays in builds 6-9; current H admission/startup exclusion remains authoritative.'),
    ('src/attachments_bridge_namespace.py', 'ordinary_history', 'sql', 'requests', 2):
        ('open: later', 'Native namespace/guard binding stays in builds 6-9; current H admission/startup exclusion remains authoritative.'),
    ('src/attachments_bridge_namespace.py', 'reserve', 'call', 'namespace.foreign_class', 1):
        ('open: later', 'Native namespace/guard binding stays in builds 6-9; current H admission/startup exclusion remains authoritative.'),
    ('src/attachments_bridge_namespace.py', 'reserve', 'call', 'namespace.lookup', 1):
        ('open: later', 'Native namespace/guard binding stays in builds 6-9; current H admission/startup exclusion remains authoritative.'),
    ('src/attachments_bridge_namespace.py', 'reserve', 'call', 'namespace.reserve', 1):
        ('open: later', 'Native namespace/guard binding stays in builds 6-9; current H admission/startup exclusion remains authoritative.'),
    # src/attachments_claude_service.py
    ('src/attachments_claude_service.py', 'ClaudeAttachmentService._codex_target', 'call', 'claude.ident', 1):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/attachments_claude_service.py', 'ClaudeAttachmentService._codex_target', 'call', 'claude.recorded_parent', 1):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/attachments_claude_service.py', 'ClaudeAttachmentService._codex_target', 'call', 'codex.queue.ready', 1):
        ('one-side', 'Pure identity/workspace checks or native attachment Codex queue/controller, not the bridge delivery record store.'),
    ('src/attachments_claude_service.py', 'ClaudeAttachmentService._codex_target', 'call', 'codex.queue.selection', 1):
        ('one-side', 'Pure identity/workspace checks or native attachment Codex queue/controller, not the bridge delivery record store.'),
    ('src/attachments_claude_service.py', 'ClaudeAttachmentService._current', 'call', 'claude.attachment_entry', 1):
        ('ordered: 4d2', 'U3 enrollment read enters D after the native fence exits, inside the existing H region; final record routing remains 5b.'),
    ('src/attachments_claude_service.py', 'ClaudeAttachmentService._current', 'call', 'claude.eligible', 1):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/attachments_claude_service.py', 'ClaudeAttachmentService._current', 'call', 'claude.eligible', 2):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/attachments_claude_service.py', 'ClaudeAttachmentService._current', 'call', 'claude.ident', 1):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/attachments_claude_service.py', 'ClaudeAttachmentService._current', 'call', 'namespace.admission', 1):
        ('open: later', 'Host-native namespace authority and its bounded fence remain H-only; retained guard rebinding belongs to builds 6-9.'),
    ('src/attachments_claude_service.py', 'ClaudeAttachmentService._refuse_blocked_send', 'call', 'lifecycle.blockers', 1):
        ('ordered: 4d2', 'U3 lifecycle snapshot holds H then D and ends before the detached attachment transaction; record routing remains 5b.'),
    ('src/attachments_claude_service.py', 'ClaudeAttachmentService._windows_workspace_refusal', 'call', 'claude.eligible', 1):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/attachments_claude_service.py', 'ClaudeAttachmentService._windows_workspace_refusal', 'call', 'claude.ident', 1):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    # src/attachments_native_composition.py
    ('src/attachments_native_composition.py', 'NativeAttachmentComposition.stop', 'call', 'codex.stop', 1):
        ('one-side', 'Separate native attachment controller shutdown; no D-held callback.'),
    ('src/attachments_native_composition.py', '_NativePermission.admission_fence', 'call', 'namespace.admission', 1):
        ('open: later', 'Existing bounded H/native fence; namespace authority is not rebound until builds 6-9.'),
    # src/attachments_owner_directory.py
    ('src/attachments_owner_directory.py', 'OwnerAttachmentDirectory.rebuild_step', 'sql', 'requests', 1):
        ('open: later', 'Shared attachment directory/namespace reconstruction is rebound in builds 6-9.'),
    # src/attachments_owner_guards.py
    ('src/attachments_owner_guards.py', 'OwnerAttachmentGuard.check_startup', 'sql', 'peer_requests,shared_bridge_requests', 1):
        ('open: later', 'Shared attachment guard, catalogue and quarantine authority is rebound in builds 6-9; no 4d lock moves these tables.'),
    ('src/attachments_owner_guards.py', 'OwnerAttachmentGuard.legacy_rows', 'sql', 'requests', 1):
        ('open: later', 'Shared attachment guard, catalogue and quarantine authority is rebound in builds 6-9; no 4d lock moves these tables.'),
    ('src/attachments_owner_guards.py', 'OwnerAttachmentGuard.require_unshadowed', 'schema', 'peer_execution,peer_execution_events,peer_principals,peer_reply_admissions,peer_requests,requests,shared_bridge_requests', 1):
        ('open: later', 'Shared attachment guard, catalogue and quarantine authority is rebound in builds 6-9; no 4d lock moves these tables.'),
    ('src/attachments_owner_guards.py', 'OwnerAttachmentGuard.write_payload', 'sql', 'requests', 1):
        ('one-side', 'Existing permit write is restricted to the attachment-owned H payload ID, not an ordinary D admission.'),
    ('src/attachments_owner_guards.py', 'OwnerAttachmentGuard.write_payload', 'sql', 'requests', 2):
        ('one-side', 'Existing permit write is restricted to the attachment-owned H payload ID, not an ordinary D admission.'),
    ('src/attachments_owner_guards.py', 'OwnerAttachmentGuard.write_payload', 'sql', 'requests', 3):
        ('one-side', 'Existing permit write is restricted to the attachment-owned H payload ID, not an ordinary D admission.'),
    ('src/attachments_owner_guards.py', '_install_protection', 'reference', 'namespace.NamespaceError', 1):
        ('open: later', 'Shared attachment guard, catalogue and quarantine authority is rebound in builds 6-9; no 4d lock moves these tables.'),
    ('src/attachments_owner_guards.py', '_trigger_definitions', 'guard_trigger', 'peer_execution:DELETE', 1):
        ('open: later', 'Declared moved-table guard/schema root; attachment authority and rebind remain in builds 6-9.'),
    ('src/attachments_owner_guards.py', '_trigger_definitions', 'guard_trigger', 'peer_execution:INSERT', 1):
        ('open: later', 'Declared moved-table guard/schema root; attachment authority and rebind remain in builds 6-9.'),
    ('src/attachments_owner_guards.py', '_trigger_definitions', 'guard_trigger', 'peer_execution:UPDATE', 1):
        ('open: later', 'Declared moved-table guard/schema root; attachment authority and rebind remain in builds 6-9.'),
    ('src/attachments_owner_guards.py', '_trigger_definitions', 'guard_trigger', 'peer_execution_events:DELETE', 1):
        ('open: later', 'Declared moved-table guard/schema root; attachment authority and rebind remain in builds 6-9.'),
    ('src/attachments_owner_guards.py', '_trigger_definitions', 'guard_trigger', 'peer_execution_events:INSERT', 1):
        ('open: later', 'Declared moved-table guard/schema root; attachment authority and rebind remain in builds 6-9.'),
    ('src/attachments_owner_guards.py', '_trigger_definitions', 'guard_trigger', 'peer_execution_events:UPDATE', 1):
        ('open: later', 'Declared moved-table guard/schema root; attachment authority and rebind remain in builds 6-9.'),
    ('src/attachments_owner_guards.py', '_trigger_definitions', 'guard_trigger', 'peer_reply_admissions:DELETE', 1):
        ('open: later', 'Declared moved-table guard/schema root; attachment authority and rebind remain in builds 6-9.'),
    ('src/attachments_owner_guards.py', '_trigger_definitions', 'guard_trigger', 'peer_reply_admissions:INSERT', 1):
        ('open: later', 'Declared moved-table guard/schema root; attachment authority and rebind remain in builds 6-9.'),
    ('src/attachments_owner_guards.py', '_trigger_definitions', 'guard_trigger', 'peer_reply_admissions:UPDATE', 1):
        ('open: later', 'Declared moved-table guard/schema root; attachment authority and rebind remain in builds 6-9.'),
    ('src/attachments_owner_guards.py', '_trigger_definitions', 'guard_trigger', 'peer_requests:DELETE', 1):
        ('open: later', 'Declared moved-table guard/schema root; attachment authority and rebind remain in builds 6-9.'),
    ('src/attachments_owner_guards.py', '_trigger_definitions', 'guard_trigger', 'peer_requests:INSERT', 1):
        ('open: later', 'Declared moved-table guard/schema root; attachment authority and rebind remain in builds 6-9.'),
    ('src/attachments_owner_guards.py', '_trigger_definitions', 'guard_trigger', 'peer_requests:UPDATE', 1):
        ('open: later', 'Declared moved-table guard/schema root; attachment authority and rebind remain in builds 6-9.'),
    ('src/attachments_owner_guards.py', '_trigger_definitions', 'guard_trigger', 'shared_bridge_requests:DELETE', 1):
        ('open: later', 'Declared moved-table guard/schema root; attachment authority and rebind remain in builds 6-9.'),
    ('src/attachments_owner_guards.py', '_trigger_definitions', 'guard_trigger', 'shared_bridge_requests:INSERT', 1):
        ('open: later', 'Declared moved-table guard/schema root; attachment authority and rebind remain in builds 6-9.'),
    ('src/attachments_owner_guards.py', '_trigger_definitions', 'guard_trigger', 'shared_bridge_requests:UPDATE', 1):
        ('open: later', 'Declared moved-table guard/schema root; attachment authority and rebind remain in builds 6-9.'),
    ('src/attachments_owner_guards.py', '_trigger_definitions', 'sql_definition', 'peer_execution,peer_execution_events,peer_reply_admissions,peer_requests,requests,shared_bridge_requests', 1):
        ('open: later', 'Shared attachment guard, catalogue and quarantine authority is rebound in builds 6-9; no 4d lock moves these tables.'),
    ('src/attachments_owner_guards.py', '_validate_base_layout', 'guard_schema', 'peer_execution', 1):
        ('open: later', 'Declared moved-table guard/schema root; attachment authority and rebind remain in builds 6-9.'),
    ('src/attachments_owner_guards.py', '_validate_base_layout', 'guard_schema', 'peer_execution_events', 1):
        ('open: later', 'Declared moved-table guard/schema root; attachment authority and rebind remain in builds 6-9.'),
    ('src/attachments_owner_guards.py', '_validate_base_layout', 'guard_schema', 'peer_reply_admissions', 1):
        ('open: later', 'Declared moved-table guard/schema root; attachment authority and rebind remain in builds 6-9.'),
    ('src/attachments_owner_guards.py', '_validate_base_layout', 'guard_schema', 'peer_requests', 1):
        ('open: later', 'Declared moved-table guard/schema root; attachment authority and rebind remain in builds 6-9.'),
    ('src/attachments_owner_guards.py', '_validate_base_layout', 'guard_schema', 'shared_bridge_requests', 1):
        ('open: later', 'Declared moved-table guard/schema root; attachment authority and rebind remain in builds 6-9.'),
    ('src/attachments_owner_guards.py', 'check_uninstalled_peer_orphans', 'sql', 'peer_requests,shared_bridge_requests', 1):
        ('open: later', 'Shared attachment guard, catalogue and quarantine authority is rebound in builds 6-9; no 4d lock moves these tables.'),
    # src/attachments_owner_transport.py
    ('src/attachments_owner_transport.py', 'OwnerAttachmentLedger.__init__', 'call', 'namespace.Namespace', 1):
        ('open: later', 'Retained native namespace/reservation callbacks keep current H authority until builds 6-9.'),
    ('src/attachments_owner_transport.py', 'OwnerAttachmentLedger._admit_reserved', 'sql', 'requests', 1):
        ('one-side', 'Protected H-owned attachment payload; it cannot adopt a bridge admission or commit D.'),
    ('src/attachments_owner_transport.py', 'OwnerAttachmentLedger._owner_namespace_conflict', 'reference', 'namespace.BRIDGE_COLUMNS', 1):
        ('one-side', 'Scalar constant or error-type reference; no service entrance, SQL or store lock.'),
    ('src/attachments_owner_transport.py', 'OwnerAttachmentLedger._read', 'sql', 'requests', 1):
        ('one-side', 'Protected H-owned attachment payload; it cannot adopt a bridge admission or commit D.'),
    ('src/attachments_owner_transport.py', 'OwnerAttachmentLedger._write', 'sql', 'requests', 1):
        ('one-side', 'Protected H-owned attachment payload; it cannot adopt a bridge admission or commit D.'),
    ('src/attachments_owner_transport.py', 'OwnerAttachmentLedger.admit', 'reference', 'namespace.NamespaceError', 1):
        ('open: later', 'Retained native namespace/reservation callbacks keep current H authority until builds 6-9.'),
    ('src/attachments_owner_transport.py', 'OwnerAttachmentLedger.prune_payload', 'sql', 'requests', 1):
        ('one-side', 'Protected H-owned attachment payload; it cannot adopt a bridge admission or commit D.'),
    # src/deck_log.py
    ('src/deck_log.py', 'DeckLog.evidence_state', 'sql', 'sqlite_sequence', 1):
        ('one-side', 'sqlite_sequence belongs to the separate history log file, not the bridge change counter.'),
    ('src/deck_log.py', 'DeckLog.opaque_identity', 'call', 'namespace.encode', 1):
        ('one-side', 'Pure opaque identity encoding; no delivery counter, lock or SQL.'),
    # src/host_protection.py
    ('src/host_protection.py', 'HostProtection.__init__', 'call', 'protection.PayloadRecords', 1):
        ('ordered: 4b', 'Canonical H facts and captured D bytes under the checked 4b H-before-D observations; no two-file atomicity claim.'),
    ('src/host_protection.py', 'HostProtection.__init__', 'call', 'protection.PayloadRecords', 2):
        ('ordered: 4b', 'Canonical H facts and captured D bytes under the checked 4b H-before-D observations; no two-file atomicity claim.'),
    ('src/host_protection.py', 'HostProtection.__init__', 'call', 'protection.encoding', 1):
        ('ordered: 4b', 'Canonical H facts and captured D bytes under the checked 4b H-before-D observations; no two-file atomicity claim.'),
    ('src/host_protection.py', 'HostProtection.__init__', 'call', 'protection.encoding', 2):
        ('ordered: 4b', 'Canonical H facts and captured D bytes under the checked 4b H-before-D observations; no two-file atomicity claim.'),
    ('src/host_protection.py', 'HostProtection.__init__', 'reference', 'binding.bridge.db', 1):
        ('ordered: 4b', 'Canonical H facts and captured D bytes under the checked 4b H-before-D observations; no two-file atomicity claim.'),
    ('src/host_protection.py', 'HostProtection.__init__', 'reference', 'binding.bridge.lock', 1):
        ('ordered: 4b', 'Canonical H facts and captured D bytes under the checked 4b H-before-D observations; no two-file atomicity claim.'),
    ('src/host_protection.py', 'HostProtection._facts', 'sql', 'requests', 1):
        ('ordered: 4b', 'Canonical H facts and captured D bytes under the checked 4b H-before-D observations; no two-file atomicity claim.'),
    ('src/host_protection.py', 'HostProtection._facts', 'sql_definition', 'requests', 1):
        ('ordered: 4b', 'Canonical H facts and captured D bytes under the checked 4b H-before-D observations; no two-file atomicity claim.'),
    ('src/host_protection.py', 'HostProtection.classified_rows', 'call', 'protection.PayloadRecords', 1):
        ('ordered: 4b', 'Canonical H facts and captured D bytes under the checked 4b H-before-D observations; no two-file atomicity claim.'),
    ('src/host_protection.py', 'HostProtection.classified_rows', 'call', 'protection.PayloadRecords', 2):
        ('ordered: 4b', 'Canonical H facts and captured D bytes under the checked 4b H-before-D observations; no two-file atomicity claim.'),
    ('src/host_protection.py', 'HostProtection.classified_rows', 'call', 'protection.PayloadRecords', 3):
        ('ordered: 4b', 'Canonical H facts and captured D bytes under the checked 4b H-before-D observations; no two-file atomicity claim.'),
    ('src/host_protection.py', 'HostProtection.classified_rows', 'call', 'protection.cells', 1):
        ('ordered: 4b', 'Canonical H facts and captured D bytes under the checked 4b H-before-D observations; no two-file atomicity claim.'),
    ('src/host_protection.py', 'HostProtection.classified_rows', 'call', 'protection.encoding', 1):
        ('ordered: 4b', 'Canonical H facts and captured D bytes under the checked 4b H-before-D observations; no two-file atomicity claim.'),
    ('src/host_protection.py', 'HostProtection.classified_rows', 'call', 'protection.encoding', 2):
        ('ordered: 4b', 'Canonical H facts and captured D bytes under the checked 4b H-before-D observations; no two-file atomicity claim.'),
    ('src/host_protection.py', 'HostProtection.classified_rows', 'reference', 'binding.bridge.db', 1):
        ('ordered: 4b', 'Canonical H facts and captured D bytes under the checked 4b H-before-D observations; no two-file atomicity claim.'),
    ('src/host_protection.py', 'HostProtection.classified_rows', 'reference', 'binding.bridge.db', 2):
        ('ordered: 4b', 'Canonical H facts and captured D bytes under the checked 4b H-before-D observations; no two-file atomicity claim.'),
    ('src/host_protection.py', 'HostProtection.classified_rows', 'reference', 'binding.bridge.lock', 1):
        ('ordered: 4b', 'Canonical H facts and captured D bytes under the checked 4b H-before-D observations; no two-file atomicity claim.'),
    ('src/host_protection.py', 'HostProtection.classified_rows', 'sql', 'requests', 1):
        ('ordered: 4b', 'Canonical H facts and captured D bytes under the checked 4b H-before-D observations; no two-file atomicity claim.'),
    ('src/host_protection.py', 'HostProtection.classified_rows', 'sql', 'requests', 2):
        ('ordered: 4b', 'Canonical H facts and captured D bytes under the checked 4b H-before-D observations; no two-file atomicity claim.'),
    ('src/host_protection.py', 'HostProtection.classified_rows', 'sql_definition', 'requests', 1):
        ('ordered: 4b', 'Canonical H facts and captured D bytes under the checked 4b H-before-D observations; no two-file atomicity claim.'),
    ('src/host_protection.py', 'HostProtection.classified_rows', 'sql_definition', 'requests', 2):
        ('ordered: 4b', 'Canonical H facts and captured D bytes under the checked 4b H-before-D observations; no two-file atomicity claim.'),
    ('src/host_protection.py', 'HostProtection.point', 'call', 'protection.PayloadRecords', 1):
        ('ordered: 4b', 'Canonical H facts and captured D bytes under the checked 4b H-before-D observations; no two-file atomicity claim.'),
    ('src/host_protection.py', 'HostProtection.point', 'call', 'protection.PayloadRecords', 2):
        ('ordered: 4b', 'Canonical H facts and captured D bytes under the checked 4b H-before-D observations; no two-file atomicity claim.'),
    ('src/host_protection.py', 'HostProtection.point', 'call', 'protection.PayloadRecords', 3):
        ('ordered: 4b', 'Canonical H facts and captured D bytes under the checked 4b H-before-D observations; no two-file atomicity claim.'),
    ('src/host_protection.py', 'HostProtection.point', 'call', 'protection.cell', 1):
        ('ordered: 4b', 'Canonical H facts and captured D bytes under the checked 4b H-before-D observations; no two-file atomicity claim.'),
    ('src/host_protection.py', 'HostProtection.point', 'call', 'protection.encoding', 1):
        ('ordered: 4b', 'Canonical H facts and captured D bytes under the checked 4b H-before-D observations; no two-file atomicity claim.'),
    ('src/host_protection.py', 'HostProtection.point', 'call', 'protection.encoding', 2):
        ('ordered: 4b', 'Canonical H facts and captured D bytes under the checked 4b H-before-D observations; no two-file atomicity claim.'),
    ('src/host_protection.py', 'HostProtection.point', 'reference', 'binding.bridge.db', 1):
        ('ordered: 4b', 'Canonical H facts and captured D bytes under the checked 4b H-before-D observations; no two-file atomicity claim.'),
    ('src/host_protection.py', 'HostProtection.point', 'reference', 'binding.bridge.db', 2):
        ('ordered: 4b', 'Canonical H facts and captured D bytes under the checked 4b H-before-D observations; no two-file atomicity claim.'),
    ('src/host_protection.py', 'HostProtection.point', 'reference', 'binding.bridge.lock', 1):
        ('ordered: 4b', 'Canonical H facts and captured D bytes under the checked 4b H-before-D observations; no two-file atomicity claim.'),
    ('src/host_protection.py', 'HostProtection.point', 'relay', 'MessagingStore._peer_payload', 1):
        ('ordered: 4b', 'Canonical H facts and captured D bytes under the checked 4b H-before-D observations; no two-file atomicity claim.'),
    # src/managed_claude_http.py
    ('src/managed_claude_http.py', 'handle_http', 'sql', 'requests', 1):
        ('open: 5b', 'Managed HTTP owner-ID collision checks read mixed requests; future delivery membership is a 5b storage-owner seam.'),
    ('src/managed_claude_http.py', 'handle_http', 'sql', 'requests', 2):
        ('open: 5b', 'Managed HTTP owner-ID collision checks read mixed requests; future delivery membership is a 5b storage-owner seam.'),
    ('src/managed_claude_http.py', 'handle_http', 'sql_definition', 'requests', 1):
        ('open: 5b', 'Managed HTTP owner-ID collision checks read mixed requests; future delivery membership is a 5b storage-owner seam.'),
    ('src/managed_claude_http.py', 'handle_http', 'sql_definition', 'requests', 2):
        ('open: 5b', 'Managed HTTP owner-ID collision checks read mixed requests; future delivery membership is a 5b storage-owner seam.'),
    # src/officer_actions.py
    ('src/officer_actions.py', 'Session._execute', 'relay', 'MessagingStore.owner_action', 1):
        ('open: 4d3', 'Host relay into snapshot or owner_action/submit reaches U4 or U2; parent remains explicit through 4d3.'),
    ('src/officer_actions.py', 'Session._execute_many', 'relay', 'MessagingStore.owner_action', 1):
        ('open: 4d3', 'Host relay into snapshot or owner_action/submit reaches U4 or U2; parent remains explicit through 4d3.'),
    ('src/officer_actions.py', 'receipts', 'relay', 'MessagingStore.snapshot', 1):
        ('open: 4d3', 'Host relay into snapshot or owner_action/submit reaches U4 or U2; parent remains explicit through 4d3.'),
    # src/officer_messaging.py
    ('src/officer_messaging.py', 'MessagingStore.__init__', 'call', 'antigravity.Messages', 1):
        ('open: later', 'Current H/native ID binding or exclusive construction before producers; physical namespace/startup binding stays in builds 6-9.'),
    ('src/officer_messaging.py', 'MessagingStore.__init__', 'call', 'claude.ClaudeMod', 1):
        ('open: later', 'Current H/native ID binding or exclusive construction before producers; physical namespace/startup binding stays in builds 6-9.'),
    ('src/officer_messaging.py', 'MessagingStore.__init__', 'call', 'claude.bind_bridges', 1):
        ('open: later', 'Current H/native ID binding or exclusive construction before producers; physical namespace/startup binding stays in builds 6-9.'),
    ('src/officer_messaging.py', 'MessagingStore.__init__', 'call', 'codex.CodexDelivery', 1):
        ('open: later', 'Current H/native ID binding or exclusive construction before producers; physical namespace/startup binding stays in builds 6-9.'),
    ('src/officer_messaging.py', 'MessagingStore.__init__', 'call', 'inbox.cleanup', 1):
        ('open: later', 'Current H/native ID binding or exclusive construction before producers; physical namespace/startup binding stays in builds 6-9.'),
    ('src/officer_messaging.py', 'MessagingStore.__init__', 'call', 'inbox.now_ms', 1):
        ('open: later', 'Current H/native ID binding or exclusive construction before producers; physical namespace/startup binding stays in builds 6-9.'),
    ('src/officer_messaging.py', 'MessagingStore.__init__', 'call', 'inbox.schema', 1):
        ('open: later', 'Current H/native ID binding or exclusive construction before producers; physical namespace/startup binding stays in builds 6-9.'),
    ('src/officer_messaging.py', 'MessagingStore.__init__', 'call', 'owner.ReleaseClock', 1):
        ('open: later', 'Current H/native ID binding or exclusive construction before producers; physical namespace/startup binding stays in builds 6-9.'),
    ('src/officer_messaging.py', 'MessagingStore.__init__', 'call', 'owner.peer_ids', 1):
        ('open: later', 'Current H/native ID binding or exclusive construction before producers; physical namespace/startup binding stays in builds 6-9.'),
    ('src/officer_messaging.py', 'MessagingStore.__init__', 'call', 'peer.PeerBridge', 1):
        ('open: later', 'Current H/native ID binding or exclusive construction before producers; physical namespace/startup binding stays in builds 6-9.'),
    ('src/officer_messaging.py', 'MessagingStore.__init__', 'call', 'peer.SharedBridge', 1):
        ('open: later', 'Current H/native ID binding or exclusive construction before producers; physical namespace/startup binding stays in builds 6-9.'),
    ('src/officer_messaging.py', 'MessagingStore.__init__', 'call', 'peer.shared_schema', 1):
        ('open: later', 'Current H/native ID binding or exclusive construction before producers; physical namespace/startup binding stays in builds 6-9.'),
    ('src/officer_messaging.py', 'MessagingStore.__init__', 'call', 'peer.transaction', 1):
        ('open: later', 'Current H/native ID binding or exclusive construction before producers; physical namespace/startup binding stays in builds 6-9.'),
    ('src/officer_messaging.py', 'MessagingStore.__init__', 'call', 'reply.ReplyDelivery', 1):
        ('open: later', 'Current H/native ID binding or exclusive construction before producers; physical namespace/startup binding stays in builds 6-9.'),
    ('src/officer_messaging.py', 'MessagingStore.__init__', 'reference', 'claude.TRANSPORT', 1):
        ('one-side', 'Scalar constant or error-type reference; no service entrance, SQL or store lock.'),
    ('src/officer_messaging.py', 'MessagingStore.__init__', 'reference', 'inbox.CLEANUP_ROWS', 1):
        ('one-side', 'Scalar constant or error-type reference; no service entrance, SQL or store lock.'),
    ('src/officer_messaging.py', 'MessagingStore.__init__', 'reference', 'peer.DB_TIMEOUT', 1):
        ('one-side', 'Scalar constant or error-type reference; no service entrance, SQL or store lock.'),
    ('src/officer_messaging.py', 'MessagingStore.__init__', 'reference', 'peer.DB_TIMEOUT', 2):
        ('one-side', 'Scalar constant or error-type reference; no service entrance, SQL or store lock.'),
    ('src/officer_messaging.py', 'MessagingStore.__init__', 'relay', 'MessagingStore._reconcile_fulfillments', 1):
        ('open: later', 'Current H/native ID binding or exclusive construction before producers; physical namespace/startup binding stays in builds 6-9.'),
    ('src/officer_messaging.py', 'MessagingStore.__init__', 'relay', 'MessagingStore._rows', 1):
        ('open: later', 'Current H/native ID binding or exclusive construction before producers; physical namespace/startup binding stays in builds 6-9.'),
    ('src/officer_messaging.py', 'MessagingStore.__init__', 'relay', 'MessagingStore._save', 1):
        ('open: later', 'Current H/native ID binding or exclusive construction before producers; physical namespace/startup binding stays in builds 6-9.'),
    ('src/officer_messaging.py', 'MessagingStore._apply_claude', 'reference', 'peer.PEER_WARNING', 1):
        ('one-side', 'Scalar constant or error-type reference; no service entrance, SQL or store lock.'),
    ('src/officer_messaging.py', 'MessagingStore._attachment_reserved', 'call', 'namespace.Namespace', 1):
        ('open: later', 'Current H/native ID binding or exclusive construction before producers; physical namespace/startup binding stays in builds 6-9.'),
    ('src/officer_messaging.py', 'MessagingStore._attachment_reserved', 'call', 'namespace.foreign_class', 1):
        ('open: later', 'Current H/native ID binding or exclusive construction before producers; physical namespace/startup binding stays in builds 6-9.'),
    ('src/officer_messaging.py', 'MessagingStore._chain_warnings', 'call', 'codex.valid_uuid', 1):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore._check_directory_owner', 'call', 'antigravity.owner_pins.get', 1):
        ('one-side', 'Pure validation/errors, host cache/control annotations or detached provider transport/discovery; no D-held host callback.'),
    ('src/officer_messaging.py', 'MessagingStore._check_directory_owner', 'call', 'shared.directory._entries.get', 1):
        ('one-side', 'Pure validation/errors, host cache/control annotations or detached provider transport/discovery; no D-held host callback.'),
    ('src/officer_messaging.py', 'MessagingStore._check_directory_owner', 'reference', 'shared.directory', 1):
        ('one-side', 'Pure validation/errors, host cache/control annotations or detached provider transport/discovery; no D-held host callback.'),
    ('src/officer_messaging.py', 'MessagingStore._check_directory_owner', 'reference', 'shared.directory.lock', 1):
        ('one-side', 'Pure validation/errors, host cache/control annotations or detached provider transport/discovery; no D-held host callback.'),
    ('src/officer_messaging.py', 'MessagingStore._check_owner_slots', 'call', 'codex.MessagingError', 1):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore._check_owner_slots', 'call', 'owner_admission.check_slots', 1):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore._check_owner_slots', 'reference', 'owner_admission.OwnerAdmissionError', 1):
        ('one-side', 'Scalar constant or error-type reference; no service entrance, SQL or store lock.'),
    ('src/officer_messaging.py', 'MessagingStore._check_previous_codex_terminal', 'call', 'codex._check_previous_codex_terminal', 1):
        ('one-side', 'Pure validation/errors, host cache/control annotations or detached provider transport/discovery; no D-held host callback.'),
    ('src/officer_messaging.py', 'MessagingStore._codex_explicit_turn', 'call', 'codex.CodexDelivery._codex_explicit_turn', 1):
        ('one-side', 'Pure validation/errors, host cache/control annotations or detached provider transport/discovery; no D-held host callback.'),
    ('src/officer_messaging.py', 'MessagingStore._codex_gap', 'call', 'codex.CodexDelivery._codex_gap', 1):
        ('one-side', 'Pure validation/errors, host cache/control annotations or detached provider transport/discovery; no D-held host callback.'),
    ('src/officer_messaging.py', 'MessagingStore._codex_record_turn', 'call', 'codex.CodexDelivery._codex_record_turn', 1):
        ('one-side', 'Pure validation/errors, host cache/control annotations or detached provider transport/discovery; no D-held host callback.'),
    ('src/officer_messaging.py', 'MessagingStore._consume', 'call', 'codex._consume', 1):
        ('one-side', 'Pure validation/errors, host cache/control annotations or detached provider transport/discovery; no D-held host callback.'),
    ('src/officer_messaging.py', 'MessagingStore._control_target', 'call', 'claude.recorded_parent', 1):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore._control_target', 'call', 'codex.MessagingError', 1):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore._control_target', 'call', 'codex.MessagingError', 2):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore._control_target', 'call', 'codex.MessagingError', 3):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore._control_target', 'call', 'codex.MessagingError', 4):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore._control_target', 'call', 'codex.MessagingError', 5):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore._control_target', 'call', 'codex.MessagingError', 6):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore._control_target', 'call', 'codex.MessagingError', 7):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore._control_target', 'call', 'codex.MessagingError', 8):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore._control_target', 'call', 'codex.MessagingError', 9):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore._control_target', 'call', 'codex.MessagingError', 10):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore._control_target', 'call', 'codex.MessagingError', 11):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore._control_target', 'call', 'codex.MessagingError', 12):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore._control_target', 'call', 'codex.MessagingError', 13):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore._control_target', 'call', 'codex.valid_uuid', 1):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore._control_target', 'call', 'codex.valid_uuid', 2):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore._existing_control', 'call', 'codex.MessagingError', 1):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore._existing_control', 'call', 'codex.MessagingError', 2):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore._existing_control', 'call', 'codex.MessagingError', 3):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore._existing_control', 'call', 'codex.MessagingError', 4):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore._existing_control', 'relay', 'MessagingStore._reject_attachment_reservation', 1):
        ('open: later', 'Real native ID namespace read, including ask/decision/chain callers; current guard binding remains builds 6-9.'),
    ('src/officer_messaging.py', 'MessagingStore._existing_control', 'sql', 'requests', 1):
        ('open: 5b', 'Mixed row ownership/read/write/capacity seam: caller locks do not activate a new D connection or commit before 5b.'),
    ('src/officer_messaging.py', 'MessagingStore._existing_submission', 'call', 'codex.MessagingError', 1):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore._existing_submission', 'call', 'codex.MessagingError', 2):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore._existing_submission', 'call', 'codex.MessagingError', 3):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore._existing_submission', 'call', 'codex.MessagingError', 4):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore._existing_submission', 'call', 'codex.MessagingError', 5):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore._existing_submission', 'call', 'codex.MessagingError', 6):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore._existing_submission', 'call', 'codex.MessagingError', 7):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore._existing_submission', 'relay', 'MessagingStore._reject_attachment_reservation', 1):
        ('open: later', 'Real native ID namespace read, including ask/decision/chain callers; current guard binding remains builds 6-9.'),
    ('src/officer_messaging.py', 'MessagingStore._existing_submission', 'relay', 'MessagingStore._rows', 1):
        ('open: 5b', 'Mixed row ownership/read/write/capacity seam: caller locks do not activate a new D connection or commit before 5b.'),
    ('src/officer_messaging.py', 'MessagingStore._existing_submission', 'sql', 'requests', 1):
        ('open: 5b', 'Mixed row ownership/read/write/capacity seam: caller locks do not activate a new D connection or commit before 5b.'),
    ('src/officer_messaging.py', 'MessagingStore._existing_submission', 'sql', 'requests', 2):
        ('open: 5b', 'Mixed row ownership/read/write/capacity seam: caller locks do not activate a new D connection or commit before 5b.'),
    ('src/officer_messaging.py', 'MessagingStore._hold_pruned_codex', 'call', 'codex.valid_uuid', 1):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore._hold_pruned_codex', 'call', 'codex.valid_uuid', 2):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore._hold_pruned_codex', 'call', 'lifecycle.begin_hold_episode', 1):
        ('open: 4d3', 'U1/U2/U4 or W/OP parent can hold H across bridge work; 4d3 qualifies order, not final storage routing.'),
    ('src/officer_messaging.py', 'MessagingStore._hold_pruned_codex', 'call', 'lifecycle.exact_admission', 1):
        ('open: 4d3', 'U1/U2/U4 or W/OP parent can hold H across bridge work; 4d3 qualifies order, not final storage routing.'),
    ('src/officer_messaging.py', 'MessagingStore._hold_pruned_codex', 'reference', 'lifecycle.CODEX_RETENTION_HOLD', 1):
        ('one-side', 'Scalar constant or error-type reference; no service entrance, SQL or store lock.'),
    ('src/officer_messaging.py', 'MessagingStore._hold_pruned_codex', 'sql', 'peer_execution', 1):
        ('open: 4d3', 'U1/U2/U4 or W/OP parent can hold H across bridge work; 4d3 qualifies order, not final storage routing.'),
    ('src/officer_messaging.py', 'MessagingStore._hold_pruned_codex', 'sql', 'peer_execution,requests', 1):
        ('open: 4d3', 'U1/U2/U4 or W/OP parent can hold H across bridge work; 4d3 qualifies order, not final storage routing.'),
    ('src/officer_messaging.py', 'MessagingStore._metadata', 'call', 'codex.MessagingError', 1):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore._ordinary_row', 'call', 'owner.peer_ids', 1):
        ('open: 5b', 'Mixed row ownership/read/write/capacity seam: caller locks do not activate a new D connection or commit before 5b.'),
    ('src/officer_messaging.py', 'MessagingStore._peer_payload', 'call', 'joint.JointRecords', 1):
        ('ordered: 4b', 'Joint protected lookup retains its shared snapshot/patch route and explicit split H-before-D observation.'),
    ('src/officer_messaging.py', 'MessagingStore._peer_payload', 'call', 'joint.protected_payload', 1):
        ('ordered: 4b', 'Joint protected lookup retains its shared snapshot/patch route and explicit split H-before-D observation.'),
    ('src/officer_messaging.py', 'MessagingStore._poll', 'call', 'codex._poll', 1):
        ('one-side', 'Pure validation/errors, host cache/control annotations or detached provider transport/discovery; no D-held host callback.'),
    ('src/officer_messaging.py', 'MessagingStore._poll', 'reference', 'claude.TRANSPORT', 1):
        ('one-side', 'Scalar constant or error-type reference; no service entrance, SQL or store lock.'),
    ('src/officer_messaging.py', 'MessagingStore._prepare_directory_owner', 'reference', 'peer.PeerRetry', 1):
        ('one-side', 'Scalar constant or error-type reference; no service entrance, SQL or store lock.'),
    ('src/officer_messaging.py', 'MessagingStore._previous_codex_envelope', 'call', 'codex._previous_codex_envelope', 1):
        ('one-side', 'Pure validation/errors, host cache/control annotations or detached provider transport/discovery; no D-held host callback.'),
    ('src/officer_messaging.py', 'MessagingStore._previous_codex_terminal', 'call', 'codex._previous_codex_terminal', 1):
        ('one-side', 'Pure validation/errors, host cache/control annotations or detached provider transport/discovery; no D-held host callback.'),
    ('src/officer_messaging.py', 'MessagingStore._prune', 'relay', 'MessagingStore._prune_rows', 1):
        ('open: 4d3', 'U1/U2/U4 or W/OP parent can hold H across bridge work; 4d3 qualifies order, not final storage routing.'),
    ('src/officer_messaging.py', 'MessagingStore._prune', 'relay', 'MessagingStore._prune_rows', 2):
        ('open: 4d3', 'U1/U2/U4 or W/OP parent can hold H across bridge work; 4d3 qualifies order, not final storage routing.'),
    ('src/officer_messaging.py', 'MessagingStore._prune_rows', 'call', 'lifecycle.exact_admission', 1):
        ('open: 4d3', 'U1/U2/U4 or W/OP parent can hold H across bridge work; 4d3 qualifies order, not final storage routing.'),
    ('src/officer_messaging.py', 'MessagingStore._prune_rows', 'call', 'lifecycle.get', 1):
        ('open: 4d3', 'U1/U2/U4 or W/OP parent can hold H across bridge work; 4d3 qualifies order, not final storage routing.'),
    ('src/officer_messaging.py', 'MessagingStore._prune_rows', 'call', 'lifecycle.reconcile', 1):
        ('open: 4d3', 'U1/U2/U4 or W/OP parent can hold H across bridge work; 4d3 qualifies order, not final storage routing.'),
    ('src/officer_messaging.py', 'MessagingStore._prune_rows', 'call', 'lifecycle.reconcile', 2):
        ('open: 4d3', 'U1/U2/U4 or W/OP parent can hold H across bridge work; 4d3 qualifies order, not final storage routing.'),
    ('src/officer_messaging.py', 'MessagingStore._prune_rows', 'call', 'lifecycle.valid_payload', 1):
        ('open: 4d3', 'U1/U2/U4 or W/OP parent can hold H across bridge work; 4d3 qualifies order, not final storage routing.'),
    ('src/officer_messaging.py', 'MessagingStore._prune_rows', 'relay', 'MessagingStore._attachment_reserved', 1):
        ('open: 4d3', 'U1/U2/U4 or W/OP parent can hold H across bridge work; 4d3 qualifies order, not final storage routing.'),
    ('src/officer_messaging.py', 'MessagingStore._prune_rows', 'relay', 'MessagingStore._hold_pruned_codex', 1):
        ('open: 4d3', 'U1/U2/U4 or W/OP parent can hold H across bridge work; 4d3 qualifies order, not final storage routing.'),
    ('src/officer_messaging.py', 'MessagingStore._prune_rows', 'relay', 'MessagingStore._ordinary_row', 1):
        ('open: 4d3', 'U1/U2/U4 or W/OP parent can hold H across bridge work; 4d3 qualifies order, not final storage routing.'),
    ('src/officer_messaging.py', 'MessagingStore._prune_rows', 'relay', 'MessagingStore._ordinary_row', 2):
        ('open: 4d3', 'U1/U2/U4 or W/OP parent can hold H across bridge work; 4d3 qualifies order, not final storage routing.'),
    ('src/officer_messaging.py', 'MessagingStore._prune_rows', 'sql', 'requests', 1):
        ('open: 4d3', 'U1/U2/U4 or W/OP parent can hold H across bridge work; 4d3 qualifies order, not final storage routing.'),
    ('src/officer_messaging.py', 'MessagingStore._prune_rows', 'sql', 'requests', 2):
        ('open: 4d3', 'U1/U2/U4 or W/OP parent can hold H across bridge work; 4d3 qualifies order, not final storage routing.'),
    ('src/officer_messaging.py', 'MessagingStore._prune_rows', 'sql', 'requests,shared_bridge_requests', 1):
        ('open: 4d3', 'U1/U2/U4 or W/OP parent can hold H across bridge work; 4d3 qualifies order, not final storage routing.'),
    ('src/officer_messaging.py', 'MessagingStore._prune_rows', 'sql', 'shared_bridge_requests', 1):
        ('open: 4d3', 'U1/U2/U4 or W/OP parent can hold H across bridge work; 4d3 qualifies order, not final storage routing.'),
    ('src/officer_messaging.py', 'MessagingStore._public_request', 'relay', 'MessagingStore._attachment_reserved', 1):
        ('open: 5b', 'Mixed row ownership/read/write/capacity seam: caller locks do not activate a new D connection or commit before 5b.'),
    ('src/officer_messaging.py', 'MessagingStore._queue_codex', 'call', 'codex._queue_codex', 1):
        ('one-side', 'Pure validation/errors, host cache/control annotations or detached provider transport/discovery; no D-held host callback.'),
    ('src/officer_messaging.py', 'MessagingStore._queue_row', 'call', 'claude.capability', 1):
        ('ordered: 4c1', 'Claude capability/setup enters its already-qualified H-before-D C region; caller owns no D parent.'),
    ('src/officer_messaging.py', 'MessagingStore._queue_row', 'call', 'codex.MessagingError', 1):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore._queue_row', 'reference', 'claude.TRANSPORT', 1):
        ('one-side', 'Scalar constant or error-type reference; no service entrance, SQL or store lock.'),
    ('src/officer_messaging.py', 'MessagingStore._reconcile_fulfillments', 'call', 'codex.valid_uuid', 1):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore._reconcile_fulfillments', 'call', 'codex.valid_uuid', 2):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore._reconcile_fulfillments', 'call', 'codex.valid_uuid', 3):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore._reconcile_fulfillments', 'call', 'codex.valid_uuid', 4):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore._reconcile_fulfillments', 'call', 'codex.valid_uuid', 5):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore._reconcile_fulfillments', 'call', 'codex.valid_uuid', 6):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore._reconcile_fulfillments', 'call', 'owner.launches', 1):
        ('open: 4d3', 'U6 is live under submit_control as well as startup; launches and mixed-row reads require the 4d3 parent closure.'),
    ('src/officer_messaging.py', 'MessagingStore._reconcile_fulfillments', 'reference', 'owner.ReadUnavailable', 1):
        ('one-side', 'Scalar constant or error-type reference; no service entrance, SQL or store lock.'),
    ('src/officer_messaging.py', 'MessagingStore._reconcile_fulfillments', 'relay', 'MessagingStore._rows', 1):
        ('open: 4d3', 'U6 is live under submit_control as well as startup; launches and mixed-row reads require the 4d3 parent closure.'),
    ('src/officer_messaging.py', 'MessagingStore._refuse_continued', 'call', 'codex.MessagingError', 1):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore._reject_attachment_reservation', 'call', 'codex.MessagingError', 1):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore._reject_attachment_reservation', 'call', 'codex.MessagingError', 2):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore._reject_attachment_reservation', 'call', 'codex.MessagingError', 3):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore._reject_attachment_reservation', 'call', 'codex.MessagingError', 4):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore._reject_attachment_reservation', 'call', 'namespace.Namespace', 1):
        ('open: later', 'Current H/native ID binding or exclusive construction before producers; physical namespace/startup binding stays in builds 6-9.'),
    ('src/officer_messaging.py', 'MessagingStore._reject_attachment_reservation', 'call', 'namespace.foreign_class', 1):
        ('open: later', 'Current H/native ID binding or exclusive construction before producers; physical namespace/startup binding stays in builds 6-9.'),
    ('src/officer_messaging.py', 'MessagingStore._reject_expired_control', 'call', 'codex.MessagingError', 1):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore._release_scanned_at', 'reference', 'owner.scanned_at', 1):
        ('one-side', 'Pure validation/errors, host cache/control annotations or detached provider transport/discovery; no D-held host callback.'),
    ('src/officer_messaging.py', 'MessagingStore._row_classification_count', 'call', 'lifecycle.exact_admission', 1):
        ('one-side', 'Bounded classification or retained fulfilment at exclusive startup, before producers run.'),
    ('src/officer_messaging.py', 'MessagingStore._row_classification_count', 'call', 'lifecycle.has_admission', 1):
        ('one-side', 'Bounded classification or retained fulfilment at exclusive startup, before producers run.'),
    ('src/officer_messaging.py', 'MessagingStore._row_classification_count', 'sql', 'requests', 1):
        ('one-side', 'Bounded classification or retained fulfilment at exclusive startup, before producers run.'),
    ('src/officer_messaging.py', 'MessagingStore._rows', 'call', 'codex.valid_uuid', 1):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore._rows', 'call', 'owner.peer_ids', 1):
        ('open: 5b', 'Mixed row ownership/read/write/capacity seam: caller locks do not activate a new D connection or commit before 5b.'),
    ('src/officer_messaging.py', 'MessagingStore._rows', 'sql', 'requests', 1):
        ('open: 5b', 'Mixed row ownership/read/write/capacity seam: caller locks do not activate a new D connection or commit before 5b.'),
    ('src/officer_messaging.py', 'MessagingStore._run', 'reference', 'owner.ReadUnavailable', 1):
        ('one-side', 'Scalar constant or error-type reference; no service entrance, SQL or store lock.'),
    ('src/officer_messaging.py', 'MessagingStore._save', 'relay', 'MessagingStore._write_request', 1):
        ('open: 5b', 'Mixed row ownership/read/write/capacity seam: caller locks do not activate a new D connection or commit before 5b.'),
    ('src/officer_messaging.py', 'MessagingStore._save', 'relay', 'MessagingStore._write_request', 2):
        ('open: 5b', 'Mixed row ownership/read/write/capacity seam: caller locks do not activate a new D connection or commit before 5b.'),
    ('src/officer_messaging.py', 'MessagingStore._send', 'reference', 'claude.TRANSPORT', 1):
        ('one-side', 'Scalar constant or error-type reference; no service entrance, SQL or store lock.'),
    ('src/officer_messaging.py', 'MessagingStore._tail_key', 'call', 'codex.CodexDelivery._tail_key', 1):
        ('one-side', 'Pure validation/errors, host cache/control annotations or detached provider transport/discovery; no D-held host callback.'),
    ('src/officer_messaging.py', 'MessagingStore._target_log', 'call', 'codex.MessagingError', 1):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore._timestamp', 'call', 'codex.timestamp', 1):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore._unavailable_reason', 'call', 'owner.claude_setup_present', 1):
        ('open: 4d3', 'U1/U2/U4 or W/OP parent can hold H across bridge work; 4d3 qualifies order, not final storage routing.'),
    ('src/officer_messaging.py', 'MessagingStore._withhold_codex_peer_end', 'call', 'codex.CodexDelivery._withhold_codex_peer_end', 1):
        ('one-side', 'Pure validation/errors, host cache/control annotations or detached provider transport/discovery; no D-held host callback.'),
    ('src/officer_messaging.py', 'MessagingStore._worker_current', 'relay', 'MessagingStore._attachment_reserved', 1):
        ('open: 5b', 'Mixed row ownership/read/write/capacity seam: caller locks do not activate a new D connection or commit before 5b.'),
    ('src/officer_messaging.py', 'MessagingStore._worker_current', 'sql', 'requests', 1):
        ('open: 5b', 'Mixed row ownership/read/write/capacity seam: caller locks do not activate a new D connection or commit before 5b.'),
    ('src/officer_messaging.py', 'MessagingStore._write_request', 'call', 'lifecycle.get', 1):
        ('open: 5b', 'Mixed row ownership/read/write/capacity seam: caller locks do not activate a new D connection or commit before 5b.'),
    ('src/officer_messaging.py', 'MessagingStore._write_request', 'call', 'lifecycle.project_terminal', 1):
        ('open: 5b', 'Mixed row ownership/read/write/capacity seam: caller locks do not activate a new D connection or commit before 5b.'),
    ('src/officer_messaging.py', 'MessagingStore._write_request', 'call', 'lifecycle.project_terminal', 2):
        ('open: 5b', 'Mixed row ownership/read/write/capacity seam: caller locks do not activate a new D connection or commit before 5b.'),
    ('src/officer_messaging.py', 'MessagingStore._write_request', 'call', 'lifecycle.reconcile', 1):
        ('open: 5b', 'Mixed row ownership/read/write/capacity seam: caller locks do not activate a new D connection or commit before 5b.'),
    ('src/officer_messaging.py', 'MessagingStore._write_request', 'call', 'progress.ensure', 1):
        ('open: 5b', 'Mixed row ownership/read/write/capacity seam: caller locks do not activate a new D connection or commit before 5b.'),
    ('src/officer_messaging.py', 'MessagingStore._write_request', 'call', 'progress.observe', 1):
        ('open: 5b', 'Mixed row ownership/read/write/capacity seam: caller locks do not activate a new D connection or commit before 5b.'),
    ('src/officer_messaging.py', 'MessagingStore._write_request', 'call', 'records.DeliveryRecords._borrowed', 1):
        ('open: 5b', 'Mixed row ownership/read/write/capacity seam: caller locks do not activate a new D connection or commit before 5b.'),
    ('src/officer_messaging.py', 'MessagingStore._write_request', 'call', 'records.DeliveryRecords._borrowed', 2):
        ('open: 5b', 'Mixed row ownership/read/write/capacity seam: caller locks do not activate a new D connection or commit before 5b.'),
    ('src/officer_messaging.py', 'MessagingStore._write_request', 'call', 'records.replace_changed_request', 1):
        ('open: 5b', 'Mixed row ownership/read/write/capacity seam: caller locks do not activate a new D connection or commit before 5b.'),
    ('src/officer_messaging.py', 'MessagingStore._write_request', 'call', 'records.replace_request', 1):
        ('open: 5b', 'Mixed row ownership/read/write/capacity seam: caller locks do not activate a new D connection or commit before 5b.'),
    ('src/officer_messaging.py', 'MessagingStore._write_request', 'reference', 'lifecycle.CODEX_RETENTION_HOLD', 1):
        ('one-side', 'Scalar constant or error-type reference; no service entrance, SQL or store lock.'),
    ('src/officer_messaging.py', 'MessagingStore._write_request', 'relay', 'MessagingStore._attachment_reserved', 1):
        ('open: 5b', 'Mixed row ownership/read/write/capacity seam: caller locks do not activate a new D connection or commit before 5b.'),
    ('src/officer_messaging.py', 'MessagingStore._write_request', 'relay', 'MessagingStore._ordinary_row', 1):
        ('open: 5b', 'Mixed row ownership/read/write/capacity seam: caller locks do not activate a new D connection or commit before 5b.'),
    ('src/officer_messaging.py', 'MessagingStore._write_request', 'sql', 'requests', 1):
        ('open: 5b', 'Mixed row ownership/read/write/capacity seam: caller locks do not activate a new D connection or commit before 5b.'),
    ('src/officer_messaging.py', 'MessagingStore._write_request', 'sql', 'requests', 2):
        ('open: 5b', 'Mixed row ownership/read/write/capacity seam: caller locks do not activate a new D connection or commit before 5b.'),
    ('src/officer_messaging.py', 'MessagingStore.check_owner_request_namespace', 'relay', 'MessagingStore._reject_attachment_reservation', 1):
        ('open: later', 'Real native ID namespace read, including ask/decision/chain callers; current guard binding remains builds 6-9.'),
    ('src/officer_messaging.py', 'MessagingStore.claim_ask', 'call', 'codex.MessagingError', 1):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore.claim_ask', 'call', 'codex.MessagingError', 2):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore.claim_ask', 'call', 'codex.MessagingError', 3):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore.claim_ask', 'call', 'codex.MessagingError', 4):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore.claim_ask', 'call', 'codex.MessagingError', 5):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore.claim_ask', 'call', 'codex.MessagingError', 6):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore.claim_ask', 'call', 'codex.valid_uuid', 1):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore.claim_ask', 'relay', 'MessagingStore._reject_attachment_reservation', 1):
        ('open: later', 'Real native ID namespace read, including ask/decision/chain callers; current guard binding remains builds 6-9.'),
    ('src/officer_messaging.py', 'MessagingStore.close', 'call', 'shared.directory_thread.join', 1):
        ('one-side', 'Pure validation/errors, host cache/control annotations or detached provider transport/discovery; no D-held host callback.'),
    ('src/officer_messaging.py', 'MessagingStore.close', 'call', 'shared.readiness_thread.join', 1):
        ('one-side', 'Pure validation/errors, host cache/control annotations or detached provider transport/discovery; no D-held host callback.'),
    ('src/officer_messaging.py', 'MessagingStore.close', 'reference', 'shared.directory_thread', 1):
        ('one-side', 'Pure validation/errors, host cache/control annotations or detached provider transport/discovery; no D-held host callback.'),
    ('src/officer_messaging.py', 'MessagingStore.close', 'reference', 'shared.readiness_thread', 1):
        ('one-side', 'Pure validation/errors, host cache/control annotations or detached provider transport/discovery; no D-held host callback.'),
    ('src/officer_messaging.py', 'MessagingStore.codex_app_running', 'reference', 'codex.app_running', 1):
        ('one-side', 'Pure validation/errors, host cache/control annotations or detached provider transport/discovery; no D-held host callback.'),
    ('src/officer_messaging.py', 'MessagingStore.codex_available', 'reference', 'codex.available', 1):
        ('one-side', 'Pure validation/errors, host cache/control annotations or detached provider transport/discovery; no D-held host callback.'),
    ('src/officer_messaging.py', 'MessagingStore.decide_ask', 'call', 'codex.MessagingError', 1):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore.decide_ask', 'call', 'codex.MessagingError', 2):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore.decide_ask', 'call', 'codex.MessagingError', 3):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore.decide_ask', 'call', 'codex.MessagingError', 4):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore.decide_ask', 'call', 'codex.MessagingError', 5):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore.decide_ask', 'call', 'codex.valid_uuid', 1):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore.decide_ask', 'relay', 'MessagingStore._reject_attachment_reservation', 1):
        ('open: later', 'Real native ID namespace read, including ask/decision/chain callers; current guard binding remains builds 6-9.'),
    ('src/officer_messaging.py', 'MessagingStore.delivery_record', 'call', 'codex.valid_uuid', 1):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore.delivery_record', 'relay', 'MessagingStore._rows', 1):
        ('open: 5b', 'Mixed row ownership/read/write/capacity seam: caller locks do not activate a new D connection or commit before 5b.'),
    ('src/officer_messaging.py', 'MessagingStore.directory_owner_target', 'call', 'antigravity.owner_target', 1):
        ('one-side', 'Pure validation/errors, host cache/control annotations or detached provider transport/discovery; no D-held host callback.'),
    ('src/officer_messaging.py', 'MessagingStore.directory_owner_target', 'call', 'antigravity.target', 1):
        ('one-side', 'Pure validation/errors, host cache/control annotations or detached provider transport/discovery; no D-held host callback.'),
    ('src/officer_messaging.py', 'MessagingStore.directory_owner_target', 'call', 'claude.capability', 1):
        ('ordered: 4c1', 'Claude capability/setup enters its already-qualified H-before-D C region; caller owns no D parent.'),
    ('src/officer_messaging.py', 'MessagingStore.directory_owner_target', 'call', 'codex.MessagingError', 1):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore.directory_owner_target', 'call', 'codex.MessagingError', 2):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore.directory_owner_target', 'call', 'codex.MessagingError', 3):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore.directory_owner_target', 'call', 'codex.MessagingError', 4):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore.directory_owner_target', 'call', 'codex.MessagingError', 5):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore.directory_owner_target', 'call', 'codex.MessagingError', 6):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore.directory_owner_target', 'call', 'peer.PeerRetry', 1):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore.directory_owner_target', 'call', 'shared._discovery_in_progress', 1):
        ('one-side', 'Pure validation/errors, host cache/control annotations or detached provider transport/discovery; no D-held host callback.'),
    ('src/officer_messaging.py', 'MessagingStore.directory_owner_target', 'call', 'shared._preflight', 1):
        ('one-side', 'Pure validation/errors, host cache/control annotations or detached provider transport/discovery; no D-held host callback.'),
    ('src/officer_messaging.py', 'MessagingStore.directory_owner_target', 'call', 'shared._quiet_evidence', 1):
        ('one-side', 'Pure validation/errors, host cache/control annotations or detached provider transport/discovery; no D-held host callback.'),
    ('src/officer_messaging.py', 'MessagingStore.directory_owner_target', 'call', 'shared._resolve', 1):
        ('one-side', 'Pure validation/errors, host cache/control annotations or detached provider transport/discovery; no D-held host callback.'),
    ('src/officer_messaging.py', 'MessagingStore.directory_owner_target', 'call', 'shared._wake_refusal', 1):
        ('one-side', 'Pure validation/errors, host cache/control annotations or detached provider transport/discovery; no D-held host callback.'),
    ('src/officer_messaging.py', 'MessagingStore.directory_owner_target', 'call', 'shared._wake_subject', 1):
        ('one-side', 'Pure validation/errors, host cache/control annotations or detached provider transport/discovery; no D-held host callback.'),
    ('src/officer_messaging.py', 'MessagingStore.directory_owner_target', 'call', 'shared.directory.resolve', 1):
        ('one-side', 'Pure validation/errors, host cache/control annotations or detached provider transport/discovery; no D-held host callback.'),
    ('src/officer_messaging.py', 'MessagingStore.directory_owner_target', 'call', 'shared.directory.status', 1):
        ('one-side', 'Pure validation/errors, host cache/control annotations or detached provider transport/discovery; no D-held host callback.'),
    ('src/officer_messaging.py', 'MessagingStore.directory_owner_target', 'call', 'shared.directory.status', 2):
        ('one-side', 'Pure validation/errors, host cache/control annotations or detached provider transport/discovery; no D-held host callback.'),
    ('src/officer_messaging.py', 'MessagingStore.directory_owner_target', 'call', 'shared.ensure_directory', 1):
        ('one-side', 'Pure validation/errors, host cache/control annotations or detached provider transport/discovery; no D-held host callback.'),
    ('src/officer_messaging.py', 'MessagingStore.directory_owner_target', 'reference', 'claude.TRANSPORT', 1):
        ('one-side', 'Scalar constant or error-type reference; no service entrance, SQL or store lock.'),
    ('src/officer_messaging.py', 'MessagingStore.directory_owner_target', 'reference', 'claude.TRANSPORT', 2):
        ('one-side', 'Scalar constant or error-type reference; no service entrance, SQL or store lock.'),
    ('src/officer_messaging.py', 'MessagingStore.directory_owner_target', 'reference', 'peer.PeerError', 1):
        ('one-side', 'Scalar constant or error-type reference; no service entrance, SQL or store lock.'),
    ('src/officer_messaging.py', 'MessagingStore.directory_owner_target', 'reference', 'peer.PeerError', 2):
        ('one-side', 'Scalar constant or error-type reference; no service entrance, SQL or store lock.'),
    ('src/officer_messaging.py', 'MessagingStore.directory_owner_target', 'reference', 'peer.PeerError', 3):
        ('one-side', 'Scalar constant or error-type reference; no service entrance, SQL or store lock.'),
    ('src/officer_messaging.py', 'MessagingStore.directory_owner_target', 'reference', 'peer.PeerError', 4):
        ('one-side', 'Scalar constant or error-type reference; no service entrance, SQL or store lock.'),
    ('src/officer_messaging.py', 'MessagingStore.directory_owner_target', 'reference', 'peer.PeerRetry', 1):
        ('one-side', 'Scalar constant or error-type reference; no service entrance, SQL or store lock.'),
    ('src/officer_messaging.py', 'MessagingStore.directory_owner_target', 'reference', 'peer.QuietCheckLimit', 1):
        ('one-side', 'Scalar constant or error-type reference; no service entrance, SQL or store lock.'),
    ('src/officer_messaging.py', 'MessagingStore.directory_owner_target', 'reference', 'shared.directory', 1):
        ('one-side', 'Pure validation/errors, host cache/control annotations or detached provider transport/discovery; no D-held host callback.'),
    ('src/officer_messaging.py', 'MessagingStore.end_chain', 'call', 'codex.MessagingError', 1):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore.end_chain', 'call', 'codex.valid_uuid', 1):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore.end_chain', 'call', 'codex.valid_uuid', 2):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore.end_chain', 'relay', 'MessagingStore._reject_attachment_reservation', 1):
        ('open: later', 'Real native ID namespace read, including ask/decision/chain callers; current guard binding remains builds 6-9.'),
    ('src/officer_messaging.py', 'MessagingStore.owner_action', 'call', 'codex.MessagingError', 1):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore.owner_action', 'call', 'codex.MessagingError', 2):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore.owner_action', 'relay', 'MessagingStore.submit', 1):
        ('open: 4d3', 'U1/U2/U4 or W/OP parent can hold H across bridge work; 4d3 qualifies order, not final storage routing.'),
    ('src/officer_messaging.py', 'MessagingStore.owner_capabilities', 'call', 'antigravity.owner_target', 1):
        ('one-side', 'Pure validation/errors, host cache/control annotations or detached provider transport/discovery; no D-held host callback.'),
    ('src/officer_messaging.py', 'MessagingStore.owner_capabilities', 'call', 'antigravity.status', 1):
        ('one-side', 'Pure validation/errors, host cache/control annotations or detached provider transport/discovery; no D-held host callback.'),
    ('src/officer_messaging.py', 'MessagingStore.owner_capabilities', 'call', 'claude.capability', 1):
        ('ordered: 4c1', 'Claude capability/setup enters its already-qualified H-before-D C region; caller owns no D parent.'),
    ('src/officer_messaging.py', 'MessagingStore.owner_capabilities', 'call', 'claude.recorded_parent', 1):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore.owner_capabilities', 'call', 'claude.setup_status', 1):
        ('ordered: 4c1', 'Claude capability/setup enters its already-qualified H-before-D C region; caller owns no D parent.'),
    ('src/officer_messaging.py', 'MessagingStore.owner_capabilities', 'call', 'codex.MessagingError', 1):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore.owner_capabilities', 'reference', 'antigravity.OFF', 1):
        ('one-side', 'Scalar constant or error-type reference; no service entrance, SQL or store lock.'),
    ('src/officer_messaging.py', 'MessagingStore.owner_capabilities', 'reference', 'peer.PeerError', 1):
        ('one-side', 'Scalar constant or error-type reference; no service entrance, SQL or store lock.'),
    ('src/officer_messaging.py', 'MessagingStore.owner_capabilities', 'reference', 'peer.PeerError', 2):
        ('one-side', 'Scalar constant or error-type reference; no service entrance, SQL or store lock.'),
    ('src/officer_messaging.py', 'MessagingStore.probe', 'call', 'codex.probe', 1):
        ('one-side', 'Pure validation/errors, host cache/control annotations or detached provider transport/discovery; no D-held host callback.'),
    ('src/officer_messaging.py', 'MessagingStore.relay_chains', 'call', 'codex.valid_uuid', 1):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore.relay_chains', 'call', 'codex.valid_uuid', 2):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore.snapshot', 'call', 'antigravity.status', 1):
        ('open: 4d3', 'U1/U2/U4 or W/OP parent can hold H across bridge work; 4d3 qualifies order, not final storage routing.'),
    ('src/officer_messaging.py', 'MessagingStore.snapshot', 'call', 'claude.any_ready', 1):
        ('open: 4d3', 'U1/U2/U4 or W/OP parent can hold H across bridge work; 4d3 qualifies order, not final storage routing.'),
    ('src/officer_messaging.py', 'MessagingStore.snapshot', 'relay', 'MessagingStore._attachment_reserved', 1):
        ('open: 4d3', 'U1/U2/U4 or W/OP parent can hold H across bridge work; 4d3 qualifies order, not final storage routing.'),
    ('src/officer_messaging.py', 'MessagingStore.snapshot', 'relay', 'MessagingStore._rows', 1):
        ('open: 4d3', 'U1/U2/U4 or W/OP parent can hold H across bridge work; 4d3 qualifies order, not final storage routing.'),
    ('src/officer_messaging.py', 'MessagingStore.snapshot', 'relay', 'MessagingStore._unavailable_reason', 1):
        ('open: 4d3', 'U1/U2/U4 or W/OP parent can hold H across bridge work; 4d3 qualifies order, not final storage routing.'),
    ('src/officer_messaging.py', 'MessagingStore.start', 'call', 'shared.ensure_directory', 1):
        ('open: 4d3', 'U1/U2/U4 or W/OP parent can hold H across bridge work; 4d3 qualifies order, not final storage routing.'),
    ('src/officer_messaging.py', 'MessagingStore.start', 'reference', 'shared.enabled', 1):
        ('one-side', 'In-memory shared enable flag; no owner-page call, SQL or store lock.'),
    ('src/officer_messaging.py', 'MessagingStore.submit', 'call', 'antigravity.owner_target', 1):
        ('open: 4d3', 'U1/U2/U4 or W/OP parent can hold H across bridge work; 4d3 qualifies order, not final storage routing.'),
    ('src/officer_messaging.py', 'MessagingStore.submit', 'call', 'codex.MessagingError', 1):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore.submit', 'call', 'codex.MessagingError', 2):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore.submit', 'call', 'codex.MessagingError', 3):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore.submit', 'call', 'codex.MessagingError', 4):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore.submit', 'call', 'codex.MessagingError', 5):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore.submit', 'call', 'codex.MessagingError', 6):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore.submit', 'call', 'codex.valid_uuid', 1):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore.submit', 'call', 'codex.valid_uuid', 2):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore.submit', 'call', 'owner_admission.admit', 1):
        ('open: 4d3', 'U1/U2/U4 or W/OP parent can hold H across bridge work; 4d3 qualifies order, not final storage routing.'),
    ('src/officer_messaging.py', 'MessagingStore.submit', 'reference', 'owner_admission.OwnerAdmissionError', 1):
        ('one-side', 'Scalar constant or error-type reference; no service entrance, SQL or store lock.'),
    ('src/officer_messaging.py', 'MessagingStore.submit', 'reference', 'peer.PeerError', 1):
        ('one-side', 'Scalar constant or error-type reference; no service entrance, SQL or store lock.'),
    ('src/officer_messaging.py', 'MessagingStore.submit', 'reference', 'peer.PeerError', 2):
        ('one-side', 'Scalar constant or error-type reference; no service entrance, SQL or store lock.'),
    ('src/officer_messaging.py', 'MessagingStore.submit', 'relay', 'MessagingStore._prune', 1):
        ('open: 4d3', 'U1/U2/U4 or W/OP parent can hold H across bridge work; 4d3 qualifies order, not final storage routing.'),
    ('src/officer_messaging.py', 'MessagingStore.submit', 'relay', 'MessagingStore._queue_row', 1):
        ('open: 4d3', 'U1/U2/U4 or W/OP parent can hold H across bridge work; 4d3 qualifies order, not final storage routing.'),
    ('src/officer_messaging.py', 'MessagingStore.submit', 'relay', 'MessagingStore._queue_row', 2):
        ('open: 4d3', 'U1/U2/U4 or W/OP parent can hold H across bridge work; 4d3 qualifies order, not final storage routing.'),
    ('src/officer_messaging.py', 'MessagingStore.submit', 'relay', 'MessagingStore._reject_attachment_reservation', 1):
        ('open: later', 'Real native ID namespace read, including ask/decision/chain callers; current guard binding remains builds 6-9.'),
    ('src/officer_messaging.py', 'MessagingStore.submit', 'relay', 'MessagingStore._rows', 1):
        ('open: 4d3', 'U1/U2/U4 or W/OP parent can hold H across bridge work; 4d3 qualifies order, not final storage routing.'),
    ('src/officer_messaging.py', 'MessagingStore.submit', 'relay', 'MessagingStore._save', 1):
        ('open: 4d3', 'U1/U2/U4 or W/OP parent can hold H across bridge work; 4d3 qualifies order, not final storage routing.'),
    ('src/officer_messaging.py', 'MessagingStore.submit_control', 'call', 'codex.MessagingError', 1):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore.submit_control', 'call', 'codex.MessagingError', 2):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore.submit_control', 'call', 'codex.MessagingError', 3):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore.submit_control', 'call', 'codex.MessagingError', 4):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore.submit_control', 'call', 'codex.MessagingError', 5):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore.submit_control', 'call', 'codex.valid_uuid', 1):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore.submit_control', 'relay', 'MessagingStore._reconcile_fulfillments', 1):
        ('open: 4d3', 'Live submit_control reconciliation parent U6; existing H transaction must cover the 4d3 D read interval.'),
    ('src/officer_messaging.py', 'MessagingStore.submit_control', 'relay', 'MessagingStore._reject_attachment_reservation', 1):
        ('open: later', 'Real native ID namespace read, including ask/decision/chain callers; current guard binding remains builds 6-9.'),
    ('src/officer_messaging.py', 'MessagingStore.tick', 'call', 'antigravity.tick', 1):
        ('open: 4d3', 'U1/U2/U4 or W/OP parent can hold H across bridge work; 4d3 qualifies order, not final storage routing.'),
    ('src/officer_messaging.py', 'MessagingStore.tick', 'call', 'claude.maintain', 1):
        ('open: 4d3', 'U1/U2/U4 or W/OP parent can hold H across bridge work; 4d3 qualifies order, not final storage routing.'),
    ('src/officer_messaging.py', 'MessagingStore.tick', 'call', 'inbox.cleanup', 1):
        ('open: 4d3', 'U1/U2/U4 or W/OP parent can hold H across bridge work; 4d3 qualifies order, not final storage routing.'),
    ('src/officer_messaging.py', 'MessagingStore.tick', 'call', 'owner.release_overdue', 1):
        ('open: 4d3', 'U1/U2/U4 or W/OP parent can hold H across bridge work; 4d3 qualifies order, not final storage routing.'),
    ('src/officer_messaging.py', 'MessagingStore.tick', 'call', 'peer.PeerError', 1):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore.tick', 'call', 'peer.authorize', 1):
        ('open: 4d3', 'U1/U2/U4 or W/OP parent can hold H across bridge work; 4d3 qualifies order, not final storage routing.'),
    ('src/officer_messaging.py', 'MessagingStore.tick', 'call', 'peer.owner_warning', 1):
        ('open: 4d3', 'U1/U2/U4 or W/OP parent can hold H across bridge work; 4d3 qualifies order, not final storage routing.'),
    ('src/officer_messaging.py', 'MessagingStore.tick', 'call', 'peer.reconcile', 1):
        ('open: 4d3', 'U1/U2/U4 or W/OP parent can hold H across bridge work; 4d3 qualifies order, not final storage routing.'),
    ('src/officer_messaging.py', 'MessagingStore.tick', 'call', 'reply.tick', 1):
        ('open: 4d3', 'U1/U2/U4 or W/OP parent can hold H across bridge work; 4d3 qualifies order, not final storage routing.'),
    ('src/officer_messaging.py', 'MessagingStore.tick', 'call', 'shared.authorize', 1):
        ('open: 4d3', 'U1/U2/U4 or W/OP parent can hold H across bridge work; 4d3 qualifies order, not final storage routing.'),
    ('src/officer_messaging.py', 'MessagingStore.tick', 'reference', 'claude.TRANSPORT', 1):
        ('one-side', 'Scalar constant or error-type reference; no service entrance, SQL or store lock.'),
    ('src/officer_messaging.py', 'MessagingStore.tick', 'reference', 'peer.PeerError', 1):
        ('one-side', 'Scalar constant or error-type reference; no service entrance, SQL or store lock.'),
    ('src/officer_messaging.py', 'MessagingStore.tick', 'reference', 'peer.PeerRetry', 1):
        ('one-side', 'Scalar constant or error-type reference; no service entrance, SQL or store lock.'),
    ('src/officer_messaging.py', 'MessagingStore.tick', 'reference', 'peer.PeerRetry', 2):
        ('one-side', 'Scalar constant or error-type reference; no service entrance, SQL or store lock.'),
    ('src/officer_messaging.py', 'MessagingStore.tick', 'reference', 'shared.enabled', 1):
        ('one-side', 'In-memory shared enable flag; no owner-page call, SQL or store lock.'),
    ('src/officer_messaging.py', 'MessagingStore.tick', 'relay', 'MessagingStore._attachment_reserved', 1):
        ('open: 4d3', 'U1/U2/U4 or W/OP parent can hold H across bridge work; 4d3 qualifies order, not final storage routing.'),
    ('src/officer_messaging.py', 'MessagingStore.tick', 'relay', 'MessagingStore._attachment_reserved', 2):
        ('open: 4d3', 'U1/U2/U4 or W/OP parent can hold H across bridge work; 4d3 qualifies order, not final storage routing.'),
    ('src/officer_messaging.py', 'MessagingStore.tick', 'relay', 'MessagingStore._attachment_reserved', 3):
        ('open: 4d3', 'U1/U2/U4 or W/OP parent can hold H across bridge work; 4d3 qualifies order, not final storage routing.'),
    ('src/officer_messaging.py', 'MessagingStore.tick', 'relay', 'MessagingStore._attachment_reserved', 4):
        ('open: 4d3', 'U1/U2/U4 or W/OP parent can hold H across bridge work; 4d3 qualifies order, not final storage routing.'),
    ('src/officer_messaging.py', 'MessagingStore.tick', 'relay', 'MessagingStore._poll', 1):
        ('open: 4d3', 'U1/U2/U4 or W/OP parent can hold H across bridge work; 4d3 qualifies order, not final storage routing.'),
    ('src/officer_messaging.py', 'MessagingStore.tick', 'relay', 'MessagingStore._prune', 1):
        ('open: 4d3', 'U1/U2/U4 or W/OP parent can hold H across bridge work; 4d3 qualifies order, not final storage routing.'),
    ('src/officer_messaging.py', 'MessagingStore.tick', 'relay', 'MessagingStore._rows', 1):
        ('open: 4d3', 'U1/U2/U4 or W/OP parent can hold H across bridge work; 4d3 qualifies order, not final storage routing.'),
    ('src/officer_messaging.py', 'MessagingStore.tick', 'relay', 'MessagingStore._rows', 2):
        ('open: 4d3', 'U1/U2/U4 or W/OP parent can hold H across bridge work; 4d3 qualifies order, not final storage routing.'),
    ('src/officer_messaging.py', 'MessagingStore.tick', 'relay', 'MessagingStore._save', 1):
        ('open: 4d3', 'U1/U2/U4 or W/OP parent can hold H across bridge work; 4d3 qualifies order, not final storage routing.'),
    ('src/officer_messaging.py', 'MessagingStore.tick', 'relay', 'MessagingStore._save', 2):
        ('open: 4d3', 'U1/U2/U4 or W/OP parent can hold H across bridge work; 4d3 qualifies order, not final storage routing.'),
    ('src/officer_messaging.py', 'MessagingStore.tick', 'relay', 'MessagingStore._save', 3):
        ('open: 4d3', 'U1/U2/U4 or W/OP parent can hold H across bridge work; 4d3 qualifies order, not final storage routing.'),
    ('src/officer_messaging.py', 'MessagingStore.tick', 'relay', 'MessagingStore._save', 4):
        ('open: 4d3', 'U1/U2/U4 or W/OP parent can hold H across bridge work; 4d3 qualifies order, not final storage routing.'),
    ('src/officer_messaging.py', 'MessagingStore.tick', 'relay', 'MessagingStore._send', 1):
        ('open: 4d3', 'U1/U2/U4 or W/OP parent can hold H across bridge work; 4d3 qualifies order, not final storage routing.'),
    ('src/officer_messaging.py', 'MessagingStore.tick', 'relay', 'MessagingStore._send', 2):
        ('open: 4d3', 'U1/U2/U4 or W/OP parent can hold H across bridge work; 4d3 qualifies order, not final storage routing.'),
    ('src/officer_messaging.py', '_Requests.put', 'call', 'records.DeliveryRecords._borrowed', 1):
        ('open: 5b', 'Mixed row ownership/read/write/capacity seam: caller locks do not activate a new D connection or commit before 5b.'),
    ('src/officer_messaging.py', '_Requests.put', 'call', 'records.replace_request', 1):
        ('open: 5b', 'Mixed row ownership/read/write/capacity seam: caller locks do not activate a new D connection or commit before 5b.'),
    ('src/officer_messaging.py', '_Requests.rows', 'relay', 'MessagingStore._rows', 1):
        ('open: 5b', 'Mixed row ownership/read/write/capacity seam: caller locks do not activate a new D connection or commit before 5b.'),
    ('src/officer_messaging.py', '_Requests.save', 'relay', 'MessagingStore._save', 1):
        ('open: 5b', 'Mixed row ownership/read/write/capacity seam: caller locks do not activate a new D connection or commit before 5b.'),
    ('src/officer_messaging.py', '_Requests.writer', 'call', 'peer.transaction', 1):
        ('ordered: 4d2', 'Inherited AG poll/report/setup writer callers supply H then D; constructor stays exclusive, and independent delivery commit remains 5b.'),
    ('src/officer_messaging.py', '_Reservation.lookup', 'call', 'namespace.Namespace', 1):
        ('open: later', 'Current H/native ID binding or exclusive construction before producers; physical namespace/startup binding stays in builds 6-9.'),
    ('src/officer_messaging.py', '_Reservation.lookup', 'call', 'namespace.lookup', 1):
        ('open: later', 'Current H/native ID binding or exclusive construction before producers; physical namespace/startup binding stays in builds 6-9.'),
    ('src/officer_messaging.py', '_Reservation.owner_slots', 'relay', 'MessagingStore._rows', 1):
        ('open: 5b', 'Mixed row ownership/read/write/capacity seam: caller locks do not activate a new D connection or commit before 5b.'),
    ('src/officer_messaging.py', '_Reservation.payload', 'relay', 'MessagingStore._peer_payload', 1):
        ('ordered: 4b', 'Joint protected lookup retains its shared snapshot/patch route and explicit split H-before-D observation.'),
    ('src/officer_messaging.py', '_Reservation.reserve', 'call', 'namespace.Namespace', 1):
        ('open: later', 'Current H/native ID binding or exclusive construction before producers; physical namespace/startup binding stays in builds 6-9.'),
    ('src/officer_messaging.py', '_Reservation.reserve', 'call', 'namespace.reserve', 1):
        ('open: later', 'Current H/native ID binding or exclusive construction before producers; physical namespace/startup binding stays in builds 6-9.'),
    ('src/officer_messaging.py', '_Reservation.reserved', 'relay', 'MessagingStore._attachment_reserved', 1):
        ('open: later', 'Current H/native ID binding or exclusive construction before producers; physical namespace/startup binding stays in builds 6-9.'),
    ('src/officer_messaging.py', 'directory_owner_unavailable', 'call', 'claude.readiness_refusal', 1):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'validate_question', 'call', 'codex.MessagingError', 1):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'validate_question', 'call', 'codex.MessagingError', 2):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'validate_target', 'call', 'codex.MessagingError', 1):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'validate_target', 'call', 'codex.MessagingError', 2):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'validate_target', 'call', 'codex.MessagingError', 3):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'validate_target', 'call', 'codex.valid_uuid', 1):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    # src/officer_owner_admission.py
    ('src/officer_owner_admission.py', 'HostAdmissions._check_id', 'relay', 'MessagingStore._reject_attachment_reservation', 1):
        ('open: 5a', 'Dormant owner client/settlement fixtures: no product importer. Activation and ordinary ingress remain 5a.'),
    ('src/officer_owner_admission.py', 'HostAdmissions._copies', 'call', 'owner_protocol.Identity.load', 1):
        ('open: 5a', 'Dormant owner client/settlement fixtures: no product importer. Activation and ordinary ingress remain 5a.'),
    ('src/officer_owner_admission.py', 'HostAdmissions._record_unsent', 'relay', 'MessagingStore._reject_attachment_reservation', 1):
        ('open: 5a', 'Dormant owner client/settlement fixtures: no product importer. Activation and ordinary ingress remain 5a.'),
    ('src/officer_owner_admission.py', 'HostAdmissions._record_unsent', 'sql', 'requests', 1):
        ('open: 5a', 'Dormant owner client/settlement fixtures: no product importer. Activation and ordinary ingress remain 5a.'),
    ('src/officer_owner_admission.py', 'HostAdmissions._restore', 'relay', 'MessagingStore._reject_attachment_reservation', 1):
        ('open: 5a', 'Dormant owner client/settlement fixtures: no product importer. Activation and ordinary ingress remain 5a.'),
    ('src/officer_owner_admission.py', 'HostAdmissions._stage', 'call', 'owner_protocol.ProtocolError', 1):
        ('open: 5a', 'Dormant owner client/settlement fixtures: no product importer. Activation and ordinary ingress remain 5a.'),
    ('src/officer_owner_admission.py', 'HostAdmissions._stage', 'relay', 'MessagingStore._reject_attachment_reservation', 1):
        ('open: 5a', 'Dormant owner client/settlement fixtures: no product importer. Activation and ordinary ingress remain 5a.'),
    ('src/officer_owner_admission.py', 'HostAdmissions._stage', 'sql', 'requests', 1):
        ('open: 5a', 'Dormant owner client/settlement fixtures: no product importer. Activation and ordinary ingress remain 5a.'),
    ('src/officer_owner_admission.py', 'HostAdmissions._writer', 'call', 'owner_protocol.ProtocolError', 1):
        ('open: 5a', 'Dormant owner client/settlement fixtures: no product importer. Activation and ordinary ingress remain 5a.'),
    ('src/officer_owner_admission.py', 'HostAdmissions.begin', 'call', 'owner_protocol.Identity.load', 1):
        ('open: 5a', 'Dormant owner client/settlement fixtures: no product importer. Activation and ordinary ingress remain 5a.'),
    ('src/officer_owner_admission.py', 'HostAdmissions.begin', 'call', 'owner_protocol.ProtocolError', 1):
        ('open: 5a', 'Dormant owner client/settlement fixtures: no product importer. Activation and ordinary ingress remain 5a.'),
    ('src/officer_owner_admission.py', 'HostAdmissions.begin', 'call', 'owner_protocol.ProtocolError', 2):
        ('open: 5a', 'Dormant owner client/settlement fixtures: no product importer. Activation and ordinary ingress remain 5a.'),
    ('src/officer_owner_admission.py', 'HostAdmissions.prepare', 'call', 'owner_protocol.Identity', 1):
        ('open: 5a', 'Dormant owner client/settlement fixtures: no product importer. Activation and ordinary ingress remain 5a.'),
    ('src/officer_owner_admission.py', 'HostAdmissions.prepare', 'call', 'owner_protocol.ProtocolError', 1):
        ('open: 5a', 'Dormant owner client/settlement fixtures: no product importer. Activation and ordinary ingress remain 5a.'),
    ('src/officer_owner_admission.py', 'HostAdmissions.prepare', 'relay', 'MessagingStore._prune', 1):
        ('open: 5a', 'Dormant owner client/settlement fixtures: no product importer. Activation and ordinary ingress remain 5a.'),
    ('src/officer_owner_admission.py', 'HostAdmissions.prepare', 'relay', 'MessagingStore._rows', 1):
        ('open: 5a', 'Dormant owner client/settlement fixtures: no product importer. Activation and ordinary ingress remain 5a.'),
    ('src/officer_owner_admission.py', 'HostAdmissions.recover', 'call', 'owner_client.admit', 1):
        ('open: 5a', 'Dormant owner client/settlement fixtures: no product importer. Activation and ordinary ingress remain 5a.'),
    ('src/officer_owner_admission.py', 'HostAdmissions.recover', 'call', 'owner_client.lookup', 1):
        ('open: 5a', 'Dormant owner client/settlement fixtures: no product importer. Activation and ordinary ingress remain 5a.'),
    ('src/officer_owner_admission.py', 'HostAdmissions.recover', 'call', 'owner_protocol.Identity.load', 1):
        ('open: 5a', 'Dormant owner client/settlement fixtures: no product importer. Activation and ordinary ingress remain 5a.'),
    ('src/officer_owner_admission.py', 'HostAdmissions.recover', 'call', 'owner_protocol.ProtocolError', 1):
        ('open: 5a', 'Dormant owner client/settlement fixtures: no product importer. Activation and ordinary ingress remain 5a.'),
    ('src/officer_owner_admission.py', 'HostAdmissions.recover', 'call', 'owner_protocol.ProtocolError', 2):
        ('open: 5a', 'Dormant owner client/settlement fixtures: no product importer. Activation and ordinary ingress remain 5a.'),
    ('src/officer_owner_admission.py', 'HostAdmissions.recover', 'call', 'owner_protocol.ProtocolError', 3):
        ('open: 5a', 'Dormant owner client/settlement fixtures: no product importer. Activation and ordinary ingress remain 5a.'),
    ('src/officer_owner_admission.py', 'HostAdmissions.recover', 'reference', 'owner_client.lock', 1):
        ('open: 5a', 'Dormant owner client/settlement fixtures: no product importer. Activation and ordinary ingress remain 5a.'),
    ('src/officer_owner_admission.py', 'HostAdmissions.settle', 'call', 'owner_client.lookup', 1):
        ('open: 5a', 'Dormant owner client/settlement fixtures: no product importer. Activation and ordinary ingress remain 5a.'),
    ('src/officer_owner_admission.py', 'HostAdmissions.settle', 'call', 'owner_client.record', 1):
        ('open: 5a', 'Dormant owner client/settlement fixtures: no product importer. Activation and ordinary ingress remain 5a.'),
    ('src/officer_owner_admission.py', 'HostAdmissions.settle', 'call', 'owner_protocol.ProtocolError', 1):
        ('open: 5a', 'Dormant owner client/settlement fixtures: no product importer. Activation and ordinary ingress remain 5a.'),
    ('src/officer_owner_admission.py', 'HostAdmissions.settle', 'call', 'owner_protocol.ProtocolError', 2):
        ('open: 5a', 'Dormant owner client/settlement fixtures: no product importer. Activation and ordinary ingress remain 5a.'),
    ('src/officer_owner_admission.py', 'HostAdmissions.settle', 'call', 'owner_protocol.ProtocolError', 3):
        ('open: 5a', 'Dormant owner client/settlement fixtures: no product importer. Activation and ordinary ingress remain 5a.'),
    ('src/officer_owner_admission.py', 'HostAdmissions.settle', 'call', 'owner_protocol.ProtocolError', 4):
        ('open: 5a', 'Dormant owner client/settlement fixtures: no product importer. Activation and ordinary ingress remain 5a.'),
    ('src/officer_owner_admission.py', 'HostAdmissions.settle', 'reference', 'owner_client.lock', 1):
        ('open: 5a', 'Dormant owner client/settlement fixtures: no product importer. Activation and ordinary ingress remain 5a.'),
    ('src/officer_owner_admission.py', 'HostAdmissions.transport_failed', 'call', 'owner_protocol.ProtocolError', 1):
        ('open: 5a', 'Dormant owner client/settlement fixtures: no product importer. Activation and ordinary ingress remain 5a.'),
    ('src/officer_owner_admission.py', 'initialize', 'call', 'owner_protocol.ProtocolError', 1):
        ('open: 5a', 'Dormant owner client/settlement fixtures: no product importer. Activation and ordinary ingress remain 5a.'),
    # src/officer_owner_mirror.py
    ('src/officer_owner_mirror.py', 'HostMirror.refresh', 'call', 'owner_client.changes', 1):
        ('open: 5a', 'Dormant mirror reached only from the unimported owner admission module; activation remains 5a.'),
    ('src/officer_owner_mirror.py', 'HostMirror.refresh', 'call', 'owner_client.records', 1):
        ('open: 5a', 'Dormant mirror reached only from the unimported owner admission module; activation remains 5a.'),
    ('src/officer_owner_mirror.py', 'HostMirror.refresh', 'reference', 'owner_client.lock', 1):
        ('open: 5a', 'Dormant mirror reached only from the unimported owner admission module; activation remains 5a.'),
    ('src/officer_owner_mirror.py', '_row', 'call', 'owner_protocol.validate_row', 1):
        ('open: 5a', 'Dormant mirror reached only from the unimported owner admission module; activation remains 5a.'),
    # src/officer_wake.py
    ('src/officer_wake.py', '_candidate', 'call', 'owner.waiting_items', 1):
        ('open: 4d3', 'Step-away O05 parent with existing H writer/readiness/launch intervals; 4d3 owns this inherited caller closure.'),
    ('src/officer_wake.py', '_candidate', 'call', 'peer.is_uuid', 1):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_wake.py', '_ready', 'call', 'owner._caught_up', 1):
        ('open: 4d3', 'Step-away O05 parent with existing H writer/readiness/launch intervals; 4d3 owns this inherited caller closure.'),
    ('src/officer_wake.py', '_ready', 'call', 'shared._quiet_evidence', 1):
        ('open: 4d3', 'Step-away O05 parent with existing H writer/readiness/launch intervals; 4d3 owns this inherited caller closure.'),
    ('src/officer_wake.py', '_writer', 'call', 'peer.transaction', 1):
        ('open: 4d3', 'Step-away O05 parent with existing H writer/readiness/launch intervals; 4d3 owns this inherited caller closure.'),
    ('src/officer_wake.py', 'tick', 'reference', 'peer.PeerError', 1):
        ('one-side', 'Scalar constant or error-type reference; no service entrance, SQL or store lock.'),
    ('src/officer_wake.py', 'tick', 'relay', 'MessagingStore._rows', 1):
        ('open: 4d3', 'Step-away O05 parent with existing H writer/readiness/launch intervals; 4d3 owns this inherited caller closure.'),
    ('src/officer_wake.py', 'tick', 'relay', 'MessagingStore._rows', 2):
        ('open: 4d3', 'Step-away O05 parent with existing H writer/readiness/launch intervals; 4d3 owns this inherited caller closure.'),
    ('src/officer_wake.py', 'tick', 'relay', 'MessagingStore._rows', 3):
        ('open: 4d3', 'Step-away O05 parent with existing H writer/readiness/launch intervals; 4d3 owns this inherited caller closure.'),
    # src/peer_admin.py
    ('src/peer_admin.py', '_caught_up', 'call', 'owner_host.caught_up', 1):
        ('ordered: 4d1', '4d1 O/Click component is qualified; product calls still pass the full host, with final D/client routing in 5a.'),
    ('src/peer_admin.py', '_waiting_public', 'call', 'owner_host.waiting_public', 1):
        ('ordered: 4d1', '4d1 O/Click component is qualified; product calls still pass the full host, with final D/client routing in 5a.'),
    ('src/peer_admin.py', 'handle_http', 'call', 'owner_host.handle_http', 1):
        ('ordered: 4d1', '4d1 O/Click component is qualified; product calls still pass the full host, with final D/client routing in 5a.'),
    ('src/peer_admin.py', 'held', 'call', 'owner_host.held', 1):
        ('ordered: 4d1', '4d1 O/Click component is qualified; product calls still pass the full host, with final D/client routing in 5a.'),
    ('src/peer_admin.py', 'open_waiting', 'call', 'owner_host.open_waiting', 1):
        ('ordered: 4d1', '4d1 O/Click component is qualified; product calls still pass the full host, with final D/client routing in 5a.'),
    ('src/peer_admin.py', 'release_overdue', 'call', 'owner_host.release_overdue', 1):
        ('ordered: 4d1', '4d1 O/Click component is qualified; product calls still pass the full host, with final D/client routing in 5a.'),
    ('src/peer_admin.py', 'waiting', 'call', 'owner_host.waiting', 1):
        ('ordered: 4d1', '4d1 O/Click component is qualified; product calls still pass the full host, with final D/client routing in 5a.'),
    # src/peer_admin_host.py
    ('src/peer_admin_host.py', 'caught_up', 'call', 'owner.caught_up', 1):
        ('ordered: 4d1', '4d1 O/Click component is qualified; product calls still pass the full host, with final D/client routing in 5a.'),
    ('src/peer_admin_host.py', 'caught_up', 'reference', 'owner._pinned_log', 1):
        ('ordered: 4d1', '4d1 O/Click component is qualified; product calls still pass the full host, with final D/client routing in 5a.'),
    ('src/peer_admin_host.py', 'handle_http', 'call', 'peer.PeerError', 1):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/peer_admin_host.py', 'handle_http', 'call', 'peer.PeerError', 2):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/peer_admin_host.py', 'handle_http', 'call', 'peer.PeerError', 3):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/peer_admin_host.py', 'handle_http', 'call', 'peer.PeerError', 4):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/peer_admin_host.py', 'handle_http', 'call', 'peer.PeerError', 5):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/peer_admin_host.py', 'handle_http', 'call', 'peer.PeerError', 6):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/peer_admin_host.py', 'handle_http', 'reference', 'owner.MAX_BODY', 1):
        ('one-side', 'Scalar constant or error-type reference; no service entrance, SQL or store lock.'),
    ('src/peer_admin_host.py', 'handle_http', 'reference', 'owner.MAX_BODY', 2):
        ('one-side', 'Scalar constant or error-type reference; no service entrance, SQL or store lock.'),
    ('src/peer_admin_host.py', 'handle_http', 'reference', 'owner.dismiss_waiting', 1):
        ('ordered: 4d1', '4d1 O/Click component is qualified; product calls still pass the full host, with final D/client routing in 5a.'),
    ('src/peer_admin_host.py', 'handle_http', 'reference', 'owner.held', 1):
        ('ordered: 4d1', '4d1 O/Click component is qualified; product calls still pass the full host, with final D/client routing in 5a.'),
    ('src/peer_admin_host.py', 'handle_http', 'reference', 'owner.inspect', 1):
        ('ordered: 4d1', '4d1 O/Click component is qualified; product calls still pass the full host, with final D/client routing in 5a.'),
    ('src/peer_admin_host.py', 'handle_http', 'reference', 'owner.open_waiting', 1):
        ('ordered: 4d1', '4d1 O/Click component is qualified; product calls still pass the full host, with final D/client routing in 5a.'),
    ('src/peer_admin_host.py', 'handle_http', 'reference', 'owner.retire', 1):
        ('ordered: 4d1', '4d1 O/Click component is qualified; product calls still pass the full host, with final D/client routing in 5a.'),
    ('src/peer_admin_host.py', 'handle_http', 'reference', 'owner.waiting', 1):
        ('ordered: 4d1', '4d1 O/Click component is qualified; product calls still pass the full host, with final D/client routing in 5a.'),
    ('src/peer_admin_host.py', 'handle_http', 'reference', 'peer.PeerError', 1):
        ('one-side', 'Scalar constant or error-type reference; no service entrance, SQL or store lock.'),
    ('src/peer_admin_host.py', 'held', 'call', 'owner._waiting_public', 1):
        ('ordered: 4d1', '4d1 O/Click component is qualified; product calls still pass the full host, with final D/client routing in 5a.'),
    ('src/peer_admin_host.py', 'held', 'call', 'owner.held_state', 1):
        ('ordered: 4d1', '4d1 O/Click component is qualified; product calls still pass the full host, with final D/client routing in 5a.'),
    ('src/peer_admin_host.py', 'open_waiting', 'call', 'owner.prepare_open', 1):
        ('ordered: 4d1', '4d1 O/Click component is qualified; product calls still pass the full host, with final D/client routing in 5a.'),
    ('src/peer_admin_host.py', 'open_waiting', 'call', 'owner.record_opened', 1):
        ('ordered: 4d1', '4d1 O/Click component is qualified; product calls still pass the full host, with final D/client routing in 5a.'),
    ('src/peer_admin_host.py', 'open_waiting', 'call', 'owner.verify_open', 1):
        ('ordered: 4d1', '4d1 O/Click component is qualified; product calls still pass the full host, with final D/client routing in 5a.'),
    ('src/peer_admin_host.py', 'open_waiting', 'reference', 'owner._caught_up', 1):
        ('ordered: 4d1', '4d1 O/Click component is qualified; product calls still pass the full host, with final D/client routing in 5a.'),
    ('src/peer_admin_host.py', 'open_waiting', 'reference', 'owner._caught_up', 2):
        ('ordered: 4d1', '4d1 O/Click component is qualified; product calls still pass the full host, with final D/client routing in 5a.'),
    ('src/peer_admin_host.py', 'release_overdue', 'call', 'owner.release_due', 1):
        ('ordered: 4d1', '4d1 O/Click component is qualified; product calls still pass the full host, with final D/client routing in 5a.'),
    ('src/peer_admin_host.py', 'waiting', 'call', 'owner._waiting_public', 1):
        ('ordered: 4d1', '4d1 O/Click component is qualified; product calls still pass the full host, with final D/client routing in 5a.'),
    ('src/peer_admin_host.py', 'waiting', 'call', 'owner.waiting_state', 1):
        ('ordered: 4d1', '4d1 O/Click component is qualified; product calls still pass the full host, with final D/client routing in 5a.'),
    # src/server.py
    ('src/server.py', 'H.do_POST', 'call', 'antigravity_installer.install', 1):
        ('one-side', 'Native helper asset/configuration installation completes before the ordered setup policy writer; it owns no H or D record transaction.'),
    ('src/server.py', 'AntigravityTail.__init__', 'call', 'antigravity.identity', 1):
        ('one-side', 'Provider/room observations, directory leaf-cache facts or detached transport status; no delivery write transaction.'),
    ('src/server.py', 'AntigravityTail.handle', 'call', 'antigravity.user_text', 1):
        ('one-side', 'Provider/room observations, directory leaf-cache facts or detached transport status; no delivery write transaction.'),
    ('src/server.py', 'AntigravityTail.refresh_metadata', 'call', 'antigravity.metadata', 1):
        ('one-side', 'Provider/room observations, directory leaf-cache facts or detached transport status; no delivery write transaction.'),
    ('src/server.py', 'H.do_GET', 'call', 'antigravity.status', 1):
        ('one-side', 'Antigravity status reads only the delivery mutex-protected configured-key and heartbeat cache; no host request callback.'),
    ('src/server.py', 'H.do_GET', 'call', 'owner.handle_http', 1):
        ('ordered: 4d1', '4d1 O/Click component is qualified; product calls still pass the full host, with final D/client routing in 5a.'),
    ('src/server.py', 'H.do_GET', 'relay', 'MessagingStore.snapshot', 1):
        ('open: 4d3', 'HTTP relay to snapshot/submission reaches U4/U2 and remains a checked parent through 4d3.'),
    ('src/server.py', 'H.do_POST', 'call', 'antigravity.configuration', 1):
        ('one-side', 'Native helper configuration is read before its delivery-cache update and before setup enters the ordered policy writer.'),
    ('src/server.py', 'H.do_POST', 'call', 'antigravity.handle_http', 1):
        ('ordered: 4d2', 'HTTP dispatch reaches AG poll/report ordered entrances; framing and response I/O remain detached, final record routing is 5b.'),
    ('src/server.py', 'H.do_POST', 'call', 'antigravity.status', 1):
        ('one-side', 'Antigravity status reads only the delivery mutex-protected configured-key and heartbeat cache; no host request callback.'),
    ('src/server.py', 'H.do_POST', 'call', 'claude.ModError', 1):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/server.py', 'H.do_POST', 'call', 'claude.handle_http', 1):
        ('open: 5b', 'Legacy full-host Claude setup/HTTP keeps shared-file table routing; internal C regions remain 4c1 and final routing is 5b.'),
    ('src/server.py', 'H.do_POST', 'call', 'claude.pair', 1):
        ('open: 5b', 'Legacy full-host Claude setup/HTTP keeps shared-file table routing; internal C regions remain 4c1 and final routing is 5b.'),
    ('src/server.py', 'H.do_POST', 'call', 'claude.revoke', 1):
        ('open: 5b', 'Legacy full-host Claude setup/HTTP keeps shared-file table routing; internal C regions remain 4c1 and final routing is 5b.'),
    ('src/server.py', 'H.do_POST', 'call', 'claude.schema', 1):
        ('open: 5b', 'Legacy full-host Claude setup/HTTP keeps shared-file table routing; internal C regions remain 4c1 and final routing is 5b.'),
    ('src/server.py', 'H.do_POST', 'call', 'claude.schema', 2):
        ('open: 5b', 'Legacy full-host Claude setup/HTTP keeps shared-file table routing; internal C regions remain 4c1 and final routing is 5b.'),
    ('src/server.py', 'H.do_POST', 'call', 'claude.schema', 3):
        ('open: 5b', 'Legacy full-host Claude setup/HTTP keeps shared-file table routing; internal C regions remain 4c1 and final routing is 5b.'),
    ('src/server.py', 'H.do_POST', 'call', 'claude.setup_code', 1):
        ('open: 5b', 'Legacy full-host Claude setup/HTTP keeps shared-file table routing; internal C regions remain 4c1 and final routing is 5b.'),
    ('src/server.py', 'H.do_POST', 'call', 'claude.setup_status', 1):
        ('open: 5b', 'Legacy full-host Claude setup/HTTP keeps shared-file table routing; internal C regions remain 4c1 and final routing is 5b.'),
    ('src/server.py', 'H.do_POST', 'call', 'owner.enable_antigravity', 1):
        ('ordered: 4d2', 'U5 setup policy writer has an explicit H-then-D entrance with its current transaction unchanged; final routing remains 5b.'),
    ('src/server.py', 'H.do_POST', 'call', 'owner.handle_http', 1):
        ('ordered: 4d1', '4d1 O/Click component is qualified; product calls still pass the full host, with final D/client routing in 5a.'),
    ('src/server.py', 'H.do_POST', 'call', 'peer.PeerError', 1):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/server.py', 'H.do_POST', 'call', 'peer.handle_http', 1):
        ('ordered: 4c2', 'HTTP bridge dispatch reaches R entrances or D-only authentication; no outer D lock is taken here.'),
    ('src/server.py', 'H.do_POST', 'call', 'peer.handle_shared_http', 1):
        ('ordered: 4c2', 'HTTP bridge dispatch reaches R entrances or D-only authentication; no outer D lock is taken here.'),
    ('src/server.py', 'H.do_POST', 'call', 'reply.handle_http', 1):
        ('one-side', 'Reply setup/status/revoke/HTTP uses D-owned notice/authentication records only, with no H callback.'),
    ('src/server.py', 'H.do_POST', 'call', 'reply.revoke', 1):
        ('one-side', 'Reply setup/status/revoke/HTTP uses D-owned notice/authentication records only, with no H callback.'),
    ('src/server.py', 'H.do_POST', 'call', 'reply.setup', 1):
        ('one-side', 'Reply setup/status/revoke/HTTP uses D-owned notice/authentication records only, with no H callback.'),
    ('src/server.py', 'H.do_POST', 'call', 'reply.status', 1):
        ('one-side', 'Reply setup/status/revoke/HTTP uses D-owned notice/authentication records only, with no H callback.'),
    ('src/server.py', 'H.do_POST', 'reference', 'antigravity.writer', 1):
        ('ordered: 4d2', 'U5 passes the existing writer to the ordered setup operation; no standalone helper authority or independent delivery commit before 5b.'),
    ('src/server.py', 'H.do_POST', 'reference', 'claude.ModError', 1):
        ('one-side', 'Scalar constant or error-type reference; no service entrance, SQL or store lock.'),
    ('src/server.py', 'H.do_POST', 'reference', 'claude.ModError', 2):
        ('one-side', 'Scalar constant or error-type reference; no service entrance, SQL or store lock.'),
    ('src/server.py', 'H.do_POST', 'reference', 'peer.PeerError', 1):
        ('one-side', 'Scalar constant or error-type reference; no service entrance, SQL or store lock.'),
    ('src/server.py', 'H.do_POST', 'reference', 'shared.enabled', 1):
        ('one-side', 'In-memory shared enable flag; no owner-page call, SQL or store lock.'),
    ('src/server.py', 'aid_of', 'call', 'antigravity.identity', 1):
        ('one-side', 'Provider/room observations, directory leaf-cache facts or detached transport status; no delivery write transaction.'),
    ('src/server.py', 'codex_desktop_running', 'call', 'codex.codex_desktop_running', 1):
        ('one-side', 'Provider/room observations, directory leaf-cache facts or detached transport status; no delivery write transaction.'),
    ('src/server.py', 'configure_shared_directory', 'call', 'claude.readiness_reason', 1):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/server.py', 'native_sources', 'call', 'antigravity.inventory', 1):
        ('one-side', 'Provider/room observations, directory leaf-cache facts or detached transport status; no delivery write transaction.'),
    ('src/server.py', 'officer_chain_tick', 'relay', 'MessagingStore.owner_action', 1):
        ('open: 4d3', 'Live server readiness or owner send/snapshot parent: U1/U2/U4 remain explicit through 4d3.'),
    ('src/server.py', 'officer_chain_tick', 'relay', 'MessagingStore.owner_action', 2):
        ('open: 4d3', 'Live server readiness or owner send/snapshot parent: U1/U2/U4 remain explicit through 4d3.'),
    ('src/server.py', 'officer_chain_tick', 'relay', 'MessagingStore.snapshot', 1):
        ('open: 4d3', 'Live server readiness or owner send/snapshot parent: U1/U2/U4 remain explicit through 4d3.'),
    ('src/server.py', 'officer_last_unsent', 'sql', 'requests', 1):
        ('open: 5b', 'Host never-sent records share requests today; persistence ownership is resolved in 5b.'),
    ('src/server.py', 'officer_message_target', 'call', 'shared.directory.list_agents', 1):
        ('one-side', 'Provider/room observations, directory leaf-cache facts or detached transport status; no delivery write transaction.'),
    ('src/server.py', 'officer_message_target', 'call', 'shared.directory.list_agents', 2):
        ('one-side', 'Provider/room observations, directory leaf-cache facts or detached transport status; no delivery write transaction.'),
    ('src/server.py', 'officer_message_target', 'call', 'shared.ensure_directory', 1):
        ('one-side', 'Provider/room observations, directory leaf-cache facts or detached transport status; no delivery write transaction.'),
    ('src/server.py', 'officer_message_target', 'reference', 'shared.directory', 1):
        ('one-side', 'Provider/room observations, directory leaf-cache facts or detached transport status; no delivery write transaction.'),
    ('src/server.py', 'officer_message_target', 'reference', 'shared.directory', 2):
        ('one-side', 'Provider/room observations, directory leaf-cache facts or detached transport status; no delivery write transaction.'),
    ('src/server.py', 'officer_record_unsent', 'relay', 'MessagingStore._reject_attachment_reservation', 1):
        ('open: 5b', 'Host never-sent records share requests today; persistence ownership is resolved in 5b.'),
    ('src/server.py', 'officer_record_unsent', 'sql', 'requests', 1):
        ('open: 5b', 'Host never-sent records share requests today; persistence ownership is resolved in 5b.'),
    ('src/server.py', 'officer_retry_admission', 'relay', 'MessagingStore._reject_attachment_reservation', 1):
        ('open: 4d3', 'Live server readiness or owner send/snapshot parent: U1/U2/U4 remain explicit through 4d3.'),
    ('src/server.py', 'owner_target_call', 'call', 'claude.metadata_item', 1):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/server.py', 'owner_target_call', 'call', 'shared.directory.claude_metadata', 1):
        ('one-side', 'Provider/room observations, directory leaf-cache facts or detached transport status; no delivery write transaction.'),
    ('src/server.py', 'owner_target_call', 'call', 'shared.ensure_directory', 1):
        ('one-side', 'Provider/room observations, directory leaf-cache facts or detached transport status; no delivery write transaction.'),
    ('src/server.py', 'owner_target_call', 'call', 'shared.metadata_current', 1):
        ('one-side', 'Provider/room observations, directory leaf-cache facts or detached transport status; no delivery write transaction.'),
    ('src/server.py', 'owner_target_call', 'reference', 'shared.directory', 1):
        ('one-side', 'Provider/room observations, directory leaf-cache facts or detached transport status; no delivery write transaction.'),
    ('src/server.py', 'owner_target_call.invoke', 'relay', 'MessagingStore.owner_action', 1):
        ('open: 4d3', 'Live server readiness or owner send/snapshot parent: U1/U2/U4 remain explicit through 4d3.'),
    ('src/server.py', 'shared_directory_snapshot', 'call', 'antigravity.status', 1):
        ('open: 4d3', 'Live server readiness or owner send/snapshot parent: U1/U2/U4 remain explicit through 4d3.'),
    ('src/server.py', 'shared_directory_snapshot', 'call', 'claude.get', 1):
        ('open: 4d3', 'Live server readiness or owner send/snapshot parent: U1/U2/U4 remain explicit through 4d3.'),
    ('src/server.py', 'shared_directory_snapshot', 'call', 'claude.maintain', 1):
        ('open: 4d3', 'Live server readiness or owner send/snapshot parent: U1/U2/U4 remain explicit through 4d3.'),
    ('src/server.py', 'shared_directory_snapshot', 'call', 'claude.readiness_cause', 1):
        ('open: 4d3', 'Live server readiness or owner send/snapshot parent: U1/U2/U4 remain explicit through 4d3.'),
    ('src/server.py', 'shared_directory_snapshot', 'call', 'claude.readiness_reason', 1):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/server.py', 'shared_directory_snapshot', 'call', 'claude.readiness_reason', 2):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/server.py', 'shared_directory_snapshot', 'call', 'claude.recorded_parent', 1):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/server.py', 'shared_directory_snapshot', 'call', 'claude.recorded_parent', 2):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/server.py', 'shared_directory_snapshot', 'sql', 'claude_mod_enrollments', 1):
        ('open: 5b', 'U1 selects a bridge table through H; order is 4d3, storage ownership is 5b and cannot be repaired by a lock.'),
}


QUALIFIED_4D1_PARENTS = frozenset({
    ('src/peer_admin.py', '_caught_up', 'call', 'owner_host.caught_up', 1),
    ('src/peer_admin.py', '_waiting_public', 'call', 'owner_host.waiting_public', 1),
    ('src/peer_admin.py', 'handle_http', 'call', 'owner_host.handle_http', 1),
    ('src/peer_admin.py', 'held', 'call', 'owner_host.held', 1),
    ('src/peer_admin.py', 'open_waiting', 'call', 'owner_host.open_waiting', 1),
    ('src/peer_admin.py', 'release_overdue', 'call', 'owner_host.release_overdue', 1),
    ('src/peer_admin.py', 'waiting', 'call', 'owner_host.waiting', 1),
    ('src/peer_admin_host.py', 'caught_up', 'call', 'owner.caught_up', 1),
    ('src/peer_admin_host.py', 'caught_up', 'reference', 'owner._pinned_log', 1),
    ('src/peer_admin_host.py', 'handle_http', 'reference', 'owner.dismiss_waiting', 1),
    ('src/peer_admin_host.py', 'handle_http', 'reference', 'owner.held', 1),
    ('src/peer_admin_host.py', 'handle_http', 'reference', 'owner.inspect', 1),
    ('src/peer_admin_host.py', 'handle_http', 'reference', 'owner.open_waiting', 1),
    ('src/peer_admin_host.py', 'handle_http', 'reference', 'owner.retire', 1),
    ('src/peer_admin_host.py', 'handle_http', 'reference', 'owner.waiting', 1),
    ('src/peer_admin_host.py', 'held', 'call', 'owner._waiting_public', 1),
    ('src/peer_admin_host.py', 'held', 'call', 'owner.held_state', 1),
    ('src/peer_admin_host.py', 'open_waiting', 'call', 'owner.prepare_open', 1),
    ('src/peer_admin_host.py', 'open_waiting', 'call', 'owner.record_opened', 1),
    ('src/peer_admin_host.py', 'open_waiting', 'call', 'owner.verify_open', 1),
    ('src/peer_admin_host.py', 'open_waiting', 'reference', 'owner._caught_up', 1),
    ('src/peer_admin_host.py', 'open_waiting', 'reference', 'owner._caught_up', 2),
    ('src/peer_admin_host.py', 'release_overdue', 'call', 'owner.release_due', 1),
    ('src/peer_admin_host.py', 'waiting', 'call', 'owner._waiting_public', 1),
    ('src/peer_admin_host.py', 'waiting', 'call', 'owner.waiting_state', 1),
    ('src/server.py', 'H.do_GET', 'call', 'owner.handle_http', 1),
    ('src/server.py', 'H.do_POST', 'call', 'owner.handle_http', 1),
})


QUALIFIED_4D2_PARENTS = frozenset({
    ('src/attachments_claude_service.py', 'ClaudeAttachmentService._current', 'call', 'claude.attachment_entry', 1),
    ('src/attachments_claude_service.py', 'ClaudeAttachmentService._refuse_blocked_send', 'call', 'lifecycle.blockers', 1),
    ('src/officer_messaging.py', '_Requests.writer', 'call', 'peer.transaction', 1),
    ('src/server.py', 'H.do_POST', 'call', 'antigravity.handle_http', 1),
    ('src/server.py', 'H.do_POST', 'call', 'owner.enable_antigravity', 1),
    ('src/server.py', 'H.do_POST', 'reference', 'antigravity.writer', 1),
})


class OutsideParentInventoryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.trees = {}
        for folder, prefix in ((ROOT / 'src', 'src/'), (ROOT / 'duplum/src', 'duplum/src/')):
            for path in sorted(folder.rglob('*.py')):
                cls.trees[prefix + path.relative_to(folder).as_posix()] = ast.parse(path.read_text(encoding='utf-8'))
        cls.tables = bridge_tables(ROOT)
        exports = literal_exports(cls.trees)
        cls.rows = tuple(site for path, tree in cls.trees.items() if path.startswith('src/')
                         for site in scan(tree, path, cls.tables, exports))
        cls.rows += guard_declarations(cls.trees['src/attachments_owner_guards.py'], cls.tables)

    def test_every_outside_parent_and_sql_root_has_an_explicit_class(self):
        self.assertEqual(len(self.rows), len({key for key, _ in self.rows}))
        self.assertEqual(inventory_failures(self.rows, OUTSIDE_PARENTS), [])
        for status, reason in OUTSIDE_PARENTS.values():
            self.assertIn(status, STATUSES)
            self.assertTrue(reason.strip())

    def test_owner_page_components_are_exactly_qualified_without_claiming_final_routing(self):
        self.assertEqual(len(QUALIFIED_4D1_PARENTS), 27)
        self.assertEqual({key for key, (status, _) in OUTSIDE_PARENTS.items() if status == 'ordered: 4d1'},
                         QUALIFIED_4D1_PARENTS)
        self.assertFalse(any(status == 'open: 4d1' for status, _ in OUTSIDE_PARENTS.values()))
        for key in QUALIFIED_4D1_PARENTS:
            self.assertIn('full host', OUTSIDE_PARENTS[key][1])
            self.assertIn('5a', OUTSIDE_PARENTS[key][1])

    def test_bridge_table_names_follow_the_actual_table_map_without_a_fallback(self):
        self.assertEqual(self.tables, BRIDGE_TABLE_NAMES)
        self.assertTrue({'requests', 'owner_historical_bindings', 'duplum_meta', 'sqlite_sequence'} <= self.tables)

    def test_antigravity_and_attachment_closures_are_exact_without_claiming_native_guard_rebinding(self):
        self.assertEqual(len(QUALIFIED_4D2_PARENTS), 6)
        self.assertEqual({key for key, (status, _) in OUTSIDE_PARENTS.items() if status == 'ordered: 4d2'},
                         QUALIFIED_4D2_PARENTS)
        self.assertFalse(any(status == 'open: 4d2' for status, _ in OUTSIDE_PARENTS.values()))
        for key in QUALIFIED_4D2_PARENTS:
            self.assertIn('5b', OUTSIDE_PARENTS[key][1])
        native = ('src/attachments_claude_service.py', 'ClaudeAttachmentService._current', 'call', 'namespace.admission', 1)
        self.assertEqual(OUTSIDE_PARENTS[native][0], 'open: later')
        self.assertIn('6-9', OUTSIDE_PARENTS[native][1])
        for owner, operation in (('H.do_GET', 'status'), ('H.do_POST', 'status'), ('H.do_POST', 'configuration')):
            self.assertEqual(OUTSIDE_PARENTS['src/server.py', owner, 'call', 'antigravity.' + operation, 1][0], 'one-side')

    def test_native_installer_is_listed_and_setup_and_cli_keep_it_outside_record_regions(self):
        key = ('src/server.py', 'H.do_POST', 'call', 'antigravity_installer.install', 1)
        self.assertIn(key, {key for key, _ in self.rows})
        self.assertEqual(OUTSIDE_PARENTS[key][0], 'one-side')
        self.assertEqual({name: MODULES[name] for name in
                          ('antigravity_messages_install', 'duplum.antigravity_messages_install')},
                         {'antigravity_messages_install': 'antigravity_installer',
                          'duplum.antigravity_messages_install': 'antigravity_installer'})
        function = next(node for node in ast.walk(self.trees['src/server.py'])
                        if isinstance(node, ast.FunctionDef) and node.name == 'do_POST')
        selected = {dotted(node.func): node for node in ast.walk(function) if isinstance(node, ast.Call)
                    and dotted(node.func) in ('antigravity_messages_install.install',
                                             'MESSAGING.antigravity.configuration', 'peer_admin.enable_antigravity')}
        self.assertEqual(set(selected), {'antigravity_messages_install.install',
                                        'MESSAGING.antigravity.configuration', 'peer_admin.enable_antigravity'})
        self.assertLess(selected['antigravity_messages_install.install'].lineno,
                        selected['MESSAGING.antigravity.configuration'].lineno)
        self.assertLess(selected['MESSAGING.antigravity.configuration'].lineno,
                        selected['peer_admin.enable_antigravity'].lineno)
        for statement in ast.walk(function):
            if isinstance(statement, ast.With):
                self.assertNotIn(selected['antigravity_messages_install.install'], tuple(ast.walk(statement)))
        # The CLI is outside the src census. Read its source, not live state.
        tree = ast.parse((ROOT / 'scripts/install_antigravity_messages.py').read_text(encoding='utf-8'))
        self.assertEqual(Counter(dotted(node.func) for node in ast.walk(tree)
                                 if isinstance(node, ast.Call) and dotted(node.func).startswith('installer.')),
                         {'installer.install': 1, 'installer.local_state': 1, 'installer.remove': 1})
        self.assertFalse(any(bridge_target(dotted(node.func)) for node in ast.walk(tree)
                             if isinstance(node, ast.Call) and not dotted(node.func).startswith('installer.')))

    def test_u1_to_u6_and_transitive_host_relays_keep_their_named_builds(self):
        cases = (
            ('src/server.py', 'shared_directory_snapshot', 'call', 'claude.maintain', 1, 'open: 4d3'),
            ('src/server.py', 'shared_directory_snapshot', 'sql', 'claude_mod_enrollments', 1, 'open: 5b'),
            ('src/officer_messaging.py', 'MessagingStore.submit', 'relay', 'MessagingStore._prune', 1, 'open: 4d3'),
            ('src/attachments_claude_service.py', 'ClaudeAttachmentService._current', 'call', 'claude.attachment_entry', 1, 'ordered: 4d2'),
            ('src/attachments_claude_service.py', 'ClaudeAttachmentService._refuse_blocked_send', 'call', 'lifecycle.blockers', 1, 'ordered: 4d2'),
            ('src/officer_messaging.py', 'MessagingStore.snapshot', 'relay', 'MessagingStore._unavailable_reason', 1, 'open: 4d3'),
            ('src/officer_messaging.py', 'MessagingStore._unavailable_reason', 'call', 'owner.claude_setup_present', 1, 'open: 4d3'),
            ('src/server.py', 'H.do_POST', 'call', 'owner.enable_antigravity', 1, 'ordered: 4d2'),
            ('src/officer_messaging.py', 'MessagingStore.submit_control', 'relay', 'MessagingStore._reconcile_fulfillments', 1, 'open: 4d3'),
            ('src/officer_messaging.py', 'MessagingStore._reconcile_fulfillments', 'call', 'owner.launches', 1, 'open: 4d3'),
            ('src/officer_messaging.py', 'MessagingStore._reconcile_fulfillments', 'relay', 'MessagingStore._rows', 1, 'open: 4d3'),
        )
        actual = {key for key, _ in self.rows}
        for *fields, wanted in cases:
            key = tuple(fields)
            with self.subTest(key=key):
                self.assertIn(key, actual)
                self.assertEqual(OUTSIDE_PARENTS[key][0], wanted)
        for owner in ('MessagingStore.claim_ask', 'MessagingStore.decide_ask', 'MessagingStore.end_chain'):
            key = ('src/officer_messaging.py', owner, 'relay', 'MessagingStore._reject_attachment_reservation', 1)
            self.assertIn(key, actual)
            self.assertEqual(OUTSIDE_PARENTS[key][0], 'open: later')

    def test_declarations_include_every_moved_guard_event_and_schema_root(self):
        actual = {(key[2], key[3]) for key, _ in self.rows if key[2] in ('guard_trigger', 'guard_schema')}
        tables = ('peer_requests', 'shared_bridge_requests', 'peer_execution', 'peer_execution_events', 'peer_reply_admissions')
        expected = {('guard_trigger', table + ':' + event) for table in tables for event in ('INSERT', 'UPDATE', 'DELETE')}
        expected.update(('guard_schema', table) for table in tables)
        self.assertEqual(actual, expected)
        for key, _ in self.rows:
            if key[2] in ('guard_trigger', 'guard_schema'):
                self.assertEqual(OUTSIDE_PARENTS[key][0], 'open: later')
        tree = self.trees['src/attachments_owner_guards.py']
        for owner in ('_install_protection', 'OwnerAttachmentGuard.require_schema'):
            scope = tree
            for part in owner.split('.'):
                scope = next(node for node in scope.body if isinstance(node, (ast.ClassDef, ast.FunctionDef)) and node.name == part)
            self.assertEqual(sum(isinstance(node, ast.Call) and dotted(node.func) == '_trigger_definitions' for node in ast.walk(scope)), 1)

    def test_dormant_owner_admission_stays_unimported_by_product_code(self):
        imports = []
        for path, tree in self.trees.items():
            if not path.startswith('src/'): continue
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    names = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom):
                    names = [node.module] + [(node.module + '.' + alias.name) if node.module else alias.name for alias in node.names]
                elif (isinstance(node, ast.Call) and dotted(node.func).rsplit('.', 1)[-1] in ('__import__', 'import_module')
                      and node.args and isinstance(node.args[0], ast.Constant)):
                    names = [node.args[0].value]
                else: continue
                if 'officer_owner_admission' in names: imports.append(path)
        self.assertEqual(imports, [])
        for key, (status, reason) in OUTSIDE_PARENTS.items():
            if key[0] in ('src/officer_owner_admission.py', 'src/officer_owner_mirror.py'):
                self.assertEqual(status, 'open: 5a')

    def test_readiness_thread_wake_and_live_control_parents_remain_reachable(self):
        server = self.trees['src/server.py']
        configure = next(node for node in server.body if isinstance(node, ast.FunctionDef) and node.name == 'configure_shared_directory')
        capture = next(node for node in configure.body if isinstance(node, ast.FunctionDef) and node.name == 'capture')
        self.assertEqual(sum(isinstance(node, ast.Call) and dotted(node.func) == 'shared_directory_snapshot' for node in ast.walk(capture)), 1)
        starts = [node for node in ast.walk(configure) if isinstance(node, ast.Call) and dotted(node.func) == 'threading.Thread']
        self.assertEqual(sum(any(keyword.arg == 'target' and dotted(keyword.value) == 'capture' for keyword in node.keywords) for node in starts), 1)
        wake = next(node for node in self.trees['src/officer_wake.py'].body if isinstance(node, ast.FunctionDef) and node.name == 'tick')
        self.assertEqual(sum(isinstance(node, ast.Call) and dotted(node.func) == '_candidate' for node in ast.walk(wake)), 3)
        self.assertEqual(sum(isinstance(node, ast.Call) and dotted(node.func) == '_ready' for node in ast.walk(wake)), 2)
        tree = self.trees['src/officer_messaging.py']
        store = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == 'MessagingStore')
        control = next(node for node in store.body if isinstance(node, ast.FunctionDef) and node.name == 'submit_control')
        parents = {id(child): node for node in ast.walk(control) for child in ast.iter_child_nodes(node)}
        call = [node for node in ast.walk(control) if isinstance(node, ast.Call) and dotted(node.func) == 'self._reconcile_fulfillments']
        self.assertEqual(len(call), 1)
        held = set()
        node = call[0]
        while id(node) in parents:
            node = parents[id(node)]
            if isinstance(node, ast.With): held.update(dotted(item.context_expr) for item in node.items)
        self.assertTrue({'self.lock', 'self.db'} <= held)


if __name__ == '__main__':
    unittest.main()
