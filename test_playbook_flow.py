import unittest, tempfile, json, subprocess, sys, os
from pathlib import Path
import relay

class Flow(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory(); self.addCleanup(temp.cleanup)
        self.home=Path(temp.name)
        root=self.home/'.hermes/relay'
        book=root/'Personal Playbook';book.mkdir(parents=True)
        (book/'000001.md').write_text('private principle')
        with relay.open_db(root/'relay.sqlite3') as db:
            for i in (1,2):
                relay.capture(db,f'https://www.instagram.com/reel/Test{i}/',text='fixture')
                relay.analyze(db,i,'Test',['false-consensus'],'Draft','Practice')
            db.execute('UPDATE captures SET updated=0 WHERE id=1')
        db.close()

    def cli(self,*args,payload=None):
        result=subprocess.run([sys.executable,'-B',*args],cwd=Path(__file__).parent,
            env=dict(os.environ,HOME=str(self.home)),input=payload or '',text=True,capture_output=True)
        self.assertEqual(result.returncode,0,result.stderr)
        return result.stdout

    def test_owner_feedback_is_private(self):
        self.cli('playbook.py','--record','1',payload=json.dumps(dict(result='mixed',note='private observation')))
        self.assertEqual(json.loads(self.cli('playbook.py','--history','1'))[0]['note'],'private observation')
        self.assertNotIn('private',self.cli('relay.py','digest'))

    def test_preview(self):
        out=self.cli('relay.py','digest')
        self.assertIn('Prepared: #2 false-consensus',out)
        self.assertIn('Worth revisiting: #1 connects with fresh #2',out)
        self.assertNotIn('private',out)
        self.assertLessEqual(len(out.split()),160)
        self.assertNotIn('Worth revisiting', self.cli('relay.py','digest','--days','0'))
