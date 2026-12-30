"""Opt-in, bounded slices of the committed split restore crash matrices.

Usage: restore_matrix_phase.py split|live restore|undo START STOP OUTPUT [SECONDS]
Ranges are half-open. SECONDS defaults to 300 and cannot exceed 300. Every
filesystem Case retains its own 30-second deadline and one live child, with no
child threads or descendants. A phase interrupt unwinds the Case's retained
handle cleanup before this controller writes its final result.
"""
import json
import os
from pathlib import Path
import runpy
import signal
import subprocess
import sys
import threading
import time
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent/'src')]
from duplum import private_storage as private


PINS = {'split': (795, 660), 'live': (999, 990)}


def main(arguments=None):
    arguments = sys.argv[1:] if arguments is None else arguments
    if os.environ.get('DUPLUM_RESTORE_FULL_MATRIX') != '1':
        raise SystemExit('Set DUPLUM_RESTORE_FULL_MATRIX=1 explicitly.')
    if len(arguments) not in (5, 6):
        raise SystemExit(__doc__)
    cohort, operation, start, stop, output = arguments[:5]
    if cohort not in PINS or operation not in ('restore', 'undo'):
        raise SystemExit('Expected split|live and restore|undo.')
    first, last = int(start), int(stop)
    seconds = int(arguments[5]) if len(arguments) == 6 else 300
    if not 3 <= seconds <= 300 or not 0 <= first < last <= PINS[cohort][operation == 'undo']:
        raise SystemExit('Invalid phase range or deadline.')
    if threading.active_count() != 1 or not hasattr(signal, 'SIGALRM') or not hasattr(signal, 'pthread_sigmask'):
        raise SystemExit('One controller thread and SIGALRM are required.')
    output = Path(os.path.abspath(output))
    if os.path.realpath(output.parent) != str(output.parent):
        raise SystemExit('Use an existing canonical output parent.')
    with private.open_folder(str(output.parent), private=True, writable=True) as parent:
        parent.mkdir(output.name)
        with parent.folder(output.name, private=True, listing=True, writable=True) as folder:
            return phase(folder, cohort, operation, first, last, seconds)


