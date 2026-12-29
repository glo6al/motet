"""Every reviewed route/method has a group and an exercised pass check.

Page probes trace the first production line AFTER the real authentication
return guard, stopping there before any native/store effect. Delegated handlers
are never replaced before authentication. Route samples use full regex matches;
Source dispatch snapshots make an unknown/new dispatch form a failing review gate.
"""
import ast
from email.message import Message
import http.client
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import server
import route_inventory as inventory


class Reached(BaseException):
    pass


def guard_points():
    points = set()
    for module in inventory.MODULES:
        filename = inventory.source_path(module)
        tree = ast.parse(filename.read_text(encoding='utf-8'))
        for node in ast.walk(tree):
            # Authentication guards all return on failure; the next statement
            # is the sentinel. Host and Origin checks remain in those guards.
            for field in ('body', 'orelse', 'finalbody'):
                body = getattr(node, field, None)
                if not isinstance(body, list): continue
                for index, child in enumerate(body[:-1]):
                    if not isinstance(child, ast.If): continue
                    test = ast.unparse(child.test)
                    if ('owner_keyed(' in test or 'header_key(handler.headers' in test) and any(
                            isinstance(n, ast.Return) for n in ast.walk(child)):
                        next_index = index + 1
                        # Attachments checks the page pass, then Host/Origin in a second guard.
                        if isinstance(body[next_index], ast.If) and 'hosts' in ast.unparse(body[next_index].test):
                            next_index += 1
                        points.add((str(filename), body[next_index].lineno))
    return points


