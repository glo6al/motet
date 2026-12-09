"""Subscription engines. No model or effort vocabulary is compiled into Motet.

Catalog protocols use stdin; inference closes it after its input. Profiles are configured explicitly
and are only opened by the provider program, never inspected by Motet.
"""
from __future__ import annotations

import copy
from collections import deque
from contextlib import contextmanager, nullcontext
from datetime import datetime
import json
import logging
import math
import os
import queue
import re
import secrets
import signal
import shutil
import subprocess
import sys
import threading
import time
import uuid

LOG = logging.getLogger(__name__)
VERSIONS = {'claude': '2.1.323', 'codex': '0.167.0'}
SOURCES = ('claude', 'codex', 'api')
TOOL_CHECK_TTL = 6 * 60 * 60
TTL = 180
POLL_BACKOFF = 30
PROBE_WAIT = 2.0
TOOL_CAP = 24
MAX_EFFORT_LABEL = 200
MAX_EFFORT_VOCABULARY = 64
MAX_STREAM = 8 * 1024 * 1024
MAX_INPUT = 8 * 1024 * 1024
MAX_COMMAND_UNITS = 30000
MAX_DEVELOPER_ARG_BYTES = 100 * 1024  # Leave headroom below Linux's 128 KiB per-argument limit.
CLAUDE_FLAGS = ('--setting-sources', '--strict-mcp-config', '--tools', '--allowedTools',
                '--permission-prompts', '--no-session-persistence', '--json-schema', '--disable-slash-commands',
                '--input-format', '--system-prompt-file')
CODEX_FLAGS = ('--json', '--ephemeral', '--skip-git-repo-check', '--ignore-user-config',
               '--sandbox', '--model', '--config', '--output-schema')
# The help check only proves the -c settings parse. Live 0.167.0 probes
# confirmed that Codex honours them.
CODEX_CONFIG = ('features.shell_tool=false', 'features.unified_exec=false',
                'web_search="disabled"', 'features.apps=false', 'features.view_image=false',
                'features.sleep_tool=false', 'project_doc_max_bytes=0')
CODEX_CONFIG_ARGS = [arg for setting in CODEX_CONFIG for arg in ('-c', setting)]


class ProbeBusy(Exception):
    """An owner action could not obtain the probe slot within its deadline."""


class EngineFailure(Exception):
    def __init__(self, code, reset=None):
        self.code, self.reset = code, reset
        super().__init__(code)


class RunFailure(EngineFailure):
    """This answer failed; the provider remains available for the next question."""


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
        'instructions_too_long': "Motet's instructions are too long for this engine",
        'signed_out': 'Signed out of ' + name,
        'not_subscription': 'Not signed in with your subscription',
        'binary_missing': program + " isn't installed",
        'binary_version': program + ' needs updating',
        'provider_unavailable': name + " isn't answering",
        'timeout': 'Took too long',
        'unsafe_run': 'Unexpected engine tool',
        'binary_location': 'Unsupported program location',
        'tools_refused': "Motet's tools didn't load",
        'catalog_unreadable': "Motet couldn't read the model list",
        'windows': 'Not on Windows yet',
        'model_removed': '',
        'effort_vocabulary': 'Too many effort levels',
        'codex_tools_unchecked': 'Codex tools not checked',
        'run_folder_unavailable': 'Private run folder unavailable',
        'effort_unchecked': 'Motet could not check the effort level',
        'not_implemented': 'This engine is not available yet',
        'superseded': 'The model choice changed',
    }[code]


def word(value):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:/+\[\]-]{0,199}', value):
        raise ValueError('invalid catalog identifier')
    return value


MAX_ORDER_LEVELS = 256        # the merged order across every listed model, saved with the choice and checked on reload


def levels(values, limit=32):
    if not isinstance(values, list) or len(values) > limit:
        raise ValueError('invalid effort list')
    out = [word(v) for v in values]
    if len(set(out)) != len(out):
        raise ValueError('duplicate efforts')
    return out


def effort_label(level, label=None):
    # A label identical to its id carries no words of its own, so it is spelled like a bare id (the owner wants
    # "Extra High", not "xhigh"); this also respells labels saved before the spelling rule existed.
    if (isinstance(label, str) and label.strip() and label != level and len(label) <= MAX_EFFORT_LABEL
            and not re.search(r'[\x00-\x1f\x7f-\x9f]', label)):
        return label
    if not isinstance(level, str):
        return level
    # Parts with no letters (e.g. "123") have no words to spell and are shown as sent.
    words = []
    for part in re.split(r'[_\- ]+', level):
        if not part:
            continue
        if part[0] in 'xX' and len(part) >= 4 and part[1:].isalpha():
            words += ['Extra', part[1:].capitalize()]
        else:
            words.append(part.capitalize())
    return (' '.join(words) or level)[:MAX_EFFORT_LABEL].rstrip()


def model_row(model, name, effort, default=None, labels=None):
    if not isinstance(name, str) or not name.strip() or len(name) > 200 or any(ord(c) < 32 for c in name):
        raise ValueError('invalid display name')
    effort = levels(effort)
    if default is not None and default not in effort:
        raise ValueError('invalid default effort')
    labels = {} if labels is None else labels
    if not isinstance(labels, dict):
        raise ValueError('invalid effort labels')
    display = {level: effort_label(level, labels.get(level)) for level in effort}
    return dict(id=word(model), display_name=name, efforts=effort, effort_labels=display, default_effort=default)


def run_identity(model, name, effort, label=None):
    def quoted(value, fallback, limit):
        clean = ''.join(c if c.isprintable() else ' ' for c in value or fallback)
        return json.dumps(' '.join(clean.split())[:limit].rstrip() or fallback[:limit], ensure_ascii=False)

    name = quoted(name, model, 60)
    label = quoted(effort_label(effort, label), 'Automatic', 40)
    return f'\nYou are running on {name} at {label} effort.\n'


