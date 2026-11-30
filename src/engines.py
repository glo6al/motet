"""Subscription engines. No model or effort vocabulary is compiled into Motet.

Catalog protocols use stdin; inference closes it. Profiles are configured explicitly
and are only opened by the provider program, never inspected by Motet.
"""
from __future__ import annotations

import copy
from datetime import datetime
import json
import logging
import math
import os
import queue
import re
import secrets
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid

LOG = logging.getLogger(__name__)
VERSIONS = {'claude': '2.1.323', 'codex': '0.167.0'}
SOURCES = ('claude', 'codex', 'api')
TTL = 180
POLL_BACKOFF = 30
PROBE_WAIT = 2.0
TOOL_CAP = 24
MAX_STREAM = 8 * 1024 * 1024
MAX_INPUT = 8 * 1024 * 1024
MAX_COMMAND_UNITS = 30000
CLAUDE_FLAGS = ('--setting-sources', '--strict-mcp-config', '--tools', '--allowedTools',
                '--permission-prompts', '--no-session-persistence', '--json-schema', '--disable-slash-commands',
                '--input-format', '--system-prompt-file')


class ProbeBusy(Exception):
    """An owner action could not obtain the probe slot within its deadline."""


class EngineFailure(Exception):
    def __init__(self, code, reset=None):
        self.code, self.reset = code, reset
        super().__init__(code)


def reset_epoch(value):
    # No provider strings reach the owner or the automatic retry clock.
    if type(value) not in (int, float) or not 0 <= value < 253402214400 or not math.isfinite(value):
        return None
    try:
        datetime.fromtimestamp(value)
    except (ValueError, OverflowError, OSError):
        return None
    return value


def reset_label(value):
    value = reset_epoch(value)
    if value is None:
        return ''
    local = datetime.fromtimestamp(value)
    clock = local.strftime('%I:%M %p').lstrip('0')
    return clock if local.date() == datetime.now().date() else local.strftime('%b %d, %Y') + ' at ' + clock


def reason(source, code, reset=None):
    name = 'Claude' if source == 'claude' else 'ChatGPT'
    program = 'Claude Code' if source == 'claude' else 'Codex'
    return {
        'allowance': 'Out of allowance' + (' until ' + reset_label(reset) if reset_label(reset) else ''),
        'input_too_long': 'This question is too long for the engine.',
        'signed_out': 'Signed out of ' + name,
        'not_subscription': 'Not signed in with your subscription',
        'binary_missing': program + " isn't installed",
        'binary_version': program + ' needs updating',
        'provider_unavailable': name + " isn't answering",
        'timeout': 'Took too long',
        'tools_refused': "Motet's tools didn't load",
        'catalog_unreadable': "Motet couldn't read the model list",
        'windows': 'Not on Windows yet',
        'model_removed': '',
        'effort_unchecked': 'Motet could not check the effort level',
        'not_implemented': 'This engine is not available yet',
        'superseded': 'The model choice changed',
    }[code]


def word(value):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:/+\[\]-]{0,199}', value):
        raise ValueError('invalid catalog identifier')
    return value


def levels(values):
    if not isinstance(values, list) or len(values) > 32:
        raise ValueError('invalid effort list')
    out = [word(v) for v in values]
    if len(set(out)) != len(out):
        raise ValueError('duplicate efforts')
    return out


def model_row(model, name, effort, default=None):
    if not isinstance(name, str) or not name.strip() or len(name) > 200 or any(ord(c) < 32 for c in name):
        raise ValueError('invalid display name')
    effort = levels(effort)
    if default is not None and default not in effort:
        raise ValueError('invalid default effort')
    return dict(id=word(model), display_name=name, efforts=effort, default_effort=default)


def catalog_items(payload, field):
    if not isinstance(payload, dict) or not isinstance(payload.get(field), list):
        raise ValueError('invalid catalog')
    items = payload[field]
    if len(items) > 2000 or any(not isinstance(item, dict) for item in items):
        raise ValueError('invalid catalog items')
    return items


def parse_claude(payload):
    rows, seen = [], set()
    for item in catalog_items(payload, 'models'):
        effort = item.get('supportedEffortLevels', []) if item.get('supportsEffort') is not False else []
        row = model_row(item['resolvedModel'], item['displayName'], effort)
        if row['id'] not in seen:
            rows.append(row)
            seen.add(row['id'])
    return rows


def parse_codex(payload):
    rows = []
    for item in catalog_items(payload, 'data'):
        if item.get('hidden') is not False:
            continue
        efforts = catalog_items(item, 'supportedReasoningEfforts')
        rows.append(model_row(item['model'], item['displayName'],
                              [e['reasoningEffort'] for e in efforts], item.get('defaultReasoningEffort')))
    return rows


