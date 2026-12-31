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
    def test_matched_transcript_survives_media_success(self):
        for evidence in (dict(frames='sheet'),dict(frames='sheet',speech_en='local words')):
            with self.subTest(evidence=evidence), patch.object(m,'extract',side_effect=lambda u,o:o.update(evidence)):
                r=m.inspect(U,lambda u:page()+ld() if u==U else '')
                self.assertEqual(r.get('public_transcript'),'the actual spoken lesson')
                self.assertEqual((r['status'],r['frames'],r.get('speech_en')),('media_available','sheet',evidence.get('speech_en')))
                self.assertNotIn('access_gap',r)

    def test_conflicting_page_identity_rejects_caption_and_cover(self):
        tags='<meta property="og:description" content="Other caption"><meta property="og:image" content="https://a.cdninstagram.com/x.jpg">'
        for identity in (page('abc'),page()+page('OTHER'),
                         page()+'<link rel="canonical" href="https://www.instagram.com/reel/OTHER/">',
                         page()+'<LINK HREF="https://www.instagram.com/reel/OTHER/" REL="alternate CaNoNiCaL">'):
            with self.subTest(identity=identity), patch.object(m,'command',return_value=b'') as download:
                r=m.inspect(U,lambda u:tags+ld()+identity if u==U else '')
                self.assertEqual((r['caption'],r['status']),('','waiting'))
                self.assertNotIn('public_transcript',r)
                download.assert_not_called()

    def test_matching_canonical_keeps_page_evidence(self):
        for href in (U,'/reel/ABC/','../ABC/'):
            html=page()+ld()+f'<link rel="canonical" href="{href}">'
            with self.subTest(href=href), patch.object(m,'extract',side_effect=lambda u,o:o.update(frames='sheet')) as extract:
                r=m.inspect(U,lambda u:html if u==U else '')
                self.assertEqual([c.args[0] for c in extract.call_args_list],[V])
                self.assertEqual((r['frames'],r['public_transcript']),('sheet','the actual spoken lesson'))

    def test_embed_identity_checked_before_video_or_still_selection(self):
        video=json.dumps(dict(shortcode='ABC',video_url=V))
        still=f'<a href="{U}"><img class="EmbeddedMediaImage" src="https://a.cdninstagram.com/wrong.jpg"></a>'
        for href in (m.HOST+'/reel/OTHER/','/reel/abc/','//foreign.example/reel/ABC/',
                     'https://foreign.example/reel/ABC/','https:///foreign.example/reel/ABC/','//[bad/reel/ABC/'):
            for payload in (video,still):
                html=f'<meta property="og:url" content="{U}">{payload}<link rel="canonical" href="{href}">'
                with self.subTest(href=href,payload=payload), patch.object(m,'extract') as extract, patch.object(m,'command',return_value=b'') as download:
                    m.inspect(U,lambda u:html if u!=U else '')
                    extract.assert_not_called()
                    download.assert_not_called()

    def test_skip_conflicting_embed_for_independent_valid_embed(self):
        bad=page()+'<link rel="canonical" href="/reel/OTHER/">'
        good=page()+'<link rel="canonical" href="/reel/ABC/">'
        for kind in ('video','still'):
            def embed(prefix,name):
                if kind=='video':
                    return prefix+json.dumps(dict(shortcode='ABC',video_url=f'https://a.cdninstagram.com/{name}.mp4'))
                return prefix+f'<a href="{U}"><img class="EmbeddedMediaImage" src="https://a.cdninstagram.com/{name}.jpg"></a>'
            responses={U:'',U+'embed/captioned/':embed(bad,'wrong'),U+'embed/':embed(good,'right')}
            with self.subTest(kind=kind), patch.object(m,'extract',side_effect=lambda u,o:o.update(frames='sheet')) as extract, patch.object(m,'command',return_value=b'') as download:
                m.inspect(U,responses.__getitem__)
                self.assertEqual([c.args[0] for c in extract.call_args_list],['https://a.cdninstagram.com/right.mp4'] if kind=='video' else [])
                self.assertEqual([c.args[0][-1] for c in download.call_args_list],['https://a.cdninstagram.com/right.jpg'] if kind=='still' else [])

    def test_conflicting_canonical_does_not_discard_independent_embed(self):
        html=page()+ld()+'<link rel="canonical" href="https://www.instagram.com/reel/OTHER/">'
        embed=json.dumps(dict(shortcode='ABC',video_url='https://a.cdninstagram.com/embed.mp4'))
        with patch.object(m,'extract',side_effect=lambda u,o:o.update(frames='embed sheet')) as extract:
            r=m.inspect(U,lambda u:html if u==U else embed)
        self.assertEqual(extract.call_args[0][0],'https://a.cdninstagram.com/embed.mp4')
        self.assertEqual(r['frames'],'embed sheet')
        self.assertNotIn('public_transcript',r)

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
