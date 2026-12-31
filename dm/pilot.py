"""Private DM pilot: injected Discord transport -> receipts -> durable queue -> outbound.

Offline: there is no client, token or network code here. Run this file for a synthetic
demonstration in a temporary directory. The trusted transport must provide:

  events()                      iterable of raw message-create dicts
  channel(channel_id)           channel metadata from Discord itself: id, type and recipients,
                                where recipients excludes the bot, as in Discord's DM objects
  deliver(channel_id, payload)  synchronous; raises unless the message was accepted

Nothing is logged. Errors carry a fixed stage name, never the original text.
"""
import sqlite3
import sys
import tempfile
import time
from contextlib import closing
from pathlib import Path

import receipts
from inbox import is_id
from relay_queue import Queue

DM = 1
FIELDS = ('id', 'type', 'channel_id', 'guild_id', 'webhook_id', 'author', 'content')
OUTCOMES = ('queued', 'rejected', 'ignored', 'unacknowledged')
DEMO_NOTE = 'synthetic private note'


class PilotError(RuntimeError):
    """The pilot must stop. Its text is only a stage: events, channel or storage."""


def guarded(stage, call, *args):
    """Call, replacing any error with a PilotError that keeps no link to the original."""
    try: return call(*args)
    except Exception: pass
    raise PilotError(stage)  # Outside the handler, so the original is not even __context__.


def private_dm(channel, owner_id, channel_id):
    """Whether Discord's own metadata says this is the one-to-one DM with the owner."""
    if (not isinstance(channel, dict) or channel.get('id') != channel_id
            or type(channel.get('type')) is not int or channel['type'] != DM
            or channel.get('guild_id') is not None):
        return False
    recipients = channel.get('recipients')
    if not isinstance(recipients, list) or len(recipients) != 1: return False
    person = recipients[0]
    return isinstance(person, dict) and person.get('id') == owner_id and person.get('bot', False) is False


class Pilot:
    def __init__(self, transport, queue, owner_id, channel_id, *, clock=time.time):
        if not is_id(owner_id) or not is_id(channel_id): raise ValueError('Invalid pilot configuration')
        self.transport, self.queue, self.clock = transport, queue, clock
        self.owner_id, self.channel_id = owner_id, channel_id

    def handle(self, event):
        """Process one raw event and return one of OUTCOMES.

        'unacknowledged' means the reply failed. A valid job is stored by then, and a replay
        of the message repeats the same receipt. A channel or storage failure raises PilotError.
        """
        if not isinstance(event, dict) or event.get('channel_id') != self.channel_id: return 'ignored'
        # The event may not contradict the verified type, and never supplies it.
        claimed = event.get('channel_type', DM)
        if type(claimed) is not int or claimed != DM: return 'ignored'
        if isinstance(self.queue, Queue): guarded('storage', self.queue.require_unbound)
        channel = guarded('channel', self.transport.channel, self.channel_id)
        if not private_dm(channel, self.owner_id, self.channel_id): return 'ignored'

        trusted = {field: event[field] for field in FIELDS if field in event}
        trusted['channel_type'] = channel['type']
        # intake checks author, bot, webhook, guild and type, and returns only after the commit.
        receipt = guarded('storage', receipts.intake, trusted, self.owner_id, self.channel_id,
                          self.queue, self.clock())
        if receipt is None: return 'ignored'
        if isinstance(self.queue, Queue): guarded('storage', self.queue.require_unbound)
        try: receipts.send_receipt(receipt, self._deliver)
        except Exception: return 'unacknowledged'
        return receipt['status']

    def _deliver(self, payload):
        self.transport.deliver(self.channel_id, payload)  # Never a destination taken from an event.

    def run(self):
        """Handle events until the source ends; return counts only. PilotError stops the loop."""
        if isinstance(self.queue, Queue): guarded('storage', self.queue.require_unbound)
        counts = dict.fromkeys(OUTCOMES, 0)
        source, end = guarded('events', lambda: iter(self.transport.events())), object()
        while (event := guarded('events', next, source, end)) is not end:
            counts[self.handle(event)] += 1
        return counts


