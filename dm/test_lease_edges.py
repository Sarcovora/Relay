"""Supplemental lease edge tests, written from contract.txt only.

Expiry is defined as now >= deadline, where deadline = claim time + lease.
Synthetic data and temporary SQLite files only.
"""

import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path

from relay_queue import Queue

URL = "https://www.instagram.com/reel/SYNTHETIC1/"
T0 = 1000
LEASE = 30
RETRY_DELAY = 10


class LeaseEdgeCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    @contextmanager
    def open_queue(self, name="queue.sqlite3"):
        queue = Queue(str(self.root / name))
        try:
            yield queue
        finally:
            queue.close()

    def enqueue(self, queue):
        return queue.enqueue("100000000000000001", URL, "synthetic note", T0)

    def claim(self, queue, job_id, now, attempt):
        job = queue.claim(now, lease=LEASE)
        self.assertIsNotNone(job, f"expected a claimable job at now={now}")
        self.assertEqual(job["id"], job_id)
        self.assertEqual(job["attempt"], attempt)
        return job

    def assert_status(self, queue, job_id, status):
        self.assertEqual(queue.get(job_id)["status"], status)


class ExactBoundaryTests(LeaseEdgeCase):
    def test_lease_is_live_one_second_before_deadline(self):
        with self.open_queue() as queue:
            job_id = self.enqueue(queue)
            job = self.claim(queue, job_id, T0, 1)
            now = T0 + LEASE - 1
            self.assertIsNone(queue.claim(now, lease=LEASE))
            self.assertIs(queue.finish(job_id, job["token"], "prepared", now), True)
            self.assert_status(queue, job_id, "prepared")

    def test_job_is_reclaimable_exactly_at_deadline(self):
        with self.open_queue() as queue:
            job_id = self.enqueue(queue)
            first = self.claim(queue, job_id, T0, 1)
            second = self.claim(queue, job_id, T0 + LEASE, 2)
            self.assertNotEqual(first["token"], second["token"])

    def test_default_lease_expires_exactly_at_thirty_seconds(self):
        with self.open_queue() as queue:
            job_id = self.enqueue(queue)
            self.assertIsNotNone(queue.claim(T0))
            self.assertIsNone(queue.claim(T0 + 29))
            second = queue.claim(T0 + 30)
            self.assertIsNotNone(second)
            self.assertEqual((second["id"], second["attempt"]), (job_id, 2))

    def test_finish_exactly_at_deadline_is_rejected_without_mutation(self):
        # Nobody has reclaimed the job, so only the deadline makes it stale.
        for status in ("prepared", "waiting", "retry"):
            with self.subTest(status=status):
                with self.open_queue(f"{status}.sqlite3") as queue:
                    job_id = self.enqueue(queue)
                    job = self.claim(queue, job_id, T0, 1)
                    before = queue.get(job_id)
                    deadline = T0 + LEASE
                    self.assertIs(
                        queue.finish(job_id, job["token"], status, deadline), False
                    )
                    self.assertEqual(queue.get(job_id), before)
                    self.claim(queue, job_id, deadline, 2)

    def test_old_token_cannot_finish_reclaimed_job(self):
        with self.open_queue() as queue:
            job_id = self.enqueue(queue)
            first = self.claim(queue, job_id, T0, 1)
            now = T0 + LEASE
            second = self.claim(queue, job_id, now, 2)
            self.assertIs(
                queue.finish(job_id, first["token"], "prepared", now + 1), False
            )
            self.assert_status(queue, job_id, "running")
            self.assertIs(
                queue.finish(job_id, second["token"], "prepared", now + 1), True
            )
            self.assert_status(queue, job_id, "prepared")