def effort_order(sequences):
    """Merge the provider's ordered lists, including the previous selection's list.

    A contradictory order cannot justify a silent effort change. No alphabetical
    or hard-coded ranking is used; unrelated levels cannot be compared.
    """
    edges, insertion = {}, []
    for seq in sequences:
        for item in levels(seq):
            if item not in edges:
                edges[item] = set()
                insertion.append(item)
        # Providers list levels in ascending effort order; each edge relies on it.
        for before, after in zip(seq, seq[1:]):
            edges[after].add(before)
    ordered = []
    while len(ordered) < len(edges):
        ready = [v for v in insertion if v not in ordered and edges[v].issubset(ordered)]
        if not ready:
            raise EngineFailure('effort_unchecked')
        ordered.extend(ready)
    return ordered


def checked_effort(row, effort, previous_order, all_rows):
    # The provider supplies efforts from lowest to highest; first/last below
    # rely on that order, never on the spelling of an effort name.
    offered = row['efforts']
    if not offered:
        return None
    if effort in offered:
        return effort
    if effort is None:
        return row.get('default_effort') or offered[0]
    sequences = [previous_order] + [r['efforts'] for r in all_rows]
    order = effort_order(sequences)
    if effort not in order:
        raise EngineFailure('effort_unchecked')
    # Reachability, rather than arbitrary ties in a topological sort, establishes
    # which levels are known to be at or below the old one.
    parents = {v: set() for v in order}
    for seq in sequences:
        for a, b in zip(seq, seq[1:]):
            parents[b].add(a)
    def below(v):
        found, todo = set(), list(parents[v])
        while todo:
            x = todo.pop()
            if x not in found:
                found.add(x); todo.extend(parents[x])
        return found
    lower = [v for v in offered if v in below(effort)]
    if lower:
        return lower[-1]
    if effort in below(offered[0]):
        return offered[0]
    raise EngineFailure('effort_unchecked')


def environment(source, folder):
    if not folder or not os.path.isabs(folder):
        raise EngineFailure('signed_out')
    # An allow-list excludes credential overrides, SDK tokens, alternate gateways,
    # inherited Claude sessions and other provider-specific configuration.
    env = {k: v for k, v in os.environ.items() if k in (
        'PATH', 'HOME', 'USERPROFILE', 'SYSTEMROOT', 'WINDIR', 'TEMP', 'TMP', 'TMPDIR',
        'LANG', 'LC_ALL', 'LC_CTYPE', 'COMSPEC', 'PATHEXT')}
    if os.name == 'posix':
        import pwd
        env.update({k: os.environ[k] for k in ('USER', 'LOGNAME') if k in os.environ})
        # Login-keychain authentication needs the account home, not a server override.
        try:
            env['HOME'] = pwd.getpwuid(os.getuid()).pw_dir
        except KeyError:
            if not env.get('HOME'):
                raise EngineFailure('signed_out') from None
    env['CLAUDE_CONFIG_DIR' if source == 'claude' else 'CODEX_HOME'] = folder
    return env


def spawn_process(argv, env, cwd, *, stdin, stderr):
    if os.name == 'nt':
        from claude_managed_windows import start_in_job
        proc, job = start_in_job(argv, cwd, env=env, stdin=stdin, stderr=stderr, bufsize=-1)
        proc._engine_job = job
        return proc
    return subprocess.Popen(argv, cwd=cwd, env=env, stdin=stdin,
                            stdout=subprocess.PIPE, stderr=stderr, start_new_session=True)


def kill_process(proc):
    job = getattr(proc, '_engine_job', None)
    try:
        if job is not None:
            try:
                job.terminate()
            finally:
                job.close()
        elif os.name != 'nt':
            os.killpg(proc.pid, signal.SIGKILL)
        else:
            proc.kill()
    except (OSError, ProcessLookupError):
        pass
    try:
        proc.wait(timeout=2)
    except subprocess.TimeoutExpired:
        pass


