import unittest, tempfile
from pathlib import Path
import playbook as p

class Book(unittest.TestCase):
    def setUp(self):
        d=tempfile.TemporaryDirectory(); self.addCleanup(d.cleanup); self.folder=Path(d.name)
        self.card=dict(title='Test',category='Communication',trigger='Disagreement',principle='Explain',example='A vs B',practice='Try once')
        self.source=dict(id=1,state='prepared',url='https://www.instagram.com/reel/ABC/',content='sensitive',new_context=False)
    def test_idempotent(self):
        for _ in range(2): p.save(self.folder,self.source,self.card)
        text=p.show(self.folder,'COMMUNICATION'); self.assertEqual(text.count('## Test'),1)
        self.assertIn(self.source['url'],text); self.assertNotIn('sensitive',text)
        self.assertNotIn('## Test',p.show(self.folder,'xyz'))
        with self.assertRaises(ValueError):p.save(self.folder,self.source,dict(self.card,title='replace'))
    def test_guard(self):
        for state in ('waiting','dismissed'):
            with self.assertRaises(ValueError):p.save(self.folder,dict(self.source,state=state),self.card)
        for extra in (dict(trigger=''),dict(title='![[embed]]'),dict(decision='approved')):
            with self.assertRaises(ValueError):p.save(self.folder,self.source,dict(self.card,**extra))
