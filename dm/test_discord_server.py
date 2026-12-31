"""No sockets: exercise the guild text channel session against a synthetic Discord."""
import contextlib
import http.client
import io
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import bridge
import relay
from pilot import PilotError, committed
from roundtrip import FIRST, OTHER, REEL, SECOND, SHARE, Rehearsal

OWNER, STRANGER, BOT, GUILD, CHANNEL = '1001', '1002', '3003', '4004', '2002'
TOKEN = 'synthetic-token-value'
BASE = '/channels/' + CHANNEL


class FakeDiscord:
    """One channel: 'after' returns the oldest newer messages, each page newest first.

    REST messages carry no guild_id. Repeated nonces return the first message, as enforce_nonce does.
    """

    def __init__(self):
        self.me = {'id': BOT, 'bot': True}
        self.guild = {'id': GUILD, 'owner_id': OWNER}
        self.members = [{'user': {'id': OWNER}}, {'user': self.me}]
        self.meta = {'id': CHANNEL, 'type': 0, 'guild_id': GUILD}
        self.messages, self.nonces = {}, {}
        self.calls, self.sent, self.tamper = [], [], {}
        self.on_page = self.on_post = lambda *_: None

    def add(self, number, content, **changes):
        self.messages[number] = {'id': str(number), 'type': 0, 'channel_id': CHANNEL,
                                 'author': {'id': OWNER}, 'content': content, **changes}

    def reply(self, number, target, content, **reference):
        self.add(number, content, type=19, message_reference={
            'type': 0, 'channel_id': CHANNEL, 'guild_id': GUILD, 'message_id': target, **reference})

    def __call__(self, method, path, payload=None):
        self.calls.append((method, path))
        url = urlsplit(path)
        if (method, path) == ('GET', '/users/@me'):
            return dict(self.me)
        if path == '/guilds/' + GUILD:
            return self.guild
        if path == '/guilds/' + GUILD + '/members?limit=3':
            return self.members
        if url.path.startswith(BASE + '/messages/'):
            return self.messages[int(path.split('/')[-1])]
        if (method, path) == ('GET', BASE):
            return dict(self.meta)
        if (method, url.path) == ('GET', BASE + '/messages'):
            query = parse_qs(url.query)
            limit, found = int(query['limit'][0]), sorted(self.messages)
            if 'after' in query:
                found = [n for n in found if n > int(query['after'][0])][:limit]
            else:
                found = found[-limit:]
            page = [dict(self.messages[n]) for n in reversed(found)]
            self.on_page()
            return page
        if (method, path) != ('POST', BASE + '/messages'):
            raise AssertionError('unexpected request')
        self.on_post(payload)
        if payload['nonce'] not in self.nonces:
            number = max(self.messages, default=0) + 1
            self.add(number, payload['content'], author={'id': BOT, 'bot': True})
            self.messages[number]['message_reference'] = dict(
                payload['message_reference'], channel_id=CHANNEL, guild_id=GUILD)
            self.nonces[payload['nonce']] = number
            self.sent.append(payload)
        return dict(self.messages[self.nonces[payload['nonce']]], **self.tamper)

    def count(self, method):
        return sum(call[0] == method for call in self.calls)


class ServerCase(unittest.TestCase):
    def setUp(self):
        blocked = patch('http.client.HTTPSConnection', side_effect=AssertionError('network'))
        blocked.start()
        self.addCleanup(blocked.stop)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.trip = Rehearsal(folder.name)
        self.addCleanup(self.trip.close)
        self.discord = FakeDiscord()
        self.discord.on_post = self.check_post

    def check_post(self, payload):
        self.assertEqual(payload['allowed_mentions'], {'parse': [], 'replied_user': False})
        self.assertLessEqual(len(payload['nonce']), 25)
        for private in (FIRST, SECOND, TOKEN):
            self.assertNotIn(private, str(payload))
        if payload['content'].startswith('Queued'):
            # An independent connection sees only what is already committed.
            self.assertIn(payload['message_reference']['message_id'],
                          [row[1] for row in committed(self.trip.queue_path)])

    def connect(self, **changes):
        from discord_server import Session
        ids = {'owner': OWNER, 'guild': GUILD, 'channel': CHANNEL, 'bot': BOT, **changes}
        session = Session(self.root, api=self.discord, **ids)
        self.addCleanup(session.close)
        return session

    def listening(self):
        """A session whose baseline is an empty channel."""
        session = self.connect()
        session.cycle()
        return session

    def jobs(self):
        return [row[1] for row in committed(self.trip.queue_path)]

    def texts(self):
        return [p['content'].split(' (')[0] for p in self.discord.sent]


