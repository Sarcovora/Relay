from test_receipts import event,intake,URL,MESSAGE
import unittest,tempfile,receipts,relay
from pathlib import Path
from relay_queue import Queue

class Review(unittest.TestCase):
    def test_edit(self):
        with tempfile.TemporaryDirectory() as d:
            q=Queue(Path(d)/'q')
            try:
                original=intake(event(),q)
                self.assertEqual(original,intake(event(),q))
                for text in ('bad',URL+' different'):
                    receipt=intake(event(content=text),q)
                    self.assertEqual(receipt,original)
                    sent=[]
                    receipts.send_receipt(receipt,sent.append)
                    self.assertIn('original message only',sent[0]['content'])
                    self.assertEqual(receipt['job_id'],original['job_id'])
                self.assertEqual(q.claim(1001)['note'],'try this')
            finally:q.close()

    def test_correlate(self):
        got=[]
        receipts.send_receipt(dict(status='queued',message_id=MESSAGE,job_id=5),got.append)
        self.assertEqual(got[0]['message_reference']['message_id'],MESSAGE)
        self.assertFalse(got[0]['allowed_mentions']['replied_user'])

    def test_permissions(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'test.db';relay.open_db(p).close();p.chmod(0o644)
            relay.open_db(p).close()
            self.assertEqual(p.stat().st_mode & 0o777,0o600)
