"""Fictional, in-memory F1 failures; no provider or running app is involved."""
import json
from pathlib import Path
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
import motet_faults as faults


class FaultCaptureTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve() / 'src'
        self.root.mkdir()
        self.saved = []
        self.capture = faults.Capture(self.saved.append, source_root=self.root)

    def failure(self, *, name='handler.py', line=1, exception=ValueError,
                message='A fictional failure.', source=None):
        source = source or ('\n' * (line - 1) +
                            'def fail():\n    raise exception(message)\nfail()\n')
        namespace = {'exception': exception, 'message': message}
        try:
            exec(compile(source, str(self.root / name), 'exec'), namespace)
        except BaseException:
            return sys.exc_info()
        self.fail('Fixture did not fail')

    def test_route_and_thread_capture_only_structured_fields(self):
        info = self.failure(source='def inner():\n    raise exception(message)\n'
                           'def outer():\n    inner()\nouter()\n')
        self.capture.set_request('POST', '/officer/self/proposal')
        self.capture.record_request(info)
        report = self.saved[0]
        self.assertEqual(set(report), {'exception', 'frames', 'outside_frames',
                                       'label', 'fingerprint'})
        self.assertEqual(report['exception'], 'ValueError')
        self.assertEqual(report['label'], 'POST /officer/self/proposal')
        self.assertEqual([f['function'] for f in report['frames']],
                         ['<module>', 'outer', 'inner'])
        self.assertTrue(report['outside_frames'])
        for frame in report['frames']:
            self.assertEqual(set(frame), {'file', 'function', 'line'})
            self.assertEqual(frame['file'], 'src/handler.py')
            self.assertIsInstance(frame['line'], int)
        # A hook must not even inspect these potentially private attributes.
        class HookArgs:
            exc_type = info[0]
            exc_traceback = info[2]
            @property
            def exc_value(self): raise AssertionError('Do not read the message')
            @property
            def thread(self): raise AssertionError('Do not read the thread')
        self.capture.record_thread(HookArgs())
        self.assertEqual(self.saved[1]['label'], 'background thread')

    def test_messages_values_request_paths_and_thread_names_are_absent(self):
        private = '/home/' + 'fixture-owner/private.txt'
        email = 'fictional-owner' + '@example.invalid'
        key = 'sk-' + 'test-only-key-shape-012345678901234567890'
        message = ' '.join((private, email, key))
        info = self.failure(message=message)
        self.capture.set_request('GET', '/api/new-chat/folders/' + 'sentinel-project-slug')
        self.capture.record_request(info)
        self.capture.record_thread(SimpleNamespace(exc_type=info[0],
            exc_value=info[1], exc_traceback=info[2],
            thread=SimpleNamespace(name='sentinel-thread-name')))
        serialized = json.dumps(self.saved)
        for forbidden in (private, email, key, message, 'sentinel-project-slug',
                          'sentinel-thread-name', str(self.root), self.temp.name):
            self.assertNotIn(forbidden, serialized)
        self.assertEqual(self.saved[0]['label'], 'GET other')

    def test_fingerprint_ignores_lines_but_binds_class_file_function_and_label(self):
        self.capture.set_request('POST', '/officer/self/proposal')
        for info in (self.failure(line=1), self.failure(line=8)):
            self.capture.record_request(info)
        first, second = self.saved
        self.assertEqual(first['fingerprint'], second['fingerprint'])
        self.assertNotEqual(first['frames'], second['frames'])
        for info, label in ((self.failure(exception=RuntimeError), first['label']),
                            (self.failure(name='worker.py'), first['label']),
                            (self.failure(source='raise exception(message)\n'), first['label']),
                            (self.failure(), 'background thread')):
            other = faults.build_fault(info[0], info[2], label, source_root=self.root)
            self.assertNotEqual(first['fingerprint'], other['fingerprint'])

    def test_disconnects_interrupts_and_their_subclasses_are_excluded(self):
        class Disconnect(BrokenPipeError): pass
        self.capture.set_request('GET', '/not-an-app-route')
        for kind in (BrokenPipeError, ConnectionResetError, ConnectionAbortedError,
                     KeyboardInterrupt, SystemExit, Disconnect):
            with self.subTest(kind=kind):
                self.capture.record_request(self.failure(exception=kind))
        self.assertEqual(self.saved, [])

    def test_only_this_src_tree_is_included_and_no_own_frame_is_not_a_report(self):
        info = self.failure(name='../outside.py')
        self.assertIsNone(faults.build_fault(info[0], info[2], 'GET other',
                                          source_root=self.root))
        info = self.failure(name='../src-neighbor/handler.py')
        self.assertIsNone(faults.build_fault(info[0], info[2], 'GET other',
                                          source_root=self.root))
        info = self.failure()
        inner_only = info[2].tb_next
        report = faults.build_fault(info[0], inner_only, 'GET other', source_root=self.root)
        self.assertFalse(report['outside_frames'])

    def test_fault_inside_extracted_module_keeps_its_real_frame(self):
        import continued_chats
        try:
            continued_chats.file_stamp(object())
        except AttributeError:
            info = sys.exc_info()
        report = faults.build_fault(info[0], info[2], 'GET other')
        self.assertEqual(report['frames'][-1]['file'], 'duplum/src/duplum/continued_chats.py')
        self.assertEqual(report['frames'][-1]['function'], 'file_stamp')
        self.assertNotIn(str(ROOT), json.dumps(report))

    def test_duplum_frames_are_relative_and_neighbor_or_link_frames_are_excluded(self):
        package = self.root.parent / 'duplum' / 'src' / 'duplum'
        package.mkdir(parents=True)
        def raised(filename):
            try:
                exec(compile('raise RuntimeError("fictional")', str(filename), 'exec'))
            except RuntimeError:
                return sys.exc_info()
        info = raised(package / 'worker.py')
        report = faults.build_fault(info[0], info[2], 'GET other', source_root=self.root)
        self.assertEqual(report['frames'][-1]['file'], 'duplum/src/duplum/worker.py')
        self.assertNotIn(str(self.root.parent), json.dumps(report))
        info = raised(self.root.parent / 'duplum' / 'src-neighbor' / 'worker.py')
        self.assertIsNone(faults.build_fault(info[0], info[2], 'GET other', source_root=self.root))
        outside = self.root.parent / 'external.py'
        outside.write_text('raise RuntimeError()', encoding='utf-8')
        try:
            (package / 'link.py').symlink_to(outside)
        except (OSError, NotImplementedError):
            self.skipTest('Symbolic links are unavailable')
        info = raised(package / 'link.py')
        self.assertIsNone(faults.build_fault(info[0], info[2], 'GET other', source_root=self.root))

    def test_symlink_outside_src_is_not_an_own_frame(self):
        outside = self.root.parent / 'external.py'
        outside.write_text('raise RuntimeError()\n', encoding='utf-8')
        try:
            (self.root / 'link.py').symlink_to(outside)
        except (OSError, NotImplementedError):
            self.skipTest('Symbolic links are unavailable')
        info = self.failure(name='link.py')
        self.assertIsNone(faults.build_fault(info[0], info[2], 'GET other',
                                          source_root=self.root))

    def test_unrecognized_labels_are_not_retained(self):
        info = self.failure()
        self.assertIsNone(faults.build_fault(info[0], info[2],
                          'GET /private-sentinel', source_root=self.root))

    def test_request_labels_are_thread_local_and_clearable(self):
        self.capture.set_request('POST', '/officer/self/proposal')
        def worker():
            self.capture.set_request('GET', '/not-an-app-route')
            self.capture.record_request(self.failure())
        thread = threading.Thread(target=worker, name='sentinel-thread-name')
        thread.start()
        thread.join(5)
        self.assertFalse(thread.is_alive())
        self.capture.record_request(self.failure())
        self.assertEqual([f['label'] for f in self.saved],
                         ['GET other', 'POST /officer/self/proposal'])
        self.capture.clear_request()
        self.capture.record_request(self.failure())
        self.assertEqual(len(self.saved), 2)

    def test_recording_failures_never_escape_or_reenter(self):
        info = self.failure()
        calls = []
        def broken(fault):
            calls.append(fault)
            self.capture.record_request(info)
            raise RuntimeError('Private recording failure')
        self.capture.record = broken
        self.capture.set_request('GET', '/not-an-app-route')
        self.capture.record_request(info)
        self.assertEqual(len(calls), 1)
        self.capture.record = self.saved.append
        self.capture.record_request(info)
        self.assertEqual(len(self.saved), 1)

    def test_default_capture_is_disabled(self):
        capture = faults.Capture(source_root=self.root)
        capture.set_request('GET', '/not-an-app-route')
        self.assertIsNone(capture.record_request(self.failure()))


if __name__ == '__main__':
    unittest.main()
