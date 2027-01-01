"""Reviewed executable HTTP/RPC surfaces, with fail-closed source discovery.

Literal/regex samples are complete matches, never prefix authorization. The
reviewed source fingerprints cover dispatch bodies as well as inline expressions:
new dispatch syntax cannot silently disappear from the inventory.
"""
import ast
import hashlib
import json
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[1]
UUID = '11111111-1111-4111-8111-111111111111'
ID = 'a' * 32
HEX = 'a' * 64
VERBS = ('GET', 'POST', 'PUT', 'PATCH', 'DELETE', 'HEAD', 'OPTIONS')
MODULES = ('server', 'attachments_http', 'new_chat_http', 'managed_claude_http', 'peer_admin',
           'native_observation', 'dictation_proxy', 'claude_mod', 'peer_bridge', 'peer_reply_delivery', 'peer_inbox', 'motet_fix_http',
           'antigravity_messages')
DISPATCH = {'do_GET', 'do_POST', 'do_PUT', 'history_http', 'engines_http', 'officer_models_http',
            'engine_tool_http', 'officer_self_http', 'attachments_http', 'dictation_http', 'handle_http', 'handle_shared_http', 'rpc'}


def source_path(module, root=None):
    """Locate implementation source without importing host or provider code.

    Extracted modules live in the sibling package; src contains only their
    compatibility aliases. Missing implementations fail on read, as before.
    """
    root = ROOT if root is None else Path(root)
    if module == 'peer_admin':
        host = root / 'src' / 'peer_admin_host.py'
        if host.is_file():
            return host
    if module == 'owner_api':
        implementation = root / 'duplum' / 'src' / 'duplum' / 'owner_api.py'
        return implementation if implementation.is_file() else root / 'src' / 'peer_admin.py'
    canonical = {'antigravity_messages': 'antigravity_delivery',
                 'claude_mod': 'claude_delivery'}.get(module, module)
    extracted = root / 'duplum' / 'src' / 'duplum' / (canonical + '.py')
    return extracted if extracted.is_file() else root / 'src' / (module + '.py')


def source_form(source, node):
    """Fingerprint source, not interpreter-specific AST fields.

    Function source segments start at ``def``, so retain decorators explicitly.
    AST nodes select the same reviewed regions; their source locations supply
    text only, and new metadata fields never enter the fingerprint.
    """
    parts = [*getattr(node, 'decorator_list', ()), node]
    segments = [ast.get_source_segment(source, part) for part in parts]
    if any(segment is None for segment in segments):
        raise ValueError('Reviewed source segment is unavailable.')
    return segments


def source_inventory(overrides=None):
    """Collect source route strings, declared tables, dispatch forms and HTTP aliases.

    Unknown/changed dispatch forms fail the checked snapshot even when a new
    route is hidden behind a computed expression the literal collector cannot
    interpret. Updating a snapshot requires reviewing the explicit cases too.
    """
    result = {}
    for module in MODULES:
        source = overrides[module] if overrides is not None and module in overrides else source_path(module).read_text(encoding='utf-8')
        tree = ast.parse(source)
        functions = [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and (n.name in DISPATCH or n.name.startswith('do_'))]
        declarations = [n for n in tree.body if isinstance(n, (ast.Assign, ast.AnnAssign))]
        aliases = [n for n in ast.walk(tree) if isinstance(n, ast.Assign)
                   and any(isinstance(t, ast.Name) and t.id.startswith('do_') for t in n.targets)]
        functions.sort(key=lambda node: (node.lineno, node.col_offset))
        aliases.sort(key=lambda node: (node.lineno, node.col_offset))
        forms = [[source_form(source, node) for node in nodes]
                 for nodes in (functions, declarations, aliases)]
        routes = sorted({n.value for f in functions for n in ast.walk(f)
                         if isinstance(n, ast.Constant) and isinstance(n.value, str) and n.value.startswith('/')})
        result[module] = {'route_strings': routes,
                          'dispatch': hashlib.sha256(json.dumps(forms, ensure_ascii=True,
                                                               separators=(',', ':')).encode('utf-8')).hexdigest()}
    return result


def literal(node, names):
    if isinstance(node, ast.Constant): return node.value
    if isinstance(node, ast.Name): return names[node.id]
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)): return tuple(literal(n, names) for n in node.elts)
    if isinstance(node, ast.Dict): return {literal(k, names): literal(v, names) for k, v in zip(node.keys, node.values)}
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add): return literal(node.left, names) + literal(node.right, names)
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == 'frozenset': return literal(node.args[0], names) if node.args else ()
    raise ValueError('Unrecognized route declaration: ' + ast.dump(node))