class MixedAttemptCapTests(LeaseEdgeCase):
    def test_every_mix_of_retry_and_expiry_stops_after_three_attempts(self):
        sequences = (
            ("retry", "expiry", "retry"),
            ("retry", "expiry", "expiry"),
            ("expiry", "retry", "retry"),
            ("expiry", "retry", "expiry"),
            ("retry", "retry", "expiry"),
            ("expiry", "expiry", "retry"),
        )
        for sequence in sequences:
            with self.subTest(sequence=sequence):
                with self.open_queue("-".join(sequence) + ".sqlite3") as queue:
                    self.check_sequence(queue, sequence)

    def check_sequence(self, queue, sequence):
        job_id = self.enqueue(queue)
        now = T0
        for attempt, outcome in enumerate(sequence, start=1):
            job = self.claim(queue, job_id, now, attempt)
            if outcome == "expiry":
                now += LEASE
                continue
            now += 1
            self.assertIs(queue.finish(job_id, job["token"], "retry", now), True)
            if attempt < 3:
                self.assert_status(queue, job_id, "retry")
                self.assertIsNone(queue.claim(now + RETRY_DELAY - 1, lease=LEASE))
            else:
                self.assert_status(queue, job_id, "waiting")
            now += RETRY_DELAY

        # Expiry may be recorded lazily, so claim before checking the status.
        self.assertIsNone(queue.claim(now, lease=LEASE))
        self.assert_status(queue, job_id, "waiting")
        self.assertIsNone(queue.claim(now + 10_000, lease=LEASE))
        self.assert_status(queue, job_id, "waiting")

    def test_attempt_count_survives_reopen_between_retry_and_expiry(self):
        with self.open_queue() as queue:
            job_id = self.enqueue(queue)
            job = self.claim(queue, job_id, T0, 1)
            self.assertIs(queue.finish(job_id, job["token"], "retry", T0 + 1), True)
        second_claim = T0 + 1 + RETRY_DELAY
        with self.open_queue() as queue:
            self.claim(queue, job_id, second_claim, 2)
        third_claim = second_claim + LEASE
        with self.open_queue() as queue:
            self.claim(queue, job_id, third_claim, 3)
        with self.open_queue() as queue:
            self.assertIsNone(queue.claim(third_claim + LEASE, lease=LEASE))
            self.assert_status(queue, job_id, "waiting")


class InvalidFinishStatusTests(LeaseEdgeCase):
    # "queued" and "running" are real job states but not valid finish inputs.
    INVALID = ("queued", "running", "done", "", "PREPARED", " prepared")

    def reject(self, queue, job_id, token, status, now):
        """Accept either contract-compatible rejection: False or ValueError."""
        try:
            result = queue.finish(job_id, token, status, now)
        except ValueError:
            return
        self.assertIs(result, False)

    def test_invalid_status_leaves_running_job_and_token_intact(self):
        for index, status in enumerate(self.INVALID):
            with self.subTest(status=status):
                with self.open_queue(f"intact-{index}.sqlite3") as queue:
                    job_id = self.enqueue(queue)
                    job = self.claim(queue, job_id, T0, 1)
                    before = queue.get(job_id)
                    self.assertEqual(before["status"], "running")
                    self.reject(queue, job_id, job["token"], status, T0 + 1)
                    self.assertEqual(queue.get(job_id), before)
                    self.assertIsNone(queue.claim(T0 + 2, lease=LEASE))
                    self.assertIs(
                        queue.finish(job_id, job["token"], "prepared", T0 + 3), True
                    )
                    self.assert_status(queue, job_id, "prepared")

    def test_invalid_status_does_not_move_deadline_or_attempt_count(self):
        for index, status in enumerate(self.INVALID):
            with self.subTest(status=status):
                name = f"deadline-{index}.sqlite3"
                with self.open_queue(name) as queue:
                    job_id = self.enqueue(queue)
                    job = self.claim(queue, job_id, T0, 1)
                    self.reject(queue, job_id, job["token"], status, T0 + 1)
                # Reopen so the check covers what was persisted.
                with self.open_queue(name) as queue:
                    self.assert_status(queue, job_id, "running")
                    self.assertIsNone(queue.claim(T0 + LEASE - 1, lease=LEASE))
                    self.claim(queue, job_id, T0 + LEASE, 2)


if __name__ == "__main__":
    unittest.main()