class IntakeTest(ServerCase):
    def test_history_is_skipped_and_new_message_is_acknowledged(self):
        self.discord.add(11, f'{REEL} {FIRST}')
        session = self.connect()
        session.cycle()
        self.assertEqual((self.jobs(), self.discord.sent), ([], []))
        self.discord.add(12, f'{OTHER} {SECOND}')
        self.assertEqual(session.cycle()['queued'], 1)
        self.assertEqual(self.jobs(), ['12'])
        self.assertEqual(self.trip.queue.get(1)['note'], SECOND)
        self.assertEqual(self.texts(), ['Queued #1'])
        self.assertEqual(self.discord.sent[0]['message_reference'],
                         {'message_id': '12', 'fail_if_not_exists': False})

    def test_pages_are_bounded_and_oldest_first(self):
        session = self.listening()
        for n in range(11, 18):
            self.discord.add(n, f'https://www.instagram.com/reel/SYNTH_{n}/ note {n}')
        with patch('discord_server.PAGE', 2), patch('discord_server.MAX_PAGES', 2):
            session.cycle()
            self.assertEqual(self.jobs(), ['11', '12', '13', '14'])
            session.cycle()
        self.assertEqual(self.jobs(), [str(n) for n in range(11, 18)])
        self.assertEqual(self.texts(), [f'Queued #{n}' for n in range(1, 8)])

    def test_only_the_owner_is_read(self):
        session = self.listening()
        hostile = [dict(author={'id': STRANGER}), dict(author={'id': OWNER, 'bot': True}),
                   dict(author={'id': OWNER, 'system': True}), dict(webhook_id='5'),
                   dict(author={'id': OWNER}, guild_id='4005'), dict(type=7), dict(type=False),
                   dict(author=None)]
        for n, changes in enumerate(hostile, 11):
            self.discord.add(n, f'{REEL} {FIRST}', **changes)
        self.assertEqual(session.cycle(), {'ignored': len(hostile)})
        self.assertEqual((self.jobs(), self.discord.sent), ([], []))
        # They are passed, not retried forever.
        self.assertEqual(session.cycle(), {})

    def test_malformed_owner_message_gets_help_once(self):
        session = self.listening()
        self.discord.add(11, 'no link here')
        session.cycle()
        session.cycle()
        self.assertEqual(len(self.discord.sent), 1)
        self.assertIn('Not queued', self.texts()[0])
        self.assertEqual(self.jobs(), [])

    def test_page_from_another_channel_stops_without_passing_it(self):
        session = self.listening()
        self.discord.add(11, f'{REEL} {FIRST}', channel_id='2003')
        with self.assertRaises(ValueError):
            session.cycle()
        self.assertEqual((self.jobs(), self.discord.sent), ([], []))
        self.discord.messages[11]['channel_id'] = CHANNEL
        self.assertEqual(session.cycle()['queued'], 1)


