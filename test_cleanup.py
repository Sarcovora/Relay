"""Interruption, bounds and evidence-safety tests. Synthetic data only: no network, no browser."""
import array
import base64
import runpy
import subprocess
import sys
import tempfile
import time
import unittest
import wave
from pathlib import Path
from unittest.mock import patch

import check
import preview

U = 'https://www.instagram.com/reel/ABC/'
HERE = Path(__file__).parent
POPEN = subprocess.Popen
ECHO = "import sys\nfor line in sys.stdin: print('true', flush=True)\n"


class Scratch(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.scratch = Path(temp.name)
        self.enterPatch(patch.object(preview.m, 'SCRATCH', self.scratch))

    def enterPatch(self, patcher):
        self.addCleanup(patcher.stop)
        return patcher.start()

    def file(self, name):
        path = self.scratch / name
        path.write_bytes(b'synthetic')
        return path

    def left(self):
        return sorted(p.name for p in self.scratch.iterdir())


class ChildTests(Scratch):
    """check.browser with a disposable Python child standing in for node."""

    def run_browser(self, script, capture, limit=.4):
        def fake(args, **kw):
            self.child = POPEN([sys.executable, '-B', '-c', script], **kw)
            return self.child
        with patch.object(check.sp, 'Popen', side_effect=fake), \
                patch.object(preview, 'capture', side_effect=capture), \
                patch.object(check, 'LIMIT', limit, create=True):
            return check.browser(U)

    def test_silent_child_is_stopped(self):
        start = time.monotonic()
        with self.assertRaises(RuntimeError):
            self.run_browser('import time; time.sleep(4)', lambda u, js, *a: js('1'))
        self.assertLess(time.monotonic() - start, 3)
        self.assertIsNotNone(self.child.returncode)

    def test_child_ignoring_eof_is_stopped_and_result_kept(self):
        start = time.monotonic()
        result = self.run_browser('import time; time.sleep(4)', lambda *a: {'url': U})
        self.assertEqual(result, {'url': U})
        self.assertLess(time.monotonic() - start, 3)
        self.assertIsNotNone(self.child.returncode)

    def test_descendants_are_stopped_with_the_child(self):
        marker = self.scratch / 'survived'
        grandchild = f'import time; time.sleep(2); open({str(marker)!r}, "w").close()'
        script = ('import subprocess, sys, time\n'
                  f'subprocess.Popen([sys.executable, "-B", "-c", {grandchild!r}],'
                  ' stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)\n'
                  'print("true", flush=True)\ntime.sleep(4)\n')
        self.run_browser(script, lambda u, js, *a: {'ready': js('1')})
        time.sleep(2.5)
        self.assertFalse(marker.exists())

    def test_oversized_reply_is_refused(self):
        script = "import sys\nfor line in sys.stdin: print('\"' + 'x' * 3000000 + '\"', flush=True)\n"
        with self.assertRaises(RuntimeError):
            self.run_browser(script, lambda u, js, *a: js('1'), limit=5)

    def test_interrupt_is_not_masked_by_dead_child(self):
        def capture(u, js, *a):
            self.child.kill()
            self.child.wait()
            try:
                js('1')
            except (OSError, RuntimeError):
                pass
            raise KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            self.run_browser(ECHO, capture)

    def test_profile_directory_removed_when_child_is_killed(self):
        script = ("import os, tempfile, time\n"
                  "tempfile.mkdtemp(prefix='relay31-', dir=os.environ['TMPDIR'])\n"
                  "print('true', flush=True)\ntime.sleep(4)\n")
        self.run_browser(script, lambda u, js, *a: {'ready': js('1')})
        self.assertEqual(self.left(), [])


class CaptureTests(Scratch):
    def setUp(self):
        super().setUp()
        self.enterPatch(patch.object(preview.time, 'sleep'))
        self.enterPatch(patch.object(preview.m, 'command', side_effect=self.command))

    def command(self, args, **kw):
        if args[0] == 'ffmpeg':
            with wave.open(args[-1], 'wb') as w:
                w.setparams((1, 2, 16000, 0, 'NONE', ''))
                w.writeframes(array.array('h', [1000, -1000] * 8000).tobytes())
        elif args[0] == 'magick':
            Path(args[-1]).write_bytes(b'synthetic sheet')
        else:
            return b'text: synthetic words'
        return b''

    def js(self, expression):
        if expression.startswith('location.'):
            return U
        if 'count:' in expression:
            return dict(ok=True, duration=1, size=4, count=6)
        if '.slice(' in expression or '.images[' in expression:
            return base64.b64encode(b'abc').decode()
        return True

    def interrupted(self, expression):
        if expression == (HERE / 'player.js').read_text():
            raise KeyboardInterrupt
        return self.js(expression)

    @staticmethod
    def goto(url):
        if url == 'about:blank':
            raise BrokenPipeError

    def test_interrupt_is_not_masked_by_failed_reset(self):
        with self.assertRaises(KeyboardInterrupt):
            preview.capture(U, self.interrupted, lambda *a: None, self.goto, lambda: None)

    def test_failed_reset_keeps_verified_evidence(self):
        result = preview.capture(U, self.js, lambda *a: None, self.goto, lambda: None)
        self.assertEqual(result['speech_en'], 'synthetic words')
        self.assertEqual(self.left(), [Path(result['frames']).name])

    def test_interrupted_reset_leaves_no_sheet(self):
        def goto(url):
            if url == 'about:blank':
                raise KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            preview.capture(U, self.js, lambda *a: None, goto, lambda: None)
        self.assertEqual(self.left(), [])


class EvidenceTests(Scratch):
    def test_unused_browser_sheet_is_removed(self):
        old, new = self.file('old.jpg'), self.file('new.jpg')
        r = preview.route(dict(url=U, frames=str(old)),
                          lambda u: dict(url=u, frames=str(new), speech_en='words', coverage=True))
        self.assertEqual(r['frames'], str(old))
        self.assertEqual(self.left(), ['old.jpg'])

    def test_different_duration_is_not_merged(self):
        new = self.file('new.jpg')
        d = dict(url=U, speech_en='original', seconds=30, status='media_available')
        r = preview.route(d, lambda u: dict(url=u, frames=str(new), seconds=60, coverage=True))
        self.assertEqual((r['status'], r['seconds'], r['speech_en']), ('partial', 30, 'original'))
        self.assertNotIn('frames', r)
        self.assertTrue(r['warnings'])
        self.assertEqual(self.left(), [])

    def test_recovery_clears_stale_gap(self):
        d = dict(url=U, status='waiting', access_gap='no_verified_video',
                 warnings=['Other', 'Video not recovered; check available evidence before requesting more context'])
        r = preview.route(d, lambda u: dict(url=u, frames='sheet', speech_en='words', coverage=True))
        self.assertNotIn('access_gap', r)
        self.assertEqual(r['warnings'], ['Other'])

    def test_malformed_browser_data_retains_original(self):
        for exc in (TypeError(), AttributeError(), KeyError()):
            with self.subTest(exc=type(exc).__name__):
                def fail(u):
                    raise exc
                r = preview.route(dict(url=U, speech_en='original'), fail)
                self.assertEqual((r['speech_en'], r['status']), ('original', 'partial'))

    def test_partial_status_always_needs_review(self):
        with patch.object(preview.m, 'inspect', return_value=dict(url=U)), \
                patch.object(check, 'browser', return_value=dict(url=U, frames='sheet', speech_en='words')):
            r = check.check(U)
        self.assertEqual(r['status'], 'partial')
        self.assertTrue(r['review']['needs_human_review'])

    def test_interrupted_check_removes_direct_sheet(self):
        sheet = self.file('direct.jpg')
        with patch.object(preview.m, 'inspect', return_value=dict(url=U, frames=str(sheet))), \
                patch.object(check, 'browser', side_effect=KeyboardInterrupt), \
                self.assertRaises(KeyboardInterrupt):
            check.check(U)
        self.assertEqual(self.left(), [])

    def test_failed_output_removes_sheet(self):
        class Closed:
            def write(self, text):
                raise BrokenPipeError

            def flush(self):
                pass
        sheet = self.file('direct.jpg')
        with patch.object(preview.m, 'inspect', return_value=dict(url=U, frames=str(sheet), speech_en='words')), \
                patch.object(sys, 'argv', ['check.py', U]), patch.object(sys, 'stdout', Closed()), \
                self.assertRaises(BrokenPipeError):
            runpy.run_path(str(HERE / 'check.py'), run_name='__main__')
        self.assertEqual(self.left(), [])


if __name__ == '__main__':
    unittest.main()
