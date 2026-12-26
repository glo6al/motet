"""Keep every Python import in this project independent of its host."""
import ast
import os
import tempfile
import importlib.machinery
from pathlib import Path
import sys
import sysconfig
import unittest
from unittest.mock import patch


PROJECT = Path(__file__).resolve().parents[1]
# Recognised standard-library names that can be absent from this interpreter.
_GUARDED_STDLIB = {
    '_android_support', '_apple_support', '_ast_unparse', '_colorize',
    '_frozen_importlib', '_frozen_importlib_external', '_gdbm', '_hmac',
    '_interpchannels', '_interpqueues', '_interpreters', '_ios_support',
    '_opcode_metadata', '_overlapped', '_py_warnings', '_pydatetime', '_pylong',
    '_pyrepl', '_remote_debugging', '_sha2', '_suggestions', '_sysconfig',
    '_tokenize', '_types', '_typing', '_wmi', '_zstd', 'annotationlib',
    'compression', 'idlelib', 'tomllib', 'select', 'unicodedata', 'pyexpat',
}
_TOP_LEVEL_IGNORED = {'build', 'dist', '.venv', 'venv', 'env'}


def standard_library_names():
    """Support Python 3.9 as well as hosts without every OS-specific module."""
    names = set(getattr(sys, 'stdlib_module_names', ()))
    names.update(sys.builtin_module_names)
    # 3.9 has no stdlib_module_names. Inspect only the standard library's own
    # directory (never sys.path or site-packages), without importing modules.
    for key in ('stdlib', 'platstdlib'):
        directory = Path(sysconfig.get_path(key))
        if directory.is_dir():
            for entry in directory.iterdir():
                if entry.suffix == '.py':
                    names.add(entry.stem)
                elif (entry / '__init__.py').is_file():
                    names.add(entry.name)
            for extension_dir in (directory / 'lib-dynload', directory / 'DLLs',
                                  Path(sys.base_prefix) / 'DLLs'):
                if extension_dir.is_dir():
                    for entry in extension_dir.iterdir():
                        for suffix in importlib.machinery.EXTENSION_SUFFIXES:
                            if entry.name.endswith(suffix):
                                names.add(entry.name[:-len(suffix)])
                                break
    # These standard-library modules exist only on particular platforms.
    names.update({'_winapi', 'fcntl', 'grp', 'msvcrt', 'nt', 'posix', 'pwd',
                  'resource', 'spwd', 'termios', 'winreg', 'winsound'})
    return names


def python_sources(project):
    for directory, folders, files in os.walk(project):
        at_root = Path(directory) == project
        folders[:] = [name for name in folders
                      if name != '__pycache__'
                      and not (Path(directory) == project / 'connector' and name == 'node_modules') and not name.endswith('.egg-info')
                      and not (at_root and (name in _TOP_LEVEL_IGNORED or
                               (Path(directory) / name / 'pyvenv.cfg').is_file()))]
        for name in files:
            if name.endswith('.py'):
                yield Path(directory) / name


def host_names(project=PROJECT):
    source = project.parent / 'src'
    if not source.is_dir():
        return set()
    return {path.stem if path.suffix == '.py' else path.name for path in source.iterdir()
            if path.suffix == '.py' or path.is_dir() and path.name != '__pycache__'}


