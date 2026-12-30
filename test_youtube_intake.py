"""YouTube intake through the parser, the real CLI and the DM parser. Synthetic IDs, disposable stores."""
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

import inbox
import mirror
import playbook
import relay
import youtube_intake

HERE = Path(__file__).parent
ID = 'SYNTH_vid-1'  # 11 characters, like every YouTube video ID.
WATCH = 'https://www.youtube.com/watch?v=SYNTH_vid-1'
SHORT = 'https://www.youtube.com/shorts/SYNTH_vid-1'
BRIEF = 'https://youtu.be/SYNTH_vid-1'


class ParseUrl(unittest.TestCase):
    def test_report_shape(self):
        self.assertEqual(youtube_intake.parse_url(BRIEF + '?si=tracker&t=1m30s'), {
            'platform': 'youtube', 'id': ID, 'kind': 'youtu.be', 'key': 'youtube:' + ID,
            'url': WATCH, 'timestamp': 90, 'timestamp_url': WATCH + '&t=90s'})
        self.assertEqual(youtube_intake.parse_url(SHORT), {
            'platform': 'youtube', 'id': ID, 'kind': 'shorts', 'key': 'youtube:' + ID,
            'url': WATCH, 'timestamp': None, 'timestamp_url': WATCH})

    def test_formats_share_one_canonical_url(self):
        for url in (WATCH, WATCH.replace('www.', ''), WATCH.replace('www.', 'm.'), WATCH.replace('www.youtube', 'WWW.YouTube'),
                    f'https://www.youtube.com/watch?app=desktop&list=PLsynthetic&index=2&v={ID}&feature=share',
                    f'https://www.youtube.com/watch/?v={ID}', SHORT, SHORT + '/', SHORT.replace('www.', 'm.') + '?feature=share',
                    BRIEF, BRIEF + '/', BRIEF + '?si=tracker'):
            with self.subTest(url): self.assertEqual(youtube_intake.parse_url(url)['url'], WATCH)

    def test_id_is_case_sensitive(self):
        self.assertEqual(youtube_intake.parse_url('https://youtu.be/synth_VID-1')['id'], 'synth_VID-1')

    def test_timestamps(self):
        for suffix, seconds in (('t=90', 90), ('t=90s', 90), ('t=1m30s', 90), ('t=2m', 120), ('t=1h', 3600),
                                ('t=1h2m3s', 3723), ('t=0', 0), ('start=45', 45)):
            with self.subTest(suffix):
                self.assertEqual(youtube_intake.parse_url(WATCH + '&' + suffix)['timestamp'], seconds)
                self.assertEqual(youtube_intake.parse_url(BRIEF + '?' + suffix)['timestamp'], seconds)
        self.assertEqual(youtube_intake.parse_url(WATCH + '#t=75')['timestamp'], 75)

    def test_unusable_timestamp_keeps_the_video(self):
        for bad in ('t=', 't=soon', 't=-5', 't=1.5', 't=9999999999', 't=s', 't=٣', 't=10&t=20', 't=3%0A'):
            with self.subTest(bad):
                got = youtube_intake.parse_url(WATCH + '&' + bad)
                self.assertEqual((got['url'], got['timestamp'], got['timestamp_url']), (WATCH, None, WATCH))

    def test_rejects_unsafe_or_unsupported(self):
        self.assertEqual(youtube_intake.parse_url(WATCH)['id'], ID)  # The rejections below are not blanket.
        for url in (None, 5, b'https://youtu.be/SYNTH_vid-1', '', ID, 'youtu.be/' + ID, WATCH.replace('https', 'http'),
                    'javascript:' + WATCH, 'https:/youtu.be/' + ID, 'https://[youtu.be/' + ID,
                    f'https://youtu.be.evil.example/{ID}', f'https://evil.example/watch?v={ID}',
                    f'https://notyoutube.com/watch?v={ID}', f'https://evil.youtube.com/watch?v={ID}',
                    f'https://youtube.com@evil.example/watch?v={ID}', f'https://user@youtu.be/{ID}',
                    f'https://youtu.be:443/{ID}', f'https://youtu.be./{ID}', f'https://evil.example\\@youtu.be/{ID}',
                    f'https://ｙoutu.be/{ID}', f'https://youtu.be/{ID}\n', f'https://you\ttu.be/{ID}', f' {BRIEF}',
                    'https://youtu.be/', 'https://youtu.be/short', BRIEF + 'x', BRIEF + '/more', f'https://youtu.be/{ID[:-1]}.',
                    f'https://youtu.be/watch?v={ID}', f'https://youtu.be/../{ID}', f'https://youtu.be/{ID[:-3]}%2F',
                    'https://www.youtube.com/watch', 'https://www.youtube.com/watch?v=', WATCH + 'x', WATCH + '%0A',
                    WATCH + '&v=OTHER_vid-2', f'https://www.youtube.com/watch?V={ID}',
                    f'https://www.youtube.com/watch#v={ID}', f'https://www.youtube.com/{ID}',
                    f'https://www.youtube.com/embed/{ID}', f'https://www.youtube.com/live/{ID}',
                    'https://www.youtube.com/@synthetic', 'https://www.youtube.com/playlist?list=PLsynthetic',
                    f'https://www.youtube.com/redirect?q={BRIEF}', WATCH + '&x=' + 'a' * 4096):
            with self.subTest(url), self.assertRaises(ValueError): youtube_intake.parse_url(url)

    def test_both_copies_match(self):
        self.assertEqual((HERE / 'youtube_intake.py').read_bytes(), (HERE / 'dm/youtube_intake.py').read_bytes())


