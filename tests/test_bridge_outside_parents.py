"""Checked host callers outside delivery regions, not a runtime isolation proof.

Imports, direct assignments, service attributes assigned in any method, literal
getattr, named argument receivers, bridge-value appearances, attribute stores/augmented stores/deletes on bridge values, and finite SQL-string/table bindings are followed. Returned plain
data is not mistaken for another service. Runtime-built names, arbitrary helper
returns, dynamic callbacks and nonliteral SQL remain outside this bounded check.
Every discovered site has an explicit, reviewed class; no new site is approved
from the code being scanned. The inventory is independent of the lock census.
"""
import ast,copy,re
import unittest
import tempfile
from itertools import product
from functools import lru_cache
from collections import Counter
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
MODULE_ALIASES={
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

def package_modules(root):
 """Canonical modules come from source paths, including newly added modules."""
 result={}
 for path in (root/'duplum/src/duplum').rglob('*.py'):
  parts=path.relative_to(root/'duplum/src').with_suffix('').parts
  if parts[-1]=='__init__':parts=parts[:-1]
  module='.'.join(parts)
  result[module]=MODULE_ALIASES.get(module,'package.'+module.removeprefix('duplum.'))
 result.update({name:family for name,family in MODULE_ALIASES.items() if not name.startswith('duplum.')})
 return tuple(sorted(result.items()))

MODULES=dict(package_modules(ROOT))
OBJECTS={'mods':'claude','peers':'peer','shared':'shared','antigravity':'antigravity',
 'reply_delivery':'reply','codex':'codex','bridge':'owner_client','bridge_host':'bridge_host','namespace':'namespace',
 '_split_requests':'package.split_requests'}
# Named host relays that can carry bridge work despite having no D-looking name.
RELAYS=frozenset({'_prune','_prune_split','_prune_split_host','_prune_rows','_unavailable_reason','snapshot','submit','owner_action',
 '_rows','_save','_write_request','_send','_poll','_hold_pruned_codex','_ordinary_row',
 '_is_peer_row','_peer_ids','_archive_officer_outcome','_unsubmitted','_queue_row','_reconcile_fulfillments','_row_block_reason','_peer_payload','_attachment_reserved','_reject_attachment_reservation'})
HOSTS={'store','self.store','self.messaging','MESSAGING','self.MESSAGING','runtime.MESSAGING','self.runtime.MESSAGING','messaging','self.__store','self._store','owner_store'}

def dotted(node):
 if isinstance(node,ast.Name):return node.id
 if isinstance(node,ast.Attribute):
  base=dotted(node.value);return base+'.'+node.attr if base else ''
 if isinstance(node,ast.Call):return dotted(node.func)+'()'
 return ''

def bridge_target(text,modules=None):
 modules=MODULES if modules is None else dict(modules)
 for host in ('MessagingStore()', 'officer_messaging.MessagingStore()'):
  if text==host:return None
  if text.startswith(host+'.'):text='store'+text[len(host):];break
 for proxy in ('BridgeHost()', 'officer_messaging.BridgeHost()'):
  if text==proxy:return 'bridge_host.<object>'
  if text.startswith(proxy+'.'):return 'bridge_host.'+text[len(proxy)+1:]
 if text.startswith('attachments_native_namespace.NativeNamespaceFence()'):
  return None  # Host-native authority, not a bridge namespace receiver.
 if '._storage_views.bridge.' in text:return 'binding.bridge.'+text.split('._storage_views.bridge.',1)[1]
 if ".views.bridge." in text or text.startswith("views.bridge."):return "binding.bridge."+text.split("views.bridge.",1)[1]
 for root,family in sorted(modules.items(),key=lambda row:-len(row[0])):
  if text==root:return family+'.<object>'
  if root=='duplum':continue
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


def bridge_value(text,modules=None):
 """Values, not plain data returned by a lowercase operation or its alias.

 Known class instances, _borrowed records and literal getattr results remain
 named receivers. Calls producing plain data and hasattr booleans do not.
 """
 if text.rsplit('.',1)[-1].isupper():return None
 if text.endswith('()'):
  callee=text[:-2].rsplit('.',1)[-1]
  if not (callee[:1].isupper() or callee=='_borrowed'):return None
 return bridge_target(text,modules)

def sql_statements(text):
 """Split literal script statements without treating quoted semicolons as edges."""
 out=[];part=[];quote=None;comment=None;i=0
 while i<len(text):
  value=text[i];next_value=text[i+1:i+2]
  if comment=='line':
   if value=='\n':comment=None;part.append(' ')
  elif comment=='block':
   if value=='*' and next_value=='/':comment=None;i+=1;part.append(' ')
  elif quote:
   part.append(value)
   close=']' if quote=='[' else quote
   if value==close:
    if next_value==close:part.append(next_value);i+=1
    else:quote=None
  elif value=='-' and next_value=='-':comment='line';i+=1
  elif value=='/' and next_value=='*':comment='block';i+=1
  elif value in ('\'', '"', '`', '['):quote=value;part.append(value)
  elif value==';':out.append(''.join(part));part=[]
  else:part.append(value)
  i+=1
 out.append(''.join(part));return tuple(out)


def source_module(path):
 return path.removeprefix('src/').removeprefix('duplum/src/').removesuffix('.py').replace('/','.')


@lru_cache(maxsize=16)
def argument_bindings(trees,modules):
 """Finite named plain/self calls only; no dynamic dispatch or helper execution.

 Each possible bridge binding is retained. Unknown callees still have a handoff
 site; their runtime bodies are not invented. The finite Cartesian bound refuses
 an analysis it cannot finish instead of choosing one receiver arbitrarily.
 """
 scopes={};lookup={};class_values={};incoming={}
 def resolve(node,aliases):
  value=dotted(node)
  if isinstance(node,ast.Call) and dotted(node.func)=='getattr' and len(node.args)>1 and isinstance(node.args[1],ast.Constant):
   value=resolve(node.args[0],aliases)+'.'+str(node.args[1].value)
  for _ in range(12):
   hit=next((key for key in sorted(aliases,key=len,reverse=True)
             if value==key or value.startswith(key+'.') or value.startswith(key+'()')),None)
   if hit is None:break
   replacement=aliases[hit]+value[len(hit):]
   if replacement==value:break
   value=replacement
  return value
 def collect(node):
  result=[]
  def visit(parent):
   for child in ast.iter_child_nodes(parent):
    if isinstance(child,(ast.FunctionDef,ast.AsyncFunctionDef,ast.ClassDef)):continue
    result.append(child);visit(child)
  visit(node);return result
 for path,tree in trees:
  module=source_module(path)
  def visit(node,owner='',inherited=None,parent_class=None):
   aliases=dict(inherited or {})
   nodes=collect(node)
   for child in nodes:
    if isinstance(child,ast.Import):
     for item in child.names:aliases[item.asname or item.name]=item.name
    elif isinstance(child,ast.ImportFrom):
     for item in child.names:aliases[item.asname or item.name]=(child.module+'.' if child.module else '')+item.name
   for child in getattr(node,'body',()):
    if isinstance(child,(ast.FunctionDef,ast.AsyncFunctionDef,ast.ClassDef)):
     child_owner=(owner+'.' if owner else '')+child.name
     aliases[child.name]=module+'.'+child_owner
   if isinstance(node,(ast.Module,ast.FunctionDef,ast.AsyncFunctionDef)):
    key=(path,owner or '<module>');scopes[key]=(node,nodes,aliases,parent_class,module)
    if owner:lookup[module+'.'+owner]=key
   for child in getattr(node,'body',()):
    if isinstance(child,(ast.FunctionDef,ast.AsyncFunctionDef,ast.ClassDef)):
     child_owner=(owner+'.' if owner else '')+child.name
     visit(child,child_owner,aliases,child_owner if isinstance(child,ast.ClassDef) else parent_class)
  visit(tree)
 def variants(key):
  _,_,_,parent_class,_=scopes[key]
  choices={name:set(values) for name,values in incoming.get(key,{}).items()}
  for name,values in class_values.get((key[0],parent_class),{}).items():choices.setdefault(name,set()).update(values)
  names=sorted(choices);options=[sorted(choices[name]) for name in names]
  count=1
  for values in options:count*=len(values)
  if count>128:raise ValueError('Named bridge receiver flow exceeds its finite bound.')
  return [dict(zip(names,values)) for values in product(*options)] if names else [{}]
 for _ in range(16):
  changed=False
  for key,(function,nodes,base,parent_class,module) in scopes.items():
   for bound in variants(key):
    aliases=dict(base);aliases.update(bound)
    for node in nodes:
     if isinstance(node,(ast.Assign,ast.AnnAssign)):
      for target in node.targets if isinstance(node,ast.Assign) else [node.target]:
       if dotted(target) and resolve(node.value,aliases):aliases[dotted(target)]=resolve(node.value,aliases)
    if parent_class:
     for node in nodes:
      if isinstance(node,(ast.Assign,ast.AnnAssign)):
       for target in node.targets if isinstance(node,ast.Assign) else [node.target]:
        name=dotted(target);value=resolve(node.value,aliases)
        if name.startswith('self.') and value and (bridge_value(value,modules) or value.startswith('attachments_native_namespace.NativeNamespaceFence()')):
         values=class_values.setdefault((key[0],parent_class),{}).setdefault(name,set())
         if value not in values:values.add(value);changed=True
    for node in nodes:
     if not isinstance(node,ast.Call):continue
     callee=resolve(node.func,aliases)
     bound_self=callee.startswith('self.')
     if bound_self and parent_class:callee=module+'.'+parent_class+'.'+callee[5:]
     target=lookup.get(callee);constructor=False
     if target is None and callee+'.__init__' in lookup:target=lookup[callee+'.__init__'];constructor=True
     if target is None:continue
     formal=scopes[target][0].args
     positional=list(formal.posonlyargs)+list(formal.args)
     if bound_self or constructor:positional=positional[1:]
     pairs=list(zip((item.arg for item in positional),node.args))
     pairs.extend((item.arg,item.value) for item in node.keywords if item.arg)
     allowed={item.arg for item in list(formal.posonlyargs)+list(formal.args)+list(formal.kwonlyargs)}
     for name,value in pairs:
      resolved=resolve(value,aliases)
      if name not in allowed or not bridge_value(resolved,modules):continue
      values=incoming.setdefault(target,{}).setdefault(name,set())
      if resolved not in values:values.add(resolved);changed=True
  if not changed:break
 else:raise ValueError('Named bridge receiver flow did not converge.')
 return tuple((path,owner,tuple(sorted(value.items()))) for path,owner in sorted(scopes)
              for value in variants((path,owner)))


@lru_cache(maxsize=512)
def scan(tree,path,tables,exports=(),bindings=None,modules=None) :
 modules=tuple(sorted(MODULES.items())) if modules is None else modules
 bindings=argument_bindings(((path,tree),),modules) if bindings is None else bindings
 bound={}
 for filename,owner,pairs in bindings:
  if filename==path:bound.setdefault(owner,[]).append(dict(pairs))
 exported=dict(exports);sites=[];parents={id(child):node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
 alias_rhs=set()
 def alias_values(target,value):
  if isinstance(target,(ast.Name,ast.Attribute)):return {id(value)}
  if (isinstance(target,(ast.Tuple,ast.List)) and isinstance(value,(ast.Tuple,ast.List))
      and len(target.elts)==len(value.elts) and all(isinstance(item,(ast.Name,ast.Attribute)) for item in target.elts)):
   return {id(item) for item in value.elts}
  return None
 for node in ast.walk(tree):
  if isinstance(node,(ast.Assign,ast.AnnAssign)) and node.value is not None:
   groups=[alias_values(target,node.value) for target in (node.targets if isinstance(node,ast.Assign) else [node.target])]
   if all(group is not None for group in groups):
    for group in groups:alias_rhs.update(group)
 def used_receiver_or_argument(node):
  root=node;parent=parents.get(id(root))
  while isinstance(parent,ast.Attribute) and parent.value is root:
   root=parent;parent=parents.get(id(root))
  if isinstance(parent,ast.Call) and parent.func is root:return True
  parent=parents.get(id(node))
  return (isinstance(parent,ast.Call) and node in parent.args
          or isinstance(parent,ast.keyword) and parent.value is node)
 def visit(scope,owner,inherited,constants):
  aliases=dict(inherited);literals=dict(constants);nodes=[];nested=[]
  def collect(node):
   for child in ast.iter_child_nodes(node):
    if isinstance(child,(ast.FunctionDef,ast.AsyncFunctionDef,ast.ClassDef)):nested.append(child)
    else:nodes.append(child);collect(child)
  collect(scope)
  def resolve(node):
   if isinstance(node,ast.Call) and dotted(node.func)=='getattr' and len(node.args)>1 and isinstance(node.args[1],ast.Constant) and isinstance(node.args[1].value,str):return resolve(node.args[0])+'.'+node.args[1].value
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
   if isinstance(node,ast.Call):
    template=text(node.func.value) if isinstance(node.func,ast.Attribute) and node.func.attr=='format' else ''
    return template+' '+' '.join(text(v) for v in node.args)+' '.join(text(v.value) for v in node.keywords)
   if isinstance(node,ast.BinOp) and isinstance(node.op,(ast.Add,ast.Mod)):return text(node.left)+' '+text(node.right)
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
    if isinstance(method,ast.FunctionDef):
     for node in ast.walk(method):
      if isinstance(node,ast.Assign):
       for target in node.targets:
        if (isinstance(target,ast.Attribute) and dotted(target).startswith('self.')
            and (bridge_value(resolve(node.value),modules) or resolve(node.value).startswith('attachments_native_namespace.NativeNamespaceFence()'))):aliases[dotted(target)]=resolve(node.value)
  for node in nodes:
   if isinstance(node,ast.Call):
    callee=resolve(node.func);target=bridge_target(callee,modules)
    if target:sites.append((owner,'call',target,node.lineno,node.col_offset))
    for value in list(node.args)+[keyword.value for keyword in node.keywords]:
     passed=bridge_value(resolve(value),modules)
     if passed:sites.append((owner,'argument',passed,value.lineno,value.col_offset))
    if node.args and callee.rsplit('.',1)[-1] in ('execute','executemany','executescript'):
     sql=text(node.args[0])
     statements=sql_statements(sql) if callee.rsplit('.',1)[-1]=='executescript' else (sql,)
     for ordinal,statement in enumerate(statements):
      if re.match(r'\s*(?:SELECT|INSERT|REPLACE|UPDATE|DELETE|CREATE|ALTER|DROP|WITH)\b',statement,re.I):
       named=sorted(table for table in tables if re.search(r'(?<![\w])'+re.escape(table)+r'(?![\w])',statement,re.I))
       if named:sites.append((owner,'sql',','.join(named),node.lineno,node.col_offset+ordinal))
     if 'sqlite_master' in sql or 'sqlite_schema' in sql or 'sqlite_temp_master' in sql:
      bound_text=' '.join(text(value) for value in node.args[1:]);names=sorted(table for table in tables if re.search(r'(?<![\w])'+re.escape(table)+r'(?![\w])',bound_text,re.I))
      if names:sites.append((owner,'schema',','.join(names),node.lineno,node.col_offset))
    if isinstance(node.func,ast.Attribute):
     base=resolve(node.func.value);member=node.func.attr
     host=(base in HOSTS or base.endswith(('.MESSAGING','.messaging','.store','.__store','._store')) or base=='self' and path=='src/officer_messaging.py')
     if member in RELAYS and host:sites.append((owner,'relay','MessagingStore.'+member,node.lineno,node.col_offset))
   elif isinstance(node,ast.Attribute) and isinstance(node.ctx,(ast.Store,ast.Del)):
    # Resolve the receiver separately: a target alias may already name its RHS.
    base=resolve(node.value)
    if bridge_value(base,modules):
     target=bridge_target(base+'.'+node.attr,modules)
     if target:sites.append((owner,'appearance',target,node.lineno,node.col_offset))
   elif isinstance(node,ast.Attribute) and isinstance(node.ctx,ast.Load):
    parent=parents.get(id(node));target=bridge_target(resolve(node),modules)
    if target and not target.endswith(('.<object>','()')) and node.attr not in ('setter','getter','deleter') and not (isinstance(parent,ast.Attribute) and parent.value is node) and not(isinstance(parent,ast.Call) and parent.func is node):sites.append((owner,'reference',target,node.lineno,node.col_offset))
   if isinstance(node,(ast.Constant,ast.JoinedStr,ast.BinOp)):
    parent=parents.get(id(node))
    if isinstance(parent,(ast.JoinedStr,ast.FormattedValue,ast.BinOp)):continue
    if isinstance(parent,ast.Call) and resolve(parent.func).rsplit('.',1)[-1] in ('execute','executemany','executescript'):continue
    sql=text(node)
    if re.match(r'\s*(?:SELECT|INSERT|REPLACE|UPDATE|DELETE|CREATE|ALTER|DROP|WITH)\b',sql,re.I):
     named=sorted(table for table in tables if re.search(r'(?<![\w])'+re.escape(table)+r'(?![\w])',sql,re.I))
     if named:sites.append((owner,'sql_definition',','.join(named),node.lineno,node.col_offset))
   if isinstance(node,(ast.Name,ast.Attribute,ast.Call)) and (not hasattr(node,'ctx') or isinstance(node.ctx,ast.Load)):
    parent=parents.get(id(node))
    maximal=not (isinstance(parent,ast.Attribute) and parent.value is node)
    value=bridge_value(resolve(node),modules) if maximal else None
    if value and id(node) not in alias_rhs and not used_receiver_or_argument(node):
     sites.append((owner,'appearance',value,node.lineno,node.col_offset))
  for node in nested:
   next_owner=owner+'.'+node.name if owner else node.name
   for incoming in bound.get(next_owner.removeprefix('<module>.'),[{}]):
    visit(node,next_owner,dict(aliases,**incoming),literals)
 visit(tree,'<module>',{},{});counts=Counter();result=[]
 for owner,kind,target,line,column in sorted(set(sites),key=lambda row:(row[3],row[4],row[0],row[1],row[2])):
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


STATUSES = frozenset({'one-side', 'ordered: 4b', 'ordered: 4c1', 'ordered: 4c2', 'ordered: 4d1', 'ordered: 4d2', 'ordered: 4d3', 'ordered: 5b2', 'ordered: 5b4', 'ordered: 5c1', 'closed: 5b2', 'closed: 5b3',
                      'open: 4d1', 'open: 4d2', 'open: 4d3', 'open: 5a', 'open: 5b', 'open: 5c', 'open: 5d',
                      'open: later'})

def inventory_failures(rows, expected):
    actual = {key for key, _ in rows}
    return ([(key, 'unlisted') for key in sorted(actual - expected.keys())]
            + [(key, 'missing') for key in sorted(expected.keys() - actual)])


def persistence_phase_keys(classes):
 """Finite5b obligations cannot silently become valid one-side entries."""
 return frozenset(key for key,(status,_) in classes.items() if status in ('open: 5b', 'closed: 5b3'))


@lru_cache(maxsize=512)
def source_functions(tree):
 result={}
 def visit(node,owner=''):
  if isinstance(node,(ast.FunctionDef,ast.AsyncFunctionDef,ast.ClassDef)):
   owner=(owner+'.' if owner else '')+node.name
   if not isinstance(node,ast.ClassDef):result[owner]=node
  for child in ast.iter_child_nodes(node):visit(child,owner)
 visit(tree);return result


# Exact current worker/wake windows, independent of each site's class tag.
# Index is the entered crossing With in its function, not arbitrary ancestry.
WORKER_EVIDENCE = (
 ('src/officer_messaging.py','MessagingStore._worker_current',1,('self._worker_delivery_scope()','self.lock'),(('self._attachment_reserved',1),)),
 ('src/officer_messaging.py','MessagingStore.tick',1,('self._worker_delivery_scope()',),(('self._reconcile_fulfillments',2),)),
 ('src/officer_messaging.py','MessagingStore.tick',2,('self._worker_delivery_scope()','self.lock'),(('self.mods.maintain',1),('peer_inbox.cleanup',1),('self._prune',1),('self._rows',1))),
 ('src/officer_messaging.py','MessagingStore.tick',3,('self._worker_delivery_scope()','self.lock'),(('self._save',1),)),
 ('src/officer_messaging.py','MessagingStore.tick',4,('self._worker_delivery_scope()','self.lock'),(('self._save',1),)),
 ('src/officer_messaging.py','MessagingStore.tick',5,('self._worker_delivery_scope()','self.lock'),(('self._attachment_reserved',1),)),
 ('src/officer_messaging.py','MessagingStore.tick',6,('self._worker_delivery_scope()','self.lock'),(('self._save',1),('self.peers.owner_warning',1),('self._attachment_reserved',1))),
 ('src/officer_messaging.py','MessagingStore.tick',7,('self._worker_delivery_scope()','self.lock'),(('self._save',1),('self.peers.reconcile',1),('self._rows',1),('self._attachment_reserved',2))),
 ('src/officer_messaging.py','MessagingStore.submit',1,('self._worker_delivery_scope()',),(('self._prune',1),)),
 ('src/officer_messaging.py','MessagingStore._unavailable_reason',1,('self._worker_delivery_scope()',),(('peer_admin.claude_setup_present',1),)),
 ('src/officer_messaging.py','MessagingStore._reconcile_fulfillments',1,('self._worker_delivery_scope()',),(('self._rows',1),)),
 ('src/officer_messaging.py','MessagingStore._reconcile_fulfillments',2,('self._worker_delivery_scope()',),(('peer_admin.launches',1),)),
 ('src/officer_wake.py','tick',1,('store._worker_delivery_scope()','store.lock'),(('store._rows',1),('_candidate',1))),
 ('src/officer_wake.py','tick',2,('store._worker_delivery_scope()','_writer(store)'),(('store._rows',1),('_candidate',1),('_ready',1))),
 ('src/officer_wake.py','tick',3,('store._worker_delivery_scope()','store.lock'),(('store._rows',1),('_candidate',1),('_ready',1),('store.codex_wake_open',1))),
 ('src/server.py','shared_directory_snapshot',1,('store._worker_delivery_scope()','store.lock','store.db'),(('store.mods.maintain',1),('store.mods.get',2),('store.mods.active_ids',1),('store.mods.readiness_cause',1))),
)
WORKER_CALLERS = {
 ('src/officer_messaging.py','self._reconcile_fulfillments'): {'MessagingStore.__init__':1,'MessagingStore.submit_control':3,'MessagingStore.tick':2},
 ('src/officer_messaging.py','self._unavailable_reason'): {'MessagingStore.snapshot':1},
 ('src/officer_wake.py','_candidate'): {'tick':3},
 ('src/officer_wake.py','_ready'): {'tick':2},
}


@lru_cache(maxsize=4096)
def worker_local_nodes(node):
 result=[]
 def visit(part):
  result.append(part)
  for child in ast.iter_child_nodes(part):
   if not isinstance(child,(ast.FunctionDef,ast.AsyncFunctionDef,ast.ClassDef,ast.Lambda)):
    visit(child)
 visit(node)
 return tuple(result)


@lru_cache(maxsize=4096)
def worker_call_names(node):
 return tuple(ast.unparse(part.func) for part in worker_local_nodes(node) if isinstance(part,ast.Call))


@lru_cache(maxsize=512)
def maintenance_reference_index(tree):
 """Exact private references by immutable AST identity, without file filtering."""
 references=[]
 def visit(node,owner=''):
  if isinstance(node,(ast.ClassDef,ast.FunctionDef,ast.AsyncFunctionDef)):
   owner=(owner+'.' if owner else '')+node.name
  direct=isinstance(node,ast.Attribute) and node.attr=='_worker_maintenance_scope'
  literal_getter=(isinstance(node,ast.Call) and isinstance(node.func,ast.Name) and node.func.id=='getattr'
                  and len(node.args)>=2 and isinstance(node.args[1],ast.Constant)
                  and node.args[1].value=='_worker_maintenance_scope')
  if direct or literal_getter:references.append((owner,node))
  for child in ast.iter_child_nodes(node):visit(child,owner)
 visit(tree)
 return tuple(references)


@lru_cache(maxsize=512)
def worker_parent_index(tree):
 return {id(child):parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}


@lru_cache(maxsize=512)
def worker_local_parent_index(function):
 return {id(child):parent for parent in worker_local_nodes(function) for child in ast.iter_child_nodes(parent)}


def worker_component_failures(trees):
 """Finite source topology, not general call-graph or cross-file atomicity proof."""
 failures=[]
 local=worker_local_nodes
 names=worker_call_names
 scopes={path:source_functions(tree) for path,tree in trees.items()}
 def selected(path,owner):
  return sorted((part for part in local(scopes[path][owner]) if isinstance(part,ast.With)
                 and any(isinstance(item.context_expr,ast.Call) and ast.unparse(item.context_expr.func).endswith('._worker_delivery_scope') for item in part.items)),key=lambda node:node.lineno)
 expected=Counter((path,owner) for path,owner,_,_,_ in WORKER_EVIDENCE)
 actual=Counter((path,owner) for path,owners in scopes.items() if path.startswith('src/') for owner,node in owners.items()
                for name in names(node) if name.endswith('._worker_delivery_scope'))
 if actual!=expected:failures.append('worker crossing caller/count set changed')
 for path,owner,index,items,contained in WORKER_EVIDENCE:
  if path not in scopes or owner not in scopes[path]:failures.append((path,owner,'missing owner'));continue
  regions=selected(path,owner)
  if len(regions)<index:failures.append((path,owner,index,'missing crossing'));continue
  region=regions[index-1]
  if tuple(ast.unparse(item.context_expr) for item in region.items)!=items:failures.append((path,owner,index,'context order changed'))
  for callee,count in contained:
   if names(region).count(callee)!=count:failures.append((path,owner,index,callee,'semantic work left crossing'))
 for (path,callee),wanted in WORKER_CALLERS.items():
  actual=Counter({owner:sum(name.rsplit('.',1)[-1]==callee.rsplit('.',1)[-1] for name in names(node)) for owner,node in scopes.get(path,{}).items()})
  if +actual!=Counter(wanted):failures.append((path,callee,'inherited caller set changed'))
 host='src/officer_messaging.py';server='src/server.py';wake='src/officer_wake.py'
 # The short helpers inherit only the original H callers, never a late H
 # acquisition under D. Construction is the explicit U6 startup exception.
 for path,owner,callee,keywords,required,forbidden in (
  (host,'MessagingStore.snapshot','self._unavailable_reason',(),('self.lock',),()),
  (host,'MessagingStore.submit_control','self._reconcile_fulfillments',(),('self.lock','self.db'),()),
  (host,'MessagingStore.submit_control','self._reconcile_fulfillments',('_prepare','_control'),('self.lock',),('self.db',)),
  (host,'MessagingStore.submit_control','self._reconcile_fulfillments',('_prepared',),('self.lock','self.db'),()),
  (host,'MessagingStore.tick','self._reconcile_fulfillments',('_prepare','_control'),('self.lock',),('self.db',)),
  (host,'MessagingStore.tick','self._reconcile_fulfillments',('_prepared',),('self.lock','self.db'),())):
  function=scopes[path][owner];parents=worker_local_parent_index(function)
  found=[part for part in local(function) if isinstance(part,ast.Call) and ast.unparse(part.func)==callee
         and tuple(item.arg for item in part.keywords)==keywords]
  if len(found)!=1:failures.append((owner,callee,'missing inherited H call'));continue
  held=set();parent=parents.get(id(found[0]))
  while parent is not None:
   if isinstance(parent,ast.With):held.update(ast.unparse(item.context_expr) for item in parent.items)
   parent=parents.get(id(parent))
  if not set(required)<=held or set(forbidden)&held:failures.append((owner,callee,'inherited H boundary changed'))
 # Pin U2/U4/U6 to short observations, excluding native preparation/transcripts.
 for owner,index,wanted in (
  ('MessagingStore.submit',1,'rows = [r for r in self._prune(rows, now, ordinary_only=guard is not None) if r.get(\'origin\') != \'peer\']'),
  ('MessagingStore._unavailable_reason',1,'set_up = peer_admin.claude_setup_present(self.mods)'),
  ('MessagingStore._reconcile_fulfillments',1,'requests = self._rows()'),
  ('MessagingStore._reconcile_fulfillments',2,'peer_launches = peer_admin.launches(self.bridge_host, agent, source[1])')):
  regions=selected(host,owner)
  if len(regions)<index or [ast.dump(part) for part in regions[index-1].body]!=[ast.dump(part) for part in ast.parse(wanted).body]:
   failures.append((owner,index,'short read-only body changed'))
 # Maintenance adds only D's connection context and may only be entered by the
 # two named parents that already entered H/D; an alias is still a reference.
 references=[]
 for path,tree in trees.items():
  references.extend((path,owner) for owner,_ in maintenance_reference_index(tree))
 if Counter(references)!=Counter({(host,'MessagingStore.tick'):1,(server,'shared_directory_snapshot'):1}):failures.append('maintenance callers/aliases changed')
 for path,owner,prefix in ((host,'MessagingStore.tick','self'),(server,'shared_directory_snapshot','store')):
  tree=trees[path];parents=worker_parent_index(tree)
  found=[part for part in local(scopes[path][owner]) if isinstance(part,ast.With) and tuple(ast.unparse(item.context_expr) for item in part.items)==(prefix+'._worker_maintenance_scope()',)]
  expected = ([prefix+'.mods.maintain()', 'views = self._storage_views',
               "peer_inbox.cleanup(views.bridge.db if views.mode == 'split' else self.db)"]
              if path==host else [prefix+'.mods.maintain()'])
  if len(found)!=1 or [ast.unparse(part) for part in found[0].body]!=expected:
   failures.append((owner,'maintenance semantic body changed'));continue
  parent=parents.get(id(found[0]))
  if path==host:
   attempt=parents.get(id(parent));outer=parents.get(id(attempt))
   okay=(isinstance(parent,ast.With) and tuple(ast.unparse(item.context_expr) for item in parent.items)==('self.db',)
         and isinstance(attempt,ast.Try) and isinstance(outer,ast.With)
         and tuple(ast.unparse(item.context_expr) for item in outer.items)==('self._worker_delivery_scope()','self.lock'))
  else:okay=isinstance(parent,ast.With) and tuple(ast.unparse(item.context_expr) for item in parent.items)==('store._worker_delivery_scope()','store.lock','store.db')
  if not okay:failures.append((owner,'maintenance lost exact entered H parent'))
 factory=scopes[host]['MessagingStore._worker_delivery_scope']
 if [ast.unparse(part) for part in factory.body]!=['return _crossing_scope(self._storage_views)']:failures.append('worker factory binding changed')
 helper=scopes[host]['MessagingStore._worker_maintenance_scope']
 body=helper.body[1:] if helper.body and isinstance(helper.body[0],ast.Expr) and isinstance(helper.body[0].value,ast.Constant) and isinstance(helper.body[0].value.value,str) else helper.body
 expected_body=ast.parse("views = self._storage_views\nif views.mode == 'shared':\n    yield\nelse:\n    try:\n        with DeliveryRecords._borrowed(views.bridge.db).claude_connection_context('split'):\n            yield\n    except SplitNotReady:\n        raise self._split_unavailable() from None\n").body
 if [ast.dump(part) for part in body]!=[ast.dump(part) for part in expected_body]:failures.append('maintenance Shared-inert/split-D body changed')
 tick=scopes[host]['MessagingStore.tick'];parentmap=worker_parent_index(tick)
 # Slow provider calls and initial AG loop stay outside every crossing context.
 for part in local(tick):
  if not isinstance(part,ast.Call) or ast.unparse(part.func) not in ('self.antigravity.tick','self._send','self._poll'):continue
  parent=parentmap.get(id(part))
  while parent is not None:
   if isinstance(parent,ast.With) and any(isinstance(item.context_expr,ast.Call) and ast.unparse(item.context_expr.func).endswith('._worker_delivery_scope') for item in parent.items):failures.append('detached provider call moved inside crossing')
   parent=parentmap.get(id(parent))
 return failures



def ordered_site_failures(trees,rows,classes,evidence=None):
 """Finite qualified components, not a licence for every caller of a callee.

 Passive bindings and dispatchers name their checked route. Its real entrance
 and call topology are required independently of the classification tag. Open
 worker/wake parents do not acquire that classification by calling the callee.
 """
 evidence=ORDERED_EVIDENCE if evidence is None else evidence
 functions={path:source_functions(tree) for path,tree in trees.items()}
 def local_nodes(node):
  if node is None:return
  yield node
  for child in ast.iter_child_nodes(node):
   if not isinstance(child,(ast.FunctionDef,ast.AsyncFunctionDef,ast.ClassDef,ast.Lambda)):
    yield from local_nodes(child)
 def function(path,owner):return functions.get(path,{}).get(owner)
 def withs(path,owner,items):
  node=function(path,owner)
  return [part for part in local_nodes(node) if isinstance(part,ast.With)
          and tuple(ast.unparse(item.context_expr) for item in part.items)==items] if node else []
 def calls(node,callee):
  return [part for part in local_nodes(node) if isinstance(part,ast.Call) and ast.unparse(part.func)==callee] if node else []
 valid={'worker.windows': not worker_component_failures(trees),
        'split.ag.prepare': not split_writer_preparation_failures(trees)}
 for group,path,owner,items,count in EVIDENCE_SCOPES:
  valid[group]=valid.get(group,True) and len(withs(path,owner,items))==count
 for group,path,owner,callee,count in EVIDENCE_CALLS:
  valid[group]=valid.get(group,True) and len(calls(function(path,owner),callee))==count
 for group,path,owner,items,callee,count in EVIDENCE_CONTAINED_CALLS:
  found=[call for node in withs(path,owner,items) for call in calls(node,callee)]
  valid[group]=valid.get(group,True) and len(found)==count
 for group,path,owner,callee,keywords in EVIDENCE_KEYWORDS:
  found=calls(function(path,owner),callee)
  valid[group]=valid.get(group,True) and len(found)==1 and tuple((item.arg,ast.unparse(item.value)) for item in found[0].keywords)==keywords
 for group,path,owner,outer,inner in EVIDENCE_NESTED:
  valid[group]=valid.get(group,True) and any(len(node.body)==1 and isinstance(node.body[0],ast.With)
      and tuple(ast.unparse(item.context_expr) for item in node.body[0].items)==inner for node in withs(path,owner,outer))
 for group,path,owner,body in EVIDENCE_BODIES:
  node=function(path,owner);original=ast.parse('def original():\n'+''.join('    '+line+'\n' for line in body.splitlines())).body[0]
  valid[group]=valid.get(group,True) and node is not None and [ast.dump(part) for part in node.body]==[ast.dump(part) for part in original.body]
 for group,path,owner,items,callees in EVIDENCE_ORDERED_CALLS:
  selected=withs(path,owner,items);positions=[]
  for callee in callees:
   found=calls(selected[0],callee) if len(selected)==1 else []
   if len(found)!=1:positions=[];break
   positions.append((found[0].lineno,found[0].col_offset))
  valid[group]=valid.get(group,True) and len(positions)==len(callees) and positions==sorted(positions)
 available={name:all(valid.get(group,False) for group in groups) for name,groups in EVIDENCE_ROUTES.items()}
 row_lines=dict(rows);actual=set(row_lines);failures=[]
 for key,(status,_) in classes.items():
  if not status.startswith('ordered:'):continue
  proof=evidence.get(key)
  if key not in actual or proof is None or status!=proof[0] or not available.get(proof[1],False):
   failures.append((key,'ordered site lacks its finite structural entrance/route'))
  elif key in EVIDENCE_NESTED_ARGUMENTS:
   line=row_lines[key];nested=[]
   for outer in withs(key[0],key[1],('self.views.host.lock',)):
    if len(outer.body)==1 and isinstance(outer.body[0],ast.With) and tuple(ast.unparse(item.context_expr) for item in outer.body[0].items)==('self.views.bridge.lock',):nested.append(outer.body[0])
   if not any(isinstance(node,ast.Attribute) and ast.unparse(node)=='self.views.bridge.db' and node.lineno==line
              for inner in nested for statement in inner.body for node in local_nodes(statement)):
    failures.append((key,'D argument is outside its actual nested H/D observation'))
 return failures




# Five exact retention scopes pin the H/D boundary and its captured-fact flow.
# These are finite regression contracts, not general Python dataflow analysis.
SPLIT_RETENTION_BODY_PINS = {'MessagingStore._prune_split': 'eb2949e1a84f60d4beb4ed2a4e00995ec095fca8922693acc993ab59b34b0f31', 'MessagingStore._prune_split_host': 'c0b490a2e2f8bb37e334b5e8eadf963233a39524cb1b1cd3e8091f2edf0a59cc', 'MessagingStore._prune_split_host.cleanup': '323d69347cd824feba643dbe4cb4ee63d5a88edad9629816c56e2139841d9404', 'MessagingStore._prune_rows': 'e0cf579b6fbee8152bdb5e962d2e6382026148f6c42b87313a29c1cb7568ba90', 'MessagingStore._hold_pruned_codex': 'db9d6a374ba623002339897130fb0f6ca29ee457de474b7e72ff5bc322cd7155'}
SPLIT_RETENTION_SHARED_PRUNE_PIN = '9e11ed4c699ac3bf7340ce6b0dc34ef6bf4ef7ce90f198f7300bd82ab0dd80e2'
SPLIT_RETENTION_ROUTE = "if self._storage_views.mode == 'split':\n            try:\n                return self._prune_split(rows, now, ordinary_only=ordinary_only)\n            except SplitNotReady:\n                raise self._split_unavailable() from None"
SPLIT_RETENTION_SITE_CLASSES = {('src/officer_messaging.py', 'MessagingStore._prune', 'relay', 'MessagingStore._prune_split', 1): 'closed: 5b3', ('src/officer_messaging.py', 'MessagingStore._prune', 'appearance', 'package.split_requests.SplitNotReady', 1): 'one-side', ('src/officer_messaging.py', 'MessagingStore._prune_split', 'call', 'package.split_requests.SplitNotReady', 1): 'one-side', ('src/officer_messaging.py', 'MessagingStore._prune_split', 'call', 'package.split_requests.SplitNotReady', 2): 'one-side', ('src/officer_messaging.py', 'MessagingStore._prune_split_host', 'call', 'package.split_requests.SplitNotReady', 1): 'one-side', ('src/officer_messaging.py', 'MessagingStore._prune_split_host.cleanup', 'call', 'package.split_requests.SplitNotReady', 1): 'one-side', ('src/officer_messaging.py', 'MessagingStore._prune_split', 'call', 'binding.bridge.lock._is_owned', 1): 'closed: 5b3', ('src/officer_messaging.py', 'MessagingStore._prune_split', 'reference', 'binding.bridge.lock', 1): 'closed: 5b3', ('src/officer_messaging.py', 'MessagingStore._prune_split', 'reference', 'binding.bridge.db.in_transaction', 1): 'closed: 5b3', ('src/officer_messaging.py', 'MessagingStore._prune_split', 'call', 'package.split_requests.prune', 1): 'closed: 5b3', ('src/officer_messaging.py', 'MessagingStore._prune_split', 'call', 'records.DeliveryRecords', 1): 'closed: 5b3', ('src/officer_messaging.py', 'MessagingStore._prune_split', 'call', 'records.retention_request_ids', 1): 'closed: 5b3', ('src/officer_messaging.py', 'MessagingStore._prune_split', 'call', 'namespace.Namespace', 1): 'closed: 5b3', ('src/officer_messaging.py', 'MessagingStore._prune_split', 'call', 'namespace.foreign_class', 1): 'closed: 5b3', ('src/officer_messaging.py', 'MessagingStore._prune_split', 'argument', 'binding.bridge.db', 1): 'closed: 5b3', ('src/officer_messaging.py', 'MessagingStore._prune_split', 'argument', 'binding.bridge.lock', 1): 'closed: 5b3', ('src/officer_messaging.py', 'MessagingStore._prune_split', 'argument', 'binding.bridge.db', 2): 'closed: 5b3', ('src/officer_messaging.py', 'MessagingStore._prune_split', 'argument', 'binding.bridge.lock', 2): 'closed: 5b3', ('src/officer_messaging.py', 'MessagingStore._prune_split', 'relay', 'MessagingStore._prune_split_host', 1): 'closed: 5b3', ('src/officer_messaging.py', 'MessagingStore._prune_split_host', 'sql', 'requests', 1): 'one-side', ('src/officer_messaging.py', 'MessagingStore._prune_split_host.cleanup', 'sql', 'requests', 1): 'one-side', ('src/officer_messaging.py', 'MessagingStore._prune_split_host.cleanup', 'sql', 'requests', 2): 'one-side', ('src/officer_messaging.py', 'MessagingStore._prune_split_host.cleanup', 'sql', 'requests', 3): 'one-side', ('src/officer_messaging.py', 'MessagingStore._prune_split_host.cleanup', 'call', 'package.row_classifier.classify_row', 1): 'one-side',
    ('src/officer_messaging.py', 'MessagingStore._prune_split', 'appearance', 'binding.bridge.db.in_transaction', 1): 'closed: 5b3'
,
    ('src/officer_messaging.py', 'MessagingStore._prune_split', 'appearance', 'binding.bridge.lock', 1): 'closed: 5b3',
    ('src/officer_messaging.py', 'MessagingStore._prune_split', 'appearance', 'package.split_requests.SplitNotReady()', 1): 'one-side',
    ('src/officer_messaging.py', 'MessagingStore._prune_split', 'appearance', 'package.split_requests.SplitNotReady()', 2): 'one-side',
    ('src/officer_messaging.py', 'MessagingStore._prune_split', 'reference', 'binding.bridge.db', 1): 'closed: 5b3',
    ('src/officer_messaging.py', 'MessagingStore._prune_split', 'reference', 'binding.bridge.db', 2): 'closed: 5b3',
    ('src/officer_messaging.py', 'MessagingStore._prune_split', 'reference', 'binding.bridge.lock', 2): 'closed: 5b3',
    ('src/officer_messaging.py', 'MessagingStore._prune_split', 'reference', 'binding.bridge.lock', 3): 'closed: 5b3',
    ('src/officer_messaging.py', 'MessagingStore._prune_split_host', 'appearance', 'package.split_requests.SplitNotReady()', 1): 'one-side',
    ('src/officer_messaging.py', 'MessagingStore._prune_split_host.cleanup', 'appearance', 'package.split_requests.SplitNotReady()', 1): 'one-side'
}

SPLIT_WRITER_PREPARATION_SHAPES = {'_Requests.writer': "@contextmanager\ndef writer(self):\n    store = self.__store\n    try:\n        views = store._storage_views\n        if views.mode == 'split':\n            if views.bridge.lock._is_owned() and (not views.host.lock._is_owned()):\n                raise RequestStorageError(REQUEST_LAYOUT_UNAVAILABLE)\n            with views.host.lock:\n                if views.host.db.in_transaction:\n                    raise RequestStorageError(REQUEST_LAYOUT_UNAVAILABLE)\n                guard = store._attachment_guard\n                if guard is not None:\n                    guard.require_unshadowed()\n                    guard.require_schema()\n                    guard.require_neutral()\n                with views.bridge.lock:\n                    if views.host.db.in_transaction or views.bridge.db.in_transaction:\n                        raise RequestStorageError(REQUEST_LAYOUT_UNAVAILABLE)\n                    active = store._split_request_writer\n                    if active is None:\n                        active = store._split_request_writer = threading.local()\n                    operations = OwnerOperations(views.bridge.db)\n                    try:\n                        operations.begin_transaction(True)\n                        active.active = True\n                        yield None\n                        operations.commit_transaction()\n                    except BaseException:\n                        operations.rollback_transaction()\n                        raise\n                    finally:\n                        active.active = False\n            return\n        with store.lock:\n            runtime = store._native_owner_runtime\n            if runtime is not None:\n                with runtime.ledger.ordinary_writer() as proof:\n                    yield proof\n            else:\n                with peer_bridge.transaction(store.db):\n                    guard = store._attachment_guard\n                    if guard is not None:\n                        guard.require_schema()\n                        guard.require_neutral()\n                    yield None\n    except OwnerGuardError as error:\n        raise RequestStorageError(str(error)) from None", 'MessagingStore._save': "def _save(self, row, *, commit=True, ordinary_proof=None, observations=(), hold_observed=False, admission=None):\n    if not commit and self._storage_views.mode == 'split':\n        if not getattr(self._split_request_writer, 'active', False) or admission is not None:\n            raise SplitNotReady()\n        try:\n            result = self._split_requests.write_in(row, observations=observations, hold_observed=hold_observed)\n        except SplitNotReady:\n            raise RequestStorageError(REQUEST_LAYOUT_UNAVAILABLE) from None\n        if result != 'saved':\n            raise RequestStorageError(REQUEST_LAYOUT_UNAVAILABLE)\n        self._count_split_result(result)\n        return result\n    if self._storage_views.mode == 'split':\n        try:\n            if admission is not None:\n                raise SplitNotReady()\n            result = self._split_requests.save(row, observations=observations, hold_observed=hold_observed)\n            self._count_split_result(result)\n            if result == 'saved':\n                self._history_outcome(row)\n            return result\n        except SplitNotReady:\n            raise self._split_unavailable() from None\n    runtime = self._native_owner_runtime\n    progress = {'observations': observations} if observations else {}\n    if hold_observed:\n        progress['hold_observed'] = True\n    if commit and runtime is not None and (not self.db.in_transaction):\n        with ExitStack() as held:\n            with runtime.ledger.ordinary_writer() as proof:\n                if admission is not None:\n                    held.enter_context(admission())\n                self._write_request(row, proof, **progress)\n        self._history_outcome(row)\n        return\n    try:\n        with ExitStack() as held:\n            if admission is not None:\n                held.enter_context(admission())\n            self._write_request(row, ordinary_proof, **progress)\n            if commit:\n                self.db.commit()\n        if commit:\n            self._history_outcome(row)\n    except BaseException:\n        self.db.rollback()\n        raise"}
SPLIT_WRITER_PRIVATE_STATE_SITES = {('src/officer_messaging.py', '_Requests.writer', 'Store', 'store._split_request_writer'), ('src/officer_messaging.py', 'MessagingStore._save', 'Load', 'self._split_request_writer'), ('src/officer_messaging.py', 'MessagingStore.__init__', 'Store', 'self._split_request_writer'), ('src/officer_messaging.py', '_Requests.writer', 'Load', 'store._split_request_writer')}

def split_writer_preparation_failures(trees):
    path = 'src/officer_messaging.py'
    tree = trees.get(path)
    if tree is None: return []
    scopes = source_functions(tree)
    failures = []
    for owner, original in SPLIT_WRITER_PREPARATION_SHAPES.items():
        node = scopes.get(owner)
        if node is None or ast.dump(node) != ast.dump(ast.parse(original).body[0]):
            failures.append((owner, 'exact preparing writer/participant scope changed'))
    sites = []
    def visit(node, path, owner=''):
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            owner = (owner + '.' if owner else '') + node.name
        if isinstance(node, ast.Attribute) and node.attr == '_split_request_writer':
            sites.append((path, owner, type(node.ctx).__name__, ast.unparse(node)))
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                and node.func.id in ('getattr','hasattr','setattr','delattr') and len(node.args) > 1
                and isinstance(node.args[1], ast.Constant) and node.args[1].value == '_split_request_writer'):
            failures.append((path, owner, 'private writer marker obtained reflectively'))
        for child in ast.iter_child_nodes(node): visit(child, path, owner)
    for filename, parsed in trees.items(): visit(parsed, filename)
    if len(sites) != 4 or set(sites) != SPLIT_WRITER_PRIVATE_STATE_SITES:
        failures.append(('private writer marker', 'exact host field reader/writer set changed'))
    return failures


def split_retention_failures(trees):
    import hashlib
    path = 'src/officer_messaging.py'
    tree = trees.get(path)
    if tree is None: return []
    functions = source_functions(tree)
    failures = []
    def pin(nodes):
        def freeze(node):
            if isinstance(node, ast.AST):
                # Preserve common fields, including empty lists. Normalize
                # only absent-on-3.9 empty type parameters and the eager
                # import is_lazy=0 metadata added in Python3.15. Active lazy
                # imports and unknown fields remain part of the source pin.
                return type(node).__name__, tuple(
                    (field, freeze(item)) for field, item in ast.iter_fields(node)
                    if not (field == 'type_params' and item == [])
                    and not (isinstance(node, (ast.Import, ast.ImportFrom))
                             and field == 'is_lazy' and item == 0))
            if isinstance(node, list): return tuple(freeze(item) for item in node)
            return node
        return hashlib.sha256(repr(tuple(freeze(node) for node in nodes)).encode()).hexdigest()
    routed = functions.get('MessagingStore._prune')
    wanted = ast.parse(SPLIT_RETENTION_ROUTE).body[0]
    if (routed is None or not routed.body or ast.dump(routed.body[0]) != ast.dump(wanted)
            or pin(routed.body[1:]) != SPLIT_RETENTION_SHARED_PRUNE_PIN):
        failures.append(('MessagingStore._prune', 'split entrance or exact shared-only remainder changed'))
    for owner, expected in SPLIT_RETENTION_BODY_PINS.items():
        node = functions.get(owner)
        if node is None or pin(node.body) != expected:
            failures.append((owner, 'retention authority, safeguard or captured-fact flow changed'))
    for callee, expected in {
        '_prune_split': Counter({'MessagingStore._prune': 1}),
        '_prune_split_host': Counter({'MessagingStore._prune_split': 1}),
        '_prune_rows': Counter({'MessagingStore._prune': 2}),
        '_hold_pruned_codex': Counter({'MessagingStore._prune_rows': 1}),
    }.items():
        found = Counter()
        for owner, node in functions.items():
            for part in ast.walk(node):
                # Nested cleanup belongs only to its exact own scope.
                if isinstance(part, ast.Call) and isinstance(part.func, ast.Attribute) and part.func.attr == callee:
                    found[owner] += 1
        if found != expected:
            failures.append((callee, 'retention helper parent set changed'))
    return failures


class OutsideScannerTests(unittest.TestCase):
    def sites(self, source, path='src/fictional.py'):
        return scan(ast.parse(source), path, frozenset({'requests', 'peer_execution', 'claude_mod_enrollments'}))

    def test_attribute_store_augmented_store_and_delete_are_independent_sites(self):
        cases = (
            ('MESSAGING.mods.attachment_mount = None', 'claude.attachment_mount'),
            ('MESSAGING.peers.count += 1', 'peer.count'),
            ('del MESSAGING.shared.directory', 'shared.directory'),
        )
        for statement, endpoint in cases:
            with self.subTest(statement=statement):
                rows = self.sites('def planted():\n    ' + statement + '\n')
                key = ('src/fictional.py', 'planted', 'appearance', endpoint, 1)
                self.assertEqual([site for site, _ in rows], [key])
                self.assertEqual(inventory_failures(rows, {}), [(key, 'unlisted')])

    def test_attribute_targets_follow_receiver_aliases_instead_of_the_assigned_value(self):
        source = ('def assign(delivery):\n    delivery.attachment_mount = None\n'
                  'def extra(store):\n    view = store.mods\n    view.attachment_mount = None\n'
                  '    getattr(store, "shared").directory += 1\n    del view.attachment_mount\n'
                  '    assign(store.mods)\n')
        rows = self.sites(source)
        self.assertEqual(Counter((key[1], key[3]) for key, _ in rows if key[2] == 'appearance'),
                         {('assign', 'claude.attachment_mount'): 1,
                          ('extra', 'claude.attachment_mount'): 2,
                          ('extra', 'shared.directory'): 1})

    def test_host_attribute_targets_are_not_bridge_value_writes(self):
        rows = self.sites('def extra(store):\n    store.note = None\n    store.count += 1\n    del store.note\n')
        self.assertEqual(rows, ())

    def test_bridge_values_carried_in_containers_are_explicit_appearance_sites(self):
        source = ('def extra(store):\n    alias = store.mods\n    box = {"m": alias}\n'
                  '    box["m"].maintain()\n    helper([store.mods])\n'
                  '    box["later"] = getattr(store, "mods")\n    return (store.peers,)\n')
        rows = self.sites(source)
        self.assertEqual(Counter(key[3] for key, _ in rows if key[2] == 'appearance'),
                         {'claude.<object>': 3, 'peer.<object>': 1})
        self.assertTrue(any(reason == 'unlisted' for _, reason in inventory_failures(rows, {})))

    def test_receiver_argument_and_simple_alias_uses_need_no_extra_appearance(self):
        source = ('def extra(store):\n    alias = store.mods\n    helper(alias)\n    alias.maintain()\n'
                  '    first, second = (store.mods, store.peers)\n    helper(first)\n    second.rpc(body)\n')
        rows = self.sites(source)
        self.assertFalse(any(key[2] == 'appearance' for key, _ in rows))
        self.assertIn(('extra', 'argument', 'claude.<object>'), [key[1:4] for key, _ in rows])
        self.assertIn(('extra', 'call', 'claude.maintain'), [key[1:4] for key, _ in rows])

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

    def test_bridge_arguments_and_named_receiving_parameters_are_both_sites(self):
        source = ('def helper(delivery):\n    return delivery.maintain()\n'
                  'def outer(store):\n    helper(store.mods)\n    helper(delivery=store.mods)\n')
        rows = self.sites(source)
        self.assertIn(('helper', 'call', 'claude.maintain'), [key[1:4] for key, _ in rows])
        self.assertEqual(sum(key[1:4] == ('outer', 'argument', 'claude.<object>') for key, _ in rows), 2)
        module = self.sites('def helper(delivery):\n    delivery.maintain()\nhelper(store.mods)\n')
        self.assertIn(('helper', 'call', 'claude.maintain'), [key[1:4] for key, _ in module])
        trees = (('src/helper.py', ast.parse('def receive(delivery):\n    delivery.maintain()\n')),
                 ('src/caller.py', ast.parse('from helper import receive as invoke\ndef outer(store):\n    invoke(store.mods)\n')))
        bindings = argument_bindings(trees, tuple(sorted(MODULES.items())))
        receiver = scan(trees[0][1], trees[0][0], frozenset(), bindings=bindings)
        self.assertIn(('receive', 'call', 'claude.maintain'), [key[1:4] for key, _ in receiver])

    def test_returned_plain_data_and_its_alias_are_not_bridge_handoffs(self):
        source = ('import peer_bridge\ndef helper(value):\n    return value.get("name")\n'
                  'def outer(store):\n    credential = peer_bridge.service_credential(store.db)\n'
                  '    alias = credential\n    helper(alias)\n')
        rows = self.sites(source)
        self.assertIn(('outer', 'call', 'peer.service_credential'), [key[1:4] for key, _ in rows])
        self.assertFalse(any(key[2] == 'argument' for key, _ in rows))
        self.assertFalse(any(key[1] == 'helper' for key, _ in rows))
        constants = self.sites('import peer_bridge\ndef outer():\n    helper(peer_bridge.DB_TIMEOUT)\n')
        self.assertFalse(any(key[2] == 'argument' for key, _ in constants))
        proxy = self.sites('from officer_messaging import BridgeHost\n'
                           'def helper(delivery):\n    delivery.requests.rows()\n'
                           'def outer(store):\n    proxy = BridgeHost(store)\n    helper(proxy)\n')
        self.assertIn(('outer', 'argument', 'bridge_host.<object>'), [key[1:4] for key, _ in proxy])
        self.assertIn(('helper', 'call', 'bridge_host.requests.rows'), [key[1:4] for key, _ in proxy])
        host = self.sites('from officer_messaging import MessagingStore\n'
                          'def helper(delivery):\n    delivery.maintain()\n'
                          'def outer():\n    store = MessagingStore("fictional")\n    helper(store.mods)\n')
        self.assertIn(('outer', 'argument', 'claude.<object>'), [key[1:4] for key, _ in host])
        self.assertIn(('helper', 'call', 'claude.maintain'), [key[1:4] for key, _ in host])
        getter = self.sites('def helper(delivery):\n    delivery.maintain()\n'
                            'def outer(store):\n    helper(getattr(store, "mods"))\n    helper(hasattr(store, "mods"))\n')
        self.assertEqual(sum(key[2:4] == ('argument', 'claude.<object>') for key, _ in getter), 1)
        constructed = self.sites('from duplum.delivery_records import DeliveryRecords\n'
                                 'def helper(delivery):\n    delivery.get_request(ident)\n'
                                 'def outer(db):\n    helper(DeliveryRecords(db))\n')
        self.assertIn(('outer', 'argument', 'records.DeliveryRecords()'), [key[1:4] for key, _ in constructed])
        self.assertIn(('helper', 'call', 'records.get_request'), [key[1:4] for key, _ in constructed])

    def test_service_attributes_from_later_methods_do_not_disappear(self):
        source = ('class Adapter:\n    def bind(self, store):\n        self.delivery = store.mods\n'
                  '    def extra(self):\n        self.delivery.maintain()\n')
        self.assertIn(('Adapter.extra', 'call', 'claude.maintain'), [key[1:4] for key, _ in self.sites(source)])
        native = ('from attachments_native_namespace import NativeNamespaceFence\n'
                  'class Adapter:\n    def bind(self, root):\n        self.namespace = NativeNamespaceFence(root)\n'
                  '    def extra(self):\n        self.namespace.admission(db, ident)\n')
        self.assertFalse(any(key[3].startswith('namespace.') for key, _ in self.sites(native)))
        rebound = native.replace('    def extra(self):',
                                 '    def rebind(self, store):\n        self.namespace = store.mods\n    def extra(self):')
        self.assertIn(('Adapter.extra', 'call', 'claude.admission'), [key[1:4] for key, _ in self.sites(rebound)])

    def test_every_script_statement_and_finite_sql_format_is_seen(self):
        source = ('def extra(db):\n'
                  '    db.executescript("BEGIN; DELETE FROM peer_execution; SELECT data FROM requests; COMMIT;")\n'
                  '    db.execute("SELECT * FROM %s" % "peer_execution")\n'
                  '    db.execute("SELECT * FROM {}".format("requests"))\n')
        rows = self.sites(source)
        self.assertEqual(Counter(key[3] for key, _ in rows if key[2] == 'sql'),
                         {'peer_execution': 2, 'requests': 2})
        self.assertEqual(sql_statements("SELECT ';'; DELETE FROM requests;"),
                         ("SELECT ';'", ' DELETE FROM requests', ''))

    def test_canonical_package_modules_come_from_files_including_new_modules(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            package = root / 'duplum/src/duplum'
            package.mkdir(parents=True)
            (package / '__init__.py').write_text('', encoding='utf-8')
            before = package_modules(root)
            (package / 'fictional_cleanup.py').write_text('def purge(db):\n    pass\n', encoding='utf-8')
            after = package_modules(root)
            self.assertNotIn('duplum.fictional_cleanup', dict(before))
            self.assertEqual(dict(after)['duplum.fictional_cleanup'], 'package.fictional_cleanup')
            tree = ast.parse('from duplum import fictional_cleanup as cleanup\ndef extra(db):\n    cleanup.purge(db)\n')
            rows = scan(tree, 'src/fictional.py', frozenset(), modules=after)
            self.assertIn(('extra', 'call', 'package.fictional_cleanup.purge'), [key[1:4] for key, _ in rows])

    def test_receiver_variant_bound_refuses_instead_of_discarding_a_binding(self):
        names = ','.join('p'+str(index) for index in range(8))
        source = 'def helper('+names+'):\n    p0.maintain()\n'
        source += 'helper('+','.join(['store.mods']*8)+')\n'
        source += 'helper('+','.join(['store.shared']*8)+')\n'
        with self.assertRaisesRegex(ValueError, 'finite bound'):
            argument_bindings((('src/fictional.py', ast.parse(source)),), tuple(sorted(MODULES.items())))

    def test_receiver_fixed_point_refuses_before_an_unbounded_analysis(self):
        functions = []
        for index in reversed(range(20)):
            action = 'delivery.maintain()' if index == 19 else 'f'+str(index+1)+'(delivery)'
            functions.append('def f'+str(index)+'(delivery):\n    '+action+'\n')
        source = ''.join(functions)+'f0(store.mods)\n'
        with self.assertRaisesRegex(ValueError, 'did not converge'):
            argument_bindings((('src/fictional.py', ast.parse(source)),), tuple(sorted(MODULES.items())))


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

# Optional C2a tables are never in the live map or host census.
DORMANT_RELAY_TABLES = frozenset({
    'claude_attachment_offers', 'claude_attachment_asks', 'claude_attachment_holds',
    'claude_attachment_receipts', 'claude_attachment_retired_starts',
})
OUTSIDE_PARENTS = {
    ('src/motet_stage.py', 'StageRoute._authenticate', 'call', 'package.service_owner._matches', 1):
        ('one-side', 'Dormant D1.2 stage route (motet_stage): a pure signing, digest or comparison helper over request bytes; no SQL, lock, records file or delivery transaction.'),
    ('src/motet_stage.py', 'StageRoute._authenticate', 'call', 'peer.digest', 1):
        ('one-side', 'Dormant D1.2 stage route (motet_stage): a pure signing, digest or comparison helper over request bytes; no SQL, lock, records file or delivery transaction.'),
    ('src/motet_stage.py', 'StageRoute.credential', 'call', 'package.service_owner.owner_credential', 1):
        ('one-side', 'Dormant D1.2 stage route (motet_stage): reads the owner credential file through its own private folder hold, without create; no records file, SQL or delivery transaction.'),
    ('src/motet_stage.py', 'StageRoute._handle', 'call', 'package.service_owner._decode', 1):
        ('one-side', 'Dormant D1.2 stage route (motet_stage): pure strict JSON parsing of a request body; no SQL, lock, records file or delivery transaction.'),
    ('src/motet_stage.py', 'StageRoute._handle', 'call', 'package.service_owner._decode', 2):
        ('one-side', 'Dormant D1.2 stage route (motet_stage): pure strict JSON parsing of a request body; no SQL, lock, records file or delivery transaction.'),
    ('src/motet_stage.py', 'StageRoute._handle', 'call', 'peer.HEX.fullmatch', 1):
        ('one-side', 'Dormant D1.2 stage route (motet_stage): a pure signing, digest or comparison helper over request bytes; no SQL, lock, records file or delivery transaction.'),
    ('src/motet_stage.py', 'StageRoute._handle', 'call', 'peer.digest', 1):
        ('one-side', 'Dormant D1.2 stage route (motet_stage): a pure signing, digest or comparison helper over request bytes; no SQL, lock, records file or delivery transaction.'),
    ('src/motet_stage.py', 'signed', 'call', 'peer.mac', 1):
        ('one-side', 'Dormant D1.2 stage route (motet_stage): a pure signing, digest or comparison helper over request bytes; no SQL, lock, records file or delivery transaction.'),
    ('src/server.py', 'stage_readiness', 'argument', 'shared.<object>', 1):
        ('one-side', 'Dormant D1.2 stage read (stage_readiness): reads the published readiness cache value only, as configure_shared_directory publishes it; no delivery transaction or H callback.'),
    ('src/server.py', 'stage_readiness', 'argument', 'shared.readiness_snapshot', 1):
        ('one-side', 'Dormant D1.2 stage read (stage_readiness): reads the published readiness cache value only, as configure_shared_directory publishes it; no delivery transaction or H callback.'),
    ('src/server.py', 'stage_readiness', 'call', 'shared.readiness_snapshot.get', 1):
        ('one-side', 'Dormant D1.2 stage read (stage_readiness): reads the published readiness cache value only, as configure_shared_directory publishes it; no delivery transaction or H callback.'),
    ('src/officer_owner_admission.py', 'HostAdmissions._bound_identity', 'call', 'package.owner_receipts._receipt_key', 1):
        ('one-side', 'Pure fixed error construction or value at this site; no SQL, lock, callback or compensation. The enclosing host transaction/ingress is not qualified by this value and remains dormant.'),
    ('src/officer_owner_admission.py', 'HostAdmissions.settle', 'call', 'package.owner_receipts.validate_receipt', 1):
        ('one-side', 'Pure fixed error construction or value at this site; no SQL, lock, callback or compensation. The enclosing host transaction/ingress is not qualified by this value and remains dormant.'),
    ('src/officer_owner_admission.py', 'project_receipt', 'call', 'package.owner_receipts.validate_receipt', 1):
        ('one-side', 'Pure fixed error construction or value at this site; no SQL, lock, callback or compensation. The enclosing host transaction/ingress is not qualified by this value and remains dormant.'),
    ('src/officer_owner_admission.py', 'HostAdmissions.admission_record', 'appearance', 'owner_protocol.ProtocolError()', 1):
        ('one-side', 'Pure fixed transaction-refusal error value at the dormant record boundary; no SQL, scope or compensation. The actual receipt lookup remains separately inventoried and unselected by daily ingress.'),
    ('src/officer_owner_admission.py', 'HostAdmissions.admission_record', 'call', 'owner_client.record', 1):
        ('open: 5a', "Dormant admission_record forwards the unchanged receipt-body lookup once, under settlement's existing H-then-D region and before its host writer. No ordinary ingress, independent persistence or mirror/public wiring is selected; those remain 5b/5c/5d."),
    ('src/officer_owner_admission.py', 'HostAdmissions.admission_record', 'call', 'owner_protocol.ProtocolError', 1):
        ('one-side', 'Pure fixed transaction-refusal error value at the dormant record boundary; no SQL, scope or compensation. The actual receipt lookup remains separately inventoried and unselected by daily ingress.'),
    ('src/officer_owner_admission.py', 'HostAdmissions._bound_identity', 'appearance', 'owner_protocol.ProtocolError()', 1):
        ('one-side', 'Pure fixed error construction or value at this site; no SQL, lock, callback or compensation. The enclosing host transaction/ingress is not qualified by this value and remains dormant.'),
    ('src/officer_owner_admission.py', 'HostAdmissions._bound_identity', 'appearance', 'owner_protocol.ProtocolError()', 2):
        ('one-side', 'Pure fixed error construction or value at this site; no SQL, lock, callback or compensation. The enclosing host transaction/ingress is not qualified by this value and remains dormant.'),
    ('src/officer_owner_admission.py', 'HostAdmissions._bound_identity', 'appearance', 'owner_protocol.ProtocolError()', 3):
        ('one-side', 'Pure fixed error construction or value at this site; no SQL, lock, callback or compensation. The enclosing host transaction/ingress is not qualified by this value and remains dormant.'),
    ('src/officer_owner_admission.py', 'HostAdmissions._bound_identity', 'call', 'owner_protocol.Identity.load', 1):
        ('one-side', 'Pure immutable identity validation from retained metadata only; no SQL or bridge attempt. Physical persistence remains 5b and ordinary ingress/recovery selection remains 5c.'),
    ('src/officer_owner_admission.py', 'HostAdmissions._bound_identity', 'call', 'owner_protocol.ProtocolError', 1):
        ('one-side', 'Pure fixed error construction or value at this site; no SQL, lock, callback or compensation. The enclosing host transaction/ingress is not qualified by this value and remains dormant.'),
    ('src/officer_owner_admission.py', 'HostAdmissions._bound_identity', 'call', 'owner_protocol.ProtocolError', 2):
        ('one-side', 'Pure fixed error construction or value at this site; no SQL, lock, callback or compensation. The enclosing host transaction/ingress is not qualified by this value and remains dormant.'),
    ('src/officer_owner_admission.py', 'HostAdmissions._bound_identity', 'call', 'owner_protocol.ProtocolError', 3):
        ('one-side', 'Pure fixed error construction or value at this site; no SQL, lock, callback or compensation. The enclosing host transaction/ingress is not qualified by this value and remains dormant.'),
    ('src/officer_owner_admission.py', 'HostAdmissions._receipt_phase', 'appearance', 'owner_protocol.ProtocolError()', 1):
        ('one-side', 'Pure fixed error construction or value at this site; no SQL, lock, callback or compensation. The enclosing host transaction/ingress is not qualified by this value and remains dormant.'),
    ('src/officer_owner_admission.py', 'HostAdmissions._receipt_phase', 'call', 'owner_protocol.ProtocolError', 1):
        ('one-side', 'Pure fixed error construction or value at this site; no SQL, lock, callback or compensation. The enclosing host transaction/ingress is not qualified by this value and remains dormant.'),
    ('src/officer_owner_admission.py', 'HostAdmissions.settle', 'appearance', 'owner_protocol.ProtocolError()', 5):
        ('one-side', 'Pure fixed error construction or value at this site; no SQL, lock, callback or compensation. The enclosing host transaction/ingress is not qualified by this value and remains dormant.'),
    ('src/officer_owner_admission.py', 'HostAdmissions.settle', 'appearance', 'owner_protocol.ProtocolError()', 6):
        ('one-side', 'Pure fixed error construction or value at this site; no SQL, lock, callback or compensation. The enclosing host transaction/ingress is not qualified by this value and remains dormant.'),
    ('src/officer_owner_admission.py', 'HostAdmissions.settle', 'call', 'owner_protocol.ProtocolError', 5):
        ('one-side', 'Pure fixed error construction or value at this site; no SQL, lock, callback or compensation. The enclosing host transaction/ingress is not qualified by this value and remains dormant.'),
    ('src/officer_owner_admission.py', 'HostAdmissions.settle', 'call', 'owner_protocol.ProtocolError', 6):
        ('one-side', 'Pure fixed error construction or value at this site; no SQL, lock, callback or compensation. The enclosing host transaction/ingress is not qualified by this value and remains dormant.'),
    ('src/officer_owner_admission.py', 'project_receipt', 'appearance', 'owner_protocol.ProtocolError()', 1):
        ('one-side', 'Pure fixed error construction or value at this site; no SQL, lock, callback or compensation. The enclosing host transaction/ingress is not qualified by this value and remains dormant.'),
    ('src/officer_owner_admission.py', 'project_receipt', 'call', 'owner_protocol.ProtocolError', 1):
        ('one-side', 'Pure fixed error construction or value at this site; no SQL, lock, callback or compensation. The enclosing host transaction/ingress is not qualified by this value and remains dormant.'),
    ('src/officer_messaging.py', 'MessagingStore._ordinary_row', 'argument', 'bridge_host.<object>', 1):
        ('closed: 5b2', 'Split routing and owned D persistence are qualified in 5b2; this exact shared-mode site remains byte-for-byte on its original path.'),
    ('src/peer_admin_host.py', 'open_waiting', 'argument', 'bridge_host.<object>', 1):
        ('ordered: 4d1', 'Open binds the lifetime endpoint once inside its original H-then-D scope and passes it to prepare, verify and record. The separate verifier retains H explicitly; physical persistence remains 5b.'),
    ('src/peer_admin_host.py', 'open_waiting', 'argument', 'bridge_host.<object>', 2):
        ('ordered: 4d1', 'Open binds the lifetime endpoint once inside its original H-then-D scope and passes it to prepare, verify and record. The separate verifier retains H explicitly; physical persistence remains 5b.'),
    ('src/peer_admin_host.py', 'open_waiting', 'argument', 'bridge_host.<object>', 3):
        ('ordered: 4d1', 'Open binds the lifetime endpoint once inside its original H-then-D scope and passes it to prepare, verify and record. The separate verifier retains H explicitly; physical persistence remains 5b.'),
    ('src/peer_admin_host.py', 'open_waiting.verifier', 'call', 'owner._caught_up', 1):
        ('ordered: 4d1', 'The finite local native verifier forwards dynamically to the H-owned facade under the unchanged Open scope. Only the three core operations receive the endpoint; native authority remains H-owned and binding stays build 8.'),
    ('src/officer_messaging.py', 'MessagingStore._reconcile_fulfillments', 'argument', 'bridge_host.<object>', 1):
        ('ordered: 4d3', 'The exact worker/wake component and caller ancestry remain ordered; 5a1 routes this read through the lifetime endpoint only. Physical persistence remains 5b.'),
    ('src/officer_messaging.py', 'MessagingStore._rows', 'argument', 'bridge_host.<object>', 1):
        ('closed: 5b2', 'Split routing and owned D persistence are qualified in 5b2; this exact shared-mode site remains byte-for-byte on its original path.'),
    ('src/officer_wake.py', '_candidate', 'argument', 'bridge_host.<object>', 1):
        ('ordered: 4d3', 'The exact worker/wake component and caller ancestry remain ordered; 5a1 routes this read through the lifetime endpoint only. Physical persistence remains 5b.'),
    ('src/peer_admin_host.py', 'handle_http', 'argument', 'bridge_host.<object>', 1):
        ('ordered: 4d1', 'This exact 5a1 local core argument uses the lifetime restricted endpoint; component ordering stays pinned. Open now uses that same endpoint; its native verifier explicitly retains H and persistence remains 5b.'),
    ('src/peer_admin_host.py', 'held', 'argument', 'bridge_host.<object>', 1):
        ('ordered: 4d1', 'This exact 5a1 local core argument uses the lifetime restricted endpoint; component ordering stays pinned. Open now uses that same endpoint; its native verifier explicitly retains H and persistence remains 5b.'),
    ('src/peer_admin_host.py', 'protected_record', 'argument', 'bridge_host.<object>', 1):
        ('ordered: 4c2', 'Dormant passive protected-content read through the lifetime endpoint and the existing record H-first entrance only; no receipt, admission transaction or physical persistence is activated.'),
    ('src/peer_admin_host.py', 'protected_record', 'call', 'owner.record', 1):
        ('ordered: 4c2', 'Dormant passive protected-content read through the lifetime endpoint and the existing record H-first entrance only; no receipt, admission transaction or physical persistence is activated.'),
    ('src/peer_admin_host.py', 'release_overdue', 'argument', 'bridge_host.<object>', 1):
        ('ordered: 4d1', 'This exact 5a1 local core argument uses the lifetime restricted endpoint; component ordering stays pinned. Open now uses that same endpoint; its native verifier explicitly retains H and persistence remains 5b.'),
    ('src/peer_admin_host.py', 'waiting', 'argument', 'bridge_host.<object>', 1):
        ('ordered: 4d1', 'This exact 5a1 local core argument uses the lifetime restricted endpoint; component ordering stays pinned. Open now uses that same endpoint; its native verifier explicitly retains H and persistence remains 5b.'),
    ('src/officer_messaging.py', 'MessagingStore.__init__', 'appearance', 'antigravity.shared', 1):
        ('one-side', 'Assign the already constructed shared adapter reference only; no lock or SQL. Native namespace rebinding remains build 8 after builds 6 and 7, before activation in build 9.'),
    ('src/officer_messaging.py', 'MessagingStore._release_scanned_at', 'appearance', 'owner.scanned_at', 2):
        ('one-side', 'Write the process-local owner release clock scalar only; no delivery record, lock or SQL.'),
    ('src/officer_messaging.py', 'MessagingStore.antigravity', 'appearance', 'shared.antigravity', 1):
        ('one-side', 'Replace the process-local adapter reference only; no lock or SQL. Native namespace rebinding remains build 8 after builds 6 and 7, before activation in build 9.'),
    ('src/officer_messaging.py', 'MessagingStore.codex_app_running', 'appearance', 'codex.app_running', 2):
        ('one-side', 'Set or remove the process-local app-running callback only; no delivery record, lock or SQL.'),
    ('src/officer_messaging.py', 'MessagingStore.codex_app_running', 'appearance', 'codex.app_running', 3):
        ('one-side', 'Set or remove the process-local app-running callback only; no delivery record, lock or SQL.'),
    ('src/officer_messaging.py', 'MessagingStore.codex_available', 'appearance', 'codex.available', 2):
        ('one-side', 'Set or remove the process-local availability override only; no delivery record, lock or SQL.'),
    ('src/officer_messaging.py', 'MessagingStore.codex_available', 'appearance', 'codex.available', 3):
        ('one-side', 'Set or remove the process-local availability override only; no delivery record, lock or SQL.'),
    ('src/server.py', 'configure_shared_directory', 'appearance', 'shared.directory_factory', 1):
        ('one-side', 'Install the process-local directory factory callback only; its later calls are separately inventoried and this assignment takes no delivery lock or SQL.'),
    ('src/server.py', 'configure_shared_directory', 'appearance', 'shared.readiness_snapshot', 2):
        ('one-side', 'Publish the process-local readiness cache dictionary only; its later refresh reads are separately inventoried and this assignment takes no delivery lock or SQL.'),
    ('src/server.py', 'configure_shared_directory.factory', 'appearance', 'shared.readiness_thread', 1):
        ('one-side', 'Publish the process-local readiness worker reference only; its later refresh reads are separately inventoried and this assignment takes no delivery lock or SQL.'),
    ('src/server.py', 'start_messaging', 'appearance', 'codex.app_running', 1):
        ('one-side', 'Bind the process-local app-running callback before the worker starts; no delivery record, lock or SQL.'),
    ('src/attachments_native_composition.py', 'NativeAttachmentComposition.bind_claude', 'appearance', 'claude.attachment_mount', 1):
        ('one-side', 'The setter forwards only to the declared H attachment mount service; no lock or SQL. Native namespace rebinding remains build 8.'),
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
    ('src/attachments_owner_guards.py', 'drop_shared_request_namespace_guards', 'call', 'namespace.trigger_definitions', 1):
        ('one-side', 'Dormant move checks canonical declaration text before dropping the two H request namespace triggers.'),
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
        ('open: 5c', 'Split ingress, capacity or ID-absence path refuses until 5c supplies admission, settlement and namespace authority; shared mode is unchanged.'),
    ('src/managed_claude_http.py', 'handle_http', 'sql', 'requests', 2):
        ('open: 5c', 'Split ingress, capacity or ID-absence path refuses until 5c supplies admission, settlement and namespace authority; shared mode is unchanged.'),
    ('src/managed_claude_http.py', 'handle_http', 'sql_definition', 'requests', 1):
        ('open: 5c', 'Split ingress, capacity or ID-absence path refuses until 5c supplies admission, settlement and namespace authority; shared mode is unchanged.'),
    ('src/managed_claude_http.py', 'handle_http', 'sql_definition', 'requests', 2):
        ('open: 5c', 'Split ingress, capacity or ID-absence path refuses until 5c supplies admission, settlement and namespace authority; shared mode is unchanged.'),
    # src/officer_actions.py
    ('src/officer_actions.py', 'Session._execute', 'relay', 'MessagingStore.owner_action', 1):
        ('open: 5a', 'Owner UI/server relay retains the existing full-host route; U2/U4 components are ordered, owner-client wiring remains 5a.'),
    ('src/officer_actions.py', 'Session._execute_many', 'relay', 'MessagingStore.owner_action', 1):
        ('open: 5a', 'Owner UI/server relay retains the existing full-host route; U2/U4 components are ordered, owner-client wiring remains 5a.'),
    ('src/officer_actions.py', 'receipts', 'relay', 'MessagingStore.snapshot', 1):
        ('open: 5a', 'Owner UI/server relay retains the existing full-host route; U2/U4 components are ordered, owner-client wiring remains 5a.'),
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
        ('open: 5c', 'Split ingress, capacity or ID-absence path refuses until 5c supplies admission, settlement and namespace authority; shared mode is unchanged.'),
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
        ('closed: 5b2', 'Split routing and owned D persistence are qualified in 5b2; this exact shared-mode site remains byte-for-byte on its original path.'),
    ('src/officer_messaging.py', 'MessagingStore._existing_submission', 'sql', 'requests', 1):
        ('closed: 5b2', 'Split routing and owned D persistence are qualified in 5b2; this exact shared-mode site remains byte-for-byte on its original path.'),
    ('src/officer_messaging.py', 'MessagingStore._existing_submission', 'sql', 'requests', 2):
        ('closed: 5b2', 'Split routing and owned D persistence are qualified in 5b2; this exact shared-mode site remains byte-for-byte on its original path.'),
    ('src/officer_messaging.py', 'MessagingStore._hold_pruned_codex', 'call', 'codex.valid_uuid', 1):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore._hold_pruned_codex', 'call', 'codex.valid_uuid', 2):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore._hold_pruned_codex', 'call', 'lifecycle.begin_hold_episode', 1):
        ('closed: 5b3', 'Shared-only retention is exact behind the explicit split route; split D retention and H-only sweep have separate owned commits and finite checked parents.'),
    ('src/officer_messaging.py', 'MessagingStore._hold_pruned_codex', 'call', 'lifecycle.exact_admission', 1):
        ('closed: 5b3', 'Shared-only retention is exact behind the explicit split route; split D retention and H-only sweep have separate owned commits and finite checked parents.'),
    ('src/officer_messaging.py', 'MessagingStore._hold_pruned_codex', 'reference', 'lifecycle.CODEX_RETENTION_HOLD', 1):
        ('one-side', 'Scalar constant or error-type reference; no service entrance, SQL or store lock.'),
    ('src/officer_messaging.py', 'MessagingStore._hold_pruned_codex', 'sql', 'peer_execution', 1):
        ('closed: 5b3', 'Shared-only retention is exact behind the explicit split route; split D retention and H-only sweep have separate owned commits and finite checked parents.'),
    ('src/officer_messaging.py', 'MessagingStore._hold_pruned_codex', 'sql', 'peer_execution,requests', 1):
        ('closed: 5b3', 'Shared-only retention is exact behind the explicit split route; split D retention and H-only sweep have separate owned commits and finite checked parents.'),
    ('src/officer_messaging.py', 'MessagingStore._metadata', 'call', 'codex.MessagingError', 1):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore._ordinary_row', 'call', 'owner.peer_ids', 1):
        ('closed: 5b2', 'Split routing and owned D persistence are qualified in 5b2; this exact shared-mode site remains byte-for-byte on its original path.'),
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
        ('closed: 5b3', 'Shared-only retention is exact behind the explicit split route; split D retention and H-only sweep have separate owned commits and finite checked parents.'),
    ('src/officer_messaging.py', 'MessagingStore._prune', 'relay', 'MessagingStore._prune_rows', 2):
        ('closed: 5b3', 'Shared-only retention is exact behind the explicit split route; split D retention and H-only sweep have separate owned commits and finite checked parents.'),
    ('src/officer_messaging.py', 'MessagingStore._prune_rows', 'call', 'lifecycle.exact_admission', 1):
        ('closed: 5b3', 'Shared-only retention is exact behind the explicit split route; split D retention and H-only sweep have separate owned commits and finite checked parents.'),
    ('src/officer_messaging.py', 'MessagingStore._prune_rows', 'call', 'lifecycle.get', 1):
        ('closed: 5b3', 'Shared-only retention is exact behind the explicit split route; split D retention and H-only sweep have separate owned commits and finite checked parents.'),
    ('src/officer_messaging.py', 'MessagingStore._prune_rows', 'call', 'lifecycle.reconcile', 1):
        ('closed: 5b3', 'Shared-only retention is exact behind the explicit split route; split D retention and H-only sweep have separate owned commits and finite checked parents.'),
    ('src/officer_messaging.py', 'MessagingStore._prune_rows', 'call', 'lifecycle.reconcile', 2):
        ('closed: 5b3', 'Shared-only retention is exact behind the explicit split route; split D retention and H-only sweep have separate owned commits and finite checked parents.'),
    ('src/officer_messaging.py', 'MessagingStore._prune_rows', 'call', 'lifecycle.valid_payload', 1):
        ('closed: 5b3', 'Shared-only retention is exact behind the explicit split route; split D retention and H-only sweep have separate owned commits and finite checked parents.'),
    ('src/officer_messaging.py', 'MessagingStore._prune_rows', 'relay', 'MessagingStore._attachment_reserved', 1):
        ('closed: 5b3', 'Shared-only retention is exact behind the explicit split route; split D retention and H-only sweep have separate owned commits and finite checked parents.'),
    ('src/officer_messaging.py', 'MessagingStore._prune_rows', 'relay', 'MessagingStore._hold_pruned_codex', 1):
        ('closed: 5b3', 'Shared-only retention is exact behind the explicit split route; split D retention and H-only sweep have separate owned commits and finite checked parents.'),
    ('src/officer_messaging.py', 'MessagingStore._prune_rows', 'relay', 'MessagingStore._ordinary_row', 1):
        ('closed: 5b3', 'Shared-only retention is exact behind the explicit split route; split D retention and H-only sweep have separate owned commits and finite checked parents.'),
    ('src/officer_messaging.py', 'MessagingStore._prune_rows', 'relay', 'MessagingStore._ordinary_row', 2):
        ('closed: 5b3', 'Shared-only retention is exact behind the explicit split route; split D retention and H-only sweep have separate owned commits and finite checked parents.'),
    ('src/officer_messaging.py', 'MessagingStore._prune_rows', 'sql', 'requests', 1):
        ('closed: 5b3', 'Shared-only retention is exact behind the explicit split route; split D retention and H-only sweep have separate owned commits and finite checked parents.'),
    ('src/officer_messaging.py', 'MessagingStore._prune_rows', 'sql', 'requests', 2):
        ('closed: 5b3', 'Shared-only retention is exact behind the explicit split route; split D retention and H-only sweep have separate owned commits and finite checked parents.'),
    ('src/officer_messaging.py', 'MessagingStore._prune_rows', 'sql', 'requests,shared_bridge_requests', 1):
        ('closed: 5b3', 'Shared-only retention is exact behind the explicit split route; split D retention and H-only sweep have separate owned commits and finite checked parents.'),
    ('src/officer_messaging.py', 'MessagingStore._prune_rows', 'sql', 'shared_bridge_requests', 1):
        ('closed: 5b3', 'Shared-only retention is exact behind the explicit split route; split D retention and H-only sweep have separate owned commits and finite checked parents.'),
    ('src/officer_messaging.py', 'MessagingStore._public_request', 'relay', 'MessagingStore._attachment_reserved', 1):
        ('open: 5d', 'Host fulfilment projection remains H-owned and is qualified in 5d; no completed delivery-persistence claim is made.'),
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
        ('ordered: 4d3', 'Exact worker/wake/U1/U2/U4/U6 component entrance and finite caller topology are pinned; physical persistence remains 5b and full owner-client routing remains 5a.'),
    ('src/officer_messaging.py', 'MessagingStore._reconcile_fulfillments', 'reference', 'owner.ReadUnavailable', 1):
        ('one-side', 'Scalar constant or error-type reference; no service entrance, SQL or store lock.'),
    ('src/officer_messaging.py', 'MessagingStore._reconcile_fulfillments', 'relay', 'MessagingStore._rows', 1):
        ('ordered: 4d3', 'Exact worker/wake/U1/U2/U4/U6 component entrance and finite caller topology are pinned; physical persistence remains 5b and full owner-client routing remains 5a.'),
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
        ('closed: 5b2', 'Split routing and owned D persistence are qualified in 5b2; this exact shared-mode site remains byte-for-byte on its original path.'),
    ('src/officer_messaging.py', 'MessagingStore._rows', 'sql', 'requests', 1):
        ('closed: 5b2', 'Split routing and owned D persistence are qualified in 5b2; this exact shared-mode site remains byte-for-byte on its original path.'),
    ('src/officer_messaging.py', 'MessagingStore._run', 'reference', 'owner.ReadUnavailable', 1):
        ('one-side', 'Scalar constant or error-type reference; no service entrance, SQL or store lock.'),
    ('src/officer_messaging.py', 'MessagingStore._save', 'relay', 'MessagingStore._write_request', 1):
        ('closed: 5b2', 'Split routing and owned D persistence are qualified in 5b2; this exact shared-mode site remains byte-for-byte on its original path.'),
    ('src/officer_messaging.py', 'MessagingStore._save', 'relay', 'MessagingStore._write_request', 2):
        ('closed: 5b2', 'Split routing and owned D persistence are qualified in 5b2; this exact shared-mode site remains byte-for-byte on its original path.'),
    ('src/officer_messaging.py', 'MessagingStore._send', 'reference', 'claude.TRANSPORT', 1):
        ('one-side', 'Scalar constant or error-type reference; no service entrance, SQL or store lock.'),
    ('src/officer_messaging.py', 'MessagingStore._tail_key', 'call', 'codex.CodexDelivery._tail_key', 1):
        ('one-side', 'Pure validation/errors, host cache/control annotations or detached provider transport/discovery; no D-held host callback.'),
    ('src/officer_messaging.py', 'MessagingStore._target_log', 'call', 'codex.MessagingError', 1):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore._timestamp', 'call', 'codex.timestamp', 1):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore._unavailable_reason', 'call', 'owner.claude_setup_present', 1):
        ('ordered: 4d3', 'Exact worker/wake/U1/U2/U4/U6 component entrance and finite caller topology are pinned; physical persistence remains 5b and full owner-client routing remains 5a.'),
    ('src/officer_messaging.py', 'MessagingStore._withhold_codex_peer_end', 'call', 'codex.CodexDelivery._withhold_codex_peer_end', 1):
        ('one-side', 'Pure validation/errors, host cache/control annotations or detached provider transport/discovery; no D-held host callback.'),
    ('src/officer_messaging.py', 'MessagingStore._worker_current', 'relay', 'MessagingStore._attachment_reserved', 1):
        ('closed: 5b2', 'Split routing and owned D persistence are qualified in 5b2; this exact shared-mode site remains byte-for-byte on its original path.'),
    ('src/officer_messaging.py', 'MessagingStore._worker_current', 'sql', 'requests', 1):
        ('closed: 5b2', 'Split routing and owned D persistence are qualified in 5b2; this exact shared-mode site remains byte-for-byte on its original path.'),
    ('src/officer_messaging.py', 'MessagingStore._write_request', 'call', 'lifecycle.get', 1):
        ('closed: 5b2', 'Split routing and owned D persistence are qualified in 5b2; this exact shared-mode site remains byte-for-byte on its original path.'),
    ('src/officer_messaging.py', 'MessagingStore._write_request', 'call', 'lifecycle.project_terminal', 1):
        ('closed: 5b2', 'Split routing and owned D persistence are qualified in 5b2; this exact shared-mode site remains byte-for-byte on its original path.'),
    ('src/officer_messaging.py', 'MessagingStore._write_request', 'call', 'lifecycle.project_terminal', 2):
        ('closed: 5b2', 'Split routing and owned D persistence are qualified in 5b2; this exact shared-mode site remains byte-for-byte on its original path.'),
    ('src/officer_messaging.py', 'MessagingStore._write_request', 'call', 'lifecycle.reconcile', 1):
        ('closed: 5b2', 'Split routing and owned D persistence are qualified in 5b2; this exact shared-mode site remains byte-for-byte on its original path.'),
    ('src/officer_messaging.py', 'MessagingStore._write_request', 'call', 'progress.ensure', 1):
        ('closed: 5b2', 'Split routing and owned D persistence are qualified in 5b2; this exact shared-mode site remains byte-for-byte on its original path.'),
    ('src/officer_messaging.py', 'MessagingStore._write_request', 'call', 'progress.observe', 1):
        ('closed: 5b2', 'Split routing and owned D persistence are qualified in 5b2; this exact shared-mode site remains byte-for-byte on its original path.'),
    ('src/officer_messaging.py', 'MessagingStore._write_request', 'call', 'records.DeliveryRecords._borrowed', 1):
        ('closed: 5b2', 'Split routing and owned D persistence are qualified in 5b2; this exact shared-mode site remains byte-for-byte on its original path.'),
    ('src/officer_messaging.py', 'MessagingStore._write_request', 'call', 'records.DeliveryRecords._borrowed', 2):
        ('closed: 5b2', 'Split routing and owned D persistence are qualified in 5b2; this exact shared-mode site remains byte-for-byte on its original path.'),
    ('src/officer_messaging.py', 'MessagingStore._write_request', 'call', 'records.replace_changed_request', 1):
        ('closed: 5b2', 'Split routing and owned D persistence are qualified in 5b2; this exact shared-mode site remains byte-for-byte on its original path.'),
    ('src/officer_messaging.py', 'MessagingStore._write_request', 'call', 'records.replace_request', 1):
        ('closed: 5b2', 'Split routing and owned D persistence are qualified in 5b2; this exact shared-mode site remains byte-for-byte on its original path.'),
    ('src/officer_messaging.py', 'MessagingStore._write_request', 'reference', 'lifecycle.CODEX_RETENTION_HOLD', 1):
        ('one-side', 'Scalar constant or error-type reference; no service entrance, SQL or store lock.'),
    ('src/officer_messaging.py', 'MessagingStore._write_request', 'relay', 'MessagingStore._attachment_reserved', 1):
        ('closed: 5b2', 'Split routing and owned D persistence are qualified in 5b2; this exact shared-mode site remains byte-for-byte on its original path.'),
    ('src/officer_messaging.py', 'MessagingStore._write_request', 'relay', 'MessagingStore._ordinary_row', 1):
        ('closed: 5b2', 'Split routing and owned D persistence are qualified in 5b2; this exact shared-mode site remains byte-for-byte on its original path.'),
    ('src/officer_messaging.py', 'MessagingStore._write_request', 'sql', 'requests', 1):
        ('closed: 5b2', 'Split routing and owned D persistence are qualified in 5b2; this exact shared-mode site remains byte-for-byte on its original path.'),
    ('src/officer_messaging.py', 'MessagingStore._write_request', 'sql', 'requests', 2):
        ('closed: 5b2', 'Split routing and owned D persistence are qualified in 5b2; this exact shared-mode site remains byte-for-byte on its original path.'),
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
        ('closed: 5b2', 'Split routing and owned D persistence are qualified in 5b2; this exact shared-mode site remains byte-for-byte on its original path.'),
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
        ('open: 5a', 'Owner UI/server relay retains the existing full-host route; U2/U4 components are ordered, owner-client wiring remains 5a.'),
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
        ('one-side', 'Antigravity published status cache read only; no delivery transaction or H callback.'),
    ('src/officer_messaging.py', 'MessagingStore.snapshot', 'call', 'claude.any_ready', 1):
        ('ordered: 4c1', 'Claude any_ready owns its existing H-first connection context; outer owner client routing remains 5a.'),
    ('src/officer_messaging.py', 'MessagingStore.snapshot', 'relay', 'MessagingStore._attachment_reserved', 1):
        ('open: 5a', 'Full-host owner snapshot/membership routing remains owner-client wiring in 5a; native guard authority stays with H.'),
    ('src/officer_messaging.py', 'MessagingStore.snapshot', 'relay', 'MessagingStore._rows', 1):
        ('open: 5a', 'Full-host owner snapshot/membership routing remains owner-client wiring in 5a; native guard authority stays with H.'),
    ('src/officer_messaging.py', 'MessagingStore.snapshot', 'relay', 'MessagingStore._unavailable_reason', 1):
        ('ordered: 4d3', 'Exact worker/wake/U1/U2/U4/U6 component entrance and finite caller topology are pinned; physical persistence remains 5b and full owner-client routing remains 5a.'),
    ('src/officer_messaging.py', 'MessagingStore.start', 'call', 'shared.ensure_directory', 1):
        ('one-side', 'Directory discovery scheduling/cache facade; readiness callback owns its separately qualified U1 region.'),
    ('src/officer_messaging.py', 'MessagingStore.start', 'reference', 'shared.enabled', 1):
        ('one-side', 'In-memory shared enable flag; no owner-page call, SQL or store lock.'),
    ('src/officer_messaging.py', 'MessagingStore.submit', 'call', 'antigravity.owner_target', 1):
        ('one-side', 'Detached native target verification and published directory facts; no H/D crossing lock spans its subprocess work.'),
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
        ('open: 5c', 'Split ingress, capacity or ID-absence path refuses until 5c supplies admission, settlement and namespace authority; shared mode is unchanged.'),
    ('src/officer_messaging.py', 'MessagingStore.submit', 'reference', 'owner_admission.OwnerAdmissionError', 1):
        ('one-side', 'Scalar constant or error-type reference; no service entrance, SQL or store lock.'),
    ('src/officer_messaging.py', 'MessagingStore.submit', 'reference', 'peer.PeerError', 1):
        ('one-side', 'Scalar constant or error-type reference; no service entrance, SQL or store lock.'),
    ('src/officer_messaging.py', 'MessagingStore.submit', 'reference', 'peer.PeerError', 2):
        ('one-side', 'Scalar constant or error-type reference; no service entrance, SQL or store lock.'),
    ('src/officer_messaging.py', 'MessagingStore.submit', 'relay', 'MessagingStore._prune', 1):
        ('ordered: 4d3', 'Exact worker/wake/U1/U2/U4/U6 component entrance and finite caller topology are pinned; physical persistence remains 5b and full owner-client routing remains 5a.'),
    ('src/officer_messaging.py', 'MessagingStore.submit', 'relay', 'MessagingStore._queue_row', 1):
        ('open: 5c', 'Split ingress, capacity or ID-absence path refuses until 5c supplies admission, settlement and namespace authority; shared mode is unchanged.'),
    ('src/officer_messaging.py', 'MessagingStore.submit', 'relay', 'MessagingStore._queue_row', 2):
        ('open: 5c', 'Split ingress, capacity or ID-absence path refuses until 5c supplies admission, settlement and namespace authority; shared mode is unchanged.'),
    ('src/officer_messaging.py', 'MessagingStore.submit', 'relay', 'MessagingStore._reject_attachment_reservation', 1):
        ('open: later', 'Real native ID namespace read, including ask/decision/chain callers; current guard binding remains builds 6-9.'),
    ('src/officer_messaging.py', 'MessagingStore.submit', 'relay', 'MessagingStore._rows', 1):
        ('open: 5c', 'Split ingress, capacity or ID-absence path refuses until 5c supplies admission, settlement and namespace authority; shared mode is unchanged.'),
    ('src/officer_messaging.py', 'MessagingStore.submit', 'relay', 'MessagingStore._save', 1):
        ('open: 5c', 'Split ingress, capacity or ID-absence path refuses until 5c supplies admission, settlement and namespace authority; shared mode is unchanged.'),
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
        ('ordered: 4d3', 'Exact worker/wake/U1/U2/U4/U6 component entrance and finite caller topology are pinned; physical persistence remains 5b and full owner-client routing remains 5a.'),
    ('src/officer_messaging.py', 'MessagingStore.submit_control', 'relay', 'MessagingStore._reject_attachment_reservation', 1):
        ('open: later', 'Real native ID namespace read, including ask/decision/chain callers; current guard binding remains builds 6-9.'),
    ('src/officer_messaging.py', 'MessagingStore.tick', 'call', 'antigravity.tick', 1):
        ('ordered: 4d3', 'Exact worker/wake/U1/U2/U4/U6 component entrance and finite caller topology are pinned; physical persistence remains 5b and full owner-client routing remains 5a.'),
    ('src/officer_messaging.py', 'MessagingStore.tick', 'call', 'claude.maintain', 1):
        ('ordered: 4d3', 'Exact worker/wake/U1/U2/U4/U6 component entrance and finite caller topology are pinned; physical persistence remains 5b and full owner-client routing remains 5a.'),
    ('src/officer_messaging.py', 'MessagingStore.tick', 'call', 'inbox.cleanup', 1):
        ('ordered: 4d3', 'Exact worker/wake/U1/U2/U4/U6 component entrance and finite caller topology are pinned; physical persistence remains 5b and full owner-client routing remains 5a.'),
    ('src/officer_messaging.py', 'MessagingStore.tick', 'call', 'owner.release_overdue', 1):
        ('ordered: 4d3', 'Exact worker/wake/U1/U2/U4/U6 component entrance and finite caller topology are pinned; physical persistence remains 5b and full owner-client routing remains 5a.'),
    ('src/officer_messaging.py', 'MessagingStore.tick', 'call', 'peer.PeerError', 1):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_messaging.py', 'MessagingStore.tick', 'call', 'peer.authorize', 1):
        ('one-side', 'Legacy D-only authorization/recheck with its own D transaction; native preflight remains detached from worker H/D scopes.'),
    ('src/officer_messaging.py', 'MessagingStore.tick', 'call', 'peer.owner_warning', 1):
        ('ordered: 4d3', 'Exact worker/wake/U1/U2/U4/U6 component entrance and finite caller topology are pinned; physical persistence remains 5b and full owner-client routing remains 5a.'),
    ('src/officer_messaging.py', 'MessagingStore.tick', 'call', 'peer.reconcile', 1):
        ('ordered: 4d3', 'Exact worker/wake/U1/U2/U4/U6 component entrance and finite caller topology are pinned; physical persistence remains 5b and full owner-client routing remains 5a.'),
    ('src/officer_messaging.py', 'MessagingStore.tick', 'call', 'reply.tick', 1):
        ('one-side', 'D-only reply delivery loop, called after the worker H/D windows; no host callback is added.'),
    ('src/officer_messaging.py', 'MessagingStore.tick', 'call', 'shared.authorize', 1):
        ('one-side', 'Shared D-only authorization/recheck with its own D transaction; native preflight remains detached from worker H/D scopes.'),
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
        ('ordered: 4d3', 'Exact worker/wake/U1/U2/U4/U6 component entrance and finite caller topology are pinned; physical persistence remains 5b and full owner-client routing remains 5a.'),
    ('src/officer_messaging.py', 'MessagingStore.tick', 'relay', 'MessagingStore._attachment_reserved', 2):
        ('ordered: 4d3', 'Exact worker/wake/U1/U2/U4/U6 component entrance and finite caller topology are pinned; physical persistence remains 5b and full owner-client routing remains 5a.'),
    ('src/officer_messaging.py', 'MessagingStore.tick', 'relay', 'MessagingStore._attachment_reserved', 3):
        ('ordered: 4d3', 'Exact worker/wake/U1/U2/U4/U6 component entrance and finite caller topology are pinned; physical persistence remains 5b and full owner-client routing remains 5a.'),
    ('src/officer_messaging.py', 'MessagingStore.tick', 'relay', 'MessagingStore._attachment_reserved', 4):
        ('ordered: 4d3', 'Exact worker/wake/U1/U2/U4/U6 component entrance and finite caller topology are pinned; physical persistence remains 5b and full owner-client routing remains 5a.'),
    ('src/officer_messaging.py', 'MessagingStore.tick', 'relay', 'MessagingStore._poll', 1):
        ('one-side', 'Detached native provider observation; the worker crossing scopes end before this provider/subprocess interval.'),
    ('src/officer_messaging.py', 'MessagingStore.tick', 'relay', 'MessagingStore._prune', 1):
        ('ordered: 4d3', 'Exact worker/wake/U1/U2/U4/U6 component entrance and finite caller topology are pinned; physical persistence remains 5b and full owner-client routing remains 5a.'),
    ('src/officer_messaging.py', 'MessagingStore.tick', 'relay', 'MessagingStore._rows', 1):
        ('ordered: 4d3', 'Exact worker/wake/U1/U2/U4/U6 component entrance and finite caller topology are pinned; physical persistence remains 5b and full owner-client routing remains 5a.'),
    ('src/officer_messaging.py', 'MessagingStore.tick', 'relay', 'MessagingStore._rows', 2):
        ('ordered: 4d3', 'Exact worker/wake/U1/U2/U4/U6 component entrance and finite caller topology are pinned; physical persistence remains 5b and full owner-client routing remains 5a.'),
    ('src/officer_messaging.py', 'MessagingStore.tick', 'relay', 'MessagingStore._save', 1):
        ('closed: 5b2', 'Split routing and owned D persistence are qualified in 5b2; this exact shared-mode site remains byte-for-byte on its original path.'),
    ('src/officer_messaging.py', 'MessagingStore.tick', 'relay', 'MessagingStore._save', 2):
        ('closed: 5b2', 'Split routing and owned D persistence are qualified in 5b2; this exact shared-mode site remains byte-for-byte on its original path.'),
    ('src/officer_messaging.py', 'MessagingStore.tick', 'relay', 'MessagingStore._save', 3):
        ('closed: 5b2', 'Split routing and owned D persistence are qualified in 5b2; this exact shared-mode site remains byte-for-byte on its original path.'),
    ('src/officer_messaging.py', 'MessagingStore.tick', 'relay', 'MessagingStore._save', 4):
        ('closed: 5b2', 'Split routing and owned D persistence are qualified in 5b2; this exact shared-mode site remains byte-for-byte on its original path.'),
    ('src/officer_messaging.py', 'MessagingStore.tick', 'relay', 'MessagingStore._send', 1):
        ('one-side', 'Detached native provider send; the worker crossing scopes end before this provider/subprocess interval.'),
    ('src/officer_messaging.py', 'MessagingStore.tick', 'relay', 'MessagingStore._send', 2):
        ('one-side', 'Detached native provider send; the worker crossing scopes end before this provider/subprocess interval.'),
    ('src/officer_messaging.py', '_Requests.put', 'call', 'records.DeliveryRecords._borrowed', 1):
        ('closed: 5b2', 'Split routing and owned D persistence are qualified in 5b2; this exact shared-mode site remains byte-for-byte on its original path.'),
    ('src/officer_messaging.py', '_Requests.put', 'call', 'records.replace_request', 1):
        ('closed: 5b2', 'Split routing and owned D persistence are qualified in 5b2; this exact shared-mode site remains byte-for-byte on its original path.'),
    ('src/officer_messaging.py', '_Requests.rows', 'relay', 'MessagingStore._rows', 1):
        ('closed: 5b2', 'Split routing and owned D persistence are qualified in 5b2; this exact shared-mode site remains byte-for-byte on its original path.'),
    ('src/officer_messaging.py', '_Requests.save', 'relay', 'MessagingStore._save', 1):
        ('closed: 5b2', 'Split routing and owned D persistence are qualified in 5b2; this exact shared-mode site remains byte-for-byte on its original path.'),
    ('src/officer_messaging.py', '_Requests.writer', 'call', 'peer.transaction', 1):
        ('ordered: 4d2', 'Inherited AG poll/report/setup writer callers supply H then D; constructor stays exclusive, and independent delivery commit remains 5b.'),
    ('src/officer_messaging.py', '_Reservation.lookup', 'call', 'namespace.Namespace', 1):
        ('open: later', 'Current H/native ID binding or exclusive construction before producers; physical namespace/startup binding stays in builds 6-9.'),
    ('src/officer_messaging.py', '_Reservation.lookup', 'call', 'namespace.lookup', 1):
        ('open: later', 'Current H/native ID binding or exclusive construction before producers; physical namespace/startup binding stays in builds 6-9.'),
    ('src/officer_messaging.py', '_Reservation.owner_slots', 'relay', 'MessagingStore._rows', 1):
        ('open: 5c', 'Split ingress, capacity or ID-absence path refuses until 5c supplies admission, settlement and namespace authority; shared mode is unchanged.'),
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
        ('ordered: 4d3', 'Exact worker/wake/U1/U2/U4/U6 component entrance and finite caller topology are pinned; physical persistence remains 5b and full owner-client routing remains 5a.'),
    ('src/officer_wake.py', '_candidate', 'call', 'peer.is_uuid', 1):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/officer_wake.py', '_ready', 'call', 'owner._caught_up', 1):
        ('ordered: 4d3', 'Exact worker/wake/U1/U2/U4/U6 component entrance and finite caller topology are pinned; physical persistence remains 5b and full owner-client routing remains 5a.'),
    ('src/officer_wake.py', '_ready', 'call', 'shared._quiet_evidence', 1):
        ('ordered: 4d3', 'Exact worker/wake/U1/U2/U4/U6 component entrance and finite caller topology are pinned; physical persistence remains 5b and full owner-client routing remains 5a.'),
    ('src/officer_wake.py', '_writer', 'call', 'peer.transaction', 1):
        ('one-side', 'Host-owned motet_codex_opens journal transaction only; initialize is also a caller, so this writer is not a generic delivery entrance.'),
    ('src/officer_wake.py', 'tick', 'reference', 'peer.PeerError', 1):
        ('one-side', 'Scalar constant or error-type reference; no service entrance, SQL or store lock.'),
    ('src/officer_wake.py', 'tick', 'relay', 'MessagingStore._rows', 1):
        ('ordered: 4d3', 'Exact worker/wake/U1/U2/U4/U6 component entrance and finite caller topology are pinned; physical persistence remains 5b and full owner-client routing remains 5a.'),
    ('src/officer_wake.py', 'tick', 'relay', 'MessagingStore._rows', 2):
        ('ordered: 4d3', 'Exact worker/wake/U1/U2/U4/U6 component entrance and finite caller topology are pinned; physical persistence remains 5b and full owner-client routing remains 5a.'),
    ('src/officer_wake.py', 'tick', 'relay', 'MessagingStore._rows', 3):
        ('ordered: 4d3', 'Exact worker/wake/U1/U2/U4/U6 component entrance and finite caller topology are pinned; physical persistence remains 5b and full owner-client routing remains 5a.'),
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
        ('ordered: 4d1', '4d1 component ordering remains pinned; this exact 5a1 core call receives the lifetime restricted endpoint. Open uses its single lifetime endpoint with an explicitly H-owned verifier; physical persistence stays 5b.'),
    ('src/peer_admin_host.py', 'open_waiting', 'call', 'owner.prepare_open', 1):
        ('ordered: 4d1', 'The exact Open core call receives the once-bound lifetime endpoint under its unchanged ordered region; the separate native verifier retains H and physical persistence remains 5b.'),
    ('src/peer_admin_host.py', 'open_waiting', 'call', 'owner.record_opened', 1):
        ('ordered: 4d1', 'The exact Open core call receives the once-bound lifetime endpoint under its unchanged ordered region; the separate native verifier retains H and physical persistence remains 5b.'),
    ('src/peer_admin_host.py', 'open_waiting', 'call', 'owner.verify_open', 1):
        ('ordered: 4d1', 'The exact Open core call receives the once-bound lifetime endpoint under its unchanged ordered region; the separate native verifier retains H and physical persistence remains 5b.'),
    ('src/peer_admin_host.py', 'release_overdue', 'call', 'owner.release_due', 1):
        ('ordered: 4d1', '4d1 component ordering remains pinned; this exact 5a1 core call receives the lifetime restricted endpoint. Open uses its single lifetime endpoint with an explicitly H-owned verifier; physical persistence stays 5b.'),
    ('src/peer_admin_host.py', 'waiting', 'call', 'owner._waiting_public', 1):
        ('ordered: 4d1', '4d1 O/Click component is qualified; product calls still pass the full host, with final D/client routing in 5a.'),
    ('src/peer_admin_host.py', 'waiting', 'call', 'owner.waiting_state', 1):
        ('ordered: 4d1', '4d1 component ordering remains pinned; this exact 5a1 core call receives the lifetime restricted endpoint. Open uses its single lifetime endpoint with an explicitly H-owned verifier; physical persistence stays 5b.'),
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
        ('open: 5a', 'Owner UI/server relay retains the existing full-host route; U2/U4 components are ordered, owner-client wiring remains 5a.'),
    ('src/server.py', 'H.do_POST', 'call', 'antigravity.configuration', 1):
        ('one-side', 'Native helper configuration is read before its delivery-cache update and before setup enters the ordered policy writer.'),
    ('src/server.py', 'H.do_POST', 'call', 'antigravity.handle_http', 1):
        ('ordered: 4d2', 'HTTP dispatch reaches AG poll/report ordered entrances; framing and response I/O remain detached, final record routing is 5b.'),
    ('src/server.py', 'H.do_POST', 'call', 'antigravity.status', 1):
        ('one-side', 'Antigravity status reads only the delivery mutex-protected configured-key and heartbeat cache; no host request callback.'),
    ('src/server.py', 'H.do_POST', 'call', 'claude.ModError', 1):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/server.py', 'H.do_POST', 'call', 'claude.handle_http', 1):
        ('closed: 5b2', 'Split routing and owned D persistence are qualified in 5b2; this exact shared-mode site remains byte-for-byte on its original path.'),
    ('src/server.py', 'H.do_POST', 'call', 'claude.pair', 1):
        ('closed: 5b2', 'Split routing and owned D persistence are qualified in 5b2; this exact shared-mode site remains byte-for-byte on its original path.'),
    ('src/server.py', 'H.do_POST', 'call', 'claude.revoke', 1):
        ('closed: 5b2', 'Split routing and owned D persistence are qualified in 5b2; this exact shared-mode site remains byte-for-byte on its original path.'),
    ('src/server.py', 'H.do_POST', 'call', 'claude.schema', 1):
        ('closed: 5b2', 'Split routing and owned D persistence are qualified in 5b2; this exact shared-mode site remains byte-for-byte on its original path.'),
    ('src/server.py', 'H.do_POST', 'call', 'claude.schema', 2):
        ('closed: 5b2', 'Split routing and owned D persistence are qualified in 5b2; this exact shared-mode site remains byte-for-byte on its original path.'),
    ('src/server.py', 'H.do_POST', 'call', 'claude.schema', 3):
        ('closed: 5b2', 'Split routing and owned D persistence are qualified in 5b2; this exact shared-mode site remains byte-for-byte on its original path.'),
    ('src/server.py', 'H.do_POST', 'call', 'claude.setup_code', 1):
        ('closed: 5b2', 'Split routing and owned D persistence are qualified in 5b2; this exact shared-mode site remains byte-for-byte on its original path.'),
    ('src/server.py', 'H.do_POST', 'call', 'claude.setup_status', 1):
        ('closed: 5b2', 'Split routing and owned D persistence are qualified in 5b2; this exact shared-mode site remains byte-for-byte on its original path.'),
    ('src/server.py', 'H.do_POST', 'call', 'owner.enable_antigravity', 1):
        ('ordered: 4d2', 'U5 setup uses the lifetime endpoint and its exact H-then-D D writer; complete 5b4 family qualification awaits the activation proofs.'),
    ('src/server.py', 'H.do_POST', 'argument', 'bridge_host.<object>', 1):
        ('ordered: 4d2', 'The sole U5 endpoint argument enters enable_antigravity, whose supplied scope takes H before its D writer; no full-host authority is forwarded. Full 5b4 family qualification remains pending.'),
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
        ('open: 5a', 'Owner UI/server relay retains the existing full-host route; U2/U4 components are ordered, owner-client wiring remains 5a.'),
    ('src/server.py', 'officer_chain_tick', 'relay', 'MessagingStore.owner_action', 2):
        ('open: 5a', 'Owner UI/server relay retains the existing full-host route; U2/U4 components are ordered, owner-client wiring remains 5a.'),
    ('src/server.py', 'officer_chain_tick', 'relay', 'MessagingStore.snapshot', 1):
        ('open: 5a', 'Owner UI/server relay retains the existing full-host route; U2/U4 components are ordered, owner-client wiring remains 5a.'),
    ('src/server.py', 'officer_last_unsent', 'sql', 'requests', 1):
        ('open: 5c', 'Split ingress, capacity or ID-absence path refuses until 5c supplies admission, settlement and namespace authority; shared mode is unchanged.'),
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
        ('open: 5c', 'Split ingress, capacity or ID-absence path refuses until 5c supplies admission, settlement and namespace authority; shared mode is unchanged.'),
    ('src/server.py', 'officer_record_unsent', 'sql', 'requests', 1):
        ('open: 5c', 'Split ingress, capacity or ID-absence path refuses until 5c supplies admission, settlement and namespace authority; shared mode is unchanged.'),
    ('src/server.py', 'officer_retry_admission', 'relay', 'MessagingStore._reject_attachment_reservation', 1):
        ('open: later', 'Host attachment safeguard/namespace membership relay keeps native H authority; binding to the separate records remains builds 6-9.'),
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
        ('open: 5a', 'Owner UI/server relay retains the existing full-host route; U2/U4 components are ordered, owner-client wiring remains 5a.'),
    ('src/server.py', 'shared_directory_snapshot', 'call', 'antigravity.status', 1):
        ('one-side', 'Antigravity published status cache read only; no delivery transaction or H callback.'),
    ('src/server.py', 'shared_directory_snapshot', 'call', 'claude.get', 1):
        ('ordered: 4d3', 'Exact worker/wake/U1/U2/U4/U6 component entrance and finite caller topology are pinned; physical persistence remains 5b and full owner-client routing remains 5a.'),
    ('src/server.py', 'shared_directory_snapshot', 'call', 'claude.maintain', 1):
        ('ordered: 4d3', 'Exact worker/wake/U1/U2/U4/U6 component entrance and finite caller topology are pinned; physical persistence remains 5b and full owner-client routing remains 5a.'),
    ('src/server.py', 'shared_directory_snapshot', 'call', 'claude.readiness_cause', 1):
        ('ordered: 4d3', 'Exact worker/wake/U1/U2/U4/U6 component entrance and finite caller topology are pinned; physical persistence remains 5b and full owner-client routing remains 5a.'),
    ('src/server.py', 'shared_directory_snapshot', 'call', 'claude.readiness_reason', 1):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/server.py', 'shared_directory_snapshot', 'call', 'claude.readiness_reason', 2):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/server.py', 'shared_directory_snapshot', 'call', 'claude.recorded_parent', 1):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/server.py', 'shared_directory_snapshot', 'call', 'claude.recorded_parent', 2):
        ('one-side', 'Pure identity/shape/limit validation or construction of an error value; no delivery SQL or host callback.'),
    ('src/server.py', 'shared_directory_snapshot', 'sql', 'claude_mod_enrollments', 1):
        ('closed: 5b2', 'Split routing and owned D persistence are qualified in 5b2; this exact shared-mode site remains byte-for-byte on its original path.'),
    ('src/antigravity.py', '__getattr__', 'argument', 'package.antigravity.<object>', 1):
        ('one-side', 'Compatibility module forwarding/patch routing only; actual callable authority belongs to its separately listed producer.'),
    ('src/antigravity_messages.py', '__getattr__', 'argument', 'antigravity.<object>', 1):
        ('one-side', 'Compatibility module forwarding/patch routing only; actual callable authority belongs to its separately listed producer.'),
    ('src/antigravity_messages_install.py', '__getattr__', 'argument', 'antigravity_installer.<object>', 1):
        ('one-side', 'Compatibility module forwarding/patch routing only; actual callable authority belongs to its separately listed producer.'),
    ('src/attachments_claude_service.py', 'ClaudeAttachmentService._current', 'call', 'package.storage_views._crossing_scope', 1):
        ('ordered: 4d2', 'Existing U3 entrance exposed by its canonical helper symbol; native fence stays outside D and final record routing remains 5b.'),
    ('src/attachments_claude_service.py', 'ClaudeAttachmentService._refuse_blocked_send', 'call', 'package.storage_views._crossing_scope', 1):
        ('ordered: 4d2', 'Existing U3 entrance exposed by its canonical helper symbol; native fence stays outside D and final record routing remains 5b.'),
    ('src/attachments_native_composition.py', 'NativeAttachmentComposition._claude_delivery_scope', 'call', 'package.storage_views._crossing_scope', 1):
        ('one-side', 'Bound context factory returns a typed lock-only context; the separately checked adapter consumer owns entry, with no SQL authority here.'),
    ('src/chat_directory.py', '__getattr__', 'argument', 'package.chat_directory.<object>', 1):
        ('one-side', 'Compatibility module forwarding/patch routing only; actual callable authority belongs to its separately listed producer.'),
    ('src/claude_channel.py', 'pinned', 'call', 'package.channel_checks.discover', 1):
        ('one-side', 'Legacy native-channel validation/discovery and error handling; no shared delivery records or H/D transaction.'),
    ('src/claude_channel.py', 'pinned', 'call', 'package.channel_checks.ChannelError', 1):
        ('one-side', 'Legacy native-channel validation/discovery and error handling; no shared delivery records or H/D transaction.'),
    ('src/claude_channel.py', 'any_configured', 'call', 'package.channel_checks.channel_available', 1):
        ('one-side', 'Legacy native-channel validation/discovery and error handling; no shared delivery records or H/D transaction.'),
    ('src/claude_channel.py', 'any_configured', 'call', 'package.channel_checks.is_uuid', 1):
        ('one-side', 'Legacy native-channel validation/discovery and error handling; no shared delivery records or H/D transaction.'),
    ('src/claude_channel.py', 'any_configured', 'call', 'package.channel_checks.discover', 1):
        ('one-side', 'Legacy native-channel validation/discovery and error handling; no shared delivery records or H/D transaction.'),
    ('src/claude_channel.py', 'exchange', 'call', 'package.channel_checks.ChannelError', 1):
        ('one-side', 'Legacy native-channel validation/discovery and error handling; no shared delivery records or H/D transaction.'),
    ('src/claude_channel.py', 'exchange', 'call', 'package.channel_checks.is_uuid', 1):
        ('one-side', 'Legacy native-channel validation/discovery and error handling; no shared delivery records or H/D transaction.'),
    ('src/claude_channel.py', 'exchange', 'call', 'package.channel_checks.ChannelError', 2):
        ('one-side', 'Legacy native-channel validation/discovery and error handling; no shared delivery records or H/D transaction.'),
    ('src/claude_channel.py', 'exchange', 'call', 'package.channel_checks.ChannelError', 3):
        ('one-side', 'Legacy native-channel validation/discovery and error handling; no shared delivery records or H/D transaction.'),
    ('src/claude_channel.py', 'exchange', 'call', 'package.channel_checks.ChannelError', 4):
        ('one-side', 'Legacy native-channel validation/discovery and error handling; no shared delivery records or H/D transaction.'),
    ('src/claude_channel.py', 'exchange', 'call', 'package.channel_checks.ChannelError', 5):
        ('one-side', 'Legacy native-channel validation/discovery and error handling; no shared delivery records or H/D transaction.'),
    ('src/claude_channel.py', 'exchange', 'call', 'package.channel_checks.ChannelError', 6):
        ('one-side', 'Legacy native-channel validation/discovery and error handling; no shared delivery records or H/D transaction.'),
    ('src/claude_delivery_host.py', 'OwnerPin.prepare', 'call', 'package.host.RequestStorageError', 1):
        ('one-side', 'Pure error-value construction/translation, without a delivery statement or host callback.'),
    ('src/claude_delivery_host.py', 'OwnerPin.check', 'call', 'package.host.RequestStorageError', 1):
        ('one-side', 'Pure error-value construction/translation, without a delivery statement or host callback.'),
    ('src/claude_delivery_host.py', 'Attachments.event', 'call', 'package.storage_views._crossing_scope', 1):
        ('ordered: 4c1', 'Existing native Claude event entrance holds H then D; separate attachment observations stay detached.'),
    ('src/claude_delivery_host.py', 'Attachments.event', 'call', 'package.claude_receipts.ModError', 1):
        ('one-side', 'Pure error-value construction/translation, without a delivery statement or host callback.'),
    ('src/claude_mod.py', '__getattr__', 'argument', 'claude.<object>', 1):
        ('one-side', 'Compatibility module forwarding/patch routing only; actual callable authority belongs to its separately listed producer.'),
    ('src/codex_transcript.py', '__getattr__', 'argument', 'package.codex_transcript.<object>', 1):
        ('one-side', 'Compatibility module forwarding/patch routing only; actual callable authority belongs to its separately listed producer.'),
    ('src/continuation_storage.py', '__getattr__', 'argument', 'package.continuation_storage.<object>', 1):
        ('one-side', 'Compatibility module forwarding/patch routing only; actual callable authority belongs to its separately listed producer.'),
    ('src/continued_chats.py', '__getattr__', 'argument', 'package.continued_chats.<object>', 1):
        ('one-side', 'Compatibility module forwarding/patch routing only; actual callable authority belongs to its separately listed producer.'),
    ('src/host_protection.py', 'HostProtection.__init__', 'argument', 'binding.bridge.db', 1):
        ('ordered: 4b', 'Bound D handle is passed to PayloadRecords at the checked nested H-before-D observation; no atomic-pair claim.'),
    ('src/host_protection.py', 'HostProtection.point', 'argument', 'binding.bridge.db', 1):
        ('ordered: 4b', 'Bound D handle is passed to PayloadRecords at the checked nested H-before-D observation; no atomic-pair claim.'),
    ('src/host_protection.py', 'HostProtection.point', 'argument', 'binding.bridge.db', 2):
        ('ordered: 4b', 'Bound D handle is passed to PayloadRecords at the checked nested H-before-D observation; no atomic-pair claim.'),
    ('src/host_protection.py', 'HostProtection.classified_rows', 'argument', 'binding.bridge.db', 1):
        ('ordered: 4b', 'Bound D handle is passed to PayloadRecords at the checked nested H-before-D observation; no atomic-pair claim.'),
    ('src/host_protection.py', 'HostProtection.classified_rows', 'argument', 'binding.bridge.db', 2):
        ('ordered: 4b', 'Bound D handle is passed to PayloadRecords at the checked nested H-before-D observation; no atomic-pair claim.'),
    ('src/new_chat_folder_chooser_windows.py', '<module>', 'reference', 'package.windows_paths.windows_path', 1):
        ('one-side', 'Host Windows path validation/native chooser utility or compatibility patch forwarding, not a delivery record.'),
    ('src/new_chat_folder_chooser_windows.py', '<module>', 'reference', 'package.windows_paths.drive_type', 1):
        ('one-side', 'Host Windows path validation/native chooser utility or compatibility patch forwarding, not a delivery record.'),
    ('src/new_chat_folder_chooser_windows.py', '<module>', 'reference', 'package.windows_paths.remote_drive', 1):
        ('one-side', 'Host Windows path validation/native chooser utility or compatibility patch forwarding, not a delivery record.'),
    ('src/new_chat_folder_chooser_windows.py', '_PathModule.__getattribute__', 'argument', 'package.windows_paths.<object>', 1):
        ('one-side', 'Compatibility module forwarding/patch routing only; actual callable authority belongs to its separately listed producer.'),
    ('src/new_chat_folder_chooser_windows.py', '_PathModule.__setattr__', 'argument', 'package.windows_paths.<object>', 1):
        ('one-side', 'Compatibility module forwarding/patch routing only; actual callable authority belongs to its separately listed producer.'),
    ('src/new_chat_folder_chooser_windows.py', '_PathModule.__delattr__', 'argument', 'package.windows_paths.<object>', 1):
        ('one-side', 'Compatibility module forwarding/patch routing only; actual callable authority belongs to its separately listed producer.'),
    ('src/new_chat_folder_chooser_windows.py', 'initial_folder', 'call', 'package.windows_paths.windows_path', 1):
        ('one-side', 'Host Windows path validation/native chooser utility or compatibility patch forwarding, not a delivery record.'),
    ('src/new_chat_folder_chooser_windows.py', 'initial_folder', 'call', 'package.windows_paths.remote_drive', 1):
        ('one-side', 'Host Windows path validation/native chooser utility or compatibility patch forwarding, not a delivery record.'),
    ('src/new_chat_folder_chooser_windows.py', 'initial_folder', 'call', 'package.windows_paths.windows_path', 2):
        ('one-side', 'Host Windows path validation/native chooser utility or compatibility patch forwarding, not a delivery record.'),
    ('src/new_chat_folder_chooser_windows.py', 'helper', 'call', 'package.windows_paths.windows_path', 1):
        ('one-side', 'Host Windows path validation/native chooser utility or compatibility patch forwarding, not a delivery record.'),
    ('src/officer_messaging.py', '_Reservation.host_scope', 'call', 'package.storage_views._host_scope', 1):
        ('one-side', 'Bound typed lock-only context factory; the named caller owns entry and its separately checked region, with no SQL authority here.'),
    ('src/officer_messaging.py', '_Requests.rows', 'call', 'package.host.RequestStorageError', 1):
        ('one-side', 'Pure error/limit callback value or exception translation; surrounding producer ownership stays separately classified.'),
    ('src/officer_messaging.py', '_Requests.save', 'call', 'package.host.RequestStorageError', 1):
        ('one-side', 'Pure error/limit callback value or exception translation; surrounding producer ownership stays separately classified.'),
    ('src/officer_messaging.py', '_Requests.put', 'call', 'package.host.RequestStorageError', 1):
        ('one-side', 'Pure error/limit callback value or exception translation; surrounding producer ownership stays separately classified.'),
    ('src/officer_messaging.py', '_Requests.writer', 'call', 'package.host.RequestStorageError', 1):
        ('one-side', 'Pure error/limit callback value or exception translation; surrounding producer ownership stays separately classified.'),
    ('src/officer_messaging.py', 'MessagingStore._storage_views', 'call', 'package.storage_views.StorageViews.shared', 1):
        ('one-side', 'Passive shared binding borrows the live connection and mutex without opening or writing either store.'),
    ('src/officer_messaging.py', 'MessagingStore._antigravity_delivery_scope', 'call', 'package.storage_views._crossing_scope', 1):
        ('one-side', 'Bound typed lock-only context factory; the named caller owns entry and its separately checked region, with no SQL authority here.'),
    ('src/officer_messaging.py', 'MessagingStore.__init__', 'argument', 'bridge_host.<object>', 1):
        ('open: later', 'Construction/startup gates and component composition precede producers; separate-file startup binding remains builds 6-9.'),
    ('src/officer_messaging.py', 'MessagingStore.__init__', 'call', 'package.storage.read_host_header', 1):
        ('open: later', 'Construction/startup gates and component composition precede producers; separate-file startup binding remains builds 6-9.'),
    ('src/officer_messaging.py', 'MessagingStore.__init__', 'reference', 'package.storage.StorageError', 1):
        ('one-side', 'Scalar/error start refusal only; no record access.'),
    ('src/officer_messaging.py', 'MessagingStore.__init__', 'reference', 'package.storage.READER_REFUSAL', 1):
        ('one-side', 'Scalar/error start refusal only; no record access.'),
    ('src/officer_messaging.py', 'MessagingStore.__init__', 'reference', 'package.storage.HOST_START_REFUSED', 1):
        ('one-side', 'Scalar/error start refusal only; no record access.'),
    ('src/officer_messaging.py', 'MessagingStore.__init__', 'reference', 'package.storage.HOST_START_REFUSED', 2):
        ('one-side', 'Scalar/error start refusal only; no record access.'),
    ('src/officer_messaging.py', 'MessagingStore.__init__', 'call', 'package.storage.read_host_marker', 1):
        ('open: later', 'Construction/startup gates and component composition precede producers; separate-file startup binding remains builds 6-9.'),
    ('src/officer_messaging.py', 'MessagingStore.__init__', 'reference', 'package.storage.StorageError', 2):
        ('one-side', 'Scalar/error start refusal only; no record access.'),
    ('src/officer_messaging.py', 'MessagingStore.__init__', 'reference', 'package.storage.READER_REFUSAL', 2):
        ('one-side', 'Scalar/error start refusal only; no record access.'),
    ('src/officer_messaging.py', 'MessagingStore.__init__', 'reference', 'package.storage.HOST_START_REFUSED', 3):
        ('one-side', 'Scalar/error start refusal only; no record access.'),
    ('src/officer_messaging.py', 'MessagingStore.__init__', 'reference', 'package.storage.HOST_START_REFUSED', 4):
        ('one-side', 'Scalar/error start refusal only; no record access.'),
    ('src/officer_messaging.py', 'MessagingStore.__init__', 'argument', 'bridge_host.<object>', 2):
        ('open: later', 'Construction/startup gates and component composition precede producers; separate-file startup binding remains builds 6-9.'),
    ('src/officer_messaging.py', 'MessagingStore.__init__', 'argument', 'bridge_host.<object>', 3):
        ('open: later', 'Construction/startup gates and component composition precede producers; separate-file startup binding remains builds 6-9.'),
    ('src/officer_messaging.py', 'MessagingStore.__init__', 'argument', 'codex.CodexDelivery()', 1):
        ('open: later', 'Construction/startup gates and component composition precede producers; separate-file startup binding remains builds 6-9.'),
    ('src/officer_messaging.py', 'MessagingStore.__init__', 'argument', 'bridge_host.<object>', 4):
        ('open: later', 'Construction/startup gates and component composition precede producers; separate-file startup binding remains builds 6-9.'),
    ('src/officer_messaging.py', 'MessagingStore.__init__', 'argument', 'bridge_host.<object>', 5):
        ('open: later', 'Construction/startup gates and component composition precede producers; separate-file startup binding remains builds 6-9.'),
    ('src/officer_messaging.py', 'MessagingStore.__init__', 'argument', 'peer.PeerBridge()', 1):
        ('open: later', 'Construction/startup gates and component composition precede producers; separate-file startup binding remains builds 6-9.'),
    ('src/officer_messaging.py', 'MessagingStore.__init__', 'argument', 'codex.CodexDelivery()', 2):
        ('open: later', 'Construction/startup gates and component composition precede producers; separate-file startup binding remains builds 6-9.'),
    ('src/officer_messaging.py', 'MessagingStore.__init__', 'argument', 'antigravity.Messages()', 1):
        ('open: later', 'Construction/startup gates and component composition precede producers; separate-file startup binding remains builds 6-9.'),
    ('src/officer_messaging.py', 'MessagingStore.__init__', 'argument', 'claude.ClaudeMod()', 1):
        ('open: later', 'Construction/startup gates and component composition precede producers; separate-file startup binding remains builds 6-9.'),
    ('src/officer_messaging.py', 'MessagingStore.__init__', 'argument', 'bridge_host.<object>', 6):
        ('open: later', 'Construction/startup gates and component composition precede producers; separate-file startup binding remains builds 6-9.'),
    ('src/officer_messaging.py', 'MessagingStore.__init__', 'argument', 'peer.SharedBridge()', 1):
        ('open: later', 'Construction/startup gates and component composition precede producers; separate-file startup binding remains builds 6-9.'),
    ('src/officer_messaging.py', 'MessagingStore.__init__', 'argument', 'peer.PeerBridge()', 2):
        ('open: later', 'Construction/startup gates and component composition precede producers; separate-file startup binding remains builds 6-9.'),
    ('src/officer_messaging.py', 'MessagingStore.__init__', 'argument', 'reply.ReplyDelivery()', 1):
        ('open: later', 'Construction/startup gates and component composition precede producers; separate-file startup binding remains builds 6-9.'),
    ('src/officer_messaging.py', 'MessagingStore._write_request', 'argument', 'bridge_host.<object>', 1):
        ('closed: 5b2', 'Split routing and owned D persistence are qualified in 5b2; this exact shared-mode site remains byte-for-byte on its original path.'),
    ('src/officer_messaging.py', 'MessagingStore._write_request', 'argument', 'bridge_host.<object>', 2):
        ('closed: 5b2', 'Split routing and owned D persistence are qualified in 5b2; this exact shared-mode site remains byte-for-byte on its original path.'),
    ('src/officer_messaging.py', 'MessagingStore._row_classification_count', 'call', 'package.row_classifier.classify_row', 1):
        ('one-side', 'Pure row classifier consumes already-read values; no database or provider program is opened by it.'),
    ('src/officer_messaging.py', 'MessagingStore._unavailable_reason', 'argument', 'claude.ClaudeMod()', 1):
        ('ordered: 4d3', 'Exact worker/wake/U1/U2/U4/U6 component entrance and finite caller topology are pinned; physical persistence remains 5b and full owner-client routing remains 5a.'),
    ('src/officer_messaging.py', 'MessagingStore.owner_capabilities', 'argument', 'peer.PeerError', 1):
        ('one-side', 'Pure error/limit callback value or exception translation; surrounding producer ownership stays separately classified.'),
    ('src/officer_messaging.py', 'MessagingStore.directory_owner_target', 'argument', 'peer.PeerError', 1):
        ('one-side', 'Pure error/limit callback value or exception translation; surrounding producer ownership stays separately classified.'),
    ('src/officer_messaging.py', 'MessagingStore.directory_owner_target', 'argument', 'peer.QuietCheckLimit', 1):
        ('one-side', 'Pure error/limit callback value or exception translation; surrounding producer ownership stays separately classified.'),
    ('src/officer_messaging.py', 'MessagingStore._refuse_continued', 'argument', 'shared.<object>', 1):
        ('one-side', 'In-memory published continuation/directory cache lookup, with no delivery transaction or H callback.'),
    ('src/officer_messaging.py', 'MessagingStore.submit', 'argument', 'peer.PeerError', 1):
        ('one-side', 'Pure error/limit callback value or exception translation; surrounding producer ownership stays separately classified.'),
    ('src/officer_messaging.py', 'MessagingStore.submit_control', 'argument', 'codex.MessagingError', 1):
        ('one-side', 'Pure error/limit callback value or exception translation; surrounding producer ownership stays separately classified.'),
    ('src/officer_messaging.py', 'MessagingStore.tick', 'argument', 'codex.MessagingError', 1):
        ('one-side', 'Pure error/limit callback value or exception translation; surrounding producer ownership stays separately classified.'),
    ('src/officer_messaging.py', 'MessagingStore.tick', 'argument', 'peer.PeerError', 1):
        ('one-side', 'Pure error/limit callback value or exception translation; surrounding producer ownership stays separately classified.'),
    ('src/officer_move_preflight.py', 'inspection_window', 'call', 'package.move_preflight.PreflightUnavailable', 1):
        ('open: later', 'Dormant offline move inspection/host facts, with no product import or startup activation; records move remains builds 6-9.'),
    ('src/officer_move_preflight.py', 'inspection_window', 'call', 'package.move_preflight._registered_store', 1):
        ('open: later', 'Dormant offline move inspection/host facts, with no product import or startup activation; records move remains builds 6-9.'),
    ('src/officer_move_preflight.py', 'inspection_window', 'call', 'package.move_preflight.inspection_window', 1):
        ('open: later', 'Dormant offline move inspection/host facts, with no product import or startup activation; records move remains builds 6-9.'),
    ('src/officer_move_preflight.py', '_readable_intent', 'call', 'owner_protocol.Identity.load', 1):
        ('open: later', 'Dormant move inspection checks an immutable intent without delivery or write authority.'),
    ('src/officer_move_preflight.py', '_object', 'call', 'package.move_preflight.PreflightDamaged', 1):
        ('open: later', 'Dormant offline move inspection/host facts, with no product import or startup activation; records move remains builds 6-9.'),
    ('src/officer_move_preflight.py', '_object', 'call', 'package.move_preflight.PreflightDamaged', 2):
        ('open: later', 'Dormant offline move inspection/host facts, with no product import or startup activation; records move remains builds 6-9.'),
    ('src/officer_move_preflight.py', 'read_host_facts', 'call', 'package.move_preflight.PreflightUnavailable', 1):
        ('open: later', 'Dormant offline move inspection/host facts, with no product import or startup activation; records move remains builds 6-9.'),
    ('src/officer_move_preflight.py', 'read_host_facts', 'call', 'package.move_preflight.PreflightDamaged', 1):
        ('open: later', 'Dormant offline move inspection/host facts, with no product import or startup activation; records move remains builds 6-9.'),
    ('src/officer_move_preflight.py', 'read_host_facts', 'call', 'package.move_preflight.PreflightDamaged', 2):
        ('open: later', 'Dormant offline move inspection/host facts, with no product import or startup activation; records move remains builds 6-9.'),
    ('src/officer_move_preflight.py', 'read_host_facts', 'call', 'package.move_preflight.PreflightDamaged', 3):
        ('open: later', 'Dormant offline move inspection/host facts, with no product import or startup activation; records move remains builds 6-9.'),
    ('src/officer_move_preflight.py', 'read_host_facts.add', 'call', 'package.move_preflight.PreflightDamaged', 1):
        ('open: later', 'Dormant offline move inspection/host facts, with no product import or startup activation; records move remains builds 6-9.'),
    ('src/officer_move_preflight.py', 'read_host_facts', 'call', 'package.move_preflight.HostFacts', 1):
        ('open: later', 'Dormant offline move inspection/host facts, with no product import or startup activation; records move remains builds 6-9.'),
    ('src/officer_owner_admission.py', 'HostAdmissions._check_id', 'argument', 'owner_protocol.id', 1):
        ('open: 5a', 'Immutable identity and protocol metadata in dormant owner admission; activation and client wiring remain 5a.'),
    ('src/officer_owner_admission.py', 'HostAdmissions._check_id', 'argument', 'owner_protocol.id', 2):
        ('open: 5a', 'Immutable identity and protocol metadata in dormant owner admission; activation and client wiring remain 5a.'),
    ('src/officer_owner_admission.py', 'HostAdmissions.prepare', 'argument', 'owner_protocol.Identity()', 1):
        ('open: 5a', 'Immutable identity and protocol metadata in dormant owner admission; activation and client wiring remain 5a.'),
    ('src/officer_owner_admission.py', 'HostAdmissions._stage', 'argument', 'owner_protocol.id', 1):
        ('open: 5a', 'Immutable identity and protocol metadata in dormant owner admission; activation and client wiring remain 5a.'),
    ('src/officer_owner_admission.py', 'HostAdmissions._stage', 'reference', 'owner_protocol.id', 1):
        ('open: 5a', 'Immutable identity and protocol metadata in dormant owner admission; activation and client wiring remain 5a.'),
    ('src/officer_owner_admission.py', 'HostAdmissions._stage', 'reference', 'owner_protocol.id', 2):
        ('open: 5a', 'Immutable identity and protocol metadata in dormant owner admission; activation and client wiring remain 5a.'),
    ('src/officer_owner_admission.py', 'HostAdmissions._stage', 'argument', 'owner_protocol.id', 2):
        ('open: 5a', 'Immutable identity and protocol metadata in dormant owner admission; activation and client wiring remain 5a.'),
    ('src/officer_owner_admission.py', 'HostAdmissions._stage', 'reference', 'owner_protocol.id', 3):
        ('open: 5a', 'Immutable identity and protocol metadata in dormant owner admission; activation and client wiring remain 5a.'),
    ('src/officer_owner_admission.py', 'HostAdmissions._stage', 'reference', 'owner_protocol.row', 1):
        ('open: 5a', 'Immutable identity and protocol metadata in dormant owner admission; activation and client wiring remain 5a.'),
    ('src/officer_owner_admission.py', 'HostAdmissions._stage', 'reference', 'owner_protocol.row', 2):
        ('open: 5a', 'Immutable identity and protocol metadata in dormant owner admission; activation and client wiring remain 5a.'),
    ('src/officer_owner_admission.py', 'HostAdmissions._stage', 'argument', 'owner_protocol.id', 3):
        ('open: 5a', 'Immutable identity and protocol metadata in dormant owner admission; activation and client wiring remain 5a.'),
    ('src/officer_owner_admission.py', 'HostAdmissions._stage', 'reference', 'owner_protocol.id', 4):
        ('open: 5a', 'Immutable identity and protocol metadata in dormant owner admission; activation and client wiring remain 5a.'),
    ('src/officer_owner_admission.py', 'HostAdmissions._stage', 'argument', 'owner_protocol.Identity()', 1):
        ('open: 5a', 'Immutable identity and protocol metadata in dormant owner admission; activation and client wiring remain 5a.'),
    ('src/officer_owner_admission.py', 'HostAdmissions._stage', 'argument', 'owner_protocol.row', 1):
        ('open: 5a', 'Immutable identity and protocol metadata in dormant owner admission; activation and client wiring remain 5a.'),
    ('src/officer_owner_admission.py', 'HostAdmissions._stage', 'reference', 'owner_protocol.row', 3):
        ('open: 5a', 'Immutable identity and protocol metadata in dormant owner admission; activation and client wiring remain 5a.'),
    ('src/officer_owner_admission.py', 'HostAdmissions._stage', 'reference', 'owner_protocol.id', 5):
        ('open: 5a', 'Immutable identity and protocol metadata in dormant owner admission; activation and client wiring remain 5a.'),
    ('src/officer_owner_admission.py', 'HostAdmissions._stage', 'reference', 'owner_protocol.digest', 1):
        ('open: 5a', 'Immutable identity and protocol metadata in dormant owner admission; activation and client wiring remain 5a.'),
    ('src/officer_owner_admission.py', 'HostAdmissions._stage', 'call', 'owner_protocol.dump', 1):
        ('open: 5a', 'Immutable identity and protocol metadata in dormant owner admission; activation and client wiring remain 5a.'),
    ('src/peer_admin.py', '<module>', 'argument', 'owner.<object>', 1):
        ('one-side', 'Compatibility module forwarding/patch routing only; actual callable authority belongs to its separately listed producer.'),
    ('src/peer_admin.py', '_OwnerModule.__getattribute__', 'argument', 'owner.<object>', 1):
        ('one-side', 'Compatibility module forwarding/patch routing only; actual callable authority belongs to its separately listed producer.'),
    ('src/peer_admin.py', '_OwnerModule.__setattr__', 'argument', 'owner.<object>', 1):
        ('one-side', 'Compatibility module forwarding/patch routing only; actual callable authority belongs to its separately listed producer.'),
    ('src/peer_admin.py', '_OwnerModule.__delattr__', 'argument', 'owner.<object>', 1):
        ('one-side', 'Compatibility module forwarding/patch routing only; actual callable authority belongs to its separately listed producer.'),
    ('src/peer_admin_host.py', 'caught_up', 'argument', 'owner._pinned_log', 1):
        ('ordered: 4d1', 'Existing owner/Click callback or entrance; full host route and final owner client wiring remain 5a.'),
    ('src/peer_admin_host.py', 'open_waiting', 'call', 'package.storage_views._crossing_scope', 1):
        ('ordered: 4d1', 'Existing owner/Click callback or entrance; full host route and final owner client wiring remain 5a.'),
    ('src/peer_bridge.py', '__getattr__', 'argument', 'peer.<object>', 1):
        ('one-side', 'Compatibility module forwarding/patch routing only; actual callable authority belongs to its separately listed producer.'),
    ('src/peer_inbox.py', '__getattr__', 'argument', 'inbox.<object>', 1):
        ('one-side', 'Compatibility module forwarding/patch routing only; actual callable authority belongs to its separately listed producer.'),
    ('src/peer_lifecycle.py', '__getattr__', 'argument', 'lifecycle.<object>', 1):
        ('one-side', 'Compatibility module forwarding/patch routing only; actual callable authority belongs to its separately listed producer.'),
    ('src/peer_progress.py', '__getattr__', 'argument', 'progress.<object>', 1):
        ('one-side', 'Compatibility module forwarding/patch routing only; actual callable authority belongs to its separately listed producer.'),
    ('src/peer_recovery.py', '__getattr__', 'argument', 'package.peer_recovery.<object>', 1):
        ('one-side', 'Compatibility module forwarding/patch routing only; actual callable authority belongs to its separately listed producer.'),
    ('src/peer_reply_delivery.py', '__getattr__', 'argument', 'reply.<object>', 1):
        ('one-side', 'Compatibility module forwarding/patch routing only; actual callable authority belongs to its separately listed producer.'),
    ('src/private_storage.py', '__getattr__', 'argument', 'package.private_storage.<object>', 1):
        ('one-side', 'Compatibility module forwarding/patch routing only; actual callable authority belongs to its separately listed producer.'),
    ('src/server.py', 'continuation_snapshot', 'argument', 'shared.<object>', 1):
        ('one-side', 'Published directory/continuation cache snapshot or directory composition, without a delivery transaction or H callback.'),
    ('src/server.py', 'H.do_POST', 'argument', 'antigravity.<object>', 1):
        ('ordered: 4d2', 'HTTP passes Antigravity to its exact ordered poll/report dispatcher; physical record routing remains 5b.'),
    ('src/server.py', 'H.do_POST', 'argument', 'claude.<object>', 1):
        ('closed: 5b2', 'Split routing and owned D persistence are qualified in 5b2; this exact shared-mode site remains byte-for-byte on its original path.'),
    ('src/server.py', 'H.do_POST', 'argument', 'reply.<object>', 1):
        ('one-side', 'Separate D-only reply dispatcher or directory-cache handoff, with no H request callback.'),
    ('src/server.py', 'H.do_POST', 'argument', 'shared.<object>', 1):
        ('ordered: 4c2', 'HTTP passes a bridge object to its exact R dispatcher; final physical record routing remains 5b.'),
    ('src/server.py', 'H.do_POST', 'argument', 'peer.<object>', 1):
        ('ordered: 4c2', 'HTTP passes a bridge object to its exact R dispatcher; final physical record routing remains 5b.'),
    ('src/server.py', 'H.do_POST', 'argument', 'shared.<object>', 2):
        ('one-side', 'Separate D-only reply dispatcher or directory-cache handoff, with no H request callback.'),
    ('src/server.py', 'H.do_POST', 'argument', 'antigravity.writer', 1):
        ('ordered: 4d2', 'U5 passes the existing writer to explicitly scoped setup; final routing remains 5b.'),
    ('src/server.py', 'configure_shared_directory', 'argument', 'shared.<object>', 1):
        ('one-side', 'Published directory/continuation cache snapshot or directory composition, without a delivery transaction or H callback.'),
    ('src/antigravity.py', '<module>', 'appearance', 'package.antigravity.<object>', 1):
        ('one-side', 'Compatibility module object registration/reexport only; importing the object does not acquire delivery storage or invoke a provider.'),
    ('src/antigravity_messages.py', '<module>', 'appearance', 'antigravity.<object>', 1):
        ('one-side', 'Compatibility module object registration/reexport only; importing the object does not acquire delivery storage or invoke a provider.'),
    ('src/antigravity_messages_install.py', '<module>', 'appearance', 'antigravity_installer.<object>', 1):
        ('one-side', 'Compatibility module object registration/reexport only; importing the object does not acquire delivery storage or invoke a provider.'),
    ('src/attachments_claude_service.py', 'ClaudeAttachmentService._adapter', 'appearance', 'codex.<object>', 1):
        ('one-side', 'Native attachment controller presence/selection value; attachment authority remains H/A and this value is not a bridge delivery-record operation.'),
    ('src/attachments_claude_service.py', 'ClaudeAttachmentService._codex_target', 'appearance', 'codex.<object>', 1):
        ('one-side', 'Native attachment controller presence/selection value; attachment authority remains H/A and this value is not a bridge delivery-record operation.'),
    ('src/attachments_claude_service.py', 'ClaudeAttachmentService._scope', 'appearance', 'codex.<object>', 1):
        ('one-side', 'Native attachment controller presence/selection value; attachment authority remains H/A and this value is not a bridge delivery-record operation.'),
    ('src/attachments_claude_service.py', 'ClaudeAttachmentService.target', 'appearance', 'codex.<object>', 1):
        ('one-side', 'Native attachment controller presence/selection value; attachment authority remains H/A and this value is not a bridge delivery-record operation.'),
    ('src/attachments_owner_guards.py', '_install_protection', 'appearance', 'namespace.NamespaceError', 1):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/attachments_owner_transport.py', 'OwnerAttachmentLedger.admit', 'appearance', 'namespace.NamespaceError', 1):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/chat_directory.py', '<module>', 'appearance', 'package.chat_directory.<object>', 1):
        ('one-side', 'Compatibility module object registration/reexport only; importing the object does not acquire delivery storage or invoke a provider.'),
    ('src/claude_channel.py', 'any_configured', 'appearance', 'package.channel_checks.ChannelError', 1):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/claude_channel.py', 'exchange', 'appearance', 'package.channel_checks.ChannelError()', 1):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/claude_channel.py', 'exchange', 'appearance', 'package.channel_checks.ChannelError()', 2):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/claude_channel.py', 'exchange', 'appearance', 'package.channel_checks.ChannelError()', 3):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/claude_channel.py', 'exchange', 'appearance', 'package.channel_checks.ChannelError()', 4):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/claude_channel.py', 'exchange', 'appearance', 'package.channel_checks.ChannelError()', 5):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/claude_channel.py', 'exchange', 'appearance', 'package.channel_checks.ChannelError()', 6):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/claude_channel.py', 'pinned', 'appearance', 'package.channel_checks.ChannelError()', 1):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/claude_delivery_host.py', 'Attachments.event', 'appearance', 'package.claude_receipts.ModError()', 1):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/claude_delivery_host.py', 'OwnerPin.check', 'appearance', 'codex.MessagingError', 1):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/claude_delivery_host.py', 'OwnerPin.check', 'appearance', 'package.host.RequestStorageError()', 1):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/claude_delivery_host.py', 'OwnerPin.prepare', 'appearance', 'package.host.RequestStorageError()', 1):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/claude_mod.py', '<module>', 'appearance', 'claude.<object>', 1):
        ('one-side', 'Compatibility module object registration/reexport only; importing the object does not acquire delivery storage or invoke a provider.'),
    ('src/codex_transcript.py', '<module>', 'appearance', 'package.codex_transcript.<object>', 1):
        ('one-side', 'Compatibility module object registration/reexport only; importing the object does not acquire delivery storage or invoke a provider.'),
    ('src/continuation_storage.py', '<module>', 'appearance', 'package.continuation_storage.<object>', 1):
        ('one-side', 'Compatibility module object registration/reexport only; importing the object does not acquire delivery storage or invoke a provider.'),
    ('src/continued_chats.py', '<module>', 'appearance', 'package.continued_chats.<object>', 1):
        ('one-side', 'Compatibility module object registration/reexport only; importing the object does not acquire delivery storage or invoke a provider.'),
    ('src/host_protection.py', 'HostProtection', 'appearance', 'protection.HostProtectionOperation', 1):
        ('one-side', 'Canonical protection interface/base or exact StorageViews type identity used for validation; no delivery observation is performed by this type value.'),
    ('src/host_protection.py', 'HostProtection.__init__', 'appearance', 'binding.bridge.lock', 1):
        ('ordered: 4b', 'Actual D lock appearance in the exact nested H-then-D protected observation; raw observation and client routing claims are unchanged.'),
    ('src/host_protection.py', 'HostProtection.__init__', 'appearance', 'package.storage_views.StorageViews', 1):
        ('one-side', 'Canonical protection interface/base or exact StorageViews type identity used for validation; no delivery observation is performed by this type value.'),
    ('src/host_protection.py', 'HostProtection.classified_rows', 'appearance', 'binding.bridge.lock', 1):
        ('ordered: 4b', 'Actual D lock appearance in the exact nested H-then-D protected observation; raw observation and client routing claims are unchanged.'),
    ('src/host_protection.py', 'HostProtection.point', 'appearance', 'binding.bridge.lock', 1):
        ('ordered: 4b', 'Actual D lock appearance in the exact nested H-then-D protected observation; raw observation and client routing claims are unchanged.'),
    ('src/new_chat_folder_chooser_windows.py', 'initial_folder', 'appearance', 'package.windows_paths.drive_type', 1):
        ('one-side', 'Windows drive-type callback used by folder selection only; no delivery storage or host callback.'),
    ('src/officer_messaging.py', 'MessageNotSubmitted', 'appearance', 'codex.MessagingError', 1):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore.__init__', 'appearance', 'package.storage.StorageError', 1):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore.__init__', 'appearance', 'package.storage.StorageError', 2):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore._check_directory_owner', 'appearance', 'shared.directory', 1):
        ('one-side', 'Published directory/readiness cache or composition-presence value only; its cache lock does not protect delivery records.'),
    ('src/officer_messaging.py', 'MessagingStore._check_directory_owner', 'appearance', 'shared.directory.lock', 1):
        ('one-side', 'Published directory/readiness cache or composition-presence value only; its cache lock does not protect delivery records.'),
    ('src/officer_messaging.py', 'MessagingStore._check_owner_slots', 'appearance', 'codex.MessagingError()', 1):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore._check_owner_slots', 'appearance', 'owner_admission.OwnerAdmissionError', 1):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore._control_target', 'appearance', 'codex.MessagingError()', 1):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore._control_target', 'appearance', 'codex.MessagingError()', 2):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore._control_target', 'appearance', 'codex.MessagingError()', 3):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore._control_target', 'appearance', 'codex.MessagingError()', 4):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore._control_target', 'appearance', 'codex.MessagingError()', 5):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore._control_target', 'appearance', 'codex.MessagingError()', 6):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore._control_target', 'appearance', 'codex.MessagingError()', 7):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore._control_target', 'appearance', 'codex.MessagingError()', 8):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore._control_target', 'appearance', 'codex.MessagingError()', 9):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore._control_target', 'appearance', 'codex.MessagingError()', 10):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore._control_target', 'appearance', 'codex.MessagingError()', 11):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore._control_target', 'appearance', 'codex.MessagingError()', 12):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore._control_target', 'appearance', 'codex.MessagingError()', 13):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore._existing_control', 'appearance', 'codex.MessagingError', 1):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore._existing_control', 'appearance', 'codex.MessagingError()', 1):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore._existing_control', 'appearance', 'codex.MessagingError()', 2):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore._existing_control', 'appearance', 'codex.MessagingError()', 3):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore._existing_control', 'appearance', 'codex.MessagingError()', 4):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore._existing_submission', 'appearance', 'codex.MessagingError', 1):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore._existing_submission', 'appearance', 'codex.MessagingError()', 1):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore._existing_submission', 'appearance', 'codex.MessagingError()', 2):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore._existing_submission', 'appearance', 'codex.MessagingError()', 3):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore._existing_submission', 'appearance', 'codex.MessagingError()', 4):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore._existing_submission', 'appearance', 'codex.MessagingError()', 5):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore._existing_submission', 'appearance', 'codex.MessagingError()', 6):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore._existing_submission', 'appearance', 'codex.MessagingError()', 7):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore._legacy_control_completion', 'appearance', 'codex.MessagingError', 1):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore._metadata', 'appearance', 'codex.MessagingError()', 1):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore._prepare_directory_owner', 'appearance', 'peer.PeerRetry', 1):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore._queue_row', 'appearance', 'codex.MessagingError()', 1):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore._reconcile_fulfillments', 'appearance', 'codex.MessagingError', 1):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore._reconcile_fulfillments', 'appearance', 'codex.MessagingError', 2):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore._reconcile_fulfillments', 'appearance', 'owner.ReadUnavailable', 1):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore._refuse_continued', 'appearance', 'codex.MessagingError()', 1):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore._refuse_continued', 'appearance', 'shared.<object>', 1):
        ('one-side', 'Published directory/readiness cache or composition-presence value only; its cache lock does not protect delivery records.'),
    ('src/officer_messaging.py', 'MessagingStore._refuse_continued', 'appearance', 'shared.directory', 1):
        ('one-side', 'Published directory/readiness cache or composition-presence value only; its cache lock does not protect delivery records.'),
    ('src/officer_messaging.py', 'MessagingStore._reject_attachment_reservation', 'appearance', 'codex.MessagingError()', 1):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore._reject_attachment_reservation', 'appearance', 'codex.MessagingError()', 2):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore._reject_attachment_reservation', 'appearance', 'codex.MessagingError()', 3):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore._reject_attachment_reservation', 'appearance', 'codex.MessagingError()', 4):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore._reject_expired_control', 'appearance', 'codex.MessagingError()', 1):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore._release_scanned_at', 'appearance', 'owner.scanned_at', 1):
        ('one-side', 'In-memory owner scan timestamp property; no record read, transaction or delivery lock.'),
    ('src/officer_messaging.py', 'MessagingStore._run', 'appearance', 'owner.ReadUnavailable', 1):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore._target_log', 'appearance', 'codex.MessagingError()', 1):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore._worker_delivery_scope', 'call', 'package.storage_views._crossing_scope', 1):
        ('one-side', 'Return the lazy typed crossing factory only; the separately enumerated consuming With statements acquire its locks.'),
    ('src/officer_messaging.py', 'MessagingStore._worker_maintenance_scope', 'reference', 'binding.bridge.db', 1):
        ('ordered: 4d3', 'D connection context is inherited only from the exact two ordered worker/readiness callers; Shared is inert and this helper is not a generic H entrance.'),
    ('src/officer_messaging.py', 'MessagingStore.antigravity', 'appearance', 'antigravity.setter', 1):
        ('one-side', 'In-memory enable flag or Python property descriptor; no delivery record is reached by this value.'),
    ('src/officer_messaging.py', 'MessagingStore.antigravity', 'appearance', 'shared.<object>', 1):
        ('one-side', 'Published directory/readiness cache or composition-presence value only; its cache lock does not protect delivery records.'),
    ('src/officer_messaging.py', 'MessagingStore.claim_ask', 'appearance', 'codex.MessagingError()', 1):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore.claim_ask', 'appearance', 'codex.MessagingError()', 2):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore.claim_ask', 'appearance', 'codex.MessagingError()', 3):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore.claim_ask', 'appearance', 'codex.MessagingError()', 4):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore.claim_ask', 'appearance', 'codex.MessagingError()', 5):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore.claim_ask', 'appearance', 'codex.MessagingError()', 6):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore.close', 'appearance', 'shared.directory_thread', 1):
        ('one-side', 'Directory worker thread handle used for shutdown/join; no delivery storage acquisition occurs at this appearance.'),
    ('src/officer_messaging.py', 'MessagingStore.close', 'appearance', 'shared.readiness_thread', 1):
        ('one-side', 'Directory worker thread handle used for shutdown/join; no delivery storage acquisition occurs at this appearance.'),
    ('src/officer_messaging.py', 'MessagingStore.codex_app_running', 'appearance', 'codex.app_running', 1):
        ('one-side', 'Native adapter capability/status callable value; execution belongs to the detached native status facade, not delivery persistence.'),
    ('src/officer_messaging.py', 'MessagingStore.codex_available', 'appearance', 'codex.available', 1):
        ('one-side', 'Native adapter capability/status callable value; execution belongs to the detached native status facade, not delivery persistence.'),
    ('src/officer_messaging.py', 'MessagingStore.decide_ask', 'appearance', 'codex.MessagingError()', 1):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore.decide_ask', 'appearance', 'codex.MessagingError()', 2):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore.decide_ask', 'appearance', 'codex.MessagingError()', 3):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore.decide_ask', 'appearance', 'codex.MessagingError()', 4):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore.decide_ask', 'appearance', 'codex.MessagingError()', 5):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore.directory_owner_target', 'appearance', 'codex.MessagingError', 1):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore.directory_owner_target', 'appearance', 'codex.MessagingError', 2):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore.directory_owner_target', 'appearance', 'codex.MessagingError()', 1):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore.directory_owner_target', 'appearance', 'codex.MessagingError()', 2):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore.directory_owner_target', 'appearance', 'codex.MessagingError()', 3):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore.directory_owner_target', 'appearance', 'codex.MessagingError()', 4):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore.directory_owner_target', 'appearance', 'codex.MessagingError()', 5):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore.directory_owner_target', 'appearance', 'codex.MessagingError()', 6):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore.directory_owner_target', 'appearance', 'package.host.RequestStorageError', 1):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore.directory_owner_target', 'appearance', 'peer.PeerError', 1):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore.directory_owner_target', 'appearance', 'peer.PeerError', 2):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore.directory_owner_target', 'appearance', 'peer.PeerError', 3):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore.directory_owner_target', 'appearance', 'peer.PeerRetry', 1):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore.directory_owner_target', 'appearance', 'peer.PeerRetry()', 1):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore.directory_owner_target', 'appearance', 'shared.directory', 1):
        ('one-side', 'Published directory/readiness cache or composition-presence value only; its cache lock does not protect delivery records.'),
    ('src/officer_messaging.py', 'MessagingStore.end_chain', 'appearance', 'codex.MessagingError()', 1):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore.owner_action', 'appearance', 'codex.MessagingError()', 1):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore.owner_action', 'appearance', 'codex.MessagingError()', 2):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore.owner_capabilities', 'appearance', 'codex.MessagingError', 1):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore.owner_capabilities', 'appearance', 'codex.MessagingError', 2):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore.owner_capabilities', 'appearance', 'codex.MessagingError()', 1):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore.owner_capabilities', 'appearance', 'peer.PeerError', 1):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore.snapshot', 'appearance', 'antigravity.<object>', 1):
        ('one-side', 'Antigravity adapter presence/cache guard before its separately listed status read; no SQL or crossing is entered by this value.'),
    ('src/officer_messaging.py', 'MessagingStore.start', 'appearance', 'shared.enabled', 1):
        ('one-side', 'In-memory enable flag or Python property descriptor; no delivery record is reached by this value.'),
    ('src/officer_messaging.py', 'MessagingStore.submit', 'appearance', 'codex.MessagingError()', 1):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore.submit', 'appearance', 'codex.MessagingError()', 2):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore.submit', 'appearance', 'codex.MessagingError()', 3):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore.submit', 'appearance', 'codex.MessagingError()', 4):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore.submit', 'appearance', 'codex.MessagingError()', 5):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore.submit', 'appearance', 'codex.MessagingError()', 6):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore.submit', 'appearance', 'owner_admission.OwnerAdmissionError', 1):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore.submit', 'appearance', 'peer.PeerError', 1):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore.submit_control', 'appearance', 'codex.MessagingError', 1):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore.submit_control', 'appearance', 'codex.MessagingError', 2):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore.submit_control', 'appearance', 'codex.MessagingError()', 1):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore.submit_control', 'appearance', 'codex.MessagingError()', 2):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore.submit_control', 'appearance', 'codex.MessagingError()', 3):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore.submit_control', 'appearance', 'codex.MessagingError()', 4):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore.submit_control', 'appearance', 'codex.MessagingError()', 5):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore.tick', 'appearance', 'package.host.RequestStorageError', 1):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore.tick', 'appearance', 'package.host.RequestStorageError', 2):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore.tick', 'appearance', 'package.host.RequestStorageError', 3):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore.tick', 'appearance', 'package.host.RequestStorageError', 4):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore.tick', 'appearance', 'peer.PeerError()', 1):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore.tick', 'appearance', 'peer.PeerRetry', 1):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore.tick', 'appearance', 'peer.PeerRetry', 2):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'MessagingStore.tick', 'appearance', 'shared.enabled', 1):
        ('one-side', 'In-memory enable flag or Python property descriptor; no delivery record is reached by this value.'),
    ('src/officer_messaging.py', '_Requests.put', 'appearance', 'package.host.RequestStorageError()', 1):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', '_Requests.rows', 'appearance', 'package.host.RequestStorageError()', 1):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', '_Requests.save', 'appearance', 'package.host.RequestStorageError()', 1):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', '_Requests.writer', 'appearance', 'package.host.RequestStorageError()', 1):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'validate_question', 'appearance', 'codex.MessagingError()', 1):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'validate_question', 'appearance', 'codex.MessagingError()', 2):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'validate_target', 'appearance', 'codex.MessagingError()', 1):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'validate_target', 'appearance', 'codex.MessagingError()', 2):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_messaging.py', 'validate_target', 'appearance', 'codex.MessagingError()', 3):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/officer_move_preflight.py', '_object', 'appearance', 'package.move_preflight.PreflightDamaged()', 1):
        ('open: later', 'Dormant move inspection value or refusal; only an explicit offline inspection caller can use it in builds 6-9.'),
    ('src/officer_move_preflight.py', '_object', 'appearance', 'package.move_preflight.PreflightDamaged()', 2):
        ('open: later', 'Dormant move inspection value or refusal; only an explicit offline inspection caller can use it in builds 6-9.'),
    ('src/officer_move_preflight.py', 'inspection_window', 'appearance', 'package.move_preflight.PreflightUnavailable()', 1):
        ('open: later', 'Dormant move inspection value or refusal; only an explicit offline inspection caller can use it in builds 6-9.'),
    ('src/officer_move_preflight.py', 'read_host_facts', 'appearance', 'package.move_preflight.HostFacts()', 1):
        ('open: later', 'Dormant move inspection value or refusal; only an explicit offline inspection caller can use it in builds 6-9.'),
    ('src/officer_move_preflight.py', 'read_host_facts', 'appearance', 'package.move_preflight.PreflightDamaged', 1):
        ('open: later', 'Dormant move inspection preserves the distinction between invalid contents and read failures.'),
    ('src/officer_move_preflight.py', 'read_host_facts', 'appearance', 'package.move_preflight.PreflightUnavailable()', 1):
        ('open: later', 'Dormant move inspection value or refusal; only an explicit offline inspection caller can use it in builds 6-9.'),
    ('src/officer_move_preflight.py', 'read_host_facts', 'appearance', 'package.move_preflight.PreflightDamaged()', 1):
        ('open: later', 'Dormant move inspection value or refusal; only an explicit offline inspection caller can use it in builds 6-9.'),
    ('src/officer_move_preflight.py', 'read_host_facts', 'appearance', 'package.move_preflight.PreflightDamaged()', 2):
        ('open: later', 'Dormant move inspection value or refusal; only an explicit offline inspection caller can use it in builds 6-9.'),
    ('src/officer_move_preflight.py', 'read_host_facts', 'appearance', 'package.move_preflight.PreflightDamaged()', 3):
        ('open: later', 'Dormant move inspection value or refusal; only an explicit offline inspection caller can use it in builds 6-9.'),
    ('src/officer_move_preflight.py', 'read_host_facts.add', 'appearance', 'package.move_preflight.PreflightDamaged()', 1):
        ('open: later', 'Dormant move inspection value or refusal; only an explicit offline inspection caller can use it in builds 6-9.'),
    ('src/officer_owner_admission.py', 'HostAdmissions._check_id', 'appearance', 'owner_protocol.id', 1):
        ('open: 5a', 'Dormant owner admission/mirror protocol value or client lock; no production import activates this route before owner wiring in 5a.'),
    ('src/officer_owner_admission.py', 'HostAdmissions._stage', 'appearance', 'owner_protocol.ProtocolError()', 1):
        ('open: 5a', 'Dormant owner admission/mirror protocol value or client lock; no production import activates this route before owner wiring in 5a.'),
    ('src/officer_owner_admission.py', 'HostAdmissions._stage', 'appearance', 'owner_protocol.digest', 1):
        ('open: 5a', 'Dormant owner admission/mirror protocol value or client lock; no production import activates this route before owner wiring in 5a.'),
    ('src/officer_owner_admission.py', 'HostAdmissions._stage', 'appearance', 'owner_protocol.id', 1):
        ('open: 5a', 'Dormant owner admission/mirror protocol value or client lock; no production import activates this route before owner wiring in 5a.'),
    ('src/officer_owner_admission.py', 'HostAdmissions._stage', 'appearance', 'owner_protocol.id', 2):
        ('open: 5a', 'Dormant owner admission/mirror protocol value or client lock; no production import activates this route before owner wiring in 5a.'),
    ('src/officer_owner_admission.py', 'HostAdmissions._stage', 'appearance', 'owner_protocol.row', 1):
        ('open: 5a', 'Dormant owner admission/mirror protocol value or client lock; no production import activates this route before owner wiring in 5a.'),
    ('src/officer_owner_admission.py', 'HostAdmissions._stage', 'appearance', 'owner_protocol.row', 2):
        ('open: 5a', 'Dormant owner admission/mirror protocol value or client lock; no production import activates this route before owner wiring in 5a.'),
    ('src/officer_owner_admission.py', 'HostAdmissions._writer', 'appearance', 'owner_protocol.ProtocolError()', 1):
        ('open: 5a', 'Dormant owner admission/mirror protocol value or client lock; no production import activates this route before owner wiring in 5a.'),
    ('src/officer_owner_admission.py', 'HostAdmissions.begin', 'appearance', 'owner_protocol.Identity', 1):
        ('open: 5a', 'Dormant owner admission/mirror protocol value or client lock; no production import activates this route before owner wiring in 5a.'),
    ('src/officer_owner_admission.py', 'HostAdmissions.begin', 'appearance', 'owner_protocol.ProtocolError()', 1):
        ('open: 5a', 'Dormant owner admission/mirror protocol value or client lock; no production import activates this route before owner wiring in 5a.'),
    ('src/officer_owner_admission.py', 'HostAdmissions.begin', 'appearance', 'owner_protocol.ProtocolError()', 2):
        ('open: 5a', 'Dormant owner admission/mirror protocol value or client lock; no production import activates this route before owner wiring in 5a.'),
    ('src/officer_owner_admission.py', 'HostAdmissions.prepare', 'appearance', 'owner_protocol.Identity()', 1):
        ('open: 5a', 'Dormant owner admission/mirror protocol value or client lock; no production import activates this route before owner wiring in 5a.'),
    ('src/officer_owner_admission.py', 'HostAdmissions.prepare', 'appearance', 'owner_protocol.ProtocolError()', 1):
        ('open: 5a', 'Dormant owner admission/mirror protocol value or client lock; no production import activates this route before owner wiring in 5a.'),
    ('src/officer_owner_admission.py', 'HostAdmissions.recover', 'appearance', 'owner_client.lock', 1):
        ('open: 5a', 'Dormant owner admission/mirror protocol value or client lock; no production import activates this route before owner wiring in 5a.'),
    ('src/officer_owner_admission.py', 'HostAdmissions.recover', 'appearance', 'owner_protocol.ProtocolError', 1):
        ('open: 5a', 'Dormant owner admission/mirror protocol value or client lock; no production import activates this route before owner wiring in 5a.'),
    ('src/officer_owner_admission.py', 'HostAdmissions.recover', 'appearance', 'owner_protocol.ProtocolError', 2):
        ('open: 5a', 'Dormant owner admission/mirror protocol value or client lock; no production import activates this route before owner wiring in 5a.'),
    ('src/officer_owner_admission.py', 'HostAdmissions.recover', 'appearance', 'owner_protocol.ProtocolError()', 1):
        ('open: 5a', 'Dormant owner admission/mirror protocol value or client lock; no production import activates this route before owner wiring in 5a.'),
    ('src/officer_owner_admission.py', 'HostAdmissions.recover', 'appearance', 'owner_protocol.ProtocolError()', 2):
        ('open: 5a', 'Dormant owner admission/mirror protocol value or client lock; no production import activates this route before owner wiring in 5a.'),
    ('src/officer_owner_admission.py', 'HostAdmissions.recover', 'appearance', 'owner_protocol.ProtocolError()', 3):
        ('open: 5a', 'Dormant owner admission/mirror protocol value or client lock; no production import activates this route before owner wiring in 5a.'),
    ('src/officer_owner_admission.py', 'HostAdmissions.settle', 'appearance', 'owner_client.lock', 1):
        ('open: 5a', 'Dormant owner admission/mirror protocol value or client lock; no production import activates this route before owner wiring in 5a.'),
    ('src/officer_owner_admission.py', 'HostAdmissions.settle', 'appearance', 'owner_protocol.ProtocolError()', 1):
        ('open: 5a', 'Dormant owner admission/mirror protocol value or client lock; no production import activates this route before owner wiring in 5a.'),
    ('src/officer_owner_admission.py', 'HostAdmissions.settle', 'appearance', 'owner_protocol.ProtocolError()', 2):
        ('open: 5a', 'Dormant owner admission/mirror protocol value or client lock; no production import activates this route before owner wiring in 5a.'),
    ('src/officer_owner_admission.py', 'HostAdmissions.settle', 'appearance', 'owner_protocol.ProtocolError()', 3):
        ('open: 5a', 'Dormant owner admission/mirror protocol value or client lock; no production import activates this route before owner wiring in 5a.'),
    ('src/officer_owner_admission.py', 'HostAdmissions.settle', 'appearance', 'owner_protocol.ProtocolError()', 4):
        ('open: 5a', 'Dormant owner admission/mirror protocol value or client lock; no production import activates this route before owner wiring in 5a.'),
    ('src/officer_owner_admission.py', 'HostAdmissions.transport_failed', 'appearance', 'owner_protocol.ProtocolError()', 1):
        ('open: 5a', 'Dormant owner admission/mirror protocol value or client lock; no production import activates this route before owner wiring in 5a.'),
    ('src/officer_owner_admission.py', 'initialize', 'appearance', 'owner_protocol.ProtocolError()', 1):
        ('open: 5a', 'Dormant owner admission/mirror protocol value or client lock; no production import activates this route before owner wiring in 5a.'),
    ('src/officer_owner_mirror.py', 'HostMirror.refresh', 'appearance', 'owner_client.lock', 1):
        ('open: 5a', 'Dormant owner admission/mirror protocol value or client lock; no production import activates this route before owner wiring in 5a.'),
    ('src/officer_owner_mirror.py', '_row', 'appearance', 'owner_protocol.RecordError', 1):
        ('open: 5a', 'Dormant owner admission/mirror protocol value or client lock; no production import activates this route before owner wiring in 5a.'),
    ('src/officer_wake.py', 'tick', 'appearance', 'peer.PeerError', 1):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/peer_admin_host.py', 'handle_http', 'appearance', 'owner.dismiss_waiting', 1):
        ('ordered: 4d1', 'Fixed owner action dispatch-table callable; exact split core/H dispatch topology and owner component entrances are pinned; only named 5a1 core calls and Open route through the stable endpoint, while the H-owned verifier and 5b persistence remain explicit.'),
    ('src/peer_admin_host.py', 'handle_http', 'appearance', 'owner.held', 1):
        ('ordered: 4d1', 'Fixed owner action dispatch-table callable; exact split core/H dispatch topology and owner component entrances are pinned; only named 5a1 core calls and Open route through the stable endpoint, while the H-owned verifier and 5b persistence remain explicit.'),
    ('src/peer_admin_host.py', 'handle_http', 'appearance', 'owner.inspect', 1):
        ('ordered: 4d1', 'Fixed owner action dispatch-table callable; exact split core/H dispatch topology and owner component entrances are pinned; only named 5a1 core calls and Open route through the stable endpoint, while the H-owned verifier and 5b persistence remain explicit.'),
    ('src/peer_admin_host.py', 'handle_http', 'appearance', 'owner.open_waiting', 1):
        ('ordered: 4d1', 'Fixed owner action dispatch-table callable; exact split core/H dispatch topology and owner component entrances are pinned; only named 5a1 core calls and Open route through the stable endpoint, while the H-owned verifier and 5b persistence remain explicit.'),
    ('src/peer_admin_host.py', 'handle_http', 'appearance', 'owner.retire', 1):
        ('ordered: 4d1', 'Fixed owner action dispatch-table callable; exact split core/H dispatch topology and owner component entrances are pinned; only named 5a1 core calls and Open route through the stable endpoint, while the H-owned verifier and 5b persistence remain explicit.'),
    ('src/peer_admin_host.py', 'handle_http', 'appearance', 'owner.waiting', 1):
        ('ordered: 4d1', 'Fixed owner action dispatch-table callable; exact split core/H dispatch topology and owner component entrances are pinned; only named 5a1 core calls and Open route through the stable endpoint, while the H-owned verifier and 5b persistence remain explicit.'),
    ('src/peer_admin_host.py', 'handle_http', 'appearance', 'peer.PeerError', 1):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/peer_admin_host.py', 'handle_http', 'appearance', 'peer.PeerError()', 1):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/peer_admin_host.py', 'handle_http', 'appearance', 'peer.PeerError()', 2):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/peer_admin_host.py', 'handle_http', 'appearance', 'peer.PeerError()', 3):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/peer_admin_host.py', 'handle_http', 'appearance', 'peer.PeerError()', 4):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/peer_admin_host.py', 'handle_http', 'appearance', 'peer.PeerError()', 5):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/peer_admin_host.py', 'handle_http', 'appearance', 'peer.PeerError()', 6):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/peer_bridge.py', '<module>', 'appearance', 'peer.<object>', 1):
        ('one-side', 'Compatibility module object registration/reexport only; importing the object does not acquire delivery storage or invoke a provider.'),
    ('src/peer_inbox.py', '<module>', 'appearance', 'inbox.<object>', 1):
        ('one-side', 'Compatibility module object registration/reexport only; importing the object does not acquire delivery storage or invoke a provider.'),
    ('src/peer_lifecycle.py', '<module>', 'appearance', 'lifecycle.<object>', 1):
        ('one-side', 'Compatibility module object registration/reexport only; importing the object does not acquire delivery storage or invoke a provider.'),
    ('src/peer_progress.py', '<module>', 'appearance', 'progress.<object>', 1):
        ('one-side', 'Compatibility module object registration/reexport only; importing the object does not acquire delivery storage or invoke a provider.'),
    ('src/peer_recovery.py', '<module>', 'appearance', 'package.peer_recovery.<object>', 1):
        ('one-side', 'Compatibility module object registration/reexport only; importing the object does not acquire delivery storage or invoke a provider.'),
    ('src/peer_reply_delivery.py', '<module>', 'appearance', 'reply.<object>', 1):
        ('one-side', 'Compatibility module object registration/reexport only; importing the object does not acquire delivery storage or invoke a provider.'),
    ('src/private_storage.py', '<module>', 'appearance', 'package.private_storage.<object>', 1):
        ('one-side', 'Compatibility module object registration/reexport only; importing the object does not acquire delivery storage or invoke a provider.'),
    ('src/server.py', 'H.do_POST', 'appearance', 'claude.ModError', 1):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/server.py', 'H.do_POST', 'appearance', 'claude.ModError', 2):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/server.py', 'H.do_POST', 'appearance', 'claude.ModError()', 1):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/server.py', 'H.do_POST', 'appearance', 'peer.PeerError', 1):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/server.py', 'H.do_POST', 'appearance', 'peer.PeerError()', 1):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/server.py', 'H.do_POST', 'appearance', 'shared.enabled', 1):
        ('one-side', 'In-memory enable flag or Python property descriptor; no delivery record is reached by this value.'),
    ('src/server.py', 'configure_shared_directory', 'appearance', 'shared.readiness_snapshot', 1):
        ('one-side', 'Published directory/readiness cache or composition-presence value only; its cache lock does not protect delivery records.'),
    ('src/server.py', 'configure_shared_directory.capture', 'appearance', 'shared.readiness_snapshot', 1):
        ('one-side', 'Published directory/readiness cache or composition-presence value only; its cache lock does not protect delivery records.'),
    ('src/server.py', 'configure_shared_directory.factory', 'appearance', 'shared.readiness_snapshot', 1):
        ('one-side', 'Published directory/readiness cache or composition-presence value only; its cache lock does not protect delivery records.'),
    ('src/server.py', 'continuation_snapshot', 'appearance', 'shared.<object>', 1):
        ('one-side', 'Published directory/readiness cache or composition-presence value only; its cache lock does not protect delivery records.'),
    ('src/server.py', 'continuation_snapshot', 'appearance', 'shared.directory', 1):
        ('one-side', 'Published directory/readiness cache or composition-presence value only; its cache lock does not protect delivery records.'),
    ('src/server.py', 'officer_message_target', 'appearance', 'peer.PeerError', 1):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/server.py', 'officer_message_target', 'appearance', 'peer.PeerError', 2):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/server.py', 'officer_message_target', 'appearance', 'shared.<object>', 1):
        ('one-side', 'Published directory/readiness cache or composition-presence value only; its cache lock does not protect delivery records.'),
    ('src/server.py', 'officer_message_target', 'appearance', 'shared.<object>', 2):
        ('one-side', 'Published directory/readiness cache or composition-presence value only; its cache lock does not protect delivery records.'),
    ('src/server.py', 'officer_message_target', 'appearance', 'shared.directory', 1):
        ('one-side', 'Published directory/readiness cache or composition-presence value only; its cache lock does not protect delivery records.'),
    ('src/server.py', 'officer_message_target', 'appearance', 'shared.directory', 2):
        ('one-side', 'Published directory/readiness cache or composition-presence value only; its cache lock does not protect delivery records.'),
    ('src/server.py', 'owner_target_call', 'appearance', 'shared.directory', 1):
        ('one-side', 'Published directory/readiness cache or composition-presence value only; its cache lock does not protect delivery records.'),
    ('src/server.py', 'shared_directory_snapshot', 'appearance', 'antigravity.<object>', 1):
        ('one-side', 'Antigravity adapter presence/cache guard before its separately listed status read; no SQL or crossing is entered by this value.'),
    ('src/managed_claude_http.py', 'handle_http', 'argument', 'package.split_requests.SplitNotReady()', 1):
        ('one-side', 'Exact zero-argument unavailable error value only; no delivery read, write, lock or transaction is entered by this constructor.'),
    ('src/managed_claude_http.py', 'handle_http', 'argument', 'package.split_requests.SplitNotReady()', 2):
        ('one-side', 'Exact zero-argument unavailable error value only; no delivery read, write, lock or transaction is entered by this constructor.'),
    ('src/managed_claude_http.py', 'handle_http', 'call', 'package.split_requests.SplitNotReady', 1):
        ('one-side', 'Exact zero-argument unavailable error value only; no delivery read, write, lock or transaction is entered by this constructor.'),
    ('src/managed_claude_http.py', 'handle_http', 'call', 'package.split_requests.SplitNotReady', 2):
        ('one-side', 'Exact zero-argument unavailable error value only; no delivery read, write, lock or transaction is entered by this constructor.'),




    ('src/officer_messaging.py', 'MessagingStore._save', 'appearance', 'package.split_requests.SplitNotReady()', 1):
        ('one-side', 'Exact zero-argument unavailable error value only; no delivery read, write, lock or transaction is entered by this constructor.'),
    ('src/officer_messaging.py', 'MessagingStore._save', 'call', 'package.split_requests.SplitNotReady', 1):
        ('one-side', 'Exact zero-argument unavailable error value only; no delivery read, write, lock or transaction is entered by this constructor.'),
    ('src/officer_messaging.py', 'MessagingStore.submit', 'argument', 'package.split_requests.SplitNotReady()', 1):
        ('one-side', 'Exact zero-argument unavailable error value only; no delivery read, write, lock or transaction is entered by this constructor.'),
    ('src/officer_messaging.py', 'MessagingStore.submit', 'call', 'package.split_requests.SplitNotReady', 1):
        ('one-side', 'Exact zero-argument unavailable error value only; no delivery read, write, lock or transaction is entered by this constructor.'),


    ('src/officer_messaging.py', '_Reservation.owner_slots', 'appearance', 'package.split_requests.SplitNotReady()', 1):
        ('one-side', 'Exact zero-argument unavailable error value only; no delivery read, write, lock or transaction is entered by this constructor.'),
    ('src/officer_messaging.py', '_Reservation.owner_slots', 'call', 'package.split_requests.SplitNotReady', 1):
        ('one-side', 'Exact zero-argument unavailable error value only; no delivery read, write, lock or transaction is entered by this constructor.'),


    ('src/server.py', 'officer_retry_admission', 'argument', 'package.split_requests.SplitNotReady()', 1):
        ('one-side', 'Exact zero-argument unavailable error value only; no delivery read, write, lock or transaction is entered by this constructor.'),
    ('src/server.py', 'officer_retry_admission', 'call', 'package.split_requests.SplitNotReady', 1):
        ('one-side', 'Exact zero-argument unavailable error value only; no delivery read, write, lock or transaction is entered by this constructor.'),
    ('src/managed_claude_http.py', 'handle_http', 'argument', 'codex.MessagingError()', 1):
        ('one-side', 'Exact unavailable error wrapper or scalar HTTP status propagated through the two existing response helpers; no delivery state or transaction authority.'),
    ('src/managed_claude_http.py', 'handle_http', 'argument', 'codex.MessagingError()', 2):
        ('one-side', 'Exact unavailable error wrapper or scalar HTTP status propagated through the two existing response helpers; no delivery state or transaction authority.'),
    ('src/managed_claude_http.py', 'handle_http', 'argument', 'codex.status', 1):
        ('one-side', 'Exact unavailable error wrapper or scalar HTTP status propagated through the two existing response helpers; no delivery state or transaction authority.'),
    ('src/managed_claude_http.py', 'handle_http', 'argument', 'codex.status', 2):
        ('one-side', 'Exact unavailable error wrapper or scalar HTTP status propagated through the two existing response helpers; no delivery state or transaction authority.'),
    ('src/managed_claude_http.py', 'handle_http', 'call', 'codex.MessagingError', 1):
        ('one-side', 'Exact unavailable error wrapper or scalar HTTP status propagated through the two existing response helpers; no delivery state or transaction authority.'),
    ('src/managed_claude_http.py', 'handle_http', 'call', 'codex.MessagingError', 2):
        ('one-side', 'Exact unavailable error wrapper or scalar HTTP status propagated through the two existing response helpers; no delivery state or transaction authority.'),
    ('src/managed_claude_http.py', 'handle_http', 'reference', 'codex.status', 1):
        ('one-side', 'Exact unavailable error wrapper or scalar HTTP status propagated through the two existing response helpers; no delivery state or transaction authority.'),
    ('src/managed_claude_http.py', 'handle_http', 'reference', 'codex.status', 2):
        ('one-side', 'Exact unavailable error wrapper or scalar HTTP status propagated through the two existing response helpers; no delivery state or transaction authority.'),
    ('src/managed_claude_http.py', 'handle_http.error', 'argument', 'codex.status', 1):
        ('one-side', 'Exact unavailable error wrapper or scalar HTTP status propagated through the two existing response helpers; no delivery state or transaction authority.'),
    ('src/managed_claude_http.py', 'handle_http.reply', 'argument', 'codex.status', 1):
        ('one-side', 'Exact unavailable error wrapper or scalar HTTP status propagated through the two existing response helpers; no delivery state or transaction authority.'),
    ('src/officer_messaging.py', 'MessagingStore.submit', 'appearance', 'codex.MessagingError()', 7):
        ('one-side', 'Existing error constructor/value whose occurrence shifts after the split refusal; arguments and shared behavior are unchanged.'),
    ('src/officer_messaging.py', 'MessagingStore.submit', 'call', 'codex.MessagingError', 7):
        ('one-side', 'Existing error constructor/value whose occurrence shifts after the split refusal; arguments and shared behavior are unchanged.'),



    # Exact C2 source-classified entries; no module-wide permission.
    ('src/officer_messaging.py', 'MessagingStore._count_split_result', 'appearance', 'package.split_requests.SplitNotReady()', 1):
        ('one-side', 'Fixed unavailable exception type, construction or translation only; this value grants no body access, write, transaction or lock acquisition.'),
    ('src/officer_messaging.py', 'MessagingStore._count_split_result', 'call', 'package.split_requests.SplitNotReady', 1):
        ('one-side', 'Fixed unavailable exception type, construction or translation only; this value grants no body access, write, transaction or lock acquisition.'),
    ('src/officer_messaging.py', 'MessagingStore._rows', 'appearance', 'package.split_requests.SplitNotReady', 1):
        ('one-side', 'Fixed unavailable exception type, construction or translation only; this value grants no body access, write, transaction or lock acquisition.'),
    ('src/officer_messaging.py', 'MessagingStore._save', 'appearance', 'package.split_requests.SplitNotReady', 1):
        ('one-side', 'Fixed unavailable exception type, construction or translation only; this value grants no body access, write, transaction or lock acquisition.'),
    ('src/officer_messaging.py', 'MessagingStore._save', 'appearance', 'package.split_requests.SplitNotReady()', 2):
        ('one-side', 'Fixed unavailable exception type, construction or translation only; this value grants no body access, write, transaction or lock acquisition.'),
    ('src/officer_messaging.py', 'MessagingStore._save', 'call', 'package.split_requests.SplitNotReady', 2):
        ('one-side', 'Fixed unavailable exception type, construction or translation only; this value grants no body access, write, transaction or lock acquisition.'),
    ('src/officer_messaging.py', 'MessagingStore._split_requests', 'appearance', 'binding.bridge.db', 1):
        ('ordered: 5b2', 'Exact explicitly split lazy factory: binding comparisons and the sole unit construction occur under H then D; shared mode constructs nothing.'),
    ('src/officer_messaging.py', 'MessagingStore._split_requests', 'appearance', 'binding.bridge.db', 2):
        ('ordered: 5b2', 'Exact explicitly split lazy factory: binding comparisons and the sole unit construction occur under H then D; shared mode constructs nothing.'),
    ('src/officer_messaging.py', 'MessagingStore._split_requests', 'appearance', 'binding.bridge.lock', 1):
        ('ordered: 5b2', 'Exact explicitly split lazy factory: binding comparisons and the sole unit construction occur under H then D; shared mode constructs nothing.'),
    ('src/officer_messaging.py', 'MessagingStore._split_requests', 'appearance', 'binding.bridge.lock', 2):
        ('ordered: 5b2', 'Exact explicitly split lazy factory: binding comparisons and the sole unit construction occur under H then D; shared mode constructs nothing.'),
    ('src/officer_messaging.py', 'MessagingStore._split_requests', 'appearance', 'binding.bridge.lock', 3):
        ('ordered: 5b2', 'Exact explicitly split lazy factory: binding comparisons and the sole unit construction occur under H then D; shared mode constructs nothing.'),
    ('src/officer_messaging.py', 'MessagingStore._split_requests', 'appearance', 'package.split_requests.SplitNotReady()', 1):
        ('one-side', 'Fixed unavailable exception type, construction or translation only; this value grants no body access, write, transaction or lock acquisition.'),
    ('src/officer_messaging.py', 'MessagingStore._split_requests', 'appearance', 'package.split_requests.SplitNotReady()', 2):
        ('one-side', 'Fixed unavailable exception type, construction or translation only; this value grants no body access, write, transaction or lock acquisition.'),
    ('src/officer_messaging.py', 'MessagingStore._split_requests', 'appearance', 'package.split_requests.SplitRequestStore()', 1):
        ('ordered: 5b2', 'Exact explicitly split lazy factory: binding comparisons and the sole unit construction occur under H then D; shared mode constructs nothing.'),
    ('src/officer_messaging.py', 'MessagingStore._split_requests', 'appearance', 'package.split_requests.SplitRequestStore()', 2):
        ('ordered: 5b2', 'Exact explicitly split lazy factory: binding comparisons and the sole unit construction occur under H then D; shared mode constructs nothing.'),
    ('src/officer_messaging.py', 'MessagingStore._split_requests', 'appearance', 'package.split_requests.views.host.db', 1):
        ('ordered: 5b2', 'Exact explicitly split lazy factory: binding comparisons and the sole unit construction occur under H then D; shared mode constructs nothing.'),
    ('src/officer_messaging.py', 'MessagingStore._split_requests', 'appearance', 'package.split_requests.views.host.lock', 1):
        ('ordered: 5b2', 'Exact explicitly split lazy factory: binding comparisons and the sole unit construction occur under H then D; shared mode constructs nothing.'),
    ('src/officer_messaging.py', 'MessagingStore._split_requests', 'call', 'package.split_requests.SplitNotReady', 1):
        ('one-side', 'Fixed unavailable exception type, construction or translation only; this value grants no body access, write, transaction or lock acquisition.'),
    ('src/officer_messaging.py', 'MessagingStore._split_requests', 'call', 'package.split_requests.SplitNotReady', 2):
        ('one-side', 'Fixed unavailable exception type, construction or translation only; this value grants no body access, write, transaction or lock acquisition.'),
    ('src/officer_messaging.py', 'MessagingStore._split_requests', 'call', 'package.split_requests.SplitRequestStore', 1):
        ('ordered: 5b2', 'Exact explicitly split lazy factory: binding comparisons and the sole unit construction occur under H then D; shared mode constructs nothing.'),
    ('src/officer_messaging.py', 'MessagingStore._split_requests', 'reference', 'binding.bridge.db', 1):
        ('ordered: 5b2', 'Exact explicitly split lazy factory: binding comparisons and the sole unit construction occur under H then D; shared mode constructs nothing.'),
    ('src/officer_messaging.py', 'MessagingStore._split_requests', 'reference', 'binding.bridge.db', 2):
        ('ordered: 5b2', 'Exact explicitly split lazy factory: binding comparisons and the sole unit construction occur under H then D; shared mode constructs nothing.'),
    ('src/officer_messaging.py', 'MessagingStore._split_requests', 'reference', 'binding.bridge.lock', 1):
        ('ordered: 5b2', 'Exact explicitly split lazy factory: binding comparisons and the sole unit construction occur under H then D; shared mode constructs nothing.'),
    ('src/officer_messaging.py', 'MessagingStore._split_requests', 'reference', 'binding.bridge.lock', 2):
        ('ordered: 5b2', 'Exact explicitly split lazy factory: binding comparisons and the sole unit construction occur under H then D; shared mode constructs nothing.'),
    ('src/officer_messaging.py', 'MessagingStore._split_requests', 'reference', 'binding.bridge.lock', 3):
        ('ordered: 5b2', 'Exact explicitly split lazy factory: binding comparisons and the sole unit construction occur under H then D; shared mode constructs nothing.'),
    ('src/officer_messaging.py', 'MessagingStore._split_requests', 'reference', 'package.split_requests.views.host.db', 1):
        ('ordered: 5b2', 'Exact explicitly split lazy factory: binding comparisons and the sole unit construction occur under H then D; shared mode constructs nothing.'),
    ('src/officer_messaging.py', 'MessagingStore._split_requests', 'reference', 'package.split_requests.views.host.lock', 1):
        ('ordered: 5b2', 'Exact explicitly split lazy factory: binding comparisons and the sole unit construction occur under H then D; shared mode constructs nothing.'),
    ('src/officer_messaging.py', 'MessagingStore._split_unavailable', 'appearance', 'owner.ReadUnavailable()', 1):
        ('one-side', 'Fixed unavailable exception type, construction or translation only; this value grants no body access, write, transaction or lock acquisition.'),
    ('src/officer_messaging.py', 'MessagingStore._split_unavailable', 'argument', 'package.split_requests.SplitNotReady()', 1):
        ('one-side', 'Fixed unavailable exception type, construction or translation only; this value grants no body access, write, transaction or lock acquisition.'),
    ('src/officer_messaging.py', 'MessagingStore._split_unavailable', 'call', 'owner.ReadUnavailable', 1):
        ('one-side', 'Fixed unavailable exception type, construction or translation only; this value grants no body access, write, transaction or lock acquisition.'),
    ('src/officer_messaging.py', 'MessagingStore._split_unavailable', 'call', 'package.split_requests.SplitNotReady', 1):
        ('one-side', 'Fixed unavailable exception type, construction or translation only; this value grants no body access, write, transaction or lock acquisition.'),
    ('src/officer_messaging.py', 'MessagingStore._worker_current', 'appearance', 'package.split_requests.SplitNotReady', 1):
        ('one-side', 'Fixed unavailable exception type, construction or translation only; this value grants no body access, write, transaction or lock acquisition.'),
    ('src/officer_messaging.py', 'MessagingStore._worker_current', 'appearance', 'package.split_requests.SplitNotReady()', 1):
        ('one-side', 'Fixed unavailable exception type, construction or translation only; this value grants no body access, write, transaction or lock acquisition.'),
    ('src/officer_messaging.py', 'MessagingStore._worker_current', 'call', 'owner_host.protected_record', 1):
        ('ordered: 5b2', 'The current split body uses the protected-record wrapper inside the existing H-before-D worker scope; shared lookup remains unchanged.'),
    ('src/officer_messaging.py', 'MessagingStore._worker_current', 'call', 'package.split_requests.SplitNotReady', 1):
        ('one-side', 'Fixed unavailable exception type, construction or translation only; this value grants no body access, write, transaction or lock acquisition.'),
    ('src/officer_messaging.py', 'MessagingStore._worker_maintenance_scope', 'appearance', 'package.split_requests.SplitNotReady', 1):
        ('one-side', 'Fixed unavailable exception type, construction or translation only; this value grants no body access, write, transaction or lock acquisition.'),
    ('src/officer_messaging.py', 'MessagingStore._worker_maintenance_scope', 'argument', 'binding.bridge.db', 1):
        ('ordered: 5b2', 'The exact two already-ordered maintenance parents select the named D split context, which refuses an existing writer before entering SQLite.'),
    ('src/officer_messaging.py', 'MessagingStore._worker_maintenance_scope', 'call', 'records.DeliveryRecords._borrowed', 1):
        ('ordered: 5b2', 'The exact two already-ordered maintenance parents select the named D split context, which refuses an existing writer before entering SQLite.'),
    ('src/officer_messaging.py', 'MessagingStore._worker_maintenance_scope', 'call', 'records.claude_connection_context', 1):
        ('ordered: 5b2', 'The exact two already-ordered maintenance parents select the named D split context, which refuses an existing writer before entering SQLite.'),
    ('src/officer_messaging.py', 'MessagingStore.delivery_record', 'appearance', 'package.split_requests.SplitNotReady', 1):
        ('one-side', 'Fixed unavailable exception type, construction or translation only; this value grants no body access, write, transaction or lock acquisition.'),
    ('src/officer_messaging.py', 'MessagingStore.delivery_record', 'call', 'binding.bridge.lock.acquire', 1):
        ('ordered: 5b2', 'Exact nonblocking H-first/D-second read; both acquisitions precede the cold factory and release in reverse order.'),
    ('src/officer_messaging.py', 'MessagingStore.delivery_record', 'call', 'binding.bridge.lock.release', 1):
        ('ordered: 5b2', 'Exact nonblocking H-first/D-second read; both acquisitions precede the cold factory and release in reverse order.'),
    ('src/officer_messaging.py', 'MessagingStore.tick', 'appearance', 'binding.bridge.db', 1):
        ('ordered: 5b2', 'Inbox cleanup borrows D only inside the existing ordered maintenance transaction; shared statement order remains unchanged.'),
    ('src/officer_messaging.py', 'MessagingStore.tick', 'reference', 'binding.bridge.db', 1):
        ('ordered: 5b2', 'Inbox cleanup borrows D only inside the existing ordered maintenance transaction; shared statement order remains unchanged.'),
    ('src/officer_messaging.py', '_Requests.write_in', 'appearance', 'package.host.RequestStorageError()', 1):
        ('one-side', 'Fixed unavailable exception type, construction or translation only; this value grants no body access, write, transaction or lock acquisition.'),
    ('src/officer_messaging.py', '_Requests.write_in', 'appearance', 'package.split_requests.SplitNotReady', 1):
        ('one-side', 'Fixed unavailable exception type, construction or translation only; this value grants no body access, write, transaction or lock acquisition.'),
    ('src/officer_messaging.py', '_Requests.write_in', 'appearance', 'package.split_requests.SplitNotReady()', 1):
        ('one-side', 'Fixed unavailable exception type, construction or translation only; this value grants no body access, write, transaction or lock acquisition.'),
    ('src/officer_messaging.py', '_Requests.write_in', 'call', 'binding.bridge.lock._is_owned', 1):
        ('one-side', 'Read-only ownership observation before the factory; acquires nothing and refuses unless the caller already owns both H and D.'),
    ('src/officer_messaging.py', '_Requests.write_in', 'call', 'package.host.RequestStorageError', 1):
        ('one-side', 'Fixed unavailable exception type, construction or translation only; this value grants no body access, write, transaction or lock acquisition.'),
    ('src/officer_messaging.py', '_Requests.write_in', 'call', 'package.split_requests.SplitNotReady', 1):
        ('one-side', 'Fixed unavailable exception type, construction or translation only; this value grants no body access, write, transaction or lock acquisition.'),
    ('src/server.py', 'shared_directory_snapshot', 'call', 'claude.active_ids', 1):
        ('ordered: 5b2', 'Readiness uses the declared D IDs in explicit split mode; both enrollment-read alternatives retain the same ordered readiness window.'),
    ('src/server.py', 'shared_directory_snapshot', 'call', 'claude.get', 2):
        ('ordered: 5b2', 'Readiness uses the declared D IDs in explicit split mode; both enrollment-read alternatives retain the same ordered readiness window.'),
    ('src/officer_messaging.py', '_Requests.write_in', 'call', 'package.split_requests.write_in', 1): ('ordered: 5b2', 'Exact participant service: both ownership observations precede factory access, and the caller retains H and D through the existing D transaction.'),
    ('src/officer_messaging.py', 'MessagingStore._rows', 'call', 'package.split_requests.rows', 1): ('ordered: 5b2', 'Explicit split row read through the typed lifetime unit; its factory and the unit acquire H then D, with no shared fallback.'),
    ('src/officer_messaging.py', 'MessagingStore._save', 'call', 'package.split_requests.save', 1): ('ordered: 5b2', 'Explicit split save owns one D transaction with H idle; the result is counted and history follows saved only.'),
    ('src/officer_messaging.py', 'MessagingStore.delivery_record', 'call', 'package.split_requests.rows', 1): ('ordered: 5b2', 'Exact nonblocking split read after acquiring H and D; the cold factory cannot wait behind a delivery lock holder.'),
    ('src/officer_messaging.py', 'MessagingStore._prune', 'relay', 'MessagingStore._prune_split', 1): ('closed: 5b3', 'Exact split retention route: H-before-D D commit and captured absence facts precede the separate H-only cleanup; checked by the finite retention source contract.'),
    ('src/officer_messaging.py', 'MessagingStore._prune', 'appearance', 'package.split_requests.SplitNotReady', 1): ('one-side', 'Exact exception type only; no bridge storage access.'),
    ('src/officer_messaging.py', 'MessagingStore._prune_split', 'call', 'package.split_requests.SplitNotReady', 1): ('one-side', 'Fixed content-free unavailable error value only; no D read or write.'),
    ('src/officer_messaging.py', 'MessagingStore._prune_split', 'call', 'package.split_requests.SplitNotReady', 2): ('one-side', 'Fixed content-free unavailable error value only; no D read or write.'),
    ('src/officer_messaging.py', 'MessagingStore._prune_split_host', 'call', 'package.split_requests.SplitNotReady', 1): ('one-side', 'Fixed content-free unavailable error value only; no D read or write.'),
    ('src/officer_messaging.py', 'MessagingStore._prune_split_host.cleanup', 'call', 'package.split_requests.SplitNotReady', 1): ('one-side', 'Fixed content-free unavailable error value only; no D read or write.'),
    ('src/officer_messaging.py', 'MessagingStore._prune_split', 'call', 'binding.bridge.lock._is_owned', 1): ('closed: 5b3', 'Exact split retention route: H-before-D D commit and captured absence facts precede the separate H-only cleanup; checked by the finite retention source contract.'),
    ('src/officer_messaging.py', 'MessagingStore._prune_split', 'reference', 'binding.bridge.lock', 1): ('closed: 5b3', 'Exact split retention route: H-before-D D commit and captured absence facts precede the separate H-only cleanup; checked by the finite retention source contract.'),
    ('src/officer_messaging.py', 'MessagingStore._prune_split', 'reference', 'binding.bridge.db.in_transaction', 1): ('closed: 5b3', 'Exact split retention route: H-before-D D commit and captured absence facts precede the separate H-only cleanup; checked by the finite retention source contract.'),
    ('src/officer_messaging.py', 'MessagingStore._prune_split', 'call', 'package.split_requests.prune', 1): ('closed: 5b3', 'Exact split retention route: H-before-D D commit and captured absence facts precede the separate H-only cleanup; checked by the finite retention source contract.'),
    ('src/officer_messaging.py', 'MessagingStore._prune_split', 'call', 'records.DeliveryRecords', 1): ('closed: 5b3', 'Exact split retention route: H-before-D D commit and captured absence facts precede the separate H-only cleanup; checked by the finite retention source contract.'),
    ('src/officer_messaging.py', 'MessagingStore._prune_split', 'call', 'records.retention_request_ids', 1): ('closed: 5b3', 'Exact split retention route: H-before-D D commit and captured absence facts precede the separate H-only cleanup; checked by the finite retention source contract.'),
    ('src/officer_messaging.py', 'MessagingStore._prune_split', 'call', 'namespace.Namespace', 1): ('closed: 5b3', 'Exact split retention route: H-before-D D commit and captured absence facts precede the separate H-only cleanup; checked by the finite retention source contract.'),
    ('src/officer_messaging.py', 'MessagingStore._prune_split', 'call', 'namespace.foreign_class', 1): ('closed: 5b3', 'Exact split retention route: H-before-D D commit and captured absence facts precede the separate H-only cleanup; checked by the finite retention source contract.'),
    ('src/officer_messaging.py', 'MessagingStore._prune_split', 'argument', 'binding.bridge.db', 1): ('closed: 5b3', 'Exact split retention route: H-before-D D commit and captured absence facts precede the separate H-only cleanup; checked by the finite retention source contract.'),
    ('src/officer_messaging.py', 'MessagingStore._prune_split', 'argument', 'binding.bridge.lock', 1): ('closed: 5b3', 'Exact split retention route: H-before-D D commit and captured absence facts precede the separate H-only cleanup; checked by the finite retention source contract.'),
    ('src/officer_messaging.py', 'MessagingStore._prune_split', 'argument', 'binding.bridge.db', 2): ('closed: 5b3', 'Exact split retention route: H-before-D D commit and captured absence facts precede the separate H-only cleanup; checked by the finite retention source contract.'),
    ('src/officer_messaging.py', 'MessagingStore._prune_split', 'argument', 'binding.bridge.lock', 2): ('closed: 5b3', 'Exact split retention route: H-before-D D commit and captured absence facts precede the separate H-only cleanup; checked by the finite retention source contract.'),
    ('src/officer_messaging.py', 'MessagingStore._prune_split', 'relay', 'MessagingStore._prune_split_host', 1): ('closed: 5b3', 'Exact split retention route: H-before-D D commit and captured absence facts precede the separate H-only cleanup; checked by the finite retention source contract.'),
    ('src/officer_messaging.py', 'MessagingStore._prune_split_host', 'sql', 'requests', 1): ('one-side', 'H-owned request ID inventory; the sole ordered parent captured all D observations before this host writer.'),
    ('src/officer_messaging.py', 'MessagingStore._prune_split_host.cleanup', 'sql', 'requests', 1): ('one-side', 'H-owned legacy/unsent row or fulfilment cleanup; no D query in the host writer, with the exact sole parent and safeguard data flow pinned.'),
    ('src/officer_messaging.py', 'MessagingStore._prune_split_host.cleanup', 'sql', 'requests', 2): ('one-side', 'H-owned legacy/unsent row or fulfilment cleanup; no D query in the host writer, with the exact sole parent and safeguard data flow pinned.'),
    ('src/officer_messaging.py', 'MessagingStore._prune_split_host.cleanup', 'sql', 'requests', 3): ('one-side', 'H-owned legacy/unsent row or fulfilment cleanup; no D query in the host writer, with the exact sole parent and safeguard data flow pinned.'),
    ('src/officer_messaging.py', 'MessagingStore._prune_split_host.cleanup', 'call', 'package.row_classifier.classify_row', 1): ('one-side', 'Pure classification of the current H bytes read through the host safeguard; no bridge database access.'),
    ('src/officer_messaging.py', 'MessagingStore._prune_split', 'appearance', 'binding.bridge.db.in_transaction', 1): ('closed: 5b3', 'Exact pre-writer D transaction-state observation inside the checked H-before-D split retention parent.'),
    ('src/officer_messaging.py', 'MessagingStore._prune_split', 'appearance', 'binding.bridge.lock', 1): ('closed: 5b3', 'Exact D connection/lock identity captured only inside the checked H-before-D split retention parent before H cleanup; no unlisted caller authority.'),
    ('src/officer_messaging.py', 'MessagingStore._prune_split', 'appearance', 'package.split_requests.SplitNotReady()', 1): ('one-side', 'Fixed content-free unavailable error instance only; no D read, write or authority.'),
    ('src/officer_messaging.py', 'MessagingStore._prune_split', 'appearance', 'package.split_requests.SplitNotReady()', 2): ('one-side', 'Fixed content-free unavailable error instance only; no D read, write or authority.'),
    ('src/officer_messaging.py', 'MessagingStore._prune_split', 'reference', 'binding.bridge.db', 1): ('closed: 5b3', 'Exact D connection/lock identity captured only inside the checked H-before-D split retention parent before H cleanup; no unlisted caller authority.'),
    ('src/officer_messaging.py', 'MessagingStore._prune_split', 'reference', 'binding.bridge.db', 2): ('closed: 5b3', 'Exact D connection/lock identity captured only inside the checked H-before-D split retention parent before H cleanup; no unlisted caller authority.'),
    ('src/officer_messaging.py', 'MessagingStore._prune_split', 'reference', 'binding.bridge.lock', 2): ('closed: 5b3', 'Exact D connection/lock identity captured only inside the checked H-before-D split retention parent before H cleanup; no unlisted caller authority.'),
    ('src/officer_messaging.py', 'MessagingStore._prune_split', 'reference', 'binding.bridge.lock', 3): ('closed: 5b3', 'Exact D connection/lock identity captured only inside the checked H-before-D split retention parent before H cleanup; no unlisted caller authority.'),
    ('src/officer_messaging.py', 'MessagingStore._prune_split_host', 'appearance', 'package.split_requests.SplitNotReady()', 1): ('one-side', 'Fixed content-free unavailable error instance only; no D read, write or authority.'),
    ('src/officer_messaging.py', 'MessagingStore._prune_split_host.cleanup', 'appearance', 'package.split_requests.SplitNotReady()', 1): ('one-side', 'Fixed content-free unavailable error instance only; no D read, write or authority.'),
    # C2b.1, the dormant Claude file relay (host side): one block.
    ('src/claude_relay_host.py', 'RelayClaudeAdapter.offer', 'appearance', 'namespace.NamespaceError', 1):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/claude_relay_host.py', 'RelayClaudeAdapter.offer', 'reference', 'namespace.NamespaceError', 1):
        ('one-side', 'Fixed exception class or raised exception value only; carrying the refusal has no SQL or lock authority.'),
    ('src/claude_relay_host.py', 'RelayClaudeAdapter.__init__', 'appearance', 'namespace.db', 1):
        ('one-side', 'Dormant relay (C2b.1) identity guard only: the namespace of the owner ledger must be on the connection of that ledger, so a namespace moved out fails the writer instead of crossing; no SQL, lock or call.'),
    ('src/claude_relay_host.py', 'RelayClaudeAdapter.__init__', 'reference', 'namespace.db', 1):
        ('one-side', 'Dormant relay (C2b.1) identity guard only: the namespace of the owner ledger must be on the connection of that ledger, so a namespace moved out fails the writer instead of crossing; no SQL, lock or call.'),
    ('src/claude_relay_host.py', 'RelayClaudeAdapter._write_claim', 'appearance', 'namespace.db', 1):
        ('one-side', 'Dormant relay (C2b.1) identity guard only: the namespace of the owner ledger must be on the connection of that ledger, so a namespace moved out fails the writer instead of crossing; no SQL, lock or call.'),
    ('src/claude_relay_host.py', 'RelayClaudeAdapter._write_claim', 'reference', 'namespace.db', 1):
        ('one-side', 'Dormant relay (C2b.1) identity guard only: the namespace of the owner ledger must be on the connection of that ledger, so a namespace moved out fails the writer instead of crossing; no SQL, lock or call.'),
    ('src/officer_messaging.py', '_Requests.writer', 'call', 'binding.bridge.lock._is_owned', 1): ('ordered: 5b4', 'Qualified 5b4 writer/participant: exact nested H guard then D owned transaction, thread-local active marker and strict saved result; AG/reply/U5 activation has its separate complete-family proofs.'),
    ('src/officer_messaging.py', '_Requests.writer', 'reference', 'binding.bridge.lock', 1): ('ordered: 5b4', 'Qualified 5b4 writer/participant: exact nested H guard then D owned transaction, thread-local active marker and strict saved result; AG/reply/U5 activation has its separate complete-family proofs.'),
    ('src/officer_messaging.py', '_Requests.writer', 'appearance', 'binding.bridge.lock', 1): ('ordered: 5b4', 'Qualified 5b4 writer/participant: exact nested H guard then D owned transaction, thread-local active marker and strict saved result; AG/reply/U5 activation has its separate complete-family proofs.'),
    ('src/officer_messaging.py', '_Requests.writer', 'reference', 'binding.bridge.db.in_transaction', 1): ('ordered: 5b4', 'Qualified 5b4 writer/participant: exact nested H guard then D owned transaction, thread-local active marker and strict saved result; AG/reply/U5 activation has its separate complete-family proofs.'),
    ('src/officer_messaging.py', '_Requests.writer', 'appearance', 'binding.bridge.db.in_transaction', 1): ('ordered: 5b4', 'Qualified 5b4 writer/participant: exact nested H guard then D owned transaction, thread-local active marker and strict saved result; AG/reply/U5 activation has its separate complete-family proofs.'),
    ('src/officer_messaging.py', '_Requests.writer', 'reference', 'binding.bridge.db', 1): ('ordered: 5b4', 'Qualified 5b4 writer/participant: exact nested H guard then D owned transaction, thread-local active marker and strict saved result; AG/reply/U5 activation has its separate complete-family proofs.'),
    ('src/officer_messaging.py', '_Requests.writer', 'argument', 'binding.bridge.db', 1): ('ordered: 5b4', 'Qualified 5b4 writer/participant: exact nested H guard then D owned transaction, thread-local active marker and strict saved result; AG/reply/U5 activation has its separate complete-family proofs.'),
    ('src/officer_messaging.py', '_Requests.writer', 'call', 'package.owner_records.OwnerOperations', 1): ('ordered: 5b4', 'Qualified 5b4 writer/participant: exact nested H guard then D owned transaction, thread-local active marker and strict saved result; AG/reply/U5 activation has its separate complete-family proofs.'),
    ('src/officer_messaging.py', '_Requests.writer', 'call', 'package.owner_records.begin_transaction', 1): ('ordered: 5b4', 'Qualified 5b4 writer/participant: exact nested H guard then D owned transaction, thread-local active marker and strict saved result; AG/reply/U5 activation has its separate complete-family proofs.'),
    ('src/officer_messaging.py', '_Requests.writer', 'call', 'package.owner_records.commit_transaction', 1): ('ordered: 5b4', 'Qualified 5b4 writer/participant: exact nested H guard then D owned transaction, thread-local active marker and strict saved result; AG/reply/U5 activation has its separate complete-family proofs.'),
    ('src/officer_messaging.py', '_Requests.writer', 'call', 'package.owner_records.rollback_transaction', 1): ('ordered: 5b4', 'Qualified 5b4 writer/participant: exact nested H guard then D owned transaction, thread-local active marker and strict saved result; AG/reply/U5 activation has its separate complete-family proofs.'),
    ('src/officer_messaging.py', '_Requests.writer', 'call', 'package.host.RequestStorageError', 2): ('one-side', 'Fixed content-free error value only; no D read or write.'),
    ('src/officer_messaging.py', '_Requests.writer', 'appearance', 'package.host.RequestStorageError()', 2): ('one-side', 'Fixed content-free error value only; no D read or write.'),
    ('src/officer_messaging.py', '_Requests.writer', 'call', 'package.host.RequestStorageError', 3): ('one-side', 'Fixed content-free error value only; no D read or write.'),
    ('src/officer_messaging.py', '_Requests.writer', 'appearance', 'package.host.RequestStorageError()', 3): ('one-side', 'Fixed content-free error value only; no D read or write.'),
    ('src/officer_messaging.py', '_Requests.writer', 'call', 'package.host.RequestStorageError', 4): ('one-side', 'Existing host guard-error value moved to ordinal four; no D read or write.'),
    ('src/officer_messaging.py', '_Requests.writer', 'appearance', 'package.host.RequestStorageError()', 4): ('one-side', 'Existing host guard-error value moved to ordinal four; no D read or write.'),
    ('src/officer_messaging.py', 'MessagingStore._save', 'call', 'package.host.RequestStorageError', 1): ('one-side', 'Fixed content-free participant refusal value only; no D read or write.'),
    ('src/officer_messaging.py', 'MessagingStore._save', 'appearance', 'package.host.RequestStorageError()', 1): ('one-side', 'Fixed content-free participant refusal value only; no D read or write.'),
    ('src/officer_messaging.py', 'MessagingStore._save', 'call', 'package.host.RequestStorageError', 2): ('one-side', 'Fixed content-free participant refusal value only; no D read or write.'),
    ('src/officer_messaging.py', 'MessagingStore._save', 'appearance', 'package.host.RequestStorageError()', 2): ('one-side', 'Fixed content-free participant refusal value only; no D read or write.'),
    ('src/officer_messaging.py', 'MessagingStore._save', 'appearance', 'package.split_requests.SplitNotReady', 2): ('one-side', 'Exception type only; no D storage access.'),
    ('src/officer_messaging.py', 'MessagingStore._save', 'call', 'package.split_requests.write_in', 1): ('ordered: 5b4', 'Qualified 5b4 writer/participant: exact nested H guard then D owned transaction, thread-local active marker and strict saved result; AG/reply/U5 activation has its separate complete-family proofs.'),
}



# Exact new value/validation sites; this does not close a dormant host writer.
DORMANT_VALIDATION_SITES = frozenset({
    ('src/officer_owner_admission.py', 'HostAdmissions._bound_identity', 'call', 'package.owner_receipts._receipt_key', 1),
    ('src/officer_owner_admission.py', 'HostAdmissions.settle', 'call', 'package.owner_receipts.validate_receipt', 1),
    ('src/officer_owner_admission.py', 'project_receipt', 'call', 'package.owner_receipts.validate_receipt', 1),
    ('src/officer_owner_admission.py', 'HostAdmissions.admission_record', 'appearance', 'owner_protocol.ProtocolError()', 1),
    ('src/officer_owner_admission.py', 'HostAdmissions.admission_record', 'call', 'owner_protocol.ProtocolError', 1),
    ('src/officer_owner_admission.py', 'HostAdmissions._bound_identity', 'appearance', 'owner_protocol.ProtocolError()', 1),
    ('src/officer_owner_admission.py', 'HostAdmissions._bound_identity', 'appearance', 'owner_protocol.ProtocolError()', 2),
    ('src/officer_owner_admission.py', 'HostAdmissions._bound_identity', 'appearance', 'owner_protocol.ProtocolError()', 3),
    ('src/officer_owner_admission.py', 'HostAdmissions._bound_identity', 'call', 'owner_protocol.Identity.load', 1),
    ('src/officer_owner_admission.py', 'HostAdmissions._bound_identity', 'call', 'owner_protocol.ProtocolError', 1),
    ('src/officer_owner_admission.py', 'HostAdmissions._bound_identity', 'call', 'owner_protocol.ProtocolError', 2),
    ('src/officer_owner_admission.py', 'HostAdmissions._bound_identity', 'call', 'owner_protocol.ProtocolError', 3),
    ('src/officer_owner_admission.py', 'HostAdmissions._receipt_phase', 'appearance', 'owner_protocol.ProtocolError()', 1),
    ('src/officer_owner_admission.py', 'HostAdmissions._receipt_phase', 'call', 'owner_protocol.ProtocolError', 1),
    ('src/officer_owner_admission.py', 'HostAdmissions.settle', 'appearance', 'owner_protocol.ProtocolError()', 5),
    ('src/officer_owner_admission.py', 'HostAdmissions.settle', 'appearance', 'owner_protocol.ProtocolError()', 6),
    ('src/officer_owner_admission.py', 'HostAdmissions.settle', 'call', 'owner_protocol.ProtocolError', 5),
    ('src/officer_owner_admission.py', 'HostAdmissions.settle', 'call', 'owner_protocol.ProtocolError', 6),
    ('src/officer_owner_admission.py', 'project_receipt', 'appearance', 'owner_protocol.ProtocolError()', 1),
    ('src/officer_owner_admission.py', 'project_receipt', 'call', 'owner_protocol.ProtocolError', 1),
})

SPLIT_REFUSAL_VALUE_SITES = frozenset({



           ('src/officer_messaging.py',
            'MessagingStore._save',
            'appearance',
            'package.split_requests.SplitNotReady()',
            1),
           ('src/officer_messaging.py',
            'MessagingStore._save',
            'call',
            'package.split_requests.SplitNotReady',
            1),
           ('src/officer_messaging.py',
            'MessagingStore.submit',
            'argument',
            'package.split_requests.SplitNotReady()',
            1),
           ('src/officer_messaging.py',
            'MessagingStore.submit',
            'call',
            'package.split_requests.SplitNotReady',
            1),


           ('src/officer_messaging.py',
            '_Reservation.owner_slots',
            'appearance',
            'package.split_requests.SplitNotReady()',
            1),
           ('src/officer_messaging.py',
            '_Reservation.owner_slots',
            'call',
            'package.split_requests.SplitNotReady',
            1),


           ('src/server.py',
            'officer_retry_admission',
            'argument',
            'package.split_requests.SplitNotReady()',
            1),
           ('src/server.py', 'officer_retry_admission', 'call', 'package.split_requests.SplitNotReady', 1)})

SPLIT_ERROR_WRAPPER_SITES = frozenset({('src/officer_messaging.py', 'MessagingStore.submit', 'appearance', 'codex.MessagingError()', 7),
           ('src/officer_messaging.py', 'MessagingStore.submit', 'call', 'codex.MessagingError', 7),

           })

# Reachable H authority that the ordinary object-call census cannot fully name.
# These are finite source facts, not permission to inspect their internals.
RETAINED_FULL_HOST_ARGUMENTS = {
    ('src/officer_messaging.py', 'MessagingStore.__init__', 'peer_admin.peer_ids', 'self'):
        ('open: later', 'Build 8 startup binding after 6/7 and before 9; construction normalization retains H.'),
    ('src/peer_admin_host.py', 'caught_up', 'admin.caught_up', 'store'):
        ('open: later', 'Explicit H-owned native verifier adapter; retained transcript/read authority stays 5b/8, never inferred from the endpoint.'),
}

RETAINED_HOST_REACH = {
    'directory_factory': ('open: later', 'Build 8 binds the shared directory factory closure that retains H; builds 6/7 precede it and 9 activates. No closure introspection is allowed.'),
    'open_issuer': ('open: later', 'Build 8 retains the native binding after 6/7 and before 9: the preparations map keeps the lifetime endpoint issuer, while the local native-verifier closure explicitly keeps H. Neither permits introspection.'),
    'attachment_mount': ('open: later', 'Build 8 rebinds native authority after builds 6/7 and before 9; the mounted adapter and activity callback retain H but expose only their finite calls.'),
    'bound_callbacks': ('open: later', 'Build 8 binds native/startup callbacks after 6/7 and before 9; _metadata, payload readiness, delivery scope and consume are bound H methods. Verifier read/persistence authority remains explicit 5b/8.'),
}


# The exact 19 retained-pruning obligations remain for 5b3.
# All 47 other former 5b keys have their own positive 5b2 qualification below.
EXPECTED_PERSISTENCE_PHASE_KEYS = frozenset({('src/officer_messaging.py', 'MessagingStore._hold_pruned_codex', 'call', 'lifecycle.begin_hold_episode', 1),
 ('src/officer_messaging.py', 'MessagingStore._hold_pruned_codex', 'call', 'lifecycle.exact_admission', 1),
 ('src/officer_messaging.py', 'MessagingStore._hold_pruned_codex', 'sql', 'peer_execution', 1),
 ('src/officer_messaging.py', 'MessagingStore._hold_pruned_codex', 'sql', 'peer_execution,requests', 1),
 ('src/officer_messaging.py', 'MessagingStore._prune', 'relay', 'MessagingStore._prune_rows', 1),
 ('src/officer_messaging.py', 'MessagingStore._prune', 'relay', 'MessagingStore._prune_rows', 2),
 ('src/officer_messaging.py', 'MessagingStore._prune_rows', 'call', 'lifecycle.exact_admission', 1),
 ('src/officer_messaging.py', 'MessagingStore._prune_rows', 'call', 'lifecycle.get', 1),
 ('src/officer_messaging.py', 'MessagingStore._prune_rows', 'call', 'lifecycle.reconcile', 1),
 ('src/officer_messaging.py', 'MessagingStore._prune_rows', 'call', 'lifecycle.reconcile', 2),
 ('src/officer_messaging.py', 'MessagingStore._prune_rows', 'call', 'lifecycle.valid_payload', 1),
 ('src/officer_messaging.py',
  'MessagingStore._prune_rows',
  'relay',
  'MessagingStore._attachment_reserved',
  1),
 ('src/officer_messaging.py', 'MessagingStore._prune_rows', 'relay', 'MessagingStore._hold_pruned_codex', 1),
 ('src/officer_messaging.py', 'MessagingStore._prune_rows', 'relay', 'MessagingStore._ordinary_row', 1),
 ('src/officer_messaging.py', 'MessagingStore._prune_rows', 'relay', 'MessagingStore._ordinary_row', 2),
 ('src/officer_messaging.py', 'MessagingStore._prune_rows', 'sql', 'requests', 1),
 ('src/officer_messaging.py', 'MessagingStore._prune_rows', 'sql', 'requests', 2),
 ('src/officer_messaging.py', 'MessagingStore._prune_rows', 'sql', 'requests,shared_bridge_requests', 1),
 ('src/officer_messaging.py', 'MessagingStore._prune_rows', 'sql', 'shared_bridge_requests', 1),
 ('src/officer_messaging.py', 'MessagingStore._prune', 'relay', 'MessagingStore._prune_split', 1),
 ('src/officer_messaging.py', 'MessagingStore._prune_split', 'argument', 'binding.bridge.db', 1),
 ('src/officer_messaging.py', 'MessagingStore._prune_split', 'argument', 'binding.bridge.db', 2),
 ('src/officer_messaging.py', 'MessagingStore._prune_split', 'argument', 'binding.bridge.lock', 1),
 ('src/officer_messaging.py', 'MessagingStore._prune_split', 'argument', 'binding.bridge.lock', 2),
 ('src/officer_messaging.py', 'MessagingStore._prune_split', 'call', 'binding.bridge.lock._is_owned', 1),
 ('src/officer_messaging.py', 'MessagingStore._prune_split', 'call', 'namespace.Namespace', 1),
 ('src/officer_messaging.py', 'MessagingStore._prune_split', 'call', 'namespace.foreign_class', 1),
 ('src/officer_messaging.py', 'MessagingStore._prune_split', 'call', 'package.split_requests.prune', 1),
 ('src/officer_messaging.py', 'MessagingStore._prune_split', 'call', 'records.DeliveryRecords', 1),
 ('src/officer_messaging.py', 'MessagingStore._prune_split', 'call', 'records.retention_request_ids', 1),
 ('src/officer_messaging.py', 'MessagingStore._prune_split', 'reference', 'binding.bridge.db.in_transaction', 1),
 ('src/officer_messaging.py', 'MessagingStore._prune_split', 'reference', 'binding.bridge.lock', 1),
 ('src/officer_messaging.py', 'MessagingStore._prune_split', 'relay', 'MessagingStore._prune_split_host', 1),
 ('src/officer_messaging.py', 'MessagingStore._prune_split', 'appearance', 'binding.bridge.db.in_transaction', 1),
 ('src/officer_messaging.py', 'MessagingStore._prune_split', 'appearance', 'binding.bridge.lock', 1),
 ('src/officer_messaging.py', 'MessagingStore._prune_split', 'reference', 'binding.bridge.db', 1),
 ('src/officer_messaging.py', 'MessagingStore._prune_split', 'reference', 'binding.bridge.db', 2),
 ('src/officer_messaging.py', 'MessagingStore._prune_split', 'reference', 'binding.bridge.lock', 2),
 ('src/officer_messaging.py', 'MessagingStore._prune_split', 'reference', 'binding.bridge.lock', 3)})


QUALIFIED_5B2_PERSISTENCE_KEYS = frozenset({('src/officer_messaging.py', 'MessagingStore._existing_submission', 'relay', 'MessagingStore._rows', 1),
 ('src/officer_messaging.py', 'MessagingStore._existing_submission', 'sql', 'requests', 1),
 ('src/officer_messaging.py', 'MessagingStore._existing_submission', 'sql', 'requests', 2),
 ('src/officer_messaging.py', 'MessagingStore._ordinary_row', 'argument', 'bridge_host.<object>', 1),
 ('src/officer_messaging.py', 'MessagingStore._ordinary_row', 'call', 'owner.peer_ids', 1),
 ('src/officer_messaging.py', 'MessagingStore._rows', 'argument', 'bridge_host.<object>', 1),
 ('src/officer_messaging.py', 'MessagingStore._rows', 'call', 'owner.peer_ids', 1),
 ('src/officer_messaging.py', 'MessagingStore._rows', 'sql', 'requests', 1),
 ('src/officer_messaging.py', 'MessagingStore._save', 'relay', 'MessagingStore._write_request', 1),
 ('src/officer_messaging.py', 'MessagingStore._save', 'relay', 'MessagingStore._write_request', 2),
 ('src/officer_messaging.py',
  'MessagingStore._worker_current',
  'relay',
  'MessagingStore._attachment_reserved',
  1),
 ('src/officer_messaging.py', 'MessagingStore._worker_current', 'sql', 'requests', 1),
 ('src/officer_messaging.py', 'MessagingStore._write_request', 'argument', 'bridge_host.<object>', 1),
 ('src/officer_messaging.py', 'MessagingStore._write_request', 'argument', 'bridge_host.<object>', 2),
 ('src/officer_messaging.py', 'MessagingStore._write_request', 'call', 'lifecycle.get', 1),
 ('src/officer_messaging.py', 'MessagingStore._write_request', 'call', 'lifecycle.project_terminal', 1),
 ('src/officer_messaging.py', 'MessagingStore._write_request', 'call', 'lifecycle.project_terminal', 2),
 ('src/officer_messaging.py', 'MessagingStore._write_request', 'call', 'lifecycle.reconcile', 1),
 ('src/officer_messaging.py', 'MessagingStore._write_request', 'call', 'progress.ensure', 1),
 ('src/officer_messaging.py', 'MessagingStore._write_request', 'call', 'progress.observe', 1),
 ('src/officer_messaging.py',
  'MessagingStore._write_request',
  'call',
  'records.DeliveryRecords._borrowed',
  1),
 ('src/officer_messaging.py',
  'MessagingStore._write_request',
  'call',
  'records.DeliveryRecords._borrowed',
  2),
 ('src/officer_messaging.py', 'MessagingStore._write_request', 'call', 'records.replace_changed_request', 1),
 ('src/officer_messaging.py', 'MessagingStore._write_request', 'call', 'records.replace_request', 1),
 ('src/officer_messaging.py',
  'MessagingStore._write_request',
  'relay',
  'MessagingStore._attachment_reserved',
  1),
 ('src/officer_messaging.py', 'MessagingStore._write_request', 'relay', 'MessagingStore._ordinary_row', 1),
 ('src/officer_messaging.py', 'MessagingStore._write_request', 'sql', 'requests', 1),
 ('src/officer_messaging.py', 'MessagingStore._write_request', 'sql', 'requests', 2),
 ('src/officer_messaging.py', 'MessagingStore.delivery_record', 'relay', 'MessagingStore._rows', 1),
 ('src/officer_messaging.py', 'MessagingStore.tick', 'relay', 'MessagingStore._save', 1),
 ('src/officer_messaging.py', 'MessagingStore.tick', 'relay', 'MessagingStore._save', 2),
 ('src/officer_messaging.py', 'MessagingStore.tick', 'relay', 'MessagingStore._save', 3),
 ('src/officer_messaging.py', 'MessagingStore.tick', 'relay', 'MessagingStore._save', 4),
 ('src/officer_messaging.py', '_Requests.put', 'call', 'records.DeliveryRecords._borrowed', 1),
 ('src/officer_messaging.py', '_Requests.put', 'call', 'records.replace_request', 1),
 ('src/officer_messaging.py', '_Requests.rows', 'relay', 'MessagingStore._rows', 1),
 ('src/officer_messaging.py', '_Requests.save', 'relay', 'MessagingStore._save', 1),
 ('src/server.py', 'H.do_POST', 'argument', 'claude.<object>', 1),
 ('src/server.py', 'H.do_POST', 'call', 'claude.handle_http', 1),
 ('src/server.py', 'H.do_POST', 'call', 'claude.pair', 1),
 ('src/server.py', 'H.do_POST', 'call', 'claude.revoke', 1),
 ('src/server.py', 'H.do_POST', 'call', 'claude.schema', 1),
 ('src/server.py', 'H.do_POST', 'call', 'claude.schema', 2),
 ('src/server.py', 'H.do_POST', 'call', 'claude.schema', 3),
 ('src/server.py', 'H.do_POST', 'call', 'claude.setup_code', 1),
 ('src/server.py', 'H.do_POST', 'call', 'claude.setup_status', 1),
 ('src/server.py', 'shared_directory_snapshot', 'sql', 'claude_mod_enrollments', 1)})


# Exact deferrals, not completed storage owners. No other key changes phase.
DEFERRED_5C_REFUSAL_KEYS = frozenset({('src/officer_messaging.py', 'MessagingStore.submit', 'call', 'owner_admission.admit', 1), ('src/officer_messaging.py', 'MessagingStore.submit', 'relay', 'MessagingStore._queue_row', 2), ('src/officer_messaging.py', 'MessagingStore.submit', 'relay', 'MessagingStore._save', 1), ('src/officer_messaging.py', 'MessagingStore.submit', 'relay', 'MessagingStore._rows', 1), ('src/officer_messaging.py', 'MessagingStore.submit', 'relay', 'MessagingStore._queue_row', 1), ('src/officer_messaging.py', '_Reservation.owner_slots', 'relay', 'MessagingStore._rows', 1)})
DEFERRED_5D_PROJECTION_KEYS = frozenset({('src/officer_messaging.py',
  'MessagingStore._public_request',
  'relay',
  'MessagingStore._attachment_reserved',
  1)})


QUALIFIED_4D1_PARENTS = frozenset({
    ('src/peer_admin_host.py', 'open_waiting', 'argument', 'bridge_host.<object>', 1),
    ('src/peer_admin_host.py', 'open_waiting', 'argument', 'bridge_host.<object>', 2),
    ('src/peer_admin_host.py', 'open_waiting', 'argument', 'bridge_host.<object>', 3),
    ('src/peer_admin_host.py', 'open_waiting.verifier', 'call', 'owner._caught_up', 1),
    ('src/peer_admin_host.py', 'handle_http', 'argument', 'bridge_host.<object>', 1),
    ('src/peer_admin_host.py', 'held', 'argument', 'bridge_host.<object>', 1),
    ('src/peer_admin_host.py', 'release_overdue', 'argument', 'bridge_host.<object>', 1),
    ('src/peer_admin_host.py', 'waiting', 'argument', 'bridge_host.<object>', 1),
    ('src/peer_admin_host.py', 'handle_http', 'appearance', 'owner.inspect', 1),
    ('src/peer_admin_host.py', 'handle_http', 'appearance', 'owner.retire', 1),
    ('src/peer_admin_host.py', 'handle_http', 'appearance', 'owner.held', 1),
    ('src/peer_admin_host.py', 'handle_http', 'appearance', 'owner.waiting', 1),
    ('src/peer_admin_host.py', 'handle_http', 'appearance', 'owner.open_waiting', 1),
    ('src/peer_admin_host.py', 'handle_http', 'appearance', 'owner.dismiss_waiting', 1),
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
    ('src/peer_admin_host.py', 'release_overdue', 'call', 'owner.release_due', 1),
    ('src/peer_admin_host.py', 'waiting', 'call', 'owner._waiting_public', 1),
    ('src/peer_admin_host.py', 'waiting', 'call', 'owner.waiting_state', 1),
    ('src/server.py', 'H.do_GET', 'call', 'owner.handle_http', 1),
    ('src/server.py', 'H.do_POST', 'call', 'owner.handle_http', 1),
    ('src/peer_admin_host.py', 'caught_up', 'argument', 'owner._pinned_log', 1),
    ('src/peer_admin_host.py', 'open_waiting', 'call', 'package.storage_views._crossing_scope', 1),
})


QUALIFIED_4D2_PARENTS = frozenset({
    ('src/server.py', 'H.do_POST', 'argument', 'bridge_host.<object>', 1),
    ('src/attachments_claude_service.py', 'ClaudeAttachmentService._current', 'call', 'claude.attachment_entry', 1),
    ('src/attachments_claude_service.py', 'ClaudeAttachmentService._refuse_blocked_send', 'call', 'lifecycle.blockers', 1),
    ('src/officer_messaging.py', '_Requests.writer', 'call', 'peer.transaction', 1),
    ('src/server.py', 'H.do_POST', 'call', 'antigravity.handle_http', 1),
    ('src/server.py', 'H.do_POST', 'call', 'owner.enable_antigravity', 1),
    ('src/server.py', 'H.do_POST', 'reference', 'antigravity.writer', 1),
    ('src/attachments_claude_service.py', 'ClaudeAttachmentService._current', 'call', 'package.storage_views._crossing_scope', 1),
    ('src/attachments_claude_service.py', 'ClaudeAttachmentService._refuse_blocked_send', 'call', 'package.storage_views._crossing_scope', 1),
    ('src/server.py', 'H.do_POST', 'argument', 'antigravity.<object>', 1),
    ('src/server.py', 'H.do_POST', 'argument', 'antigravity.writer', 1),
})


# Finite component evidence, independent of classification tags.
ORDERED_EVIDENCE = {
    ('src/peer_admin_host.py', 'open_waiting', 'argument', 'bridge_host.<object>', 1): ('ordered: 4d1', 'owner.page'),
    ('src/peer_admin_host.py', 'open_waiting', 'argument', 'bridge_host.<object>', 2): ('ordered: 4d1', 'owner.page'),
    ('src/peer_admin_host.py', 'open_waiting', 'argument', 'bridge_host.<object>', 3): ('ordered: 4d1', 'owner.page'),
    ('src/peer_admin_host.py', 'open_waiting.verifier', 'call', 'owner._caught_up', 1): ('ordered: 4d1', 'owner.page'),
    ('src/officer_messaging.py', 'MessagingStore._reconcile_fulfillments', 'argument', 'bridge_host.<object>', 1): ('ordered: 4d3', 'worker.windows'),
    ('src/officer_wake.py', '_candidate', 'argument', 'bridge_host.<object>', 1): ('ordered: 4d3', 'worker.windows'),
    ('src/peer_admin_host.py', 'handle_http', 'argument', 'bridge_host.<object>', 1): ('ordered: 4d1', 'owner.page'),
    ('src/peer_admin_host.py', 'held', 'argument', 'bridge_host.<object>', 1): ('ordered: 4d1', 'owner.page'),
    ('src/peer_admin_host.py', 'protected_record', 'argument', 'bridge_host.<object>', 1): ('ordered: 4c2', 'owner.protected'),
    ('src/peer_admin_host.py', 'protected_record', 'call', 'owner.record', 1): ('ordered: 4c2', 'owner.protected'),
    ('src/peer_admin_host.py', 'release_overdue', 'argument', 'bridge_host.<object>', 1): ('ordered: 4d1', 'owner.page'),
    ('src/peer_admin_host.py', 'waiting', 'argument', 'bridge_host.<object>', 1): ('ordered: 4d1', 'owner.page'),

    ('src/attachments_claude_service.py', 'ClaudeAttachmentService._current', 'call', 'claude.attachment_entry', 1): ('ordered: 4d2', 'attachment.target'),
    ('src/attachments_claude_service.py', 'ClaudeAttachmentService._refuse_blocked_send', 'call', 'lifecycle.blockers', 1): ('ordered: 4d2', 'attachment.refuse'),
    ('src/host_protection.py', 'HostProtection.__init__', 'call', 'protection.PayloadRecords', 1): ('ordered: 4b', 'protected.binding'),
    ('src/host_protection.py', 'HostProtection.__init__', 'call', 'protection.PayloadRecords', 2): ('ordered: 4b', 'protected.binding'),
    ('src/host_protection.py', 'HostProtection.__init__', 'call', 'protection.encoding', 1): ('ordered: 4b', 'protected.binding'),
    ('src/host_protection.py', 'HostProtection.__init__', 'call', 'protection.encoding', 2): ('ordered: 4b', 'protected.binding'),
    ('src/host_protection.py', 'HostProtection.__init__', 'reference', 'binding.bridge.db', 1): ('ordered: 4b', 'protected.binding'),
    ('src/host_protection.py', 'HostProtection.__init__', 'reference', 'binding.bridge.lock', 1): ('ordered: 4b', 'protected.binding'),
    ('src/host_protection.py', 'HostProtection._facts', 'sql', 'requests', 1): ('ordered: 4b', 'protected.facts'),
    ('src/host_protection.py', 'HostProtection._facts', 'sql_definition', 'requests', 1): ('ordered: 4b', 'protected.facts'),
    ('src/host_protection.py', 'HostProtection.classified_rows', 'call', 'protection.PayloadRecords', 1): ('ordered: 4b', 'protected.bulk'),
    ('src/host_protection.py', 'HostProtection.classified_rows', 'call', 'protection.PayloadRecords', 2): ('ordered: 4b', 'protected.bulk'),
    ('src/host_protection.py', 'HostProtection.classified_rows', 'call', 'protection.PayloadRecords', 3): ('ordered: 4b', 'protected.bulk'),
    ('src/host_protection.py', 'HostProtection.classified_rows', 'call', 'protection.cells', 1): ('ordered: 4b', 'protected.bulk'),
    ('src/host_protection.py', 'HostProtection.classified_rows', 'call', 'protection.encoding', 1): ('ordered: 4b', 'protected.bulk'),
    ('src/host_protection.py', 'HostProtection.classified_rows', 'call', 'protection.encoding', 2): ('ordered: 4b', 'protected.bulk'),
    ('src/host_protection.py', 'HostProtection.classified_rows', 'reference', 'binding.bridge.db', 1): ('ordered: 4b', 'protected.bulk'),
    ('src/host_protection.py', 'HostProtection.classified_rows', 'reference', 'binding.bridge.db', 2): ('ordered: 4b', 'protected.bulk'),
    ('src/host_protection.py', 'HostProtection.classified_rows', 'reference', 'binding.bridge.lock', 1): ('ordered: 4b', 'protected.bulk'),
    ('src/host_protection.py', 'HostProtection.classified_rows', 'sql', 'requests', 1): ('ordered: 4b', 'protected.bulk'),
    ('src/host_protection.py', 'HostProtection.classified_rows', 'sql', 'requests', 2): ('ordered: 4b', 'protected.bulk'),
    ('src/host_protection.py', 'HostProtection.classified_rows', 'sql_definition', 'requests', 1): ('ordered: 4b', 'protected.bulk'),
    ('src/host_protection.py', 'HostProtection.classified_rows', 'sql_definition', 'requests', 2): ('ordered: 4b', 'protected.bulk'),
    ('src/host_protection.py', 'HostProtection.point', 'call', 'protection.PayloadRecords', 1): ('ordered: 4b', 'protected.point'),
    ('src/host_protection.py', 'HostProtection.point', 'call', 'protection.PayloadRecords', 2): ('ordered: 4b', 'protected.point'),
    ('src/host_protection.py', 'HostProtection.point', 'call', 'protection.PayloadRecords', 3): ('ordered: 4b', 'protected.point'),
    ('src/host_protection.py', 'HostProtection.point', 'call', 'protection.cell', 1): ('ordered: 4b', 'protected.point'),
    ('src/host_protection.py', 'HostProtection.point', 'call', 'protection.encoding', 1): ('ordered: 4b', 'protected.point'),
    ('src/host_protection.py', 'HostProtection.point', 'call', 'protection.encoding', 2): ('ordered: 4b', 'protected.point'),
    ('src/host_protection.py', 'HostProtection.point', 'reference', 'binding.bridge.db', 1): ('ordered: 4b', 'protected.point'),
    ('src/host_protection.py', 'HostProtection.point', 'reference', 'binding.bridge.db', 2): ('ordered: 4b', 'protected.point'),
    ('src/host_protection.py', 'HostProtection.point', 'reference', 'binding.bridge.lock', 1): ('ordered: 4b', 'protected.point'),
    ('src/host_protection.py', 'HostProtection.point', 'relay', 'MessagingStore._peer_payload', 1): ('ordered: 4b', 'protected.point'),
    ('src/officer_messaging.py', 'MessagingStore._peer_payload', 'call', 'joint.JointRecords', 1): ('ordered: 4b', 'protected.wrapper'),
    ('src/officer_messaging.py', 'MessagingStore._peer_payload', 'call', 'joint.protected_payload', 1): ('ordered: 4b', 'protected.wrapper'),
    ('src/officer_messaging.py', 'MessagingStore._queue_row', 'call', 'claude.capability', 1): ('ordered: 4c1', 'claude.capability'),
    ('src/officer_messaging.py', 'MessagingStore.directory_owner_target', 'call', 'claude.capability', 1): ('ordered: 4c1', 'claude.capability'),
    ('src/officer_messaging.py', 'MessagingStore.owner_capabilities', 'call', 'claude.capability', 1): ('ordered: 4c1', 'claude.capability'),
    ('src/officer_messaging.py', 'MessagingStore.owner_capabilities', 'call', 'claude.setup_status', 1): ('ordered: 4c1', 'claude.capability'),
    ('src/officer_messaging.py', '_Requests.writer', 'call', 'peer.transaction', 1): ('ordered: 4d2', 'ag.writer'),
    ('src/officer_messaging.py', '_Reservation.payload', 'relay', 'MessagingStore._peer_payload', 1): ('ordered: 4b', 'protected.wrapper'),
    ('src/peer_admin.py', '_caught_up', 'call', 'owner_host.caught_up', 1): ('ordered: 4d1', 'owner.compat'),
    ('src/peer_admin.py', '_waiting_public', 'call', 'owner_host.waiting_public', 1): ('ordered: 4d1', 'owner.compat'),
    ('src/peer_admin.py', 'handle_http', 'call', 'owner_host.handle_http', 1): ('ordered: 4d1', 'owner.compat'),
    ('src/peer_admin.py', 'held', 'call', 'owner_host.held', 1): ('ordered: 4d1', 'owner.compat'),
    ('src/peer_admin.py', 'open_waiting', 'call', 'owner_host.open_waiting', 1): ('ordered: 4d1', 'owner.compat'),
    ('src/peer_admin.py', 'release_overdue', 'call', 'owner_host.release_overdue', 1): ('ordered: 4d1', 'owner.compat'),
    ('src/peer_admin.py', 'waiting', 'call', 'owner_host.waiting', 1): ('ordered: 4d1', 'owner.compat'),
    ('src/peer_admin_host.py', 'caught_up', 'call', 'owner.caught_up', 1): ('ordered: 4d1', 'owner.page'),
    ('src/peer_admin_host.py', 'caught_up', 'reference', 'owner._pinned_log', 1): ('ordered: 4d1', 'owner.page'),
    ('src/peer_admin_host.py', 'handle_http', 'reference', 'owner.dismiss_waiting', 1): ('ordered: 4d1', 'owner.page'),
    ('src/peer_admin_host.py', 'handle_http', 'reference', 'owner.held', 1): ('ordered: 4d1', 'owner.page'),
    ('src/peer_admin_host.py', 'handle_http', 'reference', 'owner.inspect', 1): ('ordered: 4d1', 'owner.page'),
    ('src/peer_admin_host.py', 'handle_http', 'reference', 'owner.open_waiting', 1): ('ordered: 4d1', 'owner.page'),
    ('src/peer_admin_host.py', 'handle_http', 'reference', 'owner.retire', 1): ('ordered: 4d1', 'owner.page'),
    ('src/peer_admin_host.py', 'handle_http', 'reference', 'owner.waiting', 1): ('ordered: 4d1', 'owner.page'),
    ('src/peer_admin_host.py', 'held', 'call', 'owner._waiting_public', 1): ('ordered: 4d1', 'owner.page'),
    ('src/peer_admin_host.py', 'held', 'call', 'owner.held_state', 1): ('ordered: 4d1', 'owner.page'),
    ('src/peer_admin_host.py', 'open_waiting', 'call', 'owner.prepare_open', 1): ('ordered: 4d1', 'owner.page'),
    ('src/peer_admin_host.py', 'open_waiting', 'call', 'owner.record_opened', 1): ('ordered: 4d1', 'owner.page'),
    ('src/peer_admin_host.py', 'open_waiting', 'call', 'owner.verify_open', 1): ('ordered: 4d1', 'owner.page'),
    ('src/peer_admin_host.py', 'release_overdue', 'call', 'owner.release_due', 1): ('ordered: 4d1', 'owner.page'),
    ('src/peer_admin_host.py', 'waiting', 'call', 'owner._waiting_public', 1): ('ordered: 4d1', 'owner.page'),
    ('src/peer_admin_host.py', 'waiting', 'call', 'owner.waiting_state', 1): ('ordered: 4d1', 'owner.page'),
    ('src/server.py', 'H.do_GET', 'call', 'owner.handle_http', 1): ('ordered: 4d1', 'owner.http'),
    ('src/server.py', 'H.do_POST', 'call', 'antigravity.handle_http', 1): ('ordered: 4d2', 'ag.http'),
    ('src/server.py', 'H.do_POST', 'call', 'owner.enable_antigravity', 1): ('ordered: 4d2', 'ag.setup'),
    ('src/server.py', 'H.do_POST', 'argument', 'bridge_host.<object>', 1): ('ordered: 4d2', 'ag.setup'),
    ('src/server.py', 'H.do_POST', 'call', 'owner.handle_http', 1): ('ordered: 4d1', 'owner.http'),
    ('src/server.py', 'H.do_POST', 'call', 'peer.handle_http', 1): ('ordered: 4c2', 'peer.http'),
    ('src/server.py', 'H.do_POST', 'call', 'peer.handle_shared_http', 1): ('ordered: 4c2', 'peer.http'),
    ('src/server.py', 'H.do_POST', 'reference', 'antigravity.writer', 1): ('ordered: 4d2', 'ag.setup'),
    ('src/attachments_claude_service.py', 'ClaudeAttachmentService._current', 'call', 'package.storage_views._crossing_scope', 1): ('ordered: 4d2', 'attachment.target'),
    ('src/attachments_claude_service.py', 'ClaudeAttachmentService._refuse_blocked_send', 'call', 'package.storage_views._crossing_scope', 1): ('ordered: 4d2', 'attachment.refuse'),
    ('src/claude_delivery_host.py', 'Attachments.event', 'call', 'package.storage_views._crossing_scope', 1): ('ordered: 4c1', 'native.event'),
    ('src/host_protection.py', 'HostProtection.__init__', 'argument', 'binding.bridge.db', 1): ('ordered: 4b', 'protected.binding'),
    ('src/host_protection.py', 'HostProtection.point', 'argument', 'binding.bridge.db', 1): ('ordered: 4b', 'protected.point'),
    ('src/host_protection.py', 'HostProtection.point', 'argument', 'binding.bridge.db', 2): ('ordered: 4b', 'protected.point'),
    ('src/host_protection.py', 'HostProtection.classified_rows', 'argument', 'binding.bridge.db', 1): ('ordered: 4b', 'protected.bulk'),
    ('src/host_protection.py', 'HostProtection.classified_rows', 'argument', 'binding.bridge.db', 2): ('ordered: 4b', 'protected.bulk'),
    ('src/peer_admin_host.py', 'caught_up', 'argument', 'owner._pinned_log', 1): ('ordered: 4d1', 'owner.page'),
    ('src/peer_admin_host.py', 'open_waiting', 'call', 'package.storage_views._crossing_scope', 1): ('ordered: 4d1', 'owner.page'),
    ('src/server.py', 'H.do_POST', 'argument', 'antigravity.<object>', 1): ('ordered: 4d2', 'ag.http'),
    ('src/server.py', 'H.do_POST', 'argument', 'shared.<object>', 1): ('ordered: 4c2', 'peer.http'),
    ('src/server.py', 'H.do_POST', 'argument', 'peer.<object>', 1): ('ordered: 4c2', 'peer.http'),
    ('src/server.py', 'H.do_POST', 'argument', 'antigravity.writer', 1): ('ordered: 4d2', 'ag.setup'),
    ('src/host_protection.py', 'HostProtection.__init__', 'appearance', 'binding.bridge.lock', 1): ('ordered: 4b', 'protected.binding'),
    ('src/host_protection.py', 'HostProtection.classified_rows', 'appearance', 'binding.bridge.lock', 1): ('ordered: 4b', 'protected.bulk'),
    ('src/host_protection.py', 'HostProtection.point', 'appearance', 'binding.bridge.lock', 1): ('ordered: 4b', 'protected.point'),
    ('src/officer_messaging.py', 'MessagingStore._reconcile_fulfillments', 'call', 'owner.launches', 1): ('ordered: 4d3', 'worker.windows'),
    ('src/officer_messaging.py', 'MessagingStore._reconcile_fulfillments', 'relay', 'MessagingStore._rows', 1): ('ordered: 4d3', 'worker.windows'),
    ('src/officer_messaging.py', 'MessagingStore._unavailable_reason', 'argument', 'claude.ClaudeMod()', 1): ('ordered: 4d3', 'worker.windows'),
    ('src/officer_messaging.py', 'MessagingStore._unavailable_reason', 'call', 'owner.claude_setup_present', 1): ('ordered: 4d3', 'worker.windows'),
    ('src/officer_messaging.py', 'MessagingStore._worker_maintenance_scope', 'reference', 'binding.bridge.db', 1): ('ordered: 4d3', 'worker.windows'),
    ('src/officer_messaging.py', 'MessagingStore.snapshot', 'call', 'claude.any_ready', 1): ('ordered: 4c1', 'claude.ready'),
    ('src/officer_messaging.py', 'MessagingStore.snapshot', 'relay', 'MessagingStore._unavailable_reason', 1): ('ordered: 4d3', 'worker.windows'),
    ('src/officer_messaging.py', 'MessagingStore.submit', 'relay', 'MessagingStore._prune', 1): ('ordered: 4d3', 'worker.windows'),
    ('src/officer_messaging.py', 'MessagingStore.submit_control', 'relay', 'MessagingStore._reconcile_fulfillments', 1): ('ordered: 4d3', 'worker.windows'),
    ('src/officer_messaging.py', 'MessagingStore.tick', 'call', 'antigravity.tick', 1): ('ordered: 4d3', 'worker.ag'),
    ('src/officer_messaging.py', 'MessagingStore.tick', 'call', 'claude.maintain', 1): ('ordered: 4d3', 'worker.windows'),
    ('src/officer_messaging.py', 'MessagingStore.tick', 'call', 'inbox.cleanup', 1): ('ordered: 4d3', 'worker.windows'),
    ('src/officer_messaging.py', 'MessagingStore.tick', 'call', 'owner.release_overdue', 1): ('ordered: 4d3', 'worker.release'),
    ('src/officer_messaging.py', 'MessagingStore.tick', 'call', 'peer.owner_warning', 1): ('ordered: 4d3', 'worker.windows'),
    ('src/officer_messaging.py', 'MessagingStore.tick', 'call', 'peer.reconcile', 1): ('ordered: 4d3', 'worker.windows'),
    ('src/officer_messaging.py', 'MessagingStore.tick', 'relay', 'MessagingStore._attachment_reserved', 1): ('ordered: 4d3', 'worker.windows'),
    ('src/officer_messaging.py', 'MessagingStore.tick', 'relay', 'MessagingStore._attachment_reserved', 2): ('ordered: 4d3', 'worker.windows'),
    ('src/officer_messaging.py', 'MessagingStore.tick', 'relay', 'MessagingStore._attachment_reserved', 3): ('ordered: 4d3', 'worker.windows'),
    ('src/officer_messaging.py', 'MessagingStore.tick', 'relay', 'MessagingStore._attachment_reserved', 4): ('ordered: 4d3', 'worker.windows'),
    ('src/officer_messaging.py', 'MessagingStore.tick', 'relay', 'MessagingStore._prune', 1): ('ordered: 4d3', 'worker.windows'),
    ('src/officer_messaging.py', 'MessagingStore.tick', 'relay', 'MessagingStore._rows', 1): ('ordered: 4d3', 'worker.windows'),
    ('src/officer_messaging.py', 'MessagingStore.tick', 'relay', 'MessagingStore._rows', 2): ('ordered: 4d3', 'worker.windows'),
    ('src/officer_wake.py', '_candidate', 'call', 'owner.waiting_items', 1): ('ordered: 4d3', 'worker.windows'),
    ('src/officer_wake.py', '_ready', 'call', 'owner._caught_up', 1): ('ordered: 4d3', 'worker.windows'),
    ('src/officer_wake.py', '_ready', 'call', 'shared._quiet_evidence', 1): ('ordered: 4d3', 'worker.windows'),
    ('src/officer_wake.py', 'tick', 'relay', 'MessagingStore._rows', 1): ('ordered: 4d3', 'worker.windows'),
    ('src/officer_wake.py', 'tick', 'relay', 'MessagingStore._rows', 2): ('ordered: 4d3', 'worker.windows'),
    ('src/officer_wake.py', 'tick', 'relay', 'MessagingStore._rows', 3): ('ordered: 4d3', 'worker.windows'),
    ('src/peer_admin_host.py', 'handle_http', 'appearance', 'owner.dismiss_waiting', 1): ('ordered: 4d1', 'owner.page'),
    ('src/peer_admin_host.py', 'handle_http', 'appearance', 'owner.held', 1): ('ordered: 4d1', 'owner.page'),
    ('src/peer_admin_host.py', 'handle_http', 'appearance', 'owner.inspect', 1): ('ordered: 4d1', 'owner.page'),
    ('src/peer_admin_host.py', 'handle_http', 'appearance', 'owner.open_waiting', 1): ('ordered: 4d1', 'owner.page'),
    ('src/peer_admin_host.py', 'handle_http', 'appearance', 'owner.retire', 1): ('ordered: 4d1', 'owner.page'),
    ('src/peer_admin_host.py', 'handle_http', 'appearance', 'owner.waiting', 1): ('ordered: 4d1', 'owner.page'),
    ('src/server.py', 'shared_directory_snapshot', 'call', 'claude.get', 1): ('ordered: 4d3', 'worker.windows'),
    ('src/server.py', 'shared_directory_snapshot', 'call', 'claude.maintain', 1): ('ordered: 4d3', 'worker.windows'),
    ('src/server.py', 'shared_directory_snapshot', 'call', 'claude.readiness_cause', 1): ('ordered: 4d3', 'worker.windows'),

    # Exact C2 source-classified entries; no module-wide permission.
    ('src/officer_messaging.py', 'MessagingStore._split_requests', 'appearance', 'binding.bridge.db', 1):
        ('ordered: 5b2', 'split.factory'),
    ('src/officer_messaging.py', 'MessagingStore._split_requests', 'appearance', 'binding.bridge.db', 2):
        ('ordered: 5b2', 'split.factory'),
    ('src/officer_messaging.py', 'MessagingStore._split_requests', 'appearance', 'binding.bridge.lock', 1):
        ('ordered: 5b2', 'split.factory'),
    ('src/officer_messaging.py', 'MessagingStore._split_requests', 'appearance', 'binding.bridge.lock', 2):
        ('ordered: 5b2', 'split.factory'),
    ('src/officer_messaging.py', 'MessagingStore._split_requests', 'appearance', 'binding.bridge.lock', 3):
        ('ordered: 5b2', 'split.factory'),
    ('src/officer_messaging.py', 'MessagingStore._split_requests', 'appearance', 'package.split_requests.SplitRequestStore()', 1):
        ('ordered: 5b2', 'split.factory'),
    ('src/officer_messaging.py', 'MessagingStore._split_requests', 'appearance', 'package.split_requests.SplitRequestStore()', 2):
        ('ordered: 5b2', 'split.factory'),
    ('src/officer_messaging.py', 'MessagingStore._split_requests', 'appearance', 'package.split_requests.views.host.db', 1):
        ('ordered: 5b2', 'split.factory'),
    ('src/officer_messaging.py', 'MessagingStore._split_requests', 'appearance', 'package.split_requests.views.host.lock', 1):
        ('ordered: 5b2', 'split.factory'),
    ('src/officer_messaging.py', 'MessagingStore._split_requests', 'call', 'package.split_requests.SplitRequestStore', 1):
        ('ordered: 5b2', 'split.factory'),
    ('src/officer_messaging.py', 'MessagingStore._split_requests', 'reference', 'binding.bridge.db', 1):
        ('ordered: 5b2', 'split.factory'),
    ('src/officer_messaging.py', 'MessagingStore._split_requests', 'reference', 'binding.bridge.db', 2):
        ('ordered: 5b2', 'split.factory'),
    ('src/officer_messaging.py', 'MessagingStore._split_requests', 'reference', 'binding.bridge.lock', 1):
        ('ordered: 5b2', 'split.factory'),
    ('src/officer_messaging.py', 'MessagingStore._split_requests', 'reference', 'binding.bridge.lock', 2):
        ('ordered: 5b2', 'split.factory'),
    ('src/officer_messaging.py', 'MessagingStore._split_requests', 'reference', 'binding.bridge.lock', 3):
        ('ordered: 5b2', 'split.factory'),
    ('src/officer_messaging.py', 'MessagingStore._split_requests', 'reference', 'package.split_requests.views.host.db', 1):
        ('ordered: 5b2', 'split.factory'),
    ('src/officer_messaging.py', 'MessagingStore._split_requests', 'reference', 'package.split_requests.views.host.lock', 1):
        ('ordered: 5b2', 'split.factory'),
    ('src/officer_messaging.py', 'MessagingStore._worker_current', 'call', 'owner_host.protected_record', 1):
        ('ordered: 5b2', 'split.current'),
    ('src/officer_messaging.py', 'MessagingStore._worker_maintenance_scope', 'argument', 'binding.bridge.db', 1):
        ('ordered: 5b2', 'worker.windows'),
    ('src/officer_messaging.py', 'MessagingStore._worker_maintenance_scope', 'call', 'records.DeliveryRecords._borrowed', 1):
        ('ordered: 5b2', 'worker.windows'),
    ('src/officer_messaging.py', 'MessagingStore._worker_maintenance_scope', 'call', 'records.claude_connection_context', 1):
        ('ordered: 5b2', 'worker.windows'),
    ('src/officer_messaging.py', 'MessagingStore.delivery_record', 'call', 'binding.bridge.lock.acquire', 1):
        ('ordered: 5b2', 'split.nonblocking'),
    ('src/officer_messaging.py', 'MessagingStore.delivery_record', 'call', 'binding.bridge.lock.release', 1):
        ('ordered: 5b2', 'split.nonblocking'),
    ('src/officer_messaging.py', 'MessagingStore.tick', 'appearance', 'binding.bridge.db', 1):
        ('ordered: 5b2', 'worker.windows'),
    ('src/officer_messaging.py', 'MessagingStore.tick', 'reference', 'binding.bridge.db', 1):
        ('ordered: 5b2', 'worker.windows'),
    ('src/server.py', 'shared_directory_snapshot', 'call', 'claude.active_ids', 1):
        ('ordered: 5b2', 'worker.windows'),
    ('src/server.py', 'shared_directory_snapshot', 'call', 'claude.get', 2):
        ('ordered: 5b2', 'worker.windows'),
    ('src/officer_messaging.py', '_Requests.write_in', 'call', 'package.split_requests.write_in', 1): ('ordered: 5b2', 'split.participant'),
    ('src/officer_messaging.py', 'MessagingStore._rows', 'call', 'package.split_requests.rows', 1): ('ordered: 5b2', 'split.rows'),
    ('src/officer_messaging.py', 'MessagingStore._save', 'call', 'package.split_requests.save', 1): ('ordered: 5b2', 'split.save'),
    ('src/officer_messaging.py', 'MessagingStore.delivery_record', 'call', 'package.split_requests.rows', 1): ('ordered: 5b2', 'split.nonblocking'),
    ('src/officer_messaging.py', '_Requests.writer', 'call', 'binding.bridge.lock._is_owned', 1): ('ordered: 5b4', 'split.ag.prepare'),
    ('src/officer_messaging.py', '_Requests.writer', 'reference', 'binding.bridge.lock', 1): ('ordered: 5b4', 'split.ag.prepare'),
    ('src/officer_messaging.py', '_Requests.writer', 'appearance', 'binding.bridge.lock', 1): ('ordered: 5b4', 'split.ag.prepare'),
    ('src/officer_messaging.py', '_Requests.writer', 'reference', 'binding.bridge.db.in_transaction', 1): ('ordered: 5b4', 'split.ag.prepare'),
    ('src/officer_messaging.py', '_Requests.writer', 'appearance', 'binding.bridge.db.in_transaction', 1): ('ordered: 5b4', 'split.ag.prepare'),
    ('src/officer_messaging.py', '_Requests.writer', 'reference', 'binding.bridge.db', 1): ('ordered: 5b4', 'split.ag.prepare'),
    ('src/officer_messaging.py', '_Requests.writer', 'argument', 'binding.bridge.db', 1): ('ordered: 5b4', 'split.ag.prepare'),
    ('src/officer_messaging.py', '_Requests.writer', 'call', 'package.owner_records.OwnerOperations', 1): ('ordered: 5b4', 'split.ag.prepare'),
    ('src/officer_messaging.py', '_Requests.writer', 'call', 'package.owner_records.begin_transaction', 1): ('ordered: 5b4', 'split.ag.prepare'),
    ('src/officer_messaging.py', '_Requests.writer', 'call', 'package.owner_records.commit_transaction', 1): ('ordered: 5b4', 'split.ag.prepare'),
    ('src/officer_messaging.py', '_Requests.writer', 'call', 'package.owner_records.rollback_transaction', 1): ('ordered: 5b4', 'split.ag.prepare'),
    ('src/officer_messaging.py', 'MessagingStore._save', 'call', 'package.split_requests.write_in', 1): ('ordered: 5b4', 'split.ag.prepare'),
}

E_OWNER = 'duplum/src/duplum/owner_api.py'
E_PAGE = 'src/peer_admin_host.py'
E_HOST = 'src/officer_messaging.py'
E_AG = 'duplum/src/duplum/antigravity_delivery.py'
E_PEER = 'duplum/src/duplum/peer_bridge.py'
E_CLAUDE = 'duplum/src/duplum/claude_delivery.py'
E_PROTECTION = 'src/host_protection.py'
E_ATTACHMENT = 'src/attachments_claude_service.py'
EVIDENCE_ROUTES = {
 'protected.binding': ('protected.binding',), 'protected.point': ('protected.point',),
 'protected.bulk': ('protected.bulk',), 'protected.facts': ('protected.facts', 'protected.point'),
 'protected.wrapper': ('protected.wrapper', 'protected.point'),
 'owner.compat': ('owner.entries', 'owner.compatibility', 'owner.pagecalls', 'owner.verifier'),
 'owner.page': ('owner.entries', 'owner.pagecalls', 'owner.verifier'),
 'owner.protected': ('owner.record', 'owner.protected'),
 'owner.http': ('owner.entries', 'owner.compatibility', 'owner.pagecalls', 'owner.server', 'owner.verifier'),
 'claude.capability': ('claude.entries',), 'peer.http': ('peer.entries', 'peer.http'),
 'ag.writer': ('ag.entries', 'ag.setup', 'ag.binding', 'ag.writer'),
 'ag.http': ('ag.entries', 'ag.binding', 'ag.http'),
 'ag.setup': ('ag.entries', 'ag.setup', 'ag.binding', 'ag.writer'),
 'attachment.target': ('attachment.target',), 'attachment.refuse': ('attachment.refuse',),
 'native.event': ('native.event',), 'worker.windows': ('worker.windows',), 'worker.release': ('worker.windows','owner.entries','owner.pagecalls'), 'worker.ag': ('worker.windows','ag.entries','ag.binding'), 'claude.ready': ('claude.ready',),

 'split.factory': ('split.factory',),
 'split.nonblocking': ('split.nonblocking',),
 'split.current': ('split.current', 'owner.record', 'owner.protected'),
 'split.participant': ('split.participant', 'split.factory'),
 'split.rows': ('split.rows', 'split.factory'),
 'split.save': ('split.save', 'split.factory'),
    'split.ag.prepare': ('split.ag.prepare', 'split.factory'),
}
EVIDENCE_SCOPES = (
 ('owner.record', E_OWNER, 'record', ('store.reservation.host_scope()', 'store.lock'), 1),
 ('claude.ready', E_CLAUDE, 'ClaudeMod.any_ready', ('self.store.reservation.host_scope()', 'self.store.lock', 'DeliveryRecords._borrowed(self.db).claude_connection_context(self.store.requests.mode)'), 1),
 ('native.event', 'src/claude_delivery_host.py', 'Attachments.event', ('_crossing_scope(self.store._storage_views)', 'self.store.lock'), 1),
 ('owner.entries', E_OWNER, 'inspect', ('store.reservation.host_scope()', 'store.lock'), 1),
 ('owner.entries', E_OWNER, 'held_state', ('store.reservation.host_scope()', 'store.lock'), 1),
 ('owner.entries', E_OWNER, 'retire', ('store.reservation.host_scope()', 'peer_bridge.transaction(store.db, store.lock)'), 1),
 ('owner.entries', E_OWNER, 'waiting_state', ('store.reservation.host_scope()', 'store.lock'), 1),
 ('owner.entries', E_OWNER, 'waiting_items', ('store.reservation.host_scope()', 'store.lock'), 1),
 ('owner.entries', E_OWNER, 'record_opened', ('store.reservation.host_scope()', 'peer_bridge.transaction(store.db)'), 1),
 ('owner.entries', E_OWNER, 'dismiss_waiting', ('store.reservation.host_scope()', 'peer_bridge.transaction(store.db, store.lock)'), 1),
 ('owner.entries', E_OWNER, 'release_due', ('store.reservation.host_scope()', 'store.lock'), 1),
 ('owner.entries', E_OWNER, 'release_due', ('store.reservation.host_scope()', 'peer_bridge.transaction(store.db, store.lock)'), 1),
 ('owner.entries', E_OWNER, '_automatic_retire', ('store.reservation.host_scope()', 'peer_bridge.transaction(store.db, store.lock)'), 1),
 ('owner.entries', E_PAGE, 'open_waiting', ('_crossing_scope(store._storage_views)', 'store.lock'), 1),
 ('ag.entries', E_AG, 'Messages.poll', ('self._delivery_scope()', 'self.store.lock'), 1),
 ('ag.entries', E_AG, 'Messages.poll', ('self._delivery_scope()', 'writer(self.store)'), 1),
 ('ag.entries', E_AG, 'Messages.report', ('self._delivery_scope()', 'writer(self.store)'), 1),
 ('ag.entries', E_AG, 'Messages.capture', ('self._delivery_scope()', 'self.store.lock'), 1),
 ('ag.entries', E_AG, 'Messages.tick', ('self._delivery_scope()', 'self.store.lock'), 3),
 ('ag.setup', E_OWNER, 'enable_antigravity', ('delivery_scope()', 'writer(store)'), 1),
 ('peer.entries', E_PEER, 'PeerBridge.rpc', ('self.store.reservation.host_scope()', 'self.store.lock'), 2),
 ('peer.entries', E_PEER, 'SharedBridge.rpc', ('self.store.reservation.host_scope()', 'self.store.lock'), 2),
 ('peer.entries', E_PEER, 'PeerBridge.send', ('self.store.reservation.host_scope()', 'self.store.lock'), 2),
 ('peer.entries', E_PEER, 'PeerBridge.send', ('self.store.reservation.host_scope()', 'transaction(db, self.store.lock)'), 1),
 ('peer.entries', E_PEER, 'SharedBridge.send', ('self.store.reservation.host_scope()', 'self.store.lock'), 1),
 ('peer.entries', E_PEER, 'SharedBridge.send', ('self.store.reservation.host_scope()', 'transaction(self.store.db, self.store.lock)'), 1),
 ('claude.entries', E_CLAUDE, 'ClaudeMod.capability', ('self.store.reservation.host_scope()', 'self.store.lock', 'DeliveryRecords._borrowed(self.db).claude_connection_context(self.store.requests.mode)'), 1),
 ('claude.entries', E_CLAUDE, 'ClaudeMod.setup_status', ('self.store.reservation.host_scope()', 'self.store.lock', 'DeliveryRecords._borrowed(self.db).claude_connection_context(self.store.requests.mode)'), 1),
 ('protected.facts', E_PROTECTION, 'HostProtection.classify_request_ids', ('self.views.host.lock',), 1),
 ('protected.wrapper', E_HOST, 'MessagingStore._peer_payload', ('self.lock',), 1),
 ('attachment.target', E_ATTACHMENT, 'ClaudeAttachmentService._current', ('self.messaging.lock',), 1),
 ('attachment.target', E_ATTACHMENT, 'ClaudeAttachmentService._current', ('_crossing_scope(self.messaging._storage_views)',), 1),
 ('attachment.refuse', E_ATTACHMENT, 'ClaudeAttachmentService._refuse_blocked_send', ('_crossing_scope(self.messaging._storage_views)', 'self.messaging.lock'), 1),

 ('split.factory', 'src/officer_messaging.py', 'MessagingStore._split_requests', ('views.host.lock', 'views.bridge.lock'), 1),
 ('split.current', 'src/officer_messaging.py', 'MessagingStore._worker_current', ('self._worker_delivery_scope()', 'self.lock'), 1),
)


EVIDENCE_CALLS = (
 ('owner.verifier', E_PAGE, 'open_waiting.verifier', 'admin._caught_up', 1),
 ('owner.protected', E_PAGE, 'protected_record', 'admin.record', 1),
 ('owner.pagecalls', E_PAGE, 'caught_up', 'admin.caught_up', 1),
 ('owner.compatibility', 'src/peer_admin.py', 'held', 'peer_admin_host.held', 1),
 ('owner.compatibility', 'src/peer_admin.py', 'waiting', 'peer_admin_host.waiting', 1),
 ('owner.compatibility', 'src/peer_admin.py', '_waiting_public', 'peer_admin_host.waiting_public', 1),
 ('owner.compatibility', 'src/peer_admin.py', '_caught_up', 'peer_admin_host.caught_up', 1),
 ('owner.compatibility', 'src/peer_admin.py', 'open_waiting', 'peer_admin_host.open_waiting', 1),
 ('owner.compatibility', 'src/peer_admin.py', 'release_overdue', 'peer_admin_host.release_overdue', 1),
 ('owner.compatibility', 'src/peer_admin.py', 'handle_http', 'peer_admin_host.handle_http', 1),
 ('owner.pagecalls', E_PAGE, 'held', 'admin.held_state', 1),
 ('owner.pagecalls', E_PAGE, 'waiting', 'admin.waiting_state', 1),
 ('owner.pagecalls', E_PAGE, 'release_overdue', 'admin.release_due', 1),
 ('owner.pagecalls', E_PAGE, 'open_waiting', 'admin.prepare_open', 1),
 ('owner.pagecalls', E_PAGE, 'open_waiting', 'admin.record_opened', 1),
 ('owner.pagecalls', E_PAGE, 'handle_http', 'bridge_operations[handler.path]', 1),
 ('owner.pagecalls', E_PAGE, 'handle_http', 'host_operations[handler.path]', 1),
 ('owner.server', 'src/server.py', 'H.do_GET', 'peer_admin.handle_http', 1),
 ('owner.server', 'src/server.py', 'H.do_POST', 'peer_admin.handle_http', 1),
 ('ag.writer', E_AG, 'Messages.__init__', 'writer', 1),
 ('ag.writer', E_AG, 'Messages.poll', 'writer', 1),
 ('ag.writer', E_AG, 'Messages.report', 'writer', 1),
 ('ag.writer', E_OWNER, 'enable_antigravity', 'writer', 1),
 ('ag.http', E_AG, 'handle_http', 'service.poll', 1),
 ('ag.http', E_AG, 'handle_http', 'service.report', 1),
 ('peer.http', E_PEER, 'handle_http', 'bridge.rpc', 1),
 ('peer.http', E_PEER, 'handle_shared_http', 'bridge.rpc', 1),
 ('protected.wrapper', E_HOST, '_Reservation.payload', 'self.__store._peer_payload', 1),

 ('split.rows', 'src/officer_messaging.py', 'MessagingStore._rows', 'self._split_requests.rows', 1),
 ('split.save', 'src/officer_messaging.py', 'MessagingStore._save', 'self._split_requests.save', 1),
)
EVIDENCE_CONTAINED_CALLS = (
 ('owner.record', E_OWNER, 'record', ('store.reservation.host_scope()', 'store.lock'), 'store.reservation.payload', 1),
 ('owner.entries', E_OWNER, 'inspect', ('store.reservation.host_scope()', 'store.lock'), '_selection', 1),
 ('owner.entries', E_OWNER, 'retire', ('store.reservation.host_scope()', 'peer_bridge.transaction(store.db, store.lock)'), '_selection', 1),
 ('owner.entries', E_OWNER, 'held_state', ('store.reservation.host_scope()', 'store.lock'), '_held_item', 1),
 ('owner.entries', E_OWNER, 'held_state', ('store.reservation.host_scope()', 'store.lock'), '_waiting', 1),
 ('owner.entries', E_OWNER, 'waiting_state', ('store.reservation.host_scope()', 'store.lock'), '_waiting', 1),
 ('owner.entries', E_OWNER, 'waiting_items', ('store.reservation.host_scope()', 'store.lock'), '_waiting', 1),
 ('owner.entries', E_OWNER, 'record_opened', ('store.reservation.host_scope()', 'peer_bridge.transaction(store.db)'), 'lifecycle.record_event', 1),
 ('owner.entries', E_OWNER, 'dismiss_waiting', ('store.reservation.host_scope()', 'peer_bridge.transaction(store.db, store.lock)'), '_waiting_item', 1),
 ('owner.entries', E_OWNER, 'release_due', ('store.reservation.host_scope()', 'store.lock'), '_release_candidates', 1),
 ('owner.entries', E_OWNER, 'release_due', ('store.reservation.host_scope()', 'peer_bridge.transaction(store.db, store.lock)'), 'OwnerAdminOperations(store.db).update_release_evidence', 1),
 ('owner.entries', E_OWNER, '_automatic_retire', ('store.reservation.host_scope()', 'peer_bridge.transaction(store.db, store.lock)'), '_automatic_retire_in_transaction', 1),
 ('protected.facts', E_PROTECTION, 'HostProtection.classify_request_ids', ('self.views.host.lock',), 'self._facts', 1),
 ('protected.facts', E_PROTECTION, 'HostProtection.point', ('self.views.host.lock',), 'self._facts', 1),
 ('protected.wrapper', E_HOST, 'MessagingStore._peer_payload', ('self.lock',), 'self.host_protection.point', 1),
 ('attachment.target', E_ATTACHMENT, 'ClaudeAttachmentService._current', ('_crossing_scope(self.messaging._storage_views)',), 'self.messaging.mods.attachment_entry', 1),
 ('attachment.refuse', E_ATTACHMENT, 'ClaudeAttachmentService._refuse_blocked_send', ('_crossing_scope(self.messaging._storage_views)', 'self.messaging.lock'), 'peer_lifecycle.blockers', 1),

 ('split.current', 'src/officer_messaging.py', 'MessagingStore._worker_current', ('self._worker_delivery_scope()', 'self.lock'), 'protected_record', 1),
)


EVIDENCE_KEYWORDS = (
 ('ag.setup', 'src/server.py', 'H.do_POST', 'peer_admin.enable_antigravity', (('delivery_scope', 'MESSAGING._antigravity_delivery_scope'),)),
 ('ag.binding', E_HOST, 'MessagingStore.__init__', 'antigravity_messages.Messages', (('delivery_scope', 'self._antigravity_delivery_scope'),)),
)
EVIDENCE_NESTED = (
 ('protected.binding', E_PROTECTION, 'HostProtection.__init__', ('self.views.host.lock',), ('self.views.bridge.lock',)),
 ('protected.point', E_PROTECTION, 'HostProtection.point', ('self.views.host.lock',), ('self.views.bridge.lock',)),
 ('protected.bulk', E_PROTECTION, 'HostProtection.classified_rows', ('self.views.host.lock',), ('self.views.bridge.lock',)),
)
EVIDENCE_BODIES = (
 ('owner.verifier', E_PAGE, 'open_waiting.verifier', 'return admin._caught_up(store, row, name)'),
 ('ag.binding', E_HOST, 'MessagingStore._antigravity_delivery_scope', 'return _crossing_scope(self._storage_views)'),
 ('ag.writer', E_AG, 'writer', 'with store.requests.writer() as proof:\n    schema(store)\n    yield proof'),

 ('split.factory', 'src/officer_messaging.py', 'MessagingStore._split_requests', '"One explicitly split participant, bound lazily for this store\'s life."\nviews = self._storage_views\nif views.mode != \'split\':\n    raise SplitNotReady()\nwith views.host.lock, views.bridge.lock:\n    entry = self._split_requests_entry\n    if entry is None:\n        from duplum.split_requests import SplitRequestStore\n        from host_protection import HostProtection\n        entry = SplitRequestStore(views, HostProtection(self, views))\n        self._split_requests_entry = entry\n    elif entry.views.host.db is not views.host.db or entry.views.host.lock is not views.host.lock or entry.views.bridge.db is not views.bridge.db or (entry.views.bridge.lock is not views.bridge.lock):\n        raise SplitNotReady()\n    return entry'),
 ('split.nonblocking', 'src/officer_messaging.py', 'MessagingStore.delivery_record', '"Read-only: Motet\'s own record of a request a delivered envelope names, for labelling only.\\n\\n        Returns origin (\'owner\' route or \'peer\'), author (\'owner\', \'motet\' or \'unknown\'), agent, name, the time\\n        Motet recorded the request (created) and the SHA-256 of the exact envelope Motet sent, so a caller can confirm the words match; None when Motet holds no\\n        such request; False when the ledger was busy (it never waits behind delivery work). It never grants\\n        anything; an unknown author is never the owner."\nif not valid_uuid(request_id):\n    return None\nviews = self._storage_views\nif views.mode == \'split\':\n    if not views.host.lock.acquire(blocking=False):\n        return False\n    try:\n        if not views.bridge.lock.acquire(blocking=False):\n            return False\n        try:\n            rows = self._split_requests.rows(nonblocking=True)\n            if rows is False:\n                return False\n            row = next((r for r in rows if r.get(\'request_id\') == request_id), None)\n        except SplitNotReady:\n            raise self._split_unavailable() from None\n        finally:\n            views.bridge.lock.release()\n    finally:\n        views.host.lock.release()\nelse:\n    if not self.lock.acquire(blocking=False):\n        return False\n    try:\n        row = next((r for r in self._rows() if r.get(\'request_id\') == request_id), None)\n    finally:\n        self.lock.release()\nif row is None:\n    return None\norigin = \'peer\' if row.get(\'origin\') == \'peer\' else \'owner\'\nsent = outgoing_message(row)\nreturn {\'origin\': origin, \'author\': \'unknown\' if origin == \'peer\' else message_author(row), \'agent\': str(row.get(\'agent\') or \'\'), \'name\': str(row.get(\'name\') or \'\')[:120], \'created\': row[\'created\'] if self._timestamp(row.get(\'created\')) else None, \'envelope_sha256\': hashlib.sha256(sent.encode(\'utf-8\', \'surrogatepass\')).hexdigest() if isinstance(sent, str) else \'\'}'),

 ('split.participant', 'src/officer_messaging.py', '_Requests.write_in', 'try:\n    views = self.__store._storage_views\n    if not views.host.lock._is_owned() or not views.bridge.lock._is_owned():\n        raise SplitNotReady()\n    result = self.__store._split_requests.write_in(row, observations=observations, hold_observed=hold_observed)\n    return self.__store._count_split_result(result)\nexcept SplitNotReady:\n    raise self.__store._split_unavailable() from None\nexcept OwnerGuardError as error:\n    raise RequestStorageError(str(error)) from None'),
)
EVIDENCE_ORDERED_CALLS = (
 ('owner.entries', E_PAGE, 'open_waiting', ('_crossing_scope(store._storage_views)', 'store.lock'),
  ('admin.prepare_open', 'admin.verify_open', 'launch', 'admin.record_opened')),
)
EVIDENCE_NESTED_ARGUMENTS = frozenset({
 ('src/host_protection.py', 'HostProtection.__init__', 'argument', 'binding.bridge.db', 1),
 ('src/host_protection.py', 'HostProtection.point', 'argument', 'binding.bridge.db', 1),
 ('src/host_protection.py', 'HostProtection.point', 'argument', 'binding.bridge.db', 2),
 ('src/host_protection.py', 'HostProtection.classified_rows', 'argument', 'binding.bridge.db', 1),
 ('src/host_protection.py', 'HostProtection.classified_rows', 'argument', 'binding.bridge.db', 2),
})




# Dormant owner-client namespace operations; these do not close writer gates.
HOST_ID_ENDPOINT_SITES = {('src/officer_messaging.py', 'BridgeHost._host_id_scope', 'appearance', 'binding.bridge.db.in_transaction', 1): ('ordered: 5c1',
                                                                                                                  'Dormant owner-client ID component: exact H-before-D scope and '
                                                                                                                  'whole caller bodies are pinned; remaining host writer gates '
                                                                                                                  'stay open for 5c1.'),
 ('src/officer_messaging.py', 'BridgeHost._host_id_scope', 'appearance', 'binding.bridge.lock', 1): ('ordered: 5c1',
                                                                                                     'Dormant owner-client ID component: exact H-before-D scope and whole caller '
                                                                                                     'bodies are pinned; remaining host writer gates stay open for 5c1.'),
 ('src/officer_messaging.py', 'BridgeHost._host_id_scope', 'appearance', 'namespace.Namespace()', 1): ('ordered: 5c1',
                                                                                                       'Dormant owner-client ID component: exact H-before-D scope and whole caller '
                                                                                                       'bodies are pinned; remaining host writer gates stay open for 5c1.'),
 ('src/officer_messaging.py', 'BridgeHost._host_id_scope', 'appearance', 'namespace.NamespaceError()', 1): ('one-side',
                                                                                                            'Fixed typed answer or exception value only; no SQL, content or '
                                                                                                            'callback authority.'),
 ('src/officer_messaging.py', 'BridgeHost._host_id_scope', 'appearance', 'namespace.NamespaceError()', 2): ('one-side',
                                                                                                            'Fixed typed answer or exception value only; no SQL, content or '
                                                                                                            'callback authority.'),
 ('src/officer_messaging.py', 'BridgeHost._host_id_scope', 'appearance', 'namespace.NamespaceError()', 3): ('one-side',
                                                                                                            'Fixed typed answer or exception value only; no SQL, content or '
                                                                                                            'callback authority.'),
 ('src/officer_messaging.py', 'BridgeHost._host_id_scope', 'appearance', 'namespace.NamespaceError()', 4): ('one-side',
                                                                                                            'Fixed typed answer or exception value only; no SQL, content or '
                                                                                                            'callback authority.'),
 ('src/officer_messaging.py', 'BridgeHost._host_id_scope', 'appearance', 'package.storage_views.StorageViews', 1): ('ordered: 5c1',
                                                                                                                    'Dormant owner-client ID component: exact H-before-D scope and '
                                                                                                                    'whole caller bodies are pinned; remaining host writer gates '
                                                                                                                    'stay open for 5c1.'),
 ('src/officer_messaging.py', 'BridgeHost._host_id_scope', 'argument', 'binding.bridge.db', 1): ('ordered: 5c1',
                                                                                                 'Dormant owner-client ID component: exact H-before-D scope and whole caller '
                                                                                                 'bodies are pinned; remaining host writer gates stay open for 5c1.'),
 ('src/officer_messaging.py', 'BridgeHost._host_id_scope', 'argument', 'binding.bridge.lock', 1): ('ordered: 5c1',
                                                                                                   'Dormant owner-client ID component: exact H-before-D scope and whole caller '
                                                                                                   'bodies are pinned; remaining host writer gates stay open for 5c1.'),
 ('src/officer_messaging.py', 'BridgeHost._host_id_scope', 'call', 'binding.bridge.lock._is_owned', 1): ('ordered: 5c1',
                                                                                                         'Dormant owner-client ID component: exact H-before-D scope and whole '
                                                                                                         'caller bodies are pinned; remaining host writer gates stay open for '
                                                                                                         '5c1.'),
 ('src/officer_messaging.py', 'BridgeHost._host_id_scope', 'call', 'namespace.Namespace', 1): ('ordered: 5c1',
                                                                                               'Dormant owner-client ID component: exact H-before-D scope and whole caller bodies '
                                                                                               'are pinned; remaining host writer gates stay open for 5c1.'),
 ('src/officer_messaging.py', 'BridgeHost._host_id_scope', 'call', 'namespace.NamespaceError', 1): ('one-side',
                                                                                                    'Fixed typed answer or exception value only; no SQL, content or callback '
                                                                                                    'authority.'),
 ('src/officer_messaging.py', 'BridgeHost._host_id_scope', 'call', 'namespace.NamespaceError', 2): ('one-side',
                                                                                                    'Fixed typed answer or exception value only; no SQL, content or callback '
                                                                                                    'authority.'),
 ('src/officer_messaging.py', 'BridgeHost._host_id_scope', 'call', 'namespace.NamespaceError', 3): ('one-side',
                                                                                                    'Fixed typed answer or exception value only; no SQL, content or callback '
                                                                                                    'authority.'),
 ('src/officer_messaging.py', 'BridgeHost._host_id_scope', 'call', 'namespace.NamespaceError', 4): ('one-side',
                                                                                                    'Fixed typed answer or exception value only; no SQL, content or callback '
                                                                                                    'authority.'),
 ('src/officer_messaging.py', 'BridgeHost._host_id_scope', 'reference', 'binding.bridge.db', 1): ('ordered: 5c1',
                                                                                                  'Dormant owner-client ID component: exact H-before-D scope and whole caller '
                                                                                                  'bodies are pinned; remaining host writer gates stay open for 5c1.'),
 ('src/officer_messaging.py', 'BridgeHost._host_id_scope', 'reference', 'binding.bridge.db.in_transaction', 1): ('ordered: 5c1',
                                                                                                                 'Dormant owner-client ID component: exact H-before-D scope and '
                                                                                                                 'whole caller bodies are pinned; remaining host writer gates stay '
                                                                                                                 'open for 5c1.'),
 ('src/officer_messaging.py', 'BridgeHost._host_id_scope', 'reference', 'binding.bridge.lock', 1): ('ordered: 5c1',
                                                                                                    'Dormant owner-client ID component: exact H-before-D scope and whole caller '
                                                                                                    'bodies are pinned; remaining host writer gates stay open for 5c1.'),
 ('src/officer_messaging.py', 'BridgeHost._host_id_scope', 'reference', 'binding.bridge.lock', 2): ('ordered: 5c1',
                                                                                                    'Dormant owner-client ID component: exact H-before-D scope and whole caller '
                                                                                                    'bodies are pinned; remaining host writer gates stay open for 5c1.'),
 ('src/officer_messaging.py', 'BridgeHost.host_id_status', 'appearance', 'namespace.NamespaceError', 1): ('one-side',
                                                                                                          'Fixed typed answer or exception value only; no SQL, content or callback '
                                                                                                          'authority.'),
 ('src/officer_messaging.py', 'BridgeHost.host_id_status', 'appearance', 'package.host_ids.HostIdStatus()', 1): ('one-side',
                                                                                                                 'Fixed typed answer or exception value only; no SQL, content or '
                                                                                                                 'callback authority.'),
 ('src/officer_messaging.py', 'BridgeHost.host_id_status', 'appearance', 'package.host_ids.HostIdStatus()', 2): ('one-side',
                                                                                                                 'Fixed typed answer or exception value only; no SQL, content or '
                                                                                                                 'callback authority.'),
 ('src/officer_messaging.py', 'BridgeHost.host_id_status', 'appearance', 'package.host_ids.HostIdStatus()', 3): ('one-side',
                                                                                                                 'Fixed typed answer or exception value only; no SQL, content or '
                                                                                                                 'callback authority.'),
 ('src/officer_messaging.py', 'BridgeHost.host_id_status', 'appearance', 'package.host_ids.HostIdStatus()', 4): ('one-side',
                                                                                                                 'Fixed typed answer or exception value only; no SQL, content or '
                                                                                                                 'callback authority.'),
 ('src/officer_messaging.py', 'BridgeHost.host_id_status', 'appearance', 'package.host_ids.HostIdStatus()', 5): ('one-side',
                                                                                                                 'Fixed typed answer or exception value only; no SQL, content or '
                                                                                                                 'callback authority.'),
 ('src/officer_messaging.py', 'BridgeHost.host_id_status', 'call', 'namespace.host_id_status', 1): ('ordered: 5c1',
                                                                                                    'Dormant owner-client ID component: exact H-before-D scope and whole caller '
                                                                                                    'bodies are pinned; remaining host writer gates stay open for 5c1.'),
 ('src/officer_messaging.py', 'BridgeHost.host_id_status', 'call', 'package.host_ids.HostIdStatus', 1): ('one-side',
                                                                                                         'Fixed typed answer or exception value only; no SQL, content or callback '
                                                                                                         'authority.'),
 ('src/officer_messaging.py', 'BridgeHost.host_id_status', 'call', 'package.host_ids.HostIdStatus', 2): ('one-side',
                                                                                                         'Fixed typed answer or exception value only; no SQL, content or callback '
                                                                                                         'authority.'),
 ('src/officer_messaging.py', 'BridgeHost.host_id_status', 'call', 'package.host_ids.HostIdStatus', 3): ('one-side',
                                                                                                         'Fixed typed answer or exception value only; no SQL, content or callback '
                                                                                                         'authority.'),
 ('src/officer_messaging.py', 'BridgeHost.host_id_status', 'call', 'package.host_ids.HostIdStatus', 4): ('one-side',
                                                                                                         'Fixed typed answer or exception value only; no SQL, content or callback '
                                                                                                         'authority.'),
 ('src/officer_messaging.py', 'BridgeHost.host_id_status', 'call', 'package.host_ids.HostIdStatus', 5): ('one-side',
                                                                                                         'Fixed typed answer or exception value only; no SQL, content or callback '
                                                                                                         'authority.'),
 ('src/officer_messaging.py', 'BridgeHost.host_id_status', 'reference', 'package.host_ids.HostIdState.DELIVERY', 1): ('one-side',
                                                                                                                      'Fixed typed answer or exception value only; no SQL, content '
                                                                                                                      'or callback authority.'),
 ('src/officer_messaging.py', 'BridgeHost.host_id_status', 'reference', 'package.host_ids.HostIdState.FREE', 1): ('one-side',
                                                                                                                  'Fixed typed answer or exception value only; no SQL, content or '
                                                                                                                  'callback authority.'),
 ('src/officer_messaging.py', 'BridgeHost.host_id_status', 'reference', 'package.host_ids.HostIdState.RESERVED', 1): ('one-side',
                                                                                                                      'Fixed typed answer or exception value only; no SQL, content '
                                                                                                                      'or callback authority.'),
 ('src/officer_messaging.py', 'BridgeHost.host_id_status', 'reference', 'package.host_ids.HostIdState.UNAVAILABLE', 1): ('one-side',
                                                                                                                         'Fixed typed answer or exception value only; no SQL, '
                                                                                                                         'content or callback authority.'),
 ('src/officer_messaging.py', 'BridgeHost.host_id_status', 'reference', 'package.host_ids.HostIdState.UNAVAILABLE', 2): ('one-side',
                                                                                                                         'Fixed typed answer or exception value only; no SQL, '
                                                                                                                         'content or callback authority.'),
 ('src/officer_messaging.py', 'BridgeHost.reserve_host_id', 'appearance', 'namespace.NamespaceError', 1): ('one-side',
                                                                                                           'Fixed typed answer or exception value only; no SQL, content or '
                                                                                                           'callback authority.'),
 ('src/officer_messaging.py', 'BridgeHost.reserve_host_id', 'call', 'namespace.reserve', 1): ('ordered: 5c1',
                                                                                              'Dormant owner-client ID component: exact H-before-D scope and whole caller bodies '
                                                                                              'are pinned; remaining host writer gates stay open for 5c1.'),
 ('src/officer_messaging.py', 'BridgeHost.reserve_host_id', 'reference', 'package.host_ids.HostIdReservation.RESERVED', 1): ('one-side',
                                                                                                                             'Fixed typed answer or exception value only; no SQL, '
                                                                                                                             'content or callback authority.'),
 ('src/officer_messaging.py', 'BridgeHost.reserve_host_id', 'reference', 'package.host_ids.HostIdReservation.TAKEN', 1): ('one-side',
                                                                                                                          'Fixed typed answer or exception value only; no SQL, '
                                                                                                                          'content or callback authority.'),
 ('src/officer_messaging.py', 'BridgeHost.reserve_host_id', 'reference', 'package.host_ids.HostIdReservation.UNAVAILABLE', 1): ('one-side',
                                                                                                                                'Fixed typed answer or exception value only; no '
                                                                                                                                'SQL, content or callback authority.'),
 ('src/officer_messaging.py', 'BridgeHost.reserve_host_id', 'reference', 'package.host_ids.HostIdReservation.UNAVAILABLE', 2): ('one-side',
                                                                                                                                'Fixed typed answer or exception value only; no '
                                                                                                                                'SQL, content or callback authority.'),
 ('src/officer_messaging.py', 'BridgeHost.reserve_host_id', 'reference', 'package.host_ids.HostIdReservation.UNAVAILABLE', 3): ('one-side',
                                                                                                                                'Fixed typed answer or exception value only; no '
                                                                                                                                'SQL, content or callback authority.')}
OUTSIDE_PARENTS.update(HOST_ID_ENDPOINT_SITES)
ORDERED_EVIDENCE.update({key: ('ordered: 5c1', 'host.ids')
                         for key, (status, _) in HOST_ID_ENDPOINT_SITES.items() if status == 'ordered: 5c1'})
EVIDENCE_ROUTES['host.ids'] = ('host.ids',)
EVIDENCE_SCOPES += (('host.ids', 'src/officer_messaging.py', 'BridgeHost._host_id_scope', ('views.host.lock', 'views.bridge.lock'), 1),)
EVIDENCE_BODIES += (('host.ids', 'src/officer_messaging.py', 'BridgeHost._host_id_scope', "'Owner-facing operations borrow H then D, before either writer starts.\\n\\n        These are owner-client methods, not additional callbacks the bridge may\\n        make on its host; the fourteen-name host dependency contract stays put.\\n        '\nfrom duplum.namespace import Namespace, NamespaceError\ntry:\n    views = self.__store._storage_views\nexcept AttributeError:\n    raise NamespaceError('unavailable') from None\nif type(views) is not StorageViews or views.mode != 'split':\n    raise NamespaceError('unavailable')\nif views.bridge.lock._is_owned() and (not views.host.lock._is_owned()):\n    raise NamespaceError('unavailable')\nwith views.host.lock, views.bridge.lock:\n    if views.host.db.in_transaction or views.bridge.db.in_transaction:\n        raise NamespaceError('unavailable')\n    yield Namespace(views.bridge.db, views.bridge.lock)"), ('host.ids', 'src/officer_messaging.py', 'BridgeHost.reserve_host_id', "'Reserve a fresh control/managed ID before H writes; a failure stays burned.'\nfrom duplum.namespace import NamespaceError\nif category not in ('control', 'managed'):\n    return HostIdReservation.UNAVAILABLE\ntry:\n    with self._host_id_scope() as namespace:\n        namespace.reserve(ident, category)\nexcept NamespaceError as error:\n    if str(error) in ('class_conflict', 'namespace_conflict'):\n        return HostIdReservation.TAKEN\n    return HostIdReservation.UNAVAILABLE\nexcept sqlite3.Error:\n    return HostIdReservation.UNAVAILABLE\nreturn HostIdReservation.RESERVED"), ('host.ids', 'src/officer_messaging.py', 'BridgeHost.host_id_status', '"Read D authority in one snapshot, without reserving an ask\'s future ID."\nfrom duplum.namespace import NamespaceError\ntry:\n    with self._host_id_scope() as namespace:\n        value = namespace.host_id_status(ident)\nexcept (NamespaceError, sqlite3.Error):\n    return HostIdStatus(HostIdState.UNAVAILABLE)\nif value == \'free\':\n    return HostIdStatus(HostIdState.FREE)\nif value == \'delivery\':\n    return HostIdStatus(HostIdState.DELIVERY)\nif isinstance(value, str) and value.startswith(\'reserved:\'):\n    return HostIdStatus(HostIdState.RESERVED, value[len(\'reserved:\'):])\nreturn HostIdStatus(HostIdState.UNAVAILABLE)'))

# 5c1 managed/ask closure: finite changed sites, not inferred permissions.
HOST_ID_WRITER_REMOVED_SITES = frozenset({
    ('src/managed_claude_http.py', 'handle_http', 'argument', 'codex.MessagingError()', 1),
    ('src/managed_claude_http.py', 'handle_http', 'argument', 'codex.MessagingError()', 2),
    ('src/managed_claude_http.py', 'handle_http', 'argument', 'codex.status', 1),
    ('src/managed_claude_http.py', 'handle_http', 'argument', 'codex.status', 2),
    ('src/managed_claude_http.py', 'handle_http', 'argument', 'package.split_requests.SplitNotReady()', 1),
    ('src/managed_claude_http.py', 'handle_http', 'argument', 'package.split_requests.SplitNotReady()', 2),
    ('src/managed_claude_http.py', 'handle_http', 'call', 'codex.MessagingError', 1),
    ('src/managed_claude_http.py', 'handle_http', 'call', 'codex.MessagingError', 2),
    ('src/managed_claude_http.py', 'handle_http', 'call', 'package.split_requests.SplitNotReady', 1),
    ('src/managed_claude_http.py', 'handle_http', 'call', 'package.split_requests.SplitNotReady', 2),
    ('src/managed_claude_http.py', 'handle_http', 'reference', 'codex.status', 1),
    ('src/managed_claude_http.py', 'handle_http', 'reference', 'codex.status', 2),
    ('src/managed_claude_http.py', 'handle_http.error', 'argument', 'codex.status', 1),
    ('src/managed_claude_http.py', 'handle_http.reply', 'argument', 'codex.status', 1),
})
for _key in HOST_ID_WRITER_REMOVED_SITES:
    OUTSIDE_PARENTS.pop(_key)
HOST_ID_WRITER_SITES = {
    ('src/managed_claude_http.py', 'handle_http', 'appearance', 'codex.MessagingError', 1): ('one-side', 'Fixed typed policy/error value only; no SQL or callback authority.'),
    ('src/managed_claude_http.py', 'handle_http', 'appearance', 'codex.MessagingError', 2): ('one-side', 'Fixed typed policy/error value only; no SQL or callback authority.'),
    ('src/managed_claude_http.py', 'handle_http', 'sql', 'requests', 1): ('ordered: 5c1', 'Managed host lookup remains under H, after durable D reservation, before service decision; exact caller body pinned.'),
    ('src/managed_claude_http.py', 'handle_http', 'sql', 'requests', 2): ('ordered: 5c1', 'Managed host lookup remains under H, after durable D reservation, before service decision; exact caller body pinned.'),
    ('src/managed_claude_http.py', 'handle_http', 'sql_definition', 'requests', 1): ('ordered: 5c1', 'Managed host lookup remains under H, after durable D reservation, before service decision; exact caller body pinned.'),
    ('src/managed_claude_http.py', 'handle_http', 'sql_definition', 'requests', 2): ('ordered: 5c1', 'Managed host lookup remains under H, after durable D reservation, before service decision; exact caller body pinned.'),
    ('src/officer_messaging.py', 'MessagingStore._host_id', 'appearance', 'bridge_host.host_id_status().state', 1): ('one-side', 'Fixed typed policy/error value only; no SQL or callback authority.'),
    ('src/officer_messaging.py', 'MessagingStore._host_id', 'appearance', 'bridge_host.host_id_status().state', 2): ('one-side', 'Fixed typed policy/error value only; no SQL or callback authority.'),
    ('src/officer_messaging.py', 'MessagingStore._host_id', 'appearance', 'codex.MessagingError()', 1): ('one-side', 'Fixed typed policy/error value only; no SQL or callback authority.'),
    ('src/officer_messaging.py', 'MessagingStore._host_id', 'appearance', 'codex.MessagingError()', 2): ('one-side', 'Fixed typed policy/error value only; no SQL or callback authority.'),
    ('src/officer_messaging.py', 'MessagingStore._host_id', 'appearance', 'codex.MessagingError()', 3): ('one-side', 'Fixed typed policy/error value only; no SQL or callback authority.'),
    ('src/officer_messaging.py', 'MessagingStore._host_id', 'appearance', 'package.host_ids.HostIdStatus', 1): ('one-side', 'Fixed typed policy/error value only; no SQL or callback authority.'),
    ('src/officer_messaging.py', 'MessagingStore._host_id', 'call', 'bridge_host.host_id_status', 1): ('ordered: 5c1', 'Known host ID policy under H, before H writer; exact typed endpoint route and caller bodies pinned.'),
    ('src/officer_messaging.py', 'MessagingStore._host_id', 'call', 'bridge_host.reserve_host_id', 1): ('ordered: 5c1', 'Known host ID policy under H, before H writer; exact typed endpoint route and caller bodies pinned.'),
    ('src/officer_messaging.py', 'MessagingStore._host_id', 'call', 'codex.MessagingError', 1): ('one-side', 'Fixed typed policy/error value only; no SQL or callback authority.'),
    ('src/officer_messaging.py', 'MessagingStore._host_id', 'call', 'codex.MessagingError', 2): ('one-side', 'Fixed typed policy/error value only; no SQL or callback authority.'),
    ('src/officer_messaging.py', 'MessagingStore._host_id', 'call', 'codex.MessagingError', 3): ('one-side', 'Fixed typed policy/error value only; no SQL or callback authority.'),
    ('src/officer_messaging.py', 'MessagingStore._host_id', 'reference', 'bridge_host.host_id_status().state', 1): ('one-side', 'Fixed typed policy/error value only; no SQL or callback authority.'),
    ('src/officer_messaging.py', 'MessagingStore._host_id', 'reference', 'bridge_host.host_id_status().state', 2): ('one-side', 'Fixed typed policy/error value only; no SQL or callback authority.'),
    ('src/officer_messaging.py', 'MessagingStore._host_id', 'reference', 'package.host_ids.HostIdReservation.RESERVED', 1): ('one-side', 'Fixed typed policy/error value only; no SQL or callback authority.'),
    ('src/officer_messaging.py', 'MessagingStore._host_id', 'reference', 'package.host_ids.HostIdReservation.TAKEN', 1): ('one-side', 'Fixed typed policy/error value only; no SQL or callback authority.'),
    ('src/officer_messaging.py', 'MessagingStore._host_id', 'reference', 'package.host_ids.HostIdState.DELIVERY', 1): ('one-side', 'Fixed typed policy/error value only; no SQL or callback authority.'),
    ('src/officer_messaging.py', 'MessagingStore._host_id', 'reference', 'package.host_ids.HostIdState.DELIVERY', 2): ('one-side', 'Fixed typed policy/error value only; no SQL or callback authority.'),
    ('src/officer_messaging.py', 'MessagingStore._host_id', 'reference', 'package.host_ids.HostIdState.FREE', 1): ('one-side', 'Fixed typed policy/error value only; no SQL or callback authority.'),
    ('src/officer_messaging.py', 'MessagingStore._host_id', 'reference', 'package.host_ids.HostIdState.FREE', 2): ('one-side', 'Fixed typed policy/error value only; no SQL or callback authority.'),
    ('src/officer_messaging.py', 'MessagingStore._host_id', 'reference', 'package.host_ids.HostIdState.RESERVED', 1): ('one-side', 'Fixed typed policy/error value only; no SQL or callback authority.'),
    ('src/officer_messaging.py', 'MessagingStore.claim_ask', 'appearance', 'codex.MessagingError()', 7): ('one-side', 'Fixed typed policy/error value only; no SQL or callback authority.'),
    ('src/officer_messaging.py', 'MessagingStore.claim_ask', 'call', 'codex.MessagingError', 7): ('one-side', 'Fixed typed policy/error value only; no SQL or callback authority.'),
}
OUTSIDE_PARENTS.update(HOST_ID_WRITER_SITES)
ORDERED_EVIDENCE.update({key: ('ordered: 5c1', 'host.ids.writers')
                         for key, (status, _) in HOST_ID_WRITER_SITES.items() if status == 'ordered: 5c1'})
EVIDENCE_ROUTES['host.ids.writers'] = ('host.ids', 'host.ids.writers')
EVIDENCE_BODIES += (
    ('host.ids.writers', 'src/officer_messaging.py', 'MessagingStore._host_id', '"Apply one owner-ID policy under H, before opening its writer.\\n\\n        Fresh controls/managed operations burn D\'s reservation before H writes.\\n        Asks share delivery IDs and never reserve. The caller keeps H through\\n        its own write; fulfilment/absence callers remain in the next closure.\\n        "\nviews = self._storage_views\nif views.mode != \'split\':\n    return True\nif kind not in (\'control\', \'managed\', \'ask\', \'absence\', \'fulfilment\'):\n    raise ValueError(\'Unknown host ID rule.\')\nif not views.host.lock._is_owned():\n    raise MessagingError(503, str(self._split_unavailable()))\nif kind in (\'control\', \'managed\'):\n    result = self.bridge_host.reserve_host_id(ident, kind)\n    if result is HostIdReservation.RESERVED:\n        return True\n    if result is HostIdReservation.TAKEN:\n        return False\n    raise MessagingError(503, str(self._split_unavailable()))\nresult = self.bridge_host.host_id_status(ident)\nif type(result) is not HostIdStatus or result.state not in (HostIdState.FREE, HostIdState.DELIVERY, HostIdState.RESERVED):\n    raise MessagingError(503, str(self._split_unavailable()))\nif kind == \'absence\':\n    return result.state is HostIdState.FREE\nif kind == \'fulfilment\':\n    return result.state is HostIdState.DELIVERY\nreturn result.state in (HostIdState.FREE, HostIdState.DELIVERY)'),
    ('host.ids.writers', 'src/officer_messaging.py', 'MessagingStore.claim_ask', "'Claim interpretation once. A crash while planning never reruns a model.'\nif not valid_uuid(request_id):\n    raise MessagingError(400, 'A valid request identifier is required.')\nif not isinstance(user_text, str) or not user_text.strip() or len(user_text) > 4000 or ('\\x00' in user_text):\n    raise MessagingError(400, 'The latest request must contain between one and four thousand characters.')\ntry:\n    user_text.encode('utf-8')\nexcept UnicodeError:\n    raise MessagingError(400, 'The request contains invalid text.')\nwith self.lock:\n    self._reject_attachment_reservation(request_id)\n    self._reject_expired_control(request_id)\n    old = self.db.execute('SELECT user_text, decision FROM asks WHERE id=?', (request_id,)).fetchone()\n    if old:\n        if old[0] != user_text:\n            raise MessagingError(409, 'That request identifier belongs to different text.')\n        if old[1] is None:\n            raise MessagingError(409, 'Request interpretation already started; check status. It will not be resent.')\n        return json.loads(old[1])\n    if self._storage_views.mode == 'split' and (not self._host_id(request_id, 'ask')):\n        raise MessagingError(409, 'That identifier belongs to another owner or peer operation.')\n    now = time.time()\n    with self.db:\n        unreserved = self._unreserved('asks.id')\n        self.db.execute(f'DELETE FROM asks WHERE created < ? AND {unreserved}', (now - RETENTION,))\n        count, recent = self.db.execute(f'SELECT COUNT(*), COALESCE(SUM(created > ?),0) FROM asks WHERE {unreserved}', (now - 60,)).fetchone()\n        if count >= MAX_RECORDS or recent >= 20:\n            raise MessagingError(429, 'Too many Motet requests are being kept. Try again later.')\n        self.db.execute('INSERT INTO asks VALUES (?,?,?,NULL)', (request_id, user_text, now))\n    return None"),
    ('host.ids.writers', 'src/managed_claude_http.py', 'handle_http', "handler.close_connection = True\nhandler.request_body_limit = MAX_BODY\ndef reply(status, value):\n    handler.connection.settimeout(2)\n    try:\n        return handler.send(status, json.dumps(value, allow_nan=False).encode(), 'application/json; charset=utf-8')\n    except (BrokenPipeError, ConnectionResetError, TimeoutError, socket.timeout):\n        return None\ndef error(status, code, message):\n    return reply(status, {'schemaVersion': 1, 'error': {'code': code, 'message': message}})\ndef headers(name):\n    return handler.headers.get_all(name, [])\nhosts, origins = (headers('Host'), headers('Origin'))\nlocal = ['127.0.0.1:%d' % port, 'localhost:%d' % port]\nif len(hosts) != 1 or hosts[0] not in local or len(origins) > 1 or (origins and origins[0] not in ['http://' + x for x in local]) or (not header_key(handler.headers, owner_key)):\n    return error(403, 'forbidden', 'Owner authentication is required.')\ntry:\n    parsed = urllib.parse.urlsplit(handler.path)\n    if parsed.query or parsed.fragment or '?' in handler.path or ('#' in handler.path) or parsed.scheme or parsed.netloc or ('%' in parsed.path) or (not parsed.path.startswith('/api/managed-claude/')):\n        raise NewChatError('invalid_request', 'Invalid Managed Claude route.', 400)\n    route = parsed.path\n    if service is None or not service.enabled or service.demo:\n        raise NewChatError('unavailable', 'Managed Claude is unavailable on this host.', 503)\n    if handler.command == 'GET':\n        if headers('Transfer-Encoding') or any((v != '0' for v in headers('Content-Length'))) or len(headers('Content-Length')) > 1:\n            raise NewChatError('invalid_request', 'GET requests cannot contain a body.', 400)\n        match = re.fullmatch('/api/managed-claude/runs/([0-9a-f-]{36})', route)\n        if match:\n            return reply(200, _status(service, match[1]))\n        raise NewChatError('unknown_route', 'Unknown Managed Claude route.', 404)\n    if handler.command != 'POST':\n        raise NewChatError('unknown_route', 'Unknown Managed Claude route.', 404)\n    lengths = headers('Content-Length')\n    if headers('Transfer-Encoding') or len(lengths) != 1 or (not re.fullmatch('[0-9]+', lengths[0])) or (len(lengths[0]) > 6) or (int(lengths[0]) < 1):\n        handler.request_body_rejected = True\n        raise NewChatError('invalid_request', 'A bounded JSON body is required.', 400)\n    if int(lengths[0]) > MAX_BODY:\n        handler.request_body_rejected = True\n        raise NewChatError('body_too_large', 'The Managed Claude request is too large.', 413)\n    content_types = headers('Content-Type')\n    if len(content_types) != 1 or content_types[0].lower().replace(' ', '') not in ('application/json', 'application/json;charset=utf-8'):\n        raise NewChatError('invalid_request', 'Use an application/json request body.', 400)\n\n    def pairs(items):\n        out = {}\n        for key, value in items:\n            if key in out:\n                raise ValueError()\n            out[key] = value\n        return out\n\n    def constant(_):\n        raise ValueError()\n\n    def finite(value):\n        number = float(value)\n        if not math.isfinite(number):\n            raise ValueError()\n        return number\n    try:\n        deadline = time.monotonic() + 2\n        raw = bytearray()\n        while len(raw) < int(lengths[0]):\n            remaining = deadline - time.monotonic()\n            if remaining <= 0:\n                raise TimeoutError()\n            handler.connection.settimeout(remaining)\n            chunk = handler.rfile.read1(int(lengths[0]) - len(raw))\n            if not chunk:\n                raise ValueError()\n            raw.extend(chunk)\n        data = json.loads(raw.decode('utf-8'), object_pairs_hook=pairs, parse_constant=constant, parse_float=finite)\n        if type(data) is not dict:\n            raise ValueError()\n    except (ValueError, UnicodeError, OSError, RecursionError):\n        raise NewChatError('invalid_request', 'Invalid JSON request body.', 400) from None\n    match = re.fullmatch('/api/managed-claude/runs/([0-9a-f-]{36})/permissions/([0-9a-f-]{36})', route)\n    if match:\n        if set(data) != {'requestId', 'decision'} or not canonical_uuid(data['requestId']) or data['decision'] not in ('allow', 'deny'):\n            raise NewChatError('invalid_request', 'Expected requestId and an allow or deny decision.', 400)\n        with owner_store.lock if owner_store is not None else nullcontext():\n            if owner_store is not None and owner_store._storage_views.mode == 'split':\n                try:\n                    if not owner_store._host_id(data['requestId'], 'managed'):\n                        raise NewChatError('request_conflict', 'That identifier belongs to another owner or peer operation.', 409)\n                except MessagingError as refusal:\n                    return error(refusal.status, 'unavailable', str(refusal))\n            if owner_store is not None and any((owner_store.db.execute(query, (data['requestId'],)).fetchone() for query in ('SELECT 1 FROM requests WHERE id=?', 'SELECT 1 FROM controls WHERE id=?', 'SELECT 1 FROM expired_controls WHERE id=?'))):\n                raise NewChatError('request_conflict', 'That identifier belongs to another owner or peer operation.', 409)\n            value = service.decide(match[1], match[2], data['requestId'], data['decision'])\n        return reply(200, {'schemaVersion': 1, **{k: value[k] for k in ('requestId', 'permissionId', 'decision', 'state', 'decisionState', 'resolutionReason', 'resolvedAt') if k in value}})\n    match = re.fullmatch('/api/managed-claude/runs/([0-9a-f-]{36})/stop', route)\n    if match:\n        if set(data) != {'requestId', 'agent'} or not canonical_uuid(data['requestId']) or type(data['agent']) is not str or (len(data['agent']) > 80):\n            raise NewChatError('invalid_request', 'Expected requestId and the chat to stop.', 400)\n        if not data['agent'].startswith('c:'):\n            raise NewChatError('not_managed', 'Motet did not start this chat, so it cannot stop it.', 404)\n        with owner_store.lock if owner_store is not None else nullcontext():\n            if owner_store is not None and owner_store._storage_views.mode == 'split':\n                try:\n                    if not owner_store._host_id(data['requestId'], 'managed'):\n                        raise NewChatError('request_conflict', 'That identifier belongs to another owner or peer operation.', 409)\n                except MessagingError as refusal:\n                    return error(refusal.status, 'unavailable', str(refusal))\n            if owner_store is not None and any((owner_store.db.execute(query, (data['requestId'],)).fetchone() for query in ('SELECT 1 FROM requests WHERE id=?', 'SELECT 1 FROM controls WHERE id=?', 'SELECT 1 FROM expired_controls WHERE id=?'))):\n                raise NewChatError('request_conflict', 'That identifier belongs to another owner or peer operation.', 409)\n        value = service.stop(match[1], data['requestId'], data['agent'])\n        return reply(200, {'schemaVersion': 1, **{k: value[k] for k in ('requestId', 'runId', 'agent', 'state', 'ownerStop', 'already')}})\n    raise NewChatError('unknown_route', 'Unknown Managed Claude route.', 404)\nexcept NewChatError as exc:\n    return error(exc.status, exc.code, exc.message)\nexcept (ValueError, TypeError, OverflowError, UnicodeError):\n    return error(400, 'invalid_request', 'Invalid Managed Claude request.')\nexcept Exception:\n    return error(503, 'unavailable', 'Managed Claude is unavailable on this host.')"),
)



@lru_cache(maxsize=None)
def _tree(source):
    return ast.parse(source)

SPLIT_ERROR_IMPORT_PATHS = frozenset({'src/officer_messaging.py', 'src/server.py'})

SPLIT_ERROR_CONSTRUCTORS = {('src/officer_messaging.py', 'MessagingStore._count_split_result'): (1, None),

 ('src/officer_messaging.py', 'MessagingStore._prune_split'): (2, None),
 ('src/officer_messaging.py', 'MessagingStore._prune_split_host'): (1, None),
 ('src/officer_messaging.py', 'MessagingStore._prune_split_host.cleanup'): (1, None),

 ('src/officer_messaging.py', 'MessagingStore._save'): (2, 'self'),
 ('src/officer_messaging.py', 'MessagingStore._split_requests'): (2, None),
 ('src/officer_messaging.py', 'MessagingStore._split_unavailable'): (1, None),
 ('src/officer_messaging.py', 'MessagingStore._worker_current'): (1, 'self'),
 ('src/officer_messaging.py', 'MessagingStore.submit'): (1, 'self'),

 ('src/officer_messaging.py', '_Requests.write_in'): (1, None),
 ('src/officer_messaging.py', '_Reservation.owner_slots'): (1, 'store'),

 ('src/server.py', 'officer_retry_admission'): (1, 'MESSAGING')}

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
    'MessagingStore._prune_split': "def _prune_split(self, rows, now, *, ordinary_only=False):\n    views = self._storage_views\n    if views.bridge.lock._is_owned() and (not views.host.lock._is_owned()):\n        raise SplitNotReady()\n    with views.host.lock, views.bridge.lock:\n        if self.db.in_transaction or views.bridge.db.in_transaction:\n            raise SplitNotReady()\n        guard = self._attachment_guard\n        if guard is not None:\n            guard.require_unshadowed()\n            guard.require_schema()\n            guard.require_neutral()\n        retained, expired = self._split_requests.prune(rows, now, ordinary_only=ordinary_only)\n        fulfillments = self.db.execute('SELECT request_id,control_request_id,confirmed_at FROM request_fulfillments').fetchall()\n        ids = tuple(dict.fromkeys((ident for ident, _, _ in fulfillments)))\n        present = DeliveryRecords(views.bridge.db, views.bridge.lock).retention_request_ids(ids)\n        from duplum.namespace import Namespace\n        namespace = Namespace(views.bridge.db, views.bridge.lock)\n        candidates = {row['request_id'] for row in retained}\n        candidates.update((ident for item in fulfillments for ident in item[:2]))\n        protected = {ident for ident in candidates if namespace.foreign_class(ident) == 'attachment'}\n        return self._prune_split_host(retained, now, expired, fulfillments, present, protected)",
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


def dormant_split_imports(trees):
    """Exact errors and the single guarded lazy factory; no other unit import."""
    found = []
    for path, tree in trees.items():
        allowed, errors = split_error_permissions(tree, path)
        factory_imports, _ = split_factory_permissions(tree, path)
        allowed |= factory_imports
        if errors or split_factory_reader_failures(tree, path):
            found.append(path)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [node.module] + [(node.module + '.' + alias.name) if node.module else alias.name for alias in node.names]
            elif (isinstance(node, ast.Call) and dotted(node.func).rsplit('.', 1)[-1] in ('__import__', 'import_module')
                  and node.args and isinstance(node.args[0], ast.Constant)):
                names = [node.args[0].value]
            elif isinstance(node, ast.Attribute) and node.attr in ('MoveHostOperations', 'MoveBridgeOperations', 'import_snapshot'):
                names = [node.attr]
            else:
                continue
            forbidden = {'split_requests', 'split_fixture_support', 'move_import', 'move_storage'}
            if path not in ('duplum/src/duplum/move_import.py', 'duplum/src/duplum/move_storage.py'):
                forbidden |= {'MoveHostOperations', 'MoveBridgeOperations', 'import_snapshot'}
            if path != 'duplum/src/duplum/move_storage.py':
                forbidden.add('move_journals')
            if (any(type(value) is str and forbidden & set(value.split('.')) for value in names)
                    and id(node) not in allowed):
                found.append(path)
    return list(dict.fromkeys(found))


# Exact control, fulfilment and unsent 5c1 authority.
HOST_ID_CONTROL_SITES = {('src/officer_messaging.py', 'MessagingStore._existing_control', 'appearance', 'codex.MessagingError()', 5): ('one-side', 'Typed scalar/error value only; no SQL or callback authority.'), ('src/officer_messaging.py', 'MessagingStore._existing_control', 'call', 'codex.MessagingError', 5): ('one-side', 'Typed scalar/error value only; no SQL or callback authority.'), ('src/officer_messaging.py', 'MessagingStore._existing_control', 'sql', 'requests', 1): ('ordered: 5c1', 'Exact control/fulfilment or unsent authority prepared under H before its writer; fixed caller body pin.'), ('src/officer_messaging.py', 'MessagingStore._host_id', 'appearance', 'bridge_host.host_id_status().state', 3): ('one-side', 'Typed scalar/error value only; no SQL or callback authority.'), ('src/officer_messaging.py', 'MessagingStore._host_id', 'appearance', 'bridge_host.host_id_status().state', 4): ('one-side', 'Typed scalar/error value only; no SQL or callback authority.'), ('src/officer_messaging.py', 'MessagingStore._host_id', 'reference', 'bridge_host.host_id_status().state', 3): ('one-side', 'Typed scalar/error value only; no SQL or callback authority.'), ('src/officer_messaging.py', 'MessagingStore._host_id', 'reference', 'bridge_host.host_id_status().state', 4): ('one-side', 'Typed scalar/error value only; no SQL or callback authority.'), ('src/officer_messaging.py', 'MessagingStore._host_id', 'reference', 'package.host_ids.HostIdState.DELIVERY', 3): ('one-side', 'Typed scalar/error value only; no SQL or callback authority.'), ('src/officer_messaging.py', 'MessagingStore._host_id', 'reference', 'package.host_ids.HostIdState.FREE', 3): ('one-side', 'Typed scalar/error value only; no SQL or callback authority.'), ('src/officer_messaging.py', 'MessagingStore.submit_control', 'relay', 'MessagingStore._reconcile_fulfillments', 2): ('ordered: 5c1', 'Exact control/fulfilment or unsent authority prepared under H before its writer; fixed caller body pin.'), ('src/officer_messaging.py', 'MessagingStore.submit_control', 'relay', 'MessagingStore._reconcile_fulfillments', 3): ('ordered: 5c1', 'Exact control/fulfilment or unsent authority prepared under H before its writer; fixed caller body pin.'), ('src/server.py', 'officer_last_unsent', 'sql', 'requests', 1): ('ordered: 5c1', 'Exact control/fulfilment or unsent authority prepared under H before its writer; fixed caller body pin.'), ('src/server.py', 'officer_record_unsent', 'relay', 'MessagingStore._reject_attachment_reservation', 1): ('ordered: 5c1', 'Exact control/fulfilment or unsent authority prepared under H before its writer; fixed caller body pin.'), ('src/server.py', 'officer_record_unsent', 'relay', 'MessagingStore._reject_attachment_reservation', 2): ('ordered: 5c1', 'Exact control/fulfilment or unsent authority prepared under H before its writer; fixed caller body pin.'), ('src/server.py', 'officer_record_unsent', 'sql', 'requests', 1): ('ordered: 5c1', 'Exact control/fulfilment or unsent authority prepared under H before its writer; fixed caller body pin.')}
OUTSIDE_PARENTS.update(HOST_ID_CONTROL_SITES)
ORDERED_EVIDENCE.update({key: (status, "host.ids.controls") for key,(status,_) in HOST_ID_CONTROL_SITES.items() if status == "ordered: 5c1"})
EVIDENCE_ROUTES["host.ids.controls"] = ("host.ids", "host.ids.controls")
EVIDENCE_BODIES += (('host.ids.controls', 'src/officer_messaging.py', 'MessagingStore._host_id', '"Apply one owner-ID policy under H, before opening its writer.\\n\\n        Fresh controls/managed operations burn D\'s reservation before H writes.\\n        Asks share delivery IDs and never reserve. The caller keeps H through\\n        its own write; fulfilment/absence callers remain in the next closure.\\n        "\nviews = self._storage_views\nif views.mode != \'split\':\n    return True\nif kind not in (\'control\', \'managed\', \'ask\', \'absence\', \'fulfilment\'):\n    raise ValueError(\'Unknown host ID rule.\')\nif not views.host.lock._is_owned():\n    raise MessagingError(503, str(self._split_unavailable()))\nif kind in (\'control\', \'managed\'):\n    result = self.bridge_host.reserve_host_id(ident, kind)\n    if result is HostIdReservation.RESERVED:\n        return True\n    if result is HostIdReservation.TAKEN:\n        return False\n    raise MessagingError(503, str(self._split_unavailable()))\nresult = self.bridge_host.host_id_status(ident)\nif type(result) is not HostIdStatus or result.state not in (HostIdState.FREE, HostIdState.DELIVERY, HostIdState.RESERVED):\n    raise MessagingError(503, str(self._split_unavailable()))\nif kind == \'absence\':\n    return result.state is HostIdState.FREE\nif kind == \'fulfilment\':\n    return result.state is HostIdState.DELIVERY\nreturn result.state in (HostIdState.FREE, HostIdState.DELIVERY)'), ('host.ids.controls', 'src/officer_messaging.py', 'MessagingStore._existing_control', "self._reject_attachment_reservation(request_id)\nself._reject_expired_control(request_id)\nif self.managed is not None:\n    try:\n        if self.managed.lookup_message(request_id) or self.managed.owns_agent(agent):\n            raise MessagingError(409, 'Live controls are unavailable for managed Claude sessions.')\n    except MessagingError:\n        raise\n    except Exception:\n        raise MessagingError(503, 'Managed Claude state is unavailable; recovery is required.') from None\nexisting = self.db.execute('SELECT data FROM controls WHERE id=?', (request_id,)).fetchone()\nif existing:\n    old = json.loads(existing[0])\n    if (old['action'], old['agent'], old['instruction']) != (action, agent, instruction) or message_author(old) not in ('unknown', author):\n        raise MessagingError(409, 'That request identifier belongs to a different control.')\n    return self._public_control(old)\nif self._storage_views.mode == 'split' and (not self._host_id(request_id, 'control')):\n    raise MessagingError(409, 'That request identifier already belongs to a queued message.')\nif self.db.execute('SELECT 1 FROM requests WHERE id=?', (request_id,)).fetchone():\n    raise MessagingError(409, 'That request identifier already belongs to a queued message.')\nreturn None"), ('host.ids.controls', 'src/officer_messaging.py', 'MessagingStore.submit_control', 'if action not in (\'steer\', \'interrupt\') or not valid_uuid(request_id) or (not isinstance(agent, str)) or (author not in AUTHORS):\n    raise MessagingError(400, \'Invalid control request.\')\nif action == \'steer\':\n    validate_question(instruction)\nelif instruction != \'\':\n    raise MessagingError(400, \'An interrupt cannot include another instruction.\')\nif directory_revision is not None:\n    with self.lock:\n        self._settle_control_result(agent)\n        old = self._existing_control(action, agent, instruction, request_id, author)\n        if old is not None:\n            return old\n    agents, _ = self._prepare_directory_owner(agent, directory_revision)\nwith self.lock:\n    self._settle_control_result(agent)\n    old = self._existing_control(action, agent, instruction, request_id, author)\n    if old is not None:\n        return old\n    if directory_revision is not None:\n        self._check_directory_owner(agent, directory_revision)\n    if sys.platform != \'darwin\':\n        raise MessagingError(409, CODEX_CONTROLS_NEED_MAC)\n    now = time.time()\n    rows = self._controls()\n    retained = [r for r in rows if now - r[\'created\'] <= RETENTION or r[\'state\'] == \'sending\']\n    if any((r[\'agent\'] == agent and r[\'state\'] == \'sending\' for r in retained)):\n        raise MessagingError(409, \'A control for that chat is still being dispatched. Wait for its result.\')\n    if len(retained) >= MAX_RECORDS or sum((r[\'created\'] > now - 60 for r in retained)) >= 10:\n        raise MessagingError(429, \'Too many live controls; try again later.\')\n    with self.db:\n        for old in rows:\n            if old not in retained:\n                self.db.execute(\'INSERT OR IGNORE INTO expired_controls VALUES (?)\', (old[\'request_id\'],))\n                self.db.execute(f"DELETE FROM asks WHERE id=? AND {self._unreserved(\'asks.id\')}", (old[\'request_id\'],))\n                self.db.execute(\'DELETE FROM controls WHERE id=?\', (old[\'request_id\'],))\n    try:\n        turn, cwd, transcript = self._control_target(agent, agents, action)\n    except (MessagingError, OSError, ValueError, KeyError, TypeError) as error:\n        row = dict(request_id=request_id, action=action, agent=agent, instruction=instruction, author=author, name=str(agents.get(agent, {}).get(\'name\') or agent)[:120], state=\'failed\', error=str(error) if isinstance(error, MessagingError) else \'The active turn could not be verified. No control was sent.\', created=now)\n        with ExitStack() as held:\n            with self.db:\n                if admission is not None:\n                    held.enter_context(admission())\n                self.db.execute(\'INSERT INTO controls VALUES (?,?)\', (request_id, json.dumps(row)))\n        self._history_outcome(row, \'control\')\n        return self._public_control(row)\n    row = dict(request_id=request_id, action=action, agent=agent, instruction=instruction, author=author, name=str(agents[agent].get(\'name\') or agent)[:120], expected_turn_id=turn, cwd=cwd, transcript=transcript, state=\'sending\', error=\'\', created=now)\n    with ExitStack() as held:\n        with self.db:\n            if admission is not None:\n                held.enter_context(admission())\n            self.db.execute(\'INSERT INTO controls VALUES (?,?)\', (request_id, json.dumps(row)))\n    self._history_outcome(row, \'control\')\ntry:\n    check = self._metadata(transcript[\'path\'], agent[2:])\n    unchanged = (check.st_ino, check.st_dev, check.st_size, check.st_mtime_ns) == (transcript[\'inode\'], transcript[\'device\'], transcript[\'size\'], transcript[\'mtime_ns\'])\nexcept (OSError, MessagingError):\n    unchanged = False\ntry:\n    if not unchanged:\n        outcome = {\'state\': \'failed\', \'error\': \'The chat transcript changed before dispatch. No control was sent.\'}\n    else:\n        if execute is None:\n            from codex_desktop_control import execute\n        delivered = motet_worded(instruction) if action == \'steer\' and author == \'motet\' else instruction\n        outcome = execute(action, agent[2:], instruction=delivered, expected_turn_id=turn, cwd=cwd)\n    state = outcome.get(\'state\') if isinstance(outcome, dict) else None\n    allowed = (\'acknowledged\', \'failed\', \'unknown\') if action == \'steer\' else (\'interrupted\', \'no_op\', \'failed\', \'unknown\')\n    if state not in allowed:\n        row.update(state=\'unknown\', error=\'The desktop control result could not be confirmed. It will not be retried.\')\n    else:\n        row.update(state=state, error=str(outcome.get(\'error\') or \'\')[:500])\nexcept Exception:\n    row.update(state=\'unknown\', error=\'Desktop control status is unknown. It will not be retried.\')\nwith self.lock:\n    self._reject_attachment_reservation(request_id)\n    split = self._storage_views.mode == \'split\'\n    prepared, deferred = (None, False)\n    if split:\n        row[\'completed_at\'] = time.time()\n        if row[\'action\'] == \'interrupt\' and row[\'state\'] == \'interrupted\':\n            try:\n                prepared = self._reconcile_fulfillments(_prepare=True, _control=row)\n            except (sqlite3.Error, OwnerGuardError, RequestStorageError, peer_admin.ReadUnavailable, MessagingError):\n                prepared, deferred = ((), True)\n                self.fulfilment_owed = True\n    try:\n        with self.db:\n            if not split:\n                row[\'completed_at\'] = time.time()\n            self.db.execute(\'UPDATE controls SET data=? WHERE id=?\', (json.dumps(row), request_id))\n            if row[\'action\'] == \'interrupt\' and row[\'state\'] == \'interrupted\':\n                if split:\n                    self._reconcile_fulfillments(_prepared=prepared)\n                else:\n                    self._reconcile_fulfillments()\n    except BaseException:\n        if split:\n            self.control_results_owed[agent] = copy.deepcopy(row)\n            self.fulfilment_owed = True\n            self.db.rollback()\n        raise\n    if split and prepared is not None and (not deferred):\n        self.fulfilment_owed = bool(self.control_results_owed)\nself._history_outcome(row, \'control\')\nreturn self._public_control(row)'), ('host.ids.controls', 'src/officer_messaging.py', 'MessagingStore._reconcile_fulfillments', '"Annotate historical pause satisfaction, without changing delivery.\\n\\n        Caller owns the store lock (or startup ownership) and transaction. The\\n        separate table cannot be overwritten by tick\'s in-flight request copy.\\n        Unknown routing anywhere inside the authority interval fails closed.\\n        "\nsplit = self._storage_views.mode == \'split\'\nif split and _prepared is not None:\n    for binding in _prepared:\n        self.db.execute(\'INSERT OR IGNORE INTO request_fulfillments VALUES (?,?,?)\', binding)\n    return\nif split and self.db.in_transaction:\n    raise self._split_unavailable()\npending = []\nwith self._worker_delivery_scope():\n    requests = self._rows()\ncontrols = self._controls()\nif split and _control is not None:\n    pending_controls = (_control,) if isinstance(_control, dict) else _control\n    overrides = {item[\'request_id\']: item for item in pending_controls}\n    controls = [overrides.get(item.get(\'request_id\'), item) for item in controls]\nasks = {rid: (text, created, decision) for rid, text, created, decision in self.db.execute(f"SELECT id, user_text, created, decision FROM asks WHERE {self._unreserved(\'asks.id\')}")}\noccupied = {rid for rid, in self.db.execute(\'SELECT request_id FROM request_fulfillments\')}\ncompletions = {}\nfor control in controls:\n    if control.get(\'action\') != \'interrupt\' or control.get(\'state\') != \'interrupted\' or (not valid_uuid(control.get(\'request_id\'))) or (not valid_uuid(control.get(\'expected_turn_id\'))) or (not self._timestamp(control.get(\'created\'))):\n        continue\n    ended = control.get(\'completed_at\')\n    if ended is None:\n        ended = self._legacy_control_completion(control)\n    if self._timestamp(ended) and ended >= control[\'created\']:\n        completions[control[\'request_id\']] = ended\nfor row in requests:\n    rid, agent = (row[\'request_id\'], row.get(\'agent\'))\n    source = asks.get(rid)\n    if row.get(\'origin\') == \'peer\' or rid in occupied or (not valid_uuid(rid)) or (not source) or (not isinstance(agent, str)) or (not agent.startswith(\'x:\')) or (not valid_uuid(agent[2:])) or (not self._timestamp(row.get(\'created\'))) or (not self._timestamp(source[1])) or (source[1] > row[\'created\']):\n        continue\n    try:\n        decision = json.loads(source[2])\n    except (TypeError, ValueError):\n        continue\n    if not isinstance(decision, dict) or decision.get(\'kind\') != \'relay\' or decision.get(\'also\') or (decision.get(\'agent\') != agent) or (decision.get(\'question\') != row.get(\'question\')) or (not self._pure_pause(source[0], row, owner=True)) or (not self._pure_pause(row.get(\'question\'), row)):\n        continue\n    for control in sorted(controls, key=lambda c: completions.get(c.get(\'request_id\'), float(\'inf\'))):\n        cid = control.get(\'request_id\')\n        ended = completions.get(cid)\n        if ended is None or control.get(\'agent\') != agent or control[\'created\'] <= row[\'created\'] or (control[\'created\'] <= source[1]) or (row.get(\'bound_turn\') and row[\'bound_turn\'] != control[\'expected_turn_id\']):\n            continue\n        transcript = control.get(\'transcript\', {})\n        if not isinstance(transcript, dict) or row.get(\'path\') != transcript.get(\'path\') or row.get(\'inode\') != transcript.get(\'inode\') or (row.get(\'device\') != transcript.get(\'device\')):\n            continue\n        blocked = False\n        for other_id, (_, created, raw_decision) in asks.items():\n            if other_id in (rid, cid):\n                continue\n            if not self._timestamp(created):\n                blocked = True\n                break\n            if not source[1] <= created <= ended:\n                continue\n            try:\n                other = json.loads(raw_decision)\n            except (TypeError, ValueError):\n                blocked = True\n                break\n            if not isinstance(other, dict) or other.get(\'kind\') not in (\'relay\', \'control\', \'none\', \'clarify\'):\n                blocked = True\n                break\n            if other[\'kind\'] in (\'relay\', \'control\'):\n                if other.get(\'also\'):\n                    if not isinstance(other[\'also\'], list) or any((not isinstance(item, dict) for item in other[\'also\'])):\n                        blocked = True\n                        break\n                    try:\n                        for item in other[\'also\']:\n                            validate_question(item.get(\'question\'))\n                    except MessagingError:\n                        blocked = True\n                        break\n                    recipients = [other.get(\'agent\')] + [item.get(\'agent\') for item in other[\'also\']]\n                    if not recipients or agent in recipients or any((not isinstance(target, str) or target[:2] not in (\'x:\', \'c:\', \'a:\') or (not valid_uuid(target[2:])) for target in recipients)):\n                        blocked = True\n                        break\n                target = other.get(\'agent\')\n                if not isinstance(target, str) or target[:2] not in (\'x:\', \'c:\', \'a:\') or (not valid_uuid(target[2:])) or (target == agent):\n                    blocked = True\n                    break\n                try:\n                    if other[\'kind\'] == \'relay\':\n                        validate_question(other.get(\'question\'))\n                    elif other.get(\'action\') == \'steer\':\n                        validate_question(other.get(\'instruction\'))\n                    elif other.get(\'action\') != \'interrupt\' or other.get(\'instruction\') != \'\':\n                        blocked = True\n                        break\n                except MessagingError:\n                    blocked = True\n                    break\n            elif other[\'kind\'] == \'clarify\' and (not isinstance(other.get(\'text\'), str) or not other[\'text\'].strip()):\n                blocked = True\n                break\n        if blocked:\n            continue\n        try:\n            with self._worker_delivery_scope():\n                peer_launches = peer_admin.launches(self.bridge_host, agent, source[1])\n        except peer_admin.ReadUnavailable:\n            continue\n        if any((not self._timestamp(meta[\'launched_at\']) or source[1] <= meta[\'launched_at\'] <= ended for meta in peer_launches.values())):\n            continue\n        if any((other.get(\'request_id\') not in (rid, cid) and other.get(\'agent\') == agent and (not self._timestamp(other.get(\'created\')) or source[1] <= other[\'created\'] <= ended) for other in requests + controls)):\n            continue\n        if split:\n            if not self._host_id(rid, \'fulfilment\'):\n                raise self._split_unavailable()\n            pending.append((rid, cid, ended))\n        else:\n            self.db.execute(\'INSERT OR IGNORE INTO request_fulfillments VALUES (?,?,?)\', (rid, cid, ended))\n        break\nif split:\n    if _prepare:\n        return tuple(pending)\n    for binding in pending:\n        self.db.execute(\'INSERT OR IGNORE INTO request_fulfillments VALUES (?,?,?)\', binding)'), ('host.ids.controls', 'src/server.py', 'officer_last_unsent', '\'No conversation ID exists: fail closed over the latest original send overall.\'\nif MESSAGING is None or not hasattr(MESSAGING, \'db\'):\n    return None\nwith MESSAGING.lock:\n    rows = MESSAGING.db.execute(f"SELECT id,decision FROM main.asks AS asks\\n            WHERE decision IS NOT NULL AND {MESSAGING._unreserved(\'asks.id\')}\\n            ORDER BY created DESC,rowid DESC").fetchall()\n    for ident, raw in rows:\n        if ident == exclude:\n            continue\n        decision = json.loads(raw)\n        if not isinstance(decision, dict):\n            return None\n        if decision.get(\'kind\') == \'control\' or (decision.get(\'kind\') == \'clarify\' and (not decision.get(\'unsent_status\')) and (not decision.get(\'retry_notice\'))):\n            return None\n        if decision.get(\'kind\') != \'relay\' or decision.get(\'retry_from\'):\n            continue\n        saved = decision.get(\'unsent\', {})\n        if not isinstance(saved, dict) or decision.get(\'ordinary_send\') is not True or decision.get(\'then_to\') or decision.get(\'loop\') or (saved.get(\'state\') != \'unsent\') or (saved.get(\'agent\') != decision.get(\'agent\')) or MESSAGING.db.execute(\'SELECT 1 FROM main.requests WHERE id=?\', (ident,)).fetchone() or (saved.get(\'question\') != decision.get(\'question\')) or (type(saved.get(\'time\')) not in (int, float)) or (not math.isfinite(saved[\'time\'])) or (not 0 <= time.time() - saved[\'time\'] < 1800) or (not isinstance(saved.get(\'name\'), str)) or (not 0 < len(saved[\'name\']) <= 120) or (decision.get(\'context_fence\') is not None and decision[\'context_fence\'] != officer_context_fence()):\n            return None\n        if MESSAGING._storage_views.mode == \'split\':\n            retained, allowed = MESSAGING._unsent_evidence(ident)\n            if not allowed:\n                return None\n            with MESSAGING.db:\n                MESSAGING.db.execute(\'BEGIN\')\n                if MESSAGING._unsent_intent(ident) != retained:\n                    return None\n        return dict(request_id=ident, decision=decision, raw=raw, **saved)\nreturn None'), ('host.ids.controls', 'src/server.py', 'officer_record_unsent', "if MESSAGING is None or not hasattr(MESSAGING, 'db') or decision.get('ordinary_send') is not True:\n    return\nwith MESSAGING.lock:\n    split = MESSAGING._storage_views.mode == 'split'\n    prepared_source = None\n    if split:\n        MESSAGING._reject_attachment_reservation(request_id)\n        if not MESSAGING._host_id(request_id, 'ask'):\n            raise MessagingError(409, 'That identifier belongs to another owner or peer operation.')\n        retained, allowed = MESSAGING._unsent_evidence(request_id)\n        if not allowed:\n            return\n        if decision.get('retry_from'):\n            prepared_source = officer_last_unsent(exclude=request_id)\n    with MESSAGING.db:\n        if split:\n            MESSAGING.db.execute('BEGIN IMMEDIATE')\n            if MESSAGING._unsent_intent(request_id) != retained:\n                return\n        if not split:\n            MESSAGING._reject_attachment_reservation(request_id)\n        current = MESSAGING.db.execute('SELECT decision FROM main.asks WHERE id=?', (request_id,)).fetchone()\n        if not current or current[0] is None:\n            return\n        if MESSAGING.db.execute('SELECT 1 FROM main.requests WHERE id=?', (request_id,)).fetchone():\n            return\n        persisted = json.loads(current[0])\n        refusal = dict(error=str(error), delivery='not_submitted', request_id=request_id, agent=decision['agent'])\n        if decision.get('retry_from'):\n            saved = prepared_source if split else officer_last_unsent(exclude=request_id)\n            if saved and saved['request_id'] == decision['retry_from']:\n                source = saved['decision']\n                source['unsent'].update(time=time.time(), reason=str(error)[:500])\n                MESSAGING.db.execute('UPDATE main.asks SET decision=? WHERE id=? AND decision=?', (json.dumps(source, sort_keys=True), saved['request_id'], saved['raw']))\n        else:\n            persisted['unsent'] = dict(agent=decision['agent'], name=decision['name'], question=decision['question'], time=time.time(), state='unsent', reason=str(error)[:500])\n        persisted['refusal'] = refusal\n        MESSAGING.db.execute('UPDATE main.asks SET decision=? WHERE id=?', (json.dumps(persisted, sort_keys=True), request_id))"))

# The 5c1 owed-only prefix borrows H then D before its annotation writer.
for _occurrence in (1, 2):
    _key = ('src/officer_messaging.py', 'MessagingStore.tick', 'relay',
            'MessagingStore._reconcile_fulfillments', _occurrence)
    OUTSIDE_PARENTS[_key] = ('ordered: 5c1',
        'Flagged fulfilment retry only: H then D preparation before H annotation; no dispatch or network work inside the prefix.')
    ORDERED_EVIDENCE[_key] = ('ordered: 5c1', 'worker.windows')


# Exact exception-type values in the ruled deferred-fulfilment regions.
for _key in (
    ('src/officer_messaging.py', 'MessagingStore.submit_control', 'appearance', 'codex.MessagingError', 3),
    ('src/officer_messaging.py', 'MessagingStore.submit_control', 'appearance', 'owner.ReadUnavailable', 1),
    ('src/officer_messaging.py', 'MessagingStore.submit_control', 'appearance', 'package.host.RequestStorageError', 1),
    ('src/officer_messaging.py', 'MessagingStore.submit_control', 'reference', 'owner.ReadUnavailable', 1),
    ('src/officer_messaging.py', 'MessagingStore.tick', 'appearance', 'codex.MessagingError', 1),
    ('src/officer_messaging.py', 'MessagingStore.tick', 'appearance', 'owner.ReadUnavailable', 1),
    ('src/officer_messaging.py', 'MessagingStore.tick', 'appearance', 'package.host.RequestStorageError', 5),
    ('src/officer_messaging.py', 'MessagingStore.tick', 'reference', 'owner.ReadUnavailable', 1),
):
    OUTSIDE_PARENTS[_key] = (
        'one-side', 'Fixed exception type in a catch tuple only; no call, SQL, lock or compensation. The actual reconciliation region remains separately ordered.')


# 5c1b: exact new read-only absence fact sites; strict census retained.
UNSENT_ABSENCE_SITES = {('src/officer_messaging.py', 'BridgeHost.unsent_absence', 'appearance', 'namespace.NamespaceError', 1): ('one-side',
                                                                                                          'Finite '
                                                                                                          'type/error '
                                                                                                          'fact '
                                                                                                          'only; '
                                                                                                          'no '
                                                                                                          'callback '
                                                                                                          'or '
                                                                                                          'storage '
                                                                                                          'authority.'),
 ('src/officer_messaging.py', 'BridgeHost.unsent_absence', 'appearance', 'owner_protocol.ProtocolError', 1): ('one-side',
                                                                                                              'Finite '
                                                                                                              'type/error '
                                                                                                              'fact '
                                                                                                              'only; '
                                                                                                              'no '
                                                                                                              'callback '
                                                                                                              'or '
                                                                                                              'storage '
                                                                                                              'authority.'),
 ('src/officer_messaging.py', 'BridgeHost.unsent_absence', 'argument', 'namespace.db', 1): ('ordered: 5c1',
                                                                                            'Read-only '
                                                                                            'absence fact '
                                                                                            'under '
                                                                                            'H-before-D '
                                                                                            'pre-writer '
                                                                                            'scope, exact '
                                                                                            'implementation '
                                                                                            'pinned.'),
 ('src/officer_messaging.py', 'BridgeHost.unsent_absence', 'argument', 'namespace.lock', 1): ('ordered: 5c1',
                                                                                              'Read-only '
                                                                                              'absence fact '
                                                                                              'under '
                                                                                              'H-before-D '
                                                                                              'pre-writer '
                                                                                              'scope, exact '
                                                                                              'implementation '
                                                                                              'pinned.'),
 ('src/officer_messaging.py', 'BridgeHost.unsent_absence', 'call', 'owner_protocol.BridgeAdmissions', 1): ('ordered: '
                                                                                                           '5c1',
                                                                                                           'Read-only '
                                                                                                           'absence '
                                                                                                           'fact '
                                                                                                           'under '
                                                                                                           'H-before-D '
                                                                                                           'pre-writer '
                                                                                                           'scope, '
                                                                                                           'exact '
                                                                                                           'implementation '
                                                                                                           'pinned.'),
 ('src/officer_messaging.py', 'BridgeHost.unsent_absence', 'call', 'owner_protocol.unsent_absence', 1): ('ordered: '
                                                                                                         '5c1',
                                                                                                         'Read-only '
                                                                                                         'absence '
                                                                                                         'fact '
                                                                                                         'under '
                                                                                                         'H-before-D '
                                                                                                         'pre-writer '
                                                                                                         'scope, '
                                                                                                         'exact '
                                                                                                         'implementation '
                                                                                                         'pinned.'),
 ('src/officer_messaging.py', 'BridgeHost.unsent_absence', 'reference', 'namespace.db', 1): ('ordered: 5c1',
                                                                                             'Read-only '
                                                                                             'absence fact '
                                                                                             'under '
                                                                                             'H-before-D '
                                                                                             'pre-writer '
                                                                                             'scope, exact '
                                                                                             'implementation '
                                                                                             'pinned.'),
 ('src/officer_messaging.py', 'BridgeHost.unsent_absence', 'reference', 'namespace.lock', 1): ('ordered: 5c1',
                                                                                               'Read-only '
                                                                                               'absence fact '
                                                                                               'under '
                                                                                               'H-before-D '
                                                                                               'pre-writer '
                                                                                               'scope, exact '
                                                                                               'implementation '
                                                                                               'pinned.'),
 ('src/officer_messaging.py', 'MessagingStore._unsent_evidence', 'appearance', 'codex.MessagingError()', 1): ('one-side',
                                                                                                              'Finite '
                                                                                                              'type/error '
                                                                                                              'fact '
                                                                                                              'only; '
                                                                                                              'no '
                                                                                                              'callback '
                                                                                                              'or '
                                                                                                              'storage '
                                                                                                              'authority.'),
 ('src/officer_messaging.py', 'MessagingStore._unsent_evidence', 'appearance', 'codex.MessagingError()', 2): ('one-side',
                                                                                                              'Finite '
                                                                                                              'type/error '
                                                                                                              'fact '
                                                                                                              'only; '
                                                                                                              'no '
                                                                                                              'callback '
                                                                                                              'or '
                                                                                                              'storage '
                                                                                                              'authority.'),
 ('src/officer_messaging.py', 'MessagingStore._unsent_evidence', 'appearance', 'owner.ReadUnavailable', 1): ('one-side',
                                                                                                             'Finite '
                                                                                                             'type/error '
                                                                                                             'fact '
                                                                                                             'only; '
                                                                                                             'no '
                                                                                                             'callback '
                                                                                                             'or '
                                                                                                             'storage '
                                                                                                             'authority.'),
 ('src/officer_messaging.py', 'MessagingStore._unsent_evidence', 'call', 'bridge_host.unsent_absence', 1): ('ordered: '
                                                                                                            '5c1',
                                                                                                            'Read-only '
                                                                                                            'absence '
                                                                                                            'fact '
                                                                                                            'under '
                                                                                                            'H-before-D '
                                                                                                            'pre-writer '
                                                                                                            'scope, '
                                                                                                            'exact '
                                                                                                            'implementation '
                                                                                                            'pinned.'),
 ('src/officer_messaging.py', 'MessagingStore._unsent_evidence', 'call', 'codex.MessagingError', 1): ('one-side',
                                                                                                      'Finite '
                                                                                                      'type/error '
                                                                                                      'fact '
                                                                                                      'only; '
                                                                                                      'no '
                                                                                                      'callback '
                                                                                                      'or '
                                                                                                      'storage '
                                                                                                      'authority.'),
 ('src/officer_messaging.py', 'MessagingStore._unsent_evidence', 'call', 'codex.MessagingError', 2): ('one-side',
                                                                                                      'Finite '
                                                                                                      'type/error '
                                                                                                      'fact '
                                                                                                      'only; '
                                                                                                      'no '
                                                                                                      'callback '
                                                                                                      'or '
                                                                                                      'storage '
                                                                                                      'authority.'),
 ('src/officer_messaging.py', 'MessagingStore._unsent_evidence', 'reference', 'owner.ReadUnavailable', 1): ('one-side',
                                                                                                            'Finite '
                                                                                                            'type/error '
                                                                                                            'fact '
                                                                                                            'only; '
                                                                                                            'no '
                                                                                                            'callback '
                                                                                                            'or '
                                                                                                            'storage '
                                                                                                            'authority.'),
 ('src/officer_messaging.py', 'MessagingStore._unsent_evidence', 'reference', 'package.host_ids.UnsentAbsence.FREE', 1): ('one-side',
                                                                                                                          'Finite '
                                                                                                                          'type/error '
                                                                                                                          'fact '
                                                                                                                          'only; '
                                                                                                                          'no '
                                                                                                                          'callback '
                                                                                                                          'or '
                                                                                                                          'storage '
                                                                                                                          'authority.'),
 ('src/officer_messaging.py', 'MessagingStore._unsent_evidence', 'reference', 'package.host_ids.UnsentAbsence.REFUSED_NOT_SUBMITTED', 1): ('one-side',
                                                                                                                                           'Finite '
                                                                                                                                           'type/error '
                                                                                                                                           'fact '
                                                                                                                                           'only; '
                                                                                                                                           'no '
                                                                                                                                           'callback '
                                                                                                                                           'or '
                                                                                                                                           'storage '
                                                                                                                                           'authority.')}
OUTSIDE_PARENTS.update(UNSENT_ABSENCE_SITES)
ORDERED_EVIDENCE.update({key: (status, "host.ids.fact") for key,(status,_) in UNSENT_ABSENCE_SITES.items() if status == "ordered: 5c1"})
EVIDENCE_ROUTES["host.ids.fact"] = ("host.ids", "host.ids.fact")
EVIDENCE_BODIES += (('host.ids.fact',
  'src/officer_messaging.py',
  'BridgeHost.unsent_absence',
  'from duplum.namespace import NamespaceError\n'
  'from duplum.owner_protocol import BridgeAdmissions, ProtocolError\n'
  'try:\n'
  '    with self._host_id_scope() as namespace:\n'
  '        return BridgeAdmissions(namespace.db, namespace.lock).unsent_absence(ident, intent_hash)\n'
  'except (NamespaceError, ProtocolError, sqlite3.Error):\n'
  '    raise self.__store._split_unavailable() from None'),
 ('host.ids.fact',
  'src/officer_messaging.py',
  'MessagingStore._unsent_evidence',
  "'Capture H authority before D, never accepting a digest from an ask.'\n"
  'if not self.lock._is_owned() or self.db.in_transaction:\n'
  '    raise MessagingError(503, str(self._split_unavailable()))\n'
  'try:\n'
  '    retained = self._unsent_intent(ident)\n'
  '    fact = self.bridge_host.unsent_absence(ident, retained[1] if retained else None)\n'
  'except (sqlite3.Error, peer_admin.ReadUnavailable):\n'
  '    raise MessagingError(503, str(self._split_unavailable())) from None\n'
  'if fact is UnsentAbsence.FREE:\n'
  '    return (retained, retained is None)\n'
  'if fact is not UnsentAbsence.REFUSED_NOT_SUBMITTED or retained is None or retained[0] != ident:\n'
  '    return (retained, False)\n'
  "if retained[2] == 'pending':\n"
  '    return (retained, True)\n'
  'try:\n'
  '    result = json.loads(retained[3])\n'
  'except (TypeError, ValueError):\n'
  '    return (retained, False)\n'
  "return (retained, retained[2] == 'refused' and type(result) is dict and (result.get('delivery') == "
  "'not_submitted') and (result.get('request_id') == ident))"))

class OutsideParentInventoryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.trees = {}
        for folder, prefix in ((ROOT / 'src', 'src/'), (ROOT / 'duplum/src', 'duplum/src/')):
            for path in sorted(folder.rglob('*.py')):
                cls.trees[prefix + path.relative_to(folder).as_posix()] = ast.parse(path.read_text(encoding='utf-8'))
        cls.tables = bridge_tables(ROOT)
        exports = literal_exports(cls.trees)
        cls.bindings = argument_bindings(tuple((path, tree) for path, tree in cls.trees.items()
                                               if path.startswith('src/')), tuple(sorted(MODULES.items())))
        cls.rows = tuple(site for path, tree in cls.trees.items() if path.startswith('src/')
                         for site in scan(tree, path, cls.tables, exports, cls.bindings))
        cls.rows += guard_declarations(cls.trees['src/attachments_owner_guards.py'], cls.tables)

    def test_dormant_relay_has_no_host_import_or_table_access(self):
        self.assertTrue(DORMANT_RELAY_TABLES.isdisjoint(self.tables))
        relay_modules = {'duplum.claude_attachment_' + suffix for suffix in ('relay', 'records', 'callback')}
        for path, tree in self.trees.items():
            if source_module(path) in relay_modules:
                continue
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom):
                    self.assertNotIn(node.module, relay_modules, path)
                    self.assertTrue(all((node.module or '') + '.' + name.name not in relay_modules
                                        for name in node.names), path)
                elif isinstance(node, ast.Import):
                    self.assertTrue(all(name.name not in relay_modules for name in node.names), path)
                elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                    self.assertTrue(all(table not in node.value for table in DORMANT_RELAY_TABLES), path)

    def test_worker_components_close_only_the_named_ordering_phase(self):
        self.assertEqual(len(WORKER_EVIDENCE), 16)
        self.assertEqual(worker_component_failures(self.trees), [])
        self.assertFalse(any(status.startswith('open: 4d') for status, _ in OUTSIDE_PARENTS.values()))
        expected = {
            ('src/officer_messaging.py', 'MessagingStore._save', 'relay', 'MessagingStore._write_request', 1),
            ('src/officer_messaging.py', 'MessagingStore._write_request', 'sql', 'requests', 1),
            ('src/server.py', 'shared_directory_snapshot', 'sql', 'claude_mod_enrollments', 1),
        }
        for key in expected:
            self.assertEqual(OUTSIDE_PARENTS[key][0], 'closed: 5b2')
        cache = ('src/server.py', 'configure_shared_directory', 'appearance', 'shared.readiness_snapshot', 1)
        self.assertEqual(OUTSIDE_PARENTS[cache][0], 'one-side')
        self.assertNotIn(cache, ORDERED_EVIDENCE)

    def test_short_worker_reads_and_inherited_host_parents_cannot_be_widened_or_removed(self):
        path = 'src/officer_messaging.py'
        for owner in ('MessagingStore.submit', 'MessagingStore._unavailable_reason', 'MessagingStore._reconcile_fulfillments'):
            tree = copy.deepcopy(self.trees[path]); function = source_functions(tree)[owner]
            selected = next(node for node in ast.walk(function) if isinstance(node, ast.With)
                            and tuple(ast.unparse(item.context_expr) for item in node.items) == ('self._worker_delivery_scope()',))
            selected.body.append(ast.Expr(value=ast.Call(func=ast.Name(id='fictional_slow_work', ctx=ast.Load()), args=[], keywords=[])))
            with self.subTest(owner=owner, change='widened'):
                self.assertTrue(worker_component_failures(dict(self.trees, **{path: ast.fix_missing_locations(tree)})))
        for owner, callee in (('MessagingStore.snapshot', 'self._unavailable_reason'),
                              ('MessagingStore.submit_control', 'self._reconcile_fulfillments')):
            tree = copy.deepcopy(self.trees[path]); function = source_functions(tree)[owner]
            parents = {id(child): parent for parent in ast.walk(function) for child in ast.iter_child_nodes(parent)}
            selected = next(node for node in ast.walk(function) if isinstance(node, ast.Call) and ast.unparse(node.func) == callee)
            parent = parents[id(selected)]
            while parent is not None:
                if isinstance(parent, ast.With):
                    for item in parent.items:
                        if ast.unparse(item.context_expr) == 'self.lock':
                            item.context_expr = ast.Name(id='fictional_unheld_lock', ctx=ast.Load())
                parent = parents.get(id(parent))
            with self.subTest(owner=owner, change='inherited H'):
                self.assertTrue(worker_component_failures(dict(self.trees, **{path: ast.fix_missing_locations(tree)})))

    def test_each_worker_window_requires_its_entrance_and_its_semantic_work(self):
        for path, owner, index, items, contained in WORKER_EVIDENCE:
            for change in ('prefix', 'semantic', 'order'):
                tree = copy.deepcopy(self.trees[path]); function = source_functions(tree)[owner]
                regions = sorted((node for node in ast.walk(function) if isinstance(node, ast.With)
                                  and any(isinstance(item.context_expr, ast.Call) and ast.unparse(item.context_expr.func).endswith('._worker_delivery_scope')
                                          for item in node.items)), key=lambda node: node.lineno)
                region = regions[index - 1]
                if change == 'prefix':
                    region.items[0].context_expr = ast.Name(id='fictional_unentered_scope', ctx=ast.Load())
                elif change == 'order':
                    if len(region.items) > 1:
                        region.items.reverse()
                    else:
                        region.items.append(ast.withitem(context_expr=ast.Name(id='fictional_extra_context', ctx=ast.Load())))
                else:
                    call = next(node for node in ast.walk(region) if isinstance(node, ast.Call)
                                and ast.unparse(node.func) == contained[0][0])
                    call.func = ast.Name(id='fictional_removed_work', ctx=ast.Load())
                changed = dict(self.trees, **{path: ast.fix_missing_locations(tree)})
                with self.subTest(path=path, owner=owner, index=index, change=change):
                    self.assertTrue(worker_component_failures(changed))
                    failures = ordered_site_failures(changed, self.rows, OUTSIDE_PARENTS)
                    self.assertTrue(any(ORDERED_EVIDENCE[key][1].startswith('worker.') for key, _ in failures))

    def test_maintenance_alias_and_new_u6_or_wake_callers_do_not_inherit_a_crossing(self):
        changed = dict(self.trees, **{'src/fictional_maintenance.py': ast.parse(
            'def borrow(store):\n    return store._worker_maintenance_scope()\n')})
        self.assertTrue(worker_component_failures(changed))
        changed = dict(self.trees, **{'src/fictional_maintenance.py': ast.parse(
            "def borrow(store):\n    return getattr(store, '_worker_maintenance_scope')()\n")})
        self.assertTrue(worker_component_failures(changed))
        plants = (
            ('src/server.py', 'def extra(store):\n    held = store._worker_maintenance_scope\n    with held():\n        store.mods.maintain()\n'),
            ('src/officer_messaging.py', 'def extra(store):\n    return store._reconcile_fulfillments()\n'),
            ('src/officer_wake.py', 'def extra(store, row):\n    return _candidate(store, row, 0)\n'),
        )
        for path, source in plants:
            changed = dict(self.trees, **{path: ast.parse(ast.unparse(self.trees[path]) + '\n' + source)})
            with self.subTest(path=path):
                self.assertTrue(worker_component_failures(changed))
        tree = copy.deepcopy(self.trees['src/officer_messaging.py'])
        function = source_functions(tree)['MessagingStore._worker_maintenance_scope']
        condition = next(node for node in function.body if isinstance(node, ast.If))
        condition.test = ast.Constant(value=False)
        changed = dict(self.trees, **{'src/officer_messaging.py': ast.fix_missing_locations(tree)})
        self.assertTrue(worker_component_failures(changed))
        tree = copy.deepcopy(self.trees['src/officer_messaging.py'])
        factory = source_functions(tree)['MessagingStore._worker_delivery_scope']
        factory.body = ast.parse('return nullcontext()').body
        changed = dict(self.trees, **{'src/officer_messaging.py': ast.fix_missing_locations(tree)})
        self.assertTrue(worker_component_failures(changed))

    def test_preparing_split_writer_and_participant_keep_exact_scopes_and_private_state(self):
        self.assertEqual(split_writer_preparation_failures(self.trees), [])
        self.assertEqual(len(SPLIT_WRITER_PRIVATE_STATE_SITES), 4)
        path = 'src/officer_messaging.py'
        for owner in ('_Requests.writer', 'MessagingStore._save'):
            changed = copy.deepcopy(self.trees[path])
            source_functions(changed)[owner].body = [ast.Pass()]
            with self.subTest(owner=owner):
                self.assertTrue(split_writer_preparation_failures(dict(self.trees, **{path: changed})))
        changed = ast.parse(ast.unparse(self.trees[path]) + '\ndef unlisted_writer_state(store): return store._split_request_writer\n')
        self.assertTrue(split_writer_preparation_failures(dict(self.trees, **{path: changed})))

    def test_split_retention_keeps_exact_shared_path_fact_flow_and_parents(self):
        self.assertEqual(split_retention_failures(self.trees), [])
        self.assertEqual({key: OUTSIDE_PARENTS[key][0] for key in SPLIT_RETENTION_SITE_CLASSES},
                         SPLIT_RETENTION_SITE_CLASSES)
        self.assertEqual({OUTSIDE_PARENTS[key][0] for key in EXPECTED_PERSISTENCE_PHASE_KEYS}, {'closed: 5b3'})
        path = 'src/officer_messaging.py'
        for owner in ('MessagingStore._prune', 'MessagingStore._prune_split',
                      'MessagingStore._prune_split_host', 'MessagingStore._prune_rows',
                      'MessagingStore._hold_pruned_codex'):
            changed = copy.deepcopy(self.trees[path])
            function = source_functions(changed)[owner]
            function.body = [ast.Pass()]
            with self.subTest(owner=owner):
                self.assertTrue(split_retention_failures(dict(self.trees, **{path: changed})))
        changed = ast.parse(ast.unparse(self.trees[path]) + '\ndef extra(store, rows, now):\n    return store._prune_split_host(rows, now, (), (), (), ())\n')
        self.assertTrue(split_retention_failures(dict(self.trees, **{path: changed})))

    def test_retention_pins_normalize_only_eager_import_metadata(self):
        path = 'src/officer_messaging.py'
        changed = copy.deepcopy(self.trees[path])
        for node in ast.walk(changed):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                if 'is_lazy' not in node._fields:
                    node._fields = (*node._fields, 'is_lazy')
                node.is_lazy = 0
        trees = dict(self.trees, **{path: changed})
        self.assertEqual(split_retention_failures(trees), [])
        parent = source_functions(changed)['MessagingStore._prune_split']
        imported = next(node for node in ast.walk(parent) if isinstance(node, ast.ImportFrom))
        imported.is_lazy = 1
        self.assertTrue(split_retention_failures(trees), 'Active lazy imports must not disappear from the pin.')
        imported.is_lazy = 0
        imported._fields = (*imported._fields, 'fictional_import_mode')
        imported.fictional_import_mode = 0
        self.assertTrue(split_retention_failures(trees), 'Unknown AST fields must remain pinned.')

    def test_every_outside_parent_and_sql_root_has_an_explicit_class(self):
        self.assertEqual(len(self.rows), len({key for key, _ in self.rows}))
        self.assertEqual(inventory_failures(self.rows, OUTSIDE_PARENTS), [],
                         'Outside-parent differences: ' + repr(inventory_failures(self.rows, OUTSIDE_PARENTS)))
        for status, reason in OUTSIDE_PARENTS.values():
            self.assertIn(status, STATUSES)
            self.assertTrue(reason.strip())

    def test_persistence_obligations_keep_the_exact_finite_key_set(self):
        self.assertEqual(len(EXPECTED_PERSISTENCE_PHASE_KEYS), 39)
        self.assertEqual(persistence_phase_keys(OUTSIDE_PARENTS), EXPECTED_PERSISTENCE_PHASE_KEYS)

    def test_forty_seven_persistence_sites_close_exactly_in_5b2(self):
        self.assertEqual(len(QUALIFIED_5B2_PERSISTENCE_KEYS), 47)
        self.assertEqual({key for key, (status, _) in OUTSIDE_PARENTS.items() if status == 'closed: 5b2'},
                         QUALIFIED_5B2_PERSISTENCE_KEYS)
        self.assertFalse(QUALIFIED_5B2_PERSISTENCE_KEYS & EXPECTED_PERSISTENCE_PHASE_KEYS)
        self.assertEqual({key[1] for key in EXPECTED_PERSISTENCE_PHASE_KEYS},
                         {'MessagingStore._prune', 'MessagingStore._prune_split', 'MessagingStore._prune_rows', 'MessagingStore._hold_pruned_codex'})

    def test_exact_ingress_and_projection_deferrals_keep_their_later_owners(self):
        self.assertEqual(len(DEFERRED_5C_REFUSAL_KEYS), 6)
        self.assertEqual(len(DEFERRED_5D_PROJECTION_KEYS), 1)
        self.assertEqual(Counter(key[:2] for key in DEFERRED_5C_REFUSAL_KEYS), {
            ('src/officer_messaging.py', 'MessagingStore.submit'): 5,
            ('src/officer_messaging.py', '_Reservation.owner_slots'): 1,


        })
        self.assertEqual(DEFERRED_5D_PROJECTION_KEYS, {
            ('src/officer_messaging.py', 'MessagingStore._public_request', 'relay',
             'MessagingStore._attachment_reserved', 1),
        })
        for keys, status in ((DEFERRED_5C_REFUSAL_KEYS, 'open: 5c'),
                             (DEFERRED_5D_PROJECTION_KEYS, 'open: 5d')):
            for key in keys:
                with self.subTest(key=key):
                    self.assertEqual(OUTSIDE_PARENTS[key][0], status)
                    self.assertNotIn(key, EXPECTED_PERSISTENCE_PHASE_KEYS)

    def test_one_side_or_other_build_relabel_cannot_hide_persistence_work(self):
        for key in EXPECTED_PERSISTENCE_PHASE_KEYS:
            for replacement in ('one-side', 'open: 5a', 'open: later'):
                changed = dict(OUTSIDE_PARENTS)
                changed[key] = (replacement, 'A relabel supplies no proof of completed persistence work.')
                with self.subTest(key=key, replacement=replacement):
                    self.assertEqual(persistence_phase_keys(changed), EXPECTED_PERSISTENCE_PHASE_KEYS - {key})
                    self.assertNotEqual(persistence_phase_keys(changed), EXPECTED_PERSISTENCE_PHASE_KEYS)

    def test_every_ordered_site_has_independent_structural_route_evidence(self):
        self.assertEqual(ordered_site_failures(self.trees, self.rows, OUTSIDE_PARENTS), [])
        self.assertEqual(set(ORDERED_EVIDENCE), {key for key, (status, _) in OUTSIDE_PARENTS.items()
                                               if status.startswith('ordered:')})

    def test_an_open_wake_or_cache_site_cannot_be_qualified_by_relabelling(self):
        keys = (('src/officer_wake.py', '_writer', 'call', 'peer.transaction', 1),
                ('src/server.py', 'H.do_GET', 'call', 'antigravity.status', 1))
        for key in keys:
            self.assertNotIn(key, ORDERED_EVIDENCE)
            for phase in ('ordered: 4c2', 'ordered: 4d1', 'ordered: 4d2'):
                changed = dict(OUTSIDE_PARENTS)
                changed[key] = (phase, 'A tag alone supplies no entrance.')
                self.assertIn(key, {key for key, _ in ordered_site_failures(self.trees, self.rows, changed)})

    def test_removing_each_real_scope_invalidates_its_mapped_ordered_sites(self):
        for group, path, owner, items, _ in EVIDENCE_SCOPES:
            tree = copy.deepcopy(self.trees[path])
            function = source_functions(tree)[owner]
            selected = next(node for node in ast.walk(function) if isinstance(node, ast.With)
                            and tuple(ast.unparse(item.context_expr) for item in node.items) == items)
            if len(selected.items) > 1:
                selected.items = selected.items[1:]
            else:
                selected.items[0].context_expr = ast.Name(id='unrelated_lock', ctx=ast.Load())
            expected = {key for key, (_, route) in ORDERED_EVIDENCE.items() if group in EVIDENCE_ROUTES[route]}
            self.assertTrue(expected, group)
            with self.subTest(group=group, path=path, owner=owner):
                failures = ordered_site_failures(dict(self.trees, **{path: tree}), self.rows, OUTSIDE_PARENTS)
                self.assertTrue(expected <= {key for key, _ in failures})

    def test_each_named_dispatch_or_contained_semantic_call_is_required(self):
        edits = [(group, path, owner, callee) for group, path, owner, callee, _ in EVIDENCE_CALLS]
        edits += [(group, path, owner, callee) for group, path, owner, _, callee, _ in EVIDENCE_CONTAINED_CALLS]
        for group, path, owner, callee in edits:
            tree = copy.deepcopy(self.trees[path])
            function = source_functions(tree)[owner]
            node = next(node for node in ast.walk(function) if isinstance(node, ast.Call)
                        and ast.unparse(node.func) == callee)
            node.func = ast.Name(id='unlisted_dispatcher', ctx=ast.Load())
            expected = {key for key, (_, route) in ORDERED_EVIDENCE.items() if group in EVIDENCE_ROUTES[route]}
            self.assertTrue(expected, group)
            with self.subTest(group=group, path=path, owner=owner, callee=callee):
                failures = ordered_site_failures(dict(self.trees, **{path: tree}), self.rows, OUTSIDE_PARENTS)
                self.assertTrue(expected <= {key for key, _ in failures})

    def test_nested_dead_code_cannot_supply_an_entrance(self):
        tree = copy.deepcopy(self.trees[E_OWNER])
        function = source_functions(tree)['inspect']
        scope = next(node for node in function.body if isinstance(node, ast.With))
        function.body.remove(scope)
        function.body.append(ast.FunctionDef(name='unused', args=ast.arguments(posonlyargs=[], args=[],
            vararg=None, kwonlyargs=[], kw_defaults=[], kwarg=None, defaults=[]), body=[scope], decorator_list=[]))
        failures = ordered_site_failures(dict(self.trees, **{E_OWNER: ast.fix_missing_locations(tree)}), self.rows, OUTSIDE_PARENTS)
        self.assertTrue(any(ORDERED_EVIDENCE[key][1].startswith('owner.') for key, _ in failures))

    def test_delivery_argument_and_open_proof_order_are_not_passive_labels(self):
        tree = copy.deepcopy(self.trees[E_PROTECTION])
        function = source_functions(tree)['HostProtection.point']
        outer = next(node for node in function.body if isinstance(node, ast.With))
        inner = outer.body[0]
        cell = next(node for node in inner.body if isinstance(node, ast.Assign)
                    and isinstance(node.value, ast.Call) and ast.unparse(node.value.func).endswith('.cell'))
        inner.body.remove(cell); function.body.insert(0, cell)
        failures = ordered_site_failures(dict(self.trees, **{E_PROTECTION: tree}), self.rows, OUTSIDE_PARENTS)
        self.assertIn((E_PROTECTION, 'HostProtection.point', 'argument', 'binding.bridge.db', 1),
                      {key for key, _ in failures})
        tree = copy.deepcopy(self.trees[E_PAGE])
        function = source_functions(tree)['open_waiting']
        region = next(node for node in function.body if isinstance(node, ast.With))
        verify = next(node for node in region.body if any(isinstance(call, ast.Call)
                      and ast.unparse(call.func) == 'admin.verify_open' for call in ast.walk(node)))
        launch = next(node for node in region.body if any(isinstance(call, ast.Call)
                      and ast.unparse(call.func) == 'launch' for call in ast.walk(node)))
        region.body.remove(launch); region.body.insert(region.body.index(verify), launch)
        tree = ast.parse(ast.unparse(tree))
        failures = ordered_site_failures(dict(self.trees, **{E_PAGE: tree}), self.rows, OUTSIDE_PARENTS)
        self.assertTrue(any(ORDERED_EVIDENCE[key][1].startswith('owner.') for key, _ in failures))
        tree = copy.deepcopy(self.trees[E_PAGE])
        function = source_functions(tree)['caught_up']
        statement = next(node for node in function.body if isinstance(node, ast.Return))
        statement.value = ast.Lambda(args=ast.arguments(posonlyargs=[], args=[], vararg=None,
            kwonlyargs=[], kw_defaults=[], kwarg=None, defaults=[]), body=statement.value)
        failures = ordered_site_failures(dict(self.trees, **{E_PAGE: ast.fix_missing_locations(tree)}), self.rows, OUTSIDE_PARENTS)
        self.assertTrue(any(ORDERED_EVIDENCE[key][1].startswith('owner.') for key, _ in failures))

    def test_owner_page_components_keep_exact_ordering_and_only_named_client_routes(self):
        self.assertEqual(len(QUALIFIED_4D1_PARENTS), 41)
        self.assertEqual({key for key, (status, _) in OUTSIDE_PARENTS.items() if status == 'ordered: 4d1'},
                         QUALIFIED_4D1_PARENTS)
        self.assertFalse(any(status == 'open: 4d1' for status, _ in OUTSIDE_PARENTS.values()))
        moved = {'held': ('admin.held_state', 'store.bridge_host'),
                 'waiting': ('admin.waiting_state', 'store.bridge_host'),
                 'release_overdue': ('admin.release_due', 'store.bridge_host')}
        for owner, (callee, first) in moved.items():
            function = source_functions(self.trees[E_PAGE])[owner]
            self.assertEqual([dotted(node.args[0]) for node in ast.walk(function)
                              if isinstance(node, ast.Call) and dotted(node.func) == callee and node.args], [first])
        function = source_functions(self.trees[E_PAGE])['open_waiting']
        for callee in ('admin.prepare_open', 'admin.verify_open', 'admin.record_opened'):
            self.assertEqual([dotted(node.args[0]) for node in ast.walk(function)
                              if isinstance(node, ast.Call) and dotted(node.func) == callee and node.args], ['endpoint'])
        region = next(node for node in function.body if isinstance(node, ast.With))
        self.assertEqual(sum(isinstance(node, ast.Assign) and any(dotted(target) == 'endpoint' for target in node.targets)
                             and dotted(node.value) == 'store.bridge_host' for node in region.body), 1)
        verifier = source_functions(self.trees[E_PAGE])['open_waiting.verifier']
        self.assertIn(verifier, region.body)
        self.assertEqual([ast.unparse(node) for node in verifier.body], ['return admin._caught_up(store, row, name)'])

    def test_bridge_table_names_follow_the_actual_table_map_without_a_fallback(self):
        self.assertEqual(self.tables, BRIDGE_TABLE_NAMES)
        self.assertTrue({'requests', 'owner_historical_bindings', 'duplum_meta', 'sqlite_sequence'} <= self.tables)

    def test_antigravity_and_attachment_closures_are_exact_without_claiming_native_guard_rebinding(self):
        self.assertEqual(len(QUALIFIED_4D2_PARENTS), 11)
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
            ('src/server.py', 'shared_directory_snapshot', 'call', 'claude.maintain', 1, 'ordered: 4d3'),
            ('src/server.py', 'shared_directory_snapshot', 'sql', 'claude_mod_enrollments', 1, 'closed: 5b2'),
            ('src/officer_messaging.py', 'MessagingStore.submit', 'relay', 'MessagingStore._prune', 1, 'ordered: 4d3'),
            ('src/attachments_claude_service.py', 'ClaudeAttachmentService._current', 'call', 'claude.attachment_entry', 1, 'ordered: 4d2'),
            ('src/attachments_claude_service.py', 'ClaudeAttachmentService._refuse_blocked_send', 'call', 'lifecycle.blockers', 1, 'ordered: 4d2'),
            ('src/officer_messaging.py', 'MessagingStore.snapshot', 'relay', 'MessagingStore._unavailable_reason', 1, 'ordered: 4d3'),
            ('src/officer_messaging.py', 'MessagingStore._unavailable_reason', 'call', 'owner.claude_setup_present', 1, 'ordered: 4d3'),
            ('src/server.py', 'H.do_POST', 'call', 'owner.enable_antigravity', 1, 'ordered: 4d2'),
            ('src/officer_messaging.py', 'MessagingStore.submit_control', 'relay', 'MessagingStore._reconcile_fulfillments', 1, 'ordered: 4d3'),
            ('src/officer_messaging.py', 'MessagingStore._reconcile_fulfillments', 'call', 'owner.launches', 1, 'ordered: 4d3'),
            ('src/officer_messaging.py', 'MessagingStore._reconcile_fulfillments', 'relay', 'MessagingStore._rows', 1, 'ordered: 4d3'),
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

    def test_only_the_two_named_direct_full_host_arguments_remain(self):
        self.assertEqual(len(RETAINED_FULL_HOST_ARGUMENTS), 2)
        self.assertEqual(Counter(status for status, _ in RETAINED_FULL_HOST_ARGUMENTS.values()),
                         {'open: later': 2})
        for (path, owner, callee, first), (status, reason) in RETAINED_FULL_HOST_ARGUMENTS.items():
            function = source_functions(self.trees[path])[owner]
            actual = [dotted(node.args[0]) for node in ast.walk(function)
                      if isinstance(node, ast.Call) and dotted(node.func) == callee and node.args]
            with self.subTest(path=path, owner=owner, callee=callee):
                self.assertEqual(actual, [first])
                self.assertIn(status, STATUSES)
                self.assertTrue(reason.strip())

    def test_retained_hidden_host_reach_has_exact_classes_and_source_facts(self):
        self.assertEqual({key: value[0] for key, value in RETAINED_HOST_REACH.items()}, {
            'directory_factory': 'open: later',
            'open_issuer': 'open: later', 'attachment_mount': 'open: later', 'bound_callbacks': 'open: later'})
        def matched(path, owner, expression, kind=ast.Call):
            return [node for node in ast.walk(source_functions(self.trees[path])[owner])
                    if isinstance(node, kind) and ast.unparse(node) == expression]
        self.assertEqual(len(matched('src/server.py', 'configure_shared_directory',
                                    'store.shared.directory_factory = factory', ast.Assign)), 1)
        factory = source_functions(self.trees['src/server.py'])['configure_shared_directory.factory']
        self.assertTrue(any(isinstance(node, ast.Name) and node.id == 'store' for node in ast.walk(factory)))
        activation = source_functions(self.trees['src/server.py'])['H.do_POST']
        self.assertEqual([dotted(node.args[0]) for node in ast.walk(activation)
                          if isinstance(node, ast.Call) and dotted(node.func) == 'peer_admin.enable_antigravity'],
                         ['MESSAGING.bridge_host'])
        self.assertEqual(len(matched(E_OWNER, 'enable_antigravity', 'writer(store)')), 1)
        self.assertEqual(len(matched(E_AG, 'writer', 'schema(store)')), 1)
        self.assertEqual(len(matched(E_OWNER, 'prepare_open', '_Issuer(store)')), 1)
        self.assertEqual(len(matched(E_OWNER, '_Issuer.__init__', 'self.store = store', ast.Assign)), 1)
        self.assertEqual(len(matched(E_PAGE, 'open_waiting.verifier', 'admin._caught_up(store, row, name)')), 1)
        self.assertEqual(len(matched('src/attachments_native_composition.py', 'NativeAttachmentComposition.bind_claude',
                                    'self.messaging.mods.attachment_mount = (service.adapter, self.claude_activity)', ast.Assign)), 1)
        self.assertEqual(len(matched(E_PAGE, 'caught_up',
                                    'admin.caught_up(store, row, name, store._consume, admin._pinned_log)')), 1)
        constructor = source_functions(self.trees[E_HOST])['MessagingStore.__init__']
        self.assertEqual(sum(isinstance(node, ast.keyword) and node.arg == 'peer_payload_readable'
                             and dotted(node.value) == 'self._peer_payload_readable_at_startup'
                             for node in ast.walk(constructor)), 1)
        self.assertEqual(sum(isinstance(node, ast.keyword) and node.arg == 'delivery_scope'
                             and dotted(node.value) == 'self._antigravity_delivery_scope'
                             for node in ast.walk(constructor)), 1)
        self.assertIn('MessagingStore._metadata', source_functions(self.trees[E_HOST]))
        for status, reason in RETAINED_HOST_REACH.values():
            self.assertIn(status, STATUSES)
            self.assertTrue(reason.strip())

    def test_new_dormant_validation_sites_are_exact_values_not_protocol_activation(self):
        self.assertEqual(len(DORMANT_VALIDATION_SITES), 20)
        actual = {key for key, _ in self.rows}
        allowed = {'owner_protocol.ProtocolError', 'owner_protocol.ProtocolError()',
                   'owner_protocol.Refusal', 'owner_protocol.Refusal()', 'owner_protocol.Identity.load',
                   'package.owner_receipts._receipt_key', 'package.owner_receipts.validate_receipt'}
        for key in DORMANT_VALIDATION_SITES:
            with self.subTest(key=key):
                self.assertIn(key, actual)
                self.assertEqual(OUTSIDE_PARENTS[key][0], 'one-side')
                self.assertIn(key[3], allowed)
        owners = ('_receipt_key', 'validate_receipt', 'project_receipt',
                  'HostAdmissions._bound_identity', 'HostAdmissions._receipt_phase')
        for owner in owners:
            home = ('duplum/src/duplum/owner_receipts.py' if owner in ('_receipt_key', 'validate_receipt')
                    else 'src/officer_owner_admission.py')
            function = source_functions(self.trees[home])[owner]
            calls = [dotted(node.func).rsplit('.', 1)[-1] for node in ast.walk(function) if isinstance(node, ast.Call)]
            with self.subTest(owner=owner):
                self.assertFalse(set(calls) & {'execute', 'executemany', 'executescript', 'commit', 'rollback',
                                               'admit', 'lookup', 'record', 'report', 'remove'})

    def test_split_guard_error_imports_and_values_have_only_exact_authorities(self):
        self.assertEqual(SPLIT_ERROR_IMPORT_PATHS, {'src/officer_messaging.py', 'src/server.py'})
        self.assertEqual(SPLIT_ERROR_CONSTRUCTORS, {
 ('src/officer_messaging.py', 'MessagingStore._count_split_result'): (1, None),


 ('src/officer_messaging.py', 'MessagingStore._save'): (2, 'self'),
 ('src/officer_messaging.py', 'MessagingStore._split_requests'): (2, None),
 ('src/officer_messaging.py', 'MessagingStore._split_unavailable'): (1, None),
 ('src/officer_messaging.py', 'MessagingStore._worker_current'): (1, 'self'),
 ('src/officer_messaging.py', 'MessagingStore.submit'): (1, 'self'),

 ('src/officer_messaging.py', '_Requests.write_in'): (1, None),
 ('src/officer_messaging.py', '_Reservation.owner_slots'): (1, 'store'),

 ('src/server.py', 'officer_retry_admission'): (1, 'MESSAGING'), ('src/officer_messaging.py', 'MessagingStore._prune_split'): (2, None), ('src/officer_messaging.py', 'MessagingStore._prune_split_host'): (1, None), ('src/officer_messaging.py', 'MessagingStore._prune_split_host.cleanup'): (1, None)})
        self.assertEqual(len(SPLIT_REFUSAL_VALUE_SITES), 8)
        for path in SPLIT_ERROR_IMPORT_PATHS:
            self.assertEqual(split_error_permissions(self.trees[path], path)[1], [])
        for key in SPLIT_REFUSAL_VALUE_SITES:
            self.assertEqual(OUTSIDE_PARENTS[key][0], 'one-side')

    def test_split_error_wrappers_add_only_the_exact_scalar_value_sites(self):
        self.assertEqual(SPLIT_ERROR_WRAPPER_SITES, {('src/officer_messaging.py', 'MessagingStore.submit', 'appearance', 'codex.MessagingError()', 7),
           ('src/officer_messaging.py', 'MessagingStore.submit', 'call', 'codex.MessagingError', 7),

           })
        for key in SPLIT_ERROR_WRAPPER_SITES:
            self.assertEqual(OUTSIDE_PARENTS[key][0], 'one-side')

    def test_dormant_owner_admission_stays_unimported_by_product_code(self):
        self.assertEqual(dormant_split_imports(self.trees), [])
        imports = []
        mirror_imports = []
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
                if {'officer_owner_admission', 'officer_move_preflight'} & set(names): imports.append(path)
                if 'officer_owner_mirror' in names: mirror_imports.append(path)
                if any(isinstance(name, str) and name.rsplit('.', 1)[-1] in
                       ('prepare_production', 'discard_stale_preparation') for name in names):
                    imports.append(path)
                if any(isinstance(name, str) and name.rsplit('.', 1)[-1] in ('backup', 'storage_backup')
                       for name in names):
                    imports.append(path)
            for node in ast.walk(tree):
                if isinstance(node, ast.Call) and dotted(node.func).rsplit('.', 1)[-1] in (
                        'prepare_production', 'discard_stale_preparation'):
                    imports.append(path)
        self.assertEqual(imports, [])
        self.assertEqual(mirror_imports, ['src/officer_owner_admission.py'])
        for key, (status, reason) in OUTSIDE_PARENTS.items():
            if key[0] in ('src/officer_owner_admission.py', 'src/officer_owner_mirror.py'):
                self.assertEqual(status, 'one-side' if key in DORMANT_VALIDATION_SITES else 'open: 5a')
            if key[0] == 'src/officer_move_preflight.py':
                self.assertEqual(status, 'open: later')

    def test_split_entry_and_fixture_support_stay_dormant_in_both_product_roots(self):
        for path in ('src/fictional.py', 'duplum/src/duplum/fictional.py'):
            for source in ('import duplum.split_requests',
                           'from duplum import split_requests',
                           'from duplum.split_requests import SplitRequestStore',
                           "__import__('duplum.split_requests')",
                           "importlib.import_module('duplum.split_requests')",
                           'from duplum import move_import',
                           'from duplum.move_records import MoveHostOperations',
                           'from duplum.move_records import MoveBridgeOperations',
                           'from duplum import move_records\nmove_records.MoveHostOperations(db)',
                           'import split_fixture_support',
                           'from split_fixture_support import split_partition'):
                with self.subTest(path=path, source=source):
                    self.assertEqual(dormant_split_imports({path: ast.parse(source)}), [path])
        self.assertEqual(dormant_split_imports({'src/fictional.py': ast.parse('import unrelated')}), [])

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
        self.assertEqual(len(call), 3)
        self.assertEqual({tuple(item.arg for item in node.keywords) for node in call},
                         {(), ('_prepare', '_control'), ('_prepared',)})
        for original in call:
            held = set()
            node = original
            while id(node) in parents:
                node = parents[id(node)]
                if isinstance(node, ast.With): held.update(dotted(item.context_expr) for item in node.items)
            self.assertIn('self.lock', held)
            if tuple(item.arg for item in original.keywords) == ('_prepare', '_control'):
                self.assertNotIn('self.db', held)
            else:
                self.assertIn('self.db', held)


if __name__ == '__main__':
    unittest.main()
