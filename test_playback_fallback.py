"""Signed-out playback fallback, end to end. Synthetic data only: no network, no browser.

Only external programs and the browser connection are replaced; inspect, route, capture
and check are the real ones.
"""
import ast
import contextlib
import io
import json
import re
import runpy
import shutil
import subprocess
import sys
import unittest
import wave
from pathlib import Path
from unittest.mock import patch

import check
import preview
import test_cleanup as t

HOST = 'https://www.instagram.com'
CAPTION = '<meta property="og:description" content="Three lighting tips">'
VIDEO = (f'<meta property="og:url" content="{t.U}">'
         '<meta property="og:video" content="https://a.cdninstagram.com/clip.mp4">')
# Asking for a screenshot is allowed; asking anyone to record a screen or a video is not.
RECORDING = re.compile(r'screen[\s_-]*(?:record|captur|video|cast)|record(?:ing)?\s+(?:of\s+)?'
                       r'(?:(?:the|your|a|an|this|it|phone)\s+)*(?:screen|video|reel|clip|playback|phone)', re.I)


class Fallback(t.Scratch):
    def setUp(self):
        super().setUp()
        self.enterPatch(patch.object(preview.time, 'sleep'))
        self.command = self.enterPatch(patch.object(preview.m, 'command', side_effect=self.run_program))
        self.session = self.enterPatch(patch.object(check, 'session', side_effect=self.play))
        self.html = CAPTION
        self.speech = b'text: synthetic words'
        self.direct_speech = self.direct_frames = True
        self.redirect = b''
        self.ready, self.expressions = True, []
        self.at = None  # None means the page stayed on the requested address.
        self.page = dict(http=200, videos=1, login=False, loaded=True)
        self.player = dict(ok=True, duration=1, size=4, count=6)

    def run_program(self, args, **kw):
        if args[0] == 'curl':
            if isinstance(self.redirect, Exception) and '%{redirect_url}' in args:
                raise self.redirect
            if '%{redirect_url}' in args:
                return self.redirect
            return b'' if '-o' in args else self.html.encode()
        if args[0] == 'ffprobe':
            return b'1'
        direct = 'pipe:0' not in args
        if args[0] == 'ffmpeg' and direct:
            wanted = self.direct_frames if '-an' in args else self.direct_speech
            if not wanted:
                raise subprocess.CalledProcessError(1, 'ffmpeg')
            Path(args[-1]).write_bytes(b'direct')
            return b''
        if 'bench-asr' in args:
            if isinstance(self.speech, Exception):
                raise self.speech
            return self.speech
        return t.CaptureTests.command(self, args, **kw)

    def play(self, url, tmp):
        def js(expression):
            self.expressions.append(expression)
            at = self.at or url
            if expression.startswith('location.'):
                return at
            if 'responseStatus' in expression:
                return dict(self.page, at=at)
            if 'readyState>=2' in expression:
                return self.ready
            if 'count:' in expression:
                return self.player
            return t.CaptureTests.js(self, expression)
        return preview.capture(url, js, lambda *a: None, lambda u: None, lambda: None)

    def blocked(self, at=None, **page):
        self.ready, self.at = False, at
        self.page.update(page)

    def assertGap(self, result, state, reason, missing=('speech', 'visual')):
        gap = result['recovery']
        self.assertEqual((gap['state'], gap['reason'], tuple(gap['missing'])), (state, reason, tuple(missing)))
        self.assertNotRegex(json.dumps(result), RECORDING)

    # Recovery

    def test_missing_evidence_is_recovered_without_being_asked(self):
        result = check.check(t.U)
        self.assertEqual((result['status'], result['route'], result['speech_en'], result['caption'], result['url']),
                         ('media_available', 'browser', 'synthetic words', 'Three lighting tips', t.U))
        self.assertTrue(Path(result['frames']).is_file())
        self.assertNotIn('recovery', result)

    def test_command_line_extraction_uses_the_fallback(self):
        out = io.StringIO()
        with patch.object(sys, 'argv', ['reel_media.py', t.U]), contextlib.redirect_stdout(out):
            runpy.run_path(str(t.HERE / 'reel_media.py'), run_name='__main__')
        result = json.loads(out.getvalue())
        self.assertEqual((result['speech_en'], result['caption']), ('synthetic words', 'Three lighting tips'))
        self.assertEqual(self.session.call_count, 1)

    def test_complete_direct_result_never_opens_a_browser(self):
        self.html = CAPTION + VIDEO
        result = check.check(t.U)
        self.assertEqual((result['status'], result['route']), ('media_available', 'canonical'))
        self.session.assert_not_called()
        self.assertNotIn('recovery', result)

    def test_only_the_missing_channel_is_filled(self):
        for missing in ('speech', 'visual'):
            with self.subTest(missing):
                self.html = CAPTION + VIDEO
                self.direct_speech, self.direct_frames = missing != 'speech', missing != 'visual'
                result = check.check(t.U)
                self.assertEqual(result['status'], 'media_available')
                self.assertTrue(result['speech_en'])
                # The direct sheet is kept when there was one; the browser's is used otherwise.
                kept = Path(result['frames']).read_bytes()
                self.assertEqual(kept, b'direct' if missing == 'speech' else b'synthetic sheet')

    def test_post_links_use_the_fallback(self):
        for at in (None, HOST + '/reel/ABC/'):
            with self.subTest(at=at):
                self.at = at
                result = check.check(HOST + '/p/ABC/')
                self.assertEqual((result['url'], result['speech_en']), (HOST + '/p/ABC/', 'synthetic words'))

    # Inaccessible: retrying will not help

    def test_inaccessible_reel_keeps_link_and_caption(self):
        cases = (('login_required', None, dict(login=True)),
                 ('redirected', HOST + '/accounts/login/', dict(videos=0)),
                 ('redirected', HOST + '/reel/OTHER/', {}),
                 ('no_public_video', None, dict(videos=0)),
                 ('ambiguous_video', None, dict(videos=2)))
        original = dict(self.page)
        for reason, at, page in cases:
            with self.subTest(reason, at=at):
                self.page = dict(original)
                self.blocked(at, **page)
                result = check.check(t.U)
                self.assertGap(result, 'unavailable', reason)
                self.assertEqual((result['url'], result['caption'], result['status']),
                                 (t.U, 'Three lighting tips', 'caption_only'))
                self.assertNotIn('frames', result)
                self.assertNotIn('speech_en', result)
                self.assertFalse(any('relayDone=' in e for e in self.expressions), 'must not play')
        self.assertEqual(self.left(), [])

    def test_login_form_over_a_loaded_video_is_not_played(self):
        self.page['login'] = True
        readiness = []

        def play(url, tmp):
            def js(expression):
                if 'readyState>=2' in expression:
                    readiness.append(expression)
                    return 'type=password' not in expression
                if 'responseStatus' in expression:
                    return dict(self.page, at=url)
                return t.CaptureTests.js(self, expression)
            return preview.capture(url, js, lambda *a: None, lambda u: None, lambda: None)
        self.session.side_effect = play
        self.assertGap(check.check(t.U), 'unavailable', 'login_required')
        self.assertTrue(readiness)

    def test_player_refusals_are_unavailable(self):
        for why, reason in (('protected', 'protected_media'), ('duration', 'over_limit'),
                            ('audio', 'no_single_audio_track'), ('login', 'login_required')):
            with self.subTest(why):
                self.player = dict(ok=False, why=why)
                self.assertGap(check.check(t.U), 'unavailable', reason)

    def test_no_audio_track_keeps_frames_without_decoding_or_transcribing(self):
        self.player.update(size=0, noAudio=True, duration=12)
        result = check.check(t.U)
        self.assertEqual((result['status'], result.get('seconds')), ('partial', 12))
        self.assertEqual(Path(result['frames']).read_bytes(), b'synthetic sheet')
        self.assertNotIn('speech_en', result)
        self.assertFalse(result['coverage'])
        self.assertNotIn('access_gap', result)
        self.assertTrue(result['review']['needs_human_review'])
        self.assertGap(result, 'unavailable', 'no_audio_track', ['speech'])
        for call in self.command.call_args_list:
            self.assertNotIn('ffmpeg', call.args[0])
            self.assertNotIn('bench-asr', call.args[0])

    def test_silent_video_keeps_frames_and_claims_no_speech(self):
        self.speech = b'text:'
        result = check.check(t.U)
        self.assertEqual(result['status'], 'partial')
        self.assertTrue(result['frames'])
        self.assertGap(result, 'unavailable', 'no_english_speech_detected', ['speech'])

    # Recoverable: a retry may help

    def test_temporary_page_failures_are_recoverable(self):
        cases = (('page_not_loaded', 'nullchromewebdata/', dict(videos=0)),
                 ('page_not_loaded', None, dict(videos=0, loaded=False)),
                 ('temporarily_refused', None, dict(videos=0, http=429)),
                 ('temporarily_refused', None, dict(videos=0, http=503)),
                 ('playback_not_ready', None, {}))
        original = dict(self.page)
        for reason, at, page in cases:
            with self.subTest(reason, page=page):
                self.page = dict(original)
                self.blocked(at, **page)
                result = check.check(t.U)
                self.assertGap(result, 'recoverable', reason)
                self.assertEqual((result['url'], result['caption']), (t.U, 'Three lighting tips'))

    def test_browser_failures_are_recoverable(self):
        for exc in (FileNotFoundError('node'), RuntimeError('browser unavailable')):
            with self.subTest(type(exc).__name__):
                self.session.side_effect = exc
                result = check.check(t.U)
                self.assertGap(result, 'recoverable', 'browser_interrupted')
                self.assertEqual(result['caption'], 'Three lighting tips')

    def test_interrupted_playback_is_recoverable(self):
        self.player = dict(ok=False)
        self.assertGap(check.check(t.U), 'recoverable', 'playback_interrupted')

    def test_bad_audio_keeps_all_samples_without_claiming_speech(self):
        self.player.update(count=12, duration=10)
        for failure in ('corrupt', 'short', 'truncated'):
            with self.subTest(failure=failure):
                def run(args, **kw):
                    if args[0]=='ffmpeg' and failure=='corrupt':
                        raise subprocess.CalledProcessError(1, 'ffmpeg')
                    if args[0]=='ffmpeg' and failure=='truncated':
                        with wave.open(args[-1], 'wb') as wav:
                            wav.setparams((1, 2, 16000, 160000, 'NONE', 'not compressed'))
                            wav.writeframes(b'\x00\x40' * 160000)
                        # Drop PCM without updating the header; 9.8s passes duration tolerance.
                        with open(args[-1], 'r+b') as f:
                            f.truncate(f.seek(0, 2) - (160000 - 156800) * 2)
                        return b''
                    if args[0]=='magick':
                        self.assertEqual(len(args[2:args.index('-tile')]), 12)
                    self.assertNotIn('bench-asr', args)
                    return self.run_program(args, **kw)  # one second of audible PCM
                self.command.side_effect = run
                result = check.check(t.U)
                self.assertEqual(result['status'], 'partial')
                self.assertEqual(result['seconds'], 10)
                self.assertFalse(result['coverage'])
                self.assertNotIn('speech_en', result)
                self.assertGap(result, 'recoverable', 'incomplete_playback' if failure=='short' else 'audio_decode_failed', ['speech'])
                self.assertEqual(self.left(), [Path(result['frames']).name])
                preview.discard(result)
                self.assertEqual(self.left(), [])

    def test_invalid_video_duration_never_recovers_frames(self):
        for duration in (0, 181, float('nan')):
            self.player.update(count=12, duration=duration)
            result = check.check(t.U)
            self.assertNotIn('frames', result)
            self.assertGap(result, 'recoverable', 'incomplete_playback')
            self.assertEqual(self.left(), [])

    def test_failed_transcription_is_recoverable(self):
        self.speech = subprocess.TimeoutExpired('asr', 90)
        result = check.check(t.U)
        self.assertTrue(result['frames'])
        self.assertGap(result, 'recoverable', 'transcription_unavailable', ['speech'])

    def test_failed_fallback_keeps_direct_evidence(self):
        self.html, self.direct_speech = CAPTION + VIDEO, False
        self.blocked(login=True)
        result = check.check(t.U)
        self.assertEqual((Path(result['frames']).read_bytes(), result['status']), (b'direct', 'partial'))
        self.assertGap(result, 'unavailable', 'login_required', ['speech'])

    def test_playback_without_evidence_does_not_claim_partial_recovery(self):
        self.speech, self.player = b'text:', dict(self.player, count=0)
        result = check.check(t.U)
        self.assertEqual(result['status'], 'caption_only')
        self.assertGap(result, 'recoverable', 'too_few_frames')

    # Missing context

    def test_no_caption_or_media_still_returns_the_link(self):
        self.html = ''
        self.blocked(videos=0)
        result = check.check(t.U)
        self.assertEqual((result['url'], result['caption'], result['status']), (t.U, '', 'waiting'))
        self.assertGap(result, 'unavailable', 'no_public_video')
        self.assertIn('one sentence', result['recovery']['next'])
        self.assertTrue(result['review']['needs_human_review'])

    def test_unresolved_share_keeps_the_link(self):
        share = HOST + '/share/abc'
        for redirect, state in ((subprocess.CalledProcessError(6, 'curl'), 'recoverable'),
                                (b'', 'unavailable'), (HOST.encode() + b'/accounts/login/', 'unavailable')):
            with self.subTest(redirect=redirect):
                self.redirect = redirect
                result = check.check(share)
                self.assertEqual((result['url'], result['status']), (share, 'waiting'))
                self.assertGap(result, state, 'link_unresolved')
        self.session.assert_not_called()

    def test_unsupported_links_are_still_refused(self):
        for url in ('https://example.com/reel/ABC/', HOST + '/accounts/login/', ''):
            with self.subTest(url), self.assertRaises(ValueError):
                check.check(url)
        self.command.assert_not_called()

    # Policy

    def test_requests_stay_first_party_and_anonymous(self):
        self.html = CAPTION + VIDEO
        self.direct_speech = False
        check.check(t.U)
        curls = [c.args[0] for c in self.command.call_args_list if c.args[0][0] == 'curl']
        self.assertTrue(curls)
        for args in curls:
            self.assertRegex(args[-1], r'^https://(?:www\.instagram\.com|a\.cdninstagram\.com)/')
            self.assertFalse({'-b', '--cookie', '-c', '--cookie-jar', '-u', '-H', '-d', '-F', '-T'} & set(args))
        self.assertTrue(self.expressions)
        for expression in self.expressions:
            self.assertNotRegex(expression, r'document\.cookie|fetch\(|XMLHttpRequest|sendBeacon|\.submit\(|\.click\(')

    def test_no_message_asks_for_a_screen_recording(self):
        for bad in ('Please send a screen recording', 'Try screen-recording it', 'Record your screen',
                    'Upload a recording of the video', 'send a screencast'):
            self.assertRegex(bad, RECORDING)  # Control: the rule can fail.
        self.assertNotRegex('Share a caption, screenshot or one sentence', RECORDING)
        sources = [p for folder in (t.HERE, t.HERE / 'dm') for p in folder.glob('*.py')
                   if not p.name.startswith('test_')]
        self.assertIn(t.HERE / 'preview.py', sources)
        for path in sources:
            for node in ast.walk(ast.parse(path.read_text())):
                if isinstance(node, ast.Constant) and isinstance(node.value, str):
                    self.assertNotRegex(node.value, RECORDING, f'{path.name}:{node.lineno}')