class Cli(unittest.TestCase):
    """The shipped command, against a disposable database."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'db.sqlite'

    def run_cli(self, *args, **data):
        return subprocess.run([sys.executable, '-B', 'relay.py', '--db', str(self.path), *args], cwd=HERE,
                              input=json.dumps(data) if data else '', text=True, capture_output=True)

    def ok(self, *args, **data):
        done = self.run_cli(*args, **data)
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    def test_formats_are_one_capture_with_notes_and_timestamp(self):
        first = self.ok('add', WATCH + '&t=1m30s', note='study this lighting')
        self.assertEqual((first['url'], first['note'], first['timestamp']), (WATCH, 'study this lighting', 90))
        self.assertIn('lighting', first['tags'])
        self.ok('add', SHORT, note='second look')
        last = self.ok('add', BRIEF + '?t=200', text='supplied caption')
        self.assertEqual((last['id'], last['note'], last['content'], last['timestamp']),
                         (first['id'], 'second look', 'supplied caption', 200))
        self.assertEqual(len(self.ok('list')), 1)
        history = json.dumps(self.ok('history', '1'))
        for kept in ('study this lighting', 'second look', 't=90s', 't=200s'): self.assertIn(kept, history)

    def test_repeat_is_a_no_op(self):
        first = self.ok('add', WATCH + '&t=90', note='same')
        history = self.ok('history', '1')
        self.assertEqual(self.ok('add', BRIEF + '?t=1m30s&si=x', note='same'), first)
        self.assertEqual(self.ok('history', '1'), history)

    def test_owner_decision_survives_a_new_timestamp(self):
        self.ok('add', WATCH, note='lighting')
        self.ok('resolve', '1', state='dismissed', outcome='Not for me', title='My title', tags=['mine'])
        after = self.ok('add', BRIEF + '?t=30', note='[t=7s] another moment')
        self.assertEqual((after['note'], after['timestamp']), ('[t=7s] another moment', 30))
        self.ok('analyze', '1', title='Draft', tags=['cue'], outcome='Draft', next_step='Try it')
        after, = self.ok('list')
        self.assertEqual((after['state'], after['outcome'], after['title'], after['tags'], after['new_context']),
                         ('dismissed', 'Not for me', 'My title', ['mine'], True))

    def test_same_code_on_both_sites_stays_separate(self):
        reel = self.ok('add', f'https://www.instagram.com/reel/{ID}/', note='reel')
        video = self.ok('add', BRIEF, note='video')
        self.assertNotEqual(reel['id'], video['id'])
        self.assertEqual({i['url']: i['note'] for i in self.ok('list')},
                         {f'https://www.instagram.com/reel/{ID}/': 'reel', WATCH: 'video'})

    def test_rejects_lookalike_without_traceback(self):
        done = self.run_cli('add', f'https://youtu.be.evil.example/{ID}')
        self.assertEqual(done.returncode, 1); self.assertNotIn('Traceback', done.stderr)
        self.assertEqual(self.ok('list'), [])

    def test_schema_and_instagram_item_shape_unchanged(self):
        self.ok('add', BRIEF)
        reel = self.ok('add', 'https://www.instagram.com/reel/Test_1/', note='[t=5s] literal')
        self.assertEqual(set(reel), {'id', 'url', 'created', 'updated', 'note', 'content', 'title', 'tags', 'outcome',
                                     'next_step', 'state', 'evidence', 'new_context'})
        self.assertEqual(reel['note'], '[t=5s] literal')
        db = sqlite3.connect(self.path); self.addCleanup(db.close)
        self.assertEqual(db.execute('PRAGMA user_version').fetchone()[0], 1)
        self.assertEqual([r[1] for r in db.execute('PRAGMA table_info(captures)')],
                         ['id', 'shortcode', 'url', 'created', 'updated', 'rev'])


class Consumers(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.db = relay.open_db(self.folder / 'db.sqlite'); self.addCleanup(self.db.close)

    def test_dm_parser_feeds_capture(self):
        event = {'author': {'id': '1'}, 'channel_id': '2', 'id': '3', 'channel_type': 1,
                 'content': f'try this <{BRIEF}?t=42&si=private>, for cue'}
        parsed = inbox.parse_dm(event, '1')
        self.assertEqual(parsed, {'url': WATCH + '&t=42s', 'note': 'try this for cue'})
        saved = relay.capture(self.db, **parsed)
        self.assertEqual((saved['url'], saved['note'], saved['timestamp']), (WATCH, 'try this for cue', 42))

    def test_mirror_links_to_the_moment(self):
        item = relay.capture(self.db, BRIEF + '?t=42', note='look here')
        page = mirror.render([item], {}, [], '')['Captures/Capture 1.md']
        self.assertIn(f'[Original video]({WATCH}&t=42s)', page); self.assertIn('look here', page)
        with self.assertRaises(ValueError):
            mirror.render([{**item, 'url': f'https://evil.example/watch?v={ID}'}], {}, [], '')

    def test_playbook_card_links_to_the_video(self):
        relay.capture(self.db, SHORT, text='supplied caption')
        source = relay.analyze(self.db, 1, 'Draft', ['cue'], 'Outcome', 'Step')
        card = playbook.save(self.folder / 'book', source, dict.fromkeys(playbook.FIELDS, 'synthetic'))
        self.assertIn(f'[Relay #1]({WATCH})', card.read_text())


if __name__ == '__main__': unittest.main()


class CaptionEvidence(unittest.TestCase):
    def test_transient_moment(self):
        from types import SimpleNamespace

        db = relay.open_db(':memory:')
        self.addCleanup(db.close)
        item = relay.capture(db, SHORT + '?t=42', 'remember')
        cue = SimpleNamespace(start=42, duration=3, text='synthetic caption')
        track = SimpleNamespace(language_code='en', is_generated=False, fetch=lambda: [cue])
        result = relay.video_evidence(db, item['id'], provider=lambda video: [track])
        self.assertEqual(result['context'], 'remember')
        self.assertIn(cue.text, str(result['evidence']['moment']))
        self.assertNotIn(cue.text, ''.join(db.iterdump()))

    def test_caption_draft(self):
        from types import SimpleNamespace
        db = relay.open_db(':memory:')
        self.addCleanup(db.close)
        key = relay.capture(db, SHORT + '?t=42', 'remember')['id']
        missing = relay.caption_draft(db, key, lambda video: [])
        self.assertEqual(missing['status'], 'missing')
        self.assertEqual(missing['capture']['timestamp'], 42)
        cue = SimpleNamespace(start=42, duration=3, text='ollama synthetic marker')
        track = SimpleNamespace(language_code='en', is_generated=False, fetch=lambda: [cue])
        draft = relay.caption_draft(db, key, lambda video: [track])
        self.assertIn('local-llm', draft['tags'])
        self.assertNotIn(cue.text, str(draft) + ''.join(db.iterdump()))
        relay.analyze(db, key, 'Reviewed idea', ['cue'], 'Reviewed', 'Try it')
        relay.caption_draft(db, key, lambda video: [track])
        self.assertEqual(relay.view(db, key)['title'], 'Reviewed idea')