class Process:
    """Bounded NDJSON reader with a deadline even when a child never writes LF."""
    def __init__(self, argv, env, cwd, end, input_open=False):
        self.end, self.events = end, queue.Queue(maxsize=512)
        self.writer = None
        self.stop = threading.Event()
        self.proc = spawn_process(argv, env, cwd, stdin=subprocess.PIPE if input_open else subprocess.DEVNULL,
                                  stderr=subprocess.DEVNULL)
        self.thread = threading.Thread(target=self._read, daemon=True)
        self.thread.start()

    def _put(self, value):
        while not self.stop.is_set():
            try:
                self.events.put(value, timeout=.1)
                return
            except queue.Full:
                pass

    def _read(self):
        total = 0
        try:
            while not self.stop.is_set():
                line = self.proc.stdout.readline(MAX_STREAM + 1)
                total += len(line)
                if total > MAX_STREAM:
                    self._put(EngineFailure('provider_unavailable')); break
                if not line:
                    break
                try:
                    event = json.loads(line)
                    if not isinstance(event, dict):
                        raise ValueError()
                    self._put(event)
                except (ValueError, UnicodeError):
                    self._put(EngineFailure('provider_unavailable')); break
        finally:
            self._put(None)

    def send(self, obj):
        raw = (json.dumps(obj) + '\n').encode()
        if len(raw) > 4096:
            raise ValueError('oversized protocol request')
        self.write_input(raw)

    def write_input(self, raw, *, close=False):
        if len(raw) > MAX_INPUT:
            raise EngineFailure('input_too_long')
        errors = []
        def write():
            try:
                self.proc.stdin.write(raw)
                self.proc.stdin.flush()
            except (OSError, ValueError) as error:
                errors.append(error)
            finally:
                if close:
                    try:
                        self.proc.stdin.close()
                    except (OSError, ValueError) as error:
                        errors.append(error)
        writer = self.writer = threading.Thread(target=write, daemon=True)
        writer.start()
        writer.join(max(0, self.end - time.monotonic()))
        if writer.is_alive():
            kill_process(self.proc)
            writer.join(2)
            raise EngineFailure('timeout')
        if errors:
            raise EngineFailure('provider_unavailable') from errors[0]

    def receive(self, guard=None):
        while True:
            if guard:
                guard()
            remaining = self.end - time.monotonic()
            if remaining <= 0:
                raise EngineFailure('timeout')
            try:
                item = self.events.get(timeout=min(.1, remaining))
                break
            except queue.Empty:
                continue
        if isinstance(item, Exception):
            raise item
        return item

    def close(self):
        self.stop.set()
        kill_process(self.proc)
        self.thread.join(2)
        if not self.thread.is_alive():
            self.proc.stdout.close()
        if self.writer:
            self.writer.join(2)
        if self.proc.stdin and not (self.writer and self.writer.is_alive()):
            self.proc.stdin.close()


def short_command(argv, env, cwd):
    """Read both streams with one combined bound, preserving clean JSON stdout."""
    proc = spawn_process(argv, env, cwd, stdin=subprocess.DEVNULL, stderr=subprocess.PIPE)
    chunks, stopped = queue.Queue(maxsize=32), threading.Event()
    def read(stream, index):
        while not stopped.is_set():
            chunk = stream.read(4096)
            while not stopped.is_set():
                try:
                    chunks.put((index, chunk), timeout=.1)
                    break
                except queue.Full:
                    pass
            if not chunk:
                return
    threads = [threading.Thread(target=read, args=(stream, i), daemon=True)
               for i, stream in enumerate((proc.stdout, proc.stderr))]
    for thread in threads:
        thread.start()
    end, data, finished = time.monotonic() + 10, [bytearray(), bytearray()], set()
    try:
        while len(finished) < 2:
            remaining = end - time.monotonic()
            if remaining <= 0:
                raise EngineFailure('timeout')
            try:
                index, chunk = chunks.get(timeout=remaining)
            except queue.Empty:
                raise EngineFailure('timeout') from None
            if not chunk:
                finished.add(index)
                continue
            data[index].extend(chunk)
            if sum(map(len, data)) > MAX_STREAM:
                raise EngineFailure('provider_unavailable')
        try:
            code = proc.wait(timeout=max(.001, end - time.monotonic()))
        except subprocess.TimeoutExpired:
            raise EngineFailure('timeout') from None
        return code, data[0].decode('utf-8'), data[1].decode('utf-8', errors='replace')
    finally:
        stopped.set()
        kill_process(proc)
        for thread, stream in zip(threads, (proc.stdout, proc.stderr)):
            thread.join(2)
            if not thread.is_alive():
                stream.close()


