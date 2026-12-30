"""Offline tests for the round-trip rehearsal. Every database is a temporary, synthetic fixture."""
import contextlib
import io
import subprocess
import sys
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import bridge
import relay
import roundtrip
from relay_queue import MAX_ATTEMPTS, RETRY_DELAY
from roundtrip import BLOCKED, FIRST, LEASE, OTHER, REEL, SECOND, SHARE, Rehearsal, message


class RoundTripTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.trip = Rehearsal(folder.name)
        self.addCleanup(self.trip.close)

    def prepare_first(self):
        self.trip.ingest(message(1, REEL, FIRST))
        self.trip.restart()
        return self.trip.process()

    def notes(self, capture):
        return [s['body'] for s in relay.rows(self.trip.db, 'sources', capture)]

    def drafts(self, capture):
        """(sources, title) of each authored draft, oldest first."""
        return [(d['sources'], d['title']) for d in relay.rows(self.trip.db, 'analyses', capture)
                if d['producer'] == bridge.PRODUCER]

    def test_receipt_then_restart_then_prepared_with_history(self):
        counts, acks, durable = self.trip.ingest(message(1, REEL, FIRST))
        self.assertEqual((counts, len(acks), durable), ({'queued': 1}, 1, True))
        self.assertTrue(acks[0].startswith('Queued #1 '))
        self.assertEqual(self.trip.snapshot()['captures'], [])  # Intake alone writes nothing to Relay.

        self.trip.restart()
        self.assertEqual(self.trip.queue.get(1)['status'], 'queued')
        result = self.trip.process()
        self.assertEqual((result['job_id'], result['status']), (1, 'prepared'))
        self.assertEqual(self.trip.analyzed, [{'url': REEL, 'sources': [{'kind': 'note', 'body': FIRST}]}])

        self.trip.restart()
        self.assertEqual(self.trip.queue.get(1)['status'], 'prepared')
        log = relay.events(self.trip.db, result['capture'])
        self.assertEqual([(e['type'], e.get('producer')) for e in log],
                         [('source', None), ('analysis', 'template'), ('analysis', bridge.PRODUCER)])
        self.assertEqual((log[0]['body'], log[2]['sources']), (FIRST, [log[0]['id']]))

    def test_replayed_message_repeats_receipt_and_changes_nothing(self):
        _, acks, _ = self.trip.ingest(message(1, REEL, FIRST))
        self.trip.process()
        before = self.trip.snapshot()
        self.trip.restart()
        # The edit must not replace the original either.
        counts, again, _ = self.trip.ingest(message(1, REEL, FIRST), message(1, REEL, SECOND))
        self.assertEqual((counts, again), ({'queued': 2}, acks * 2))
        self.assertIsNone(self.trip.process())
        self.assertEqual(self.trip.snapshot(), before)
        self.assertEqual(len(self.trip.analyzed), 1)

    def test_job_replayed_after_lost_acknowledgement_does_not_duplicate(self):
        self.trip.ingest(message(1, REEL, FIRST))
        self.trip.process_without_finish()
        self.assertEqual(self.trip.queue.get(1)['status'], 'running')
        before = self.trip.snapshot()
        self.assertEqual((len(before['sources']), len(before['analyses'])), (1, 2))
        self.assertIsNone(self.trip.process())  # The lost worker's lease is still live.
        self.trip.now += LEASE
        self.assertEqual(self.trip.process()['status'], 'prepared')
        self.assertEqual(self.trip.queue.get(1)['attempt'], 2)
        self.assertEqual(self.trip.snapshot(), before)
        self.assertEqual(len(self.trip.analyzed), 1)

    def test_repeated_link_with_new_note_extends_the_same_capture(self):
        first = self.prepare_first()
        old = relay.events(self.trip.db, first['capture'])
        self.trip.ingest(message(2, SHARE, SECOND))  # A share link that resolves to the same reel.
        self.trip.restart()
        second = self.trip.process()
        self.assertEqual((second['status'], second['capture']), ('prepared', first['capture']))
        self.assertEqual(len(relay.items(self.trip.db)), 1)
        self.assertEqual(self.notes(first['capture']), [FIRST, SECOND])
        self.assertEqual(relay.view(self.trip.db, first['capture'])['note'], SECOND)
        log = relay.events(self.trip.db, first['capture'])
        self.assertEqual(log[:len(old)], old)
        ids = [s['id'] for s in relay.rows(self.trip.db, 'sources', first['capture'])]
        self.assertEqual([sources for sources, _ in self.drafts(first['capture'])], [ids[:1], ids])
        self.assertEqual([s['body'] for s in self.trip.analyzed[-1]['sources']], [FIRST, SECOND])

    def test_blocked_item_does_not_impede_the_next(self):
        self.trip.ingest(message(3, BLOCKED, FIRST), message(4, OTHER, SECOND))
        started = self.trip.now
        blocked, following = self.trip.process(), self.trip.process()
        self.assertEqual((blocked['job_id'], blocked['status'], blocked['capture']), (1, 'retry', None))
        self.assertEqual((following['job_id'], following['status']), (2, 'prepared'))
        self.assertEqual(self.trip.now, started)
        self.assertEqual(self.notes(following['capture']), [SECOND])

        for _ in range(MAX_ATTEMPTS - 1):
            self.trip.now += RETRY_DELAY
            blocked = self.trip.process()
        self.assertEqual((blocked['job_id'], blocked['status']), (1, 'waiting'))
        self.trip.ingest(message(5, REEL, FIRST))
        self.assertEqual(self.trip.process()['status'], 'prepared')  # Nor does a parked one.
        self.assertEqual([j['reason'] for j in self.trip.queue.list_waiting()], ['link-unavailable'])
        self.assertEqual(self.trip.queue.get(1)['note'], FIRST)
        self.assertEqual(len(relay.items(self.trip.db)), 2)


class DemonstrationTest(unittest.TestCase):
    def run_main(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            with mock.patch.object(sys, 'addaudithook') as hook:
                code = roundtrip.main()
                hook.assert_called_once_with(roundtrip.deny_network)
        printed = output.getvalue() + (code or '')
        for private in (FIRST, SECOND, 'http', 'instagram', 'SYNTH_'):
            self.assertNotIn(private.lower(), printed.lower())
        return code, printed

    def test_passes_prints_nothing_private_and_denies_network(self):
        code, printed = self.run_main()
        self.assertIsNone(code, printed)
        self.assertNotIn('FAIL', printed)
        # The CLI installs a permanent hook. Exercise it only in a child.
        child = '''import socket, roundtrip
if roundtrip.main() is not None: raise SystemExit(1)
try: socket.socket().close()
except RuntimeError as exc:
    if str(exc) != 'network use is forbidden': raise
else: raise SystemExit(2)
'''
        done = subprocess.run([sys.executable, '-B', '-c', child], cwd=Path(__file__).parent,
                              capture_output=True, timeout=20)
        self.assertEqual(done.returncode, 0)

    def test_duplicated_draft_is_reported_as_failure(self):
        with mock.patch.object(bridge, 'covered', return_value=False):
            code, printed = self.run_main()
        self.assertTrue(code)
        self.assertIn('FAIL', printed)

    def test_unexpected_error_does_not_leak_its_text(self):
        with mock.patch.object(bridge, 'process_one', side_effect=ValueError(f'{REEL} {FIRST}')):
            code, _ = self.run_main()
        self.assertIn('ValueError', code)


if __name__ == '__main__':
    unittest.main()
