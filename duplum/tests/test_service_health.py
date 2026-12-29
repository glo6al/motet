"""Deterministic service readiness and failure fixtures for protocol 13 and R9."""
from threading import Thread
import unittest

from duplum.service_health import ServiceHealth, WorkerSample


class ServiceHealthTests(unittest.TestCase):
    def setUp(self):
        self.now = 100
        self.worker = None
        self.shutdowns = []
        self.health = ServiceHealth(lambda: self.worker, self.shutdowns.append, clock=lambda: self.now)

    def test_listener_and_healthy_worker_are_not_enough_to_finish_startup(self):
        self.assertEqual(self.health.snapshot(), {'ready': False, 'state': 'starting'})
        self.worker = WorkerSample(True, False, 112)
        self.assertFalse(self.health.ready())
        self.assertEqual(self.shutdowns, [])
        self.assertEqual(self.health.startup_complete(), {'ready': True, 'state': 'ready'})

    def test_startup_cannot_be_completed_without_a_worker(self):
        self.assertEqual(self.health.startup_complete(), {'ready': False, 'state': 'failed'})
        self.assertEqual(self.shutdowns, [1])

    def test_valid_slow_operation_stays_ready_until_its_own_deadline(self):
        # The authorized wait and cleanup can take twelve seconds together.
        self.worker = WorkerSample(True, False, 112)
        self.health.startup_complete()
        for now in (105, 110, 111.999):
            with self.subTest(now=now):
                self.now = now
                self.assertTrue(self.health.ready())
                self.assertEqual(self.shutdowns, [])
        self.now = 112
        self.assertEqual(self.health.snapshot(), {'ready': False, 'state': 'failed'})
        self.assertEqual(self.shutdowns, [1])

    def test_a_fresh_worker_sample_can_publish_its_next_deadline(self):
        self.worker = WorkerSample(True, False, 105)
        self.health.startup_complete()
        self.now = 104
        self.worker = WorkerSample(True, False, 106)
        self.now = 105
        self.assertTrue(self.health.ready())

    def test_worker_death_and_failure_override_an_unexpired_deadline(self):
        original = self.worker = WorkerSample(True, False, 112)
        for sample in (WorkerSample(False, False, 112), WorkerSample(True, True, 112)):
            with self.subTest(sample=sample):
                self.worker = original
                shutdowns = []
                health = ServiceHealth(lambda: self.worker, shutdowns.append, clock=lambda: self.now)
                self.assertTrue(health.startup_complete()['ready'])
                self.worker = sample
                self.assertFalse(health.ready())
                self.worker = original
                self.assertEqual(health.snapshot(), {'ready': False, 'state': 'failed'})
                self.assertEqual(health.stop()['state'], 'failed')
                self.assertEqual(shutdowns, [1])

    def test_worker_missing_after_a_sample_is_a_failure_even_during_startup(self):
        self.worker = WorkerSample(True, False, 112)
        self.assertEqual(self.health.snapshot()['state'], 'starting')
        self.worker = None
        self.assertEqual(self.health.snapshot()['state'], 'failed')
        self.assertEqual(self.shutdowns, [1])

    def test_nonfinite_or_unreported_progress_is_a_failure(self):
        for deadline in (None, float('inf'), float('nan'), True):
            with self.subTest(deadline=deadline):
                self.worker = WorkerSample(True, False, deadline)
                shutdowns = []
                health = ServiceHealth(lambda: self.worker, shutdowns.append, clock=lambda: self.now)
                self.assertEqual(health.snapshot()['state'], 'failed')
                self.assertEqual(shutdowns, [1])

    def test_worker_probe_error_closes_admission_without_reporting_raw_exception(self):
        def unreadable():
            raise ValueError('private worker detail')

        health = ServiceHealth(unreadable, self.shutdowns.append, clock=lambda: self.now)
        self.assertEqual(health.snapshot(), {'ready': False, 'state': 'failed'})
        self.assertEqual(self.shutdowns, [1])

    def test_supervisor_is_notified_once_after_admission_closes(self):
        observed = []

        def supervisor(code):
            self.shutdowns.append(code)
            if len(self.shutdowns) != 1:
                return
            probe = Thread(target=lambda: observed.append(health.snapshot()))
            probe.start()
            probe.join(timeout=2)
            self.assertFalse(probe.is_alive())

        health = ServiceHealth(lambda: self.worker, supervisor, clock=lambda: self.now)
        self.worker = WorkerSample(True, False, 112)
        health.startup_complete()
        self.worker = WorkerSample(False, True, 112)
        self.assertFalse(health.ready())
        self.assertFalse(health.ready())
        self.assertEqual(observed, [{'ready': False, 'state': 'failed'}])
        self.assertEqual(self.shutdowns, [1])

    def test_intentional_stop_stays_closed_and_exits_successfully(self):
        self.worker = WorkerSample(True, False, 112)
        self.health.startup_complete()
        self.assertEqual(self.health.stop(), {'ready': False, 'state': 'stopping'})
        self.worker = WorkerSample(False, True, 112)
        self.assertFalse(self.health.ready())
        self.assertEqual(self.health.stop()['state'], 'stopping')
        self.assertEqual(self.shutdowns, [0])


if __name__ == '__main__':
    unittest.main()
