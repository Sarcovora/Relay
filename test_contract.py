import unittest,preview as p
class Contract(unittest.TestCase):
 def test_max_duration(self):
  self.assertTrue(p.duration_ok(180,180));self.assertFalse(p.duration_ok(180.01,180.01))
 def test_tolerance(self):
  url='https://www.instagram.com/reel/Example/'
  for seconds,merge in [(61,True),(59,True),(61.01,False),(58.99,False)]:
   d=dict(url=url,seconds=60,speech_en='original')
   r=p.route(d,lambda u:dict(url=u,seconds=seconds,coverage=True))
   self.assertEqual(r.get('route')=='browser',merge);self.assertEqual(r['speech_en'],'original')
 def test_try_before_asking(self):
  url='https://www.instagram.com/reel/Example/'
  calls=[];d=dict(url=url,speech_en='original')
  r=p.route(d,lambda u:calls.append(u));self.assertEqual(calls,[url]);self.assertEqual(r['speech_en'],'original')
