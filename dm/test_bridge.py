"""Offline tests. Every database is a temporary, synthetic fixture."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import bridge
import relay
from relay_queue import MAX_ATTEMPTS, RETRY_DELAY, Queue

REEL = 'https://www.instagram.com/reel/SYNTH_1/'
SHARE = 'https://www.instagram.com/share/SYNTH_share'
DRAFT = {'title': 'Synthetic title', 'tags': ['career'], 'outcome': 'Synthetic outcome', 'next_step': 'Synthetic step'}
LEASE = 60


class Clock:
    def __init__(self): self.now = 1000.0
    def __call__(self): return self.now


class BridgeTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.queue_path = Path(folder.name) / 'queue.sqlite3'
        self.relay_path = Path(folder.name) / 'relay.sqlite3'
        self.clock = Clock()
        self.queue = self.db = None
        self.addCleanup(self.close)
        self.open()

    def open(self):
        self.queue = Queue(self.queue_path)
        self.db = relay.open_db(self.relay_path)

    def close(self):
        if self.queue: self.queue.close()
        if self.db: self.db.close()
        self.queue = self.db = None

    def add(self, message, url=REEL, note='a synthetic note'):
        return self.queue.enqueue(str(message), url, note, self.clock.now)

    def run_one(self, analyzer=lambda request: dict(DRAFT), resolver=None):
        return bridge.process_one(self.queue, self.db, resolver=resolver, analyzer=analyzer,
                                  clock=self.clock, lease=LEASE)

    def count(self, table):
        return self.db.execute(f'SELECT count(*) FROM {table}').fetchone()[0]

    def bodies(self):
        return [r[0] for r in self.db.execute('SELECT body FROM sources ORDER BY id')]

    # Outcomes

    def test_empty_queue(self):
        self.assertIsNone(self.run_one())

    def test_direct_link_is_captured_and_prepared_without_resolver(self):
        job = self.add(1)
        requests = []
        def analyzer(request):
            requests.append(request)
            return dict(DRAFT)
        def resolver(url): self.fail('a direct permalink needs no resolver')
        result = self.run_one(analyzer, resolver)
        self.assertEqual((result['job_id'], result['status']), (job, 'prepared'))
        self.assertEqual(self.queue.get(job)['status'], 'prepared')
        self.assertEqual(requests, [{'url': REEL, 'sources': [{'kind': 'note', 'body': 'a synthetic note'}]}])
        item = relay.view(self.db, result['capture'])
        self.assertEqual((item['url'], item['note'], item['title']), (REEL, 'a synthetic note', DRAFT['title']))

    def test_missing_or_declining_analyzer_is_not_success(self):
        # This note matches a keyword template, which must not count as an analysis.
        for message, analyzer in ((1, None), (2, lambda request: None)):
            job = self.add(message, note=f'portfolio idea {message}')
            self.assertEqual(self.run_one(analyzer)['status'], 'waiting')
            self.assertEqual(self.queue.get(job)['status'], 'waiting')
        self.assertEqual(self.bodies(), ['portfolio idea 1', 'portfolio idea 2'])

    def test_failed_or_invalid_analysis_keeps_note_and_retries(self):
        def broken(request): raise RuntimeError('synthetic failure')
        bad = (broken, lambda r: 'text', lambda r: {}, lambda r: {**DRAFT, 'title': ''},
               lambda r: {**DRAFT, 'tags': ['Not Valid']}, lambda r: {**DRAFT, 'state': 'done'})
        for message, analyzer in enumerate(bad):
            with self.subTest(message=message):
                job = self.add(message, note=f'note {message}')
                self.assertEqual(self.run_one(analyzer)['status'], 'retry')
                self.assertEqual(self.queue.get(job)['status'], 'retry')
        self.assertEqual(self.bodies(), [f'note {m}' for m in range(len(bad))])
        self.assertEqual(self.db.execute("SELECT count(*) FROM analyses WHERE producer!='template'").fetchone()[0], 0)

    def test_note_too_long_for_relay_is_parked_whole(self):
        job = self.add(1, note='x' * 501)
        result = self.run_one()
        self.assertEqual((result['status'], result['reason']), ('waiting', 'capture-rejected'))
        self.assertEqual(self.queue.get(job)['note'], 'x' * 501)
        self.assertEqual(self.count('captures'), 0)

    # Link resolution

    def test_share_is_stored_under_its_canonical_url(self):
        self.add(1, SHARE)
        asked = []
        def resolver(url):
            asked.append(url)
            return 'https://instagram.com/reels/SYNTH_1/?igsh=tracking'
        result = self.run_one(resolver=resolver)
        self.assertEqual(result['status'], 'prepared')
        self.assertEqual(asked, [SHARE])
        self.assertEqual(relay.view(self.db, result['capture'])['url'], REEL)

    def test_unavailable_share_stays_pending_then_completes(self):
        def offline(url): raise OSError('synthetic outage')
        job = self.add(1, SHARE, 'keep me')
        for resolver in (None, offline):
            self.assertEqual(self.run_one(resolver=resolver)['status'], 'retry')
            stored = self.queue.get(job)
            self.assertEqual((stored['status'], stored['url'], stored['note']), ('retry', SHARE, 'keep me'))
            self.assertEqual(self.count('captures'), 0)
            self.clock.now += RETRY_DELAY
        self.assertEqual(self.run_one(resolver=lambda url: REEL)['status'], 'prepared')
        self.assertEqual(self.bodies(), ['keep me'])

    def test_exhausted_share_is_reported_as_waiting_and_kept(self):
        job = self.add(1, SHARE, 'keep me')
        for _ in range(MAX_ATTEMPTS):
            result = self.run_one()
            self.clock.now += RETRY_DELAY
        self.assertEqual((result['status'], result['reason']), ('waiting', 'link-unavailable'))
        self.assertEqual((self.queue.get(job)['url'], self.queue.get(job)['note']), (SHARE, 'keep me'))
        self.assertEqual(self.count('captures'), 0)

    def test_unverified_resolution_is_never_captured(self):
        for message, target in enumerate((
                None, 7, '', SHARE, 'http://www.instagram.com/reel/SYNTH_1/',
                'https://instagram.com.example.test/reel/SYNTH_1/',
                'https://user@www.instagram.com/reel/SYNTH_1/',
                'https://www.instagram.com/accounts/login/', 'https://[broken/reel/SYNTH_1/')):
            with self.subTest(target=target):
                self.add(message, SHARE)
                self.assertEqual(self.run_one(resolver=lambda url: target)['status'], 'retry')
        self.assertEqual(self.count('captures'), 0)

    # Replay and crashes

    def crash(self, analyzer):
        """Process one job in a child that dies at the instant it would acknowledge."""
        self.close()
        pid = os.fork()
        if not pid:
            try:
                self.open()
                with mock.patch.object(self.queue, 'finish', side_effect=lambda *a: os._exit(9)):
                    self.run_one(analyzer)
            finally:
                os._exit(1)
        self.assertEqual(os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]), 9)
        self.open()

    def test_crash_after_capture_before_finish_does_not_duplicate(self):
        job = self.add(1)
        self.crash(None)
        self.assertEqual(self.bodies(), ['a synthetic note'])
        self.assertEqual(self.queue.get(job)['status'], 'running')
        self.assertIsNone(self.run_one())  # The dead worker's lease is still live.
        self.clock.now += LEASE
        self.assertEqual(self.run_one()['status'], 'prepared')
        self.assertEqual(self.bodies(), ['a synthetic note'])
        self.assertEqual(self.count('captures'), 1)

    def test_crash_after_analysis_does_not_duplicate_the_draft(self):
        self.add(1)
        self.crash(lambda request: dict(DRAFT))
        before = self.count('analyses')
        self.clock.now += LEASE
        self.assertEqual(self.run_one(lambda r: self.fail('already analyzed'))['status'], 'prepared')
        self.assertEqual((self.count('analyses'), self.bodies()), (before, ['a synthetic note']))

    def test_replayed_message_does_not_duplicate(self):
        job = self.add(1)
        self.assertEqual(self.add(1), job)
        self.run_one()
        before = self.count('analyses')
        self.assertEqual(self.add(1), job)
        self.assertIsNone(self.run_one())
        # The same share under a new message ID is a new job, but not a new note.
        self.assertNotEqual(self.add(2), job)
        self.assertEqual(self.run_one()['status'], 'prepared')
        self.assertEqual((self.bodies(), self.count('analyses')), (['a synthetic note'], before))

    # Owner decisions

    def test_new_note_preserves_owner_decisions(self):
        self.add(1)
        key = self.run_one()['capture']
        relay.resolve(self.db, key, 'done', 'Owner outcome', tags=['cue'], title='Owner title',
                      next_step='Owner step', evidence='Owner evidence')
        decided = [tuple(r) for r in self.db.execute('SELECT * FROM decisions')]
        self.add(2, note='a second note')
        result = self.run_one(lambda request: {**DRAFT, 'title': 'Newer draft'})
        self.assertEqual((result['capture'], result['status']), (key, 'prepared'))
        item = relay.view(self.db, key)
        self.assertEqual([item[f] for f in ('state', 'title', 'tags', 'outcome', 'next_step', 'evidence')],
                         ['done', 'Owner title', ['cue'], 'Owner outcome', 'Owner step', 'Owner evidence'])
        self.assertTrue(item['new_context'])
        self.assertEqual([tuple(r) for r in self.db.execute('SELECT * FROM decisions')], decided)
        self.assertEqual(self.bodies(), ['a synthetic note', 'a second note'])

    # Leases and races

    def test_stale_lease_cannot_acknowledge_or_write_a_draft(self):
        job = self.add(1)
        inner = []
        def slow(request):
            self.clock.now += LEASE
            inner.append(self.run_one(lambda r: {**DRAFT, 'title': 'Live worker'}))
            return {**DRAFT, 'title': 'Stale worker'}
        result = self.run_one(slow)
        self.assertEqual((inner[0]['status'], result['status']), ('prepared', 'stale'))
        self.assertEqual(self.queue.get(job)['status'], 'prepared')
        titles = [r[0] for r in self.db.execute("SELECT title FROM analyses WHERE producer!='template'")]
        self.assertEqual((titles, self.bodies()), (['Live worker'], ['a synthetic note']))

    def test_lease_expiring_before_finish_is_reported_stale(self):
        job = self.add(1)
        def slow(request): self.clock.now += LEASE
        self.assertEqual(self.run_one(slow)['status'], 'stale')
        self.assertEqual(self.queue.get(job)['status'], 'running')

    def test_draft_is_dropped_if_a_note_arrives_during_analysis(self):
        self.add(1)
        def interrupted(request):
            relay.capture(self.db, REEL, note='arrived meanwhile')
            return dict(DRAFT)
        result = self.run_one(interrupted)
        self.assertEqual((result['status'], result['reason']), ('retry', 'sources-changed'))
        self.clock.now += RETRY_DELAY
        seen = []
        self.assertEqual(self.run_one(lambda r: seen.append(r) or dict(DRAFT))['status'], 'prepared')
        self.assertEqual([s['body'] for s in seen[0]['sources']], ['a synthetic note', 'arrived meanwhile'])

    def test_content_is_stored_as_inert_text(self):
        marker = self.queue_path.parent / 'executed'
        note = f"$(touch {marker}); __import__('os').mkdir('{marker}'); '); DROP TABLE sources;--"
        self.add(1, note=note)
        self.run_one()
        self.assertEqual(self.bodies(), [note])
        self.assertFalse(marker.exists())


if __name__ == '__main__':
    unittest.main()
