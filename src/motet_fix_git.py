"""Controlled Git plumbing for the self-fix loop; never runs the fix's code.

Every repository operation uses a fresh allowlisted environment. The sole
owner-config read retrieves credential helpers; all other commands use empty
system/global configuration and fixed hook/fsmonitor/tag settings.
"""
import hashlib
import importlib.util
import json
import ntpath
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
import unicodedata
import urllib.parse

import private_storage as ps

_OID = re.compile(r'[0-9a-f]{40}\Z')
_REPORT = re.compile(r'[0-9a-f]{8}\Z')
_HELPER = re.compile(r'credential(?:\.[^\x00\r\n=]+)?\.helper\Z', re.I)
_SAFE_FIX_CORE = {
    'core.repositoryformatversion': frozenset(('0',)),
    'core.filemode': frozenset(('true', 'false')),
    'core.bare': frozenset(('false',)),
    'core.logallrefupdates': frozenset(('true',)),
    'core.ignorecase': frozenset(('true', 'false')),
    'core.precomposeunicode': frozenset(('true', 'false')),
    'core.symlinks': frozenset(('true', 'false')),
}
_DEVICES = frozenset(('con', 'prn', 'aux', 'nul') + tuple(prefix + digit for prefix in ('com', 'lpt')
                    for digit in '123456789\u00b9\u00b2\u00b3'))
# The release privacy scanner uses getpass; Windows needs USERNAME because it
# has no password database fallback. This is identity, not an access token.
_ENV_KEYS = frozenset(('PATH', 'HOME', 'USERPROFILE', 'USERNAME', 'HOMEDRIVE', 'HOMEPATH', 'SystemRoot',
                       'SYSTEMROOT', 'WINDIR', 'COMSPEC', 'ComSpec', 'PATHEXT', 'TMPDIR', 'TEMP',
                       'TMP', 'LANG', 'LC_ALL', 'LC_CTYPE', 'SSH_AUTH_SOCK'))
_MESSAGES = {
    'not_worktree': 'The code folder is not a Git work tree.',
    'no_origin': 'The code folder has no origin.',
    'no_dev': 'No dev branch at its origin.',
    'no_server': 'The code folder has no src/server.py.',
    'repository': "Motet could not read the repository.",
    'changed': "Motet's repository changed.",
    'base_moved': 'dev moved while Motet was checking it.',
    'privacy_list': 'The code folder private-name list could not be read safely.',
    'export': "The fix can't be shown to the reviewer.",
    'scan': "The fix didn't pass the privacy check.",
    'too_large': 'The fix is too large to review.',
    'fix_folder': 'The fix folder could not be verified.',
}


class GitError(ValueError):
    def __init__(self, code='repository', message=None):
        self.code = code if code in _MESSAGES else 'repository'
        super().__init__(message or _MESSAGES[self.code])


def _oid(value):
    if not isinstance(value, str) or not _OID.fullmatch(value):
        raise GitError()
    return value


def _private_folder(path):
    try:
        ps.make_private_folder(str(path))
    except FileExistsError:
        ps.check_private(str(path), directory=True)
    return Path(path)


def _blob_id(data):
    return hashlib.sha1(b'blob ' + str(len(data)).encode('ascii') + b'\0' + data).hexdigest()