def declarations(module):
    names = {}
    for node in ast.parse(source_path(module).read_text(encoding='utf-8')).body:
        if isinstance(node, ast.Assign):
            try: value = literal(node.value, names)
            except (ValueError, KeyError, TypeError): continue
            for target in node.targets:
                if isinstance(target, ast.Name): names[target.id] = value
    return names


def samples(pattern):
    value = pattern.replace('([0-9a-f]{32})', ID).replace('([0-9a-f-]{36})', UUID).replace('([0-9a-f]{64})', HEX).replace('[0-9a-f]{64}', HEX)
    match = re.search(r'\(([a-z_-]+(?:\|[a-z_-]+)+)\)', value)
    if match:
        return [sample for option in match[1].split('|')
                for sample in samples(value[:match.start()] + option + value[match.end():])]
    if re.search(r'[\[\]()*+?{}\\|]', value): raise ValueError('Unrecognized route regex: ' + pattern)
    if not re.fullmatch(pattern, value): raise ValueError('Not a complete route sample: ' + pattern)
    return [value]


def owner_cases():
    cases = []
    def add(module, method, *paths):
        cases.extend((module, method, path) for path in paths)
    add('server', 'GET', '/agent-messages', '/agent-capabilities?agent=x:' + UUID,
        '/antigravity-open/status', '/antigravity-messages/status', '/app-icon/claude')
    add('server', 'POST', '/setup', '/watch', '/keep', '/unlink', '/presence', '/open', '/ask', '/decide',
        '/agent-message', '/antigravity-open/setup', '/antigravity-open/disconnect', '/antigravity-messages/setup',
        '/peer-reply-setup', '/peer-reply-status', '/peer-reply-revoke', '/claude-mod-setup',
        '/claude-mod-setup-status', '/claude-mod-revoke', '/claude-mod-pair', '/officer/validate', '/officer/evidence')
    add('server', 'GET', *('/history/' + x for x in ('status','search','day','chats','projects','officer/days','officer/day','event/'+HEX)))
    add('server', 'POST', '/history/settings', '/history/delete')
    add('server', 'GET', '/officer/models', '/officer/model-selection', '/officer/engines')
    add('server', 'POST', '/officer/model', '/officer/engines/choice', '/officer/engines/retry')
    add('motet_fix_http', 'GET', '/officer/fixes')
    add('motet_fix_http', 'POST', '/officer/fixes/folder', '/officer/fixes/action')
    add('server', 'GET', '/officer/self', '/officer/self/proposals')
    add('server', 'POST', '/officer/self/history', '/officer/self/proposal', '/officer/self/undo', '/officer/self/seen')
    for module in ('new_chat_http', 'managed_claude_http'):
        tree = ast.parse(source_path(module).read_text(encoding='utf-8'))
        for function in [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == 'handle_http']:
            # GET and POST branch regions are distinct. Everything after the GET block and framing guard is POST.
            get_block = next(n for n in ast.walk(function) if isinstance(n, ast.If)
                             and ast.unparse(n.test) == "handler.command == 'GET'")
            get_end = get_block.end_lineno
            for node in ast.walk(function):
                patterns = []
                if isinstance(node, ast.Compare):
                    if isinstance(node.left, ast.Name) and node.left.id == 'route':
                        patterns = [n.value for n in node.comparators if isinstance(n, ast.Constant) and isinstance(n.value, str) and n.value.startswith('/')]
                elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == 'fullmatch':
                    if isinstance(node.args[0], ast.Constant) and node.args[0].value.startswith('/'): patterns = [node.args[0].value]
                for pattern in patterns:
                    for path in samples(pattern): add(module, 'GET' if node.lineno <= get_end else 'POST', path)
    table = declarations('attachments_http')
    for pattern, methods in table['ROUTES']:
        for path in samples(pattern):
            for method in methods: add('attachments_http', method, table['PREFIX'] + path)
    for action in declarations('dictation_proxy')['ROUTES']:
        add('dictation_proxy', 'GET' if action == 'status' else 'POST', '/api/dictation/' + action)
    add('peer_admin', 'POST', *('/bridge-admin/v1/' + x for x in ('inspect','retire','held','waiting','open-waiting','dismiss-waiting')))
    add('native_observation', 'GET', '/native/v1/agents/x%3A' + UUID)
    add('native_observation', 'POST', '/native/v1/read')
    return sorted(set(cases))


