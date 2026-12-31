"""Synthetic, offline tests for receipts.intake. No network, files or credentials."""
import copy
import json
import sqlite3
import unittest

import dm_adapter
import receipts

OWNER, CHANNEL, MESSAGE = '1001', '2002', '3003'
URL = 'https://www.instagram.com/reel/SYNTHETIC1/'
NOW = 1000.0
MAX_DISCORD_ID = '18446744073709551615'


def event(**changes):
    base = {'id': MESSAGE, 'type': 0, 'channel_id': CHANNEL, 'channel_type': 1,
            'author': {'id': OWNER}, 'content': URL + ' try this'}
    return {**base, **changes}


class FakeQueue:
    """In-memory stand-in: returns `result`, or raises `error` in place of committing."""
    def __init__(self, result=7, error=None):
        self.result, self.error, self.calls = result, error, []

    def enqueue(self, *args):
        self.calls.append(args)
        if self.error: raise self.error
        return self.result


def intake(value, queue, owner=OWNER, channel=CHANNEL):
    return receipts.intake(value, owner, channel, queue, NOW)


class Queued(unittest.TestCase):
    def test_receipt_ties_message_to_job(self):
        queue = FakeQueue()
        self.assertEqual(intake(event(), queue),
                         {'status': 'queued', 'message_id': MESSAGE, 'job_id': 7})
        self.assertEqual(queue.calls, [(MESSAGE, URL, 'try this', NOW)])

    def test_share_link_is_queued(self):
        queue = FakeQueue()
        got = intake(event(content='https://www.instagram.com/share/abc123'), queue)
        self.assertEqual(got['status'], 'queued')
        self.assertEqual(queue.calls[0][1], 'https://www.instagram.com/share/abc123')

    def test_event_is_not_modified(self):
        value = event(); before = copy.deepcopy(value)
        intake(value, FakeQueue())
        self.assertEqual(value, before)

    def test_largest_receipt_is_bounded(self):
        got = intake(event(id=MAX_DISCORD_ID), FakeQueue(2**63 - 1))
        self.assertEqual(got['status'], 'queued')
        self.assertEqual(got['message_id'], MAX_DISCORD_ID)
        self.assertLessEqual(len(json.dumps(got)), receipts.MAX_RECEIPT)

    def test_overflow_id_never_queued_or_answered(self):
        for invalid in ('18446744073709551616', '9' * 20):
            for content in (URL, None):
                with self.subTest(invalid=invalid, content=content):
                    queue = FakeQueue()
                    self.assertIsNone(intake(event(id=invalid, content=content), queue))
                    self.assertEqual(queue.calls, [])


class Rejected(unittest.TestCase):
    def assert_rejected(self, content):
        queue = FakeQueue()
        got = intake(event(id=MAX_DISCORD_ID, content=content), queue)
        # Exact equality with constants also proves that no input is echoed.
        self.assertEqual(got, {'status': 'rejected', 'message_id': MAX_DISCORD_ID, 'job_id': None,
                               'code': 'invalid_input', 'help': receipts.HELP})
        self.assertLessEqual(len(json.dumps(got)), receipts.MAX_RECEIPT)
        self.assertEqual(queue.calls, [])

    def test_malformed_content(self):
        cases = {
            'missing': None, 'not text': 42, 'empty': '', 'no link': 'SECRET-MARKER',
            'wrong host': 'https://example.com/reel/abc/', 'broken url': 'https://[',
            'second link': URL + ' https://example.com/x', 'mention': URL + ' @everyone',
            'full-width mention': URL + ' \uff20everyone', 'slash mention': URL + ' </run:1>',
            'post link': 'https://www.instagram.com/p/abc/',
            'truncated share': 'https://www.instagram.com/share/reel/',
            'shortcode over 64': 'https://www.instagram.com/reel/' + 'a' * 65 + '/',
            'content over 2000': URL + ' ' + 'x' * 2000,
        }
        for name, content in cases.items():
            with self.subTest(name): self.assert_rejected(content)

    def test_missing_content_key(self):
        value = event(); del value['content']
        self.assertEqual(intake(value, FakeQueue())['status'], 'rejected')

    def test_501_character_note(self):
        for content in (URL + ' ' + 'x' * 501, 'x' * 501 + ' ' + URL):
            with self.subTest(content[:5]): self.assert_rejected(content)


