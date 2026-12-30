import unittest,tempfile
from pathlib import Path
import mirror
class Mirror(unittest.TestCase):
 def test_render(self):
  row=dict(id=1,url='https://www.instagram.com/reel/XYZ/',title='![[secret]]',note='',state='waiting',tags=[],outcome='missing',next_step='reply',content='')
  pages=mirror.render([row],{},[], 'preview')
  self.assertIn('Capture 1',pages['01 Inbox.md']);self.assertNotIn('![[secret]]',str(pages))
 def test_preserve(self):
  with tempfile.TemporaryDirectory() as t:
   p=Path(t).resolve();f=p/'00 Home.md'
   mirror.publish(p,{'00 Home.md':'first'})
   mirror.publish(p,{'00 Home.md':'second'})
   self.assertIn('second',f.read_text())
   f.write_text('personal');self.assertRaises(ValueError,mirror.publish,p,{'00 Home.md':'third'})
   self.assertEqual(f.read_text(),'personal')
   (p/'Linked').symlink_to(p)
   self.assertRaises(ValueError,mirror.publish,p,{'Linked/x.md':'x'})
