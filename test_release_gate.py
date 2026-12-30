import subprocess, sys, unittest, tempfile, shutil
from pathlib import Path

class ReleaseContract(unittest.TestCase):
    def test_exit_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            shutil.copy(Path(__file__).with_name('release_gate.py'),folder)
            (folder/'dm').mkdir()
            def run(target='root'):
                return subprocess.run([sys.executable,'-B','release_gate.py',target],cwd=folder,capture_output=True).returncode
            self.assertEqual(run(),1)
            good = 'import unittest\nclass Case(unittest.TestCase):\n    def test_example(self): pass\n'
            (folder/'test_smoke.py').write_text(good)
            self.assertEqual(run(),0)
            for body in ['',good.replace('pass','self.skipTest("missing")'),good.replace('pass','self.fail()'),good.replace('pass','raise ValueError()'),good.replace('    def','    @unittest.expectedFailure\n    def').replace('pass','self.fail()')]:
                (folder/'test_other.py').write_text(body)
                self.assertEqual(run(),1,body)
            legacy = folder/'dm/test_intent.py'
            legacy.write_text(good)
            self.assertEqual(run('dm'),1)
            known = good.replace('Case(', 'Upgrade(').replace('    def test_example','    @unittest.expectedFailure\n    def test_known_gap_job_captured_under_v1_and_replayed_under_v2')
            for statement, status in [('pass',1),('self.fail()',0),('raise RuntimeError()',1)]:
                legacy.write_text(known.replace('pass',statement))
                self.assertEqual(run('dm'),status,statement)
