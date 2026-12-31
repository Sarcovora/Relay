import unittest

import inbox


class DiscordID(unittest.TestCase):
    def test_unsigned_64_bit_boundary(self):
        self.assertTrue(inbox.is_id('18446744073709551615'))
        self.assertFalse(inbox.is_id('18446744073709551616'))

    def test_ascii_format(self):
        self.assertTrue(inbox.is_id('7'))
        self.assertTrue(inbox.is_id('007'))
        for value in ('', '７', '+7', '7\n', '0' * 21, 7):
            with self.subTest(value=value):
                self.assertFalse(inbox.is_id(value))