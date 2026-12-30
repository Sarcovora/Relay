"""Synthetic temporary databases and a scripted Discord. No sockets."""
from datetime import datetime, timezone
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

import relay
import weekly_server
from weekly_server import TargetError, Weekly

OWNER, GUILD, CHANNEL, BOT = '1001', '3003', '4004', '5005'
SECRET = 'PRIVATE-PHRASE'
DAY = 86400


def utc(*args): return datetime(*args, tzinfo=timezone.utc).timestamp()


END = utc(2026, 12, 27)  # A Sunday.
START = utc(2026, 12, 20)
NOW = END + 9 * 3600


class Discord:
    """Holds the messages the channel really contains, whatever the client was told."""
    def __init__(self):
        self.me = {'id': BOT, 'bot': True}
        self.guild = {'id': GUILD, 'owner_id': OWNER}
        self.channel = {'id': CHANNEL, 'guild_id': GUILD, 'type': 0, 'name': 'weekly'}
        self.members = [{'user': {'id': OWNER}}, {'user': {'id': BOT, 'bot': True}}]
        self.calls, self.messages, self.attempts = [], [], 0
        self.on_post = lambda n: None  # Called with the attempt number before acceptance.
        self.after_post = lambda n: None  # Called after acceptance, before the reply.

    def api(self, method, path, payload=None):
        self.calls.append((method, path))
        base = f'/channels/{CHANNEL}'
        if method == 'GET':
            fixed = {'/users/@me': self.me, f'/guilds/{GUILD}': self.guild, base: self.channel,
                     f'/guilds/{GUILD}/members?limit=1000': self.members}
            if path in fixed: return fixed[path]
            return next(m for m in self.messages if path == f'{base}/messages/{m["id"]}')
        if (method, path) != ('POST', base + '/messages'): raise AssertionError((method, path))
        self.attempts += 1; attempt = self.attempts
        self.on_post(attempt)
        message = {**payload, 'id': str(900 + attempt), 'channel_id': CHANNEL,
                   'author': {'id': BOT, 'bot': True}}
        self.messages.append(message)
        self.after_post(attempt)
        return message

    @property
    def contents(self): return [m['content'] for m in self.messages]


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.db = relay.open_db(self.folder / 'relay.sqlite3'); self.addCleanup(self.db.close)
        self.discord = Discord()

    def add(self, updated, *tags):
        n = self.db.execute('SELECT count(*) FROM captures').fetchone()[0] + 1
        key = relay.capture(self.db, f'https://www.instagram.com/reel/Synthetic_{n}/', note=SECRET)['id']
        relay.analyze(self.db, key, SECRET, list(tags), SECRET, SECRET)
        self.touch(key, updated)
        return key

    def touch(self, key, updated):
        with self.db: self.db.execute('UPDATE captures SET updated=? WHERE id=?', (updated, key))

    def connect(self, **changes):
        config = {'bot': BOT, 'owner': OWNER, 'guild': GUILD, 'channel': CHANNEL, 'api': self.discord.api, **changes}
        weekly = Weekly(self.folder, **config); self.addCleanup(weekly.close)
        return weekly

    def run_once(self, now=NOW):
        """One process lifetime, so every repeat is also a restart."""
        weekly = self.connect()
        try: return weekly.run(now)
        finally: weekly.close()

    def long_digest(self, letter='x'):
        """4500 characters: three Discord messages."""
        patcher = patch.object(weekly_server.insights, 'digest', return_value=letter * 4500)
        patcher.start(); self.addCleanup(patcher.stop)