def choice_identity(choice):
    return run_identity(choice['model'], choice.get('display_name'), choice['effort'], choice.get('effort_label'))


def catalog_items(payload, field):
    if not isinstance(payload, dict) or not isinstance(payload.get(field), list):
        raise ValueError('invalid catalog')
    items = payload[field]
    if len(items) > 2000 or any(not isinstance(item, dict) for item in items):
        raise ValueError('invalid catalog items')
    return items


def parse_claude(payload):
    rows = {}
    for item in catalog_items(payload, 'models'):
        effort = item.get('supportedEffortLevels', []) if item.get('supportsEffort') is not False else []
        row = model_row(item['resolvedModel'], item['displayName'], effort)
        model = row['id']
        is_default = item.get('value') == 'default'
        if model not in rows or (rows[model][1] and not is_default):
            # Replacing a dict value preserves the provider's first position.
            rows[model] = row, is_default
    return [row for row, _ in rows.values()]


def parse_codex(payload):
    rows = []
    for item in catalog_items(payload, 'data'):
        if item.get('hidden') is not False:
            continue
        efforts = catalog_items(item, 'supportedReasoningEfforts')
        row = model_row(item['model'], item['displayName'],
                        [e['reasoningEffort'] for e in efforts], item.get('defaultReasoningEffort'),
                        {e['reasoningEffort']: e.get('displayName') or e.get('label') for e in efforts})
        row['is_default'] = item.get('isDefault') is True
        rows.append(row)
    return rows


def bounded_order(order, own):
    """The merged order when it fits what a reload accepts; otherwise the chosen model's own list."""
    return order if len(order) <= MAX_ORDER_LEVELS else list(own)


def effort_order(sequences):
    """Merge the provider's ordered lists, including the previous selection's list.

    A contradictory order cannot justify a silent effort change. No alphabetical
    or hard-coded ranking is used; unrelated levels cannot be compared.
    """
    edges, incoming = {}, {}
    for seq in sequences:
        for item in levels(seq, MAX_ORDER_LEVELS):
            if item not in edges:
                if len(edges) >= MAX_EFFORT_VOCABULARY:
                    raise EngineFailure('effort_vocabulary')
                edges[item], incoming[item] = {}, 0
        for before, after in zip(seq, seq[1:]):
            if after not in edges[before]:
                edges[before][after] = None
                incoming[after] += 1
    ready = deque(v for v in edges if not incoming[v])
    ordered = []
    while ready:
        value = ready.popleft()
        ordered.append(value)
        for child in edges[value]:
            incoming[child] -= 1
            if not incoming[child]:
                ready.append(child)
    if len(ordered) != len(edges):
        raise EngineFailure('effort_unchecked')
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


def effort_notice(row, selected, previous, previous_label):
    if previous is None or selected == previous:
        return ''
    label = row['effort_labels'].get(selected) or 'Automatic'
    old_label = effort_label(previous, None if previous_label == previous else previous_label)
    return f"Motet used {label} because {row['display_name']} doesn't offer {old_label}."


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


def bounded_json(raw):
    if len(raw) > MAX_STREAM:
        raise ValueError('oversized JSON')
    value = json.loads(raw)
    pending = [(value, 0)]
    while pending:
        item, depth = pending.pop()
        if isinstance(item, (dict, list)):
            if depth >= 64:
                raise ValueError('JSON nesting limit')
            children = item.values() if isinstance(item, dict) else item
            pending.extend((child, depth + 1) for child in children if isinstance(child, (dict, list)))
    return value


def spawn_process(argv, env, cwd, *, stdin, stderr):
    if os.name == 'nt':
        from claude_managed_windows import start_in_job
        proc, job = start_in_job(argv, cwd, env=env, stdin=stdin, stderr=stderr, bufsize=-1)
        proc._engine_job = job
        return proc
    proc = subprocess.Popen(argv, cwd=cwd, env=env, stdin=stdin,
                            stdout=subprocess.PIPE, stderr=stderr, start_new_session=True)
    proc._engine_pgid = proc.pid
    return proc


def process_exit_observed(pid):
    """Check exit without reaping, including stock macOS Python 3.9."""
    waitid = getattr(os, 'waitid', None)
    flags = os.WEXITED | os.WNOWAIT | os.WNOHANG
    if waitid is not None:
        return waitid(os.P_PID, pid, flags) is not None
    # Older macOS Python exposes the constants but not the libc wrapper.
    # A zeroed, aligned buffer exceeds Darwin siginfo_t; only si_signo (the
    # first int) is needed. WNOHANG leaves it zero when the child is running.
    import ctypes
    import errno
    libc_waitid = ctypes.CDLL(None, use_errno=True).waitid
    libc_waitid.argtypes = (ctypes.c_int, ctypes.c_uint, ctypes.c_void_p, ctypes.c_int)
    libc_waitid.restype = ctypes.c_int
    info = (ctypes.c_longlong * 128)()
    while libc_waitid(os.P_PID, pid, ctypes.byref(info), flags) != 0:
        code = ctypes.get_errno()
        if code != errno.EINTR:
            raise OSError(code, os.strerror(code))
    return ctypes.cast(info, ctypes.POINTER(ctypes.c_int))[0] != 0


def wait_process(proc, timeout):
    """Observe exit without collecting the POSIX leader, then kill its group.

    The unreaped child reserves the group ID until kill_process signals it.
    Never poll/wait before that signal: Popen.poll also reaps exited children.
    """
    if proc.returncode is not None:
        return proc.returncode
    if os.name == 'nt':
        return proc.wait(timeout=timeout)
    end = time.monotonic() + timeout
    while True:
        if process_exit_observed(proc.pid):
            kill_process(proc)
            return proc.returncode
        if time.monotonic() >= end:
            raise subprocess.TimeoutExpired(proc.args, timeout)
        time.sleep(.01)


