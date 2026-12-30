"""Weekly digest and connections for #weekly in the owner's private Discord server.

Offline: there is no client, token, schedule or network code here. The caller injects
api(method, path, payload=None), as for discord_dm.Session: synchronous, returning the
decoded JSON and raising unless Discord accepted the request.

A part is recorded before it is posted. If its outcome is then unknown, nothing more is
sent for that week until the owner looks at the channel and calls settle().
"""
from contextlib import closing
from datetime import datetime, time, timedelta, timezone
import importlib.util
import os
from pathlib import Path
import sqlite3
import sys

import insights
import relay
from inbox import is_id
from outbound import send_text

# discover.py lives one level up. Its own imports resolve to this folder's relay and
# insights, already loaded above, so it reads this folder's database format.
_spec = importlib.util.spec_from_file_location(
    'relay_discover', Path(__file__).resolve().parent.parent / 'discover.py')
discover = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(discover)

NAME = 'weekly'
TEXT_CHANNEL = 0
MEMBER_PAGE = 1000  # Discord's maximum. A full page may hide more members, so it is refused.
MAX_DELAY = 2 * 86400  # Seconds after the week ends; later than this the digest is stale.
MAX_CONNECTIONS = 2
MAX_WORDS = 160  # As in relay.digest_for.


class TargetError(RuntimeError):
    """The destination could not be verified. The part being sent was not posted."""


class _Uncertain(Exception):
    """Stop sending: a part may or may not have been delivered."""


def week(now, tz=timezone.utc):
    """Return (start, end) of the latest completed week, Sunday 00:00 to Sunday 00:00 in tz."""
    today = datetime.fromtimestamp(now, tz).date()
    sunday = today - timedelta(days=(today.weekday() + 1) % 7)
    return tuple(datetime.combine(day, time.min, tzinfo=tz) for day in (sunday - timedelta(days=7), sunday))


def compose(path, start, end):
    """Return the text for items last processed in [start, end), or '' if there are none.

    Older items appear only as the other half of a match; later ones do not appear at all.
    """
    with closing(sqlite3.connect(':memory:')) as db:  # One private snapshot for every query.
        with closing(discover.open_readonly(path)) as library: library.backup(db)
        db.row_factory = sqlite3.Row
        items = [i for i in relay.items(db) if i['updated'] < end]
        fresh = {i['id'] for i in items if i['updated'] >= start}
        text = insights.digest(items, fresh)
        if not text: return ''
        # Unlimited, because the limit applies before pairs without a fresh item are removed.
        connections = discover.discover(db, limit=sys.maxsize)['connections']

    known = {i['id'] for i in items}
    shown = {tuple(m['evidence']) for m in insights.match(items, fresh)[:insights.MAX_MATCHES]}
    lines = []
    for found in connections:
        pair = tuple(found['captures'])
        if len(lines) == MAX_CONNECTIONS: break
        if pair in shown or not known.issuperset(pair) or fresh.isdisjoint(pair): continue
        names = ' and '.join(f'#{n}' if n in fresh else f'#{n} (older)' for n in pair)
        line = f'Connection: {names}. {found["reasons"][0].split(" (")[0]}.'
        if len('\n'.join([text, *lines, line]).split()) > MAX_WORDS: break
        lines.append(line)
    return '\n'.join([text, *lines])


def _weekly_payload(payload):
    # Trim after splitting so stored bodies, part numbers and reservations stay stable.
    return dict(payload, content=payload['content'].rstrip())