class Content(Base):
    def test_only_this_week_listed_and_older_only_as_match(self):
        self.add(START - DAY, 'quantization')
        self.add(START - DAY, 'lighting')
        self.add(START + DAY, 'quantization')
        self.add(END + 60, 'quantization')  # Next week's: neither fresh nor older.
        self.assertEqual(self.run_once(), 'sent')
        self.assertEqual(self.discord.contents, [
            'Weekly digest\nPrepared: #3\nConnection: #1 (older) and #3. Both tagged quantization.'])

    def test_week_includes_start_and_excludes_end(self):
        for updated in (START - 1, START, END - 1, END): self.add(updated)
        self.run_once()
        self.assertEqual(self.discord.contents, ['Weekly digest\nPrepared: #2, #3'])

    def test_two_older_items_are_not_connected(self):
        self.add(START - 1, 'quantization'); self.add(START - 1, 'quantization'); self.add(START)
        self.run_once()
        self.assertEqual(self.discord.contents, ['Weekly digest\nPrepared: #3'])

    def test_pair_in_digest_is_not_repeated_by_discovery(self):
        self.add(START - 1, 'cue', 'local-llm'); self.add(START, 'cue', 'portfolio')
        self.run_once()
        [text] = self.discord.contents
        self.assertIn('Portfolio evidence: cue [#1, #2]', text)
        self.assertNotIn('Connection:', text)

    def test_at_most_two_connections(self):
        for tag in ('quantization', 'framing', 'negotiation'):
            self.add(START - 1, tag); self.add(START, tag)
        self.run_once()
        self.assertEqual(self.discord.contents[0].count('Connection:'), 2)

    def test_no_private_text_or_mentions(self):
        self.add(START - 1, 'quantization'); self.add(START, 'quantization')
        self.run_once()
        [message] = self.discord.messages
        self.assertEqual(message['allowed_mentions'], {'parse': [], 'replied_user': False})
        for private in (SECRET, 'instagram', 'Synthetic'): self.assertNotIn(private, str(message))

    def test_library_is_only_read(self):
        self.add(START); path = self.folder / 'relay.sqlite3'; before = path.read_bytes()
        self.run_once()
        self.assertEqual(path.read_bytes(), before)

    def test_missing_library_is_an_error_not_an_empty_week(self):
        self.db.close(); path = self.folder / 'relay.sqlite3'; path.unlink()
        with self.assertRaises(ValueError): self.run_once()
        self.assertFalse(path.exists()); self.assertEqual(self.discord.calls, [])


class Week(unittest.TestCase):
    def bounds(self, now, tz=timezone.utc): return [d.timestamp() for d in weekly_server.week(now, tz)]

    def test_latest_completed_sunday_week(self):
        for now in (END, NOW, END + 6 * DAY, END + 7 * DAY - 1):
            with self.subTest(now): self.assertEqual(self.bounds(now), [START, END])
        self.assertEqual(self.bounds(END - 1), [START - 7 * DAY, START])

    def test_local_midnight_across_daylight_saving(self):
        # New York clocks moved forward on 8 March 2026, so this week has 167 hours.
        self.assertEqual(self.bounds(utc(2026, 3, 15, 12), ZoneInfo('America/New_York')),
                         [utc(2026, 3, 8, 5), utc(2026, 3, 15, 4)])


class Suppression(Base):
    def test_nothing_fresh_makes_no_request(self):
        self.add(START - 1, 'quantization')
        relay.resolve(self.db, self.add(START), 'dismissed', 'No'); self.touch(2, START)
        self.assertEqual(self.run_once(), 'empty')
        self.assertEqual(self.discord.calls, [])

    def test_late_run_is_stale(self):
        self.add(START)
        self.assertEqual(self.run_once(END + 2 * DAY + 1), 'stale')
        self.assertEqual(self.discord.calls, [])
        self.assertEqual(self.run_once(END + 2 * DAY), 'sent')

    def test_same_week_is_sent_once(self):
        self.add(START)
        self.assertEqual(self.run_once(), 'sent')
        self.add(START + 1)  # Different content must not reopen the week.
        self.assertEqual(self.run_once(NOW + 3600), 'duplicate')
        self.assertEqual(self.discord.contents, ['Weekly digest\nPrepared: #1'])

    def test_next_week_is_separate(self):
        self.add(START); self.run_once(); self.add(END + 1)
        self.assertEqual(self.run_once(NOW + 7 * DAY), 'sent')
        self.assertEqual(self.discord.contents[1:], ['Weekly digest\nPrepared: #2'])


