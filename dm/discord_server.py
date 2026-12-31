"""Dedicated Discord guild text channel -> durable queue -> receipts and results. Needs --live.

Reads one channel over REST and accepts messages from its owner only. The first pass records
where the channel currently ends; only later messages are read. Run worker.py separately,
without the RELAY_ variables: it needs no Discord access. The separate weekly action
sends the last completed UTC week only to RELAY_WEEKLY_CHANNEL_ID (#weekly).
"""
import argparse
from collections import Counter
from contextlib import closing
import fcntl
import http.client
import json
import os
from pathlib import Path
import re
import signal
import sqlite3
import stat
import sys
import threading
import time

from inbox import LINK, is_id
from outbound import send_text
import receipts
import pilot_store
import relay
import relay_queue
from relay_queue import Queue

TEXT_CHANNEL = 0
MESSAGE, REPLY = 0, 19
PAGE, MAX_PAGES = 100, 5  # Per cycle. A longer backlog continues from the cursor in the next one.
MAX_BODY = 4 * 1048576  # A full page of long messages with embeds can exceed 1 MiB.
MAX_BACKOFF, MAX_RETRY_AFTER = 300, 86400


class Unavailable(RuntimeError):
    """Discord could not answer now; the same step may be repeated after delay seconds."""
    def __init__(self, delay=None):
        super().__init__('Discord unavailable')
        self.delay = delay


class Refused(RuntimeError):
    """Discord rejected the request; repeating it will not help."""
    def __init__(self):
        super().__init__('Discord refused the request')


def verify(api, guild, channel, bot, owner):
    """Raise unless Discord itself confirms the bot account and the exact guild text channel."""
    me = api('GET', '/users/@me')
    if not isinstance(me, dict) or me.get('id') != bot or me.get('bot') is not True:
        raise ValueError('bot identity')
    meta = api('GET', '/channels/' + channel)
    if (not isinstance(meta, dict) or meta.get('id') != channel or meta.get('guild_id') != guild
            or type(meta.get('type')) is not int or meta['type'] != TEXT_CHANNEL):
        raise ValueError('channel')
    path = '/guilds/' + guild
    info = api('GET', path)
    if not isinstance(info, dict) or info.get('id') != guild or info.get('owner_id') != owner:
        raise ValueError('guild owner')
    members = api('GET', path + '/members?limit=3')
    if not isinstance(members, list) or len(members) != 2:
        raise ValueError('membership')
    identities = set()
    for member in members:
        user = member.get('user') if isinstance(member, dict) else None
        if not isinstance(user, dict) or not is_id(user.get('id')):
            raise ValueError('member')
        flag = user.get('bot', False)
        if type(flag) is not bool or user.get('system', False) is not False:
            raise ValueError('member')
        identities.add((user['id'], flag))
    if identities != {(owner, False), (bot, True)}:
        raise ValueError('membership')