class GitBackend:
    def __init__(self, state_folder, release_root, *, env=None, home=None, git='git',
                 runner=None, temp_root=None):
        self.state = Path(os.path.abspath(os.fspath(state_folder)))
        self.release_root = Path(release_root).resolve()
        self._inherited = dict(os.environ if env is None else env)
        if home is not None:
            self._inherited['HOME'] = os.fspath(home)
            self._inherited['USERPROFILE'] = os.fspath(home)
        # Resolve once while the caller is still in its trusted startup cwd.
        # A relative executable would otherwise be searched again in a fix cwd
        # (notably git.exe on Windows, or a PATH entry of '.' on POSIX).
        program = os.fspath(git)
        try:
            if not isinstance(program, str) or not program or '\0' in program:
                raise ValueError()
            path = next((value for key, value in self._inherited.items() if key.upper() == 'PATH'), os.defpath)
            selected = program if os.path.dirname(program) else shutil.which(program, path=path)
            if selected is None:
                raise ValueError()
            pinned = Path(os.path.abspath(selected)).resolve(strict=True)
            if not pinned.is_file() or not os.access(str(pinned), os.X_OK):
                raise ValueError()
            self.git = str(pinned)
        except (OSError, ValueError):
            raise GitError() from None
        self.runner = subprocess.run if runner is None else runner
        self.temp_root = Path(temp_root or tempfile.gettempdir()).resolve()
        self.repo = self.state / 'fix-repo.git'
        self.hooks = self.state / 'fix-empty-hooks'
        self.empty_config = self.state / 'fix-empty-config'
        self._privacy_module = None
        _private_folder(self.state)
        _private_folder(self.hooks)
        if any(self.hooks.iterdir()):
            raise GitError()
        if self.empty_config.exists() or self.empty_config.is_symlink():
            ps.check_private(str(self.empty_config), single_link=True)
            if self.empty_config.read_bytes():
                raise GitError()
        else:
            os.close(ps.create_private_file(str(self.empty_config)))
        if self.repo.exists() or self.repo.is_symlink():
            ps.check_private(str(self.repo), directory=True)
            if self._run(['rev-parse', '--is-bare-repository'], cwd=self.repo).stdout.strip() != b'true':
                raise GitError()
        else:
            _private_folder(self.repo)
            self._run(['init', '--bare', '--template=' + str(self.hooks), str(self.repo)], cwd=self.state)

    def environment(self, *, owner_config=False):
        env = {k: v for k, v in self._inherited.items() if k in _ENV_KEYS and not k.upper().startswith('GIT_')}
        env.update(GIT_NO_REPLACE_OBJECTS='1', GIT_CONFIG_NOSYSTEM='1', GIT_TERMINAL_PROMPT='0')
        if not owner_config:
            env['GIT_CONFIG_GLOBAL'] = str(self.empty_config)
        return env

    def _run(self, args, *, cwd=None, binding=None, timeout=120, check=True, owner_config=False, input=None):
        directory = Path(self.repo if cwd is None else cwd)
        if (directory.parent.resolve() == self.temp_root
                and re.fullmatch(r'motet-fix-[0-9a-f]{8}-[0-9a-f]{16}', directory.name)):
            self._validate_fix_config(directory)
        argv = [self.git, '--no-replace-objects', '-c', 'core.hooksPath=' + str(self.hooks),
                '-c', 'core.fsmonitor=false', '-c', 'push.followTags=false']
        if binding is not None:
            for key, value in self._helpers(binding):
                argv.extend(('-c', key + '=' + value))
        argv += list(args)
        try:
            result = self.runner(argv, cwd=str(self.repo if cwd is None else cwd),
                                 env=self.environment(owner_config=owner_config), input=input,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
        except (OSError, subprocess.SubprocessError):
            raise GitError() from None
        if check and result.returncode:
            raise GitError()
        return result

    @staticmethod
    def _helpers(binding):
        if not isinstance(binding, dict) or not isinstance(binding.get('helpers', []), list):
            raise GitError()
        result = []
        for pair in binding.get('helpers', []):
            if (not isinstance(pair, (tuple, list)) or len(pair) != 2 or not isinstance(pair[0], str)
                    or not _HELPER.fullmatch(pair[0]) or not isinstance(pair[1], str) or '\0' in pair[1]):
                raise GitError()
            result.append((pair[0], pair[1]))
        return result

    def _helper_values(self, url):
        generic = self._run(['config', '--global', '--null', '--get-all', 'credential.helper'],
                            cwd=self.state, owner_config=True, check=False)
        matching = (self._run(['config', '--global', '--null', '--get-urlmatch', 'credential.helper', url],
                              cwd=self.state, owner_config=True, check=False)
                    if '://' in url else subprocess.CompletedProcess([], 1, b'', b''))
        for result in (generic, matching):
            if result.returncode not in (0, 1):
                raise GitError()
        def values(result):
            if result.returncode:
                return []
            data = result.stdout
            if data and not data.endswith(b'\0'):
                raise GitError()
            try:
                return data[:-1].decode('utf-8').split('\0') if data else []
            except UnicodeError:
                raise GitError() from None
        base, specific = values(generic), values(matching)
        # URL-specific helpers follow generic helpers; a blank helper resets the
        # list, exactly as Git does. A generic fallback is not duplicated.
        values_ = base if specific == base else base + specific
        return [['credential.helper', value] for value in values_]

    @staticmethod
    def resolve_origin(folder, value):
        if not isinstance(value, str) or not value or any(c in value for c in '\0\r\n') or value.startswith('-'):
            raise GitError('no_origin')
        # Windows drive paths are local even when inspected on another host.
        if ntpath.isabs(value) and ntpath.splitdrive(value)[0]:
            return os.path.abspath(value) if os.name == 'nt' else value
        if re.match(r'^[^/]+::', value):
            raise GitError('no_origin')
        if '://' not in value and re.fullmatch(r'(?:[^/@:\s]+@)?[^/:\s]+:.+', value):
            return value
        try:
            parsed = urllib.parse.urlsplit(value)
        except ValueError:
            raise GitError('no_origin') from None
        if parsed.scheme:
            if parsed.scheme.lower() not in ('file', 'http', 'https', 'ssh', 'git'):
                raise GitError('no_origin')
            if parsed.password is not None:
                raise GitError('no_origin')
            if parsed.scheme == 'file' and parsed.netloc not in ('', 'localhost'):
                raise GitError('no_origin')
            return value
        if re.fullmatch(r'(?:[^/@:\s]+@)?[^/:\s]+:.+', value):
            return value
        return str((Path(folder) / value).resolve()) if not os.path.isabs(value) else str(Path(value).resolve())

    def bind(self, folder):
        folder = Path(folder).resolve()
        result = self._run(['rev-parse', '--is-inside-work-tree'], cwd=folder, check=False)
        if result.returncode or result.stdout.strip() != b'true':
            raise GitError('not_worktree')
        root = self._run(['rev-parse', '--show-toplevel'], cwd=folder).stdout.rstrip(b'\r\n')
        if os.path.normcase(os.path.realpath(os.fsdecode(root))) != os.path.normcase(str(folder)):
            raise GitError('not_worktree')
        result = self._run(['config', '--get', 'remote.origin.url'], cwd=folder, check=False)
        if result.returncode:
            raise GitError('no_origin')
        try:
            origin = result.stdout.decode('utf-8').rstrip('\r\n')
        except UnicodeError:
            raise GitError('no_origin') from None
        url = self.resolve_origin(folder, origin)
        return {'U': url, 'helpers': self._helper_values(url)}

    def validate_folder(self, folder):
        folder = str(Path(folder).resolve())
        binding = self.bind(folder)
        try:
            dev = self._ls_dev(binding)
        except GitError:
            raise GitError('no_dev') from None
        if dev is None:
            raise GitError('no_dev')
        if not (Path(folder) / 'src' / 'server.py').is_file():
            raise GitError('no_server')
        self.names(folder)
        return {'folder': folder, 'U': binding['U'], 'D': dev}

    def _ls_dev(self, binding):
        url = binding.get('U') if isinstance(binding, dict) else None
        if not isinstance(url, str) or not url or url.startswith('-') or any(c in url for c in '\0\r\n'):
            raise GitError()
        result = self._run(['ls-remote', '--refs', '--exit-code', url, 'refs/heads/dev'], binding=binding, check=False)
        if result.returncode == 2 and not result.stdout:
            return None
        if result.returncode:
            raise GitError()
        rows = result.stdout.decode('ascii', 'strict').splitlines()
        if len(rows) != 1:
            raise GitError()
        fields = rows[0].split()
        if len(fields) != 2 or fields[1] != 'refs/heads/dev':
            raise GitError()
        return _oid(fields[0])

    def base(self, binding):
        before = self._ls_dev(binding)
        if before is None:
            raise GitError('no_dev')
        self._run(['fetch', '--no-tags', '--no-recurse-submodules', binding['U'],
                   '+refs/heads/dev:refs/motet/dev'], binding=binding)
        fetched = self._run(['rev-parse', '--verify', 'refs/motet/dev^{commit}']).stdout.decode('ascii').strip()
        if fetched != before:
            raise GitError('base_moved')
        return _oid(fetched)

    def _temp(self, prefix):
        parent = self.temp_root
        for _ in range(100):
            path = parent / (prefix + secrets.token_hex(8))
            try:
                ps.make_private_folder(str(path))
                return path
            except FileExistsError:
                continue
        raise GitError('fix_folder')

    def make_fix(self, report_id, base):
        if not isinstance(report_id, str) or not _REPORT.fullmatch(report_id):
            raise GitError('fix_folder')
        _oid(base)
        folder = self._temp('motet-fix-' + report_id + '-')
        try:
            self._run(['init', '--template=' + str(self.hooks), str(folder)], cwd=self.state)
            self._run(['fetch', '--no-tags', '--no-recurse-submodules', str(self.repo),
                       base + ':refs/heads/fix/' + report_id], cwd=folder)
            self._run(['checkout', 'fix/' + report_id], cwd=folder)
            self.verify_fix(folder)
            return str(folder)
        except BaseException:
            self.discard_fix(folder)
            raise

    def _validate_fix_config(self, folder):
        # Read untrusted repository configuration as data from the neutral bare
        # copy. Running even a config query with cwd=fix would load its includes
        # and executable settings before they had been inspected.
        path = Path(folder) / '.git' / 'config'
        descriptor = None
        try:
            entry = os.lstat(path)
            if not stat.S_ISREG(entry.st_mode) or entry.st_nlink != 1:
                raise GitError('fix_folder')
            descriptor = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0))
            opened = os.fstat(descriptor)
            if not stat.S_ISREG(opened.st_mode) or not os.path.samestat(entry, opened):
                raise GitError('fix_folder')
            result = self._run(['config', '--no-includes', '--file', str(path), '--null', '--list'], cwd=self.repo)
            current = os.lstat(path)
            after = os.fstat(descriptor)
            stamp = lambda value: (value.st_size, value.st_mtime_ns, value.st_ctime_ns)
            # Windows can report different times through path and descriptor
            # queries. Compare every time/size field through the same held
            # descriptor, while still proving the name denotes that file.
            if (not stat.S_ISREG(current.st_mode) or current.st_nlink != 1 or after.st_nlink != 1
                    or not os.path.samestat(opened, current) or not os.path.samestat(opened, after)
                    or stamp(opened) != stamp(after)):
                raise GitError('fix_folder')
            seen = set()
            for record in result.stdout.split(b'\0'):
                if not record:
                    continue
                key, separator, value = record.partition(b'\n')
                if not separator:
                    raise GitError('fix_folder')
                key = key.decode('utf-8').lower()
                value = value.decode('utf-8')
                if key in seen:
                    raise GitError('fix_folder')
                seen.add(key)
                if key in _SAFE_FIX_CORE:
                    if value.lower() not in _SAFE_FIX_CORE[key]:
                        raise GitError('fix_folder')
                elif key in ('user.name', 'user.email'):
                    if not value or len(value) > 200 or any(ord(char) < 32 for char in value):
                        raise GitError('fix_folder')
                else:
                    raise GitError('fix_folder')
            if not {'core.repositoryformatversion', 'core.bare'} <= seen:
                raise GitError('fix_folder')
        except (OSError, UnicodeError):
            raise GitError('fix_folder') from None
        finally:
            if descriptor is not None:
                os.close(descriptor)

    def verify_fix(self, folder):
        folder = Path(folder)
        try:
            ps.check_private(str(folder), directory=True)
            git = folder / '.git'
            if not stat.S_ISDIR(os.lstat(git).st_mode):
                raise GitError('fix_folder')
            objects = git / 'objects'
            if not stat.S_ISDIR(os.lstat(objects).st_mode):
                raise GitError('fix_folder')
            if any((objects / 'info' / name).exists() or (objects / 'info' / name).is_symlink()
                   for name in ('alternates', 'http-alternates')):
                raise GitError('fix_folder')
            for parent, dirs, files in os.walk(objects, followlinks=False):
                for name in dirs:
                    if not stat.S_ISDIR(os.lstat(Path(parent) / name).st_mode):
                        raise GitError('fix_folder')
                for name in files:
                    info = os.lstat(Path(parent) / name)
                    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                        raise GitError('fix_folder')
            self._validate_fix_config(folder)
            remotes = self._run(['config', '--get-regexp', '^remote\\.'], cwd=folder, check=False)
            if remotes.returncode not in (0, 1) or remotes.stdout:
                raise GitError('fix_folder')
        except (OSError, ValueError):
            raise GitError('fix_folder') from None

    def place_base(self, folder, base):
        _oid(base)
        self.verify_fix(folder)
        self._run(['fetch', '--no-tags', '--no-recurse-submodules', str(self.repo),
                   '+' + base + ':refs/motet/base'], cwd=folder)
        current = self._run(['rev-parse', '--verify', 'refs/motet/base^{commit}'], cwd=folder).stdout.decode('ascii').strip()
        if current != base:
            raise GitError('fix_folder')

    def _parents(self, commit):
        row = self._run(['rev-list', '--parents', '-n', '1', _oid(commit)]).stdout.decode('ascii').strip().split()
        if not row or row[0] != commit or any(not _OID.fullmatch(value) for value in row):
            raise GitError()
        return row[1:]

    def take_in(self, folder, report_id, commit, binding):
        if not isinstance(report_id, str) or not _REPORT.fullmatch(report_id):
            raise GitError('fix_folder')
        _oid(commit)
        self.verify_fix(folder)
        ref = 'refs/motet/fixes/' + report_id
        self._run(['fetch', '--no-tags', '--no-recurse-submodules', str(Path(folder).resolve()),
                   '+refs/heads/fix/' + report_id + ':' + ref])
        fetched = self._run(['rev-parse', '--verify', ref + '^{commit}']).stdout.decode('ascii').strip()
        if fetched != commit:
            raise GitError('fix_folder')
        base = self.base(binding)
        parents = self._parents(commit)
        result = {'S': commit, 'D': base, 'parent_matches': parents == [base]}
        if not result['parent_matches']:
            return result
        diff = self._run(['diff-tree', '--no-commit-id', '-r', '-p', '--no-renames', '--no-ext-diff',
                          '--no-textconv', base, commit]).stdout
        if len(diff) > 200000:
            raise GitError('too_large')
        metadata = self._run(['log', '-1', '--format=%B%n%an <%ae>%n%cn <%ce>', commit]).stdout
        result.update(diff=diff.decode('utf-8', 'replace'), message=metadata.decode('utf-8', 'replace'))
        return result

    def _tree(self, commit):
        raw = self._run(['ls-tree', '-r', '-z', _oid(commit)]).stdout
        rows = []
        try:
            for record in raw.split(b'\0'):
                if not record:
                    continue
                meta, path = record.split(b'\t', 1)
                mode, kind, oid = meta.decode('ascii').split()
                rows.append({'path': path.decode('utf-8'), 'mode': mode, 'kind': kind, 'oid': oid})
        except (UnicodeError, ValueError):
            raise GitError('export') from None
        return rows

    @staticmethod
    def _validate_paths(rows, files_root):
        seen, entries = set(), []
        root = Path(files_root).resolve()
        for row in rows:
            name, mode, kind, oid = (row.get(key) for key in ('path', 'mode', 'kind', 'oid'))
            if (not isinstance(name, str) or not name or '\0' in name or '\\' in name
                    or name.startswith('/') or ntpath.splitdrive(name)[0]
                    or mode not in ('100644', '100755', '120000') or kind != 'blob'
                    or not isinstance(oid, str) or not _OID.fullmatch(oid)):
                raise GitError('export')
            parts = name.split('/')
            if any(part in ('', '.', '..') or any(c in '<>:"|?*' for c in part) or part[-1:] in (' ', '.')
                   or part.casefold() == '.git' or part.split('.', 1)[0].casefold() in _DEVICES
                   or any(ord(c) < 32 for c in part) for part in parts):
                raise GitError('export')
            key = unicodedata.normalize('NFC', name).casefold()
            if key in seen:
                raise GitError('export')
            seen.add(key)
            destination = (root / name).resolve()
            try:
                destination.relative_to(root)
            except ValueError:
                raise GitError('export') from None
            entries.append((row, destination))
        for key in seen:
            if any('/'.join(key.split('/')[:i]) in seen for i in range(1, len(key.split('/')))):
                raise GitError('export')
        return entries

    def export_review(self, commit):
        rows = self._tree(commit)
        root = self._temp('motet-review-')
        files = root / 'files'
        try:
            entries = self._validate_paths(rows, files)
            _private_folder(files)
            for row, destination in entries:
                current = files
                for part in Path(row['path']).parts[:-1]:
                    current = _private_folder(current / part)
                data = self._run(['cat-file', 'blob', row['oid']]).stdout
                if _blob_id(data) != row['oid']:
                    raise GitError('export')
                with os.fdopen(ps.create_private_file(str(destination)), 'wb') as stream:
                    stream.write(data)
            listing = '\n'.join(json.dumps(row, sort_keys=True, ensure_ascii=True) for row in rows) + '\n'
            with os.fdopen(ps.create_private_file(str(root / 'MOTET-TREE.txt')), 'w', encoding='utf-8') as stream:
                stream.write(listing)
            actual = []
            for parent, dirs, names in os.walk(files, followlinks=False):
                if any(not stat.S_ISDIR(os.lstat(Path(parent) / name).st_mode) for name in dirs):
                    raise GitError('export')
                for name in names:
                    path = Path(parent) / name
                    if not stat.S_ISREG(os.lstat(path).st_mode):
                        raise GitError('export')
                    actual.append(path.relative_to(files).as_posix())
            canonical = lambda name: unicodedata.normalize('NFC', name).casefold()
            if (len(actual) != len(rows) or len(set(map(canonical, actual))) != len(actual)
                    or sorted(map(canonical, actual)) != sorted(canonical(row['path']) for row in rows)):
                raise GitError('export')
            for row, path in entries:
                if _blob_id(path.read_bytes()) != row['oid']:
                    raise GitError('export')
            return str(root)
        except BaseException as error:
            self.discard_export(root)
            if isinstance(error, GitError) or not isinstance(error, Exception):
                raise
            raise GitError('export') from None

    def _privacy(self):
        if self._privacy_module is None:
            path = self.release_root / 'scripts' / 'check_privacy.py'
            spec = importlib.util.spec_from_file_location('_motet_fix_privacy', str(path))
            if spec is None or spec.loader is None:
                raise GitError('privacy_list')
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            self._privacy_module = module
        return self._privacy_module

    def names(self, folder):
        try:
            raw = self._run(['rev-parse', '--git-common-dir'], cwd=folder).stdout.rstrip(b'\r\n')
            common = Path(os.fsdecode(raw))
            if not common.is_absolute():
                common = Path(folder) / common
            path = common / 'motet-private-names'
            try:
                os.lstat(path)
            except FileNotFoundError:
                return []
            return self._privacy().load_private_names(str(path))
        except (OSError, ValueError, UnicodeError, subprocess.SubprocessError):
            raise GitError('privacy_list') from None

    def scan_review(self, base, commit, export, folder):
        _oid(base); _oid(commit)
        names = self.names(folder)
        path = self.state / ('fix-names-' + secrets.token_hex(8))
        try:
            with os.fdopen(ps.create_private_file(str(path)), 'w', encoding='utf-8') as stream:
                stream.write(''.join(name + '\n' for name in names))
            commands = (
                [sys.executable, str(self.release_root / 'scripts' / 'check_privacy.py'), '--range',
                 base + '..' + commit, '--repo', str(self.repo), '--names-file', str(path)],
                [sys.executable, str(self.release_root / 'scripts' / 'check_secrets.py'), '--root', str(export)],
            )
            for argv in commands:
                result = self.runner(argv, cwd=str(self.release_root), env=self.environment(), input=None,
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120)
                if result.returncode:
                    raise GitError('scan')
        except (OSError, subprocess.SubprocessError):
            raise GitError('scan') from None
        finally:
            try:
                path.unlink()
            except FileNotFoundError:
                pass

    def push(self, binding, base, commit):
        _oid(base); _oid(commit)
        if self._parents(commit) != [base]:
            raise GitError()
        try:
            if self._ls_dev(binding) != base:
                return 'moved'
            result = self._run(['push', '--porcelain', '--no-verify', '--no-follow-tags',
                                '--force-with-lease=refs/heads/dev:' + base, binding['U'],
                                commit + ':refs/heads/dev'], binding=binding, check=False, timeout=120)
        except GitError:
            return 'unknown'
        rows = [row for row in result.stdout.decode('utf-8', 'replace').splitlines()
                if '\t' in row and row.split('\t', 2)[1].endswith(':refs/heads/dev')]
        if len(rows) != 1:
            return 'unknown'
        flag, _ref, detail = rows[0].split('\t', 2)
        if flag in (' ', '=', '*', '+') and result.returncode == 0:
            return 'merged'
        if flag == '!':
            if any(text in detail.lower() for text in ('stale info', 'fetch first', 'non-fast-forward')):
                return 'moved'
            return 'rejected'
        return 'unknown'

    def landed(self, binding, commit):
        _oid(commit)
        try:
            tip = self.base(binding)
            if tip == commit:
                return True
            # Membership in the fetched endpoint's complete ancestry is proof;
            # an empty ancestry-path result alone would also fit unrelated trees.
            ancestors = self._run(['rev-list', tip]).stdout.decode('ascii').splitlines()
            return commit in ancestors
        except GitError:
            return None

    def _discard_temp(self, path, prefix):
        path = Path(path)
        if not path.is_absolute():
            raise GitError('fix_folder')
        if (path.parent.resolve() != self.temp_root or not re.fullmatch(prefix, path.name)
                or path.is_symlink()):
            raise GitError('fix_folder')
        if path.exists():
            if not path.is_dir():
                raise GitError('fix_folder')
            def writable_remove(operation, name, error):
                # Git object files may carry Windows' read-only attribute.
                # This callback acts only inside the verified temporary root;
                # links/reparse points never receive a chmod of their target.
                if operation not in (os.unlink, os.remove, os.rmdir):
                    raise error[1]
                info = os.lstat(name)
                if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0x400):
                    raise error[1]
                os.chmod(name, stat.S_IMODE(info.st_mode) | stat.S_IWRITE)
                operation(name)
            shutil.rmtree(path, onerror=writable_remove)

    def discard_export(self, path):
        self._discard_temp(path, r'motet-review-[0-9a-f]{16}')

    def discard_fix(self, path):
        self._discard_temp(path, r'motet-fix-[0-9a-f]{8}-[0-9a-f]{16}')
