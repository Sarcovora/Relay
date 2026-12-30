import subprocess,time
from pathlib import Path
from unittest.mock import patch
import preview,check,test_cleanup as t
class Limits(t.Scratch):
 def test_asr(self):
  def command(args,**kw):
   if 'bench-asr' in args:raise subprocess.TimeoutExpired('speech',30)
   return t.CaptureTests.command(self,args,**kw)
  with patch.object(preview.time,'sleep'),patch.object(preview.m,'command',side_effect=command):
   r=preview.capture(t.U,lambda x:t.CaptureTests.js(self,x),lambda *a:None,lambda x:None,lambda:None)
   self.assertTrue(Path(r['frames']).exists());self.assertNotIn('speech_en',r);self.assertFalse(r['coverage'])
 def test_budget(self):
  def capture(u,js,*a):
   time.sleep(.2);return js('1')
  with patch.object(check,'BUDGET',.1,create=True),self.assertRaises(RuntimeError):t.ChildTests.run_browser(self,t.ECHO,capture)
