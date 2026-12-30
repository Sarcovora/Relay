"""YouTube links through the real Discord session, queue, worker and Relay store.

Discord responses, public tracks and analyzer scripts are synthetic. Stores are disposable.
"""
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

import bridge
import relay
from discord_dm import Session
from relay_queue import Queue
from roundtrip import CHANNEL, OWNER, SHARE, message

HERE = Path(__file__).parent
ID = 'SYNTH_vid-1'
WATCH = 'https://www.youtube.com/watch?v=SYNTH_vid-1'
SHORT = 'https://www.youtube.com/shorts/SYNTH_vid-1'
BRIEF = 'https://youtu.be/SYNTH_vid-1'


class Case(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(); self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.events, self.posts, self.requests = {}, [], []
        self.session = Session(self.root, OWNER, CHANNEL, self.api); self.addCleanup(self.session.close)
        self.queue = self.session.queue
        self.db = relay.open_db(self.root / 'relay.sqlite3'); self.addCleanup(self.db.close)

    def api(self, method, path, payload=None):
        if method == 'POST':
            self.posts.append(payload)
            return {'id': str(900 + len(self.posts)), 'channel_id': CHANNEL}
        if path == '/channels/' + CHANNEL: return {'id': CHANNEL, 'type': 1, 'recipients': [{'id': OWNER}]}
        return self.events[path.rsplit('/', 1)[1]]

    def send(self, number, url, note='', **changes):
        self.events[str(number)] = {**message(number, url, note), **changes}
        return self.session.accept(str(number))

    def draft(self, request):
        self.requests.append(request)
        return {'title': 'Draft', 'tags': ['synthetic'], 'outcome': 'Outcome', 'next_step': 'Step'}

    def process(self, **kw):
        return bridge.process_one(self.queue, self.db, **{'analyzer': self.draft, **kw})


class Discord(Case):
    def test_formats_become_one_capture_with_notes_and_timestamp(self):
        for number, url, note in ((1, WATCH + '&t=1m30s', 'first note'), (2, SHORT, 'second note'),
                                  (3, BRIEF + '?si=private&t=200', 'third note')):
            self.assertEqual(self.send(number, url, note), 'queued')
            self.assertEqual(self.process()['status'], 'prepared')
        items = relay.items(self.db)
        self.assertEqual([(i['url'], i['note'], i['timestamp']) for i in items], [(WATCH, 'third note', 200)])
        self.assertEqual(self.requests[-1]['url'], WATCH)
        bodies = [s['body'] for s in self.requests[-1]['sources']]
        self.assertEqual(len(bodies), 3)
        for body, kept in zip(bodies, (('first note', 't=90s'), ('second note',), ('third note', 't=200s'))):
            for text in kept: self.assertIn(text, body)
        self.assertNotIn('note', str([p['content'] for p in self.posts]))

    def test_late_job_does_not_displace_the_newer_moment(self):
        self.send(1, BRIEF + '?t=10', 'older'); self.send(2, BRIEF + '?t=20', 'newer')
        late, newer = self.queue.get(1), self.queue.get(2)
        for job in (newer, late):
            relay.capture(self.db, job['url'], job['note'], message_id=job['message_id'], arrival=job['id'])
        item = relay.view(self.db, 1)
        self.assertEqual((item['note'], item['timestamp']), ('newer', 20))

    def test_bare_moment_keeps_the_current_note(self):
        self.send(1, BRIEF, 'keep me'); self.send(2, BRIEF + '?t=15')
        self.process(); self.process()
        item = relay.view(self.db, 1)
        self.assertEqual((item['note'], item['timestamp']), ('keep me', 15))

    def test_reply_adds_context_to_the_same_video(self):
        self.send(1, BRIEF + '?t=42', 'first note')
        reply = {'type': 19, 'content': 'more detail', 'message_reference': {'channel_id': CHANNEL, 'message_id': '901'}}
        self.assertEqual(self.send(2, BRIEF, **reply), 'queued')
        self.process(); self.process()
        items = relay.items(self.db)
        self.assertEqual([(i['note'], i['timestamp']) for i in items], [('more detail', 42)])

    def test_owner_decision_survives(self):
        self.send(1, WATCH, 'first note'); self.process()
        relay.resolve(self.db, 1, 'dismissed', 'Not for me', title='Mine')
        self.send(2, SHORT, '[t=7s] second note'); self.process()
        relay.analyze(self.db, 1, 'Draft', ['cue'], 'Draft', 'Try it')
        item = relay.view(self.db, 1)
        self.assertEqual((item['state'], item['outcome'], item['title'], item['note']),
                         ('dismissed', 'Not for me', 'Mine', '[t=7s] second note'))
        self.assertIsNone(item['timestamp'])

    def test_rejects_unsafe_links_with_help(self):
        self.assertEqual(self.send(1, BRIEF, 'plain note'), 'queued')
        bad = (f'https://youtu.be.evil.example/{ID}', f'https://user@youtu.be/{ID}', f'https://youtu.be:444/{ID}',
               f'https://www.youtube.com/share/{ID}', f'https://www.youtube.com/reel/{ID}', f'{BRIEF} {WATCH}',
               f'{BRIEF} youtu.be/OTHER_vid-2', f'{BRIEF}?u=https://evil.example', f'{BRIEF} @everyone',
               f'{BRIEF} evil\uff0ecom', f'https://www.instagram.com/watch?v={ID}')
        for number, content in enumerate(bad, 2):
            with self.subTest(content):
                self.assertEqual(self.send(number, content), 'rejected')
                self.assertIn('YouTube', self.posts[-1]['content'])
        self.assertIsNone(self.queue.get(2))

    def test_instagram_share_cannot_resolve_to_youtube(self):
        self.send(1, SHARE, 'note')
        self.assertEqual(self.process(resolver=lambda _url: WATCH)['reason'], 'link-unavailable')
        self.assertEqual(relay.items(self.db), [])


class Captions(Case):
    def test_non_string_cannot_impersonate_an_allowed_topic(self):
        from types import SimpleNamespace
        class Pretender:
            def __eq__(self, other): return True
        track = SimpleNamespace(language_code='en', is_generated=False,
                                fetch=lambda: [SimpleNamespace(start=42, duration=1, text='sample')])
        self.send(1, BRIEF + '?t=42', 'keep')
        result = self.process(caption_provider=lambda _: [track], analyzer=lambda _: Pretender())
        self.assertEqual((result['status'], result['reason']), ('retry', 'analysis-failed'))
        self.assertFalse(bridge.covered(self.db, 1, relay.ordered_sources(self.db, 1)))

    def drain(self, response):
        # Execute worker.py as __main__, replacing only the network boundary.
        runner = '''
import runpy, sys
from types import SimpleNamespace
sys.path.insert(0, sys.argv.pop(1))
import bridge
def public(video):
    assert video == 'SYNTH_vid-1'
    cue = SimpleNamespace(start=42, duration=2, text='TRANSCRIPT_CANARY')
    return [SimpleNamespace(language_code='en', is_generated=False, fetch=lambda: [cue])]
bridge.caption_module().public_captions = public
runpy.run_path(sys.argv.pop(1), run_name='__main__')
'''
        adapter = self.root / 'adapter.py'
        adapter.write_text('''
import json, os, sys
from pathlib import Path
request = json.load(sys.stdin)
assert 'DISCORD_TOKEN' not in os.environ and len(sys.argv) == 1
assert request['url'] == 'https://www.youtube.com/watch?v=SYNTH_vid-1'
assert request['sources'] == [{'kind':'note','body':'[t=42s] first'}, {'kind':'note','body':'keep'}]
assert sorted(request['allowed_topics']) == sorted(['benchmarking','local-llm','portfolio','career',
    'lighting','cinematography','photography','ai-dev'])
data = request['caption_evidence']
assert data['timestamp'] == 42 and data['context'] == 'keep'
text = data['evidence']['moment']['text']
assert text == 'TRANSCRIPT_CANARY'
print(text, 'LOG_CANARY', file=sys.stderr)
Path(__file__).with_suffix('.called').touch()
''' + response)
        self.send(1, BRIEF + '?t=42&si=TRACKING_CANARY', 'first')
        self.assertEqual(self.process(analyzer=None)['reason'], 'no-analysis')
        self.send(2, WATCH, 'keep')
        done = subprocess.run([sys.executable, '-I', '-B', '-c', runner, str(HERE), str(HERE / 'worker.py'),
                               str(self.root), '--drain', '--public-captions', '--analyzer', str(adapter)],
                              env={'DISCORD_TOKEN':'SECRET_CANARY'}, capture_output=True, timeout=10)
        self.assertEqual((done.returncode, done.stdout, done.stderr), (0, b'', b''))
        adapter.unlink()
        self.assertTrue(adapter.with_suffix('.called').is_file())
        for file in self.root.rglob('*'):
            if file.is_file(): self.assertNotIn(b'_CANARY', file.read_bytes(), file.name)
        self.assertNotIn('_CANARY', str(self.posts))
        item, = relay.items(self.db)
        self.assertEqual((item['url'], item['note'], item['timestamp']), (WATCH, 'keep', 42))
        self.assertEqual([s['body'] for s in relay.ordered_sources(self.db, 1)], ['[t=42s] first', 'keep'])
        return [a for a in relay.rows(self.db, 'analyses', 1) if a['producer'] != 'template']

    def test_worker_saves_only_predefined_plan(self):
        draft, = self.drain('print(json.dumps("lighting"))')
        self.assertEqual(self.queue.get(2)['status'], 'prepared')
        self.assertEqual((draft['title'], draft['tags'], draft['sources']), ('Lighting study', ['lighting'], [1, 2]))

    def test_worker_declined(self):
        self.assertEqual(self.drain('print("null")'), [])
        self.assertEqual(self.queue.get(2)['status'], 'waiting')
        self.assertEqual({j['id']: j['reason'] for j in self.queue.list_waiting()}[2], 'no-analysis')

    def test_worker_rejects_freeform_draft(self):
        self.assertEqual(self.drain('print(json.dumps(dict(title=text,tags=["lighting"],outcome=text,next_step=text)))'), [])
        self.assertEqual(self.queue.get(2)['status'], 'retry')

    def test_worker_rejects_unlisted_topic(self):
        self.assertEqual(self.drain('print(json.dumps(text))'), [])
        self.assertEqual(self.queue.get(2)['status'], 'retry')

    def test_worker_empty_stdout(self):
        self.assertEqual(self.drain(''), [])
        self.assertEqual(self.queue.get(2)['status'], 'retry')

    def test_provider_without_tracks_skips_analyzer(self):
        self.send(1, BRIEF + '?t=42', 'keep')
        result = self.process(caption_provider=lambda video: [])
        self.assertEqual((result['status'], result['reason']), ('waiting', 'missing-captions'))
        self.assertEqual(self.requests, [])
        item = relay.view(self.db, 1)
        self.assertEqual((item['note'], item['timestamp']), ('keep', 42))


class MemoryStore(unittest.TestCase):
    def test_single_in_memory_connection_without_file_setup(self):
        from unittest.mock import patch
        with patch.object(relay.sqlite3, 'connect', wraps=relay.sqlite3.connect) as connect, \
                patch.object(relay.os, 'open', side_effect=AssertionError('file opened')), \
                closing(relay.open_db(':memory:')) as db:
            connect.assert_called_once()
            self.assertEqual(db.execute('PRAGMA database_list').fetchone()[2], '')
            relay.capture(db, BRIEF + '?t=42', note='keep')
            self.assertEqual(relay.view(db, 1)['timestamp'], 42)


class Store(Case):
    def test_queue_accepts_only_canonical_video_links(self):
        self.assertEqual(self.queue.enqueue('1', WATCH, '', 1), 1)
        self.assertEqual(self.queue.enqueue('2', WATCH + '&t=90s', '', 1), 2)
        for url in (BRIEF, SHORT, WATCH + 'x', WATCH + '&t=90', WATCH + '&t=90s&x=1', WATCH + '\n',
                    WATCH.replace('www.youtube.com', 'www.youtube.com.evil.example')):
            with self.subTest(url), self.assertRaises(ValueError): self.queue.enqueue('3', url, '', 1)

    def test_worker_command_accepts_every_format(self):
        cli = [sys.executable, '-B', str(HERE / 'worker.py'), str(self.root)]
        for number, url in enumerate((BRIEF + '?t=42', SHORT, WATCH), 1):
            share = {'message_id': str(number), 'url': url, 'note': f'note {number}'}
            done = subprocess.run(cli + ['--submit'], input=json.dumps(share).encode(), capture_output=True, timeout=10)
            self.assertEqual(done.stdout.strip(), f'Queued #{number}'.encode(), done.stderr)
        subprocess.run(cli + ['--drain'], check=True, timeout=10)
        with closing(Queue(self.root / 'queue.sqlite3')) as queue:
            self.assertEqual([j['reason'] for j in queue.list_waiting()], ['no-analysis'] * 3)
        self.assertEqual([(i['url'], i['note'], i['timestamp']) for i in relay.items(self.db)], [(WATCH, 'note 3', 42)])


if __name__ == '__main__': unittest.main()
