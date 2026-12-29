"""Run the bounded, single-chat Duplum proof on a private loopback listener."""
import argparse
import errno
import math
import os
from pathlib import Path
import signal
import socket
import sys
import threading
import time

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    __package__ = 'duplum.cli'

from duplum import alone, codex_delivery, peer_bridge, private_storage, storage
from duplum.alone_driver import Driver
from duplum.codex_readiness import PinnedDirectory
from duplum.listener import Listener


class StartRefused(OSError):
    pass


def _interrupt(signum, frame):
    raise KeyboardInterrupt


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise StartRefused('Nothing was started: check the proof command arguments.')


def parser():
    out = _Parser(description=__doc__, allow_abbrev=False)
    out.add_argument('--test-window', action='store_true')
    out.add_argument('--state-dir')
    out.add_argument('--port', type=int)
    out.add_argument('--chat')
    out.add_argument('--project')
    out.add_argument('--host-state')
    out.add_argument('--host-port', type=int)
    out.add_argument('--minutes', type=float, default=20)
    return out


def _canonical(path):
    if (not isinstance(path, str) or not os.path.isabs(path)
            or os.path.abspath(path) != path or os.path.realpath(path) != path):
        raise StartRefused('Nothing was started: supply canonical absolute folder paths.')
    return path


def _inside(path, parent):
    try:
        return os.path.commonpath((os.path.normcase(path), os.path.normcase(parent))) == os.path.normcase(parent)
    except ValueError:
        return False


def _host_lock(path, port):
    peer_bridge.private_directory(path)
    try:
        descriptor = private_storage.open_private_rw(os.path.join(path, alone.LOCK_FILE), False)
    except OSError:
        raise StartRefused('Nothing was started: the stated host needs an existing private messaging lock.') from None
    try:
        if not private_storage.try_lock(descriptor):
            raise StartRefused('Nothing was started: the stated host messaging lock is held.')
        storage.restore_gate(path)
        try:
            connection = socket.create_connection(('127.0.0.1', port), timeout=4)
        except OSError as error:
            if (isinstance(error, (TimeoutError, socket.timeout)) or error.errno == errno.ETIMEDOUT
                    or getattr(error, 'winerror', None) == 10060):
                raise StartRefused('Nothing was started: the stated host port timed out, so Duplum could not confirm that nothing is listening.') from None
            if error.errno not in (errno.ECONNREFUSED, getattr(errno, 'WSAECONNREFUSED', 10061)) and getattr(error, 'winerror', None) != 10061:
                raise StartRefused('Nothing was started: the stated host port could not be checked.') from None
        else:
            connection.close()
            raise StartRefused('Nothing was started: something is listening on the stated host port.')
        return descriptor
    except BaseException:
        private_storage.close_lock(descriptor)
        raise


def main(argv=None):
    ledger = server = worker = listener_thread = None
    host_fd = None
    previous_terminate = None
    started = False
    try:
        args = parser().parse_args(argv)
        if not args.test_window or not args.host_state or args.host_port is None:
            raise StartRefused('Nothing was started: --test-window, --host-state and --host-port are required.')
        if (args.port is None or not 1 <= args.port <= 65535 or not 1 <= args.host_port <= 65535
                or args.port == args.host_port):
            raise StartRefused('Nothing was started: choose a loopback port different from the stated host port.')
        if not math.isfinite(args.minutes) or not 0 < args.minutes <= 20:
            raise StartRefused('Nothing was started: the proof window must be positive and at most twenty minutes.')
        if not isinstance(args.chat, str) or not args.chat.startswith('x:') or not codex_delivery.valid_uuid(args.chat[2:]):
            raise StartRefused('Nothing was started: name the exact pinned Codex chat.')
        state, host, project = map(_canonical, (args.state_dir, args.host_state, args.project))
        if not os.path.isdir(project) or _inside(state, host):
            raise StartRefused('Nothing was started: the proof folder must be outside the host folder and the pinned project must exist.')
        previous_terminate = signal.signal(signal.SIGTERM, _interrupt)
        host_fd = _host_lock(host, args.host_port)
        sessions = str(Path.home() / '.codex' / 'sessions')
        try:
            ledger = alone.AloneStore(state, sessions)
        except alone.OriginError:
            raise StartRefused('Nothing was started: the proof origin marker is missing, invalid or does not match the records.') from None
        except alone.RecordsError:
            raise StartRefused('Nothing was started: the record file contains tables outside the Duplum proof.') from None
        try:
            policy = ledger.shared.policy()
        except (ValueError, TypeError, peer_bridge.PeerError):
            raise StartRefused('Nothing was started: the proof policy must allow only Codex and the pinned project.') from None
        empty = peer_bridge.private_directory(os.path.join(state, 'proof-empty-provider'), True)
        if os.listdir(empty):
            raise StartRefused('Nothing was started: the proof cannot read another provider folder.')
        try:
            directory = PinnedDirectory(os.path.dirname(sessions), empty, chat=args.chat, project=project,
                                        codex=ledger.codex, worker_failed=lambda: ledger.worker_failed, policy=policy)
        except (ValueError, TypeError):
            raise StartRefused('Nothing was started: the proof policy must allow only Codex and the pinned project.') from None
        driver = Driver(ledger)
        ledger.codex.available, _ = ledger.codex.probe(driver.cli)
        ledger.available = ledger.codex.available is True
        ledger.codex.app_running = codex_delivery.codex_desktop_running
        server = Listener(('127.0.0.1', args.port), ledger.shared)
        if server.server_address[1] == args.host_port:
            raise StartRefused('Nothing was started: the bound port is the stated host port.')
        deadline = time.monotonic() + args.minutes * 60
        ledger.shared.directory_factory = lambda policy: directory
        ledger.shared.ensure_directory()
        listener_thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.05})
        worker = threading.Thread(target=driver.run)
        started = True
        listener_thread.start()
        worker.start()
        print('Duplum ready on 127.0.0.1:%d' % server.server_address[1], flush=True)
        while not ledger.stop.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            ledger.stop.wait(min(remaining, 0.25))
        return 0
    except KeyboardInterrupt:
        return 0
    except Exception as error:
        if started:
            print('Duplum proof stopped; check the saved request outcomes.', file=sys.stderr)
        else:
            print(str(error) if isinstance(error, StartRefused) else
                  'Nothing was started: the proof storage or listener could not be checked.', file=sys.stderr)
        return 1
    finally:
        if previous_terminate is not None:
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
        try:
            if ledger is not None:
                ledger.stop.set()
            if server is not None:
                server.stop_admission()
                if listener_thread is not None and listener_thread.is_alive():
                    server.shutdown()
                server.close_handlers()
                server.server_close()
            for thread in (worker, listener_thread, getattr(getattr(ledger, 'shared', None), 'directory_thread', None)):
                if thread is not None and thread.ident is not None:
                    thread.join()
            if ledger is not None:
                ledger.close()
            if host_fd is not None:
                private_storage.close_lock(host_fd)
        finally:
            if previous_terminate is not None:
                signal.signal(signal.SIGTERM, previous_terminate)


if __name__ == '__main__':
    raise SystemExit(main())