class Session:
    """The only poller of one folder. Holds the cursor and which replies were delivered."""

    def __init__(self, folder, *, owner, guild, channel, bot, api, clock=time.time):
        ids = (owner, guild, channel, bot)
        if not all(is_id(value) for value in ids) or owner == bot:
            raise ValueError('configuration')
        if (folder.is_symlink() or not folder.is_dir() or folder.stat().st_mode & 0o077
                or folder.stat().st_uid != os.getuid()):
            raise ValueError('private directory required')
        self.owner, self.guild, self.destination, self.bot = ids
        self.api, self.clock, self.base = api, clock, '/channels/' + channel
        self.db = self.queue = None
        # Not the directory itself: worker.py locks that.
        self.lock = os.open(folder / 'server.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            path = folder / 'server.sqlite3'
            os.close(os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600))
            self.db = sqlite3.connect(path)
            fresh = not self.db.execute('SELECT 1 FROM sqlite_master').fetchone()
            self.queue = Queue(folder / 'queue.sqlite3')
            library = folder / 'relay.sqlite3'
            if fresh:
                with closing(relay.open_db(library)):
                    pass
                self.db.execute('ATTACH DATABASE ? AS inbox', (str(folder / 'queue.sqlite3'),))
                self.db.execute('ATTACH DATABASE ? AS library', (str(library),))
            with self.db:
                self.db.execute('BEGIN IMMEDIATE')
                if fresh:
                    pilot_store.enroll(self.db)
                self.db.execute('''CREATE TABLE IF NOT EXISTS binding(id INTEGER PRIMARY KEY,
                    owner TEXT, guild TEXT, channel TEXT, bot TEXT)''')
                if fresh:
                    self.db.execute('INSERT INTO binding VALUES(1,?,?,?,?)', ids)
                if self.db.execute('SELECT * FROM binding').fetchall() != [(1, *ids)]:
                    raise ValueError('wrong inbox')
                self.db.execute('CREATE TABLE IF NOT EXISTS cursor(id INTEGER PRIMARY KEY, message TEXT NOT NULL)')
                # stage: 'ack' or 'help' answers a message; 'wait' and 'ready' report its job.
                self.db.execute('''CREATE TABLE IF NOT EXISTS sent(source TEXT, stage TEXT,
                    remote TEXT NOT NULL UNIQUE, PRIMARY KEY(source,stage))''')
                self.db.execute('''CREATE TABLE IF NOT EXISTS pending(source TEXT, stage TEXT,
                    content TEXT NOT NULL, PRIMARY KEY(source,stage))''')
            if fresh:
                self.db.execute('DETACH DATABASE inbox')
                self.db.execute('DETACH DATABASE library')
            pilot = relay_queue.identity(self.db)
            with self.queue.reader() as queue:
                if pilot != relay_queue.identity(queue):
                    raise ValueError('wrong queue')
                if pilot or library.exists():
                    with closing(sqlite3.connect(library.absolute().as_uri() + '?mode=ro', uri=True)) as db:
                        pilot_store.check_pair(queue, db, pilot)
            self.queue.bind_server_intake(pilot)
        except BaseException:
            self.close()
            raise

    def close(self):
        if self.queue: self.queue.close()
        if self.db: self.db.close()
        if self.lock is not None: os.close(self.lock)
        self.queue = self.db = self.lock = None

    def cycle(self, stopped=lambda: False):
        """Read new messages, then report finished jobs. Return counts of message outcomes.

        Any error leaves the cursor before the message concerned, so the next cycle, or the
        next process, repeats that message; the queue and the sent table keep it single.
        """
        if self.db.execute('SELECT 1 FROM pending').fetchone():
            raise ValueError('reconciliation required')
        counts = Counter()
        cursor = self._cursor()
        if cursor is None:
            latest = self._page('?limit=1', 1, -1)
            self._advance(latest[0]['id'] if latest else '0')
        else:
            for _ in range(MAX_PAGES):
                page = self._page(f'?limit={PAGE}&after={cursor}', PAGE, int(cursor))
                for event in page:
                    if stopped(): return dict(counts)
                    counts[self._take(event)] += 1
                    self._advance(event['id'])
                    cursor = event['id']
                if len(page) < PAGE: break
        self._report(stopped)
        return dict(counts)

    def _cursor(self):
        row = self.db.execute('SELECT message FROM cursor WHERE id=1').fetchone()
        return row[0] if row else None

    def _advance(self, source):
        with self.db: self.db.execute('INSERT OR REPLACE INTO cursor VALUES(1,?)', (source,))

    def _verify(self):
        verify(self.api, self.guild, self.destination, self.bot, self.owner)

    def _page(self, query, limit, floor):
        """Return one page, oldest first. Anything but this channel's newer messages is an error."""
        self._verify()
        page = self.api('GET', self.base + '/messages' + query)
        if not isinstance(page, list) or len(page) > limit:
            raise ValueError('page')
        seen = set()
        for event in page:
            if (not isinstance(event, dict) or not is_id(event.get('id')) or int(event['id']) <= floor
                    or event['id'] in seen or event.get('channel_id') != self.destination):
                raise ValueError('page')
            seen.add(event['id'])
        return sorted(page, key=lambda event: int(event['id']))

    def _from_owner(self, event):
        author, kind = event.get('author'), event.get('type')
        return (isinstance(author, dict) and author.get('id') == self.owner
                and author.get('bot', False) is False and author.get('system', False) is False
                and event.get('webhook_id') is None
                and event.get('guild_id') in (None, self.guild)  # REST messages omit it.
                and type(kind) is int and kind in (MESSAGE, REPLY))

    def _take(self, event):
        source = event['id']
        if self.db.execute("SELECT 1 FROM sent WHERE source=? AND stage IN ('ack','help')", (source,)).fetchone():
            return 'replay'
        if not self._from_owner(event): return 'ignored'
        content = event.get('content') if event['type'] == MESSAGE else self._context(event)
        if content is None: return 'ignored'
        # The shared parser accepts only the owner's DM shape. Everything that shape vouches for
        # was checked above against the guild rules, so pass just the message in that form.
        receipt = receipts.intake({'id': source, 'type': 0, 'channel_id': self.destination, 'channel_type': 1,
                                   'author': {'id': self.owner}, 'content': content},
                                  self.owner, self.destination, self.queue, self.clock())
        if receipt is None: raise RuntimeError('intake')
        stage = 'ack' if receipt['status'] == 'queued' else 'help'
        receipts.send_receipt(receipt, lambda payload: self._post(payload, stage))
        return receipt['status']

    def _context(self, event):
        """Return a reply's note with the link it is about, or None if that is not established."""
        ref, note = event.get('message_reference'), event.get('content')
        if (not isinstance(ref, dict) or ref.get('channel_id') != self.destination
                or ref.get('guild_id') not in (None, self.guild) or ref.get('type', 0) != 0
                or not is_id(ref.get('message_id')) or not isinstance(note, str)
                or not note.strip() or LINK.search(note)):
            return None
        row = self.db.execute('SELECT source FROM sent WHERE remote=?', (ref['message_id'],)).fetchone()
        job = self.queue.original_id(row[0]) if row else None
        if not job: return None
        url = self.queue.get(job)['url']
        # As in discord_dm: a mutable share URL is not a stable capture binding.
        return None if '/share/' in url else url + ' ' + note

    def _report(self, stopped):
        """Announce finished jobs that were acknowledged here; other jobs in the queue stay silent."""
        for source, waited in self.db.execute('''SELECT source, EXISTS(SELECT 1 FROM sent w
                WHERE w.source=a.source AND w.stage='wait') FROM sent a WHERE stage='ack'
                AND NOT EXISTS(SELECT 1 FROM sent r WHERE r.source=a.source AND r.stage='ready')
                ORDER BY length(source), source''').fetchall():
            if stopped(): return
            job = self.queue.original_id(source)
            item = self.queue.get(job) if job else None
            if item is None: continue
            if item['status'] == 'prepared':
                stage, detail = 'ready', 'Draft ready for private review.'
            elif item['status'] != 'waiting' or waited: continue
            elif '/share/' in item['url']:
                stage, detail = 'wait', 'Send the direct Reel link as a new message with your note.'
            else:
                stage, detail = 'wait', 'Reply to this message with the missing detail or your goal.'

            def deliver(payload, source=source, stage=stage):
                self._post({**payload, 'message_reference': {'message_id': source}}, stage)

            send_text(f'#{job}: {detail}', deliver)

    def _post(self, payload, stage):
        source = payload['message_reference']['message_id']
        self._verify()
        with self.db:
            self.db.execute('INSERT INTO pending VALUES(?,?,?)', (source, stage, payload['content']))
        # A deleted original must not block the queue, so the reply then stands alone.
        try:
            response = self.api('POST', self.base + '/messages', {
                **payload, 'message_reference': {'message_id': source, 'fail_if_not_exists': False},
                'nonce': stage + source, 'enforce_nonce': True})
        except (Rejected, RateLimited):
            with self.db:
                self.db.execute('DELETE FROM pending WHERE source=? AND stage=? AND content=?',
                                (source, stage, payload['content']))
            raise
        self._confirm(source, stage, response, payload['content'])

    def reconcile(self, source, stage, remote):
        if not is_id(remote) or not is_id(source) or int(remote) <= int(source):
            raise ValueError('remote')
        row = self.db.execute('SELECT content FROM pending WHERE source=? AND stage=?',
                              (source, stage)).fetchone()
        if not row:
            raise ValueError('no reservation')
        self._verify()
        response = self.api('GET', self.base + '/messages/' + remote)
        if not isinstance(response, dict) or response.get('id') != remote:
            raise ValueError('remote')
        ref = response.get('message_reference')
        if (not isinstance(ref, dict) or ref.get('message_id') != source
                or ref.get('type', 0) != 0 or ref.get('channel_id') != self.destination
                or ref.get('guild_id', self.guild) != self.guild):
            raise ValueError('reference')
        self._confirm(source, stage, response, row[0])

    def _confirm(self, source, stage, response, content):
        author = response.get('author') if isinstance(response, dict) else None
        if (not isinstance(author, dict) or author.get('id') != self.bot
                or author.get('bot') is not True or response.get('webhook_id') is not None
                or response.get('content') != content or response.get('guild_id', self.guild) != self.guild
                or response.get('channel_id') != self.destination or not is_id(response.get('id'))
                or int(response['id']) <= int(source)):
            raise ValueError('delivery')
        with self.db:
            self.db.execute('INSERT INTO sent VALUES(?,?,?)', (source, stage, response['id']))
            self.db.execute('DELETE FROM pending WHERE source=? AND stage=?', (source, stage))


