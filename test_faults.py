import unittest,check,preview,subprocess
from unittest.mock import patch
U='https://www.instagram.com/reel/ABC/'
class Faults(unittest.TestCase):
 def test_direct_no_process(self):
  d=dict(url=U,frames='a',speech_en='words')
  with patch.object(preview.m,'inspect',return_value=d),patch.object(check.sp,'Popen',side_effect=AssertionError('launched')):self.assertEqual(check.check(U),d)
 def test_disconnect(self):
  for exc in [TimeoutError(),BrokenPipeError(),RuntimeError(),subprocess.TimeoutExpired('test',1)]:
   d=dict(url=U,frames='original',status='media_available');r=preview.route(d,lambda u:(_ for _ in ()).throw(exc));self.assertEqual(r['frames'],'original');self.assertEqual(r['status'],'partial')
 def test_preserve(self):
  d=dict(url=U,speech_en='original');r=preview.route(d,lambda u:dict(url=u,speech_en='replacement',frames='new'));self.assertEqual(r['speech_en'],'original');self.assertEqual(r['status'],'partial')
 def test_silent(self):
  self.assertFalse(preview.audible([0]*16000));self.assertTrue(preview.audible([1000,-1000]*8000))
 def test_short(self):
  self.assertFalse(preview.duration_ok(5,10));self.assertFalse(preview.duration_ok(0,0));self.assertTrue(preview.duration_ok(67.98,68.17))
