"""Private, structured capture of unhandled errors in this checkout's code.

This module deliberately never formats an exception, a traceback, a request,
or a thread. The caller keeps the existing error handler and supplies admission.
"""
import hashlib
import json
from pathlib import Path
import re
import threading

import motet_fix_store


_SOURCE_ROOT = Path(__file__).resolve().parent
_EXCLUDED = (BrokenPipeError, ConnectionResetError, ConnectionAbortedError,
             KeyboardInterrupt, SystemExit)
_CLASS_NAME = re.compile(r'[A-Za-z_][A-Za-z0-9_]*\Z')


def build_fault(exc_type, traceback, label, *, source_root=None):
    """Return only allowlisted frame data, or None when it is not an F1 fault.

    ``source_root`` is the running checkout's src directory; an override permits
    isolated fixtures. Its sibling duplum/src tree is also project code.
    Exception instances, messages and frame values are never inspected.
    Resolving each filename excludes symlinks out of both source trees.
    """
    if not isinstance(exc_type, type) or not issubclass(exc_type, BaseException):
        return None
    if issubclass(exc_type, _EXCLUDED) or not motet_fix_store.valid_label(label):
        return None
    name = exc_type.__name__
    if not _CLASS_NAME.fullmatch(name):
        return None
    root = _SOURCE_ROOT if source_root is None else Path(source_root).resolve()
    source_roots = ((root, 'src/'), (root.parent / 'duplum' / 'src', 'duplum/src/'))
    frames = []
    outside = False
    current = traceback
    while current is not None:
        code = current.tb_frame.f_code
        try:
            # Pseudo filenames such as <string> are external even if the working
            # directory happens to be src.
            filename = Path(code.co_filename)
            if not filename.is_absolute():
                raise ValueError('Not an absolute source filename')
            resolved = filename.resolve()
            for source, prefix in source_roots:
                try:
                    relative = resolved.relative_to(source)
                    break
                except ValueError:
                    pass
            else:
                raise ValueError('Not project source')
        except (OSError, RuntimeError, ValueError):
            outside = True
        else:
            frames.append({'file': prefix + relative.as_posix(),
                           'function': code.co_name, 'line': current.tb_lineno})
        current = current.tb_next
    if not frames:
        return None
    innermost = frames[-1]
    identity = [name, innermost['file'], innermost['function'], label]
    fingerprint = hashlib.sha256(json.dumps(identity, ensure_ascii=True,
                                separators=(',', ':')).encode('ascii')).hexdigest()
    return {'exception': name, 'frames': frames, 'outside_frames': outside,
            'label': label, 'fingerprint': fingerprint}


class Capture:
    """Best-effort hooks with per-request labels and a per-thread recursion guard.

    ``record`` takes one structured fault dictionary. Admission, versioning and
    persistence belong to that callback. None leaves capture disabled.
    """
    def __init__(self, record=None, *, source_root=None):
        self.record = record
        self.source_root = source_root
        self._local = threading.local()

    def set_request(self, method, path):
        self._local.label = motet_fix_store.route_label(method, path)

    def clear_request(self):
        self._local.__dict__.pop('label', None)

    def record_request(self, exc_info):
        """Capture sys.exc_info() from Server.handle_error, without its address."""
        label = getattr(self._local, 'label', None)
        if label is None:
            return None
        return self._capture(exc_info[0], exc_info[2], label)

    def record_thread(self, args):
        """Capture threading.excepthook args, ignoring thread and exc_value."""
        return self._capture(args.exc_type, args.exc_traceback,
                             motet_fix_store.BACKGROUND_LABEL)

    def _capture(self, exc_type, traceback, label):
        if self.record is None or getattr(self._local, 'recording', False):
            return None
        self._local.recording = True
        try:
            fault = build_fault(exc_type, traceback, label,
                                source_root=self.source_root)
            return self.record(fault) if fault is not None else None
        except BaseException:
            # Reporting must never replace the original unhandled failure or
            # send a second failure through the exception hooks.
            return None
        finally:
            self._local.recording = False