class TargetTest(ServerCase):
    def test_wrong_identity_or_channel_stops_before_reading(self):
        self.discord.add(11, f'{REEL} {FIRST}')
        good_me, good_meta = self.discord.me, self.discord.meta
        cases = [(dict(good_me, id='3004'), good_meta), (dict(good_me, bot=False), good_meta),
                 ({'id': BOT}, good_meta), (good_me, dict(good_meta, id='2003')),
                 (good_me, dict(good_meta, guild_id='4005')), (good_me, {'id': CHANNEL, 'type': 0}),
                 *[(good_me, dict(good_meta, type=kind)) for kind in (1, 2, 5, 11, 15, False)]]
        session = self.connect()
        for me, meta in cases:
            with self.subTest(me=me, meta=meta):
                self.discord.me, self.discord.meta = me, meta
                with self.assertRaises(ValueError):
                    session.cycle()
        self.assertFalse([path for _, path in self.discord.calls if '/messages' in path])

    def test_private_membership(self):
        session = self.listening()
        self.discord.add(11, FIRST)
        for bot in (False, True):
            self.discord.members.append({'user': {'id': STRANGER, 'bot': bot}})
            with self.assertRaises(ValueError):
                session.cycle()
            self.discord.members.pop()
        self.discord.guild['owner_id'] = STRANGER
        with self.assertRaises(ValueError):
            session.cycle()

    def test_bad_members(self):
        from discord_server import Unavailable
        session = self.listening()
        for members in (None, [{}, {}], [self.discord.members[0]] * 2):
            self.discord.members = members
            with self.assertRaises(ValueError):
                session.cycle()
        def offline(method, path):
            if '/members?' in path:
                raise Unavailable()
            return self.discord(method, path)
        session.api = offline
        with self.assertRaises(Unavailable):
            session.cycle()

    def test_guest_before_post(self):
        session = self.listening()
        self.discord.add(11, FIRST)
        self.discord.on_page = lambda: self.discord.members.append({'user': {'id': STRANGER}})
        with self.assertRaises(ValueError):
            session.cycle()
        self.assertEqual(self.discord.count('POST'), 0)

    def test_target_changed_after_intake_blocks_delivery(self):
        session = self.listening()
        self.discord.add(11, f'{REEL} {FIRST}')
        self.discord.on_page = lambda: self.discord.meta.update(guild_id='4005')
        with self.assertRaises(ValueError):
            session.cycle()
        self.assertEqual(self.discord.count('POST'), 0)
        self.assertEqual(self.jobs(), ['11'])
        session.close()
        self.discord.on_page = lambda: None
        self.discord.meta['guild_id'] = GUILD
        self.connect().cycle()
        self.assertEqual((self.jobs(), self.texts()), (['11'], ['Queued #1']))

    def test_wrong_delivery_destination_is_not_recorded_as_sent(self):
        for tamper in ({'channel_id': '2003'}, {'author': {'id': STRANGER}}, {'id': None}):
            with self.subTest(tamper=tamper):
                self.setUp()
                session = self.listening()
                self.discord.add(11, f'{REEL} {FIRST}')
                self.discord.tamper = tamper
                with self.assertRaises(ValueError):
                    session.cycle()
                with closing(sqlite3.connect(self.root / 'server.sqlite3')) as db:
                    self.assertEqual(db.execute('SELECT count(*) FROM sent').fetchone(), (0,))
                self.discord.tamper = {}
                session.reconcile("11", "ack", "12")
                session.cycle()
                self.assertEqual((self.jobs(), self.texts()), (['11'], ['Queued #1']))

    def test_folder_is_bound_to_every_id(self):
        self.connect().close()
        for name in ('owner', 'guild', 'channel', 'bot'):
            with self.subTest(name), self.assertRaisesRegex(ValueError, 'wrong inbox'):
                self.connect(**{name: '777'})

    def test_second_poller_is_refused(self):
        session = self.connect()
        with self.assertRaises(BlockingIOError):
            self.connect()
        session.close()
        self.connect()