class ActualLimits(unittest.TestCase):
    """The parser's 500 covers its joining space and surrounding whitespace, not just the note."""
    def status(self, content):
        return intake(event(content=content), FakeQueue())['status']

    def test_note_after_link_stops_at_498(self):
        self.assertEqual(self.status(URL + ' ' + 'x' * 498), 'queued')
        self.assertEqual(self.status(URL + ' ' + 'x' * 499), 'rejected')

    def test_note_before_link_stops_at_499(self):
        self.assertEqual(self.status('x' * 499 + ' ' + URL), 'queued')
        self.assertEqual(self.status('x' * 500 + ' ' + URL), 'rejected')

    def test_whitespace_counts_before_it_is_collapsed(self):
        self.assertEqual(self.status(URL + ' ' * 501 + 'x'), 'rejected')

    def test_shortcode_stops_at_64(self):
        self.assertEqual(self.status('https://www.instagram.com/reel/' + 'a' * 64 + '/'), 'queued')

    def test_content_may_be_exactly_2000(self):
        padding = 'https://www.instagram.com/reel/abc/?q='
        self.assertEqual(self.status(padding + 'x' * (2000 - len(padding))), 'queued')
        self.assertEqual(self.status(padding + 'x' * (2001 - len(padding))), 'rejected')


class Silent(unittest.TestCase):
    def test_no_receipt_and_no_enqueue(self):
        untyped = event(); del untyped['type']
        cases = {
            'not a dict': 'hello', 'none': None,
            'other user': event(author={'id': '1002'}), 'no author': event(author=None),
            'bot': event(author={'id': OWNER, 'bot': True}),
            'bot flag not boolean': event(author={'id': OWNER, 'bot': 0}),
            'system': event(author={'id': OWNER, 'system': True}),
            'webhook': event(webhook_id='5'), 'guild': event(guild_id='6'),
            'wrong channel': event(channel_id='2003'), 'bad channel id': event(channel_id=2002),
            'group dm': event(channel_type=3), 'boolean channel type': event(channel_type=True),
            'no message id': event(id=None), 'integer message id': event(id=3003),
            'text message id': event(id='SECRET-MARKER'), 'long message id': event(id='9' * 21),
            'reply': event(type=19), 'pin': event(type=6), 'boolean type': event(type=False),
            'missing type': untyped,
        }
        for name, value in cases.items():
            # Malformed content must not turn a silent event into a rejection.
            variants = [value] + ([{**value, 'content': 'bad'}] if isinstance(value, dict) else [])
            for variant in variants:
                with self.subTest(name, content=isinstance(variant, dict) and variant['content']):
                    queue = FakeQueue()
                    self.assertIsNone(intake(variant, queue))
                    self.assertEqual(queue.calls, [])

    def test_invalid_configuration(self):
        for owner, channel in ((None, CHANNEL), ('', CHANNEL), (OWNER, None), (OWNER, '')):
            with self.subTest(owner=owner, channel=channel):
                queue = FakeQueue()
                self.assertIsNone(intake(event(), queue, owner, channel))
                self.assertEqual(queue.calls, [])


class StorageFailure(unittest.TestCase):
    def test_queue_errors_propagate_unchanged(self):
        # ValueError matters most: it must not be mistaken for malformed input.
        for error in (sqlite3.OperationalError('disk full'), OSError('io'), ValueError('queue')):
            with self.subTest(type(error).__name__):
                with self.assertRaises(type(error)) as caught: intake(event(), FakeQueue(error=error))
                self.assertIs(caught.exception, error)

    def test_unusable_job_ids_raise(self):
        for job in (None, True, '7', 7.0, 0, -1, 2**63):
            with self.subTest(job=job), self.assertRaises(RuntimeError):
                intake(event(), FakeQueue(job))


class AdapterContract(unittest.TestCase):
    def test_receive_still_returns_job_or_none(self):
        def receive(value): return dm_adapter.receive(value, OWNER, CHANNEL, FakeQueue(), NOW)
        self.assertEqual(receive(event()), 7)
        self.assertIsNone(receive(event(content='bad')))
        self.assertIsNone(receive(event(author={'id': '1002'})))


if __name__ == '__main__':
    unittest.main()
