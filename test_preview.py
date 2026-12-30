import unittest
from preview import route
U='https://www.instagram.com/reel/ABC/'
class Routing(unittest.TestCase):
 def test_direct(self):
  d=dict(url=U,frames='x',speech_en='words');self.assertEqual(route(d,None),d)
 def test_refuse(self):
  for u in [U+'?foo','https://example.com/reel/ABC/']:
   with self.assertRaises(ValueError):route(dict(url=u),None)
 def test_blocked(self):
  d=dict(url=U,status='waiting'); self.assertEqual(route(d,lambda u:None),d)
 def test_partial(self):
  d=dict(url=U,status='waiting');r=route(d,lambda u:dict(url=u,frames='sheet'));self.assertEqual(r['status'],'partial')
 def test_wrong(self):
  d=dict(url=U);self.assertEqual(route(d,lambda u:dict(url=u+'wrong',frames='sheet')),d)
 def test_recovered(self):
  r=route(dict(url=U),lambda u:dict(url=u,frames='sheet',speech_en='words',coverage=True));self.assertEqual(r['status'],'media_available')
