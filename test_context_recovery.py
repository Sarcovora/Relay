import unittest,json
from unittest.mock import patch
import reel_media as m
U=m.HOST+'/reel/ABC/'
V='https://a.cdninstagram.com/clip.mp4'
def page(code='ABC',video=V):
    return f'<meta property="og:url" content="{m.HOST}/user/reel/{code}/"><meta property="og:video" content="{video}">'
def ld(code='ABC'):
    return '<script type="application/ld+json">'+json.dumps({'@type':'VideoObject','url':U.replace('ABC',code),'transcript':'the actual spoken lesson'})+'</script>'
class Context(unittest.TestCase):
    def test_exact_video(self):
        with patch.object(m,'extract',side_effect=lambda u,o:o.update(frames='sheet')) as extract:
            r=m.inspect(U,lambda u:page() if u==U else '')
            self.assertEqual(r['status'],'media_available');extract.assert_called_once();self.assertNotIn(V,str(r))
    def test_refuse(self):
        with patch.object(m,'extract') as extract:
            for s in [page('OTHER'),page(video='https://evil.example/a'),page()+page(video=V+'2'),page()+page('OTHER')]:
                m.inspect(U,lambda u:s if u==U else '')
            extract.assert_not_called()
    def test_transcript(self):
        r=m.inspect(U,lambda u:ld() if u==U else '')
        self.assertEqual(r['public_transcript'],'the actual spoken lesson');self.assertNotIn('speech_en',r);self.assertNotIn('frames',r)
        for s in (ld('XXX'),ld()+ld(),page('XXX').split('<meta property="og:video')[0]):
            self.assertNotIn('public_transcript',m.inspect(U,lambda u:s if u==U else ''))
    def test_broken(self):
        r=m.inspect(U,lambda u:'<div class="EmbedBrokenMedia">')
        self.assertEqual(r['access_gap'],'embed_unavailable');self.assertNotIn('record',str(r['warnings']))
    def test_still(self):
        html=f'<a href="{U}"><img class="EmbeddedMediaImage" src="https://a.cdninstagram.com/img.jpg"></a>'
        with patch.object(m,'command',return_value=b'\xff\xd8\xfftest'):
            r=m.inspect(U,lambda u:html if u.endswith('captioned/') else '')
            self.assertEqual(r['status'],'waiting');m.Path(r['still']).unlink()
            self.assertNotIn('still',m.inspect(U,lambda u:html.replace('ABC','XYZ')))