class Rejected(Refused):
    pass


class RateLimited(Unavailable):
    pass


def request(method, path, payload=None, *, credential):
    """One HTTPS call to Discord, never redirected. Errors carry no response or credential text."""
    headers = {'Authorization': 'Bot ' + credential, 'Content-Type': 'application/json',
               'User-Agent': 'DiscordBot (https://discord.com, 1.0)'}
    body = None if payload is None else json.dumps(payload).encode()
    status = delay = data = None
    try:
        with closing(http.client.HTTPSConnection('discord.com', timeout=10)) as client:
            client.request(method, '/api/v10' + path, body=body, headers=headers)
            response = client.getresponse()
            status = response.status
            if status == 429: delay = retry_after(response.getheader('Retry-After'))
            elif status == 200: data = response.read(MAX_BODY + 1)
    except (OSError, http.client.HTTPException):
        status = None
    # Raised outside the handler, so the original error is not even __context__.
    if status == 429: raise RateLimited(delay)
    if status in (400, 401, 403, 404): raise Rejected()
    if status is None or status >= 500: raise Unavailable(delay)
    if status != 200 or len(data) > MAX_BODY: raise Refused()
    return json.loads(data)


def retry_after(value):
    try: seconds = float(value)
    except (TypeError, ValueError): return None
    return min(seconds, MAX_RETRY_AFTER) if seconds >= 0 else None  # Also rejects NaN.