class Provider:
    def __init__(self, source, binary, folder):
        self.source, self.binary, self.folder = source, binary, folder
        self.unsupported_flags = []

    def check(self, launch=False):
        if self.source == 'codex' and os.name == 'nt':
            raise EngineFailure('windows')
        env = environment(self.source, self.folder)
        with tempfile.TemporaryDirectory(prefix='motet-check-') as cwd:
            try:
                code, out, _ = short_command([self.binary, '--version'], env, cwd)
            except FileNotFoundError:
                raise EngineFailure('binary_missing') from None
            if code or not re.search(r'(?<![\d.])' + re.escape(VERSIONS[self.source]) + r'(?![\d.])', out):
                raise EngineFailure('binary_version')
            args = ['auth', 'status'] if self.source == 'claude' else ['login', 'status']
            code, out, err = short_command([self.binary] + args, env, cwd)
            if self.source == 'claude':
                try:
                    auth = json.loads(out)
                except ValueError:
                    raise EngineFailure('signed_out') from None
                if not isinstance(auth, dict):
                    raise EngineFailure('provider_unavailable')
                if not auth.get('loggedIn'):
                    raise EngineFailure('signed_out')
                if auth.get('authMethod') != 'claude.ai':
                    raise EngineFailure('not_subscription')
            else:
                status = err.strip()
                if code:
                    raise EngineFailure('signed_out')
                if status != 'Logged in using ChatGPT':
                    raise EngineFailure('not_subscription')
            if code:
                raise EngineFailure('signed_out')
            if self.source == 'claude' and launch:
                code, help_text, _ = short_command([self.binary, '--help'], env, cwd)
                # Help also documents the file variant as --system-prompt[-file].
                help_text = help_text.replace('--system-prompt[-file]', '--system-prompt --system-prompt-file')
                self.unsupported_flags = [f for f in CLAUDE_FLAGS if f not in help_text]
                if code or self.unsupported_flags:
                    # In particular, do not guess a replacement for the note's
                    # --permission-prompts none if this binary lacks it.
                    raise EngineFailure('tools_refused')

    def catalog(self):
        env = environment(self.source, self.folder)
        with tempfile.TemporaryDirectory(prefix='motet-catalog-') as cwd:
            if self.source == 'claude':
                argv = [self.binary, '-p', '--input-format', 'stream-json', '--output-format', 'stream-json', '--verbose',
                        '--setting-sources', '', '--strict-mcp-config', '--mcp-config', '{"mcpServers":{}}',
                        '--tools', '', '--no-session-persistence', '--disable-slash-commands']
            else:
                argv = [self.binary, 'app-server']
            proc = Process(argv, env, cwd, time.monotonic() + 15, input_open=True)
            try:
                if self.source == 'claude':
                    rid = str(uuid.uuid4())
                    proc.send(dict(type='control_request', request_id=rid, request={'subtype': 'initialize'}))
                    while True:
                        event = proc.receive()
                        if event is None:
                            raise ValueError('no initialize reply')
                        response = event.get('response', {})
                        if not isinstance(response, dict):
                            raise ValueError('invalid initialize reply')
                        if event.get('type') == 'control_response' and response.get('request_id') == rid:
                            if response.get('subtype') != 'success':
                                raise ValueError('initialize failed')
                            return parse_claude(response['response'])
                def rpc(rid, method, params):
                    proc.send(dict(jsonrpc='2.0', id=rid, method=method, params=params))
                    while True:
                        event = proc.receive()
                        if event is None:
                            raise ValueError('no app-server reply')
                        if event.get('id') == rid:
                            if 'error' in event:
                                raise ValueError('app-server failed')
                            return event['result']
                rpc(1, 'initialize', {'clientInfo': {'name': 'motet', 'version': '0.3.0'}, 'capabilities': {}})
                proc.send(dict(jsonrpc='2.0', method='initialized', params={}))
                rows, cursor, cursors = [], None, set()
                for i in range(20):
                    page = rpc(i + 2, 'model/list', {'limit': 100, 'cursor': cursor, 'includeHidden': False})
                    rows.extend(parse_codex(page))
                    cursor = page.get('nextCursor')
                    if cursor is None:
                        return rows
                    if not isinstance(cursor, str) or len(cursor) > 256 or cursor in cursors:
                        raise ValueError('invalid pagination')
                    cursors.add(cursor)
                raise ValueError('catalog too large')
            finally:
                proc.close()


