#!/usr/bin/env python3
"""Refuse to publish a key. Scans everything under the project (tracked or not; .git skipped; node_modules only as staged), and
every blob git has staged (what a commit would actually publish, which can differ from the working copy), for strings
shaped like an Anthropic API key or other common secrets: in file and folder names, in file contents whatever the
size, and in the stored text of links. It exits 1 naming the file if one is found, or if anything could not be
examined (a folder that could not be listed, a file that could not be read, a pipe, socket or device: not clean until
it is).
Run before any commit: python3 scripts/check_secrets.py   (the test suite runs it, and the server runs the same
scan, for Anthropic keys only and with nothing but .git skipped, before it switches Motet on).
Use --root <directory> for a plain review export: every file is scanned, with no Git index lookup.

What it does not see, so you know: a key inside .git's own objects (committed earlier and since removed from the
working tree: rewrite history for that), and a key that is encoded or split across lines. Links are not followed,
to a file or a folder: git stores the link's text, which is what is scanned.

Run as a script it also refuses any tracked or staged image file whose own name contains claude, anthropic, codex,
openai, chatgpt, antigravity, gemini or cursor, in any letter case: Motet ships no company's logo. An owner's own
app icons live in a private folder outside the project; tests and docs use fictional names."""
import argparse, os, re, stat, subprocess, sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SHAPES = [('an Anthropic API key', re.compile(rb'sk-ant-[A-Za-z0-9_-]{20,}')),
          ('an OpenAI-style key', re.compile(rb'sk-[A-Za-z0-9]{32,}')),
          ('a GitHub token', re.compile(rb'gh[pousr]_[A-Za-z0-9]{30,}')),
          ('an AWS access key', re.compile(rb'AKIA[0-9A-Z]{16}')),
          ('a private key block', re.compile(rb'-----BEGIN [A-Z ]*PRIVATE KEY-----'))]
ANTHROPIC = SHAPES[:1]
# The pre-publish check skips npm's own files (key-like test strings) and Python's compiled copies, whose constants hold
# test keys that the scanned source only builds at run time. What git has staged there is still scanned, from the index.
SKIP = ('.git', 'node_modules', '__pycache__')
COMPILED = '.pyc'                   # skipped wherever __pycache__ is skipped, also outside a __pycache__ folder
EVERYTHING = ('.git',)              # the server's check before the Officer starts: the whole tree, nothing but .git skipped
INDEX_CLEANUP = 10                  # seconds to stop/reap this scan after a read deadline or failed completion
INDEX_DEADLINE = 300                # seconds for the whole staged-content read; past it git is killed and the index counts as unread
CHUNK, KEEP = 1 << 20, 512          # files are read a megabyte at a time, whatever their size; the last 512 bytes of
                                    # each piece are kept in front of the next, so a key cut by the piece boundary is still seen


LOGO_WORDS = re.compile(r'claude|anthropic|codex|openai|chatgpt|antigravity|gemini|cursor', re.I)
IMAGE_EXT = ('.svg', '.png', '.ico', '.icns', '.jpg', '.jpeg', '.webp', '.gif')


def logo_names(rows):
    """Paths among git index rows [(mode, blob, path)] that are image files named for an AI company or app."""
    out = []
    for _mode, _blob, path in rows:
        name = path.replace('\\', '/').rsplit('/', 1)[-1]
        if name.lower().endswith(IMAGE_EXT) and LOGO_WORDS.search(name):
            out.append(path)
    return out


def shape_in(data, shapes):
    for what, rx in shapes:
        if rx.search(data):
            return what
    return ''


def redact(text, shapes=SHAPES):
    """Text with every secret-shaped string replaced, for anything that is printed (a file name can hold a key)."""
    b = str(text).encode('utf-8', 'surrogateescape')
    for what, rx in shapes:
        b = rx.sub(b'[a key]', b)
    return b.decode('utf-8', 'replace')


FLAGS = getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0) | getattr(os, 'O_CLOEXEC', 0) | getattr(os, 'O_BINARY', 0)