def loop(session, stop, interval):
    """Cycle until stopped. Only outages are retried; any other error ends the process."""
    failures = 0
    while not stop.is_set():
        try:
            session.cycle(stop.is_set)
            failures, delay = 0, interval
        except Unavailable as error:
            failures += 1
            delay = max(interval, min(MAX_BACKOFF, interval * 2 ** min(failures, 10))
                        if error.delay is None else error.delay)
        stop.wait(delay)


def settings():
    """Take the credential out of the environment, so that no child process can inherit it."""
    credential = os.environ.pop('RELAY_DISCORD_TOKEN', '')
    ids = {name: os.environ.get(f'RELAY_{name.upper()}_ID') for name in ('owner', 'guild', 'channel', 'bot')}
    if not re.fullmatch(r'[\x21-\x7e]+', credential) or not all(is_id(value) for value in ids.values()):
        raise ValueError('configuration')
    return credential, ids


def deliver_weekly(folder, api, owner, guild, channel, bot):
    """One completed UTC week, using an initialized server pilot, never the inbox route."""
    from weekly_server import Weekly

    destination = os.environ.get('RELAY_WEEKLY_CHANNEL_ID')
    if not is_id(destination) or destination == channel or owner == bot:
        raise ValueError('weekly configuration')
    folder = folder.absolute()
    info = folder.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError('private pilot required')
    for name in ('server.sqlite3', 'queue.sqlite3', 'relay.sqlite3', 'weekly.sqlite3'):
        for suffix in ('', '-journal', '-wal', '-shm'):
            try:
                info = (folder / (name + suffix)).lstat()
            except FileNotFoundError:
                if suffix or name == 'weekly.sqlite3': continue
                raise
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                    or info.st_nlink != 1 or info.st_mode & 0o077 or not suffix and not info.st_size):
                raise ValueError('private store required')
    # Do not open Session: it could initialize a new binding in an unrelated folder.
    def readonly(name):
        return closing(sqlite3.connect((folder / name).as_uri() + '?mode=ro', uri=True))

    if (folder / 'weekly.sqlite3').exists():
        with readonly('weekly.sqlite3') as db:
            db.execute('SELECT week,body,done FROM weeks LIMIT 0')
            db.execute('SELECT week,part,remote FROM parts LIMIT 0')
            binding = db.execute('SELECT id,owner,guild,channel,bot FROM binding').fetchall()
            if binding != [(1, owner, guild, destination, bot)]: raise ValueError('wrong weekly ledger')
    with closing(Weekly(folder, owner, guild, destination, api, bot=bot, inbox=channel)) as weekly:
        result = weekly.run(time.time())
    if result == 'uncertain':
        print('Weekly delivery uncertain. Inspect #weekly before recovery.', file=sys.stderr)
        return 1
    if result == 'sent': print(result)
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument('folder', type=Path)
    parser.add_argument('action', choices=['check', 'once', 'run', 'reconcile', 'weekly'])
    parser.add_argument('--delivery', nargs=3, metavar=('SOURCE', 'STAGE', 'REMOTE'))
    parser.add_argument('--live', action='store_true', required=True, help='allow contact with Discord')
    parser.add_argument('--interval', type=int, default=10, help='seconds between cycles (2-3600)')
    args = parser.parse_args(argv)
    if not 2 <= args.interval <= 3600:
        parser.error('invalid interval')
    if (args.action == 'reconcile') != bool(args.delivery):
        parser.error('reconcile requires --delivery SOURCE STAGE REMOTE')
    credential, ids = settings()

    def api(method, path, payload=None):
        return request(method, path, payload, credential=credential)

    if args.action == 'weekly':
        return deliver_weekly(args.folder, api, **ids)
    if args.action == 'check':
        verify(api, ids['guild'], ids['channel'], ids['bot'], ids['owner'])
        print('Bot and server text channel verified')
        return
    with closing(Session(args.folder, api=api, **ids)) as session:
        if args.action == 'reconcile':
            session.reconcile(*args.delivery)
            return
        if args.action == 'once':
            print(json.dumps(session.cycle(), sort_keys=True))
            return
        stop = threading.Event()
        for name in (signal.SIGTERM, signal.SIGINT):
            signal.signal(name, lambda *_: stop.set())
        loop(session, stop, args.interval)


def cli(argv=None):
    try:
        return main(argv) or 0
    except Exception:  # Its text may hold private data.
        print('Discord operation stopped. Check configuration, delivery and service availability.', file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(cli())
