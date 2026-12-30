import json
import os
import stat
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

from practice import history, record


class PracticeTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.folder = self.root / "cards"
        self.folder.mkdir()
        self.card = self.folder / "000007.md"
        self.card.write_text("# Card\n")
        (self.folder / "000008.md").write_text("# Other\n")
        self.log = self.folder / "practice.jsonl"

    def test_empty_history(self):
        self.assertEqual(history(self.folder, 7), [])
        self.assertFalse(self.log.exists())

    def test_round_trip_in_order_and_per_key(self):
        self.assertTrue(record(self.folder, 7, "helped", "café worked"))
        self.assertTrue(record(self.folder, 8, "mixed", "other"))
        self.assertTrue(record(self.folder, 7, "missed", "forgot"))
        rows = history(self.folder, 7)
        self.assertEqual([(r["key"], r["result"], r["note"]) for r in rows],
                         [(7, "helped", "café worked"), (7, "missed", "forgot")])
        self.assertEqual(len(history(self.folder, 8)), 1)
        for row in rows:
            self.assertEqual(datetime.fromisoformat(row["timestamp"]).utcoffset(),
                             timedelta(0))

    def test_append_only_and_markdown_unchanged(self):
        before = self.card.read_bytes(), self.card.stat().st_mtime_ns
        record(self.folder, 7, "helped", "one")
        first = self.log.read_bytes()
        record(self.folder, 7, "helped", "two")
        self.assertTrue(self.log.read_bytes().startswith(first))
        self.assertEqual(before, (self.card.read_bytes(), self.card.stat().st_mtime_ns))

    def test_mode_600_on_create_and_existing(self):
        old = os.umask(0)
        self.addCleanup(os.umask, old)
        record(self.folder, 7, "helped", "one")
        self.assertEqual(stat.S_IMODE(self.log.stat().st_mode), 0o600)
        self.log.chmod(0o644)
        record(self.folder, 7, "helped", "two")
        self.assertEqual(stat.S_IMODE(self.log.stat().st_mode), 0o600)

    def test_consecutive_duplicates_are_per_key(self):
        self.assertTrue(record(self.folder, 7, "helped", "same"))
        self.assertTrue(record(self.folder, 8, "helped", "same"))
        self.assertFalse(record(self.folder, 7, "helped", "same"))
        self.assertTrue(record(self.folder, 7, "mixed", "same"))
        self.assertTrue(record(self.folder, 7, "helped", "same"))
        self.assertEqual(len(history(self.folder, 7)), 3)

    def test_invalid_keys(self):
        for key in (0, -1, True, 1.0, "7", None, 1000000):
            with self.subTest(key=key):
                with self.assertRaises(ValueError):
                    record(self.folder, key, "helped", "note")
                with self.assertRaises(ValueError):
                    history(self.folder, key)

    def test_invalid_result_and_note(self):
        for result in ("", "Helped", "other", None, []):
            with self.subTest(result=result), self.assertRaises(ValueError):
                record(self.folder, 7, result, "note")
        for note in ("", "   ", "x" * 501, "a\nb", "a\x1b[0m", "\ud800", None):
            with self.subTest(note=note), self.assertRaises(ValueError):
                record(self.folder, 7, "helped", note)
        self.assertFalse(self.log.exists())
        self.assertTrue(record(self.folder, 7, "helped", "x"))
        self.assertTrue(record(self.folder, 7, "helped", "x" * 500))

    def test_missing_card(self):
        (self.folder / "9.md").write_text("not padded")
        with self.assertRaises(FileNotFoundError):
            record(self.folder, 9, "helped", "note")
        with self.assertRaises(FileNotFoundError):
            history(self.folder, 9)
        self.assertFalse(self.log.exists())

    def assert_refused(self, folder, key):
        with self.assertRaises((OSError, ValueError)):
            record(folder, key, "helped", "note")
        with self.assertRaises((OSError, ValueError)):
            history(folder, key)

    def test_symlinks_refused(self):
        target = self.root / "target"
        target.write_text("")
        self.log.symlink_to(target)
        self.assert_refused(self.folder, 7)
        self.assertEqual(target.read_text(), "")
        self.log.unlink()

        self.log.symlink_to(self.root / "dangling")
        self.assert_refused(self.folder, 7)
        self.assertFalse((self.root / "dangling").exists())
        self.log.unlink()

        (self.folder / "000009.md").symlink_to(self.card)
        self.assert_refused(self.folder, 9)

        link = self.root / "link"
        link.symlink_to(self.folder, target_is_directory=True)
        self.assert_refused(link, 7)
        self.assertFalse(self.log.exists())

    def test_non_regular_and_hard_linked_log_refused(self):
        self.log.mkdir()
        self.assert_refused(self.folder, 7)
        self.log.rmdir()
        os.mkfifo(self.log)
        self.assert_refused(self.folder, 7)
        self.log.unlink()
        os.link(self.card, self.log)
        self.assert_refused(self.folder, 7)
        self.assertEqual(self.card.read_text(), "# Card\n")

    def test_malformed_history_rejected_and_untouched(self):
        good = {"key": 8, "result": "helped", "note": "ok",
                "timestamp": "2026-01-01T00:00:00+00:00"}
        line = json.dumps(good)
        bad = [
            b"not json\n", b"[]\n", b"\n", b"\xff\n", line.encode(),
            (line + "\n\n").encode(),
            (line[:-1] + ', "key": 7}\n').encode(),
            b"[" * 100000 + b"\n",
        ]
        for change in ({"key": 0}, {"key": True}, {"result": "bad"}, {"result": []},
                       {"note": "a\nb"}, {"timestamp": "yesterday"},
                       {"timestamp": "2026-01-01T00:00:00"}, {"timestamp": 1},
                       {"extra": 1}):
            bad.append((json.dumps(good | change) + "\n").encode())
        bad.append(b'{"key": 8}\n')
        for data in bad:
            with self.subTest(data=data[:80]):
                self.log.write_bytes(data)
                with self.assertRaises(ValueError):
                    history(self.folder, 7)
                with self.assertRaises(ValueError):
                    record(self.folder, 7, "helped", "note")
                self.assertEqual(self.log.read_bytes(), data)


if __name__ == "__main__":
    unittest.main()