class Weekly:
    """Delivery to one verified channel. folder holds relay.sqlite3 and this ledger."""

    def __init__(self, folder, owner, guild, channel, api, tz=timezone.utc, *, bot):
        if owner == bot or not all(is_id(value) for value in (owner, guild, channel, bot)):
            raise ValueError('configuration')
        self.bot = bot
        folder = Path(folder)
        if (folder.is_symlink() or not folder.is_dir() or folder.stat().st_mode & 0o077
                or folder.stat().st_uid != os.getuid()):
            raise ValueError('private directory required')
        self.owner, self.guild, self.destination, self.api, self.tz = owner, guild, channel, api, tz
        self.base = '/channels/' + channel
        self.library = folder / 'relay.sqlite3'
        ledger = folder / 'weekly.sqlite3'
        os.close(os.open(ledger, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600))
        self.db = sqlite3.connect(ledger, timeout=8)
        try:
            with self.db:
                self.db.execute('BEGIN IMMEDIATE')
                self.db.execute('CREATE TABLE IF NOT EXISTS binding(id INTEGER PRIMARY KEY, owner TEXT, guild TEXT, channel TEXT, bot TEXT)')
                if 'bot' not in {row[1] for row in self.db.execute('PRAGMA table_info(binding)')}:
                    raise ValueError('wrong target: legacy ledger lacks bot binding')
                target = (owner, guild, channel, bot)
                self.db.execute('INSERT OR IGNORE INTO binding VALUES(1,?,?,?,?)', target)
                if self.db.execute('SELECT owner,guild,channel,bot FROM binding').fetchall() != [target]:
                    raise ValueError('wrong target')
                self.db.execute('CREATE TABLE IF NOT EXISTS weeks(week TEXT PRIMARY KEY, body TEXT NOT NULL, done INTEGER NOT NULL DEFAULT 0)')
                # remote is NULL from just before the request until Discord's reply is recorded.
                self.db.execute('CREATE TABLE IF NOT EXISTS parts(week TEXT, part INTEGER, remote TEXT, PRIMARY KEY(week,part))')
        except BaseException:
            self.db.close(); raise

    def close(self): self.db.close()

    def _is_bot(self, user):
        return user['id'] == self.bot and user['bot'] is True

    def verify(self):
        """Raise TargetError unless this is #weekly in a server with only the owner and configured bot."""
        try:
            me = self.api('GET', '/users/@me')
            guild = self.api('GET', f'/guilds/{self.guild}')
            channel = self.api('GET', self.base)
            members = self.api('GET', f'/guilds/{self.guild}/members?limit={MEMBER_PAGE}')
            verified = (self._is_bot(me) and guild['id'] == self.guild and guild['owner_id'] == self.owner
                        and channel['id'] == self.destination and channel['guild_id'] == self.guild
                        and type(channel['type']) is int and channel['type'] == TEXT_CHANNEL
                        and channel['name'] == NAME
                        and isinstance(members, list) and len(members) == 2
                        and {(m['user']['id'], m['user'].get('bot', False)) for m in members}
                        == {(self.owner, False), (self.bot, True)}
                        and all(type(m['user'].get('bot', False)) is bool for m in members))
        except Exception: verified = False
        if not verified: raise TargetError('target not verified')  # Outside the handler: no private context.

    def run(self, now):
        """Send the latest completed week once.

        Returns 'sent', 'empty', 'stale', 'duplicate' or 'uncertain'. Raises TargetError if the
        destination fails verification; that and storage errors never cause a resend.
        """
        start, end = week(now, self.tz)
        if now > end.timestamp() + MAX_DELAY: return 'stale'
        key = end.date().isoformat()
        stored = self.db.execute('SELECT body,done FROM weeks WHERE week=?', (key,)).fetchone()
        if stored and stored[1]: return 'duplicate'
        if self._unsettled(key): return 'uncertain'
        # A week that has started keeps its text, so the remaining parts still fit together.
        body = stored[0] if stored else compose(self.library, start.timestamp(), end.timestamp())
        if not body: return 'empty'

        part = posted = 0

        def send(payload):
            nonlocal part, posted
            part += 1
            self.verify()  # Before the claim, so a refusal leaves nothing uncertain.
            if self._claim(key, body, part):
                self._post(key, part, _weekly_payload(payload))
                posted += 1

        try: send_text(body, send)
        except _Uncertain: return 'uncertain'
        with self.db: self.db.execute('UPDATE weeks SET done=1 WHERE week=?', (key,))
        return 'sent' if posted else 'duplicate'

    def settle(self, week, message_id=None):
        """Record what the owner found in #weekly for a week's uncertain part; week is its end date.

        With message_id, check that message and count the part as delivered. Without, the part
        is not in the channel and the next run may send it. Stop any other run first.
        """
        part = self._unsettled(week)
        if not part: raise ValueError('nothing uncertain')
        if message_id is None:
            with self.db: self.db.execute('DELETE FROM parts WHERE week=? AND part=? AND remote IS NULL', (week, part))
            return
        if not is_id(message_id): raise ValueError('message')
        self.verify()
        expected = []
        body = self.db.execute('SELECT body FROM weeks WHERE week=?', (week,)).fetchone()[0]
        send_text(body, lambda payload: expected.append(_weekly_payload(payload)))
        try:
            found = self.api('GET', f'{self.base}/messages/{message_id}')
            matches = found['id'] == message_id and self._matches(found, expected[part - 1])
        except Exception: matches = False
        if not matches: raise ValueError('message mismatch')
        self._record(week, part, message_id)

    def _unsettled(self, key):
        row = self.db.execute('SELECT part FROM parts WHERE week=? AND remote IS NULL', (key,)).fetchone()
        return row[0] if row else None

    def _claim(self, key, body, part):
        """Durably reserve a part before posting it; False if it was already delivered."""
        with self.db:
            self.db.execute('BEGIN IMMEDIATE')
            self.db.execute('INSERT OR IGNORE INTO weeks(week,body) VALUES(?,?)', (key, body))
            # An overlapping run may have started this week with other text.
            if self.db.execute('SELECT body FROM weeks WHERE week=?', (key,)).fetchone()[0] != body: raise _Uncertain
            row = self.db.execute('SELECT remote FROM parts WHERE week=? AND part=?', (key, part)).fetchone()
            if row and row[0] is None: raise _Uncertain
            if row: return False
            self.db.execute('INSERT INTO parts VALUES(?,?,NULL)', (key, part))
            return True

    def _matches(self, message, payload):
        return (message['channel_id'] == self.destination
                and message.get('guild_id', self.guild) == self.guild
                and message.get('webhook_id') is None
                and self._is_bot(message['author'])
                and message['content'] == payload['content'])

    def _post(self, key, part, payload):
        try:
            reply = self.api('POST', self.base + '/messages',
                             dict(payload, nonce=f'{NAME}-{key}-{part}', enforce_nonce=True))
            delivered = is_id(reply['id']) and self._matches(reply, payload)
        except Exception: delivered = False
        if not delivered: raise _Uncertain
        try:
            self._record(key, part, reply['id'])
        except ValueError:
            raise _Uncertain from None

    def _record(self, key, part, remote):
        with self.db:
            self.db.execute('BEGIN IMMEDIATE')
            if self.db.execute('SELECT 1 FROM parts WHERE remote=?', (remote,)).fetchone():
                raise ValueError('message already recorded')
            updated = self.db.execute(
                'UPDATE parts SET remote=? WHERE week=? AND part=? AND remote IS NULL',
                (remote, key, part))
            if updated.rowcount != 1:
                raise ValueError('nothing uncertain')
