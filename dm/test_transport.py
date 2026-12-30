"""Offline tests for pilot.py: injected transport -> receipts -> durable queue -> outbound.

Synthetic IDs, real SQLite files in a TemporaryDirectory, no network.
"""
import contextlib
import copy
import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import traceback
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

import pilot
import receipts
from relay_queue import Queue
from test_send_boundary import violations

OWNER, STRANGER, CHANNEL = '1001', '1002', '2002'
SHARE = 'https://www.instagram.com/share/'
SECRET = 'SECRET-MARKER'
HERE = os.path.dirname(os.path.abspath(__file__))


def message(message_id='3001', content=SHARE + 'abc side key', **changes):
    """A raw gateway message: it carries no channel_type the pilot could trust."""
    return {'id': message_id, 'type': 0, 'channel_id': CHANNEL,
            'author': {'id': OWNER}, 'content': content, **changes}


def channel(**changes):
    return {'id': CHANNEL, 'type': 1, 'recipients': [{'id': OWNER}], **changes}


class FakeTransport:
    def __init__(self, path, events=(), metadata=None):
        self.path, self.incoming = path, list(events)
        self.metadata = channel() if metadata is None else metadata
        self.lookups, self.sent, self.committed = [], [], []
        self.lookup_error = self.deliver_error = None

    def events(self):
        yield from self.incoming

    def channel(self, channel_id):
        self.lookups.append(channel_id)
        if self.lookup_error: raise self.lookup_error
        return self.metadata

    def deliver(self, channel_id, payload):
        # An independent connection sees only committed rows.
        self.committed.append(stored(self.path))
        if self.deliver_error: raise self.deliver_error
        self.sent.append((channel_id, payload))


def stored(path):
    with closing(sqlite3.connect(path)) as conn:
        return conn.execute('SELECT id, message_id, url, note FROM jobs ORDER BY id').fetchall()