def kill_process(proc):
    job = getattr(proc, '_engine_job', None)
    try:
        if job is not None:
            try:
                job.terminate()
            finally:
                job.close()
        elif os.name != 'nt':
            pgid = getattr(proc, '_engine_pgid', None)
            if pgid is not None and proc.returncode is None:
                # WNOWAIT proves this is still our child, even after exit.
                # ECHILD means somebody collected it: never signal a reused ID.
                process_exit_observed(proc.pid)
                os.killpg(pgid, signal.SIGKILL)
        elif proc.poll() is None:
            proc.kill()
    except OSError:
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
                    event = bounded_json(line)
                    if not isinstance(event, dict):
                        raise ValueError()
                    self._put(event)
                except (ValueError, UnicodeError, RecursionError):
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
                if os.name != 'nt' and self.proc.returncode is None and process_exit_observed(self.proc.pid):
                    kill_process(self.proc)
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


def short_command(argv, env, cwd, timeout=10):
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
    end, data, finished = time.monotonic() + timeout, [bytearray(), bytearray()], set()
    try:
        while len(finished) < 2:
            remaining = end - time.monotonic()
            if remaining <= 0:
                raise EngineFailure('timeout')
            try:
                index, chunk = chunks.get(timeout=min(.1, remaining))
            except queue.Empty:
                # Descendants can retain pipes after the leader exits. Release
                # those pipes before waiting for their reader EOFs.
                if os.name != 'nt' and proc.returncode is None and process_exit_observed(proc.pid):
                    kill_process(proc)
                continue
            if not chunk:
                finished.add(index)
                continue
            data[index].extend(chunk)
            if sum(map(len, data)) > MAX_STREAM:
                raise EngineFailure('provider_unavailable')
        try:
            code = wait_process(proc, timeout=max(.001, end - time.monotonic()))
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


@contextmanager
def private_run_folder(data_folder):
    """Exclusive, disposable directories beneath Motet's checked private data folder."""
    import private_storage
    cwd, created = None, False
    try:
        if not data_folder or not os.path.isabs(data_folder):
            raise EngineFailure('run_folder_unavailable')
        private_storage.check_private(data_folder, directory=True)
        root = os.path.join(data_folder, 'engine-runs')
        try:
            private_storage.make_private_folder(root)
        except FileExistsError:
            pass
        private_storage.check_private(root, directory=True)
        cwd = os.path.join(root, 'run-' + secrets.token_hex(16))
        private_storage.make_private_folder(cwd)
        created = True
        private_storage.check_private(cwd, directory=True)
    except OSError:
        if created:
            shutil.rmtree(cwd)
        raise EngineFailure('run_folder_unavailable') from None
    try:
        yield cwd
    finally:
        shutil.rmtree(cwd)


CODEX_TOP_TOOLS = frozenset({
    'functions.exec', 'functions.wait', 'functions.request_user_input',
    'functions.request_user_input_async', 'functions.send_message_to_user_async',
    'collaboration.followup_task', 'collaboration.interrupt_agent', 'collaboration.list_agents',
    'collaboration.send_message', 'collaboration.spawn_agent', 'collaboration.wait_agent',
})
CODEX_NESTED_TOOLS = frozenset({
    'apply_patch', 'list_mcp_resource_templates', 'list_mcp_resources',
    'read_mcp_resource', 'clock__curr_time',
})
CODEX_NESTED_SECTIONS = frozenset({'clock', 'motet'})


def codex_declared_tools(description):
    """The tool named by each `declare const tools: { ... };` block, read in full. Each block must hold exactly one
    member of the form `name(...)...`; any other shape, a second member or text after the block is refused."""
    if len(re.findall(r'declare\s+const\s+tools', description)) != len(re.findall(r'declare\s+const\s+tools\s*:\s*\{', description)):
        raise ValueError('unrecognised declaration')
    names = []
    for match in re.finditer(r'declare\s+const\s+tools\s*:\s*\{', description):
        depth, members, current, end, calls = 0, [], '', None, 0
        text = description[match.end():]
        index = 0
        while index < len(text):
            char = text[index]
            if text.startswith('//', index):
                newline = text.find('\n', index)
                index = len(text) if newline < 0 else newline
                continue
            if text.startswith('/*', index):
                close = text.find('*/', index + 2)
                if close < 0:
                    raise ValueError('unrecognised declaration')
                index = close + 2
                continue
            if char in '"\'`':
                raise ValueError('unrecognised declaration')
            if char in '{([<':
                if char == '(' and depth == 0:
                    calls += 1          # one parameter list per block: a second method on a new line is refused
                depth += 1
            elif char in '})]>':
                if depth == 0:
                    if char != '}':
                        raise ValueError('unrecognised declaration')
                    end = index
                    break
                depth -= 1
            elif char == ';' and depth == 0:
                members.append(current)
                current = ''
                index += 1
                continue
            if char == '=' and text.startswith('=>', index):
                raise ValueError('unrecognised declaration')
            current += char
            index += 1
        if end is None or not re.match(r'\s*;', text[end + 1:]):
            raise ValueError('unrecognised declaration')
        members = [member.strip() for member in members + [current] if member.strip()]
        member = re.fullmatch(r'([A-Za-z_][A-Za-z0-9_]*)\(.*', members[0], re.S) if len(members) == 1 and calls == 1 else None
        if not member:
            raise ValueError('unrecognised declaration')
        names.append(member.group(1))
    return names