class RestartTest(ServerCase):
    def test_outage_then_restart_resumes_at_the_unacknowledged_message(self):
        from discord_server import Unavailable
        session = self.listening()
        self.discord.add(11, f'{REEL} {FIRST}')
        self.discord.add(12, f'{OTHER} {SECOND}')

        def outage(payload):
            if payload['message_reference']['message_id'] == '12':
                self.discord.on_post = self.check_post
                self.discord('POST', BASE + '/messages', payload)
                raise Unavailable()

        self.discord.on_post = outage
        with self.assertRaises(Unavailable):
            session.cycle()
        self.assertEqual((self.jobs(), self.texts()), (['11', '12'], ['Queued #1', 'Queued #2']))
        self.assertEqual(session._cursor(), '11')
        session.close()
        self.trip.restart()
        self.discord.on_post = self.check_post
        # Written while the poller was down: it must not become a new baseline.
        self.discord.add(20, f'https://www.instagram.com/reel/SYNTH_C/ {FIRST}')
        session = self.connect()
        session.reconcile('12', 'ack', str(self.discord.nonces['ack12']))
        session.cycle()
        self.assertEqual(self.jobs(), ['11', '12', '20'])
        self.assertEqual(self.texts(), ['Queued #1', 'Queued #2', 'Queued #3'])

    def test_post_outcomes(self):
        import discord_server as app
        for status in (400, 401, 403, 404, 429, 503, 200, None):
            with self.subTest(status):
                self.setUp()
                session = self.listening()
                self.discord.add(11, f'{REEL} {FIRST}')
                def post(payload):
                    with patch('http.client.HTTPSConnection') as connection:
                        response = connection.return_value.getresponse.return_value
                        response.status = status
                        response.getheader.return_value = None
                        response.read.return_value = b'{'
                        if status is None:
                            connection.return_value.request.side_effect = TimeoutError()
                        app.request('POST', BASE, payload, credential=TOKEN)
                self.discord.on_post = post
                with self.assertRaises((app.Refused, app.Unavailable, ValueError)):
                    session.cycle()
                self.assertEqual(session.db.execute('SELECT count(*) FROM pending').fetchone()[0],
                                 int(status in (503, 200, None)))

    def test_cli_reconcile(self):
        import discord_server as app
        session = self.listening()
        self.discord.add(11, f'{REEL} {FIRST}')
        self.discord.tamper = {'content': 'wrong'}
        with self.assertRaises(ValueError):
            session.cycle()
        session.close()
        ids = dict(owner=OWNER, guild=GUILD, channel=CHANNEL, bot=BOT)
        with patch.object(app, 'settings', return_value=(TOKEN, ids)), \
                patch.object(app, 'request', side_effect=lambda *args, **kw: self.discord(*args)):
            app.main([str(self.root), 'reconcile', '--live', '--delivery', '11', 'ack', '12'])
        self.assertEqual(self.connect().db.execute('SELECT remote FROM sent').fetchone()[0], '12')

    def test_lost_ack(self):
        for stage in ('ack', 'wait'):
            with self.subTest(stage=stage):
                self.setUp()
                session = self.listening()
                self.discord.add(11, f'{REEL} {FIRST}')
                if stage == 'wait':
                    session.cycle()
                    bridge.process_one(self.trip.queue, self.trip.db)
                api = session.api
                def crash(method, path, payload=None):
                    result = api(method, path, payload)
                    if method == 'POST':
                        raise KeyboardInterrupt
                    return result
                session.api = crash
                with self.assertRaises(KeyboardInterrupt):
                    session.cycle()
                remote = str(self.discord.nonces[stage + '11'])
                self.discord.nonces.clear()
                session.close()
                session = self.connect()
                posts = self.discord.count('POST')
                with self.assertRaises(ValueError):
                    session.cycle()
                self.assertEqual(self.discord.count('POST'), posts)
                for earlier in ('10', '11'):
                    with self.assertRaises(ValueError):
                        session.reconcile('11', stage, earlier)
                message = self.discord.messages[int(remote)]
                for change in ({'content': 'wrong'}, {'channel_id': STRANGER}, {'author': {'id': STRANGER}}):
                    self.discord.messages[int(remote)] = dict(message, **change)
                    with self.assertRaises(ValueError):
                        session.reconcile('11', stage, remote)
                for change in ({'author': {'id': STRANGER, 'bot': True}},
                               {'guild_id': STRANGER}, {'webhook_id': STRANGER},
                               {'message_reference': None}, {'message_reference': dict(message['message_reference'], message_id='12')}):
                    self.discord.messages[int(remote)] = dict(message, **change)
                    with self.assertRaises(ValueError):
                        session.reconcile('11', stage, remote)
                self.discord.messages[int(remote)] = message
                session.reconcile('11', stage, remote)
                session.cycle()
                self.assertEqual(self.discord.count('POST'), posts)

    def test_crash_between_delivery_and_cursor_does_not_repeat_either(self):
        session = self.listening()
        self.discord.add(11, f'{REEL} {FIRST}')

        def crash(_source):
            raise KeyboardInterrupt

        session._advance = crash
        with self.assertRaises(KeyboardInterrupt):
            session.cycle()
        session.close()
        posts = self.discord.count('POST')
        session = self.connect()
        session._post = lambda *_: self.fail('repeated receipt')
        self.assertEqual(session.cycle()['replay'], 1)
        self.assertEqual((self.jobs(), self.discord.count('POST')), (['11'], posts))


