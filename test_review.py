import unittest
from unittest.mock import patch
import tempfile
from pathlib import Path
import check, relay, youtube_intake
from dm import youtube_intake as dm

class Review(unittest.TestCase):
    def test_share(self):
        with patch.object(check.p.m,'inspect',side_effect=ValueError):
            result=check.direct('https://instagram.com/share/demo?queryCANARY#fragmentCANARY',False)
            self.assertNotIn('CANARY',str(result))

    def test_legacy_backslashes_are_not_escapes(self):
        for module in (youtube_intake, dm):
            for prefix, moment in (('', None), ('[t=0s] ', 0)):
                with self.subTest(module=module, moment=moment):
                    literal = r'\[t=42s] note'
                    self.assertEqual(module.recall([prefix + literal]), dict(note=literal, timestamp=moment))

    def test_stored_markers(self):
        for module in (youtube_intake, dm):
            for literal in ('[t=172801s] note', '[t=0s]', '[t=42s] note', r'\[t=42s] note',
                            r'\\[t=42s] note', '[t=172801s] literal:v1 [t=42s] note'):
                for moment in (None, 172800):
                    self.assertEqual(module.recall([module.mark(literal, moment)]),
                                     dict(note=literal, timestamp=moment))
            legacy = ['[t=172800s] old', '[t=172801s] note']
            self.assertEqual(module.recall(legacy), dict(note=legacy[-1], timestamp=172800))

    def test_limit(self):
        for module in (youtube_intake,dm):
            with self.subTest(module=module):
                self.assertIsNone(module.parse_url('https://www.youtube.com/watch?v=abcdefghijk&t=48h1s')['timestamp'])

    def test_aliases(self):
        for module in (youtube_intake,dm):
            for suffix in ('?t=1&start=2','?start=1#t=2','?t=1#t=2'):
                with self.subTest(module=module,suffix=suffix):
                    self.assertIsNone(module.parse_url('https://youtu.be/abcdefghijk'+suffix)['timestamp'])

    def test_roundtrip(self):
        for module in (youtube_intake,dm):
            item=module.parse_url('https://www.youtube.com/watch?v=abcdefghijk&t=48h&start=172800#t=172800s')
            self.assertEqual(item['timestamp'],172800)
            self.assertEqual(module.parse_url(item['timestamp_url']),item)

    def test_caption(self):
        with tempfile.TemporaryDirectory() as tmp:
            db=relay.open_db(Path(tmp)/'db')
            self.addCleanup(db.close)
            url='https://youtu.be/abcdefghijk'
            key=relay.capture(db,url)['id']
            relay.analyze(db,key,'Caption',['demo'],'Outcome','Step',producer='caption-template')
            item=relay.capture(db,url,note='hmm')
            self.assertEqual((item['state'],item['title']),('prepared','Caption'))
            relay.analyze(db,key,'Author',['demo'],'Outcome','Step')
            self.assertEqual(relay.view(db,key)['title'],'Author')
            relay.resolve(db,key,'done','Owner',title='Choice',evidence='Example')
            self.assertEqual(relay.view(db,key)['title'],'Choice')

    def test_cli(self):
        import io, runpy, sys
        from contextlib import redirect_stdout
        for script in ('check.py','reel_media.py'):
            output=io.StringIO()
            with patch.object(sys,'argv',[script,'https://instagram.com/share/demo?queryCANARY#fragmentCANARY']), patch.object(check.p.m,'inspect',side_effect=OSError), redirect_stdout(output):
                runpy.run_path(script,run_name='__main__')
            self.assertIn('link_unresolved',output.getvalue())
            self.assertNotIn('CANARY',output.getvalue())