class Base(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / 'queue.sqlite3'
        for name in ('socket.socket', 'socket.getaddrinfo'):
            guard = mock.patch(name, side_effect=AssertionError('network used'))
            guard.start()
            self.addCleanup(guard.stop)
        self.queue = Queue(self.path)
        self.addCleanup(lambda: self.queue.close())
        self.transport = FakeTransport(self.path)

    def pilot(self, owner=OWNER, channel_id=CHANNEL):
        return pilot.Pilot(self.transport, self.queue, owner, channel_id, clock=lambda: 1000.0)

    def restart(self):
        self.queue.close()
        self.queue = Queue(self.path)
        self.transport = FakeTransport(self.path)

    def break_storage(self):
        with closing(sqlite3.connect(self.path)) as conn:
            conn.execute("CREATE TRIGGER fail BEFORE INSERT ON jobs "
                         f"BEGIN SELECT RAISE(ABORT, '{SECRET}'); END")
            conn.commit()

    def assert_silent(self, event):
        self.assertEqual(self.pilot().handle(event), 'ignored')
        self.assertEqual((self.transport.sent, stored(self.path)), ([], []))


class Accepted(Base):
    def test_ack_goes_to_the_configured_channel_as_a_safe_reply(self):
        event = message(); before = copy.deepcopy(event)
        self.assertEqual(self.pilot().handle(event), 'queued')
        self.assertEqual(self.transport.sent, [(CHANNEL, {
            'content': 'Queued #1 (original message only; send edits separately)',
            'allowed_mentions': {'parse': [], 'replied_user': False},
            'message_reference': {'message_id': '3001'}})])
        self.assertEqual(stored(self.path), [(1, '3001', SHARE + 'abc', 'side key')])
        self.assertEqual(event, before)

    def test_matching_channel_type_in_the_event_is_accepted(self):
        self.assertEqual(self.pilot().handle(message(channel_type=1)), 'queued')

    def test_invalid_owner_input_gets_constant_help(self):
        self.assertEqual(self.pilot().handle(message(content=SECRET)), 'rejected')
        ((where, payload),) = self.transport.sent
        self.assertEqual((where, payload['content']), (CHANNEL, receipts.HELP))
        self.assertEqual(stored(self.path), [])


class FailClosed(Base):
    def test_untrusted_events_are_silent(self):
        cases = {
            'not a dict': None, 'text': 'hello',
            'stranger': message(author={'id': STRANGER}), 'no author': message(author=None),
            'bot': message(author={'id': OWNER, 'bot': True}),
            'odd bot flag': message(author={'id': OWNER, 'bot': 0}),
            'system': message(author={'id': OWNER, 'system': True}),
            'webhook': message(webhook_id='5'), 'guild': message(guild_id='6'),
            'other channel': message(channel_id='2003'), 'integer channel': message(channel_id=2002),
            'claims guild channel': message(channel_type=0), 'claims group': message(channel_type=3),
            'boolean channel type': message(channel_type=True), 'null channel type': message(channel_type=None),
            'reply': message(type=19), 'bad id': message(message_id=SECRET),
        }
        for name, event in cases.items():
            variants = [event] + ([{**event, 'content': 'bad'}] if isinstance(event, dict) else [])
            for variant in variants:
                with self.subTest(name): self.assert_silent(variant)

    def test_untrusted_channel_metadata_is_silent(self):
        owner = {'id': OWNER}
        cases = {
            'unknown': False, 'not a dict': 'dm', 'empty': {},
            'other id': channel(id='2003'), 'integer id': channel(id=2002),
            'guild channel': channel(type=0), 'group DM': channel(type=3), 'boolean type': channel(type=True),
            'guild': channel(guild_id='6'),
            'no recipients': channel(recipients=[]), 'null recipients': channel(recipients=None),
            'other recipient': channel(recipients=[{'id': STRANGER}]),
            'extra recipient': channel(recipients=[owner, {'id': STRANGER}]),
            'owner twice': channel(recipients=[owner, owner]),
            'integer recipient': channel(recipients=[{'id': 1001}]), 'bare recipient': channel(recipients=[OWNER]),
            'bot recipient': channel(recipients=[{'id': OWNER, 'bot': True}]),
        }
        for name, metadata in cases.items():
            self.transport.metadata = metadata
            for event in (message(), message(content='bad'), message(channel_type=1)):
                with self.subTest(name): self.assert_silent(event)

    def test_channel_is_verified_for_every_event_and_only_the_configured_one(self):
        self.pilot().handle(message(channel_id='2003'))
        self.assertEqual(self.transport.lookups, [])
        running = self.pilot()
        self.assertEqual(running.handle(message()), 'queued')
        self.transport.metadata = channel(recipients=[{'id': OWNER}, {'id': STRANGER}])
        self.assertEqual(running.handle(message('3002')), 'ignored')
        self.assertEqual(self.transport.lookups, [CHANNEL, CHANNEL])
        self.assertEqual(len(self.transport.sent), 1)

    def test_bad_configuration_refuses_to_start(self):
        for owner, where in ((None, CHANNEL), ('', CHANNEL), (1001, CHANNEL), (OWNER, None), (OWNER, 'x')):
            with self.subTest(owner=owner, channel=where), self.assertRaises(ValueError):
                self.pilot(owner, where)

    def test_failed_channel_lookup_stops_without_queueing(self):
        self.transport.lookup_error = OSError(SECRET)
        with self.assertRaises(pilot.PilotError) as caught: self.pilot().handle(message())
        self.assertEqual(str(caught.exception), 'channel')
        self.assertEqual((self.transport.sent, stored(self.path)), ([], []))


class Durability(Base):
    def test_job_is_committed_before_the_ack(self):
        self.pilot().handle(message())
        self.assertEqual(self.transport.committed, [[(1, '3001', SHARE + 'abc', 'side key')]])

    def test_storage_failure_never_acks(self):
        self.break_storage()
        with self.assertRaises(pilot.PilotError) as caught: self.pilot().handle(message())
        self.assertEqual(str(caught.exception), 'storage')
        self.assertEqual((self.transport.sent, stored(self.path)), ([], []))

    def test_replay_and_restart_repeat_the_original_ack(self):
        self.pilot().handle(message())
        self.pilot().handle(message())
        first = self.transport.sent
        self.assertEqual(first[0], first[1])
        self.restart()
        for content in (SHARE + 'abc side key', SHARE + 'other edited', 'malformed edit'):
            self.assertEqual(self.pilot().handle(message(content=content)), 'queued')
        self.assertEqual(self.transport.sent, [first[0]] * 3)
        self.assertEqual(stored(self.path), [(1, '3001', SHARE + 'abc', 'side key')])

    def test_lost_ack_is_reported_and_recovered_by_replay(self):
        self.transport.deliver_error = OSError(SECRET)
        self.assertEqual(self.pilot().handle(message()), 'unacknowledged')
        self.assertEqual(len(stored(self.path)), 1)
        self.restart()
        self.assertEqual(self.pilot().handle(message()), 'queued')
        self.assertTrue(self.transport.sent[0][1]['content'].startswith('Queued #1 '))
        self.assertEqual(len(stored(self.path)), 1)

    def test_process_killed_between_commit_and_ack(self):
        child = ('import os, sys\n'
                 'import pilot, test_transport as t\n'
                 'from relay_queue import Queue\n'
                 'transport = t.FakeTransport(sys.argv[1])\n'
                 'transport.deliver = lambda *_: os._exit(17)\n'
                 'pilot.Pilot(transport, Queue(sys.argv[1]), t.OWNER, t.CHANNEL).handle(t.message())\n')
        done = subprocess.run([sys.executable, '-B', '-c', child, str(self.path)],
                              cwd=HERE, capture_output=True, text=True, timeout=30)
        self.assertEqual((done.returncode, done.stdout, done.stderr), (17, '', ''))
        self.restart()
        self.assertEqual(self.pilot().handle(message()), 'queued')
        self.assertEqual(stored(self.path), [(1, '3001', SHARE + 'abc', 'side key')])


class Loop(Base):
    def test_run_counts_outcomes(self):
        self.transport.incoming = [message(), message('3002', 'bad'), message(guild_id='6'), message()]
        self.assertEqual(self.pilot().run(),
                         {'queued': 2, 'rejected': 1, 'ignored': 1, 'unacknowledged': 0})

    def test_lost_ack_does_not_stop_later_messages(self):
        self.transport.incoming = [message(), message('3002')]
        self.transport.deliver_error = OSError(SECRET)
        self.assertEqual(self.pilot().run()['unacknowledged'], 2)
        self.assertEqual(len(stored(self.path)), 2)

    def test_storage_failure_stops_the_loop(self):
        self.break_storage()
        self.transport.incoming = [message(), message('3002', 'bad')]
        with self.assertRaises(pilot.PilotError): self.pilot().run()
        self.assertEqual(self.transport.sent, [])

    def test_event_source_failure_is_sanitized(self):
        def broken():
            yield message()
            raise OSError(SECRET)
        self.transport.events = broken
        with self.assertRaises(pilot.PilotError) as caught: self.pilot().run()
        self.assertEqual(str(caught.exception), 'events')
        self.assertEqual(len(stored(self.path)), 1)


class Privacy(Base):
    def test_no_output_logs_or_error_text(self):
        out, err = io.StringIO(), io.StringIO()
        errors = []
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), self.assertNoLogs():
            self.pilot().handle(message(content=f'{SHARE}abc {SECRET}'))
            self.pilot().handle(message('3002', SECRET))
            self.pilot().handle(message('3003', SECRET, author={'id': STRANGER}))
            self.transport.deliver_error = OSError(SECRET)
            self.pilot().handle(message('3004'))
            self.break_storage()
            for number, broken in enumerate(('storage', 'lookup'), 3005):
                if broken == 'lookup': self.transport.lookup_error = OSError(SECRET)
                with self.assertRaises(pilot.PilotError) as caught:
                    self.pilot().handle(message(str(number), f'{SHARE}abc {SECRET}'))
                errors.append(caught.exception)
        self.assertEqual(out.getvalue() + err.getvalue(), '')
        self.assertNotIn(SECRET, json.dumps(self.transport.sent))
        for error in errors:
            # No chained original, so even an explicit chained traceback has nothing to show.
            self.assertIsNone(error.__cause__)
            self.assertIsNone(error.__context__)
            self.assertNotIn(SECRET, ''.join(traceback.format_exception(error)))


class Boundary(unittest.TestCase):
    def test_pilot_keeps_the_outbound_send_policy(self):
        source = Path(HERE, 'pilot.py').read_text()
        self.assertEqual(violations('pilot.py', source), [])

    def test_demonstration_passes_and_prints_no_content(self):
        done = subprocess.run([sys.executable, '-B', 'pilot.py'],
                              cwd=HERE, capture_output=True, text=True, timeout=60)
        self.assertEqual((done.returncode, done.stderr), (0, ''))
        self.assertIn('Demonstration passed', done.stdout)
        for private in ('instagram', pilot.DEMO_NOTE, 'FAIL'):
            self.assertNotIn(private, done.stdout)


if __name__ == '__main__':
    unittest.main()
