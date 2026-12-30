"""Waiting-job recovery. Synthetic temporary fixtures only; no live data or network."""
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from unittest import mock

import bridge
import relay
import relay_queue
from relay_queue import MAX_ATTEMPTS, Queue

SHARE = 'https://www.instagram.com/share/SYNTH_{}'
REEL = 'https://www.instagram.com/reel/SYNTH_{}/'
NOTE = 'synthetic private note'
DRAFT = {'title': 'T', 'tags': ['cue'], 'outcome': 'O', 'next_step': 'N'}

# Frozen copy of the shipped v1 schema: deliberately not imported from relay_queue.
V1 = """
CREATE TABLE jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    message_id TEXT NOT NULL UNIQUE,
    url TEXT NOT NULL,
    note TEXT NOT NULL,
    created_at REAL NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued'
        CHECK (status IN ('queued', 'running', 'retry', 'prepared', 'waiting')),
    attempt INTEGER NOT NULL DEFAULT 0,
    available_at REAL,
    token TEXT,
    lease_expires REAL
)
"""


class Clock:
    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now


class Base(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = os.path.join(folder.name, 'queue.sqlite3')
        self.relay_path = os.path.join(folder.name, 'relay.sqlite3')

    def open(self):
        queue = Queue(self.path)
        self.addCleanup(queue.close)
        return queue

    def raw(self, sql, *args):
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute(sql, args).fetchall()

    def add(self, queue, number=1, note=NOTE, url=REEL):
        return queue.enqueue(str(number), url.format(number), note, 1)

    def park(self, queue, number=1, reason='no-analysis', **kwargs):
        job_id = self.add(queue, number, **kwargs)
        job = queue.claim(10)
        self.assertEqual(job['id'], job_id)
        self.assertTrue(queue.finish(job_id, job['token'], 'waiting', 11, reason))
        return job_id, job['token']


class Reasons(Base):
    def reasons(self, queue):
        return {j['id']: j['reason'] for j in queue.list_waiting()}

    def test_reason_survives_reopen(self):
        queue = self.open()
        job_id, _ = self.park(queue, reason='capture-rejected')
        queue.close()
        self.assertEqual(self.reasons(self.open()), {job_id: 'capture-rejected'})

    def test_positional_finish_without_reason(self):
        queue = self.open()
        job_id = self.add(queue)
        self.assertTrue(queue.finish(job_id, queue.claim(10)['token'], 'waiting', 11))
        self.assertEqual(self.reasons(queue), {job_id: 'unspecified'})

    def exhaust(self, queue, *reason):
        now = 10
        for _ in range(MAX_ATTEMPTS):
            job = queue.claim(now)
            self.assertEqual(queue.list_waiting(), [])
            self.assertTrue(queue.finish(job['id'], job['token'], 'retry', now + 1, *reason))
            now += 100

    def test_exhausted_retry_keeps_last_reason(self):
        queue = self.open()
        job_id = self.add(queue)
        self.exhaust(queue, 'analysis-failed')
        self.assertEqual(self.reasons(queue), {job_id: 'analysis-failed'})

    def test_exhausted_retry_without_reason(self):
        queue = self.open()
        job_id = self.add(queue)
        self.exhaust(queue)
        self.assertEqual(self.reasons(queue), {job_id: 'attempts-exhausted'})

    def test_expired_final_attempt(self):
        queue = self.open()
        job_id = self.add(queue)
        for attempt in range(MAX_ATTEMPTS):
            self.assertIsNotNone(queue.claim(attempt * 100, 30))
        self.assertIsNone(queue.claim(1000))
        self.assertEqual(queue.list_waiting(), [
            {'id': job_id, 'reason': 'lease-expired', 'attempt': MAX_ATTEMPTS, 'created_at': 1}])

    def test_unknown_reason_rejected_without_change(self):
        queue = self.open()
        job_id = self.add(queue)
        token = queue.claim(10)['token']
        for bad in (NOTE, '', 7, [], 'x' * 5000):
            with self.assertRaises(ValueError):
                queue.finish(job_id, token, 'waiting', 11, bad)
        self.assertEqual(queue.get(job_id)['status'], 'running')

    def test_database_itself_bounds_reasons(self):
        queue = self.open()
        self.park(queue)
        with closing(sqlite3.connect(self.path)) as db:
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute('UPDATE jobs SET reason = ?', (NOTE,))

    def test_only_waiting_jobs_carry_a_reason(self):
        queue = self.open()
        for number, status in ((1, 'prepared'), (2, 'retry')):
            job_id = self.add(queue, number)
            token = queue.claim(10)['token']
            self.assertTrue(queue.finish(job_id, token, status, 11, 'no-analysis'))
        self.assertEqual(self.raw('SELECT DISTINCT reason FROM jobs'), [(None,)])

    def test_list_has_no_raw_text_and_is_ordered(self):
        queue = self.open()
        ids = [self.park(queue, n)[0] for n in (71234567, 71234568)]
        self.add(queue, 71234569)
        found = queue.list_waiting()
        self.assertEqual([j['id'] for j in found], ids)
        for job in found:
            self.assertEqual(set(job), {'id', 'reason', 'attempt', 'created_at'})
        for secret in (NOTE, 'SYNTH', 'instagram', '7123456'):
            self.assertNotIn(secret, repr(found))


class Requeue(Base):
    def test_requeue_preserves_input_and_restores_every_attempt(self):
        queue = self.open()
        note = 'é' * relay_queue.MAX_NOTE_CHARS
        job_id, old_token = self.park(queue, note=note)
        self.assertIs(queue.requeue(job_id, 20), True)
        self.assertEqual(queue.list_waiting(), [])
        queue.close()
        queue = self.open()
        self.assertEqual(queue.get(job_id), {
            'id': job_id, 'message_id': '1', 'url': REEL.format(1), 'note': note,
            'status': 'queued', 'attempt': 0})
        self.assertEqual(self.add(queue, note='replay'), job_id)
        job = queue.claim(20)
        self.assertEqual((job['id'], job['attempt'], job['note']), (job_id, 1, note))
        self.assertFalse(queue.finish(job_id, old_token, 'prepared', 21))
        self.assertTrue(queue.finish(job_id, job['token'], 'retry', 21))
        self.assertEqual(queue.claim(100)['attempt'], 2)
        self.assertEqual(queue.claim(200)['attempt'], 3)
        self.assertIsNone(queue.claim(300))

    def test_only_waiting_jobs(self):
        queue = self.open()
        job_id = self.add(queue)
        columns = 'SELECT * FROM jobs'

        def refused():
            before = self.raw(columns)
            self.assertIs(queue.requeue(job_id, 20), False)
            self.assertEqual(self.raw(columns), before)

        refused()  # queued
        token = queue.claim(10)['token']
        refused()  # running
        queue.finish(job_id, token, 'retry', 11)
        refused()  # retry
        queue.finish(job_id, queue.claim(50)['token'], 'prepared', 51)
        refused()  # prepared
        self.assertIs(queue.requeue(999, 20), False)

    def test_second_requeue_is_refused(self):
        queue = self.open()
        job_id, _ = self.park(queue)
        self.assertTrue(queue.requeue(job_id, 20))
        self.assertFalse(queue.requeue(job_id, 20))

    def test_invalid_input(self):
        queue = self.open()
        job_id, _ = self.park(queue)
        for args in ((0, 1), (True, 1), ('1', 1), (job_id, -1), (job_id, float('nan')), (job_id, None)):
            with self.assertRaises(ValueError):
                queue.requeue(*args)
        self.assertEqual(queue.get(job_id)['status'], 'waiting')


class Migration(Base):
    def build(self, schema=V1, version=1, extra=()):
        with closing(sqlite3.connect(self.path)) as db:
            db.execute(schema)
            for statement in extra:
                db.execute(statement)
            db.execute(f'PRAGMA user_version = {version}')
            db.commit()

    def fill(self):
        with closing(sqlite3.connect(self.path)) as db:
            db.executemany('INSERT INTO jobs VALUES (?,?,?,?,?,?,?,?,?,?)', [
                (1, '1', REEL.format(1), NOTE, 1, 'queued', 0, None, None, None),
                (2, '2', REEL.format(2), NOTE, 2, 'running', 2, None, 'tok', 500),
                (3, '3', REEL.format(3), NOTE, 3, 'retry', 1, 900, None, None),
                (4, '4', REEL.format(4), NOTE, 4, 'prepared', 1, None, None, None),
                (5, '5', REEL.format(5), 'n' * 4000, 5, 'waiting', 3, None, None, None),
                (9, '9', REEL.format(9), NOTE, 9, 'prepared', 1, None, None, None)])
            db.execute('DELETE FROM jobs WHERE id = 9')
            db.commit()

    COLUMNS = ('SELECT id, message_id, url, note, created_at, status, attempt, '
               'available_at, token, lease_expires FROM jobs ORDER BY id')

    def test_v1_rows_survive(self):
        self.build()
        self.fill()
        before = self.raw(self.COLUMNS)
        queue = self.open()
        self.assertEqual(self.raw(self.COLUMNS), before)
        self.assertEqual(self.raw('PRAGMA user_version'), [(3,)])
        self.assertEqual(self.raw('PRAGMA integrity_check'), [('ok',)])
        self.assertEqual(queue.list_waiting(), [
            {'id': 5, 'reason': 'unspecified', 'attempt': 3, 'created_at': 5}])
        self.assertTrue(queue.finish(2, 'tok', 'prepared', 499))  # A live lease still works.
        self.assertTrue(queue.requeue(5, 20))
        self.assertEqual(queue.get(5)['note'], 'n' * 4000)
        self.assertEqual(self.add(queue, 10), 10)  # Deleted ids are still never reused.

    def test_v2_can_park_missing_captions_without_losing_jobs(self):
        self.build()
        self.fill()
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("ALTER TABLE jobs ADD COLUMN reason TEXT CHECK (reason IN "
                       "('unspecified', 'attempts-exhausted', 'lease-expired', 'link-unavailable', "
                       "'capture-rejected', 'no-analysis', 'analysis-failed', 'sources-changed'))")
            db.execute("UPDATE jobs SET reason='no-analysis' WHERE id=5")
            db.execute('PRAGMA user_version=2')
            db.commit()
        before = self.raw('SELECT * FROM jobs ORDER BY id')
        queue = self.open()
        self.assertEqual(self.raw('SELECT * FROM jobs ORDER BY id'), before)
        job = queue.claim(10)
        self.assertTrue(queue.finish(job['id'], job['token'], 'waiting', 11, 'missing-captions'))
        self.assertEqual(self.raw('SELECT reason FROM jobs WHERE id=1'), [('missing-captions',)])
        self.assertEqual(self.add(queue, 10), 10)
        self.assertEqual(self.open().get(1)['status'], 'waiting')

    def test_migration_is_not_repeated(self):
        self.build()
        self.fill()
        self.open().close()
        before = self.raw('SELECT * FROM jobs')
        self.open()
        self.assertEqual(self.raw('SELECT * FROM jobs'), before)

    def test_migrated_and_fresh_schemas_match(self):
        self.build()
        self.open().close()
        sql = 'SELECT type, name, sql FROM sqlite_master ORDER BY name'
        migrated = self.raw(sql)
        os.unlink(self.path)
        self.open().close()
        self.assertEqual(self.raw(sql), migrated)

    def test_unexpected_v1_schema_is_untouched(self):
        cases = {
            'missing column': (V1.replace('    token TEXT,\n', ''), ()),
            'missing check': (V1.replace("'prepared', ", ''), ()),
            'other table': ('CREATE TABLE other (id)', ()),
            'extra table': (V1, ('CREATE TABLE other (id)',)),
            'trigger': (V1, ('CREATE TRIGGER t AFTER INSERT ON jobs BEGIN DELETE FROM jobs; END',)),
        }
        for name, (schema, extra) in cases.items():
            with self.subTest(name):
                self.build(schema, extra=extra)
                with open(self.path, 'rb') as f:
                    before = f.read()
                with self.assertRaises(ValueError):
                    self.open()
                with open(self.path, 'rb') as f:
                    self.assertEqual(f.read(), before)
                os.unlink(self.path)

    def test_unknown_version_is_refused(self):
        self.build(version=99)
        with self.assertRaises(ValueError):
            self.open()

    def test_interrupted_migration_rolls_back(self):
        self.build()
        self.fill()
        before = self.raw('SELECT * FROM jobs')
        steps = relay_queue._MIGRATE_V2
        with mock.patch.object(relay_queue, '_MIGRATE_V2', (*steps, 'SELECT * FROM missing')):
            with self.assertRaises(sqlite3.Error):
                self.open()
        self.assertEqual(self.raw('SELECT * FROM jobs'), before)
        self.assertEqual(self.raw('PRAGMA user_version'), [(1,)])
        self.assertEqual(len(self.open().list_waiting()), 1)


class Bridge(Base):
    def setUp(self):
        super().setUp()
        self.queue = self.open()
        self.db = relay.open_db(self.relay_path)
        self.addCleanup(self.db.close)
        self.clock = Clock()

    def run_one(self, **kwargs):
        return bridge.process_one(self.queue, self.db, clock=self.clock, **kwargs)

    def captures(self):
        return self.db.execute('SELECT count(*) FROM captures').fetchone()[0]

    def test_slow_resolver_captures_nothing(self):
        for elapsed in (300, 301):
            with self.subTest(elapsed):
                self.add(self.queue, elapsed, url=SHARE)

                def resolver(url):
                    self.clock.now += elapsed
                    return REEL.format(1)
                analyzer = mock.Mock()
                result = self.run_one(resolver=resolver, analyzer=analyzer, lease=300)
                self.assertEqual((result['status'], result['reason'], result['capture']),
                                 ('stale', 'lease-expired', None))
                self.assertEqual(self.captures(), 0)
                analyzer.assert_not_called()

    def test_slow_resolver_does_not_disturb_new_owner(self):
        job_id = self.add(self.queue, url=SHARE)
        owner = {}

        def resolver(url):
            self.clock.now += 301
            owner.update(self.queue.claim(self.clock.now, 300))
            return REEL.format(1)
        self.assertEqual(self.run_one(resolver=resolver)['status'], 'stale')
        self.assertEqual(self.captures(), 0)
        self.assertTrue(self.queue.finish(job_id, owner['token'], 'prepared', self.clock.now + 1))

    def test_resolver_within_lease_still_captures(self):
        self.add(self.queue, url=SHARE)

        def resolver(url):
            self.clock.now += 299
            return REEL.format(1)
        result = self.run_one(resolver=resolver, analyzer=lambda _: DRAFT)
        self.assertEqual((result['status'], result['reason']), ('prepared', 'analyzed'))
        self.assertEqual(self.captures(), 1)

    def test_oversized_note_is_retained_and_recoverable(self):
        note = 'n' * 501  # Accepted by the queue, refused by Relay.
        job_id = self.add(self.queue, note=note)
        for _ in range(2):
            result = self.run_one(analyzer=lambda _: DRAFT)
            self.assertEqual((result['status'], result['reason']), ('waiting', 'capture-rejected'))
            self.assertEqual(self.queue.get(job_id)['note'], note)
            self.assertEqual(self.captures(), 0)
            self.assertEqual(self.queue.list_waiting()[0]['reason'], 'capture-rejected')
            self.assertTrue(self.queue.requeue(job_id, self.clock.now))

    def test_no_analysis_then_requeue_prepares_without_duplicates(self):
        job_id = self.add(self.queue)
        self.assertEqual(self.run_one()['status'], 'waiting')
        self.assertEqual(self.queue.list_waiting()[0]['reason'], 'no-analysis')
        self.assertTrue(self.queue.requeue(job_id, self.clock.now))
        self.assertEqual(self.run_one(analyzer=lambda _: DRAFT)['status'], 'prepared')
        self.assertEqual(self.queue.list_waiting(), [])
        self.assertEqual(self.captures(), 1)
        self.assertEqual(self.db.execute('SELECT count(*) FROM sources').fetchone()[0], 1)

    def test_exhausted_failures_record_a_code_not_the_error(self):
        def fail(_):
            raise RuntimeError(NOTE)
        cases = ((1, SHARE, {'resolver': fail}, 'link-unavailable'),
                 (2, REEL, {'analyzer': fail}, 'analysis-failed'))
        for number, url, kwargs, reason in cases:
            with self.subTest(reason):
                job_id = self.add(self.queue, number, url=url)
                statuses = []
                for _ in range(MAX_ATTEMPTS):
                    statuses.append(self.run_one(**kwargs)['status'])
                    self.clock.now += 100
                self.assertEqual(statuses, ['retry'] * (MAX_ATTEMPTS - 1) + ['waiting'])
                found = {j['id']: j['reason'] for j in self.queue.list_waiting()}
                self.assertEqual(found[job_id], reason)

    def test_every_bridge_failure_code_is_storable(self):
        for reason in ('link-unavailable', 'capture-rejected', 'no-analysis',
                       'analysis-failed', 'lease-expired', 'sources-changed'):
            self.assertIn(reason, relay_queue.REASONS)


class Unchanged(Base):
    """Existing behavior; these pass before and after the change."""

    def test_queue_lifecycle(self):
        queue = self.open()
        job_id = self.add(queue)
        self.assertEqual(self.add(queue, note='replay'), job_id)
        job = queue.claim(10, 30)
        self.assertEqual(set(job), {'id', 'message_id', 'url', 'note', 'attempt', 'token'})
        self.assertIsNone(queue.claim(39))
        self.assertFalse(queue.finish(job_id, job['token'], 'prepared', 40))
        self.assertFalse(queue.finish(job_id, 'wrong', 'prepared', 11))
        self.assertTrue(queue.finish(job_id, job['token'], 'retry', 11))
        self.assertIsNone(queue.claim(20))
        job = queue.claim(21)
        self.assertEqual(job['attempt'], 2)
        self.assertTrue(queue.finish(job_id, job['token'], 'waiting', 22))
        self.assertIsNone(queue.claim(9999))
        self.assertEqual(queue.get(job_id), {
            'id': job_id, 'message_id': '1', 'url': REEL.format(1), 'note': NOTE,
            'status': 'waiting', 'attempt': 2})
        self.assertEqual(os.stat(self.path).st_mode & 0o777, 0o600)

    def test_slow_analyzer_is_stale(self):
        clock = Clock()
        queue = self.open()
        self.add(queue)

        def analyzer(_):
            clock.now += 301
            return DRAFT
        with closing(relay.open_db(self.relay_path)) as db:
            result = bridge.process_one(queue, db, analyzer=analyzer, clock=clock)
            self.assertEqual((result['status'], result['reason']), ('stale', 'lease-expired'))
            self.assertEqual(db.execute(
                "SELECT count(*) FROM analyses WHERE producer != 'template'").fetchone()[0], 0)


if __name__ == '__main__':
    unittest.main()
