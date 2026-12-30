import unittest,json
from unittest.mock import patch
import reel_media as m

class Recovery(unittest.TestCase):
    def test_embed(self):
        url='https://instagram.df01.fna.fbcdn.net/video.mp4?a=x&b=y'
        body=json.dumps({'shortcode':'OK','video_url':url}).replace('/',r'\/')
        html='<script>'+json.dumps(json.dumps(body))+'</script>'
        with patch.object(m,'extract',side_effect=lambda u,o:o.update(frames='sheet')) as extract:
            result=m.inspect('https://instagram.com/reel/OK/',lambda u:html if u.endswith('/embed/') else '')
            self.assertEqual(result['status'],'media_available')
            self.assertEqual(extract.call_args.args[0],url)
            self.assertNotIn(url,str(result))
            self.assertIsNone(m.media_url(html,'BAD'))
            self.assertIsNone(m.media_url(html+html,'OK'))
    def test_audio_padding(self):
        with patch.object(m,'command',return_value=b'180.091111'):
            result={'warnings':[]}
            m.extract('https://a.cdninstagram.com/test',result)
            self.assertEqual(result['seconds'],180.09)
        with patch.object(m,'command',return_value=b'181.5'):
            with self.assertRaises(ValueError):m.extract('https://a.cdninstagram.com/test',{})
    def test_local(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory(dir=m.SCRATCH) as d:
            p=Path(d)/'movie.mov';p.write_bytes(b'synthetic')
            with patch.object(m,'command',return_value=b'5') as run:
                result=m.local_clip(p,ocr=True)
                self.assertFalse(any(c.args[0][0]=='curl' for c in run.call_args_list))
                self.assertEqual(result['route'],'local')
                self.assertIn('ocr',result)
            alias=p.with_name('alias.mov');alias.symlink_to(p)
            with self.assertRaises(ValueError):m.local_clip(alias)
    def test_host(self):
        for url in ('https://evil.com/a','https://a.cdninstagram.com:80/x','https://x@a.cdninstagram.com/a','http://a.cdninstagram.com/a','https://instagram.x.fna.fbcdn.net.example.org/a'):
            self.assertFalse(m.valid_media(url))
    def test_auto_cover(self):
        html='<meta property="og:image" content="https://a.cdninstagram.com/title.jpg?a=1&amp;b=2">'
        with patch.object(m,'command',return_value=b'\xff\xd8\xfftest') as curl:
            out=m.inspect('https://instagram.com/p/Test/',lambda u:html)
            self.assertIn('cover',out)
            self.assertEqual(out['status'],'waiting')
            self.assertEqual(curl.call_args.args[0][-1],'https://a.cdninstagram.com/title.jpg?a=1&b=2')
            m.Path(out['cover']).unlink()
    def test_login_is_not_evidence(self):
        html='<meta property="og:description" content="Log in to see photos and videos from friends">'
        self.assertEqual(m.inspect('https://instagram.com/p/Test/',lambda u:html)['status'],'waiting')
