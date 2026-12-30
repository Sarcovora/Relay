"""Acceptance at the actual process boundary; only the transport and media are fake."""
import json
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from relay_queue import Queue

import relay
from roundtrip import BLOCKED, FIRST, REEL, SECOND, Rehearsal, message

WORKER = Path(__file__).with_name('worker.py')


class WorkerTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.trip = Rehearsal(self.root)
        self.addCleanup(self.trip.close)
        analyzer = self.root / 'draft.py'
        analyzer.write_text("""import sys, json
request = json.load(sys.stdin)
assert request['sources']
print(json.dumps(dict(title='Local draft', tags=['fixture'], outcome='Reviewed', next_step='Compare')))
""")
        self.cmd = [sys.executable, '-B', str(WORKER), str(self.root), '--analyzer', str(analyzer)]

    def drain(self):
        result = subprocess.run(self.cmd + ['--drain'], capture_output=True, timeout=12)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn(FIRST.encode(), result.stdout + result.stderr)

    def test_restart_burst(self):
        trip = self.trip
        trip.ingest(message(1, REEL, FIRST))
        # Crash after leasing, before writing anything. Real clock is past this lease.
        trip.queue.claim(trip.now, 1)
        trip.restart()
        self.drain()
        self.assertEqual(trip.queue.get(1)['status'], 'prepared')
        relay.resolve(trip.db, 1, 'dismissed', 'Owner decision')
        burst = [message(i, f'https://www.instagram.com/reel/SYNTH_{i}/', f'note {i}')
                 for i in range(2, 18)]
        counts, receipts, durable = trip.ingest(*burst, burst[0], message(18, REEL, SECOND))
        self.assertTrue(durable)
        self.assertEqual(counts, {'queued': 18})
        self.assertEqual(receipts[-2], receipts[0])
        self.assertEqual([r.split(' (')[0] for r in receipts],
                         [f'Queued #{i}' for i in [*range(2, 18), 2, 18]])
        self.drain()
        for i in range(2, 19):
            self.assertEqual(trip.queue.original_id(str(i)), i)
            self.assertEqual(trip.queue.get(i)['status'], 'prepared')
        self.assertIsNone(trip.queue.get(19))
        self.assertEqual(len(relay.items(trip.db)), 17)
        for i in range(2, 18):
            self.assertEqual(relay.view(trip.db, i)['note'], f'note {i}')
        self.assertEqual(relay.view(trip.db, 1)['state'], 'dismissed')
        self.assertEqual([s['body'] for s in relay.ordered_sources(trip.db, 1)], [FIRST, SECOND])

    def wait_until(self, proc, predicate, seconds=6):
        end = time.monotonic() + seconds
        while not predicate():
            if proc.poll() is not None:
                self.fail(proc.communicate())
            if time.monotonic() >= end:
                self.fail('worker failed to advance')
            time.sleep(.03)

    def test_live_intake_during_stall(self):
        resolver = self.root / 'slow.py'
        resolver.write_text("from pathlib import Path\nimport time\nPath(__file__).with_suffix('.active').touch()\ntime.sleep(60)\n")
        cmd = self.cmd + ['--resolver', str(resolver), '--timeout', '2']
        trip = self.trip
        trip.ingest(message(1, BLOCKED, FIRST))
        with subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
            try:
                self.wait_until(proc, resolver.with_suffix('.active').exists)
                self.assertNotEqual(subprocess.run(cmd + ['--drain'], capture_output=True, timeout=3).returncode, 0)
                self.assertTrue(trip.ingest(message(2, REEL, SECOND))[2])
                self.assertEqual(trip.queue.get(1)['status'], 'running')
                self.wait_until(proc, lambda: trip.queue.get(2)['status'] == 'prepared')
                self.assertEqual(trip.queue.get(1)['status'], 'retry')
                trip.ingest(message(3, REEL, FIRST))
                self.wait_until(proc, lambda: trip.queue.get(3)['status'] == 'prepared')
                self.wait_until(proc, lambda: trip.queue.get(1)['status'] == 'waiting', 32)
                self.assertEqual(trip.queue.get(1)['attempt'], 3)
                self.assertEqual(trip.queue.get(1)['note'], FIRST)
            finally:
                if proc.poll() is None:
                    proc.terminate()
                out, err = proc.communicate(timeout=5)
            self.assertEqual(proc.returncode, 0, err)
            self.assertEqual(out + err, b'')

    def test_submit_and_recover_without_analyzer(self):
        cli = self.cmd[:4]
        data = json.dumps(dict(message_id='99', url=REEL, note=FIRST)).encode()
        for _ in range(2):
            ack = subprocess.run(cli + ['--submit'], input=data, capture_output=True, timeout=5)
            self.assertEqual(ack.stdout.strip(), b'Queued #1', ack.stderr)
            self.assertEqual(self.trip.queue.original_id('99'), 1)
        subprocess.run(cli + ['--drain'], check=True, timeout=5)
        report = subprocess.check_output(cli + ['--waiting'], timeout=5)
        self.assertNotIn(FIRST.encode(), report)
        self.assertEqual(json.loads(report)[0]['reason'], 'no-analysis')
        subprocess.run(cli + ['--retry', '1'], check=True, timeout=5)
        self.drain()
        self.assertEqual(self.trip.queue.get(1)['status'], 'prepared')
        self.assertEqual(len(relay.ordered_sources(self.trip.db, 1)), 1)

    def test_cancel_submit_without_eof(self):
        folder = self.root / 'cancel'
        folder.mkdir(mode=0o700)
        with subprocess.Popen(self.cmd[:3] + [str(folder), '--submit'], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
            try:
                proc.stdin.write(b'{')
                proc.stdin.flush()
                self.wait_until(proc, (folder / 'queue.sqlite3').exists)
                proc.terminate()
                self.assertEqual(proc.wait(timeout=2), -signal.SIGTERM)
            except subprocess.TimeoutExpired:
                self.fail('submission ignored termination while waiting for input')
            finally:
                if proc.poll() is None:
                    proc.kill()
                proc.communicate()
        with closing(Queue(folder / 'queue.sqlite3')) as queue:
            self.assertIsNone(queue.get(1))