@unittest.skipUnless(shutil.which('node'), 'Node.js not installed')
class PageScripts(unittest.TestCase):
    """Run the injected JavaScript in Node against a fake page. No browser or network."""

    def node(self, script, **page):
        run = subprocess.run(['node', '-e', script, json.dumps(page)], capture_output=True, text=True, timeout=20)
        self.assertEqual(run.returncode, 0, run.stderr)
        return json.loads(run.stdout)

    def test_player_names_its_refusals(self):
        script = '''
const o=JSON.parse(process.argv[1]);globalThis.window={};globalThis.location={href:'x'};
const track={stop(){}};
const v={currentSrc:'s',duration:o.duration,mediaKeys:o.keys?{}:null,currentTime:0,pause(){},
 captureStream(){const a=Array(o.tracks).fill(track);return {getAudioTracks:()=>a,getTracks:()=>a}}};
globalThis.document={querySelector:s=>s==='video'?v:null};
''' + (t.HERE / 'player.js').read_text() + '''
setTimeout(()=>console.log(JSON.stringify(window.relayDone)),1000);'''
        for why, page in (('protected', dict(duration=9, keys=True, tracks=1)),
                          ('duration', dict(duration=181, keys=False, tracks=1)),
                          ('audio', dict(duration=9, keys=False, tracks=2))):
            with self.subTest(why):
                self.assertEqual(self.node(script, **page), dict(ok=False, why=why))

    def test_player_samples_video_only_and_stops_for_login(self):
        script = '''
const o=JSON.parse(process.argv[1]);globalThis.window={};globalThis.location={href:'x'};
let playing=false,stopped=false,frame=0;
const v={currentSrc:'s',duration:12,videoWidth:240,videoHeight:320,playbackRate:1,
 pause(){playing=false},play(){playing=true},
 captureStream(){return {getAudioTracks:()=>[],getTracks:()=>[{stop(){stopped=true}}]}}};
globalThis.setTimeout=resolve=>{if(playing)v.ended=++v.currentTime>=12;resolve()};
globalThis.document={querySelector:s=>s==='video'?v:(o.login&&v.currentTime>=3?{}:null),
 querySelectorAll:()=>[v],createElement:()=>({getContext:()=>({drawImage(video){frame=video.currentTime}}),
 toDataURL:()=>`data:image/jpeg;base64,${frame}`})};
''' + (t.HERE / 'player.js').read_text() + '''
setImmediate(()=>console.log(JSON.stringify([window.relayDone,playing,stopped])));'''
        result, playing, stopped = self.node(script, login=False)
        self.assertTrue(result['ok'], result)
        self.assertIsNone(result['audio'])
        self.assertEqual(result['images'], list(map(str, range(1, 12))))
        self.assertEqual((playing, stopped), (False, True))
        self.assertEqual(self.node(script, login=True), [dict(ok=False, why='login'), False, True])

    def test_readiness_and_probe_see_a_login_form(self):
        script = '''
const o=JSON.parse(process.argv[1]),v=Array(o.videos).fill({readyState:4});
globalThis.location={origin:'https://www.instagram.com',pathname:'/reel/ABC/'};
Object.defineProperty(globalThis,'performance',{value:{getEntriesByType:()=>[{responseStatus:o.http}]}});
globalThis.document={readyState:'complete',querySelectorAll:()=>v,
 querySelector:s=>s.includes('password')?(o.login?{}:null):v[0]};
console.log(JSON.stringify([!!(''' + preview.READY + '),' + preview.PROBE + ']))'
        for videos, login, ready in ((1, False, True), (1, True, False), (0, False, False), (2, False, False)):
            with self.subTest(videos=videos, login=login):
                self.assertEqual(self.node(script, videos=videos, login=login, http=200),
                                 [ready, dict(at=t.U, http=200, videos=videos, login=login, loaded=True)])


if __name__ == '__main__':
    unittest.main()
