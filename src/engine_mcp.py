#!/usr/bin/env python3
"""Private stdio MCP adapter. Its capability reaches only one Motet run.

No files, shell tools, account credentials, resources or prompt discovery. The
parent passes a private one-use configuration file. The adapter keeps its
contents in memory, never in its environment or command line.
"""
import http.client
import json
import os
import sys

LIMIT = 1024 * 1024
RUN_CONFIG = {}


def forward(method, params):
    connection = http.client.HTTPConnection('127.0.0.1', int(RUN_CONFIG['MOTET_ENGINE_PORT']), timeout=120)
    try:
        body = dict(run_id=RUN_CONFIG['MOTET_RUN_ID'], generation=int(RUN_CONFIG['MOTET_ENGINE_GENERATION']),
                    method=method, params=params)
        connection.request('POST', '/officer/engine-tool', json.dumps(body),
                           {'Content-Type': 'application/json', 'X-Motet-Run-Key': RUN_CONFIG['MOTET_RUN_KEY']})
        response = connection.getresponse()
        raw = response.read(LIMIT + 1)
        if response.status != 200 or len(raw) > LIMIT:
            raise ValueError('stopped')
        return json.loads(raw)
    finally:
        connection.close()


def serve(input_stream=sys.stdin.buffer, output_stream=sys.stdout):
    while True:
        line = input_stream.readline(LIMIT + 1)
        if not line:
            return
        if len(line) > LIMIT:
            return
        request = {}
        try:
            request = json.loads(line)
            if not isinstance(request, dict):
                raise ValueError()
            method = request.get('method')
            if 'id' not in request:
                continue
            if method == 'initialize':
                result = dict(protocolVersion='2024-11-05', capabilities={'tools': {}},
                              serverInfo={'name': 'motet', 'version': '0.6.0'})
            elif method == 'ping':
                result = {}
            elif method in ('tools/list', 'tools/call'):
                result = forward(method, request.get('params', {}))
            else:
                raise ValueError()
            reply = dict(jsonrpc='2.0', id=request['id'], result=result)
        except (OSError, ValueError, RecursionError, KeyError, TypeError, http.client.HTTPException):
            reply = dict(jsonrpc='2.0', id=request.get('id') if isinstance(request, dict) else None,
                         error={'code': -32000, 'message': 'stopped'})
        output_stream.write(json.dumps(reply) + '\n')
        output_stream.flush()


if __name__ == '__main__':
    if len(sys.argv) == 2:
        with open(sys.argv[1], encoding='utf-8') as stream:
            config = json.load(stream)
        names = {'MOTET_ENGINE_PORT', 'MOTET_RUN_KEY', 'MOTET_RUN_ID', 'MOTET_ENGINE_GENERATION'}
        if not isinstance(config, dict) or set(config) != names or any(not isinstance(v, str) for v in config.values()):
            raise ValueError('invalid run configuration')
        os.unlink(sys.argv[1])
        RUN_CONFIG.update(config)
    elif len(sys.argv) != 1:
        raise ValueError('invalid run configuration')
    serve()
