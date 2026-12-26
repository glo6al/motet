"""Start-up port uncertainty never releases a proof to start."""
import errno
import os
from pathlib import Path
import socket
import tempfile
import unittest
from unittest.mock import patch

from duplum import alone, private_storage
from duplum.cli import serve


class HostPortTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.host = Path(temporary.name).resolve() / 'host-state'
        private_storage.make_private_folder(str(self.host))
        self.lock = self.host / alone.LOCK_FILE
        fd = private_storage.open_private_rw(str(self.lock), True)
        os.close(fd)

    def assert_lock_free(self):
        fd = private_storage.open_private_rw(str(self.lock))
        try:
            self.assertTrue(private_storage.try_lock(fd))
        finally:
            private_storage.close_lock(fd)
        self.assertEqual(self.lock.read_bytes(), b'')

    def test_host_port_timeout_has_a_distinct_refusal_and_releases_the_lock(self):
        reason = ('Nothing was started: the stated host port timed out, so Duplum could not confirm '
                  'that nothing is listening.')
        with patch.object(serve.socket, 'create_connection', side_effect=TimeoutError('Fictional slow host port.')) as connect, \
                patch.object(serve.time, 'sleep', side_effect=AssertionError('The timeout fixture must not sleep.')):
            with self.assertRaises(serve.StartRefused) as refusal:
                serve._host_lock(str(self.host), 12345)
        self.assertEqual(str(refusal.exception), reason)
        connect.assert_called_once()
        self.assertEqual(connect.call_args.args, (('127.0.0.1', 12345),))
        self.assertEqual(connect.call_args.kwargs['timeout'], 4)
        self.assert_lock_free()

    def test_socket_timeout_is_not_mistaken_for_an_unoccupied_host_port(self):
        for error in (socket.timeout('Fictional socket timeout.'), OSError(errno.ETIMEDOUT, 'Fictional timed-out port.')):
            with self.subTest(error=type(error).__name__):
                with patch.object(serve.socket, 'create_connection', side_effect=error):
                    with self.assertRaises(serve.StartRefused) as refusal:
                        serve._host_lock(str(self.host), 12345)
                self.assertIn('timed out', str(refusal.exception))
                self.assert_lock_free()

    def test_other_port_check_errors_keep_their_refusal_and_release_the_lock(self):
        with patch.object(serve.socket, 'create_connection', side_effect=OSError(errno.EACCES, 'Fictional denied port.')):
            with self.assertRaises(serve.StartRefused) as refusal:
                serve._host_lock(str(self.host), 12345)
        self.assertEqual(str(refusal.exception), 'Nothing was started: the stated host port could not be checked.')
        self.assert_lock_free()

    def test_explicit_connection_refusal_is_the_only_closed_port_success(self):
        with patch.object(serve.socket, 'create_connection', side_effect=ConnectionRefusedError(errno.ECONNREFUSED, 'Fictional closed port.')):
            fd = serve._host_lock(str(self.host), 12345)
        try:
            other = private_storage.open_private_rw(str(self.lock))
            try:
                self.assertFalse(private_storage.try_lock(other))
            finally:
                private_storage.close_lock(other)
        finally:
            private_storage.close_lock(fd)
        self.assert_lock_free()


if __name__ == '__main__':
    unittest.main()
