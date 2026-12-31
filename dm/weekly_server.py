"""Weekly digest and connections for #weekly in the owner's private Discord server.

Offline: there is no client, token, schedule or network code here. The caller injects
api(method, path, payload=None), as for discord_dm.Session: synchronous, returning the
decoded JSON and raising unless Discord accepted the request.

A part is recorded before it is posted. If its outcome is then unknown, nothing more is
sent for that week until the owner looks at the channel and calls settle().
"""
from contextlib import closing
from datetime import datetime, time, timedelta, timezone
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import sys

import insights
import pilot_store
import relay
import relay_queue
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


def compose(db, start, end):
    """Return the text for items last processed in [start, end), or '' if there are none.

    Older items appear only as the other half of a match; later ones do not appear at all.
    """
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

    def __init__(self, folder, owner, guild, channel, api, tz=timezone.utc, *, bot, inbox=None):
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
        self.pilot = self.snapshot = None
        self.ledger = folder / 'weekly.sqlite3'
        self.db = None
        try:
            self._pin(folder.absolute(), inbox)
            if self.ledger.exists(): self._open(create=False)
        except BaseException:
            self.close()
            raise

    def _pin(self, folder, inbox):
        """Validate the actual snapshot used for composition; release locks before I/O."""
        def readonly(name):
            if not (folder / name).is_file() or (folder / name).is_symlink():
                raise ValueError('missing pilot store')
            return closing(sqlite3.connect((folder / name).as_uri() + '?mode=ro', uri=True))

        with readonly('server.sqlite3') as server, readonly('queue.sqlite3') as queue, \
                closing(discover.open_readonly(self.library)) as library:
            for store in (server, queue, library):
                store.execute('BEGIN')
            binding = server.execute('SELECT id,owner,guild,channel,bot FROM binding').fetchall()
            if inbox is None and binding: inbox = binding[0][3]
            if (not is_id(inbox) or inbox == self.destination
                    or binding != [(1, self.owner, self.guild, inbox, self.bot)]):
                raise ValueError('wrong target: inbox')
            self.pilot = relay_queue.identity(server)
            if not self.pilot: raise ValueError('legacy pilot')
            self.snapshot = sqlite3.connect(':memory:')
            library.backup(self.snapshot)
            pilot_store.check_pair(queue, self.snapshot, self.pilot)
            pilot_store.check_receipts(queue, self.snapshot, server)
            self.snapshot.execute('PRAGMA query_only=ON')

    def _open(self, *, create):
        flags = os.O_RDWR | os.O_NOFOLLOW | (os.O_CREAT if create else 0)
        os.close(os.open(self.ledger, flags, 0o600))
        self.db = sqlite3.connect(self.ledger, timeout=8)
        try:
            with self.db:
                self.db.execute('BEGIN IMMEDIATE')
                if self.pilot and create and not self.db.execute('SELECT 1 FROM sqlite_master').fetchone():
                    self.db.execute(relay_queue.PILOT)
                    self.db.execute('INSERT INTO pilot_identity VALUES(1,?)', (self.pilot,))
                if relay_queue.identity(self.db) != self.pilot:
                    raise ValueError('wrong weekly pilot')
                self.db.execute('CREATE TABLE IF NOT EXISTS binding(id INTEGER PRIMARY KEY, owner TEXT, guild TEXT, channel TEXT, bot TEXT)')
                if 'bot' not in {row[1] for row in self.db.execute('PRAGMA table_info(binding)')}:
                    raise ValueError('wrong target: legacy ledger lacks bot binding')
                target = (1, self.owner, self.guild, self.destination, self.bot)
                if create:
                    self.db.execute('INSERT OR IGNORE INTO binding VALUES(?,?,?,?,?)', target)
                if self.db.execute('SELECT id,owner,guild,channel,bot FROM binding').fetchall() != [target]:
                    raise ValueError('wrong target')
                self.db.execute('CREATE TABLE IF NOT EXISTS weeks(week TEXT PRIMARY KEY, body TEXT NOT NULL, done INTEGER NOT NULL DEFAULT 0)')
                # remote is NULL from just before the request until Discord's reply is recorded.
                self.db.execute('CREATE TABLE IF NOT EXISTS parts(week TEXT, part INTEGER, remote TEXT, PRIMARY KEY(week,part))')
                self.db.execute('CREATE TABLE IF NOT EXISTS weekly_checks(week TEXT PRIMARY KEY, checksum TEXT NOT NULL)')
        except BaseException:
            self.db.close(); self.db = None; raise

    def close(self):
        if self.db is not None: self.db.close()
        if self.snapshot is not None: self.snapshot.close()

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
                        and all(type(m['user'].get('bot', False)) is bool
                                and m['user'].get('system', False) is False for m in members))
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
        if self.db is None and self.ledger.exists(): self._open(create=False)
        try: stored, rows = self._state(key)
        except _Uncertain: return 'uncertain'
        if stored and stored[1]: return 'duplicate'
        if rows and rows[-1][1] is None: return 'uncertain'
        # A week that has started keeps its text, so the remaining parts still fit together.
        body = stored[0] if stored else compose(self.snapshot, start.timestamp(), end.timestamp())
        if not body: return 'empty'

        part = posted = 0

        def send(payload):
            nonlocal part, posted
            part += 1
            self.verify()  # Before the claim, so a refusal leaves nothing uncertain.
            if self.db is None: self._open(create=True)
            if self._claim(key, body, part):
                self._post(key, part, _weekly_payload(payload))
                posted += 1

        try:
            send_text(body, send)
            with self.db:
                self.db.execute('BEGIN IMMEDIATE')
                stored, rows = self._state(key)
                if not stored or stored[0] != body or len(rows) != part or rows[-1][1] is None:
                    raise _Uncertain
                self.db.execute('UPDATE weeks SET done=1 WHERE week=?', (key,))
                self._save_check(key, body, done=1)
        except _Uncertain: return 'uncertain'
        return 'sent' if posted else 'duplicate'

    def settle(self, week, message_id=None):
        """Record what the owner found in #weekly for a week's uncertain part; week is its end date.

        With message_id, check that message and count the part as delivered. Without, the part
        is not in the channel and the next run may send it. Stop any other run first.
        """
        if self.db is None and self.ledger.exists(): self._open(create=False)
        if self.db is None: raise ValueError('nothing uncertain')
        with self.db:
            self.db.execute('BEGIN IMMEDIATE')
            try: stored, rows = self._state(week)
            except _Uncertain: raise ValueError('invalid weekly ledger') from None
            if not rows or stored[1] or rows[-1][1] is not None: raise ValueError('nothing uncertain')
            part = len(rows)
            body = stored[0]
            if message_id is None:
                self.db.execute('DELETE FROM parts WHERE week=? AND part=? AND remote IS NULL', (week, part))
                if part == 1:  # Explicit absence: nothing delivered, start fresh next time.
                    self.db.execute('DELETE FROM weeks WHERE week=?', (week,))
                    self.db.execute('DELETE FROM weekly_checks WHERE week=?', (week,))
                else: self._save_check(week, body)
                return
        if not is_id(message_id): raise ValueError('message')
        self.verify()
        expected = []
        send_text(body, lambda payload: expected.append(_weekly_payload(payload)))
        try:
            found = self.api('GET', f'{self.base}/messages/{message_id}')
            matches = found['id'] == message_id and self._matches(
                found, expected[part - 1], week, part, reconciliation=True)
        except Exception: matches = False
        if not matches: raise ValueError('message mismatch')
        self._record(week, part, message_id)

    def _rows(self, key):
        return self.db.execute('SELECT part,remote FROM parts WHERE week=? ORDER BY part', (key,)).fetchall()

    def _checksum(self, key, body, rows, done):
        # Detect corruption, not a hostile writer with access to the private ledger.
        payloads = []
        try: send_text(body, lambda p: payloads.append(_weekly_payload(p)['content']))
        except ValueError: raise _Uncertain from None
        if not 0 < len(rows) <= len(payloads): raise _Uncertain
        if done and (len(rows) != len(payloads) or rows[-1][1] is None): raise _Uncertain
        seen = set()
        for index, (part, remote) in enumerate(rows, 1):
            if part != index: raise _Uncertain
            if remote is None and index == len(rows): continue
            if not is_id(remote) or remote in seen: raise _Uncertain
            seen.add(remote)
        data = [self.owner, self.guild, self.destination, self.bot, key, body, payloads, rows, done]
        return hashlib.sha256(json.dumps(data).encode()).hexdigest()

    def _save_check(self, key, body, done=0):
        checksum = self._checksum(key, body, self._rows(key), done)
        self.db.execute('INSERT OR REPLACE INTO weekly_checks VALUES(?,?)', (key, checksum))

    def _state(self, key):
        if self.db is None: return None, []
        stored = self.db.execute('SELECT body,done FROM weeks WHERE week=?', (key,)).fetchone()
        rows = self._rows(key)
        check = self.db.execute('SELECT checksum FROM weekly_checks WHERE week=?', (key,)).fetchone()
        if not stored:
            if rows or check: raise _Uncertain
        elif stored[1] == 1 and not check:
            # Legacy completion still requires a distinct receipt for every body part.
            self._checksum(key, stored[0], rows, stored[1])
        elif (stored[1] not in (0, 1) or not check
              or check[0] != self._checksum(key, stored[0], rows, stored[1])):
            raise _Uncertain
        return stored, rows

    def _claim(self, key, body, part):
        """Durably reserve a part before posting it; False if it was already delivered."""
        with self.db:
            self.db.execute('BEGIN IMMEDIATE')
            stored, rows = self._state(key)
            if not stored:
                if part != 1: raise _Uncertain
                self.db.execute('INSERT INTO weeks(week,body) VALUES(?,?)', (key, body))
            elif stored[0] != body or rows[-1][1] is None: raise _Uncertain
            if part <= len(rows): return False
            if part != len(rows) + 1 or (stored and stored[1]): raise _Uncertain
            self.db.execute('INSERT INTO parts VALUES(?,?,NULL)', (key, part))
            self._save_check(key, body)
            return True

    def _matches(self, message, payload, key, part, *, reconciliation=False):
        # A direct response belongs to this POST. An independent GET must prove it.
        nonce = f'{NAME}-{key}-{part}'
        return (message.get('nonce', None if reconciliation else nonce) == nonce
                and message.get('week', key) == key
                and type(message.get('part', part)) is int and message.get('part', part) == part
                and message['channel_id'] == self.destination
                and message.get('guild_id', self.guild) == self.guild
                and message.get('webhook_id') is None
                and self._is_bot(message['author'])
                and message['content'] == payload['content'])

    def _post(self, key, part, payload):
        try:
            reply = self.api('POST', self.base + '/messages',
                             dict(payload, nonce=f'{NAME}-{key}-{part}', enforce_nonce=True))
            delivered = is_id(reply['id']) and self._matches(reply, payload, key, part)
        except Exception: delivered = False
        if not delivered: raise _Uncertain
        try:
            self._record(key, part, reply['id'])
        except ValueError:
            raise _Uncertain from None

    def _record(self, key, part, remote):
        with self.db:
            self.db.execute('BEGIN IMMEDIATE')
            try: stored, rows = self._state(key)
            except _Uncertain: raise ValueError('invalid weekly ledger') from None
            if not stored or stored[1] or part != len(rows): raise ValueError('nothing uncertain')
            if self.db.execute('SELECT 1 FROM parts WHERE remote=?', (remote,)).fetchone():
                raise ValueError('message already recorded')
            updated = self.db.execute(
                'UPDATE parts SET remote=? WHERE week=? AND part=? AND remote IS NULL',
                (remote, key, part))
            if updated.rowcount != 1:
                raise ValueError('nothing uncertain')
            self._save_check(key, stored[0])
