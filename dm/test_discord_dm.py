"""No sockets: exercise the actual pilot against scripted Discord responses."""
import tempfile
import unittest
from roundtrip import Rehearsal, OWNER, CHANNEL, REEL, FIRST, SECOND, message
import relay


class SessionTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.trip = Rehearsal(folder.name)
        self.addCleanup(self.trip.close)
        self.meta = dict(id=CHANNEL, type=1, recipients=[dict(id=OWNER)])
        self.events = {'11': message(11, REEL, FIRST)}
        self.posts = []

    def api(self, method, path, payload=None):
        prefix = '/channels/' + CHANNEL
        if method == 'GET':
            if path == prefix:
                return self.meta
            if not path.startswith(prefix + '/messages/'):
                raise AssertionError(path)
            return self.events[path.split('/')[-1]]
        self.assertEqual((method, path), ('POST', prefix + '/messages'))
        self.assertEqual(payload['allowed_mentions'], {'parse': [], 'replied_user': False})
        self.assertNotIn(FIRST, str(payload))
        self.assertIsNotNone(self.trip.queue.original_id(payload['message_reference']['message_id']))
        self.posts.append(payload)
        return dict(id=str(900 + len(self.posts)), channel_id=CHANNEL)

    def connect(self):
        from discord_dm import Session
        session = Session(self.trip.queue_path.parent, OWNER, CHANNEL, self.api)
        self.addCleanup(session.close)
        return session

    def test_receipt_survives_reconnect(self):
        session = self.connect()
        self.assertEqual(session.accept('11'), 'queued')
        session.close()
        self.assertEqual(self.connect().accept('11'), 'replay')
        self.assertEqual([p['content'].split(' (')[0] for p in self.posts], ['Queued #1'])
        self.assertIsNone(self.trip.queue.get(2))

    def test_context_bound_to_original(self):
        session = self.connect()
        session.accept('11')
        self.assertEqual(session.result('11'), 'pending')
        import bridge
        bridge.process_one(self.trip.queue, self.trip.db)
        self.assertEqual(session.result('11'), 'waiting')
        self.assertIn('Reply', self.posts[-1]['content'])
        reference = dict(channel_id=CHANNEL, message_id='902')
        self.events['12'] = dict(self.events['11'], id='12', type=19, content=SECOND,
                                 message_reference=reference)
        self.assertEqual(session.accept('12'), 'queued')
        bridge.process_one(self.trip.queue, self.trip.db, analyzer=self.trip.analyze)
        self.assertEqual(session.result('12'), 'prepared')
        self.assertEqual(session.result('12'), 'replay')
        self.assertEqual([x['body'] for x in relay.ordered_sources(self.trip.db, 1)], [FIRST, SECOND])
        self.assertEqual(len(relay.items(self.trip.db)), 1)
        self.assertEqual(len(self.posts), 4)
        self.assertNotIn(SECOND, str(self.posts))

    def test_wrong_recipient_and_unknown_reference(self):
        session = self.connect()
        self.events['11'].update(type=19, content=FIRST, message_reference=dict(channel_id=CHANNEL, message_id='77'))
        self.assertEqual(session.accept('11'), 'ignored')
        self.meta['recipients'].append(dict(id='3'))
        with self.assertRaises(ValueError):
            session.accept('11')
        self.assertIsNone(self.trip.queue.get(1))
        self.assertEqual(self.posts, [])

    def test_http_fails_closed_on_redirect(self):
        import discord_dm as app
        from unittest.mock import patch
        with patch('http.client.HTTPSConnection') as connection:
            client = connection.return_value
            response = client.getresponse.return_value
            response.status = 302
            with self.assertRaises(RuntimeError):
                app.request('GET', '/channels/2002', credential='fixture')
            connection.assert_called_once_with('discord.com', timeout=10)
            self.assertEqual(client.request.call_args.args[:2], ('GET', '/api/v10/channels/2002'))
            self.assertEqual(client.request.call_count, 1)
            client.close.assert_called_once()

    def test_delivery_failure_is_recoverable(self):
        session = self.connect()
        def outage(method, path, payload=None):
            if method == 'POST':
                raise OSError(FIRST)
            return self.api(method, path)
        session.api = outage
        with self.assertRaisesRegex(RuntimeError, '^delivery uncertain$'):
            session.accept('11')
        self.assertEqual(self.trip.queue.original_id('11'), 1)
        session.api = self.api
        self.assertEqual(session.accept('11'), 'queued')
        self.assertIsNone(self.trip.queue.get(2))

    def test_folder_binding(self):
        from discord_dm import Session
        self.connect().close()
        for owner, channel in [('777', CHANNEL), (OWNER, '888')]:
            with self.assertRaisesRegex(ValueError, 'wrong inbox'):
                Session(self.trip.queue_path.parent, owner, channel, self.api)

    def test_share_is_not_a_stable_context_target(self):
        from roundtrip import SHARE
        session = self.connect()
        self.events['11'] = message(11, SHARE, FIRST)
        self.assertEqual(session.accept('11'), 'queued')
        self.events['12'] = dict(self.events['11'], id='12', type=19, content=SECOND,
                                 message_reference=dict(channel_id=CHANNEL, message_id='901'))
        self.assertEqual(session.accept('12'), 'ignored')
        self.assertIsNone(self.trip.queue.get(2))
        self.assertEqual(len(self.posts), 1)

    def test_wrong_delivery_destination_stops_without_marking_sent(self):
        session = self.connect()
        def mismatch(method, path, payload=None):
            if method == 'POST':
                return dict(channel_id='777', id='901')
            return self.api(method, path)
        session.api = mismatch
        with self.assertRaisesRegex(RuntimeError, 'delivery uncertain'):
            session.accept('11')
        self.assertEqual(session.result('11'), 'ignored')
        self.assertEqual(self.trip.queue.original_id('11'), 1)
