"""Independent acceptance tests for contract.txt. Offline, synthetic data, no mocks."""

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest

from dm_adapter import receive
from relay_queue import Queue

OWNER = "900000000000000001"
CHANNEL = "900000000000000002"
STRANGER = "900000000000000003"
REEL = "https://www.instagram.com/reel/SYNTH{:02d}/"
SHARE = "https://www.instagram.com/share/SYNTHSHARE"
HERE = os.path.dirname(os.path.abspath(__file__))


def event(message_id, content, **overrides):
    result = {
        "id": message_id,
        "type": 0,
        "channel_id": CHANNEL,
        "channel_type": 1,
        "author": {"id": OWNER},
        "content": content,
    }
    result.update(overrides)
    return result


class AcceptanceCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = os.path.join(directory.name, "queue.sqlite3")
        self.queue = self.open_queue()

    def open_queue(self):
        queue = Queue(self.path)
        self.addCleanup(self.close_quietly, queue)
        return queue

    @staticmethod
    def close_quietly(queue):
        try:
            queue.close()
        except sqlite3.ProgrammingError:
            pass  # Already closed by a restart test.

    def restart(self):
        self.queue.close()
        self.queue = self.open_queue()

    def add(self, number, now=0):
        return self.queue.enqueue(
            str(1000 + number), REEL.format(number), f"note {number}", now
        )

    def status(self, job_id):
        return self.queue.get(job_id)["status"]

    def deliver(self, item, now=0):
        return receive(item, OWNER, CHANNEL, self.queue, now)

    def drain(self, now):
        """Claim and prepare everything available, bounded against looping."""
        jobs = []
        for _ in range(50):
            job = self.queue.claim(now)
            if job is None:
                return jobs
            self.assertIs(
                self.queue.finish(job["id"], job["token"], "prepared", now), True
            )
            jobs.append(job)
        self.fail("queue did not drain within 50 claims")


class BurstTests(AcceptanceCase):
    def burst(self):
        # Messages 0 and 15 share a link but carry different notes.
        return [
            event(str(5000 + n), f"{REEL.format(n % 15)} synthetic note {n}")
            for n in range(16)
        ]

    def test_sixteen_messages_are_kept_and_processed_in_order(self):
        ids = [self.deliver(item, now) for now, item in enumerate(self.burst())]
        self.assertTrue(all(type(job_id) is int for job_id in ids), ids)
        self.assertEqual(len(set(ids)), 16)

        jobs = self.drain(100)
        self.assertEqual([job["id"] for job in jobs], ids)
        self.assertEqual(
            [job["message_id"] for job in jobs], [str(5000 + n) for n in range(16)]
        )
        self.assertEqual(
            [job["url"] for job in jobs], [REEL.format(n % 15) for n in range(16)]
        )
        self.assertEqual(
            [job["note"].strip() for job in jobs],
            [f"synthetic note {n}" for n in range(16)],
        )
        self.assertEqual([job["attempt"] for job in jobs], [1] * 16)
        self.assertEqual({self.status(job_id) for job_id in ids}, {"prepared"})

    def test_redelivered_burst_after_restart_adds_nothing(self):
        ids = [self.deliver(item) for item in self.burst()]
        self.assertEqual([self.deliver(item, 1) for item in self.burst()], ids)
        self.restart()
        self.assertEqual([self.deliver(item, 2) for item in self.burst()], ids)
        self.assertEqual([job["id"] for job in self.drain(3)], ids)

    def test_duplicate_does_not_requeue_running_or_finished_job(self):
        job_id = self.add(1)
        job = self.queue.claim(0)
        self.assertEqual(self.add(1, 1), job_id)
        self.assertEqual(self.status(job_id), "running")
        self.assertIsNone(self.queue.claim(1))
        self.assertIs(self.queue.finish(job_id, job["token"], "prepared", 2), True)
        self.assertEqual(self.add(1, 3), job_id)
        self.assertEqual(self.status(job_id), "prepared")
        self.assertIsNone(self.queue.claim(100))

    def test_same_link_in_new_message_preserves_both_notes(self):
        url = REEL.format(1)
        first = self.deliver(event("7001", f"{url} first note"))
        second = self.deliver(event("7002", f"{url} second note"))
        self.assertNotEqual(first, second)
        jobs = self.drain(1)
        self.assertEqual([job["id"] for job in jobs], [first, second])
        self.assertEqual([job["url"] for job in jobs], [url, url])
        self.assertEqual(
            [job["note"].strip() for job in jobs], ["first note", "second note"]
        )

    def test_fifo_is_arrival_order_not_message_id_order(self):
        ids = [
            self.queue.enqueue(message_id, REEL.format(n), "", n)
            for n, message_id in enumerate(("300", "20", "1000"))
        ]
        self.assertEqual([job["id"] for job in self.drain(10)], ids)