def git_index(root):
    """What git has staged: [(mode, blob id, path)], or None if root is not inside a git repository, or an error string.
    Read from the index only; no hook, filter or checkout runs."""
    try:
        out = subprocess.run(['git', '--no-replace-objects', '-C', root, 'ls-files', '-z', '--cached', '--stage'], capture_output=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as e:
        return 'git could not be run (%s)' % type(e).__name__
    if out.returncode != 0:
        return None if b'not a git repository' in out.stderr else 'git could not list the index'
    rows = []
    for rec in out.stdout.split(b'\0'):
        if rec:
            meta, _, path = rec.partition(b'\t')
            mode, blob = meta.split()[:2]
            rows.append((mode.decode(), blob.decode(), path.decode('utf-8', 'surrogateescape')))
    return rows


def _stop_index_process(proc, timeout):
    """Stop only this scan's owned lifetime, including a Windows Git launcher child."""
    try:
        if os.name == 'nt':
            command = os.path.join(os.environ.get('SystemRoot', r'C:\Windows'), 'System32', 'taskkill.exe')
            stopped = subprocess.run([command, '/PID', str(proc.pid), '/T', '/F'],
                                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL, timeout=timeout)
            if stopped.returncode != 0:
                return 'git process tree could not be stopped'
        else:
            import signal
            os.killpg(proc.pid, signal.SIGKILL)    # Popen starts this scan in its own session
    except ProcessLookupError:
        pass                                     # the owned lifetime already ended
    except (OSError, subprocess.SubprocessError):
        return 'git process tree could not be stopped'
    return ''


def scan_index(root, rows, shapes, hits, unread):
    """Stream staged blobs from Git. One worker owns both pipes and each request/response."""
    want = []
    for mode, blob, path in rows:
        what = shape_in(path.encode('utf-8', 'surrogateescape'), shapes)
        if what:
            hits.append(('staged: ' + path, what + ', in the name'))
        elif mode not in ('160000',):        # a submodule pointer has no blob here
            want.append((blob, path, mode == '120000'))
    if not want:
        return
    try:
        proc = subprocess.Popen(['git', '--no-replace-objects', '-C', root, 'cat-file', '--batch'],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                start_new_session=os.name != 'nt')
    except OSError as e:
        unread.append(('the staged files', 'git could not be run (%s)' % type(e).__name__))
        return
    import threading, time
    end = time.monotonic() + INDEX_DEADLINE
    found_hits, failures = [], []

    def read_all():
        for blob, path, link in want:
            request = blob.encode() + b'\n'
            if proc.stdin.write(request) != len(request):
                raise OSError('incomplete request')
            proc.stdin.flush()
            head = proc.stdout.readline(256)
            parts = head.split()
            if (not head.endswith(b'\n') or len(parts) != 3 or parts[0] != blob.encode() or
                    parts[1] != b'blob' or not parts[2].isdigit()):
                failures.append(('staged: ' + path, 'git could not produce the staged content'))
                return
            size, tail, found = int(parts[2]), b'', ''
            while size > 0:
                buf = proc.stdout.read(min(CHUNK, size))
                if not buf:
                    failures.append(('staged: ' + path, 'git stopped before the staged content ended'))
                    return
                size -= len(buf)
                if not found:
                    found = shape_in(tail + buf, shapes)
                    tail = buf[-KEEP:]
            if proc.stdout.read(1) != b'\n':
                failures.append(('staged: ' + path, 'git stopped before the staged content ended'))
                return
            if found:
                found_hits.append(('staged: ' + path, found + (', in the link text' if link else '')))
        return True

    def work():
        complete = False
        try:
            complete = read_all()
        except Exception as e:
            failures.append(('the staged files', "git's output could not be read (%s)" % type(e).__name__))
        finally:
            # Only this worker closes streams; the caller first stops the owned tree to
            # unblock I/O, then joins. It never contends for a buffered stream's lock.
            try:
                proc.stdin.close()              # EOF follows the final requested object
                if complete and proc.stdout.read(1) != b'':
                    failures.append(('the staged files', 'git produced unexpected staged content'))
            except (OSError, ValueError):
                failures.append(('the staged files', 'git streams could not be closed cleanly'))
            finally:
                try:
                    proc.stdout.close()
                except (OSError, ValueError):
                    failures.append(('the staged files', 'git streams could not be closed cleanly'))
            try:
                if proc.wait(timeout=max(0.01, end - time.monotonic())) != 0:
                    failures.append(('the staged files', 'git did not finish cleanly reading the staged content'))
            except subprocess.TimeoutExpired:
                failures.append(('the staged files', 'git stalled, so the staged content was not fully checked'))
            except (OSError, ValueError):
                failures.append(('the staged files', 'git could not be reaped cleanly'))

    worker = threading.Thread(target=work, daemon=True)
    started = False
    try:
        worker.start()
        started = True
        worker.join(max(0, end - time.monotonic()))
    finally:
        cleanup_end = time.monotonic() + INDEX_CLEANUP
        if worker.is_alive() or proc.poll() is None:
            unread.append(('the staged files', 'git stalled, so the staged content was not fully checked'))
            issue = _stop_index_process(proc, max(0.01, cleanup_end - time.monotonic()))
            if issue:
                unread.append(('the staged files', issue))
            if started:
                worker.join(max(0, cleanup_end - time.monotonic()))
        if worker.is_alive():
            unread.append(('the staged files', 'git cleanup did not finish; its worker may still be running'))
        else:
            if not started:                    # no worker ever acquired stream ownership
                for stream in (proc.stdin, proc.stdout):
                    try:
                        stream.close()
                    except (OSError, ValueError):
                        unread.append(('the staged files', 'git streams could not be closed cleanly'))
            hits.extend(found_hits)
            unread.extend(failures)            # publish only after the stream owner stopped
            if proc.poll() is None:
                try:
                    proc.wait(timeout=max(0.01, cleanup_end - time.monotonic()))
                except (OSError, subprocess.SubprocessError):
                    unread.append(('the staged files', 'git cleanup did not finish; its process may still be running'))


def scan(root=ROOT, shapes=SHAPES, skip=SKIP, include_index=True):
    """(hits, unread): hits are (relative path, what) for every name, link text or file whose contents hold one of
    the shapes, in the working tree and in what git has staged; unread are (relative path, why) for anything that could
    not be examined, which counts as not clean."""
    import stat as _st
    hits, unread = [], []
    rel = lambda p: os.path.relpath(p, root)
    def one(p):
        """One entry, by name, by link text or by contents, into hits or unread."""
        what = shape_in(rel(p).encode('utf-8', 'surrogateescape'), shapes)
        if what:
            hits.append((rel(p), what + ', in the name'))
            return
        try:
            st = os.lstat(p)
        except OSError as e:
            unread.append((rel(p), type(e).__name__))
            return
        if _st.S_ISLNK(st.st_mode):
            try:
                what = shape_in(os.readlink(p).encode('utf-8', 'surrogateescape'), shapes)
            except OSError as e:
                unread.append((rel(p), type(e).__name__))
                return
            if what:
                hits.append((rel(p), what + ', in the link text'))
            return
        if _st.S_ISDIR(st.st_mode):
            return
        if not _st.S_ISREG(st.st_mode):
            unread.append((rel(p), 'not a plain file (a pipe, socket or device): not scanned'))
            return
        try:
            fd = os.open(p, os.O_RDONLY | FLAGS)
        except OSError as e:
            unread.append((rel(p), type(e).__name__))
            return
        try:
            if not _st.S_ISREG(os.fstat(fd).st_mode):          # the file that was opened, not the one looked at
                unread.append((rel(p), 'not a plain file when opened: not scanned'))
                return
            with os.fdopen(fd, 'rb') as fh:
                fd = -1
                tail = b''
                while True:
                    buf = fh.read(CHUNK)
                    if not buf:
                        break
                    what = shape_in(tail + buf, shapes)
                    if what:
                        hits.append((rel(p), what))
                        break
                    tail = buf[-KEEP:]
        except OSError as e:
            unread.append((rel(p), type(e).__name__))
        finally:
            if fd >= 0:
                os.close(fd)

    index = git_index(root) if include_index else None
    if isinstance(index, str):
        unread.append(('the staged files', index))
        index = []
    if index is None:          # not a repository: nothing is staged, and nothing can vouch for a skipped folder, so none is skipped
        index, skip = [], tuple(d for d in skip if d == '.git')
    compiled_skipped = '__pycache__' in skip
    for top, dirs, files in os.walk(root, onerror=lambda e: unread.append((rel(e.filename), 'folder could not be listed'))):
        dirs[:] = [d for d in dirs if d not in skip]     # links to folders are listed here but never entered; what git has staged under a skipped folder is scanned from the index below
        for name in dirs + [f for f in files if not (compiled_skipped and f.endswith(COMPILED))]:
            one(os.path.join(top, name))
    scan_index(root, index, shapes, hits, unread)       # the staged content itself, which is what a commit publishes
    return hits, unread




def run(root=ROOT, export=False):
    """The pre-commit check: (hits, unread, icon_paths). The logo-name rule reads its own index inventory; if that read
    fails, it is reported as unread rather than clean. Outside a git checkout nothing is staged, so no logo is listed.
    export=True scans only plain exported files, never an index found in a parent checkout."""
    if export:
        # A review export is plain files, even inside another checkout. Never let
        # Git discover a parent repository and scan its unrelated index.
        try:
            if not stat.S_ISDIR(os.lstat(root).st_mode):
                raise ValueError
        except (OSError, ValueError):
            return [], [('the export', 'not a readable plain directory')], []
    hits, unread = scan(root, include_index=not export)
    index = [] if export else git_index(root)
    if isinstance(index, str):
        unread.append(('the staged files (logo-name check)', index))
        index = []
    return hits, unread, logo_names(index or [])


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('project', nargs='?', help='Project tree to scan (including its index)')
    parser.add_argument('--root', help='Scan only this plain review export, without consulting Git')
    args = parser.parse_args()
    if args.root is not None and args.project is not None:
        parser.error('use either a project argument or --root')
    hits, unread, icon_paths = run(args.root if args.root is not None else args.project or ROOT,
                                  export=args.root is not None)
    for path in icon_paths:
        print('LOGO    %s  is an image named for an AI company or app; no logo may be in the project (keep your own icons outside it)' % redact(path))
    for path, what in hits:
        print('SECRET  %s  looks like %s' % (redact(path), what))
    for path, why in unread:
        print('UNREAD  %s  could not be read (%s), so it is not known to be clean' % (redact(path), why))
    if hits or unread or icon_paths:
        print('%d file(s) must be cleaned, made readable or removed before anything is committed' % (len(hits) + len(unread) + len(icon_paths)))
    else:
        print('clean: no secret-shaped string in any name, link, file or staged content under the project (node_modules only as staged), and everything could be examined')
    sys.exit(1 if hits or unread or icon_paths else 0)
