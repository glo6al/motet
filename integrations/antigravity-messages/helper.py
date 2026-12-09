"""A scoped loopback delivery pipe; no chat reads, model calls or retries."""
import http.client
import json
import os
from pathlib import Path
import re
import subprocess
import time
import uuid

import private_storage as storage

# The bridge accepts 16,000 Unicode characters; JSON surrogate escapes can use
# twelve bytes each, in addition to the fixed attribution envelope.
LIMIT = 256 * 1024
ENVELOPE_LIMIT = 128 * 1024


def decode(raw):
    def invalid(value):
        raise ValueError('Invalid response.')
    def unique(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError('Invalid response.')
        return result
    try:
        return json.loads(raw, object_pairs_hook=unique, parse_constant=invalid)
    except RecursionError:
        raise ValueError('Invalid response.') from None


def configuration(home):
    with storage.open_folder(str(Path(home) / '.live-room' / 'antigravity-messages'), private=True) as folder:
        fd = folder.open('connection.json', single_link=True, private=True)
        try:
            raw = os.read(fd, 4097)
        finally:
            os.close(fd)
    value = decode(raw)
    if (len(raw) > 4096 or not isinstance(value, dict) or set(value) != {'version', 'port', 'key'}
            or type(value['version']) is not int or value['version'] != 1
            or type(value['port']) is not int or not 1 <= value['port'] <= 65535
            or not isinstance(value['key'], str) or re.fullmatch('[0-9a-f]{64}', value['key']) is None):
        raise ValueError('Messaging is unavailable.')
    return value


def request(config, route, body):
    client = http.client.HTTPConnection('127.0.0.1', config['port'], timeout=10)
    try:
        client.request('POST', '/antigravity-messages/' + route, json.dumps(body).encode(),
                       {'Authorization': 'Bearer ' + config['key'], 'Content-Type': 'application/json'})
        reply = client.getresponse()
        raw = reply.read(LIMIT + 1)
        if reply.status != 200 or len(raw) > LIMIT:
            raise ValueError('Messaging is unavailable.')
        return decode(raw)
    finally:
        client.close()


def valid_claim(value):
    if not isinstance(value, dict) or set(value) != {'request_id', 'chat_id', 'envelope', 'token'}:
        return False
    try:
        if any(type(value[key]) is not str or str(uuid.UUID(value[key])) != value[key]
               for key in ('request_id', 'chat_id')):
            return False
        return (isinstance(value['token'], str) and re.fullmatch('[0-9a-f]{64}', value['token']) is not None
                and isinstance(value['envelope'], str) and 0 < len(value['envelope'].encode('utf-8')) <= ENVELOPE_LIMIT
                and '\x00' not in value['envelope'])
    except (ValueError, TypeError, UnicodeError):
        return False


def deliver(claim):
    if not valid_claim(claim):
        return 'unknown'
    try:
        process = subprocess.Popen(['agentapi', 'send-message', claim['chat_id'], claim['envelope']],
                                   stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    except OSError:
        return 'failed'  # Exec never started; every post-start uncertainty stays unknown.
    try:
        stdout, _ = process.communicate(timeout=10)
        if process.returncode != 0 or len(stdout) > LIMIT:
            return 'unknown'
        value = decode(stdout)
        return ('accepted' if isinstance(value, dict) and isinstance(value.get('response'), dict)
                and isinstance(value['response'].get('sendMessage'), dict)
                and value['response']['sendMessage'].get('recipientId') == claim['chat_id'] else 'unknown')
    except subprocess.TimeoutExpired:
        try:
            process.kill()
            process.communicate(timeout=2)
        except (OSError, subprocess.SubprocessError):
            pass
        return 'unknown'
    except (OSError, ValueError, TypeError, UnicodeError):
        return 'unknown'


def poll_once(home):
    config = configuration(home)
    value = request(config, 'poll', {})
    if not isinstance(value, dict) or set(value) != {'claim'}:
        raise ValueError('Invalid claim.')
    claim = value['claim']
    if claim is None:
        return
    if not valid_claim(claim):
        raise ValueError('Invalid claim.')
    result = deliver(claim)
    # A lost report is never a reason to repeat agentapi. The server consumed the claim first.
    request(config, 'report', dict(request_id=claim['request_id'], token=claim['token'], result=result))


def main():
    home = Path.home()
    while True:
        try:
            poll_once(home)
        except (OSError, ValueError, http.client.HTTPException):
            pass  # Never print credentials, message text, native output or private paths.
        time.sleep(1)


if __name__ == '__main__':
    main()
