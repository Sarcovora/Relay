import unittest
from test_burst import AcceptanceCase, event
class Bounds(AcceptanceCase):
    def test_oversize_input_returns_none_without_storage_error(self):
        for kind in ('share','reel'):
            with self.subTest(kind=kind):
                url = 'https://www.instagram.com/'+kind+'/'+'a'*65
                self.assertIsNone(self.deliver(event('986',url)))
                self.assertIsNone(self.queue.claim(1))