def forbidden_imports(source, allowed, shadowed=None):
    tree = ast.parse(source)
    failures = []
    shadowed = host_names() if shadowed is None else shadowed
    denied = shadowed | {'antigravity', 'this'}
    guarded = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Try):
            caught = {part.id for handler in node.handlers if handler.type is not None
                      for part in ast.walk(handler.type) if isinstance(part, ast.Name)}
            if caught & {'ImportError', 'ModuleNotFoundError'}:
                guarded.update(id(part) for body in node.body for part in ast.walk(body))
        elif isinstance(node, ast.If):
            if any(isinstance(part, ast.Attribute) and isinstance(part.value, ast.Name)
                   and (part.value.id, part.attr) in {('sys', 'platform'), ('sys', 'version_info'), ('os', 'name')}
                   for part in ast.walk(node.test)):
                guarded.update(id(part) for body in node.body + node.orelse for part in ast.walk(body))
    importlib_aliases = {'importlib'}
    importer_aliases = {'__import__'}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == 'importlib':
                    importlib_aliases.add(alias.asname or alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module == 'importlib':
            importer_aliases.update(a.asname or a.name for a in node.names if a.name == 'import_module')
    for node in ast.walk(tree):
        modules = []
        if isinstance(node, ast.Import):
            modules = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                failures.append((node.lineno, '.' * node.level + (node.module or '')))
                continue
            modules = [node.module or '']
        elif isinstance(node, ast.Call):
            function = node.func
            dynamic = (isinstance(function, ast.Name) and function.id in importer_aliases or
                       isinstance(function, ast.Attribute) and function.attr == 'import_module' and
                       isinstance(function.value, ast.Name) and function.value.id in importlib_aliases)
            if dynamic:
                if not node.args or not isinstance(node.args[0], ast.Constant) or not isinstance(node.args[0].value, str):
                    failures.append((node.lineno, 'unresolved dynamic import'))
                    continue
                modules = [node.args[0].value]
        for module in modules:
            if module.startswith('.'):
                failures.append((node.lineno, module))
                continue
            top = module.split('.', 1)[0]
            if top in denied or (top not in allowed and not (top in _GUARDED_STDLIB and id(node) in guarded)):
                failures.append((node.lineno, module))
    return failures


class ImportFenceTests(unittest.TestCase):
    def test_every_python_file_imports_only_standard_library_or_duplum(self):
        allowed = standard_library_names() | {'duplum'}
        failures = []
        for path in sorted(python_sources(PROJECT)):
            failures.extend((str(path.relative_to(PROJECT)), line, module)
                            for line, module in forbidden_imports(path.read_text(encoding='utf-8'), allowed))
        self.assertEqual(failures, [])

    def test_nested_and_dynamic_host_imports_are_rejected(self):
        source = '''
def hidden():
    import server
    from officer_messaging import MessagingStore
    import importlib as loader
    loader.import_module("chat_directory")
    from importlib import import_module as load
    load("peer_bridge")
    __import__("another_host_module")
'''
        self.assertEqual([module for _, module in forbidden_imports(source, standard_library_names() | {'duplum'})],
                         ['server', 'officer_messaging', 'chat_directory', 'peer_bridge', 'another_host_module'])

    def test_relative_imports_cannot_escape_the_package_fence(self):
        # This slice requires package-qualified imports, including dynamic ones.
        source = '\n'.join([
            'def hidden():',
            '    from ....server import Handler',
            '    from . import local',
            '    import importlib',
            '    importlib.import_module("....server", "duplum")',
        ])
        self.assertEqual([module for _, module in forbidden_imports(source, standard_library_names() | {'duplum'})],
                         ['....server', '.', '....server'])

    def test_joke_modules_and_sibling_standard_library_shadow_are_rejected(self):
        allowed = standard_library_names() | {'duplum', 'tomllib'}
        self.assertEqual([name for _, name in forbidden_imports('import antigravity, this', allowed, set())],
                         ['antigravity', 'this'])
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp) / 'duplum'; project.mkdir()
            source = project.parent / 'src'; source.mkdir()
            (source / 'tomllib.py').write_text('', encoding='utf-8')
            (source / 'native_package').mkdir()
            denied = host_names(project)
            self.assertEqual([name for _, name in forbidden_imports('import tomllib, native_package', allowed, denied)],
                             ['tomllib', 'native_package'])
            self.assertEqual(forbidden_imports('import tomllib', allowed, set()), [])

    def test_guarded_new_and_platform_library_imports_are_allowed(self):
        allowed = {'sys', 'os'}
        source = "try:\n    import tomllib, pyexpat, annotationlib, compression\nexcept ImportError:\n    pass\nif sys.platform == 'win32':\n    import _wmi\nif sys.version_info >= (3, 14):\n    import _interpreters\n"
        self.assertEqual(forbidden_imports(source, allowed, set()), [])
        self.assertEqual([name for _, name in forbidden_imports('import tomllib, pyexpat', allowed, set())],
                         ['tomllib', 'pyexpat'])
        # A host collision wins even inside an optional-import guard.
        self.assertEqual([name for _, name in forbidden_imports(source, allowed, {'tomllib'})], ['tomllib'])

    def test_windows_extensions_are_found_in_prefix_dlls(self):
        with tempfile.TemporaryDirectory() as tmp:
            prefix = Path(tmp); library = prefix / 'Lib'; library.mkdir()
            extensions = prefix / 'DLLs'; extensions.mkdir()
            for name in ('select', 'unicodedata', 'pyexpat'):
                (extensions / (name + '.pyd')).write_bytes(b'fixture')
            with patch.object(sys, 'stdlib_module_names', (), create=True), \
                    patch.object(sys, 'base_prefix', str(prefix)), \
                    patch.object(sysconfig, 'get_path', return_value=str(library)), \
                    patch.object(importlib.machinery, 'EXTENSION_SUFFIXES', ['.pyd']):
                self.assertTrue({'select', 'unicodedata', 'pyexpat'} <= standard_library_names())

    def test_generated_and_environment_folders_are_not_scanned(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ('build', 'dist', 'env', '.venv', 'venv', 'sample.egg-info', 'custom-environment', 'connector/node_modules'):
                child = root / name; child.mkdir(parents=True, exist_ok=True)
                (child / 'not_project.py').write_text('import foreign', encoding='utf-8')
                if name == 'custom-environment':
                    (child / 'pyvenv.cfg').write_text('', encoding='utf-8')
            (root / 'real.py').write_text('', encoding='utf-8')
            self.assertEqual(list(python_sources(root)), [root / 'real.py'])

    def test_nested_generated_names_remain_project_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            package = root / 'src' / 'duplum'
            package.mkdir(parents=True)
            expected = set()
            for name in ('build', 'dist', 'env', 'venv', '.venv', 'custom-environment'):
                child = package / name; child.mkdir()
                source = child / 'worker.py'
                source.write_text('import server', encoding='utf-8')
                # A marker inside project source cannot hide a source folder.
                (child / 'pyvenv.cfg').write_text('', encoding='utf-8')
                expected.add(source)
            found = set(python_sources(root))
            self.assertEqual(found, expected)
            for source in found:
                self.assertEqual(forbidden_imports(source.read_text(encoding='utf-8'),
                                                  standard_library_names() | {'duplum'}),
                                 [(1, 'server')])

    def test_other_node_modules_folders_are_still_scanned(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            expected = set()
            for name in ('node_modules', 'src/duplum/node_modules', 'other/node_modules',
                         'connector/nested/node_modules', 'connector/node_modules'):
                folder = root / name
                folder.mkdir(parents=True)
                source = folder / 'worker.py'
                source.write_text('import server', encoding='utf-8')
                if name != 'connector/node_modules':
                    expected.add(source)
            self.assertEqual(set(python_sources(root)), expected)
            for source in expected:
                self.assertEqual(forbidden_imports(source.read_text(encoding='utf-8'),
                                                  standard_library_names() | {'duplum'}), [(1, 'server')])

    def test_runtime_has_no_motet_source_on_import_path(self):
        host_source = PROJECT.parent / 'src'
        self.assertNotIn(host_source.resolve(), {Path(item).resolve() for item in sys.path if item})


if __name__ == '__main__':
    unittest.main()
