"""Selection publication locking, using only fictional in-memory API rows."""
from contextlib import contextmanager
import copy
from pathlib import Path
import sys
import threading
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import engines


def rows():
    return [engines.model_row('fictional-orbit', 'Orbit', ['gentle', 'steady'])]


def available_to_another_thread(lock):
    result = []

    def try_lock():
        acquired = lock.acquire(blocking=False)
        result.append(acquired)
        if acquired:
            lock.release()

    thread = threading.Thread(target=try_lock, daemon=True)
    thread.start()
    thread.join(5)
    if thread.is_alive():
        raise AssertionError('The lock probe did not finish.')
    return result == [True]


class SelectionContextTests(unittest.TestCase):
    def catalog(self, hook=None):
        return engines.Catalog({}, rows, clock=lambda: 1000, selection_context=hook)

    def select(self, catalog, save):
        return catalog.select('api', 'fictional-orbit', 'steady', save)

    def test_default_context_keeps_existing_callers_compatible(self):
        catalog = engines.Catalog({}, rows, lambda: 1000)
        saved = []
        choice = self.select(catalog, saved.append)
        self.assertEqual(saved, [choice])
        self.assertEqual(catalog.choice, choice)
        self.assertEqual(catalog.generation, 1)

    def test_context_holds_engine_and_officer_locks_across_save_publish_and_generation(self):
        officer = threading.RLock()
        seen = []
        routing_revision = []

        @contextmanager
        def selection():
            self.assertFalse(available_to_another_thread(catalog.lock))
            with officer:
                seen.append(('enter', catalog.choice, catalog.generation))
                yield
                self.assertFalse(available_to_another_thread(catalog.lock))
                self.assertFalse(available_to_another_thread(officer))
                seen.append(('exit', copy.deepcopy(catalog.choice), catalog.generation))
                routing_revision.append(1)

        catalog = self.catalog(selection)

        def save(choice):
            self.assertFalse(available_to_another_thread(catalog.lock))
            self.assertFalse(available_to_another_thread(officer))
            self.assertEqual(catalog.generation, 0)
            self.assertIsNone(catalog.choice)
            seen.append(('save', copy.deepcopy(choice), catalog.generation))

        choice = self.select(catalog, save)
        self.assertEqual([item[0] for item in seen], ['enter', 'save', 'exit'])
        self.assertEqual(seen[2], ('exit', choice, 1))
        self.assertEqual(routing_revision, [1])
        self.assertTrue(available_to_another_thread(officer))
        self.assertTrue(available_to_another_thread(catalog.lock))

    def test_refused_context_does_not_save_or_publish(self):
        @contextmanager
        def refuse():
            raise ValueError('Fictional publication refused.')
            yield

        catalog = self.catalog(refuse)
        saved = []
        with self.assertRaisesRegex(ValueError, 'publication refused'):
            self.select(catalog, saved.append)
        self.assertEqual(saved, [])
        self.assertIsNone(catalog.choice)
        self.assertEqual(catalog.generation, 0)

    def test_save_failure_exits_context_without_publishing_or_advancing_routing(self):
        entered, exited, advanced = [], [], []

        @contextmanager
        def selection():
            entered.append(True)
            try:
                yield
            except OSError:
                exited.append(True)
                raise
            else:
                advanced.append(True)

        catalog = self.catalog(selection)

        def fail(choice):
            raise OSError('Fictional save failed.')

        with self.assertRaisesRegex(OSError, 'save failed'):
            self.select(catalog, fail)
        self.assertEqual(entered, [True])
        self.assertEqual(exited, [True])
        self.assertEqual(advanced, [])
        self.assertIsNone(catalog.choice)
        self.assertEqual(catalog.generation, 0)

    def test_stop_and_refresh_never_enter_selection_context(self):
        @contextmanager
        def forbidden():
            self.fail('Stop and refresh must not enter the selection gate.')
            yield

        catalog = self.catalog(forbidden)
        catalog.refresh('api', force=True)
        catalog.stop('api', engines.EngineFailure('allowance'))
        catalog.refresh('api', force=True)
        self.assertEqual(catalog.generation, 0)
        self.assertIsNone(catalog.choice)

    def test_prepare_fallback_waits_before_save_and_publish_without_advancing_generation(self):
        offered = rows()
        catalog = engines.Catalog({}, lambda: offered, clock=lambda: 1000)
        original = self.select(catalog, lambda choice: None)
        generation = catalog.generation
        offered = [engines.model_row('fictional-orbit', 'Orbit', ['gentle'])]
        catalog.refresh('api', force=True)
        entered, release, saved = (threading.Event() for _ in range(3))
        result, errors, published = [], [], []

        @contextmanager
        def selection():
            self.assertFalse(available_to_another_thread(catalog.lock))
            entered.set()
            if not release.wait(5):
                raise AssertionError('The fallback selection gate was not released.')
            yield
            published.append((copy.deepcopy(catalog.choice), catalog.generation))

        catalog.selection_context = selection

        def prepare():
            try:
                result.append(catalog.prepare(lambda choice: saved.set()))
            except BaseException as error:
                errors.append(error)

        thread = threading.Thread(target=prepare, daemon=True)
        thread.start()
        try:
            self.assertTrue(entered.wait(5), 'The effort fallback did not enter the gate.')
            self.assertFalse(saved.is_set(), 'The fallback was saved before the gate became idle.')
            self.assertEqual(catalog.choice, original)
            self.assertEqual(catalog.generation, generation)
        finally:
            release.set()
            thread.join(5)
        self.assertFalse(thread.is_alive(), 'The effort fallback deadlocked.')
        self.assertEqual(errors, [])
        self.assertTrue(saved.is_set())
        self.assertEqual(result[0][0]['effort'], 'gentle')
        self.assertEqual(result[0][1], generation)
        self.assertEqual(published, [(catalog.choice, generation)])

    def test_prepare_unchanged_choice_does_not_enter_selection_context(self):
        catalog = self.catalog()
        original = self.select(catalog, lambda choice: None)

        @contextmanager
        def forbidden():
            self.fail('An unchanged prepared selection must not enter the gate.')
            yield

        catalog.selection_context = forbidden
        choice, generation = catalog.prepare(lambda value: self.fail('No changed choice may be saved.'))
        self.assertEqual(choice, original)
        self.assertEqual(generation, 1)

    def test_wait_precedes_save_and_gate_only_writer_can_finish_without_deadlock(self):
        officer = threading.RLock()
        condition = threading.Condition()
        in_flight = [True]
        waiting, finish_writer, writer_done, saved = (threading.Event() for _ in range(4))
        errors, revisions = [], []

        @contextmanager
        def selection():
            with officer:
                with condition:
                    while in_flight[0]:
                        waiting.set()
                        condition.wait()
                yield
                revisions.append(catalog.generation)

        catalog = self.catalog(selection)

        def writer():
            try:
                if not finish_writer.wait(5):
                    raise AssertionError('The fixture writer was not released.')
                # Publication completion takes only the gate, never either of
                # the two locks held by the waiting selection setter.
                with condition:
                    in_flight[0] = False
                    condition.notify_all()
                writer_done.set()
            except BaseException as error:
                errors.append(error)

        def select():
            try:
                self.select(catalog, lambda choice: saved.set())
            except BaseException as error:
                errors.append(error)

        writer_thread = threading.Thread(target=writer, daemon=True)
        setter_thread = threading.Thread(target=select, daemon=True)
        writer_thread.start()
        setter_thread.start()
        try:
            self.assertTrue(waiting.wait(5), 'The setter never waited for publication.')
            self.assertFalse(saved.is_set(), 'The selection was saved before the gate became idle.')
            self.assertFalse(available_to_another_thread(catalog.lock))
            self.assertFalse(available_to_another_thread(officer))
        finally:
            finish_writer.set()
            writer_thread.join(5)
            setter_thread.join(5)
        self.assertFalse(writer_thread.is_alive(), 'The fixture writer deadlocked.')
        self.assertFalse(setter_thread.is_alive(), 'The selection setter deadlocked.')
        self.assertEqual(errors, [])
        self.assertTrue(writer_done.is_set())
        self.assertTrue(saved.is_set())
        self.assertEqual(catalog.generation, 1)
        self.assertEqual(revisions, [1])


if __name__ == '__main__':
    unittest.main()
