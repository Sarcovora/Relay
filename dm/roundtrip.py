"""Offline rehearsal: synthetic DM -> Pilot receipt -> restart -> bridge -> Relay history.

Real Queue and Relay SQLite files in a disposable directory. The transport, link resolver,
analyzer and clock are synthetic. Output is fixed labels only, never a note or a link.
"""
import sqlite3
import sys
import tempfile
from contextlib import closing
from pathlib import Path

import bridge
import relay
from pilot import DM, Pilot, SyntheticTransport, deny_network
from relay_queue import MAX_ATTEMPTS, RETRY_DELAY, Queue

OWNER, CHANNEL = '1001', '2002'
REEL = 'https://www.instagram.com/reel/SYNTH_A/'
OTHER = 'https://www.instagram.com/reel/SYNTH_B/'
SHARE = 'https://www.instagram.com/share/SYNTH_share'  # Resolves to REEL.
BLOCKED = 'https://www.instagram.com/share/SYNTH_blocked'
FIRST, SECOND = 'first synthetic note', 'second synthetic note'
LEASE = 60
TABLES = ('captures', 'sources', 'analyses', 'decisions', 'messages', 'arrivals')


class LostAcknowledgement(Exception):
    """Stands in for a worker that dies just before it acknowledges a job."""


def message(number, url, note):
    return {'id': str(number), 'type': 0, 'channel_id': CHANNEL, 'author': {'id': OWNER},
            'content': f'{url} {note}'}


def resolve(url):
    if url != SHARE: raise PermissionError('synthetic login wall')
    return REEL


class Rehearsal:
    """Both stores, reopened from disk on restart(), with a clock that moves only when told."""

    def __init__(self, folder):
        self.queue_path, self.relay_path = Path(folder) / 'queue.sqlite3', Path(folder) / 'relay.sqlite3'
        self.now, self.analyzed = 1000.0, []
        self.queue = self.db = None
        self.open()

    def open(self):
        self.queue = Queue(self.queue_path)
        self.db = relay.open_db(self.relay_path)

    def close(self):
        if self.queue: self.queue.close()
        if self.db: self.db.close()
        self.queue = self.db = None

    def restart(self):
        self.close()
        self.open()

    def ingest(self, *events):
        """Run the Pilot; return (outcome counts, receipts sent, each job committed before its receipt)."""
        channel = {'id': CHANNEL, 'type': DM, 'recipients': [{'id': OWNER}]}
        transport = SyntheticTransport(self.queue_path, channel, events)
        counts = Pilot(transport, self.queue, OWNER, CHANNEL, clock=lambda: self.now).run()
        return {name: n for name, n in counts.items() if n}, transport.acks, transport.durable

    def analyze(self, request):
        self.analyzed.append(request)
        return {'title': f"Synthetic draft {len(request['sources'])}", 'tags': ['synthetic'],
                'outcome': 'Synthetic outcome', 'next_step': 'Synthetic step'}

    def process(self):
        return bridge.process_one(self.queue, self.db, resolver=resolve, analyzer=self.analyze,
                                  clock=lambda: self.now, lease=LEASE)

    def process_without_finish(self):
        """Do a job's work but lose its acknowledgement, then restart."""
        def lost(*_args): raise LostAcknowledgement
        self.queue.finish = lost  # Only on this instance, which restart() discards.
        try: self.process()
        except LostAcknowledgement: self.restart()
        else: raise RuntimeError('No job reached its acknowledgement')

    def snapshot(self):
        """Every committed Relay row, read through an independent connection."""
        with closing(sqlite3.connect(self.relay_path)) as conn:
            return {table: conn.execute(f'SELECT * FROM {table} ORDER BY rowid').fetchall() for table in TABLES}


def demonstrate():
    """Run the whole story once; return (label, passed) checks."""
    checks = []

    def check(label, passed): checks.append((label, bool(passed)))

    with tempfile.TemporaryDirectory(prefix='relay-roundtrip-') as folder, closing(Rehearsal(folder)) as trip:
        counts, receipts, durable = trip.ingest(message(1, REEL, FIRST))
        check('DM queued and committed before its receipt', counts == {'queued': 1} and len(receipts) == 1 and durable)
        trip.restart()
        first = trip.process()
        key = first['capture']
        check('job survives restart and is prepared', first['status'] == 'prepared')
        history = relay.events(trip.db, key)
        check('history holds the note and a draft made from it',
              [e['body'] for e in history if e['type'] == 'source'] == [FIRST]
              and history[-1].get('producer') == bridge.PRODUCER and history[-1]['sources'] == [history[0]['id']])

        before = trip.snapshot()
        trip.restart()
        counts, again, _ = trip.ingest(message(1, REEL, FIRST))
        check('replayed DM repeats its receipt', counts == {'queued': 1} and again == receipts)
        check('replayed DM changes nothing in Relay', trip.process() is None and trip.snapshot() == before)

        trip.ingest(message(2, SHARE, SECOND))
        trip.process_without_finish()
        before, calls = trip.snapshot(), len(trip.analyzed)
        trip.now += LEASE
        second = trip.process()
        check('job replayed after a lost acknowledgement adds nothing',
              second['status'] == 'prepared' and trip.snapshot() == before and len(trip.analyzed) == calls)
        log = relay.events(trip.db, key)
        check('repeated link adds its new note to the same capture',
              second['capture'] == key and len(before['captures']) == 1
              and [e['body'] for e in log if e['type'] == 'source'] == [FIRST, SECOND])
        check('earlier history is unchanged', log[:len(history)] == history)
        check('newest draft covers both notes', log[-1].get('producer') == bridge.PRODUCER
              and log[-1]['sources'] == [e['id'] for e in log if e['type'] == 'source'])

        trip.ingest(message(3, BLOCKED, FIRST), message(4, OTHER, SECOND))
        blocked, following = trip.process(), trip.process()  # The clock does not move between them.
        check('blocked item is set aside and the next one is prepared',
              (blocked['status'], following['status']) == ('retry', 'prepared')
              and following['job_id'] > blocked['job_id'])
        for _ in range(MAX_ATTEMPTS - 1):
            trip.now += RETRY_DELAY
            blocked = trip.process()
        check('blocked item ends up waiting with its note kept',
              blocked['status'] == 'waiting' and trip.queue.get(blocked['job_id'])['note'] == FIRST
              and [j['reason'] for j in trip.queue.list_waiting()] == ['link-unavailable'])
        check('blocked item was never captured', len(trip.snapshot()['captures']) == 2)
    check('temporary stores removed', not Path(folder).exists())
    return checks


def main():
    sys.addaudithook(deny_network)  # Cannot be removed: it covers the rest of this process.
    try: checks = demonstrate()
    except Exception as exc: return f'Demonstration stopped: {type(exc).__name__}'  # Its text may be private.
    for label, passed in checks: print('ok  ' if passed else 'FAIL', label)
    if not all(passed for _, passed in checks): return 'Demonstration failed'
    print('Demonstration passed: offline, synthetic data only')


if __name__ == '__main__':
    sys.exit(main())
