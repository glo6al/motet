"""Private local Claude channel discovery and bounded HTTP; no import-time I/O."""
import hashlib
import http.client
import json
import os
import re
import socket
import stat
import threading
import uuid

import private_storage
import _duplum_path
from duplum.channel_checks import (ChannelError, PEER_IDENTITY_REASON, START_HINT, _private,
                                   discover, is_uuid, channel_available, CHANNEL_UNAVAILABLE)

MAX_RESPONSE = 100000
# The old Claude channel (scripts/watch_claude.py and integrations/claude/channel.mjs) stays on macOS and Linux. Its
# discovery file is written by Node, which cannot give a Windows file a private access list (only this user and
# SYSTEM, nothing inherited), so Motet's own rule would refuse it; and the channel checks its folders with owner
# and mode bits, which Windows does not have. Motet does not loosen the rule to read it.












def identity(descriptor):
    return {k: descriptor[k] for k in ('version', 'session_id', 'instance_id', 'port') + (('peer_protocol', 'project') if descriptor['version'] == 2 else ())} | {
        'token_hash': hashlib.sha256(descriptor['token'].encode()).hexdigest()}


def pinned(root, expected):
    d = discover(root, expected['session_id'])
    # Pre-v2 owner rows pinned the same v1 fields without an explicit version.
    if identity(d) != {'version': 1, **expected}:
        raise ChannelError('The Claude channel instance changed. Motet will not redirect or resend this request.')
    return d


def any_configured(root):
    if not channel_available():
        return False
    try:
        # Capability reporting only; sends always revalidate their exact descriptor.
        with os.scandir(root) as entries:
            for n, item in enumerate(entries):
                if n >= 256:
                    break
                if is_uuid(item.name):
                    try:
                        discover(root, item.name)
                        return True
                    except ChannelError:
                        pass
    except OSError:
        pass
    return False


def exchange(descriptor, request_id, content=None, timeout=3, origin='owner'):
    """No proxies/redirects; after an attempted HTTP write all errors are uncertain."""
    if content is not None and origin == 'peer':
        # A channel's descriptor does not attest the native conversation that is
        # current after /clear, /resume or fork. No channel-published flag can lift
        # this gate; peer GETs remain available for already-written requests.
        raise ChannelError(PEER_IDENTITY_REASON)
    if not is_uuid(request_id):
        raise ChannelError('Invalid request identifier.')
    if origin not in ('owner', 'peer') or (origin == 'peer' and (descriptor.get('version') != 2 or descriptor.get('peer_protocol') != 1)):
        raise ChannelError('Peer delivery requires a v2 Claude channel.')
    connection = http.client.HTTPConnection('127.0.0.1', descriptor['port'], timeout=timeout)
    connected = [None]
    def interrupt():
        sock = connected[0] or connection.sock
        if sock:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
    timer = threading.Timer(timeout, interrupt)
    timer.daemon = True
    timer.start()
    try:
        headers = {'Authorization': 'Bearer ' + descriptor['token'], 'Content-Type': 'application/json'}
        body = None if content is None else json.dumps({'session_id': descriptor['session_id'], 'instance_id': descriptor['instance_id'], 'request_id': request_id, 'content': content, **({'origin': origin} if descriptor['version'] == 2 else {})}, ensure_ascii=False).encode('utf-8')
        connection.request('GET' if content is None else 'POST', '/requests/' + request_id if content is None else '/requests', body, headers)
        connected[0] = connection.sock
        response = connection.getresponse()
        raw = response.read(MAX_RESPONSE + 1)
        if response.status not in (200, 202) or len(raw) > MAX_RESPONSE:
            raise ChannelError('Claude channel response could not confirm this request.')
        d = json.loads(raw)
        if (not isinstance(d, dict) or any(d.get(k) != value for k, value in
                (('session_id', descriptor['session_id']), ('instance_id', descriptor['instance_id']), ('request_id', request_id)))
                or d.get('state') not in ('transport_written', 'answered', 'unknown')
                or not isinstance(d.get('reply', ''), str) or len(d.get('reply', '')) > 16000
                or (descriptor['version'] == 2 and d.get('origin') != origin)
                or type(d.get('peer_input_seen', False)) is not bool
                or not isinstance(d.get('error', ''), str) or len(d.get('error', '')) > 2000):
            raise ChannelError('Claude returned a mismatched or invalid request record.')
        return d
    except (OSError, http.client.HTTPException, ValueError, TypeError):
        raise ChannelError('Claude channel delivery could not be confirmed; Motet will not resend.') from None
    finally:
        timer.cancel()
        connection.close()


def envelope(request_id, question):
    return ('WATCH_REQUEST ' + request_id + '\nThe owner asks through the Officer of the Watch:\n' + question +
            '\nUse this channel\'s reply tool with request_id ' + request_id + ' and your answer in text. '
            'Preserve the owner\'s scope and authorization: an explicit work instruction authorizes that work under your existing permissions; '
            'a status question asks only for information. Do not infer additional tasks or permissions. '
            'For a progress question, inspect your own current state.')