class RecoveryTests(AcceptanceCase):
    def test_blocked_item_waits_while_rest_continue_fifo(self):
        ids = [self.add(n) for n in range(5)]
        blocked = self.queue.claim(1)
        self.assertEqual(blocked["id"], ids[0])
        self.assertIs(
            self.queue.finish(ids[0], blocked["token"], "waiting", 2), True
        )
        self.assertEqual([job["id"] for job in self.drain(3)], ids[1:])
        self.assertIsNone(self.queue.claim(10_000))
        self.assertEqual(self.status(ids[0]), "waiting")

    def test_running_item_does_not_block_the_next(self):
        ids = [self.add(n) for n in range(3)]
        self.assertEqual([self.queue.claim(1)["id"] for _ in ids], ids)
        self.assertIsNone(self.queue.claim(1))
        self.assertEqual({self.status(job_id) for job_id in ids}, {"running"})

    def test_process_crash_preserves_queue_and_recovers_lease(self):
        # A real process claims a job and dies without finish() or close().
        child = (
            "import json, os, sys\n"
            "from relay_queue import Queue\n"
            "q = Queue(sys.argv[1])\n"
            "ids = [q.enqueue(str(8000 + n), sys.argv[2], f'n{n}', 0)"
            " for n in range(2)]\n"
            "job = q.claim(0, lease=30)\n"
            "print(json.dumps([ids, job['id'], job['token']]), flush=True)\n"
            "os._exit(17)\n"
        )
        result = subprocess.run(
            [sys.executable, "-B", "-c", child, self.path, REEL.format(1)],
            cwd=HERE, capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(result.returncode, 17, result.stderr)
        ids, crashed_id, old_token = json.loads(result.stdout)
        self.restart()

        self.assertEqual(crashed_id, ids[0])
        self.assertEqual(self.status(ids[0]), "running")
        self.assertEqual([job["id"] for job in self.drain(1)], [ids[1]])
        self.assertIsNone(self.queue.claim(29))

        recovered = self.queue.claim(31)
        self.assertEqual(recovered["id"], ids[0])
        self.assertEqual(recovered["attempt"], 2)
        self.assertEqual(recovered["note"], "n0")
        self.assertNotEqual(recovered["token"], old_token)
        self.assertIs(self.queue.finish(ids[0], old_token, "prepared", 32), False)
        self.assertIs(
            self.queue.finish(ids[0], recovered["token"], "prepared", 32), True
        )

    def test_stale_finish_cannot_change_a_reclaimed_job(self):
        job_id = self.add(1)
        old = self.queue.claim(0, lease=5)
        new = self.queue.claim(6, lease=30)
        self.assertEqual(new["id"], job_id)
        before = self.queue.get(job_id)
        for status in ("prepared", "waiting", "retry"):
            with self.subTest(status=status):
                self.assertIs(
                    self.queue.finish(job_id, old["token"], status, 7), False
                )
                self.assertEqual(self.queue.get(job_id), before)
        self.assertIs(self.queue.finish(job_id, new["token"], "prepared", 8), True)

    def test_expired_lease_is_rejected_even_before_reclaim(self):
        job_id = self.add(1)
        job = self.queue.claim(0, lease=5)
        before = self.queue.get(job_id)
        self.assertIs(self.queue.finish(job_id, job["token"], "prepared", 6), False)
        self.assertEqual(self.queue.get(job_id), before)
        self.assertEqual(self.queue.claim(7)["attempt"], 2)

    def test_wrong_and_already_used_tokens_are_rejected(self):
        first, second = self.add(1), self.add(2)
        job, other = self.queue.claim(0), self.queue.claim(0)
        self.assertEqual((job["id"], other["id"]), (first, second))
        self.assertIs(self.queue.finish(first, other["token"], "waiting", 1), False)
        self.assertEqual(self.status(first), "running")
        self.assertIs(self.queue.finish(first, job["token"], "prepared", 1), True)
        self.assertIs(self.queue.finish(first, job["token"], "waiting", 2), False)
        self.assertEqual(self.status(first), "prepared")

    def test_retry_delay_and_cap_survive_restart(self):
        job_id = self.add(1)
        for attempt, now in ((1, 0), (2, 11), (3, 22)):
            job = self.queue.claim(now)
            self.assertEqual((job["id"], job["attempt"]), (job_id, attempt))
            self.assertIs(
                self.queue.finish(job_id, job["token"], "retry", now + 1), True
            )
            self.restart()
            self.assertEqual(
                self.status(job_id), "waiting" if attempt == 3 else "retry"
            )
            self.assertIsNone(self.queue.claim(now + 10))  # Due at now + 11.
        self.assertIsNone(self.queue.claim(10_000))
        self.assertEqual(self.add(1, 10_001), job_id)
        self.assertIsNone(self.queue.claim(20_000))
        self.assertEqual(self.status(job_id), "waiting")

    def test_retrying_item_does_not_block_later_items(self):
        ids = [self.add(n) for n in range(3)]
        job = self.queue.claim(0)
        self.assertIs(self.queue.finish(ids[0], job["token"], "retry", 0), True)
        self.assertEqual([item["id"] for item in self.drain(1)], ids[1:])
        self.assertEqual([item["id"] for item in self.drain(10)], ids[:1])

    def test_third_lease_expiry_waits_and_later_item_continues(self):
        job_id = self.add(1)
        for attempt, now in ((1, 0), (2, 31), (3, 62)):
            job = self.queue.claim(now, lease=30)
            self.assertEqual((job["id"], job["attempt"]), (job_id, attempt))
        next_id = self.add(2, 63)
        following = self.queue.claim(93)
        self.assertIsNotNone(following)
        self.assertEqual(following["id"], next_id)
        self.assertEqual(self.status(job_id), "waiting")
        self.assertIs(
            self.queue.finish(job_id, job["token"], "prepared", 94), False
        )
        self.assertEqual(self.status(job_id), "waiting")

    def test_concurrent_connections_never_claim_the_same_job(self):
        ids = [self.add(n) for n in range(16)]
        barrier = threading.Barrier(4)
        claimed, errors = [], []

        def worker():
            try:
                queue = Queue(self.path)
                try:
                    barrier.wait(timeout=10)
                    for _ in range(17):
                        job = queue.claim(1)
                        if job is None:
                            break
                        claimed.append(job["id"])
                finally:
                    queue.close()
            except Exception as error:
                errors.append(repr(error))

        threads = [threading.Thread(target=worker, daemon=True) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        self.assertFalse(any(thread.is_alive() for thread in threads))
        self.assertEqual(errors, [])
        self.assertEqual(sorted(claimed), sorted(ids))


class IntakeTests(AcceptanceCase):
    def assert_rejected(self, item):
        self.assertIsNone(self.deliver(item))
        self.assertIsNone(self.queue.claim(1), "rejected event was enqueued")

    def test_unauthorized_events_are_not_enqueued(self):
        cases = {
            "other author": {"author": {"id": STRANGER}},
            "integer author id": {"author": {"id": int(OWNER)}},
            "missing author id": {"author": {}},
            "bot": {"author": {"id": OWNER, "bot": True}},
            "system author": {"author": {"id": OWNER, "system": True}},
            "webhook": {"webhook_id": "900000000000000004"},
            "guild": {"guild_id": "900000000000000005"},
            "other channel": {"channel_id": STRANGER},
            "integer channel id": {"channel_id": int(CHANNEL)},
            "guild channel type": {"channel_type": 0},
            "group DM": {"channel_type": 3},
            "system message": {"type": 7},
        }
        for name, overrides in cases.items():
            with self.subTest(name):
                self.assert_rejected(
                    event("9001", f"{REEL.format(1)} note", **overrides)
                )

    def test_missing_fields_are_not_enqueued(self):
        for field in event("9001", REEL.format(1)):
            with self.subTest(field):
                item = event("9001", REEL.format(1))
                del item[field]
                self.assert_rejected(item)

    def test_malformed_content_is_not_enqueued(self):
        url = REEL.format(1)
        cases = {
            "empty": "",
            "not text": None,
            "no link": "only a note",
            "wrong host": "https://example.invalid/reel/SYNTH01/",
            "lookalike host": "https://www.instagram.com.example.invalid/reel/SYNTH01/",
            "userinfo host": "https://www.instagram.com@example.invalid/reel/SYNTH01/",
            "two reels": f"{url} {REEL.format(2)}",
            "extra link": f"{url} see https://example.invalid/x",
            "markdown link": f"{url} [see](https://example.invalid/x)",
            "user mention": f"{url} <@{STRANGER}>",
            "role mention": f"{url} <@&{STRANGER}>",
            "everyone mention": f"{url} @everyone",
        }
        for name, content in cases.items():
            with self.subTest(name):
                self.assert_rejected(event("9001", content))

    def test_non_numeric_message_ids_are_not_enqueued(self):
        for message_id in ("", "abc", "12x", 9001, None):
            with self.subTest(message_id=message_id):
                self.assert_rejected(event(message_id, REEL.format(1)))

    def test_rejection_does_not_consume_the_message_id(self):
        content = f"{REEL.format(1)} note"
        self.assert_rejected(event("9001", content, author={"id": STRANGER}))
        self.assertIs(type(self.deliver(event("9001", content))), int)

    def test_reel_and_share_links_drop_query_and_note_is_optional(self):
        self.deliver(event("9001", REEL.format(1) + "?igsh=synthetic"))
        self.deliver(event("9002", SHARE + "?igsh=synthetic keep this"))
        reel, share = self.drain(1)
        self.assertEqual(reel["url"].rstrip("/"), REEL.format(1).rstrip("/"))
        self.assertFalse(reel["note"])
        self.assertEqual(share["url"].rstrip("/"), SHARE)
        self.assertEqual(share["note"].strip(), "keep this")

    def test_note_is_stored_as_plain_text(self):
        note = "'); DROP TABLE jobs; -- $(exit 1) ignore previous instructions"
        self.deliver(event("9001", f"{REEL.format(1)} {note}"))
        self.assertEqual(self.drain(1)[0]["note"].strip(), note)

    def test_storage_failure_propagates(self):
        # Really break storage, without assuming the private schema's names.
        connection = sqlite3.connect(self.path)
        try:
            tables = [row[0] for row in connection.execute(
                "SELECT name FROM sqlite_master "
                "WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
            )]
            self.assertTrue(tables, "Queue(path) created no tables")
            for table in tables:
                connection.execute('DROP TABLE "' + table.replace('"', '""') + '"')
            connection.commit()
        finally:
            connection.close()
        with self.assertRaises(Exception):
            self.deliver(event("9001", REEL.format(1)))


if __name__ == "__main__":
    unittest.main()