def check_codex_roster(raw):
    payload = bounded_json(raw)
    if not isinstance(payload, list):
        raise ValueError('invalid tool roster')
    names = set()
    pending = []
    for item in payload:
        if not isinstance(item, dict):
            raise ValueError('invalid prompt item')
        if item.get('type') != 'additional_tools' and isinstance(item.get('tools'), list):
            raise ValueError('tools outside additional_tools')
        if item.get('type') == 'additional_tools':
            if not isinstance(item.get('tools'), list):
                raise ValueError('invalid tool list')
            pending.extend(('', tool) for tool in item['tools'])
    while pending:
        prefix, tool = pending.pop()
        if not isinstance(tool, dict) or not isinstance(tool.get('name'), str) or not tool['name']:
            raise ValueError('invalid tool')
        name = prefix + tool['name']
        if tool.get('type') == 'namespace':
            if not isinstance(tool.get('tools'), list):
                raise ValueError('invalid namespace')
            pending.extend((name + '.', child) for child in tool['tools'])
            continue
        if tool.get('type') not in ('function', 'custom'):
            raise ValueError('unknown tool shape')
        if name not in CODEX_TOP_TOOLS and not name.startswith('mcp__motet__'):
            raise ValueError('unexpected tool')
        names.add(name)
        if name == 'functions.exec':
            description = tool.get('description')
            if not isinstance(description, str):
                raise ValueError('missing nested roster')
            # Each nested tool is a level-3 heading naming it in backticks, followed by its declaration.
            # Level-2 headings only group tools (Codex 0.167.0 prints "## clock" above clock__curr_time);
            # any other heading, level or name is refused.
            nested = []
            for level, heading in re.findall(r'^[ \t]*(#{1,6})[ \t]+(.+?)[ \t]*$', description, re.MULTILINE):
                tool_heading = re.fullmatch(r'`([A-Za-z_][A-Za-z0-9_]*)`', heading)
                section = re.fullmatch(r'`?([A-Za-z_][A-Za-z0-9_]*)`?', heading)
                if level == '###' and tool_heading:
                    nested.append(tool_heading.group(1))
                elif level == '##' and section and section.group(1) in CODEX_NESTED_SECTIONS:
                    continue
                else:
                    raise ValueError('unrecognised nested heading')
            declarations = len(re.findall(r'^[ \t]*exec tool declaration:[ \t]*$', description, re.MULTILINE))
            # Every declared method must be one of the headed tools, whatever the headings look like.
            declared = codex_declared_tools(description)
            # Every call-shaped name in any code block must be a headed tool too (one method per block in 0.167.0),
            # so a second method hidden in a declaration is caught.
            called = re.findall(r'\b([A-Za-z_][A-Za-z0-9_]*)\s*\(', ''.join(re.findall(r'```[A-Za-z]*\n(.*?)```', description, re.S)))
            if (not nested or declarations != len(nested) or sorted(declared) != sorted(nested)
                    or sorted(called) != sorted(nested)
                    or any(n not in CODEX_NESTED_TOOLS and not n.startswith('mcp__motet__') for n in nested)):
                raise ValueError('unexpected nested tool')
    if not names:
        raise ValueError('empty tool roster')
    return names


