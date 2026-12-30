import unittest, json
import reel_media as m

class Media(unittest.TestCase):
    def test_share(self):
        start='https://www.instagram.com/share/X-y'
        self.assertEqual(m.resolve(start,lambda url:'https://www.instagram.com/reel/Ab_3/?igsh=test'),'https://www.instagram.com/reel/Ab_3/')
        for bad in ('http://www.instagram.com/reel/X/','https://instagram.com.fake/reel/X/','https://instagram.com@evil.com/reel/X/','https://instagram.com/accounts/login/'):
            with self.assertRaises(ValueError): m.resolve(start,lambda url:bad)
    def test_embedded(self):
        url='https://scontent.cdninstagram.com/a.mp4?x=1&y=2'
        self.assertEqual(m.media_url(json.dumps(json.dumps({'video_url':url}))),url)
        self.assertEqual(m.media_url(json.dumps({'video_url':'https://localhost/x'})),None)
        self.assertIsNone(m.media_url('login'))
    def test_blocked(self):
        self.assertEqual(m.inspect('https://instagram.com/reel/ABC/',fetch=lambda url: '')['status'],'waiting')
    def test_caption_only(self):
        out=m.inspect('https://instagram.com/reel/ABC/',fetch=lambda url:'<meta property="og:description" content="Test &amp; only">')
        self.assertEqual((out['status'],out['caption']),('caption_only','Test & only'))