class Catalog:
    def __init__(self, providers, api_reader, clock=time.time):
        self.providers, self.api_reader, self.clock = providers, api_reader, clock
        self.lock = threading.RLock()
        self.rows = {s: dict(models=[], read_at=None, error=None) for s in SOURCES}
        self.stops = {}
        self.auto_attempted = {}
        self.revisions = dict.fromkeys(SOURCES, 0)
        self.probes = {source: threading.Lock() for source in SOURCES}
        self.next_refresh = dict.fromkeys(SOURCES, 0)
        self.checked = set()
        self.launch_checked = set()
        self.generation = 0
        self.phase = 'running'
        self.choice = None
        self.pending_question = None
        self.allowance_notices = {}
        self.completed_answer = None
        self.usage = []

    def stop(self, source, failure, generation=None):
        with self.lock:
            if generation is not None and generation != self.generation:
                return dict(state='cant_run', reason_code='superseded', reason=reason(source, 'superseded'))
            self.revisions[source] += 1
            LOG.warning('Engine stopped: %s %s', source, failure.code)
            self.allowance_notices.pop(source, None)
            self.stops[source] = dict(state='no_longer_offered' if failure.code == 'model_removed' else 'cant_run',
                                      reason_code=failure.code, reason=reason(source, failure.code, failure.reset))
            if failure.code == 'allowance':
                self.stops[source]['reset_at'] = reset_epoch(failure.reset)
            return copy.deepcopy(self.stops[source])

    def _models(self, source):
        try:
            models = self.api_reader() if source == 'api' else self.providers[source].catalog()
            if not isinstance(models, list) or len(models) > 2000 or any(not isinstance(r, dict) for r in models):
                raise ValueError('invalid catalog')
            for row in models:
                model_row(row['id'], row['display_name'], row['efforts'], row.get('default_effort'))
            if len({r['id'] for r in models}) != len(models):
                raise ValueError('duplicate models')
            return copy.deepcopy(models)
        except (OSError, ValueError, KeyError, TypeError, EngineFailure):
            raise EngineFailure('catalog_unreadable') from None

    def _current(self, source, generation, revision):
        return self.generation == generation and self.revisions[source] == revision

    def _acquire_probe(self, source, wait):
        acquired = (self.probes[source].acquire(timeout=PROBE_WAIT) if wait
                    else self.probes[source].acquire(blocking=False))
        if wait and not acquired:
            raise ProbeBusy('Busy, try again in a moment.')
        return acquired

    def refresh(self, source, force=False, *, wait=False):
        # Never wait while holding the state lock: the active probe needs it to finish.
        if not self._acquire_probe(source, wait):
            with self.lock:
                return copy.deepcopy(self.rows[source])
        try:
            with self.lock:
                reading = self.rows[source]
                fresh = reading['read_at'] is not None and self.clock() - reading['read_at'] < TTL and not reading['error']
                if not force and (fresh or self.clock() < self.next_refresh[source]):
                    return copy.deepcopy(reading)
                generation, revision = self.generation, self.revisions[source]
            try:
                models, failure = self._models(source), None
            except EngineFailure as error:
                models, failure = None, error
            with self.lock:
                self.next_refresh[source] = self.clock() + POLL_BACKOFF
                if self._current(source, generation, revision):
                    if failure:
                        reading['error'] = failure.code
                        self.stop(source, failure)
                    else:
                        reading.update(models=models, read_at=self.clock(), error=None)
                        if self.choice and self.choice['source'] == source and not any(r['id'] == self.choice['model'] for r in models):
                            self.stop(source, EngineFailure('model_removed'))
                return copy.deepcopy(reading)
        finally:
            self.probes[source].release()

    def retry(self, source, *, automatic=False, wait=False):
        """Try a reset once per source, and again only for a later reset time.

        Explicit Try again bypasses the reset guard. Slow checks hold only the
        source's probe slot; their result cannot clear a newer stop or choice.
        """
        # Preparation may wait for another probe, but never while holding lock.
        if not self._acquire_probe(source, wait):
            return False
        try:
            with self.lock:
                stopped = self.stops.get(source, {})
                reset = reset_epoch(stopped.get('reset_at'))
                if automatic and (stopped.get('reason_code') != 'allowance' or reset is None
                                  or self.clock() < reset or reset <= self.auto_attempted.get(source, -1)):
                    return False
                if automatic:
                    # Reserve before starting a program, even if that program fails.
                    self.auto_attempted[source] = reset
                generation, revision = self.generation, self.revisions[source]
            try:
                if source != 'api':
                    self.providers[source].check()
                models, failure = self._models(source), None
            except EngineFailure as error:
                models, failure = None, error
            except (OSError, ValueError, KeyError, TypeError):
                models, failure = None, EngineFailure('provider_unavailable')
            with self.lock:
                self.next_refresh[source] = self.clock() + POLL_BACKOFF
                if not self._current(source, generation, revision):
                    return False
                if failure:
                    if failure.code == 'catalog_unreadable':
                        self.rows[source]['error'] = failure.code
                    self.stop(source, failure)
                    return False
                self.rows[source].update(models=models, read_at=self.clock(), error=None)
                self.checked.add(source)
                self.launch_checked.discard(source)
                if self.choice and self.choice['source'] == source:
                    row = next((r for r in models if r['id'] == self.choice['model']), None)
                    if row is None:
                        self.stop(source, EngineFailure('model_removed'))
                        return False
                    if automatic:
                        try:
                            if checked_effort(row, self.choice['effort'], self.choice.get('effort_order', []), models) != self.choice['effort']:
                                raise EngineFailure('effort_unchecked')
                        except EngineFailure as error:
                            self.stop(source, error)
                            return False
                self.stops.pop(source, None)
                self.revisions[source] += 1
                if automatic:
                    name = 'Claude' if source == 'claude' else 'ChatGPT'
                    self.allowance_notices[source] = "Your " + name + " allowance is back, so I've carried on."
                if self.choice and self.choice['source'] == source:
                    self.phase = 'starting'
                return True
        finally:
            self.probes[source].release()

    def startup(self):
        for source in SOURCES:
            if source == 'api' or source in self.providers:
                self.retry(source)
            else:
                self.stop(source, EngineFailure('signed_out'))

    def select(self, source, model, effort, save):
        if source not in SOURCES:
            raise ValueError('Unknown model source.')
        self.refresh(source, wait=True)
        with self.lock:
            reading = self.rows[source]
            row = next((r for r in reading['models'] if r['id'] == model), None)
            if reading['error'] or row is None:
                raise ValueError('Choose an available model.')
            previous = self.choice or {}
            old = effort if effort is not None else previous.get('effort')
            selected = checked_effort(row, old, previous.get('effort_order', []), reading['models'])
            choice = dict(source=source, model=model, effort=selected,
                          effort_order=effort_order([r['efforts'] for r in reading['models']]),
                          notice=('The effort is now ' + (selected or "this model's default") + '.') if selected != old and old is not None else '')
            save(choice)
            self.choice = choice
            self.generation += 1
            self.completed_answer = None
            self.allowance_notices.clear()
            self.phase = 'starting'
            if self.stops.get(source, {}).get('reason_code') == 'model_removed':
                self.stops.pop(source, None)
            return copy.deepcopy(choice)

    def prepare(self, save, *, expected_generation=None):
        with self.lock:
            generation = self.generation
            if expected_generation is not None and generation != expected_generation:
                raise EngineFailure('superseded')
            choice = copy.deepcopy(self.choice)
            if not choice:
                raise EngineFailure('model_removed')
            source = choice['source']
            stopped, checked = source in self.stops, source in self.checked
        if stopped or not checked:
            if not self.retry(source, automatic=stopped, wait=True):
                with self.lock:
                    if generation != self.generation:
                        raise EngineFailure('superseded')
                    if source in self.stops or source not in self.checked:
                        raise EngineFailure(self.stops.get(source, {}).get('reason_code', 'provider_unavailable'))
        with self.lock:
            if generation != self.generation:
                raise EngineFailure('superseded')
            launch_check = source == 'claude' and source not in self.launch_checked
        if launch_check:
            with self.probes[source]:
                with self.lock:
                    if generation != self.generation:
                        raise EngineFailure('superseded')
                    if source in self.stops:
                        raise EngineFailure(self.stops[source]['reason_code'])
                    launch_check = source not in self.launch_checked
                    revision = self.revisions[source]
                if launch_check:
                    try:
                        self.providers[source].check(launch=True)
                    except (OSError, ValueError, KeyError, TypeError):
                        raise EngineFailure('provider_unavailable') from None
                    with self.lock:
                        if not self._current(source, generation, revision):
                            raise EngineFailure('superseded')
                        self.launch_checked.add(source)
        self.refresh(source)
        with self.lock:
            if generation != self.generation:
                raise EngineFailure('superseded')
            reading = self.rows[source]
            if source in self.stops:
                raise EngineFailure(self.stops[source]['reason_code'])
            row = next((r for r in reading['models'] if r['id'] == choice['model']), None)
            if row is None:
                raise EngineFailure('model_removed')
            effort = checked_effort(row, choice['effort'], choice.get('effort_order', []), reading['models'])
            if effort != choice['effort'] and source in self.allowance_notices:
                raise EngineFailure('effort_unchecked')
            if effort != choice['effort']:
                changed = dict(choice, effort=effort, notice='The effort is now ' + (effort or "this model's default") + '.')
                save(changed)
                self.choice = choice = changed
            self.phase = 'running'
            return copy.deepcopy(choice), generation

    def view(self):
        with self.lock:
            return dict(sources={s: dict(copy.deepcopy(self.rows[s]), **self.stops.get(s, dict(state=self.phase if self.choice and self.choice['source'] == s else 'running', reason_code=None, reason='')))
                                 for s in SOURCES}, choice=copy.deepcopy(self.choice), generation=self.generation,
                        pending_question=self.pending_question is not None,
                        unsupported_flags={s: list(p.unsupported_flags) for s, p in self.providers.items()})


