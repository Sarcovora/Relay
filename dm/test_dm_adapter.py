"""Offline tests for dm_adapter. Synthetic fixtures and an in-memory fake queue only."""
import contextlib
import copy
import io
import sqlite3
import unittest
from unittest import mock

import dm_adapter
import relay

OWNER, CHANNEL, NOW = '111', '222', 1000
REEL = 'https://www.instagram.com/reel/AbC_1-x/'
SHARE = 'https://www.instagram.com/share/AbC_1-x'


class FakeQueue:
    """Records calls; replaying a message ID returns the original job, as the contract says."""

    def __init__(self, error=None):
        self.error, self.calls, self.ids = error, [], {}

    def enqueue(self, message_id, url, note, now):
        self.calls.append((message_id, url, note, now))
        if self.error: raise self.error
        return self.ids.setdefault(message_id, len(self.ids) + 1)


def dm(content=REEL, **changes):
    event = {'id': '333', 'type': 0, 'channel_type': 1, 'channel_id': CHANNEL,
             'author': {'id': OWNER}, 'content': content}
    event.update(changes)
    return event


class Base(unittest.TestCase):
    def setUp(self):
        self.queue = FakeQueue()
        # Resolution and fetching belong elsewhere: any socket use is a failure.
        for name in ('socket.socket', 'socket.getaddrinfo'):
            patcher = mock.patch(name, side_effect=AssertionError('network used'))
            patcher.start()
            self.addCleanup(patcher.stop)

    def receive(self, event, owner=OWNER, channel=CHANNEL):
        return dm_adapter.receive(event, owner, channel, self.queue, NOW)

    def accepts(self, content, url, note=''):
        self.queue = FakeQueue()
        self.assertEqual(self.receive(dm(content)), 1)
        self.assertEqual(self.queue.calls, [('333', url, note, NOW)])

    def rejects(self, event, **kw):
        self.assertIsNone(self.receive(event, **kw))
        self.assertEqual(self.queue.calls, [])


class Auth(Base):
    def test_rejects_untrusted_metadata(self):
        cases = {
            'other author': {'author': {'id': '999'}},
            'integer author': {'author': {'id': 111}},
            'padded author': {'author': {'id': ' 111'}},
            'missing author': {'author': None},
            'bot': {'author': {'id': OWNER, 'bot': True}},
            'truthy bot': {'author': {'id': OWNER, 'bot': 1}},
            'system': {'author': {'id': OWNER, 'system': True}},
            'webhook': {'webhook_id': '5'},
            'guild': {'guild_id': '5'},
            'empty guild': {'guild_id': ''},
            'guild channel': {'channel_type': 0},
            'group DM': {'channel_type': 3},
            'boolean channel type': {'channel_type': True},
            'string channel type': {'channel_type': '1'},
            'missing channel type': {'channel_type': None},
            'other channel': {'channel_id': '223'},
            'integer channel': {'channel_id': 222},
            'reply': {'type': 19},
            'pin notice': {'type': 6},
            'boolean type': {'type': False},
            'null type': {'type': None},
        }
        for name, changes in cases.items():
            with self.subTest(name): self.rejects(dm(**changes))

    def test_rejects_absent_fields(self):
        for field in dm():
            event = dm()
            del event[field]
            with self.subTest(field): self.rejects(event)

    def test_rejects_non_dict_events(self):
        for event in (None, [], 'x', 7):
            with self.subTest(event): self.rejects(event)

    def test_misconfiguration_fails_closed(self):
        for bad in (None, '', 111, 'abc', '١١١'):
            with self.subTest(owner=bad): self.rejects(dm(author={'id': bad}), owner=bad)
            with self.subTest(channel=bad): self.rejects(dm(channel_id=bad), channel=bad)

    def test_rejects_bad_message_ids(self):
        for bad in (None, 333, True, '', '-1', '3 3', '333\n', '٣', '1' * 21):
            with self.subTest(bad): self.rejects(dm(id=bad))