class Target(Base):
    def test_unverified_target_is_never_posted_to(self):
        self.add(START)
        guest = {'user': {'id': '1002'}}
        owner, bot = self.discord.members
        cases = [('guild', {'id': '3004'}), ('guild', {'owner_id': '1002'}),
                 ('channel', {'id': '4005'}), ('channel', {'guild_id': '3004'}),
                 ('channel', {'guild_id': None}), ('channel', {'name': 'setup'}),
                 ('channel', {'type': 1}), ('channel', {'type': 5}), ('channel', {'type': False}),
                 ('members', [owner, bot, guest]), ('members', [bot]), ('members', []),
                 ('members', None), ('members', [owner] + [bot] * 999)]
        for field, change in cases:
            with self.subTest(field=field, change=str(change)[:60]):
                good = getattr(self.discord, field)
                setattr(self.discord, field, {**good, **change} if isinstance(change, dict) else change)
                with self.assertRaises(TargetError): self.run_once()
                setattr(self.discord, field, good)
                self.assertEqual(self.discord.attempts, 0)
        # A refused target leaves nothing behind that blocks the corrected one.
        self.assertEqual(self.run_once(), 'sent')
        self.assertTrue(all(path == "/users/@me" or CHANNEL in path or GUILD in path for _, path in self.discord.calls))

    def test_identity_and_exact_members(self):
        self.add(START)
        owner, bot = self.discord.members
        other = {'user': {'id': '7', 'bot': True}}
        for members in ([owner], [owner, other], [owner, bot, other], [owner, bot, bot]):
            self.discord.members = members
            with self.assertRaises(TargetError): self.run_once()
        self.discord.members = [bot, owner]
        for me in (None, [], {}, {'id': '7', 'bot': True}, {'id': BOT}, {'id': BOT, 'bot': 1}):
            self.discord.me = me
            with self.assertRaises(TargetError): self.run_once()
        self.assertEqual(self.discord.attempts, 0)

    def test_lookup_failure_stops_without_leaking(self):
        self.add(START)
        def outage(*_): raise OSError(SECRET)
        with self.assertRaises(TargetError) as caught: self.connect(api=outage).run(NOW)
        self.assertNotIn(SECRET, str(caught.exception)); self.assertIsNone(caught.exception.__context__)
        self.assertEqual(self.run_once(), 'sent')

    def test_guest_joining_between_parts_stops_the_rest(self):
        self.add(START); self.long_digest(); members = self.discord.members
        def join(_): self.discord.members = members + [{'user': {'id': '1002'}}]
        self.discord.after_post = join
        with self.assertRaises(TargetError): self.run_once()
        self.assertEqual(self.discord.attempts, 1)
        self.discord.members, self.discord.after_post = members, lambda n: None
        self.assertEqual(self.run_once(), 'sent')
        self.assertEqual([c[:5] for c in self.discord.contents], ['[1/3]', '[2/3]', '[3/3]'])

    def test_ledger_is_bound_to_one_target(self):
        self.connect().close()
        for change in ({'bot': '7'}, {'owner': '7'}, {'guild': '7'}, {'channel': '7'}):
            with self.subTest(change), self.assertRaisesRegex(ValueError, 'wrong target'): self.connect(**change)

    def test_invalid_configuration(self):
        for change in ({'bot': None}, {'bot': OWNER}, {'owner': None}, {'guild': ''}, {'channel': 'weekly'}, {'channel': 4004}):
            with self.subTest(change), self.assertRaises(ValueError): self.connect(**change)
        self.folder.chmod(0o755)
        with self.assertRaisesRegex(ValueError, 'private directory'): self.connect()


class SplitDelivery(Base):
    def test_split_whitespace_is_trimmed_before_post_and_settlement_only(self):
        first, second = 'x' * 1500, 'y' * 700
        body = first + ' \t\n\n' + second
        raw = []
        weekly_server.send_text(body, raw.append)
        self.assertEqual(raw[0]['content'], '[1/2]\n' + first + ' \t\n\n')

        def altered_reply(n):
            if n == 1: self.discord.messages[0]['content'] += ' '

        self.discord.after_post = altered_reply
        with patch.object(weekly_server, 'compose', return_value=body):
            self.assertEqual(self.run_once(), 'uncertain')
        self.assertEqual(self.discord.contents, ['[1/2]\n' + first + ' '])
        weekly = self.connect()
        with self.assertRaises(ValueError): weekly.settle('2026-12-27', '901')
        self.assertEqual(self.run_once(), 'uncertain')
        self.discord.messages[0]['content'] = '[1/2]\n' + first
        weekly.settle('2026-12-27', '901')
        self.assertEqual(self.run_once(), 'sent')
        self.assertEqual(self.run_once(), 'duplicate')
        self.assertEqual(self.discord.contents, ['[1/2]\n' + first, '[2/2]\n' + second])