class Provider:
    def __init__(self, source, binary, folder, *, data_folder=None):
        self.source, self.binary, self.folder = source, binary, folder
        self.data_folder = data_folder
        self.tool_checks = {}
        self.catalog_fingerprint = None
        self.tool_check_lock = threading.Lock()
        self.unsupported_flags = []

    def command(self):
        binary = shutil.which(self.binary)
        if not binary:
            raise EngineFailure('binary_missing')
        if os.name == 'nt':
            from claude_managed_windows import refused_location
            if refused_location(binary):
                raise EngineFailure('binary_location')
        return os.path.abspath(binary)

    def clear_tool_checks(self):
        with self.tool_check_lock:
            self.tool_checks.clear()

    def note_catalog(self, fingerprint):
        with self.tool_check_lock:
            if fingerprint != self.catalog_fingerprint:
                self.catalog_fingerprint = fingerprint
                self.tool_checks.clear()

    def check_codex_tools(self, model, settings):
        # debug prompt-input cannot take --ignore-user-config. It sees a
        # superset of the run's tools, which only makes this check stricter.
        settings = [*settings, 'approval_policy="never"', 'sandbox_mode="read-only"']
        binary = self.command()
        try:
            info = os.stat(binary)
            cache_key = (binary, info.st_size, info.st_mtime_ns, model, tuple(settings))
            with self.tool_check_lock:
                checked_at = self.tool_checks.get(cache_key)
                if checked_at is not None and 0 <= time.monotonic() - checked_at < TOOL_CHECK_TTL:
                    return binary
                with private_run_folder(self.data_folder) as cwd:
                    code, out, _ = short_command(
                        [binary, 'debug', 'prompt-input', '-c', 'model=' + toml_string(model),
                         *[arg for setting in settings for arg in ('-c', setting)], 'hi'],
                        environment('codex', self.folder), cwd, timeout=20)
                if code:
                    raise ValueError('tool check failed')
                check_codex_roster(out)
                self.tool_checks[cache_key] = time.monotonic()
                return binary
        except (OSError, ValueError, TypeError, RecursionError, EngineFailure, subprocess.TimeoutExpired):
            raise EngineFailure('codex_tools_unchecked') from None

    def check(self, launch=False):
        if self.source == 'codex' and os.name == 'nt':
            raise EngineFailure('windows')
        env = environment(self.source, self.folder)
        binary = self.command()
        with private_run_folder(self.data_folder) as cwd:
            try:
                code, out, _ = short_command([binary, '--version'], env, cwd)
            except FileNotFoundError:
                raise EngineFailure('binary_missing') from None
            if code or not re.search(r'(?<![\d.])' + re.escape(VERSIONS[self.source]) + r'(?![\d.])', out):
                raise EngineFailure('binary_version')
            args = ['auth', 'status'] if self.source == 'claude' else ['login', 'status']
            code, out, err = short_command([binary] + args, env, cwd)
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
                code, help_text, _ = short_command([binary, '--help'], env, cwd)
                # Help also documents the file variant as --system-prompt[-file].
                help_text = help_text.replace('--system-prompt[-file]', '--system-prompt --system-prompt-file')
                self.unsupported_flags = [f for f in CLAUDE_FLAGS if f not in help_text]
                if code or self.unsupported_flags:
                    # In particular, do not guess a replacement for the note's
                    # --permission-prompts none if this binary lacks it.
                    raise EngineFailure('tools_refused')
            elif self.source == 'codex' and launch:
                code, root_help, _ = short_command([binary, '--help'], env, cwd)
                exec_code, exec_help, _ = short_command([binary, 'exec', '--help'] + CODEX_CONFIG_ARGS, env, cwd)
                self.unsupported_flags = [f for f in CODEX_FLAGS if f not in exec_help]
                if '--ask-for-approval' not in root_help:
                    self.unsupported_flags.append('--ask-for-approval')
                if code or exec_code or self.unsupported_flags:
                    raise EngineFailure('tools_refused')

    def catalog(self):
        env = environment(self.source, self.folder)
        binary = self.command()
        with private_run_folder(self.data_folder) as cwd:
            if self.source == 'claude':
                argv = [binary, '-p', '--input-format', 'stream-json', '--output-format', 'stream-json', '--verbose',
                        '--setting-sources', '', '--strict-mcp-config', '--mcp-config', '{"mcpServers":{}}',
                        '--tools', '', '--no-session-persistence', '--disable-slash-commands']
            else:
                argv = [binary, 'app-server'] + CODEX_CONFIG_ARGS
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
                rpc(1, 'initialize', {'clientInfo': {'name': 'motet', 'version': '0.6.0'}, 'capabilities': {}})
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
    def __init__(self, providers, api_reader, clock=time.time, *, selection_context=None):
        self.providers, self.api_reader, self.clock = providers, api_reader, clock
        # The caller may serialize selection publication with its answer writer.
        # Entry and exit both run under self.lock; provider probes stay outside.
        self.selection_context = nullcontext if selection_context is None else selection_context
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
        self.pending_claim = None
        self.resuming_generation = None
        self.allowance_notices = {}
        self.completed_answer = None
        self.usage = []

    def claim_question(self, pending, generation):
        with self.lock:
            if self.generation != generation or self.pending_question is not pending or self.pending_claim is not None:
                return None
            pending.setdefault('request_id', str(uuid.uuid4()))
            self.pending_claim = (pending['request_id'], generation, secrets.token_hex(16))
            return self.pending_claim

    def owns_question(self, claim):
        with self.lock:
            return self.pending_claim == claim and (claim is None or claim[1] == self.generation)

    def set_question(self, pending, generation, claim=None, request_id=None):
        with self.lock:
            if generation != self.generation or not self.owns_question(claim):
                return False
            if pending is None and self.pending_question and self.pending_question.get('request_id') != request_id:
                return False
            self.pending_question = pending
            return True

    def release_question(self, claim):
        with self.lock:
            if self.pending_claim == claim:
                self.pending_claim = None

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
            if source != 'api':
                # A changed model list drops earlier tool checks; an unchanged refresh keeps them.
                self.providers[source].note_catalog(json.dumps(models, sort_keys=True, default=str))
            models = copy.deepcopy(models)
            for row in models:
                row.update(model_row(row['id'], row['display_name'], row['efforts'], row.get('default_effort'), row.get('effort_labels')))
            if len({r['id'] for r in models}) != len(models):
                raise ValueError('duplicate models')
            effort_order([r['efforts'] for r in models])
            return models
        except EngineFailure:
            raise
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
                selected = self.choice is not None and self.choice['source'] == source
                choice = copy.deepcopy(self.choice) if selected else None
            try:
                if source != 'api':
                    self._check_provider(source, launch=selected)
                models, failure = self._models(source), None
                if automatic and choice:
                    row = next((r for r in models if r['id'] == choice['model']), None)
                    if row is not None and checked_effort(row, choice['effort'], choice.get('effort_order', []), models) != choice['effort']:
                        raise EngineFailure('effort_unchecked')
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
                if selected:
                    self.launch_checked.add(source)
                if self.choice and self.choice['source'] == source:
                    row = next((r for r in models if r['id'] == self.choice['model']), None)
                    if row is None:
                        self.stop(source, EngineFailure('model_removed'))
                        return False
                self.stops.pop(source, None)
                self.revisions[source] += 1
                if automatic:
                    name = 'Claude' if source == 'claude' else 'ChatGPT'
                    self.allowance_notices[source] = "Your " + name + " allowance is back, so I've carried on."
                if selected:
                    self.phase = 'running'
                return True
        finally:
            self.probes[source].release()

    def startup(self):
        for source in SOURCES:
            if source == 'api' or source in self.providers:
                self.retry(source)
            else:
                self.stop(source, EngineFailure('signed_out'))

    def select(self, source, model, effort, save, *, intent='model'):
        if source not in SOURCES:
            raise ValueError('Unknown model source.')
        if intent not in ('model', 'effort'):
            raise ValueError('Unknown selection intent.')
        self.refresh(source, wait=True)
        self._acquire_probe(source, wait=True)
        try:
            with self.lock:
                generation, revision = self.generation, self.revisions[source]
                reading = dict(self.rows[source])
                previous = copy.deepcopy(self.choice) or {}
                previous_rows = self.rows[previous['source']]['models'] if previous else []
            row = next((r for r in reading['models'] if r['id'] == model), None)
            if reading['error'] or row is None:
                raise ValueError('Choose an available model.')
            if intent == 'effort':
                if effort not in row['efforts']:
                    raise ValueError('Choose an available effort.')
                selected, notice = effort, ''
            else:
                old = effort if effort is not None else previous.get('effort')
                selected = checked_effort(row, old, previous.get('effort_order', []), reading['models'])
                previous_label = previous.get('effort_label') if old == previous.get('effort') else None
                if old is not None and previous_label is None and previous:
                    previous_row = next((r for r in previous_rows if r['id'] == previous['model']), None)
                    if previous_row is not None:
                        previous_label = previous_row['effort_labels'].get(old)
                notice = effort_notice(row, selected, old, previous_label)
            if (source, model, selected) == (previous.get('source'), previous.get('model'), previous.get('effort')):
                notice = previous.get('notice', '')
            choice = dict(source=source, model=model, display_name=row['display_name'], effort=selected,
                          effort_label=row['effort_labels'].get(selected),
                          effort_order=bounded_order(effort_order([r['efforts'] for r in reading['models']]), row['efforts']),
                          notice=notice)
            with self.lock:
                if not self._current(source, generation, revision):
                    raise EngineFailure('superseded')
                with self.selection_context():
                    save(choice)
                    self.choice = choice
                    self.generation += 1
                self.pending_claim = None
                self.completed_answer = None
                self.allowance_notices.clear()
                self.phase = 'starting'
                self.launch_checked.discard(source)
                if self.stops.get(source, {}).get('reason_code') in ('model_removed', 'codex_tools_unchecked'):
                    self.stops.pop(source, None)
                if source in self.stops:
                    return copy.deepcopy(choice)
                generation, revision = self.generation, self.revisions[source]
            try:
                if source != 'api':
                    self._check_provider(source, launch=True)
                failure = None
            except EngineFailure as error:
                failure = error
            with self.lock:
                if self._current(source, generation, revision):
                    if failure:
                        self.stop(source, failure)
                    else:
                        self.checked.add(source)
                        self.launch_checked.add(source)
                        self.phase = 'running'
            return copy.deepcopy(choice)
        finally:
            self.probes[source].release()

    def _check_provider(self, source, *, launch):
        try:
            if launch:
                self.providers[source].check(launch=True)
            else:
                self.providers[source].check()
        except (OSError, ValueError, KeyError, TypeError):
            raise EngineFailure('provider_unavailable') from None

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
            launch_check = source in ('claude', 'codex') and source not in self.launch_checked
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
                    self._check_provider(source, launch=True)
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
            revision = self.revisions[source]
            models = reading['models']
        effort = checked_effort(row, choice['effort'], choice.get('effort_order', []), models)
        with self.lock:
            if not self._current(source, generation, revision):
                raise EngineFailure('superseded')
            if effort != choice['effort'] and source in self.allowance_notices:
                raise EngineFailure('effort_unchecked')
            if effort != choice['effort']:
                changed = dict(choice, display_name=row['display_name'], effort=effort,
                               effort_label=row['effort_labels'].get(effort),
                               notice=effort_notice(row, effort, choice['effort'], choice.get('effort_label')))
                with self.selection_context():
                    save(changed)
                    self.choice = choice = changed
            self.phase = 'running'
            return copy.deepcopy(dict(choice, display_name=row['display_name'],
                                      effort_label=row['effort_labels'].get(effort))), generation

    def view(self):
        with self.lock:
            phase = 'starting' if self.resuming_generation == self.generation else self.phase
            return dict(sources={s: dict(copy.deepcopy(self.rows[s]), **self.stops.get(s, dict(state=phase if self.choice and self.choice['source'] == s else 'running', reason_code=None, reason='')))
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
            if run['failure']:
                raise run['failure']
            name, arguments = params.get('name'), params.get('arguments', {})
            if name not in {t['name'] for t in run['tools']} or not isinstance(arguments, dict):
                run['failure'] = RunFailure('unsafe_run')
                raise run['failure']
            if run['count'] >= TOOL_CAP:
                run['failure'] = RunFailure('run_limit')
                raise run['failure']
            run['count'] += 1
            result = run['call'](name, arguments)
            self.valid(key, run_id, generation)
            if result.get('status') == 'stopped':
                run['failure'] = RunFailure('unsafe_run')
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


def codex_reset(value):
    """Accept epoch seconds or an explicit-zone ISO timestamp, never guessed prose."""
    numeric = reset_epoch(value)
    if numeric is not None:
        return numeric
    if isinstance(value, str) and len(value) <= 64:
        try:
            parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
            if parsed.tzinfo is not None:
                return reset_epoch(parsed.timestamp())
        except (ValueError, OverflowError, OSError):
            pass
    return None


def codex_failure(event):
    """Decode exec's error envelopes, including JSON inside error.message.

    The checked recordings establish the envelope, not the allowance payload.
    Allowance codes/phrases below are conservative compatibility matches; unknown
    errors remain provider_unavailable and never start an automatic retry clock.
    """
    if event.get('type') not in ('error', 'turn.failed'):
        return None
    pending, records, messages = [event], [], []
    for _ in range(8):
        if not pending:
            break
        item = pending.pop()
        if not isinstance(item, dict):
            continue
        records.append(item)
        for field in ('error', 'plan', 'plan_details'):
            if isinstance(item.get(field), dict):
                pending.append(item[field])
        message = item.get('message')
        if isinstance(message, str):
            try:
                decoded = json.loads(message)
            except (ValueError, RecursionError):
                decoded = None
            if isinstance(decoded, dict):
                pending.append(decoded)
            else:
                messages.append(message.lower())
    codes = {r.get(field) for r in records for field in ('code', 'type') if isinstance(r.get(field), str)}
    statuses = {r.get('status') for r in records if type(r.get('status')) is int}
    text = ' '.join(messages)
    if (codes & {'usage_limit_reached', 'rate_limit_exceeded'}
            or any(s in text for s in ('usage limit', 'rate limit', 'out of allowance', "you've hit your limit"))):
        reset = next((value for r in reversed(records) for field in ('resets_at', 'reset_at')
                      if (value := codex_reset(r.get(field))) is not None), None)
        if reset is None:
            reset = next((reset_epoch(time.time() + r['resets_in_seconds']) for r in reversed(records)
                          if type(r.get('resets_in_seconds')) in (int, float)
                          and math.isfinite(r['resets_in_seconds']) and r['resets_in_seconds'] >= 0), None)
        return EngineFailure('allowance', reset)
    if (codes & {'invalid_api_key', 'token_expired', 'authentication_error'} or 401 in statuses
            or any(s in text for s in ('not logged in', 'authentication', 'sign in', 'oauth token'))):
        return EngineFailure('signed_out')
    return EngineFailure('provider_unavailable')


def strict_schema(schema):
    """Require all object keys; optional keys use null as an absence sentinel."""
    out = copy.deepcopy(schema)
    def visit(node):
        if not isinstance(node, dict):
            return
        for child in node.get('properties', {}).values():
            visit(child)
        visit(node.get('items'))
        for key in ('anyOf', 'allOf', 'oneOf'):
            for child in node.get(key, []):
                visit(child)
        if node.get('type') == 'object':
            properties = node.setdefault('properties', {})
            required = node.get('required', [])
            for key, child in list(properties.items()):
                if key not in required:
                    properties[key] = {'anyOf': [child, {'type': 'null'}]}
            node['required'] = list(properties)
            node['additionalProperties'] = False
    visit(out)
    return out


def restore_answer(value, schema):
    """Remove only optional null sentinels; preserve required nulls and unknown keys.

    The existing registry remains responsible for validating the result.
    """
    if isinstance(value, dict):
        props, required = schema.get('properties', {}), schema.get('required', [])
        return {key: restore_answer(child, props.get(key, {})) for key, child in value.items()
                if not (key in props and key not in required and child is None)}
    if isinstance(value, list):
        return [restore_answer(child, schema.get('items', {})) for child in value]
    return value


def toml_string(value):
    # JSON's basic string escapes are TOML-compatible except \/ and surrogate
    # pairs. Emit Unicode directly, with DEL escaped as TOML requires.
    return json.dumps(value, ensure_ascii=False).replace(chr(127), r'\u007f')


def codex_data(prompt, context):
    # JSON escapes every angle bracket, so data cannot close these delimiters.
    payload = json.dumps({'context': context, 'conversation': prompt}, ensure_ascii=True)
    payload = payload.replace('<', r'\u003c').replace('>', r'\u003e')
    return ('Context and conversation data follow. Apply the developer rules.\n'
            '<motet_data>\n' + payload + '\n</motet_data>').encode('utf-8')


def developer_arg_size(system, identity=''):
    return len(('developer_instructions=' + toml_string(system + identity)).encode('utf-8')) + 1


def system_file_size(system, *, windows=None):
    if os.name == 'nt' if windows is None else windows:
        system = system.replace('\n', '\r\n')
    return len(system.encode('utf-8'))


def run_codex(provider, keys, generation, choice, system, prompt, schema, tools, call, *, port, timeout=120, usage_sink=None, context=None):
    if os.name == 'nt':
        raise EngineFailure('windows')
    developer_arg = 'developer_instructions=' + toml_string(system + choice_identity(choice))
    developer_arg_bytes = developer_arg_size(system, choice_identity(choice))  # Include the terminating NUL.
    if developer_arg_bytes > MAX_DEVELOPER_ARG_BYTES:
        LOG.warning("Motet's instructions are too long for this engine (Codex argument: %d bytes, limit: %d)",
                    developer_arg_bytes, MAX_DEVELOPER_ARG_BYTES)
        raise EngineFailure('instructions_too_long')
    user_input = codex_data(prompt, context)
    if len(user_input) > MAX_INPUT:
        raise EngineFailure('input_too_long')
    binary = provider.command()
    started = time.monotonic()
    end = started + timeout
    key, run = keys.open(generation, end, tools, call)
    proc, usage, succeeded = None, {}, False
    try:
        with private_run_folder(provider.data_folder) as cwd:
            import private_storage
            config_path = os.path.join(cwd, 'mcp.json')
            config = {'MOTET_RUN_KEY': key, 'MOTET_RUN_ID': run['id'], 'MOTET_ENGINE_GENERATION': str(generation),
                      'MOTET_ENGINE_PORT': str(port)}
            schema_path = os.path.join(cwd, 'answer-schema.json')
            for path, value in ((config_path, config), (schema_path, strict_schema(schema))):
                fd = private_storage.create_private_file(path)
                with os.fdopen(fd, 'w', encoding='utf-8') as stream:
                    json.dump(value, stream)
            settings = ['approval_policy="never"', developer_arg, *CODEX_CONFIG]
            if choice['effort'] is not None:
                settings.append('model_reasoning_effort=' + json.dumps(choice['effort']))
            binary = provider.check_codex_tools(choice['model'], settings)
            argv = [binary, '-a', 'never', 'exec', '--json', '--ephemeral', '--skip-git-repo-check',
                    '--ignore-user-config', '-s', 'read-only', '-m', choice['model'], '--output-schema', schema_path,
                    '-c', 'approval_policy="never"',
                    '-c', developer_arg,
                    *CODEX_CONFIG_ARGS,
                    '-c', 'mcp_servers.motet.command=' + toml_string(sys.executable),
                    '-c', 'mcp_servers.motet.args=' + toml_string([os.path.join(os.path.dirname(__file__), 'engine_mcp.py'), config_path]),
                    '-c', 'mcp_servers.motet.default_tools_approval_mode="approve"']
            if choice['effort'] is not None:
                argv += ['-c', 'model_reasoning_effort=' + json.dumps(choice['effort'])]
            argv.append('-')
            try:
                keys.valid(key, run['id'], generation)
                # The preflight checked the offered tools. exec emits no roster
                # event; keep the stream guard as a second line of defence.
                run['ready'].set()
                proc = Process(argv, environment('codex', provider.folder), cwd, end, input_open=True)
                proc.write_input(user_input, close=True)
                final_text, completed, warning_failure = None, False, None
                expected = {t['name'] for t in tools}
                def guard():
                    keys.valid(key, run['id'], generation)
                    if run['failure']:
                        raise run['failure']
                while True:
                    event = proc.receive(guard)
                    if event is None:
                        break
                    kind = event.get('type')
                    if kind == 'error':
                        warning_failure = codex_failure(event)
                        LOG.warning('Codex warning event (%s)', warning_failure.code)
                        continue
                    if kind == 'turn.failed':
                        raise codex_failure(event)
                    if kind in ('item.started', 'item.updated', 'item.completed'):
                        item = event.get('item')
                        if not isinstance(item, dict):
                            raise RunFailure('unsafe_run')
                        item_type = item.get('type')
                        if item_type == 'error':
                            warning_failure = codex_failure(dict(item, type='error'))
                            LOG.warning('Codex warning item (%s)', warning_failure.code)
                            continue
                        if item_type == 'mcp_tool_call':
                            if item.get('server') != 'motet':
                                raise EngineFailure('unsafe_run')
                            if (completed or not isinstance(item.get('tool'), str)
                                    or item['tool'] not in expected
                                    or item.get('error') is not None or item.get('status') == 'failed'):
                                raise RunFailure('unsafe_run')
                        elif item_type in ('command_execution', 'file_change', 'web_search', 'collab_tool_call'):
                            # Helper agents cannot be switched off in Codex 0.167.0 and its own rules say not to
                            # start them unasked, so one appearing stops the engine like a command would.
                            raise EngineFailure('unsafe_run')
                        elif item_type not in ('agent_message', 'reasoning'):
                            # Harmless unknown items end only this answer.
                            raise RunFailure('unsafe_run')
                        if completed:
                            raise EngineFailure('provider_unavailable')
                        if kind == 'item.completed' and item_type == 'agent_message':
                            final_text = item.get('text')
                    elif kind == 'turn.completed':
                        if completed or not isinstance(event.get('usage', {}), dict):
                            raise EngineFailure('provider_unavailable')
                        usage = usage_numbers(event.get('usage', {}))
                        completed = True
                    elif kind not in ('thread.started', 'turn.started') or completed:
                        raise RunFailure('unsafe_run')
                if not completed or not isinstance(final_text, str):
                    raise warning_failure or EngineFailure('provider_unavailable')
                try:
                    code = wait_process(proc.proc, timeout=max(.001, end - time.monotonic()))
                except subprocess.TimeoutExpired:
                    raise EngineFailure('timeout') from None
                guard()
                if code:
                    raise warning_failure or EngineFailure('provider_unavailable')
                final = {'result': final_text, 'usage': usage}
                try:
                    structured = bounded_json(final_text)
                    if isinstance(structured, dict):
                        final['structured_output'] = restore_answer(structured, schema)
                except RecursionError:
                    raise RunFailure('broken_answer') from None
                except ValueError:
                    if final_text.lstrip().startswith(('{', '[')):
                        raise RunFailure('broken_answer') from None
                succeeded = True
                return final
            finally:
                retired = keys.revoke(key)
                if proc:
                    proc.close()
                keys.reconcile(retired)
                # A handler may have failed after the final stream guard but
                # before revocation. Reconcile joins it before trusting success.
                if succeeded and run['failure']:
                    raise run['failure']
    finally:
        keys.close(key)
        if usage_sink:
            usage_sink(dict(engine='codex', model=choice['model'], effort=choice['effort'],
                            elapsed=time.monotonic() - started, tool_calls=run['count'], usage=usage))


def run_claude(provider, keys, generation, choice, system, prompt, schema, tools, call, *, port, timeout=120, usage_sink=None):
    system += choice_identity(choice)
    user_input = (json.dumps({'type': 'user', 'message': {'role': 'user', 'content': prompt}}, ensure_ascii=True) + '\n').encode()
    if len(user_input) > MAX_INPUT or system_file_size(system) > MAX_INPUT:
        raise EngineFailure('input_too_long')
    binary = provider.command()
    started = time.monotonic()
    end = started + timeout
    key, run = keys.open(generation, end, tools, call)
    proc, final, succeeded = None, None, False
    try:
        with private_run_folder(provider.data_folder) as cwd:
            path = os.path.join(cwd, 'mcp.json')
            import private_storage
            key_path = os.path.join(cwd, 'run-key.json')
            fd = private_storage.create_private_file(key_path)
            with os.fdopen(fd, 'w', encoding='utf-8') as stream:
                json.dump({'MOTET_RUN_KEY': key, 'MOTET_RUN_ID': run['id'],
                           'MOTET_ENGINE_GENERATION': str(generation), 'MOTET_ENGINE_PORT': str(port)}, stream)
            config = {'mcpServers': {'motet': {'command': sys.executable,
                      'args': [os.path.join(os.path.dirname(__file__), 'engine_mcp.py'), key_path]}}}
            fd = private_storage.create_private_file(path)
            with os.fdopen(fd, 'w') as stream:
                json.dump(config, stream)
            system_path = os.path.join(cwd, 'system.txt')
            fd = private_storage.create_private_file(system_path)
            with os.fdopen(fd, 'w', encoding='utf-8') as stream:
                stream.write(system)
            argv = [binary, '-p', '--setting-sources', '', '--strict-mcp-config', '--mcp-config', path,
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
                succeeded = True
                return final
            finally:
                retired = keys.revoke(key)
                if proc:
                    proc.close()
                # Kill first, then wait for any in-flight handler before the
                # caller may validate/publish its final evidence session.
                keys.reconcile(retired)
                if succeeded and run['failure']:
                    raise run['failure']
    finally:
        keys.close(key)
        if usage_sink:
            usage_sink(dict(engine='claude', model=choice['model'], effort=choice['effort'],
                            elapsed=time.monotonic() - started, tool_calls=run['count'],
                            usage=usage_numbers((final or {}).get('usage', {}))))
