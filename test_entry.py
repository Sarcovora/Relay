import unittest,check
from unittest.mock import patch
class Entry(unittest.TestCase):
 def test_review(self):
  with patch.object(check.p.m,'inspect',return_value=dict(url='https://www.instagram.com/reel/X/',frames='a',speech_en='5 minutes',caption='8 minutes')):
   review=check.check('https://www.instagram.com/share/abc')['review']
   self.assertTrue(review['number_conflicts'])
   self.assertFalse(review['malformed_channels'])
