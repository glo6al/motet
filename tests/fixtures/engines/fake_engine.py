"""Executable fixture body; tests prepend their interpreter and fixture directory."""
import json
import os
import stat
import sys
import time
from pathlib import Path

args = sys.argv[1:]
def emit(value):
    print(json.dumps(value), flush=True)

def fixture(name):
    return json.loads((FIXTURES / name).read_text(encoding='utf-8'))

if '--version' in args:
    print('2.1.323' if SOURCE == 'claude' else '0.167.0')
elif args[:2] == ['auth', 'status']:
    emit({'loggedIn': True, 'authMethod': 'claude.ai'})
elif args[:2] == ['login', 'status']:
    print('Logged in using ChatGPT', file=sys.stderr)
elif '--help' in args:
    print((FIXTURES / 'claude-2.1.323-help.txt').read_text(encoding='utf-8'))
elif '--input-format' in args and '--allowedTools' not in args:
    request = json.loads(sys.stdin.readline())
    emit({'type': 'control_response', 'response': {'subtype': 'success', 'request_id': request['request_id'], 'response': fixture('claude-init.json')}})
    sys.stdin.read()
elif args[:1] == ['app-server']:
    for line in sys.stdin:
        request = json.loads(line)
        if request['method'] == 'initialize':
            emit({'id': request['id'], 'result': {'userAgent': 'fixture'}})
        elif request['method'] == 'model/list':
            emit({'id': request['id'], 'result': fixture('appserver-models.json')})
else:
    raw = fixture('claude-tools.json')
    events = [json.loads(line) for line in raw['stdout'].splitlines() if line]
    init = next(e for e in events if e.get('subtype') == 'init')
    init['tools'] = args[args.index('--allowedTools') + 1].split(',')
    request = json.loads(sys.stdin.readline())
    mode = request['message']['content']
    if mode == 'structured-output':
        init = fixture('claude-structured-init.json')
    stdin_tail = sys.stdin.read()
    system_path = Path(args[args.index('--system-prompt-file') + 1])
    system_text = system_path.read_text(encoding='utf-8')
    if mode == 'extra-tool':
        init['tools'].append('Bash')
    if mode == 'bad-server':
        init['mcp_servers'] = [None]
    if mode == 'bad-tool':
        init['tools'] = [{}]
    emit(init)
    if mode == 'timeout':
        time.sleep(10)
    if mode == 'warning':
        emit(next(e for e in events if e.get('type') == 'rate_limit_event'))
    if mode == 'allowance':
        emit({'type': 'rate_limit_event', 'rate_limit_info': {'status': 'rejected', 'resetsAt': '4:00 PM'}})
    if mode == 'mcp':
        import subprocess
        config = json.loads(Path(args[args.index('--mcp-config') + 1]).read_text(encoding='utf-8'))['mcpServers']['motet']
        child = subprocess.Popen([config['command']] + config['args'], env=dict(os.environ, **config.get('env', {})),
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        request = {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call', 'params': {'name': 'room_snapshot', 'arguments': {}}}
        response, _ = child.communicate(json.dumps(request) + '\n', timeout=5)
        if 'result' not in json.loads(response):
            sys.exit(1)
    result = next(e for e in events if e.get('type') == 'result')
    path = Path(args[args.index('--mcp-config') + 1])
    result['result'] = 'Fictional answer.'
    result['launch_probe'] = {'cwd': str(Path.cwd()), 'config': str(path), 'mode': stat.S_IMODE(path.stat().st_mode),
                              'env': dict(os.environ), 'mcp': json.loads(path.read_text(encoding='utf-8')), 'stdin': stdin_tail, 'args': args,
                              'system_file': str(system_path), 'system_mode': stat.S_IMODE(system_path.stat().st_mode),
                              'system_text': system_text, 'system_bytes': len(system_text.encode('utf-8')), 'prompt_chars': len(mode),
                              'prompt_bytes': len(mode.encode('utf-8'))}
    emit(result)