def phase(folder, cohort, operation, first, last, seconds):
    started = time.monotonic()
    deadline = started + seconds
    work_deadline = deadline - 2
    original_mask = signal.pthread_sigmask(signal.SIG_BLOCK, set())
    previous_handler = signal.getsignal(signal.SIGALRM)
    previous_alarm = signal.alarm(0)
    if previous_alarm:
        signal.alarm(previous_alarm)
        raise AssertionError('A phase cannot replace an existing alarm.')

    def expired(signum, frame):
        raise KeyboardInterrupt('Restore matrix phase deadline expired')

    signal.signal(signal.SIGALRM, expired)
    signal.alarm(seconds-2)
    retained = []
    native_popen = subprocess.Popen

    class RetainedPopen(native_popen):
        def __init__(self, *args, **kwargs):
            mask = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGALRM, signal.SIGINT})
            retained.append(self)
            try:
                super().__init__(*args, **kwargs)
            finally:
                signal.pthread_sigmask(signal.SIG_SETMASK, mask)

    construction = patch.object(subprocess, 'Popen', RetainedPopen)
    construction.start()
    summary = dict(cohort=cohort, operation=operation, first=first, last=last,
                   phase_seconds=seconds, passed_phase=False, pid=os.getpid(),
                   max_live_children=1, controller_threads=1,
                   max_children=1+(4 if operation == 'restore' else 2)*(last-first))
    proofs = []
    result = None
    error = None
    with os.fdopen(folder.create('proofs.jsonl'), 'w') as proof_stream:
        try:
            filename = ('test_restore_split_crashes.py' if cohort == 'split'
                        else 'test_restore_live_split_crashes.py')
            module = runpy.run_path(str(HERE/filename))
            case_class = module['Probe']['Case']
            original_init = case_class.__init__

            def bounded_init(case):
                original_init(case)
                case.deadline = min(case.deadline, work_deadline)

            proofs = module['_GLOBALS']['_CASE_PROOFS']
            with patch.object(case_class, '__init__', bounded_init):
                roster = module['census'](operation)
                expected = PINS[cohort][operation == 'undo']
                declared = (module['FULL_RESTORE_EVENTS' if operation == 'restore' else 'FULL_UNDO_EVENTS']
                            if cohort == 'split' else module['RESTORE_EVENTS' if operation == 'restore' else 'UNDO_EVENTS'])
                if len(roster) != expected or declared != expected:
                    raise AssertionError('Committed matrix census pin changed.')
                with os.fdopen(folder.create('census.json'), 'w') as stream:
                    json.dump(roster, stream, indent=2)
                # Preserve the census child's PID/resource proof, too.
                proof_stream.write(json.dumps(dict(census=operation, proofs=list(proofs)), sort_keys=True)+'\n')
                proof_stream.flush()
                checks = module['SplitCrashTests' if cohort == 'split' else 'LiveSplitCrashTests']()
                exercise = checks.exercise_cut if cohort == 'split' else checks.exercise
                suite = unittest.TestSuite()
                for entry in roster[first:last]:
                    for continuation in (('restore', 'undo') if operation == 'restore' else ('undo',)):
                        def check(entry=entry, continuation=continuation):
                            before = len(proofs)
                            cut_started = time.monotonic()
                            try:
                                exercise(operation, entry, continuation)
                            finally:
                                record = dict(operation=operation, entry=entry, continuation=continuation,
                                              seconds=time.monotonic()-cut_started, proofs=proofs[before:])
                                proof_stream.write(json.dumps(record, sort_keys=True)+'\n')
                                proof_stream.flush()
                        suite.addTest(unittest.FunctionTestCase(check, description=
                            operation+' '+str(entry['index'])+' '+continuation))
                runner = unittest.TextTestRunner(verbosity=1, failfast=True)
                result = runner._makeResult()
                runner._makeResult = lambda: result
                runner.run(suite)
                expected_ran = (2 if operation == 'restore' else 1)*(last-first)
                summary['passed_phase'] = (result.wasSuccessful() and result.testsRun == expected_ran
                                           and len(proofs) == summary['max_children']
                                           and threading.active_count() == 1
                                           and time.monotonic() < work_deadline)
        except BaseException as caught:
            error = caught
            summary['error'] = type(caught).__name__
        finally:
            signal.alarm(0)
            cleanup_ack = True
            cleanup_mask = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGALRM, signal.SIGINT})
            try:
                for child in retained:
                    if not getattr(child, '_child_created', False):
                        continue
                    try:
                        if native_popen.poll(child) is None:
                            try:native_popen.kill(child)
                            except ProcessLookupError:pass
                        native_popen.wait(child, timeout=max(.001, deadline-time.monotonic()))
                    except BaseException:
                        cleanup_ack = False
                cleanup_ack = cleanup_ack and all(
                    not getattr(child, '_child_created', False) or native_popen.poll(child) is not None
                    for child in retained)
            finally:
                construction.stop()
                signal.signal(signal.SIGALRM, previous_handler)
                signal.pthread_sigmask(signal.SIG_SETMASK, original_mask)
            summary['cleanup_ack'] = cleanup_ack
            summary['passed_phase'] = summary['passed_phase'] and cleanup_ack and time.monotonic() < deadline
            summary.update(ran=0 if result is None else result.testsRun,
                           failures=0 if result is None else len(result.failures),
                           errors=0 if result is None else len(result.errors),
                           children=len(proofs), seconds=time.monotonic()-started)
            with os.fdopen(folder.create('result.json'), 'w') as stream:
                json.dump(summary, stream, sort_keys=True, indent=2)
            print(json.dumps(summary, sort_keys=True), flush=True)
    if error is not None:
        return 130 if isinstance(error, KeyboardInterrupt) else 1
    return 0 if summary['passed_phase'] else 1


if __name__ == '__main__':
    sys.exit(main())