class InventoryTests(unittest.TestCase):
    def test_no_unclassified_or_unrecognized_dispatch(self):
        expected = json.loads((Path(__file__).parent / 'fixtures' / 'route_classes.json').read_text(encoding='utf-8'))
        self.assertEqual(inventory.source_inventory(), expected['source'])
        self.assertEqual([list(row) for row in inventory.owner_cases()], expected['owner'])
        self.assertEqual([list(row) for row in inventory.PUBLIC], expected['public'])
        self.assertEqual([list(row) for row in inventory.SERVICE], expected['service'])
        self.assertEqual({k:list(v) for k,v in inventory.RPC.items()}, expected['rpc'])
        self.assertTrue(inventory.check_coverage())
        self.assertEqual(inventory.route_groups(), sorted(tuple(row) for row in expected['groups']))
        self.assertEqual(set(inventory.VERBS), {'GET','POST','PUT','PATCH','DELETE','HEAD','OPTIONS'})
        self.assertTrue(any('/accept' in row[2] for row in inventory.owner_cases()))
        self.assertTrue(any('/permissions/' in row[2] for row in inventory.owner_cases()))
        # No case may merely be a delegated prefix.
        for _, _, path in inventory.owner_cases(): self.assertFalse(path.endswith('/'), path)

    def test_source_resolver_reads_implementation_without_importing_it(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            legacy = root / 'src' / 'peer_bridge.py'
            implementation = root / 'duplum' / 'src' / 'duplum' / 'peer_bridge.py'
            legacy.parent.mkdir()
            legacy.write_text("def handle_http(): return '/old'\n", encoding='utf-8')
            self.assertEqual(inventory.source_path('peer_bridge', root), legacy)
            implementation.parent.mkdir(parents=True)
            implementation.write_text("raise RuntimeError('never import')\ndef handle_http(): return '/actual'\n", encoding='utf-8')
            legacy.write_text("# Compatibility alias: no routes here.\n", encoding='utf-8')
            self.assertEqual(inventory.source_path('peer_bridge', root), implementation)
            with patch.object(inventory, 'ROOT', root), patch.object(inventory, 'MODULES', ('peer_bridge',)):
                result = inventory.source_inventory()
            self.assertEqual(result['peer_bridge']['route_strings'], ['/actual'])
            implementation.unlink()
            legacy.unlink()
            with self.assertRaises(FileNotFoundError):
                inventory.source_path('peer_bridge', root).read_text(encoding='utf-8')

    def test_source_resolver_follows_the_renamed_delivery_implementation(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            legacy = root / 'src' / 'antigravity_messages.py'
            implementation = root / 'duplum' / 'src' / 'duplum' / 'antigravity_delivery.py'
            legacy.parent.mkdir()
            implementation.parent.mkdir(parents=True)
            legacy.write_text("raise RuntimeError('never import legacy')\ndef handle_http(): return '/legacy'\n", encoding='utf-8')
            implementation.write_text("raise RuntimeError('never import')\ndef handle_http(): return '/actual'\n", encoding='utf-8')
            self.assertEqual(inventory.source_path('antigravity_messages', root), implementation)
            with patch.object(inventory, 'ROOT', root), patch.object(inventory, 'MODULES', ('antigravity_messages',)):
                result = inventory.source_inventory()
            self.assertEqual(result['antigravity_messages']['route_strings'], ['/actual'])
            implementation.unlink()
            self.assertEqual(inventory.source_path('antigravity_messages', root), legacy)
            with patch.object(inventory, 'ROOT', root), patch.object(inventory, 'MODULES', ('antigravity_messages',)):
                result = inventory.source_inventory()
            self.assertEqual(result['antigravity_messages']['route_strings'], ['/legacy'])
            legacy.unlink()
            with self.assertRaises(FileNotFoundError):
                inventory.source_path('antigravity_messages', root).read_text(encoding='utf-8')

    def test_new_dispatch_shapes_fail_the_reviewed_inventory(self):
        source=inventory.source_path('server').read_text(encoding='utf-8')
        changed=source.replace('    def do_GET(self):',
                               "    def do_GET(self):\n        if self.path == '/fictional-new-route': return self.send(200,b'new')",1)
        self.assertNotEqual(inventory.source_inventory({'server':changed}),inventory.source_inventory())
        self.assertIn('/fictional-new-route',inventory.source_inventory({'server':changed})['server']['route_strings'])

    def test_source_resolver_follows_the_renamed_plugin_implementation(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            legacy = root / 'src' / 'claude_mod.py'
            implementation = root / 'duplum' / 'src' / 'duplum' / 'claude_delivery.py'
            legacy.parent.mkdir()
            implementation.parent.mkdir(parents=True)
            legacy.write_text("raise RuntimeError('never import legacy')\ndef handle_http(): return '/legacy'\n", encoding='utf-8')
            implementation.write_text("raise RuntimeError('never import')\ndef handle_http(): return '/actual'\n", encoding='utf-8')
            self.assertEqual(inventory.source_path('claude_mod', root), implementation)
            with patch.object(inventory, 'ROOT', root), patch.object(inventory, 'MODULES', ('claude_mod',)):
                result = inventory.source_inventory()
            self.assertEqual(result['claude_mod']['route_strings'], ['/actual'])
            implementation.unlink()
            self.assertEqual(inventory.source_path('claude_mod', root), legacy)
            legacy.unlink()
            with self.assertRaises(FileNotFoundError):
                inventory.source_path('claude_mod', root).read_text(encoding='utf-8')

    def test_source_resolver_keeps_owner_http_on_the_host_side_of_the_split(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            legacy = root / 'src' / 'peer_admin.py'
            host = root / 'src' / 'peer_admin_host.py'
            bridge = root / 'duplum' / 'src' / 'duplum' / 'owner_api.py'
            legacy.parent.mkdir()
            bridge.parent.mkdir(parents=True)
            legacy.write_text("raise RuntimeError('never import')\ndef handle_http(): return '/legacy'\n", encoding='utf-8')
            bridge.write_text("raise RuntimeError('never import')\ndef inspect(): return '/bridge-only'\n", encoding='utf-8')
            self.assertEqual(inventory.source_path('peer_admin', root), legacy)
            host.write_text("raise RuntimeError('never import')\ndef handle_http(): return '/actual'\n", encoding='utf-8')
            self.assertEqual(inventory.source_path('peer_admin', root), host)
            with patch.object(inventory, 'ROOT', root), patch.object(inventory, 'MODULES', ('peer_admin',)):
                self.assertEqual(inventory.source_inventory()['peer_admin']['route_strings'], ['/actual'])
            host.unlink()
            self.assertEqual(inventory.source_path('peer_admin', root), legacy)

    def test_source_resolver_finds_bridge_owner_api_without_substituting_host_http(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            legacy = root / 'src' / 'peer_admin.py'
            host = root / 'src' / 'peer_admin_host.py'
            bridge = root / 'duplum' / 'src' / 'duplum' / 'owner_api.py'
            legacy.parent.mkdir()
            bridge.parent.mkdir(parents=True)
            legacy.write_text("raise RuntimeError('never import')\ndef inspect(): return 'bridge'\n", encoding='utf-8')
            host.write_text("raise RuntimeError('never import')\ndef handle_http(): return '/page'\n", encoding='utf-8')
            self.assertEqual(inventory.source_path('owner_api', root), legacy)
            bridge.write_text("raise RuntimeError('never import')\ndef inspect(): return 'canonical'\n", encoding='utf-8')
            self.assertEqual(inventory.source_path('owner_api', root), bridge)
            bridge.unlink()
            self.assertEqual(inventory.source_path('owner_api', root), legacy)
            legacy.unlink()
            with self.assertRaises(FileNotFoundError):
                inventory.source_path('owner_api', root).read_text(encoding='utf-8')

    def test_fingerprints_ignore_interpreter_ast_metadata_fields(self):
        expected = inventory.source_inventory()
        fields = ast.iter_fields
        def with_extra_fields(node):
            yield from fields(node)
            yield 'fictional_metadata', 'interpreter-only metadata'
        with patch.object(inventory.ast, 'iter_fields', side_effect=with_extra_fields):
            self.assertEqual(inventory.source_inventory(), expected)

    def test_missing_source_segment_refuses_a_fingerprint(self):
        source = 'VALUE = 1'
        node = ast.parse(source).body[0]
        with patch.object(inventory.ast, 'get_source_segment', return_value=None):
            with self.assertRaisesRegex(ValueError, 'source segment is unavailable'):
                inventory.source_form(source, node)

    def test_source_fingerprints_keep_decorators_bodies_and_declarations(self):
        source = "@authorize\ndef do_GET(handler):\n    return handler.send(200, b'ok')\nLIMIT = 1\n"
        expected = inventory.source_inventory({'server': source})['server']
        for old, new in (('authorize', 'another_guard'), ('200', '201'), ('LIMIT = 1', 'LIMIT = 2')):
            with self.subTest(change=old):
                changed = inventory.source_inventory({'server': source.replace(old, new)})['server']
                self.assertEqual(changed['route_strings'], expected['route_strings'])
                self.assertNotEqual(changed['dispatch'], expected['dispatch'])

    def test_every_rpc_dispatch_operation_is_explicit(self):
        import peer_inbox
        self.assertEqual(set(peer_inbox.SCHEMAS), set(inventory.RPC['shared']) -
                         {'list_agents','send_message','get_reply','list_requests'})
        tree = ast.parse(inventory.source_path('peer_bridge').read_text(encoding='utf-8'))
        operations = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Compare) and isinstance(node.left, ast.Name) and node.left.id == 'method':
                for value in node.comparators:
                    if isinstance(value, ast.Constant) and isinstance(value.value, str): operations.add(value.value)
                    elif isinstance(value, (ast.Tuple,ast.Set)): operations.update(n.value for n in value.elts if isinstance(n,ast.Constant))
        self.assertEqual(operations, set(inventory.RPC['legacy']) | set(inventory.RPC['shared'][:4]))


class PageFixture:
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.settings = patch.multiple(server, HOME=os.path.realpath(cls.temp.name), PORT=0, KEY='', HOOK_KEY='',
                                     MESSAGING=None, ATTACHMENTS=None, CLAUDE_MANAGED=None, NEW_CHAT=None,
                                     DICTATION_PROXY=None, NATIVE_OBSERVATIONS=None)
        cls.settings.start()
        cls.room = server.load_key(); server.KEY = cls.room
        cls.hook = (Path(server.HOME) / '.live-room' / 'header').read_text(encoding='utf-8').split(': ',1)[1].strip()
        cls.effects = []
        cls.skip_sentinel = False
        points = guard_points()
        def trace(frame, event, arg):
            # Earlier imports may spell the same source as tests/../src.
            if not cls.skip_sentinel and event == 'line' and (os.path.normpath(frame.f_code.co_filename), frame.f_lineno) in points:
                cls.effects.append((frame.f_code.co_name, frame.f_locals.get('self', frame.f_locals.get('handler')).path))
                raise Reached()
            return trace
        class Handler(server.H):
            def parse_request(self):
                parsed = super().parse_request()
                self.fixture_body = getattr(self, '_request_body', None)
                return parsed
            def handle_one_request(self):
                self.fixture_body = None
                try: return super().handle_one_request()
                except Reached:
                    # Stopped before the handler read the body. Closing with the body unread resets the
                    # connection, and Windows then drops the sentinel (WinError 10053): read the rest first.
                    body = self.fixture_body
                    if body is not None and isinstance(body.remaining, int) and body.remaining > 0:
                        body.read(body.remaining)
                    self.close_connection = True
                    return self.send(200, b'authenticated sentinel')
        cls.http = server.Server(('127.0.0.1', 0), Handler)
        server.PORT = cls.http.server_address[1]
        threading.settrace(trace)
        cls.thread = threading.Thread(target=cls.http.serve_forever, daemon=True); cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.http.shutdown(); cls.http.server_close(); cls.thread.join(2)
        threading.settrace(None); cls.settings.stop(); cls.temp.cleanup()

    def request(self, method, path, keys=(), *, bad_host=False, bad_origin=False, extra=()):
        # Rendering and compressing the page can take longer on a busy CI host.
        timeout = 15 if method == 'GET' and path == '/' else 3
        connection = http.client.HTTPConnection('127.0.0.1', server.PORT, timeout=timeout)
        try:
            connection.putrequest(method, path, skip_host=True)
            connection.putheader('Host', 'example.invalid' if bad_host else '127.0.0.1:%d' % server.PORT)
            if bad_origin: connection.putheader('Origin', 'http://example.invalid')
            for key in keys: connection.putheader('X-Live-Room-Key', key)
            for name, value in extra: connection.putheader(name, value)
            body = b'{}' if method in ('POST', 'PUT', 'PATCH', 'DELETE') else b''
            connection.putheader('Content-Type','application/json')
            connection.putheader('Content-Length', str(len(body)))
            connection.endheaders(body)
            response = connection.getresponse(); return response.status, response.read()
        finally: connection.close()


class OwnerBoundaryTests(PageFixture, unittest.TestCase):
    def owner_case(self, method, path):
        before = len(self.effects)
        self.assertEqual(self.request(method,path,[self.room])[0],200, (method,path))
        self.assertEqual(len(self.effects), before + 1, (method,path))
        forbidden = [((),{}), ((self.hook,),{}), (('fictional-wrong',),{}),
                     ((self.room,'fictional-wrong'),{}), (('fictional-wrong',self.room),{}),
                     ((self.room,self.room),{}), ((self.room,),{'bad_host':True}), ((self.room,),{'bad_origin':True})]
        for keys, options in forbidden:
            with self.subTest(keys=len(keys), hook=keys==(self.hook,), options=options):
                before = len(self.effects)
                self.assertIn(self.request(method,path,keys,**options)[0], (401,403))
                self.assertEqual(len(self.effects), before)

    def test_query_keys_preserve_blanks_and_reject_repetition(self):
        # /check has no effect; /events is stopped at its entry after auth.
        with patch.object(server.H, 'events', lambda h: h.send(200,b'events sentinel')):
            for route in ('/check','/events'):
                for query, expected in [('k='+self.room,200), ('k='+self.hook,403), ('k=',403),
                                        ('k=wrong',403), ('k='+self.room+'&k=',403),
                                        ('k=&k='+self.room,403), ('k='+self.room+'&k='+self.room,403)]:
                    with self.subTest(route=route,query_kind=expected):
                        self.assertEqual(self.request('GET',route+'?'+query)[0],expected)
                self.assertEqual(self.request('GET',route+'?k='+self.room,bad_host=True)[0],403)
                self.assertEqual(self.request('GET',route+'?k='+self.room,bad_origin=True)[0],403)

    def test_service_credentials_never_become_room_credentials(self):
        # Service secrets are not interchangeable with owner headers, regardless
        # of the operations a service credential was issued for.
        for service in ('bridge','plugin','reply-hook','engine','preview'):
            for _,method,path in inventory.owner_cases():
                with self.subTest(service=service,method=method,path=path):
                    before = len(self.effects)
                    status,_ = self.request(method,path,['fictional-'+service+'-credential'],
                                            extra=(('Authorization','Bearer fictional-'+service),))
                    self.assertIn(status,(401,403)); self.assertEqual(len(self.effects),before)


for _module,_method,_path in inventory.owner_cases():
    def _test(self, method=_method, path=_path): self.owner_case(method,path)
    _name = 'test_owner_' + _method.lower() + '_' + ''.join(c if c.isalnum() else '_' for c in _path)
    setattr(OwnerBoundaryTests,_name,_test)




@unittest.skipIf(os.name == 'nt', 'These signed transport fixtures use POSIX private state')
class RPCBoundaryTests(unittest.TestCase):
    def rpc_case(self, kind, operation):
        import time
        import uuid
        import peer_bridge as bridge_module
        import test_shared_bridge as shared_fixture
        import test_peer_bridge as legacy_fixture
        fixture = (shared_fixture.SharedTests if kind == 'shared' else legacy_fixture.PeerTests)('runTest')
        fixture.setUp()
        try:
            bridge = fixture.bridge
            credential = fixture.auth if kind == 'shared' else fixture.a
            from unittest.mock import Mock
            # This sentinel sits AFTER real challenge/signature/nonce checks in
            # handle_http, never in place of those checks.
            bridge.rpc = Mock(return_value={'operation': operation})
            prefix = '/bridge/v2/' if kind == 'shared' else '/peer/'
            marker = 'X-Watch-Bridge' if kind == 'shared' else 'X-Watch-Peer'
            protocol = 'watch-bridge-request-v2' if kind == 'shared' else 'watch-peer-request-v1'
            listener = server.Server(('127.0.0.1',0), server.H)
            port = listener.server_address[1]
            settings = patch.multiple(server, MESSAGING=fixture.store, PORT=port, KEY='fictional-page-pass-0123456789')
            settings.start()
            thread = threading.Thread(target=listener.serve_forever,daemon=True); thread.start()
            try:
                connection = http.client.HTTPConnection('127.0.0.1',port,timeout=3)
                nonce = uuid.uuid4().hex * 2
                field = 'credential_id' if kind == 'shared' else 'endpoint_id'
                connection.request('POST',prefix+'challenge',json.dumps({field:credential['id'],'nonce':nonce}))
                response=connection.getresponse(); proof=json.loads(response.read())
                self.assertEqual(response.status,200,proof)
                raw=json.dumps({'method':operation,'params':{}}).encode()
                stamp=str(int(time.time())); nonce=uuid.uuid4().hex*2
                headers={marker:credential['id'],'X-Watch-Time':stamp,'X-Watch-Nonce':nonce,'X-Watch-Run':proof['run_id']}
                headers['X-Watch-Signature']=bridge_module.mac(credential['secret'],protocol,port,'POST',prefix+'rpc',
                                                             stamp,nonce,proof['run_id'],bridge_module.digest(raw))
                connection.request('POST',prefix+'rpc',raw,headers)
                response=connection.getresponse(); result=json.loads(response.read());connection.close()
                self.assertEqual(response.status,200,result)
                self.assertEqual(result['result'],{'operation':operation})
                self.assertEqual(bridge.rpc.call_count,1)
                self.assertEqual(bridge.rpc.call_args.args[1]['method'],operation)
                # A page pass cannot substitute for this service's own proof.
                connection=http.client.HTTPConnection('127.0.0.1',port,timeout=3)
                connection.request('POST',prefix+'rpc',raw,{'X-Live-Room-Key':server.KEY})
                response=connection.getresponse();response.read();connection.close()
                self.assertEqual(response.status,403);self.assertEqual(bridge.rpc.call_count,1)
                # Conversely the actual issued service secret has no page power.
                connection=http.client.HTTPConnection('127.0.0.1',port,timeout=3)
                connection.request('POST','/decide','{}',{'X-Live-Room-Key':credential['secret']})
                response=connection.getresponse();response.read();connection.close()
                self.assertEqual(response.status,403)
            finally:
                listener.shutdown();listener.server_close();thread.join(2);settings.stop()
        finally: fixture.tearDown()


for _kind,_operations in inventory.RPC.items():
    for _operation in _operations:
        def _test_rpc(self,kind=_kind,operation=_operation): self.rpc_case(kind,operation)
        setattr(RPCBoundaryTests,'test_'+_kind+'_'+_operation,_test_rpc)




class MethodTests(unittest.TestCase):
    def test_motet_admin_get_keeps_both_original_refusals(self):
        from duplum.service_listener import ROUTES
        from peer_admin_host import handle_http

        routes = [row.path for row in ROUTES if row.method == 'GET' and row.path.startswith('/bridge-admin/v1/')]
        self.assertEqual(len(routes), 6)
        for path in routes:
            for authorized, code, message in (
                    (False, 403, 'Owner authentication is required.'),
                    (True, 400, 'Invalid owner bridge route.')):
                with self.subTest(path=path, authorized=authorized):
                    headers = Message()
                    headers['Host'] = '127.0.0.1:9417'
                    if authorized:
                        headers['X-Live-Room-Key'] = 'fictional pass'
                    request = SimpleNamespace(path=path, command='GET', headers=headers, connection=Mock(), send=Mock())
                    handle_http(request, None, 'fictional pass', 9417)
                    self.assertEqual(request.send.call_args.args[:2], (code, json.dumps({'error': message}).encode()))

    def test_all_seven_methods_are_discovered_including_aliases(self):
        tree=ast.parse(inventory.source_path('server').read_text(encoding='utf-8'))
        handler=next(n for n in tree.body if isinstance(n,ast.ClassDef) and n.name=='H')
        found={n.name[3:] for n in handler.body if isinstance(n,ast.FunctionDef) and n.name.startswith('do_')}
        for node in handler.body:
            if isinstance(node,ast.Assign):
                found.update(t.id[3:] for t in node.targets if isinstance(t,ast.Name) and t.id.startswith('do_'))
        self.assertEqual(found,set(inventory.VERBS))




class PublicTests(PageFixture, unittest.TestCase):
    def public_case(self,method,path):
        import time
        with patch.multiple(server,CODES={'fictional-once':time.time()},LAST_PAIR=0), \
             patch.object(server,'launch') as launch, patch.object(threading.Timer,'start'):
            if path=='/claim':
                connection=http.client.HTTPConnection('127.0.0.1',server.PORT,timeout=3)
                connection.request('POST',path,json.dumps({'code':'fictional-once'}),{'Content-Type':'application/json'})
                response=connection.getresponse();body=response.read();connection.close()
                self.assertEqual(response.status,200);self.assertEqual(body.decode(),self.room)
                self.assertNotIn('fictional-once',server.CODES)
            else:
                self.assertEqual(self.request(method,path)[0],200)
                if path=='/pair': launch.assert_called_once()

    def test_preview_pass_only_reads_its_preview(self):
        # Windows preview URLs require a drive path before H.preview is called.
        path = 'C:/fictional.html' if server.WIN else 'fictional.html'
        with patch.object(server,'PKEY','fictional-preview'), patch.object(server.H,'preview',lambda h,p:h.send(200,b'preview')):
            self.assertEqual(self.request('GET','/fs/fictional-preview/'+path)[0],200)
            self.assertEqual(self.request('GET','/fs/wrong/'+path)[0],404)
            if server.WIN:
                self.assertEqual(self.request('GET','/fs/fictional-preview/fictional.html')[0],404)
            self.assertIn(self.request('POST','/decide',['fictional-preview'])[0],(401,403))

    def test_run_pass_only_reaches_that_runs_tools(self):
        import engines,time
        keys=engines.RunKeys(lambda:1)
        run_key,run=keys.open(1,time.monotonic()+10,[],lambda *a: {})
        data={'run_id':run['id'],'generation':1,'method':'tools/list','params':{}}
        with patch.object(server,'ENGINE_KEYS',keys):
            connection=http.client.HTTPConnection('127.0.0.1',server.PORT,timeout=3)
            connection.request('POST','/officer/engine-tool',json.dumps(data),{'X-Motet-Run-Key':run_key})
            response=connection.getresponse();body=response.read();connection.close()
            self.assertEqual(response.status,200);self.assertEqual(json.loads(body),{'tools':[]})
            self.assertIn(self.request('POST','/decide',[run_key])[0],(401,403))
            self.assertEqual(self.request('POST','/officer/engine-tool',[self.room])[0],403)
        keys.close(run_key)


for _method,_path in inventory.PUBLIC:
    def _test_public(self,method=_method,path=_path): self.public_case(method,path)
    setattr(PublicTests,'test_public_'+_method.lower()+'_'+''.join(c if c.isalnum() else '_' for c in _path),_test_public)


class PluginRouteTests(unittest.TestCase):
    def plugin_case(self,operation):
        import test_claude_mod as fixtures
        import uuid
        fixture=fixtures.ClaudeModTests('runTest');fixture.setUp()
        try:
            if operation=='setup':
                _,grant=fixture.global_setup(); secret=grant['grant']
            elif operation=='register':
                _,grant=fixture.global_setup()
                status,value,_=fixture.register_global(grant)
                self.assertEqual(status,200,value);secret=grant['grant']
            elif operation=='enroll':
                fixture.enroll();secret=fixture.token
            else:
                fixture.enroll();secret=fixture.token
                if operation=='poll': status,value=fixture.poll(accept=False)
                elif operation=='connect':
                    status,value=fixture.http('/claude-mod/connect',{'native_id':fixture.sid,'project':fixture.project},token=secret)
                elif operation=='disconnect':
                    status,value=fixture.http('/claude-mod/disconnect',{'native_id':fixture.sid,'generation':fixture.generation},token=secret)
                elif operation=='decision':
                    status,value=fixture.http('/claude-mod/decision',{'native_id':fixture.sid,'opted_out':False},token=secret)
                elif operation=='event':
                    fixture.request();status,value=fixture.poll();self.assertEqual(status,200,value)
                    status,value=fixture.event(value['claim'],'submitted')
                else: self.fail('Unclassified plugin route')
                self.assertEqual(status,200,value)
            # The actual valid code/grant/chat pass has no page effect.
            with patch.object(fixture.store,'submit',side_effect=AssertionError('page effect')):
                status,_=fixture.http('/agent-message',{},**{'X-Live-Room-Key':secret})
                self.assertEqual(status,403)
        finally: fixture.tearDown()


for _operation in ('setup','register','enroll','connect','poll','event','disconnect','decision'):
    def _test_plugin(self,operation=_operation): self.plugin_case(operation)
    setattr(PluginRouteTests,'test_plugin_'+_operation,_test_plugin)




class VerbRouteTests(PageFixture, unittest.TestCase):
    def verb_case(self,verb):
        paths={'GET':'/agent-messages','POST':'/decide',
               'PUT':'/api/attachments/drafts/'+inventory.ID+'/uploads/'+inventory.ID,
               'PATCH':'/api/attachments/drafts/'+inventory.ID,
               'DELETE':'/api/attachments/drafts/'+inventory.ID}
        if verb in paths:
            OwnerBoundaryTests.owner_case(self,verb,paths[verb])
        else:
            type(self).skip_sentinel=True
            before = list(self.effects)
            try:
                self.assertEqual(self.request(verb,'/api/dictation/status',[self.room])[0],404)
                self.assertEqual(self.request(verb,'/api/dictation/status',[self.hook])[0],403)
                self.assertEqual(self.effects,before)
            finally: type(self).skip_sentinel=False


for _verb in inventory.VERBS:
    def _test_verb(self,verb=_verb): self.verb_case(verb)
    setattr(VerbRouteTests,'test_method_'+_verb,_test_verb)


if __name__ == '__main__': unittest.main()