class Partial(Base):
    def test_malformed_bot_record_refuses_delivery(self):
        self.add(START)
        self.discord.members.append({'user': {'bot': True}})
        with self.assertRaises(TargetError):
            self.run_once()
        self.assertEqual(self.discord.attempts, 0)

    def test_reused_receipt_stops_remaining_parts(self):
        self.add(START)
        self.long_digest()
        def api(method, path, payload=None):
            reply = self.discord.api(method, path, payload)
            if method == 'POST':
                reply['id'] = '901'
            return reply
        weekly = self.connect(api=api)
        self.assertEqual(weekly.run(NOW), 'uncertain')
        self.assertEqual(weekly.run(NOW), 'uncertain')
        self.assertEqual(self.discord.attempts, 2)

    def fail(self, *_): raise OSError(SECRET)

    def test_failed_part_waits_then_resumes_original_text(self):
        self.add(START); self.long_digest()
        self.discord.on_post = lambda n: self.fail() if n == 2 else None
        self.assertEqual(self.run_once(), 'uncertain')
        self.assertEqual(self.run_once(), 'uncertain')
        self.assertEqual(self.discord.attempts, 2)  # Part 3 not tried, part 2 not repeated.

        self.connect().settle('2026-12-27')  # The owner looked: part 2 is not there.
        self.long_digest('y')
        self.assertEqual(self.run_once(), 'sent')
        self.assertEqual([c[:5] for c in self.discord.contents], ['[1/3]', '[2/3]', '[3/3]'])
        self.assertEqual(''.join(c[6:] for c in self.discord.contents), 'x' * 4500)
        self.assertEqual(self.run_once(), 'duplicate')

    def test_lost_acknowledgment_is_settled_without_resending(self):
        self.add(START); self.discord.after_post = self.fail
        self.assertEqual(self.run_once(), 'uncertain')
        self.discord.messages.append({'id': '77', 'channel_id': CHANNEL, 'content': 'other',
                                      'author': {'id': BOT, 'bot': True}})
        weekly = self.connect()
        with self.assertRaises(ValueError): weekly.settle('2026-12-27', '77')
        self.assertEqual(self.run_once(), 'uncertain')
        author = self.discord.messages[0]['author']
        author['id'] = '7'
        with self.assertRaises(ValueError): weekly.settle('2026-12-27', '901')
        self.assertEqual(self.run_once(), 'uncertain')
        author['id'] = BOT
        weekly.settle('2026-12-27', '901')
        self.assertEqual(self.run_once(), 'duplicate')
        self.assertEqual(self.discord.attempts, 1)

    def test_settle_refuses_when_nothing_is_uncertain(self):
        self.add(START); self.run_once()
        with self.assertRaises(ValueError): self.connect().settle('2026-12-27')
        self.assertEqual(self.run_once(), 'duplicate')

    def test_crash_during_send_is_not_repeated(self):
        self.add(START)
        def crash(_): raise KeyboardInterrupt
        self.discord.after_post = crash
        with self.assertRaises(KeyboardInterrupt): self.run_once()
        self.assertEqual(self.run_once(), 'uncertain')
        self.assertEqual(self.discord.attempts, 1)

    def test_mismatch_blocks_recording_and_retry(self):
        changes = [{'content': 'other'}, {'guild_id': '7'}, {'guild_id': None},
                   {'webhook_id': '7'}, {'author': {'id': '7', 'bot': True}},
                   {'author': {'id': BOT, 'bot': False}}, {'channel_id': '7'}]
        for n, change in enumerate(changes):
            with self.subTest(change=change):
                now = NOW + n * 7 * DAY
                self.add(START + n * 7 * DAY)
                self.discord.after_post = lambda _: self.discord.messages[-1].update(change)
                self.assertEqual(self.run_once(now), "uncertain")
                week = self.connect().db.execute('SELECT max(week) FROM weeks').fetchone()[0]
                with self.assertRaises(ValueError):
                    self.connect().settle(week, str(901 + n))
                self.assertEqual(self.run_once(now), "uncertain")
                self.assertEqual(self.discord.attempts, n + 1)

    def test_whitespace_mismatch(self):
        self.add(START)
        def pad(_):
            message = self.discord.messages[0]
            message['content'] += ' '
        self.discord.after_post = pad
        self.assertEqual(self.run_once(), "uncertain")
        with self.assertRaises(ValueError):
            self.connect().settle('2026-12-27', '901')

    def test_unexpected_reply_is_uncertain(self):
        for n, reply in enumerate(({'id': '901', 'channel_id': '7'}, {'channel_id': CHANNEL}, None)):
            with self.subTest(reply):
                now = NOW + n * 7 * DAY; self.add(START + n * 7 * DAY)
                def api(method, path, payload=None):
                    return reply if method == 'POST' else self.discord.api(method, path)
                self.assertEqual(self.connect(api=api).run(now), 'uncertain')

    def test_overlapping_runs_post_once(self):
        self.add(START); inner = []
        self.discord.on_post = lambda n: inner.append(self.run_once()) if n == 1 else None
        self.assertEqual(self.run_once(), 'sent')
        self.assertEqual(inner, ['uncertain'])
        self.assertEqual(self.discord.attempts, 1)


if __name__ == '__main__': unittest.main()
