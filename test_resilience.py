"""Lost-evidence and termination tests. Synthetic data only: no network, no browser.

SIGTERM is only ever sent to a disposable Python child started by the test itself.
"""
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import check
import preview
import test_cleanup as t

# Stands in for node. Its stderr is the test's pipe, so the pipe closes only once it is gone.
BROWSER = r'''
import base64, json, os, sys, tempfile, time
stage, url = sys.argv[1:]
tempfile.mkdtemp(prefix='relay31-', dir=os.environ['TMPDIR'])
for line in sys.stdin:
    method, params = json.loads(line)
    text = params.get('expression', '')
    player = 'relayDone=' in text.replace(' ', '')
    if params.get('url') == 'about:blank' or (stage == 'reply' and 'querySelectorAll' in text):
        if stage == 'reply':
            print('ready', file=sys.stderr, flush=True)
        time.sleep(15)
    if text.startswith('location.origin'):
        reply = url
    elif 'count:' in text:
        reply = dict(ok=True, duration=1, size=4, count=6)
    elif '.slice(' in text or '.images[' in text:
        reply = base64.b64encode(b'abc').decode()
    else:
        reply = True
    print(json.dumps(reply), flush=True)
'''

# Runs the real check.py entry point with every external program replaced.
RUNNER = r'''
import array, runpy, subprocess, sys, time, types, wave
from pathlib import Path
import preview
stage, scratch, url, browser = sys.argv[1:]
scratch = Path(scratch)
popen = subprocess.Popen

def launch(args, **kw):
    assert args[0] == 'node', args
    return popen([sys.executable, '-B', '-c', browser, stage, url], **kw)

def command(args, **kw):
    if args[0] == 'ffmpeg':
        with wave.open(args[-1], 'wb') as w:
            w.setparams((1, 2, 16000, 0, 'NONE', ''))
            w.writeframes(array.array('h', [1000, -1000] * 8000).tobytes())
        return b''
    if args[0] == 'magick':
        Path(args[-1]).write_bytes(b'partial sheet')
        print('ready', file=sys.stderr, flush=True)
        time.sleep(15)
        raise AssertionError('not terminated')
    return b'text: synthetic words'

def inspect(link):
    sheet = scratch / 'direct.jpg'
    sheet.write_bytes(b'synthetic')
    return dict(url=url, frames=str(sheet))

preview.m.SCRATCH = scratch
preview.m.command = command
preview.m.inspect = inspect
preview.time = types.SimpleNamespace(sleep=lambda seconds: None)
subprocess.Popen = launch
sys.argv = ['check.py', url]
runpy.run_path('check.py', run_name='__main__')
'''


class MontageTests(t.Scratch):
    """Speech already transcribed must survive a failed contact sheet."""

    def setUp(self):
        super().setUp()
        self.enterPatch(patch.object(preview.time, 'sleep'))
        self.enterPatch(patch.object(preview.m, 'command', side_effect=self.command))
        self.montage = lambda sheet: sheet.write_bytes(b'synthetic sheet')
        self.speech = b'text: synthetic words'
        self.image = None

    def command(self, args, **kw):
        if args[0] == 'magick':
            self.montage(Path(args[-1]))
            return b''
        if 'bench-asr' in args:
            return self.speech
        return t.CaptureTests.command(self, args, **kw)

    def js(self, expression):
        if '.images[' in expression and self.image is not None:
            return self.image
        return t.CaptureTests.js(self, expression)

    def capture(self, url=t.U):
        return preview.capture(url, self.js, lambda *a: None, lambda u: None, lambda: None)

    def fail_with(self, exc):
        def montage(sheet):
            raise exc
        self.montage = montage

    def assertSpeechOnly(self, result):
        self.assertEqual(result['speech_en'], 'synthetic words')
        self.assertEqual(result['frames_error'], 'frame sheet unavailable')
        self.assertIs(result['coverage'], False)
        self.assertNotIn('frames', result)
        self.assertEqual(self.left(), [])

    def test_montage_failure_keeps_speech(self):
        for exc in (subprocess.CalledProcessError(1, 'magick'), subprocess.TimeoutExpired('magick', 90),
                    FileNotFoundError('magick')):
            with self.subTest(exc=type(exc).__name__):
                self.fail_with(exc)
                self.assertSpeechOnly(self.capture())

    def test_missing_or_empty_sheet_keeps_speech(self):
        for name, montage in (('missing', lambda sheet: None), ('empty', lambda sheet: sheet.write_bytes(b''))):
            with self.subTest(name):
                self.montage = montage
                self.assertSpeechOnly(self.capture())

    def test_malformed_image_keeps_speech(self):
        for image in ('!!!', 7):
            with self.subTest(image=image):
                self.image = image
                self.assertSpeechOnly(self.capture())

    def test_failed_sheet_write_keeps_speech_and_leaves_no_partial_file(self):
        real = tempfile.NamedTemporaryFile

        def full(**kw):
            handle = real(**kw)

            def write(data):
                raise OSError('disk full')
            handle.write = write
            return handle
        with patch.object(preview.tempfile, 'NamedTemporaryFile', side_effect=full):
            self.assertSpeechOnly(self.capture())

    def test_kept_speech_is_partial_and_needs_review(self):
        self.fail_with(subprocess.CalledProcessError(1, 'magick'))
        with patch.object(preview.m, 'inspect', return_value=dict(url=t.U, status='waiting')), \
                patch.object(check, 'browser', side_effect=self.capture):
            result = check.check(t.U)
        self.assertEqual((result['status'], result['speech_en']), ('partial', 'synthetic words'))
        self.assertTrue(result['review']['needs_human_review'])

    def test_montage_failure_without_speech_claims_no_recovery(self):
        self.speech = b'text:'
        self.fail_with(subprocess.CalledProcessError(1, 'magick'))
        result = preview.route(dict(url=t.U, status='waiting'), self.capture)
        self.assertEqual(result['status'], 'waiting')
        self.assertTrue(result['warnings'])
        self.assertEqual(self.left(), [])

    def test_interrupt_during_montage_is_not_swallowed(self):
        self.fail_with(KeyboardInterrupt())
        with self.assertRaises(KeyboardInterrupt):
            self.capture()
        self.assertEqual(self.left(), [])