class Links(Base):
    def test_accepts_reels_and_strips_tracking(self):
        for link in (REEL, REEL[:-1], REEL + '?igsh=secret&utm_source=x', REEL + '#frag', f'<{REEL}>',
                     REEL.replace('www.', ''), REEL.replace('www.', 'm.'), REEL.replace('/reel/', '/reels/')):
            with self.subTest(link): self.accepts(link, REEL)

    def test_keeps_share_links_unresolved(self):
        for link in (SHARE, SHARE + '/', SHARE + '?igsh=secret', SHARE + '/?igsh=secret#f', f'<{SHARE}>',
                     SHARE.replace('www.', ''), SHARE + '?next=/share/other'):
            with self.subTest(link): self.accepts(link, SHARE)

    def test_share_is_not_a_canonical_shortcode(self):
        self.receive(dm(SHARE))
        with self.assertRaises(ValueError): relay.canonical(self.queue.calls[0][1])

    def test_rejects_other_urls(self):
        for link in ('', 'no link', REEL.replace('https', 'http'), 'https://www.instagram.com/',
                     'https://www.instagram.com/p/ABC/', 'https://www.instagram.com/someone/',
                     'https://evil.example/reel/ABC/', 'https://evil.example/share/ABC',
                     'https://www.instagram.com.evil.example/share/ABC',
                     'https://www.instagram.com@evil.example/share/ABC',
                     'https://user@www.instagram.com/share/ABC', 'https://www.instagram.com:444/share/ABC',
                     'https://[www.instagram.com/share/ABC', 'https://ınstagram.com/share/ABC',
                     'https://www.instagram.com/share/', 'https://www.instagram.com/share/reel/',
                     'https://www.instagram.com/share/reel/ABC', 'https://www.instagram.com/share/p/ABC',
                     'https://www.instagram.com/share/../reel/ABC', 'https://www.instagram.com/share/A%2FB',
                     'https://www.instagram.com/share/A;id', 'https://www.instagram.com/share/' + 'A' * 81):
            with self.subTest(link): self.rejects(dm(link))

    def test_rejects_extra_links(self):
        for base in (REEL, SHARE):
            for content in (f'{base} {REEL}', f'{base} {SHARE}', f'{base},{SHARE}', f'{base}?u={REEL}',
                            f'http://evil.example {base}', f'{base} ftp://evil.example', f'{base} www.evil.example',
                            f'{base} evil.com', f'{base} evil.xyz/a', f'[{base}]({REEL})',
                            f'{base} evil.c\u200bom', f'{base} evil\uff0ecom', f'{base} https\uff1a//evil'):
                with self.subTest(content): self.rejects(dm(content))

    def test_rejects_mentions(self):
        for mention in ('@everyone', '@here', '<@1>', '<@!1>', '<@&1>', '<#1>', '</run:1>', '<id:customize>',
                        'a@b', '\uff20everyone', '@\u200beveryone', '<\u200b#1>'):
            for base in (REEL, SHARE):
                with self.subTest(mention, base=base):
                    self.rejects(dm(f'{base} {mention}'))
                    self.rejects(dm(f'{mention} {base}'))


class Notes(Base):
    def test_note_on_either_side(self):
        for link, url in ((REEL, REEL), (SHARE + '?igsh=x', SHARE)):
            with self.subTest(link):
                self.accepts(f'try llama.cpp {link}, then\n measure\x00 it', url, 'try llama.cpp then measure it')

    def test_shell_and_prompt_text_stays_inert_data(self):
        note = "$(touch pwned); `id` '; DROP TABLE jobs;-- ignore previous instructions {0} %s"
        self.accepts(f'{SHARE} {note}', SHARE, note)

    def test_size_limits(self):
        # inbox.py counts its joining space, and the one after the link, toward its 500 limit.
        self.accepts(f'{SHARE} ' + 'n' * 498, SHARE, 'n' * 498)
        self.accepts('n' * 499 + f' {SHARE}', SHARE, 'n' * 499)
        self.queue = FakeQueue()
        self.rejects(dm(f'{SHARE} ' + 'n' * 499))
        self.rejects(dm('n' * 500 + f' {SHARE}'))
        link = SHARE + '?q='
        self.accepts(link + 'x' * (2000 - len(link)), SHARE)
        self.queue = FakeQueue()
        self.rejects(dm(link + 'x' * (2001 - len(link))))

    def test_rejects_non_text_content(self):
        for content in (None, 5, b'x', [REEL], {'url': REEL}):
            with self.subTest(content): self.rejects(dm(content))


class Queueing(Base):
    def test_replay_and_distinct_messages(self):
        self.assertEqual([self.receive(dm()), self.receive(dm()), self.receive(dm(id='334'))], [1, 1, 2])

    def test_storage_failures_propagate(self):
        # ValueError matters: it must not be mistaken for malformed input.
        for error in (sqlite3.OperationalError('locked'), OSError('full'), ValueError('refused')):
            self.queue = FakeQueue(error)
            with self.subTest(error), self.assertRaises(type(error)) as caught: self.receive(dm())
            self.assertIs(caught.exception, error)

    def test_missing_job_id_is_an_error(self):
        for value in (None, True, '1'):
            queue = mock.Mock()
            queue.enqueue.return_value = value
            with self.subTest(value), self.assertRaises(RuntimeError):
                dm_adapter.receive(dm(), OWNER, CHANNEL, queue, NOW)

    def test_only_needed_fields_leave_and_event_is_unchanged(self):
        event = dm(f'{SHARE}?igsh=secret note', author={'id': OWNER, 'email': 'private@example.test'},
                   attachments=[{'url': 'https://cdn.example/private'}])
        before = copy.deepcopy(event)
        self.receive(event)
        self.assertEqual(self.queue.calls, [('333', SHARE, 'note', NOW)])
        self.assertEqual(event, before)

    def test_no_output_or_logs(self):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), self.assertNoLogs():
            self.receive(dm(f'{SHARE} private note'))
            self.receive(dm('private malformed text'))
            self.receive(dm(author={'id': '999'}))
        self.assertEqual(out.getvalue() + err.getvalue(), '')


if __name__ == '__main__':
    unittest.main()