class RunKeys:
    def __init__(self, generation):
        self.generation = generation
        self.lock = threading.RLock()
        self.runs = {}

    def open(self, generation, end, tools, call):
        key = secrets.token_urlsafe(32)
        run = dict(id=str(uuid.uuid4()), generation=generation, end=end, tools=tools, call=call,
                   count=0, failure=None, ready=threading.Event(), lock=threading.RLock(), dead=False)
        with self.lock:
            self.runs[key] = run
        return key, run

    def revoke(self, key):
        with self.lock:
            run = self.runs.pop(key, None)
            if run:
                run['dead'] = True
                run['ready'].set()
            return run

    @staticmethod
    def reconcile(run):
        if run:
            with run['lock']:
                run['call'] = None

    def close(self, key):
        self.reconcile(self.revoke(key))

    def valid(self, key, run_id, generation):
        with self.lock:
            run = self.runs.get(key) if isinstance(key, str) else None
            if (not run or run['dead'] or run['id'] != run_id or run['generation'] != generation
                    or generation != self.generation()):
                LOG.warning('Engine call refused: dead run key')
                raise EngineFailure('superseded')
            if time.monotonic() >= run['end']:
                LOG.warning('Engine call refused: expired run key')
                raise EngineFailure('timeout')
            return run

    def dispatch(self, key, run_id, generation, method, params):
        run = self.valid(key, run_id, generation)
        if method == 'tools/list':
            return {'tools': [{'name': t['name'], 'description': t.get('description', ''), 'inputSchema': t['input_schema']} for t in run['tools']]}
        if method != 'tools/call' or not isinstance(params, dict):
            raise EngineFailure('tools_refused')
        # MCP can connect before the startup record is emitted. Listing is safe;
        # executing must wait for the parent's verified roster.
        if not run['ready'].wait(max(0, run['end'] - time.monotonic())):
            raise EngineFailure('timeout')
        with run['lock']:
            self.valid(key, run_id, generation)
            name, arguments = params.get('name'), params.get('arguments', {})
            if name not in {t['name'] for t in run['tools']} or not isinstance(arguments, dict):
                run['failure'] = EngineFailure('tools_refused')
                raise run['failure']
            if run['count'] >= TOOL_CAP:
                run['failure'] = EngineFailure('tools_refused')
                raise run['failure']
            run['count'] += 1
            result = run['call'](name, arguments)
            self.valid(key, run_id, generation)
            if result.get('status') == 'stopped':
                run['failure'] = EngineFailure('tools_refused')
            return {'content': [{'type': 'text', 'text': json.dumps(result, ensure_ascii=True)}]}


