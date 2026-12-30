import unittest
import outbound

class Delivery(unittest.TestCase):
    def test_exact_limit(self):
        for text in ('x'*1999,'a'*2000,'😀'*1000):
            got=[]
            outbound.send_text(text,got.append)
            self.assertEqual([m['content'] for m in got],[text])

    def test_long(self):
        for text in ('a'*2001,'😀'*1001, '漢字 🐍 abc\n'*4500, 'a'*300000):
            got=[]
            outbound.send_text(text,got.append)
            self.assertGreater(len(got),1)
            parts=[]
            for i,m in enumerate(got,1):
                s=m['content']; label=f'[{i}/{len(got)}]\n'
                self.assertTrue(s.startswith(label))
                self.assertLessEqual(len(s.encode('utf-16-le')),4000)
                self.assertEqual(m['allowed_mentions']['parse'],[])
                parts.append(s[len(label):])
            self.assertEqual(''.join(parts),text)

    def test_readable(self):
        got=[]
        outbound.send_text('x'*1650+'\n\n'+'z '*330,got.append)
        self.assertTrue(got[0]['content'].endswith('\n\n'))

    def test_invalid_fails_before_any_send(self):
        from unittest.mock import patch
        got=[]
        for bad in ('',None,'   ','a'*3000+'\ud800'):
            with self.assertRaises(ValueError): outbound.send_text(bad,got.append)
        with patch.object(outbound,'_parts',return_value=['ok','z'*2001]):
            with self.assertRaises(ValueError): outbound.send_text('bad',got.append)
        self.assertFalse(got)

    def test_receipts_and_silence(self):
        import receipts
        got=[]
        receipts.send_receipt(None,got.append)
        self.assertFalse(got)
        receipts.send_receipt(dict(status='rejected',help='x'*2100),got.append)
        self.assertEqual(len(got),2)
        receipts.send_receipt(dict(status='queued',job_id=12),got.append)
        self.assertEqual(got[-1]['content'],'Queued #12')

    def test_failure_stops_parts(self):
        got=[]
        def fail(msg):
            got.append(msg)
            raise OSError('offline')
        with self.assertRaises(OSError): outbound.send_text('x'*9000,fail)
        self.assertEqual(len(got),1)