class ResultTest(ServerCase):
    def test_context_reply_joins_the_original_capture_across_restart(self):
        session = self.listening()
        self.discord.add(11, f'{REEL} {FIRST}')
        session.cycle()
        self.assertEqual(self.texts(), ['Queued #1'])
        bridge.process_one(self.trip.queue, self.trip.db)
        session.cycle()
        self.assertIn('#1: Reply to this message', self.texts()[-1])
        prompt = str(self.discord.nonces['wait11'])
        session.close()
        session = self.connect()
        self.discord.reply(30, prompt, SECOND)
        self.assertEqual(session.cycle()['queued'], 1)
        bridge.process_one(self.trip.queue, self.trip.db, analyzer=self.trip.analyze)
        session.cycle()
        session.cycle()
        self.assertEqual(self.texts()[2:], ['Queued #2', '#2: Draft ready for private review.'])
        self.assertEqual([s['body'] for s in relay.ordered_sources(self.trip.db, 1)], [FIRST, SECOND])
        self.assertEqual(len(relay.items(self.trip.db)), 1)

    def test_reply_must_reference_a_known_receipt_here(self):
        session = self.listening()
        self.discord.add(11, f'{REEL} {FIRST}')
        session.cycle()
        receipt = str(self.discord.nonces['ack11'])
        self.discord.reply(30, '77', SECOND)
        self.discord.reply(31, receipt, SECOND, guild_id='4005')
        self.discord.reply(32, receipt, SECOND, channel_id='2003')
        self.discord.reply(33, receipt, SECOND, type=1)
        self.discord.reply(34, receipt, SECOND)
        self.discord.messages[34]['author'] = {'id': STRANGER}
        session.cycle()
        self.assertEqual((self.jobs(), len(self.discord.sent)), (['11'], 1))

    def test_share_link_is_not_a_stable_context_target(self):
        session = self.listening()
        self.discord.add(11, f'{SHARE} {FIRST}')
        session.cycle()
        self.discord.reply(30, str(self.discord.nonces['ack11']), SECOND)
        session.cycle()
        self.assertEqual(self.jobs(), ['11'])

    def test_dm_refuses_enrolled_sibling_before_opening_queue(self):
        from discord_dm import Session as DM
        from relay_queue import Queue
        self.connect().close()
        for sibling in ('server.sqlite3', 'relay.sqlite3', 'queue.sqlite3'):
            for swapped in (False, True):
                if sibling == 'queue.sqlite3' and swapped:
                    continue
                with self.subTest(sibling=sibling, swapped=swapped), tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    queue = root / 'queue.sqlite3'
                    (root / sibling).write_bytes((self.root / sibling).read_bytes())
                    if swapped:
                        Queue(queue).close()
                    if queue.exists():
                        queue.chmod(0o640)  # Even Queue's permission repair must not run.
                    def snapshot():
                        return {p.name: (p.stat().st_mode, p.read_bytes()) for p in root.iterdir()}
                    before = snapshot()
                    try:
                        with closing(DM(root, OWNER, CHANNEL, self.discord)):
                            refused = False
                    except ValueError:
                        refused = True
                    self.assertEqual(self.discord.calls, [])
                    self.assertEqual(snapshot().keys(), before.keys())
                    self.assertEqual(snapshot(), before)
                    self.assertTrue(refused)

    def test_manual_dm_checks_siblings_before_transport(self):
        from unittest.mock import Mock
        from pilot import Pilot
        from relay_queue import Queue
        self.connect().close()
        for sibling in ('server.sqlite3', 'relay.sqlite3'):
            with self.subTest(sibling=sibling), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                with closing(Queue(root / 'queue.sqlite3')) as queue:
                    transport = Mock()
                    transport.events.return_value = []
                    pilot = Pilot(transport, queue, OWNER, CHANNEL)
                    (root / sibling).write_bytes((self.root / sibling).read_bytes())
                    with self.assertRaisesRegex(PilotError, '^storage$'):
                        pilot.run()
                    with self.assertRaisesRegex(PilotError, '^storage$'):
                        pilot.handle({'id': '500', 'type': 0, 'channel_id': CHANNEL,
                                      'author': {'id': OWNER}, 'content': REEL})
                    self.assertEqual(transport.mock_calls, [])
                    self.assertEqual(committed(root / 'queue.sqlite3'), [])

    def test_enrolled_queue_refuses_preexisting_dm_pilot(self):
        self.listening()
        with self.assertRaisesRegex(PilotError, '^storage$'):
            self.trip.ingest({'id': '500', 'type': 0, 'channel_id': CHANNEL, 'author': {'id': OWNER},
                              'content': f'{REEL} {FIRST}'})
        self.assertEqual(self.jobs(), [])

    def test_jobs_from_the_dm_path_are_never_announced_here(self):
        # Only a legacy unbound server can share a queue with old DM jobs.
        with closing(sqlite3.connect(self.root / 'server.sqlite3')) as db, db:
            db.execute('CREATE TABLE binding(id INTEGER PRIMARY KEY, owner TEXT, guild TEXT, channel TEXT, bot TEXT)')
            db.execute('INSERT INTO binding VALUES(1,?,?,?,?)', (OWNER, GUILD, CHANNEL, BOT))
        session = self.listening()
        self.trip.ingest({'id': '500', 'type': 0, 'channel_id': '2002', 'author': {'id': OWNER},
                          'content': f'{REEL} {FIRST}'})
        self.trip.process()
        self.assertEqual(self.trip.queue.get(1)['status'], 'prepared')
        session.cycle()
        self.assertEqual(self.discord.count('POST'), 0)


