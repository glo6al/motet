"""Keep every Python import in this project independent of its host."""
import ast
import importlib.machinery
from pathlib import Path
import sys
import sysconfig
import unittest


PROJECT = Path(__file__).resolve().parents[1]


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
            for extension_dir in (directory / 'lib-dynload', directory / 'DLLs'):
                if extension_dir.is_dir():
                    for entry in extension_dir.iterdir():
                        for suffix in importlib.machinery.EXTENSION_SUFFIXES:
                            if entry.name.endswith(suffix):
                                names.add(entry.name[:-len(suffix)])
    # These standard-library modules exist only on particular platforms.
    names.update({'_winapi', 'fcntl', 'grp', 'msvcrt', 'nt', 'posix', 'pwd',
                  'resource', 'spwd', 'termios', 'winreg', 'winsound'})
    return names


def forbidden_imports(source, allowed):
    tree = ast.parse(source)
    failures = []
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
            if module.split('.', 1)[0] not in allowed:
                failures.append((node.lineno, module))
    return failures


class ImportFenceTests(unittest.TestCase):
    def test_every_python_file_imports_only_standard_library_or_duplum(self):
        allowed = standard_library_names() | {'duplum'}
        failures = []
        for path in sorted(PROJECT.rglob('*.py')):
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

    def test_runtime_has_no_motet_source_on_import_path(self):
        host_source = PROJECT.parent / 'src'
        self.assertNotIn(host_source.resolve(), {Path(item).resolve() for item in sys.path if item})


if __name__ == '__main__':
    unittest.main()
