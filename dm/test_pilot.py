"""Offline pilot rehearsal: DM event -> receipt -> durable queue -> bridge -> Relay.

Real SQLite files in a TemporaryDirectory; synthetic DMs; injected resolver, analyzer and clock.
"""
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

import bridge
import receipts
import relay
from relay_queue import MAX_ATTEMPTS, RETRY_DELAY, Queue

OWNER, STRANGER, CHANNEL = '1001', '2002', '3003'
SHARE = 'https://www.instagram.com/share/'
REEL = 'https://www.instagram.com/reel/'
NOTE = 'Try this softbox setup, side key first'
DRAFT = {'title': 'Lighting study', 'tags': ['lighting'],
         'outcome': 'Shoot a baseline, then a side key.', 'next_step': 'Compare shadow detail.'}


def dm(message_id, content, **changes):
    """A synthetic DM whose metadata the adapter has already verified."""
    return {'id': message_id, 'type': 0, 'channel_id': CHANNEL, 'channel_type': 1,
            'author': {'id': OWNER, 'bot': False}, 'content': content, **changes}


class PilotTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.queue_path = Path(temp.name) / 'queue.sqlite3'
        self.now = 1_000.0
        self.resolved, self.analyzed = [], []
        # Any attempt to reach the network fails the test.
        guard = mock.patch('socket.socket', side_effect=AssertionError('network used'))
        guard.start()
        self.addCleanup(guard.stop)
        self.queue = Queue(self.queue_path)
        self.addCleanup(lambda: self.queue.close())  # Whichever queue is current by then.
        self.db = relay.open_db(Path(temp.name) / 'relay.sqlite3')
        self.addCleanup(self.db.close)

    def restart(self):
        self.queue.close()
        self.queue = Queue(self.queue_path)

    def intake(self, event):
        return receipts.intake(event, OWNER, CHANNEL, self.queue, self.now)

    def stored(self):
        """Read committed jobs through an independent connection."""
        with closing(sqlite3.connect(self.queue_path)) as conn:
            return conn.execute('SELECT id, message_id, url, note, status FROM jobs ORDER BY id').fetchall()

    def resolver(self, url):
        self.resolved.append(url)
        code = url.rsplit('/', 1)[-1]
        if code.startswith('blocked'): raise PermissionError('synthetic login wall')
        return f'{REEL}{code}_real/'

    def analyzer(self, request):
        self.analyzed.append(request)
        return dict(DRAFT)

    def process(self, resolver=None, analyzer=None):
        return bridge.process_one(self.queue, self.db, resolver=resolver or self.resolver,
                                  analyzer=analyzer, clock=lambda: self.now)

    def count(self, table):
        return self.db.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0]


class ReceiptTests(PilotTest):
    def test_receipt_follows_durable_commit(self):
        receipt = self.intake(dm('501', f'{NOTE} {SHARE}abc'))
        self.assertEqual(receipt, {'status': 'queued', 'message_id': '501', 'job_id': receipt['job_id']})
        self.assertLessEqual(len(json.dumps(receipt)), receipts.MAX_RECEIPT)
        expected = [(receipt['job_id'], '501', SHARE + 'abc', NOTE, 'queued')]
        # Another connection sees the job while the writer is still open, so close() did not save it.
        self.assertEqual(self.stored(), expected)
        self.restart()
        job = self.queue.get(receipt['job_id'])
        self.assertEqual((job['id'], job['message_id'], job['url'], job['note'], job['status']), expected[0])

    def test_storage_failure_yields_no_receipt(self):
        with closing(sqlite3.connect(self.queue_path)) as conn:
            conn.execute("CREATE TRIGGER fail BEFORE INSERT ON jobs "
                         "BEGIN SELECT RAISE(ABORT, 'synthetic failure'); END")
            conn.commit()
        with self.assertRaises(sqlite3.Error):
            self.intake(dm('502', SHARE + 'abc'))
        self.assertEqual(self.stored(), [])

    def test_duplicate_after_restart_has_same_receipt(self):
        first = self.intake(dm('510', f'{NOTE} {SHARE}abc'))
        self.restart()
        self.now += 60
        # Same message id with different content: the original must win.
        self.assertEqual(self.intake(dm('510', f'edited later {SHARE}other')), first)
        self.assertEqual(self.stored(), [(first['job_id'], '510', SHARE + 'abc', NOTE, 'queued')])
        fresh = self.intake(dm('511', SHARE + 'abc'))
        self.assertEqual(fresh['message_id'], '511')
        self.assertNotEqual(fresh['job_id'], first['job_id'])

    def test_unauthorized_is_silent(self):
        cases = {
            'stranger': {'author': {'id': STRANGER, 'bot': False}},
            'bot': {'author': {'id': OWNER, 'bot': True}},
            'guild': {'guild_id': '4004'},
            'webhook': {'webhook_id': '5005'},
            'not a DM channel': {'channel_type': 0},
            'other channel': {'channel_id': '6006'},
        }
        for name, changes in cases.items():
            for content in (SHARE + 'abc', 'not a link'):  # Invalid input must not draw a reply either.
                with self.subTest(name, content=content):
                    self.assertIsNone(self.intake(dm('520', content, **changes)))
        self.assertEqual(self.stored(), [])

    def test_invalid_owner_input_is_rejected(self):
        cases = {
            'no link': 'private words only',
            'wrong host': 'https://example.com/reel/abc',
            'two links': f'{SHARE}abc {SHARE}def',
            'mention': f'{SHARE}abc @everyone',
            'post, not reel': 'https://www.instagram.com/p/abc/',
            'truncated share': SHARE + 'reel/',
            'long note': 'x' * 600 + f' {SHARE}abc',
            'empty': '',
        }
        for number, (name, content) in enumerate(cases.items(), 530):
            with self.subTest(name):
                receipt = self.intake(dm(str(number), content))
                self.assertEqual(receipt, {'status': 'rejected', 'message_id': str(number), 'job_id': None,
                                           'code': 'invalid_input', 'help': receipts.HELP})
                self.assertLessEqual(len(json.dumps(receipt)), receipts.MAX_RECEIPT)
        self.assertEqual(self.stored(), [])


