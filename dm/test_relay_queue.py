import math
import os
import sqlite3
import stat
import tempfile
import threading
import unittest

from relay_queue import MAX_LEASE, MAX_NOTE_CHARS, Queue

REEL = "https://www.instagram.com/reel/SYNTH_1-a/"
SHARE = "https://www.instagram.com/share/SYNTH2"


class QueueTestCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        self.path = os.path.join(tmp.name, "queue.db")
        self.q = self.open()

    def open(self):
        q = Queue(self.path)
        self.addCleanup(q.close)
        return q

    def race(self, count, action):
        """Run action(queue, index) at once, each thread on its own connection."""
        queues = [self.open() for _ in range(count)]
        barrier = threading.Barrier(count)
        results, errors = [], []

        def run(index):
            try:
                barrier.wait(10)
                results.append(action(queues[index], index))
            except BaseException as exc:
                errors.append(exc)

        threads = [threading.Thread(target=run, args=(i,)) for i in range(count)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(60)
            self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        return results


class EnqueueTests(QueueTestCase):
    def test_replay_returns_original_even_after_restart_and_finish(self):
        job = self.q.enqueue("100", REEL, "first", 1)
        self.assertIs(type(job), int)
        self.assertEqual(self.q.enqueue("100", SHARE, "changed", 2), job)
        claimed = self.q.claim(3)
        self.assertTrue(self.q.finish(job, claimed["token"], "prepared", 4))
        self.q.close()
        q = self.open()
        self.assertEqual(q.enqueue("100", REEL, "first", 5), job)
        saved = q.get(job)
        self.assertEqual((saved["url"], saved["note"]), (REEL, "first"))
        self.assertEqual(saved["status"], "prepared")
        self.assertIsNone(q.claim(1000))

    def test_same_link_in_distinct_messages_keeps_both_notes(self):
        a = self.q.enqueue("1", REEL, "note a", 0)
        b = self.q.enqueue("2", REEL, "note b", 0)
        self.assertNotEqual(a, b)
        self.assertEqual(self.q.claim(0)["note"], "note a")
        self.assertEqual(self.q.claim(0)["note"], "note b")

    def test_note_is_inert_and_preserved_exactly(self):
        note = "'); DROP TABLE jobs; -- $(false)\n\x00 \U0001f600"
        job = self.q.enqueue("1", REEL, note, 0)
        self.assertEqual(self.q.get(job)["note"], note)

    def test_storage_failure_raises_and_can_be_retried(self):
        other = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(other.close)
        other.execute(
            "CREATE TRIGGER fail BEFORE INSERT ON jobs "
            "BEGIN SELECT RAISE(ABORT, 'synthetic failure'); END"
        )
        with self.assertRaises(sqlite3.Error):
            self.q.enqueue("1", REEL, "", 0)
        other.execute("DROP TRIGGER fail")
        job = self.q.enqueue("1", REEL, "", 0)
        self.assertEqual(self.q.claim(0)["id"], job)

    def test_lock_timeout_raises_instead_of_dropping(self):
        other = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(other.close)
        other.execute("BEGIN EXCLUSIVE")
        self.q._conn.execute("PRAGMA busy_timeout = 0")
        with self.assertRaises(sqlite3.OperationalError):
            self.q.enqueue("1", REEL, "", 0)
        other.execute("ROLLBACK")
        self.assertIsNotNone(self.q.enqueue("1", REEL, "", 0))


class ValidationTests(QueueTestCase):
    def test_bad_enqueue_input_raises_and_stores_nothing(self):
        good = ("1", REEL, "", 0)
        host = "https://www.instagram.com"
        bad = {
            0: [1, None, "", "a", "-1", " 1", "1\n", "\u0661", "1" * 21],
            1: [
                None, "", b"x", REEL + "?igsh=x", REEL + "#x", REEL + "\n",
                REEL.replace("https", "http"), host + "/p/CODE/",
                host + "/reel/", host + "/reel/a/b", host + "/reel/a%2f",
                host + ".example.test/reel/a/", host + "@example.test/reel/a/",
                host + "/reel/" + "a" * 65,
            ],
            2: [None, 3, b"x", "x" * (MAX_NOTE_CHARS + 1), "\ud800"],
            3: [None, "1", True, -1, math.nan, math.inf, 10**400],
        }
        for position, values in bad.items():
            for value in values:
                args = list(good)
                args[position] = value
                with self.subTest(position=position, value=repr(value)[:60]):
                    with self.assertRaises(ValueError):
                        self.q.enqueue(*args)
        self.assertIsNone(self.q.claim(0))

    def test_accepts_limits_and_both_url_forms(self):
        urls = (REEL, REEL[:-1], SHARE, SHARE + "/")
        for i, url in enumerate(urls):
            job = self.q.enqueue(str(i), url, "x" * MAX_NOTE_CHARS, 0.5)
            self.assertEqual(self.q.get(job)["url"], url)
        self.assertIsInstance(self.q.enqueue("9" * 20, REEL, "", 0), int)

    def test_bad_claim_finish_and_get_input_does_not_mutate(self):
        job = self.q.enqueue("1", REEL, "", 0)
        for lease in (0, -1, None, True, math.nan, math.inf, MAX_LEASE + 1):
            with self.subTest(lease=lease), self.assertRaises(ValueError):
                self.q.claim(0, lease)
        with self.assertRaises(ValueError):
            self.q.claim(math.nan)
        claimed = self.q.claim(0)
        self.assertEqual(claimed["attempt"], 1)
        token = claimed["token"]
        for args in (
            (job, token, "queued", 1), (job, token, None, 1),
            (job, token, [], 1), (job, None, "prepared", 1),
            (job, "x" * 1000, "prepared", 1), (True, token, "prepared", 1),
            (0, token, "prepared", 1), (2**63, token, "prepared", 1),
            (job, token, "prepared", math.inf),
        ):
            with self.subTest(args=repr(args)[:80]), self.assertRaises(ValueError):
                self.q.finish(*args)
        for value in (0, "1", True, 2**63):
            with self.subTest(job=value), self.assertRaises(ValueError):
                self.q.get(value)
        self.assertEqual(self.q.get(job)["status"], "running")
        self.assertTrue(self.q.finish(job, token, "prepared", 1))


class LifecycleTests(QueueTestCase):
    def test_claim_shape_and_fifo(self):
        self.assertIsNone(self.q.claim(0))
        ids = [self.q.enqueue(str(9 - i), REEL, str(i), 0) for i in range(3)]
        first = self.q.claim(0)
        self.assertEqual(
            set(first), {"id", "message_id", "url", "note", "token", "attempt"}
        )
        self.assertEqual((first["message_id"], first["attempt"]), ("9", 1))
        self.assertEqual(
            [first["id"], self.q.claim(0)["id"], self.q.claim(0)["id"]], ids
        )
        self.assertIsNone(self.q.claim(0))

    def test_terminal_statuses_and_double_finish(self):
        for message, status in (("1", "prepared"), ("2", "waiting")):
            job = self.q.enqueue(message, REEL, "", 0)
            self.assertEqual(self.q.get(job)["status"], "queued")
            token = self.q.claim(0)["token"]
            self.assertEqual(self.q.get(job)["status"], "running")
            self.assertFalse(self.q.finish(job, "wrong", status, 1))
            self.assertFalse(self.q.finish(job + 50, token, status, 1))
            self.assertEqual(self.q.get(job)["status"], "running")
            self.assertTrue(self.q.finish(job, token, status, 1))
            self.assertFalse(self.q.finish(job, token, "retry", 1))
            self.assertEqual(self.q.get(job)["status"], status)
            self.assertIsNone(self.q.claim(10_000))
        self.assertIsNone(self.q.get(999))

    def test_retry_delay_and_third_failure_waits(self):
        job = self.q.enqueue("1", REEL, "", 0)
        for attempt, now in ((1, 0), (2, 10), (3, 20)):
            if now:
                self.assertIsNone(self.q.claim(now - 0.001))
            claimed = self.q.claim(now)
            self.assertEqual(claimed["attempt"], attempt)
            self.assertTrue(self.q.finish(job, claimed["token"], "retry", now))
            expected = "waiting" if attempt == 3 else "retry"
            self.assertEqual(self.q.get(job)["status"], expected)
        self.assertIsNone(self.q.claim(10_000))

    def test_delayed_retry_does_not_block_later_job(self):
        a = self.q.enqueue("1", REEL, "", 0)
        b = self.q.enqueue("2", REEL, "", 0)
        self.q.finish(a, self.q.claim(0)["token"], "retry", 0)
        self.assertEqual(self.q.claim(1)["id"], b)

    def test_get_does_not_expose_token(self):
        job = self.q.enqueue("1", REEL, "", 0)
        token = self.q.claim(0)["token"]
        self.assertNotIn(token, self.q.get(job).values())


class ExpiryTests(QueueTestCase):
    def test_lease_boundary_rejects_stale_token_without_mutation(self):
        job = self.q.enqueue("1", REEL, "", 0)
        old = self.q.claim(0, 5)
        self.assertIsNone(self.q.claim(4.999))
        before = self.q.get(job)
        self.assertFalse(self.q.finish(job, old["token"], "prepared", 5))
        self.assertEqual(self.q.get(job), before)
        new = self.q.claim(5)
        self.assertEqual((new["id"], new["attempt"]), (job, 2))
        self.assertNotEqual(new["token"], old["token"])
        self.assertFalse(self.q.finish(job, old["token"], "prepared", 6))
        self.assertTrue(self.q.finish(job, new["token"], "prepared", 34.999))

    def test_third_expiry_waits_and_next_job_is_claimed(self):
        job = self.q.enqueue("1", REEL, "", 0)
        for now in (0, 30, 60):
            last = self.q.claim(now)
            self.assertEqual(last["id"], job)
        other = self.q.enqueue("2", REEL, "", 61)
        self.assertEqual(self.q.claim(90)["id"], other)
        self.assertEqual(self.q.get(job)["status"], "waiting")
        self.assertFalse(self.q.finish(job, last["token"], "prepared", 90))

    def test_failures_and_expiries_share_the_attempt_limit(self):
        job = self.q.enqueue("1", REEL, "", 0)
        self.q.finish(job, self.q.claim(0)["token"], "retry", 0)
        self.q.claim(10)
        last = self.q.claim(40)
        self.assertEqual(last["attempt"], 3)
        self.assertTrue(self.q.finish(job, last["token"], "retry", 41))
        self.assertEqual(self.q.get(job)["status"], "waiting")

    def test_expired_lease_is_recovered_after_restart(self):
        job = self.q.enqueue("1", REEL, "keep", 0)
        self.q.claim(0)
        self.q.close()
        claimed = self.open().claim(30)
        self.assertEqual((claimed["id"], claimed["note"]), (job, "keep"))


class RaceTests(QueueTestCase):
    def test_same_message_enqueued_once(self):
        ids = self.race(8, lambda q, i: q.enqueue("1", REEL, "", 0))
        self.assertEqual(len(ids), 8)
        self.assertEqual(len(set(ids)), 1)
        self.assertIsNotNone(self.q.claim(0))
        self.assertIsNone(self.q.claim(0))

    def test_distinct_messages_are_all_kept(self):
        ids = self.race(8, lambda q, i: q.enqueue(str(i), REEL, "", 0))
        self.assertEqual(len(set(ids)), 8)

    def test_one_job_has_one_claimant(self):
        self.q.enqueue("1", REEL, "", 0)
        results = self.race(8, lambda q, i: q.claim(0))
        self.assertEqual(sum(r is not None for r in results), 1)

    def test_expired_job_has_one_new_claimant(self):
        self.q.enqueue("1", REEL, "", 0)
        self.q.claim(0)
        winners = [r for r in self.race(8, lambda q, i: q.claim(30)) if r]
        self.assertEqual([w["attempt"] for w in winners], [2])

    def test_many_jobs_are_claimed_once_each(self):
        expected = {self.q.enqueue(str(i), REEL, "", 0) for i in range(8)}
        results = self.race(8, lambda q, i: q.claim(0)["id"])
        self.assertEqual(len(results), 8)
        self.assertEqual(set(results), expected)

    def test_one_finish_wins(self):
        job = self.q.enqueue("1", REEL, "", 0)
        token = self.q.claim(0)["token"]
        results = self.race(8, lambda q, i: q.finish(job, token, "retry", 1))
        self.assertEqual(results.count(True), 1)
        self.assertEqual(results.count(False), 7)

    def test_one_instance_shared_between_threads(self):
        ids = self.race(8, lambda _, i: self.q.enqueue(str(i), REEL, "", 0))
        self.assertEqual(len(set(ids)), 8)

    def test_simultaneous_first_open(self):
        path = os.path.join(self.dir, "fresh.db")

        def create(_, index):
            q = Queue(path)
            try:
                return q.enqueue(str(index), REEL, "", 0)
            finally:
                q.close()

        self.assertEqual(len(set(self.race(8, create))), 8)


class StorageTests(QueueTestCase):
    def mode(self, path):
        return stat.S_IMODE(os.stat(path).st_mode)

    def test_new_database_is_private_under_open_umask(self):
        path = os.path.join(self.dir, "umask.db")
        old = os.umask(0)
        try:
            q = Queue(path)
            self.addCleanup(q.close)
            q._conn.execute("BEGIN IMMEDIATE")
            q._conn.execute(
                "INSERT INTO jobs(message_id, url, note, created_at) "
                "VALUES ('1', 'x', '', 0)"
            )
            self.assertEqual(self.mode(path + "-journal"), 0o600)
            q._conn.execute("ROLLBACK")
        finally:
            os.umask(old)
        self.assertEqual(self.mode(path), 0o600)

    def test_loose_permissions_are_tightened_on_open(self):
        self.q.close()
        os.chmod(self.path, 0o644)
        self.open()
        self.assertEqual(self.mode(self.path), 0o600)

    def test_symlink_and_directory_are_refused(self):
        link = os.path.join(self.dir, "link.db")
        os.symlink(self.path, link)
        for path in (link, self.dir):
            with self.subTest(path=path), self.assertRaises(ValueError):
                Queue(path)

    def test_foreign_database_is_refused_unchanged(self):
        path = os.path.join(self.dir, "foreign.db")
        conn = sqlite3.connect(path)
        self.addCleanup(conn.close)
        conn.execute("CREATE TABLE other(x)")
        conn.commit()
        with self.assertRaises(ValueError):
            Queue(path)
        names = conn.execute("SELECT name FROM sqlite_master").fetchall()
        self.assertEqual(names, [("other",)])

    def test_close_is_idempotent_and_later_use_raises(self):
        self.q.close()
        self.q.close()
        with self.assertRaises(sqlite3.ProgrammingError):
            self.q.enqueue("1", REEL, "", 0)


if __name__ == "__main__":
    unittest.main()