def usage_numbers(value):
    """Keep the engine's usage numbers; never store money or raw engine text."""
    if isinstance(value, dict):
        return {k: usage_numbers(v) for k, v in value.items()
                if not any(s in k.lower() for s in ('cost', 'usd', 'credit')) and isinstance(v, (dict, list, int, float)) and not isinstance(v, bool)}
    if isinstance(value, list):
        return [usage_numbers(v) for v in value if isinstance(v, (dict, list, int, float)) and not isinstance(v, bool)]
    return value


def result_failure(event):
    if not isinstance(event, dict):
        return EngineFailure('provider_unavailable')
    info = event.get('rate_limit_info', {})
    if event.get('type') == 'rate_limit_event' and not isinstance(info, dict):
        return EngineFailure('provider_unavailable')
    if event.get('type') == 'rate_limit_event' and info.get('status') == 'rejected':
        return EngineFailure('allowance', info.get('resetsAt'))
    if event.get('type') != 'result':
        return None
    if event.get('permission_denials'):
        return EngineFailure('tools_refused')
    if event.get('is_error') is True or event.get('subtype') != 'success':
        text = ' '.join(str(event.get(k, '')) for k in ('result', 'errors', 'error')).lower()
        if event.get('api_error_status') in (401, 403) or any(s in text for s in ('not logged in', 'authentication', 'sign in', 'oauth token')):
            return EngineFailure('signed_out')
        if event.get('api_error_status') == 429 or any(s in text for s in ('usage limit', 'out of allowance', "you've hit your limit", 'rate limit')):
            return EngineFailure('allowance')
        return EngineFailure('provider_unavailable')
    return None