@unittest.skipUnless(os.name == 'posix', 'POSIX signals')
class TerminationTests(t.Scratch):
    def terminate(self, stage):
        """Start the disposable child, wait until it is mid-stage, then send it SIGTERM."""
        child = subprocess.Popen([sys.executable, '-B', '-c', RUNNER, stage, str(self.scratch), t.U, BROWSER],
                                 cwd=t.HERE, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, text=True)
        guard = threading.Timer(20, child.kill)
        guard.start()
        try:
            first = child.stderr.readline()
            if first != 'ready\n':
                self.fail(first + child.stderr.read())
            media = [p for p in self.scratch.rglob('*') if p.is_file()]
            start = time.monotonic()
            child.send_signal(signal.SIGTERM)
            out, err = child.communicate()  # Returns once the stand-in browser is gone as well.
            return media, child.returncode, time.monotonic() - start, out, err
        finally:
            guard.cancel()
            if child.poll() is None:
                child.kill()
            child.communicate()

    def assertCleaned(self, outcome):
        _, code, seconds, out, err = outcome
        self.assertEqual(self.left(), [])
        self.assertEqual((code, out, err), (128 + signal.SIGTERM, '', ''))
        self.assertLess(seconds, 5)  # The stand-in would otherwise hold on for 15.

    def test_sigterm_during_media_processing_removes_everything(self):
        outcome = self.terminate('montage')
        names = {p.name for p in outcome[0]}
        self.assertLessEqual({'direct.jpg', 'a.wav', '0.jpg', 'sheet.jpg'}, names)
        self.assertCleaned(outcome)

    def test_sigterm_while_browser_is_silent_removes_everything(self):
        outcome = self.terminate('reply')
        self.assertEqual([p.name for p in outcome[0]], ['direct.jpg'])
        self.assertCleaned(outcome)

    def handlers_during_browser(self, existing):
        """No signal is sent here; only the installed handler is observed."""
        self.addCleanup(signal.signal, signal.SIGTERM, signal.getsignal(signal.SIGTERM))
        signal.signal(signal.SIGTERM, existing)
        seen = []
        with patch.object(check, 'session', side_effect=lambda *a: seen.append(signal.getsignal(signal.SIGTERM))):
            check.browser(t.U)
        return seen[0], signal.getsignal(signal.SIGTERM)

    def test_default_handler_is_replaced_only_while_working(self):
        during, after = self.handlers_during_browser(signal.SIG_DFL)
        self.assertTrue(callable(during) and during is not signal.SIG_DFL)
        self.assertEqual(after, signal.SIG_DFL)

    def test_callers_own_handler_is_left_alone(self):
        def own(signum, frame):
            pass
        for existing in (own, signal.SIG_IGN):
            self.assertEqual(self.handlers_during_browser(existing), (existing, existing))

    def test_browser_works_outside_the_main_thread(self):
        results = []
        with patch.object(check, 'session', return_value={'url': t.U}):
            worker = threading.Thread(target=lambda: results.append(check.browser(t.U)))
            worker.start()
            worker.join(5)
        self.assertEqual(results, [{'url': t.U}])

    def test_termination_during_profile_removal_still_removes_it(self):
        real, calls = check.shutil.rmtree, []

        def rmtree(*args, **kw):
            calls.append(args)
            if len(calls) == 1:
                raise SystemExit(143)
            return real(*args, **kw)
        with patch.object(check, 'session', return_value=None), \
                patch.object(check.shutil, 'rmtree', side_effect=rmtree), \
                self.assertRaises(SystemExit):
            check.browser(t.U)
        self.assertEqual(self.left(), [])

    def test_termination_during_review_removes_sheet(self):
        import quality
        sheet = self.file('direct.jpg')
        with patch.object(preview.m, 'inspect', return_value=dict(url=t.U, frames=str(sheet), speech_en='words')), \
                patch.object(quality, 'assess', side_effect=SystemExit(143)), \
                self.assertRaises(SystemExit):
            check.check(t.U)
        self.assertEqual(self.left(), [])


if __name__ == '__main__':
    unittest.main()