class HttpTest(ServerCase):
    def answer(self, status, body=b'{}', headers=None):
        """Call request() against one scripted response; return the mocked connection class."""
        import discord_server as app
        with patch('http.client.HTTPSConnection') as connection:
            response = connection.return_value.getresponse.return_value
            response.status = status
            response.read.return_value = body
            response.getheader.side_effect = (headers or {}).get
            try:
                app.request('GET', BASE, credential=TOKEN)
            finally:
                self.assertEqual(connection.call_args.args, ('discord.com',))
                self.assertEqual(connection.return_value.request.call_count, 1)
                connection.return_value.close.assert_called_once()
        return connection

    def test_credential_goes_only_to_the_discord_api_header(self):
        call = self.answer(200).return_value.request.call_args
        self.assertEqual(call.args[:2], ('GET', '/api/v10' + BASE))
        self.assertEqual(call.kwargs['headers']['Authorization'], 'Bot ' + TOKEN)
        self.assertNotIn(TOKEN, str(call.args) + str(call.kwargs['body']))

    def test_statuses(self):
        from discord_server import Refused, Unavailable
        for status in (302, 400, 401, 403, 404):
            with self.subTest(status), self.assertRaises(Refused):
                self.answer(status, TOKEN.encode())
        with self.assertRaises(Unavailable):
            self.answer(503)
        for header, delay in (('7.5', 7.5), ('nan', None), ('-1', None), ('soon', None), (None, None)):
            with self.subTest(header), self.assertRaises(Unavailable) as caught:
                self.answer(429, headers={'Retry-After': header})
            self.assertEqual(caught.exception.delay, delay)

    def test_transport_error_keeps_no_text(self):
        import discord_server as app
        for error in (OSError(TOKEN), http.client.BadStatusLine(TOKEN)):
            with patch('http.client.HTTPSConnection') as connection:
                connection.return_value.request.side_effect = error
                with self.assertRaises(app.Unavailable) as caught:
                    app.request('GET', BASE, credential=TOKEN)
            self.assertNotIn(TOKEN, repr(caught.exception))
            self.assertIsNone(caught.exception.__context__)


