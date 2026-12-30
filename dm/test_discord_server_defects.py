"""Break one safeguard at a time, in memory only: the named behavior test must notice."""
import io
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch

SOURCE = Path(__file__).with_name('discord_server.py')
DEFECTS = [
    ('extra member',  "path + '/members?limit=3')", "path + '/members?limit=3')[:2]",
     'TargetTest.test_private_membership'),
    ('lost reservation', "with self.db:\n            self.db.execute('INSERT INTO pending", "if False:\n            self.db.execute('INSERT INTO pending",
     'RestartTest.test_lost_ack'),
    ('wrong content', "response.get('content') != content", 'False',
     'RestartTest.test_lost_ack'),
    ('any author', "author.get('id') == self.owner", 'True', 'IntakeTest.test_only_the_owner_is_read'),
    ('bots admitted', "author.get('bot', False) is False", 'True', 'IntakeTest.test_only_the_owner_is_read'),
    ('webhooks admitted', "event.get('webhook_id') is None", 'True', 'IntakeTest.test_only_the_owner_is_read'),
    ('foreign page', "event.get('channel_id') != self.destination", 'False',
     'IntakeTest.test_page_from_another_channel_stops_without_passing_it'),
    ('unbounded pages', 'range(MAX_PAGES)', 'range(99)', 'IntakeTest.test_pages_are_bounded_and_oldest_first'),
    ('newest first', "sorted(page, key=lambda event: int(event['id']))", 'page',
     'IntakeTest.test_pages_are_bounded_and_oldest_first'),
    ('any guild', " or meta.get('guild_id') != guild", '',
     'TargetTest.test_wrong_identity_or_channel_stops_before_reading'),
    ('any bot', "me.get('id') != bot", 'False', 'TargetTest.test_wrong_identity_or_channel_stops_before_reading'),
    ('unverified delivery', '        self._verify()\n        with self.db:', '        with self.db:',
     'TargetTest.test_target_changed_after_intake_blocks_delivery'),
    ('misdelivery recorded', "response.get('channel_id') != self.destination", 'False',
     'TargetTest.test_wrong_delivery_destination_is_not_recorded_as_sent'),
    ('cursor lost on restart', 'cursor = self._cursor()', 'cursor = None',
     'RestartTest.test_outage_then_restart_resumes_at_the_unacknowledged_message'),
    ('cursor moved before delivery', "counts[self._take(event)] += 1\n                    self._advance(event['id'])",
     "self._advance(event['id'])\n                    counts[self._take(event)] += 1",
     'RestartTest.test_outage_then_restart_resumes_at_the_unacknowledged_message'),
    ('repeated receipt', "return 'replay'", 'pass',
     'RestartTest.test_crash_between_delivery_and_cursor_does_not_repeat_either'),
    ('context from another guild', "ref.get('guild_id') not in (None, self.guild)", 'False',
     'ResultTest.test_reply_must_reference_a_known_receipt_here'),
    ('credential left for children', "os.environ.pop('RELAY_DISCORD_TOKEN', '')",
     "os.environ.get('RELAY_DISCORD_TOKEN', '')", 'CommandTest.test_check_reads_only_metadata'),
]


def outcome(source, name):
    """Run one behavior test against this source text."""
    module = types.ModuleType('discord_server')
    exec(compile(source, 'discord_server (in memory)', 'exec'), module.__dict__)
    with patch.dict(sys.modules, discord_server=module):
        suite = unittest.defaultTestLoader.loadTestsFromName('test_discord_server.' + name)
        return unittest.TextTestRunner(stream=io.StringIO()).run(suite)


class DefectTest(unittest.TestCase):
    def test_each_defect_is_noticed(self):
        source = SOURCE.read_text()
        for label, good, bad, name in DEFECTS:
            with self.subTest(label):
                self.assertEqual(source.count(good), 1, 'defect no longer applies')
                control = outcome(source, name)
                self.assertTrue(control.wasSuccessful() and control.testsRun == 1)
                mutant = outcome(source.replace(good, bad), name)
                self.assertFalse(mutant.errors, mutant.errors)
                self.assertTrue(mutant.failures)
                self.assertTrue(all("AssertionError:" in trace for _, trace in mutant.failures))


if __name__ == '__main__':
    unittest.main()