PUBLIC = [('GET','/'), ('GET','/dictation-help'), ('GET','/dictation-worklet.js'),
          ('POST','/pair'), ('POST','/claim')]
PUBLIC += [('GET','/static/'+name) for name in declarations('server')['STATIC']]
SERVICE = [('POST', '/hook'), ('POST','/permission'), ('POST','/officer/engine-tool'),
           ('GET','/fs/preview/fictional.html')]
SERVICE += [('POST','/claude-mod/'+name) for name in ('setup','register','enroll','connect','poll','event','disconnect','decision')]
SERVICE += [('POST',prefix+name) for prefix in ('/bridge/v2/','/peer/','/peer-reply/v1/') for name in ('challenge','receipt' if prefix=='/peer-reply/v1/' else 'rpc')]
SERVICE += [('POST','/antigravity-messages/'+name) for name in ('poll','report')]
# Dormant: answered only when Motet is started with its stage route; signed with the owner credential, never a page pass.
SERVICE += [('POST','/motet/owner/v1/stage/'+name) for name in ('challenge','agents','readiness')]
RPC = {'shared': ('list_agents','send_message','get_reply','list_requests',
                  'list_inboxes','send_inbox_message','get_inbox_reply','list_inbox_requests',
                  'check_inbox','claim_inbox_message','answer_inbox_message'),
       'legacy': ('send_message','get_reply','list_sent','list_peers')}


# These are dispatch prefixes or fragments used to build a complete route, not
# permission rules. Every complete sample below is still an exact leaf case.
STRUCTURAL = {
 'server': {'/api/attachments/','/api/dictation/','/api/managed-claude/','/api/new-chat/',
            '/bridge-admin/','/bridge/v2/','/claude-mod/','/history/','/native/v1/',
            '/officer/','/peer/','/peer-reply/v1/','/app-icon/','/fs/','/static/','/motet/owner/v1/stage/'},
 'attachments_http': {'/','/(ask|requests(/by-prepare)?|question-intent)','/(requests|files|answers|expiry)(/|$)',
                      '/answers/','/confirm','/conversations/','/deletion-intent','/deletions/',
                      '/drafts/','/files/','/management','/preview','/recover','/requests',
                      '/requests/','/requests/by-prepare','/send','/send-intent'},
 'new_chat_http': {'/api/new-chat/'}, 'managed_claude_http': {'/api/managed-claude/'},
 'dictation_proxy': {'/api/dictation/'}, 'native_observation': {'/native/v1/agents/'},
 'claude_mod': {'/claude-mod/'}, 'peer_bridge': {'/challenge'}, 'peer_reply_delivery': {'/challenge'},
 'peer_admin': set(), 'peer_inbox': set(), 'motet_fix_http': set(), 'antigravity_messages': set(),
}


def route_groups():
    groups = [('page',method,path) for _,method,path in owner_cases()]
    groups += [('page','GET',path) for path in ('/events','/check')]
    groups += [('public',method,path) for method,path in PUBLIC]
    groups += [('service',method,path) for method,path in SERVICE]
    return sorted(groups)


def check_coverage():
    paths = [path.split('?',1)[0] for _,_,path in route_groups()]
    for module, item in source_inventory().items():
        module_paths = [p[len('/api/attachments'):] for p in paths if p.startswith('/api/attachments/')] if module == 'attachments_http' else paths
        for route in item['route_strings']:
            if route in STRUCTURAL[module]: continue
            if not any(re.fullmatch(route,path) for path in module_paths):
                raise ValueError('Unclassified route in '+module+': '+route)
    # Inline regexes and table alternatives must all have complete samples.
    for module in ('new_chat_http','managed_claude_http'):
        tree=ast.parse(source_path(module).read_text(encoding='utf-8'))
        for node in ast.walk(tree):
            if isinstance(node,ast.Call) and isinstance(node.func,ast.Attribute) and node.func.attr=='fullmatch':
                if isinstance(node.args[0],ast.Constant) and str(node.args[0].value).startswith('/'):
                    for sample in samples(node.args[0].value):
                        if sample not in paths: raise ValueError('Missing inline route case: '+sample)
    return True