class CommandTest(ServerCase):
    ENV = {'RELAY_DISCORD_TOKEN': TOKEN, 'RELAY_OWNER_ID': OWNER, 'RELAY_GUILD_ID': GUILD,
           'RELAY_CHANNEL_ID': CHANNEL, 'RELAY_BOT_ID': BOT}

    def command(self, *args, env=None, request=None):
        """Run the command line; return (exit code, everything printed, request mock)."""
        import discord_server as app
        output = io.StringIO()
        with patch.dict(os.environ, self.ENV if env is None else env, clear=True), \
                patch('discord_server.request', side_effect=request) as sender, \
                contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            try:
                code = app.cli([str(self.root), *args])
            except SystemExit as stopped:
                code = stopped.code
            self.assertNotIn('RELAY_DISCORD_TOKEN' if '--live' in args else '', os.environ)
        self.assertNotIn(TOKEN, output.getvalue())
        return code, output.getvalue(), sender

    def test_nothing_happens_without_live(self):
        code, _, sender = self.command('once')
        self.assertEqual(code, 2)
        sender.assert_not_called()
        self.assertFalse((self.root / 'server.sqlite3').exists())

    def test_check_reads_only_metadata(self):
        code, output, _ = self.command('check', '--live', request=self.api)
        self.assertEqual(code, 0, output)
        self.assertEqual(self.discord.calls, [('GET', '/users/@me'), ('GET', BASE), ('GET', '/guilds/' + GUILD),
                                         ('GET', '/guilds/' + GUILD + '/members?limit=3')])
        self.assertFalse((self.root / 'server.sqlite3').exists())

    def test_once_reads_new_messages(self):
        self.assertEqual(self.command('once', '--live', request=self.api)[0], 0)
        self.discord.add(11, f'{REEL} {FIRST}')
        code, output, _ = self.command('once', '--live', request=self.api)
        self.assertEqual((code, self.jobs()), (0, ['11']))
        self.assertNotIn(FIRST, output)

    def test_missing_or_invalid_settings_stop_before_any_request(self):
        for name in self.ENV:
            for value in (None, '', 'not valid\n'):
                env = {k: v for k, v in self.ENV.items() if k != name}
                if value is not None:
                    env[name] = value
                with self.subTest(name=name, value=value):
                    code, _, sender = self.command('check', '--live', env=env)
                    self.assertEqual(code, 1)
                    sender.assert_not_called()

    def test_unexpected_error_text_is_not_printed(self):
        code, output, _ = self.command('once', '--live', request=RuntimeError(TOKEN))
        self.assertEqual(code, 1)
        self.assertIn('stopped', output)

    def api(self, method, path, payload=None, *, credential):
        self.assertEqual(credential, TOKEN)
        return self.discord(method, path, payload)


class LoopTest(unittest.TestCase):
    def test_outages_back_off_and_refusals_stop(self):
        from discord_server import Refused, Unavailable, loop
        steps = [Unavailable(), Unavailable(), Unavailable(90), None, Refused()]
        waits = []

        class Session:
            def cycle(self, stopped):
                step = steps.pop(0)
                if step:
                    raise step

        class Stop:
            def is_set(self): return False
            def wait(self, delay): waits.append(delay)

        with self.assertRaises(Refused):
            loop(Session(), Stop(), 5)
        self.assertEqual(waits, [10, 20, 90, 5])
        self.assertEqual(steps, [])


if __name__ == '__main__':
    unittest.main()