class RecoveryTests(PilotTest):
    def check_recovered(self, job_id):
        """The job is prepared, with one capture that holds the original note once."""
        self.assertEqual(self.stored(), [(job_id, '601', SHARE + 'abc', NOTE, 'prepared')])
        self.assertEqual(self.queue.list_waiting(), [])
        (item,) = relay.items(self.db)
        self.assertEqual((item['url'], item['note'], item['state'], item['title']),
                         (REEL + 'abc_real/', NOTE, 'prepared', DRAFT['title']))
        self.assertEqual([(s['kind'], s['body']) for s in relay.rows(self.db, 'sources', item['id'])],
                         [('note', NOTE)])
        self.assertEqual(self.analyzed, [{'url': REEL + 'abc_real/',
                                          'sources': [{'kind': 'note', 'body': NOTE}]}])

    def test_no_analysis_then_manual_recovery(self):
        job_id = self.intake(dm('601', f'{NOTE} {SHARE}abc'))['job_id']
        waiting = self.process()
        self.assertEqual((waiting['status'], waiting['reason']), ('waiting', 'no-analysis'))
        self.assertEqual(self.count('captures'), 1)  # Captured before it began to wait.

        self.restart()
        self.assertEqual([(j['id'], j['reason']) for j in self.queue.list_waiting()], [(job_id, 'no-analysis')])
        self.now += 10_000
        self.assertIsNone(self.process(analyzer=self.analyzer))  # Time alone never revives it.

        self.assertTrue(self.queue.requeue(job_id, self.now))
        self.assertFalse(self.queue.requeue(job_id, self.now))
        done = self.process(analyzer=self.analyzer)
        self.assertEqual((done['job_id'], done['status'], done['capture']),
                         (job_id, 'prepared', waiting['capture']))
        self.check_recovered(job_id)

    def test_unavailable_link_then_manual_recovery(self):
        def down(url): raise TimeoutError('synthetic outage')
        job_id = self.intake(dm('601', f'{NOTE} {SHARE}abc'))['job_id']
        statuses = []
        for _ in range(MAX_ATTEMPTS):
            statuses.append(self.process(resolver=down, analyzer=self.analyzer)['status'])
            self.now += RETRY_DELAY
        self.assertEqual(statuses, ['retry'] * (MAX_ATTEMPTS - 1) + ['waiting'])
        self.assertEqual([(j['id'], j['reason']) for j in self.queue.list_waiting()],
                         [(job_id, 'link-unavailable')])
        self.assertEqual(self.count('captures'), 0)

        self.restart()
        self.assertTrue(self.queue.requeue(job_id, self.now))
        self.assertEqual(self.process(analyzer=self.analyzer)['status'], 'prepared')
        self.check_recovered(job_id)


class IsolationTests(PilotTest):
    def test_blocked_share_does_not_impede_later_job(self):
        blocked = self.intake(dm('701', f'first {SHARE}blocked1'))['job_id']
        later = self.intake(dm('702', f'second {SHARE}open1'))['job_id']

        first = self.process(analyzer=self.analyzer)
        self.assertEqual((first['job_id'], first['status'], first['reason']),
                         (blocked, 'retry', 'link-unavailable'))
        # The clock has not moved: the later job does not wait out the blocked one's delay.
        second = self.process(analyzer=self.analyzer)
        self.assertEqual((second['job_id'], second['status']), (later, 'prepared'))

        for _ in range(MAX_ATTEMPTS - 1):
            self.now += RETRY_DELAY
            last = self.process(analyzer=self.analyzer)
        self.assertEqual((last['job_id'], last['status']), (blocked, 'waiting'))

        # A job that arrives after the blocked one is parked also goes straight through.
        newest = self.intake(dm('703', f'third {SHARE}open2'))['job_id']
        third = self.process(analyzer=self.analyzer)
        self.assertEqual((third['job_id'], third['status']), (newest, 'prepared'))

        self.assertEqual([row[4] for row in self.stored()], ['waiting', 'prepared', 'prepared'])
        self.assertEqual({i['note'] for i in relay.items(self.db)}, {'second', 'third'})
        self.assertEqual(self.resolved.count(SHARE + 'blocked1'), MAX_ATTEMPTS)


if __name__ == '__main__':
    unittest.main()
