import check, test_cleanup as t
from unittest.mock import patch
class Sheet(t.Scratch):
 def test_conflict(self):
  sheet=self.file('a.jpg')
  with patch.object(check.p.m,'inspect',return_value=dict(url=t.U,frames=str(sheet),speech_en='15 minutes')),patch.object(check.sp,'check_output',return_value=b'25 minutes'):
   r=check.check(t.U,read_text=True)
   self.assertTrue(r['review']['number_conflicts'])
   self.assertTrue(r['review']['needs_human_review'])
 def test_missing_engine(self):
  sheet=self.file('b.jpg')
  with patch.object(check.p.m,'inspect',return_value=dict(url=t.U,frames=str(sheet),speech_en='words')),patch.object(check.sp,'check_output',side_effect=FileNotFoundError):
   r=check.check(t.U,read_text=True)
   self.assertTrue(r['review']['needs_human_review']);self.assertTrue(sheet.exists());self.assertEqual(r['speech_en'],'words')
