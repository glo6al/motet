"""Fake Codex process: no provider or network access; tests supply its home."""
import json
import os
from pathlib import Path
import re
import stat
import sys
import time

args = sys.argv[1:]
def emit(value):
    print(json.dumps(value), flush=True)

if '--version' in args:
    print('codex-cli 0.167.0')
elif args[:2] == ['login', 'status']:
    print('Logged in using ChatGPT', file=sys.stderr)
elif args[:2] == ['debug', 'prompt-input']:
    emit(ROSTER)
elif '--help' in args:
    # Required option names mirror the supplied 0.167.0 help. This fixture
    # cannot establish that a real binary honors its advertised options.
    print('--ask-for-approval -a never --config -c --model -m --sandbox -s '
          '--json --ephemeral --skip-git-repo-check --ignore-user-config '
          '--output-schema read-only --ignore-rules')
else:
    raw = sys.stdin.read()  # A successful run proves EOF, not merely a newline.
    found = re.search(r'MODE:([a-z_-]+)', raw)
    mode = found.group(1) if found else 'normal'
    settings = {}
    for index, arg in enumerate(args):
        if arg == '-c':
            key, value = args[index + 1].split('=', 1)
            try:
                settings[key] = json.loads(value)
            except ValueError:
                settings[key] = value
    schema_path = Path(args[args.index('--output-schema') + 1])
    config_path = Path(settings['mcp_servers.motet.args'][1])
    probe = dict(args=args, env=dict(os.environ), cwd=str(Path.cwd()), stdin=raw,
                 schema=json.loads(schema_path.read_text()), schema_path=str(schema_path),
                 schema_mode=stat.S_IMODE(schema_path.stat().st_mode),
                 config=json.loads(config_path.read_text()), config_path=str(config_path),
                 config_mode=stat.S_IMODE(config_path.stat().st_mode), settings=settings)
    Path(sys.argv[0] + '.probe.json').write_text(json.dumps(probe))
    emit({'type': 'thread.started', 'thread_id': 'fictional-thread'})
    emit({'type': 'turn.started'})
    if mode == 'timeout':
        time.sleep(10)
    if mode in ('allowance', 'allowance_reset', 'signed_out', 'provider_error'):
        detail = {'type': 'usage_limit_reached', 'message': 'You have hit your usage limit.'}
        if mode == 'allowance_reset':
            detail['resets_at'] = 2000000000
        elif mode == 'signed_out':
            detail = {'type': 'authentication_error', 'message': 'Not logged in'}
        elif mode == 'provider_error':
            detail = {'type': 'server_error', 'message': 'Fictional unavailable service'}
        nested = json.dumps({'type': 'error', 'error': detail})
        emit({'type': 'error', 'message': nested})
        emit({'type': 'turn.failed', 'error': {'message': nested}})
        sys.exit(1)
    if mode in ('command', 'file_change', 'web_search', 'unknown_tool', 'collaboration', 'todo_list', 'other_mcp', 'bad_mcp', 'failed_mcp', 'good_mcp'):
        kinds = {'command': 'command_execution', 'file_change': 'file_change', 'web_search': 'web_search',
                 'unknown_tool': 'future_tool', 'collaboration': 'collab_tool_call', 'todo_list': 'todo_list'}
        item = dict(id='fictional-item', type=kinds.get(mode, 'mcp_tool_call'))
        if item['type'] == 'mcp_tool_call':
            item.update(server='other' if mode == 'other_mcp' else 'motet',
                        tool='other_tool' if mode == 'bad_mcp' else 'room_snapshot',
                        status='failed' if mode == 'failed_mcp' else 'completed',
                        error={'message': 'MCP tool call requires approval, but approval policy is never'} if mode == 'failed_mcp' else None)
        emit({'type': 'item.completed', 'item': item})
    if mode in ('warning', 'warning_event'):
        warning = {'type': 'error', 'message': '`[features].connectors` is deprecated. Use `[features].apps` instead.'}
        emit({'type': 'item.completed', 'item': dict(warning, id='warning')} if mode == 'warning' else warning)
    text = 'Fictional answer.'
    if mode == 'structured':
        text = json.dumps(dict(text='Fictional structured answer.', references=[], assertions=[]))
    emit({'type': 'item.completed', 'item': {'id': 'answer', 'type': 'agent_message', 'text': text}})
    if mode != 'no_completion':
        emit({'type': 'turn.completed', 'usage': {'input_tokens': 120, 'cached_input_tokens': 60,
                                               'cache_write_input_tokens': 0, 'output_tokens': 9,
                                               'reasoning_output_tokens': 3, 'total_cost_usd': 99}})
    if mode == 'late_command':
        emit({'type': 'item.started', 'item': {'id': 'late', 'type': 'command_execution'}})
    if mode == 'exit_failure':
        sys.exit(1)