class SyntheticTransport:
    """Demonstration only: replays given events and records what would have been delivered."""
    def __init__(self, path, channel, events, offline=False):
        self.path, self.metadata, self.incoming, self.offline = path, channel, events, offline
        self.acks, self.durable = [], True

    def events(self): return iter(self.incoming)

    def channel(self, channel_id): return self.metadata

    def deliver(self, channel_id, payload):
        if payload['content'].startswith('Queued'):
            # A separate connection sees only what is already committed.
            reference = payload['message_reference']['message_id']
            self.durable &= reference in [row[1] for row in committed(self.path)]
        if self.offline: raise OSError('synthetic outage')
        self.acks.append(payload['content'])


def committed(path):
    with closing(sqlite3.connect(path)) as conn:
        return conn.execute('SELECT id, message_id FROM jobs ORDER BY id').fetchall()


def deny_network(name, _args):
    if name.startswith('socket.'): raise RuntimeError('network use is forbidden')


def demonstrate():
    """Run the pilot over synthetic events; return (label, passed) checks."""
    owner, stranger, channel_id = '1001', '1002', '2002'
    link = 'https://www.instagram.com/share/SYNTHETIC'

    def message(number, content=f'{link} {DEMO_NOTE}', **changes):
        return {'id': str(number), 'type': 0, 'channel_id': channel_id, 'author': {'id': owner},
                'content': content, **changes}

    dm = {'id': channel_id, 'type': DM, 'recipients': [{'id': owner}]}
    group = {**dm, 'recipients': [{'id': owner}, {'id': stranger}]}
    hostile = [message(11, author={'id': owner, 'bot': True}), message(12, webhook_id='5'),
               message(13, guild_id='6'), message(14, author={'id': stranger}),
               message(15, channel_id='2003'), message(16, channel_type=0)]
    checks = []
    with tempfile.TemporaryDirectory(prefix='relay-pilot-demo-') as folder:
        path = Path(folder) / 'queue.sqlite3'

        def session(channel, events, offline=False):
            """One process lifetime: open the store, run, close."""
            transport = SyntheticTransport(path, channel, events, offline)
            with closing(Queue(path)) as queue:
                counts = Pilot(transport, queue, owner, channel_id).run()
            return transport, {name: n for name, n in counts.items() if n}

        first, counts = session(dm, [message(1), message(2, 'no link here')])
        checks.append(('valid DM queued, invalid DM gets help', counts == {'queued': 1, 'rejected': 1}))
        checks.append(('job committed before its ack', first.durable and len(committed(path)) == 1))

        quiet, counts = session(dm, hostile)
        checks.append(('bot, webhook, guild, stranger, other channel ignored',
                       counts == {'ignored': len(hostile)} and not quiet.acks))
        quiet, counts = session(group, [message(17)])
        checks.append(('extra recipient ignored', counts == {'ignored': 1} and not quiet.acks))

        again, counts = session(dm, [message(1), message(1, 'edited')])
        checks.append(('replay after restart repeats the same ack',
                       counts == {'queued': 2} and again.acks == first.acks[:1] * 2))

        lost, counts = session(dm, [message(3)], offline=True)
        checks.append(('lost ack leaves a durable job', counts == {'unacknowledged': 1} and lost.durable))
        _, counts = session(dm, [message(3)])
        checks.append(('replay recovers the lost ack', counts == {'queued': 1}))
        checks.append(('exactly two jobs stored', [row[1] for row in committed(path)] == ['1', '3']))
    checks.append(('temporary store removed', not Path(folder).exists()))
    return checks


def main():
    sys.addaudithook(deny_network)
    checks = demonstrate()
    for label, passed in checks: print('ok  ' if passed else 'FAIL', label)
    if not all(passed for _, passed in checks): return 'Demonstration failed'
    print('Demonstration passed: offline, synthetic data only')


if __name__ == '__main__':
    sys.exit(main())