def run_claude(provider, keys, generation, choice, system, prompt, schema, tools, call, *, port, timeout=120, usage_sink=None):
    user_input = (json.dumps({'type': 'user', 'message': {'role': 'user', 'content': prompt}}, ensure_ascii=True) + '\n').encode()
    if len(user_input) > MAX_INPUT or len(system.encode('utf-8')) > MAX_INPUT:
        raise EngineFailure('input_too_long')
    started = time.monotonic()
    end = started + timeout
    key, run = keys.open(generation, end, tools, call)
    proc, final = None, None
    try:
        with tempfile.TemporaryDirectory(prefix='motet-engine-') as cwd:
            path = os.path.join(cwd, 'mcp.json')
            config = {'mcpServers': {'motet': {'command': sys.executable,
                      'args': [os.path.join(os.path.dirname(__file__), 'engine_mcp.py')],
                      'env': {'MOTET_RUN_KEY': key, 'MOTET_RUN_ID': run['id'], 'MOTET_ENGINE_GENERATION': str(generation),
                              'MOTET_ENGINE_PORT': str(port)}}}}
            import private_storage
            fd = private_storage.create_private_file(path)
            with os.fdopen(fd, 'w') as stream:
                json.dump(config, stream)
            system_path = os.path.join(cwd, 'system.txt')
            fd = private_storage.create_private_file(system_path)
            with os.fdopen(fd, 'w', encoding='utf-8') as stream:
                stream.write(system)
            argv = [provider.binary, '-p', '--setting-sources', '', '--strict-mcp-config', '--mcp-config', path,
                    '--tools', '', '--allowedTools', ','.join('mcp__motet__' + t['name'] for t in tools),
                    '--permission-prompts', 'none', '--no-session-persistence', '--disable-slash-commands', '--output-format', 'stream-json', '--verbose',
                    '--json-schema', json.dumps(schema), '--system-prompt-file', system_path,
                    '--input-format', 'stream-json', '--model', choice['model']]
            if choice['effort'] is not None:
                argv += ['--effort', choice['effort']]
            # Keep remaining flags below Windows' command-line limit and Linux's
            # per-argument limit, regardless of the current platform.
            if len(subprocess.list2cmdline(argv).encode('utf-16-le')) // 2 > MAX_COMMAND_UNITS:
                raise EngineFailure('input_too_long')
            try:
                keys.valid(key, run['id'], generation)
                proc = Process(argv, environment('claude', provider.folder), cwd, end, input_open=True)
                # EOF immediately follows the sole user frame.
                proc.write_input(user_input, close=True)
                roster = False
                def guard():
                    keys.valid(key, run['id'], generation)
                    if run['failure']:
                        raise run['failure']
                while True:
                    event = proc.receive(guard)
                    if event is None:
                        break
                    if event.get('type') == 'system' and event.get('subtype') == 'init':
                        expected = {'mcp__motet__' + t['name'] for t in tools}
                        # Claude adds this built-in to return a schema-bound answer.
                        optional = {'StructuredOutput'} if '--json-schema' in argv else set()
                        servers = event.get('mcp_servers')
                        if (roster or not isinstance(event.get('tools'), list)
                                or not all(isinstance(t, str) for t in event['tools'])
                                or set(event['tools']) - optional != expected
                                or not isinstance(servers, list) or len(servers) != 1
                                or not isinstance(servers[0], dict)
                                or servers[0].get('name') != 'motet' or servers[0].get('status') != 'connected'
                                or event.get('apiKeySource') != 'none'
                                or event.get('claude_code_version') != VERSIONS['claude']):
                            raise EngineFailure('tools_refused')
                        roster = True
                        run['ready'].set()
                    failure = result_failure(event)
                    if event.get('type') == 'result':
                        final = event
                    if failure:
                        raise failure
                    if event.get('type') == 'result':
                        break
                if not roster:
                    raise EngineFailure('tools_refused')
                if final is None:
                    raise EngineFailure('provider_unavailable')
                keys.valid(key, run['id'], generation)
                return final
            finally:
                retired = keys.revoke(key)
                if proc:
                    proc.close()
                # Kill first, then wait for any in-flight handler before the
                # caller may validate/publish its final evidence session.
                keys.reconcile(retired)
    finally:
        keys.close(key)
        if usage_sink:
            usage_sink(dict(engine='claude', model=choice['model'], effort=choice['effort'],
                            elapsed=time.monotonic() - started, tool_calls=run['count'],
                            usage=usage_numbers((final or {}).get('usage', {}))))
