"""Tests for compare_capture. Expected numbers are worked out by hand."""

import io
import json
import os
import subprocess
import sys
import unittest

import compare_capture as cc


def trial(expected=("c01", "c02", "c03"), phone=(), discord=()):
    def receipts(pairs):
        return [{"case_id": case, "elapsed_ms": ms} for case, ms in pairs]

    return {
        "expected_cases": list(expected),
        "receipts": {
            "phone_shortcut": receipts(phone),
            "discord": receipts(discord),
        },
    }


def run(raw, argv=()):
    """Run the CLI in-process; return (exit code, stdout, stderr)."""
    if isinstance(raw, str):
        raw = raw.encode("utf-8")
    out, err = io.StringIO(), io.StringIO()
    code = cc.main(list(argv), io.BytesIO(raw), out, err)
    return code, out.getvalue(), err.getvalue()


class Metrics(unittest.TestCase):
    def report(self, **kwargs):
        code, out, err = run(json.dumps(trial(**kwargs)))
        self.assertEqual((code, err), (0, ""))
        return json.loads(out)

    def test_mixed_trial_full_report(self):
        report = self.report(
            # c01 three times, c02 once, c03 never, c99 not expected (twice).
            phone=[("c01", 900), ("c01", 100), ("c02", 400), ("c01", 950),
                   ("c99", 1), ("c99", 2)],
            discord=[("c01", 10), ("c02", 30), ("c03", 20)],
        )
        self.assertEqual(report, {
            "expected_cases": 3,
            "channels": {
                "phone_shortcut": {
                    "missed": 1,
                    "extra_duplicates": 2,
                    "unexpected": 2,
                    "median_first_receipt_ms": 250,
                },
                "discord": {
                    "missed": 0,
                    "extra_duplicates": 0,
                    "unexpected": 0,
                    "median_first_receipt_ms": 20,
                },
            },
        })

    def test_first_receipt_is_earliest_not_first_listed(self):
        report = self.report(expected=["c01"], phone=[("c01", 80), ("c01", 5)])
        self.assertEqual(
            report["channels"]["phone_shortcut"]["median_first_receipt_ms"], 5)

    def test_even_count_median_keeps_half_millisecond(self):
        report = self.report(phone=[("c01", 1), ("c02", 2)])
        self.assertEqual(
            report["channels"]["phone_shortcut"]["median_first_receipt_ms"], 1.5)

    def test_silent_channel_has_null_median_not_zero(self):
        phone = self.report()["channels"]["phone_shortcut"]
        self.assertEqual(phone["missed"], 3)
        self.assertIsNone(phone["median_first_receipt_ms"])

    def test_unexpected_receipts_do_not_mask_misses(self):
        phone = self.report(phone=[("c97", 1), ("c98", 1), ("c99", 1)])[
            "channels"]["phone_shortcut"]
        self.assertEqual((phone["missed"], phone["unexpected"]), (3, 3))
        self.assertIsNone(phone["median_first_receipt_ms"])

    def test_boundary_values_accepted(self):
        report = self.report(expected=["c01", "c9999"],
                             phone=[("c01", 0), ("c9999", 86_400_000)])
        self.assertEqual(
            report["channels"]["phone_shortcut"]["median_first_receipt_ms"],
            43_200_000)


class Rejection(unittest.TestCase):
    def assert_rejected(self, raw, secret=None):
        code, out, err = run(raw)
        self.assertEqual((code, out), (2, ""))
        self.assertTrue(err.startswith("error: "), err)
        self.assertNotIn("Traceback", err)
        if secret:
            self.assertNotIn(secret, err)

    def test_malformed_json(self):
        cases = {
            "empty": b"",
            "truncated": b'{"expected_cases": ["c01"',
            "invalid utf-8": b"\xff\xfe",
            "deep nesting": b"[" * 200_000,
            "huge integer": json.dumps(trial(phone=[("c01", 7)])).replace(
                "7", "7" * 5000).encode(),
            "NaN": json.dumps(trial(phone=[("c01", float("nan"))])).encode(),
        }
        for name, raw in cases.items():
            with self.subTest(name):
                self.assert_rejected(raw)

    def test_repeated_json_key(self):
        valid = json.dumps(trial())
        self.assert_rejected('{"expected_cases": ["c09"], ' + valid[1:])

    def test_oversized_input(self):
        # Valid JSON apart from its size: padding is only whitespace.
        self.assert_rejected(json.dumps(trial()) + " " * cc.MAX_INPUT_BYTES)

    def test_wrong_structure(self):
        def changed(edit):
            data = trial(phone=[("c01", 5)])
            edit(data)
            return data

        cases = {
            "top-level list": [],
            "missing expected": changed(lambda d: d.pop("expected_cases")),
            "extra top-level key": changed(lambda d: d.update(note="x")),
            "no expected cases": changed(lambda d: d.update(expected_cases=[])),
            "expected not a list": changed(
                lambda d: d.update(expected_cases="c01")),
            "repeated expected case": changed(
                lambda d: d.update(expected_cases=["c01", "c01"])),
            "receipts not an object": changed(lambda d: d.update(receipts=[])),
            "missing channel": changed(lambda d: d["receipts"].pop("discord")),
            "unknown channel": changed(lambda d: d["receipts"].update(sms=[])),
            "channel not a list": changed(
                lambda d: d["receipts"].update(discord={})),
            "receipt not an object": changed(
                lambda d: d["receipts"].update(discord=["c01"])),
            "receipt missing elapsed": changed(
                lambda d: d["receipts"].update(discord=[{"case_id": "c01"}])),
            "receipt extra key": changed(
                lambda d: d["receipts"]["phone_shortcut"][0].update(text="x")),
        }
        for name, data in cases.items():
            with self.subTest(name):
                self.assert_rejected(json.dumps(data))

    def test_bad_elapsed(self):
        for value in (-1, 86_400_001, 1.5, True, "5", None, [], float("inf")):
            with self.subTest(value=value):
                self.assert_rejected(json.dumps(trial(phone=[("c01", value)])))

    def test_non_opaque_ids_in_both_positions(self):
        bad = ("buy milk", "alice", "C01", "c1", "c12345", "c01\n", "c٠١",
               "", 1, None, ["c01"])
        for value in bad:
            with self.subTest(value=value, where="expected"):
                self.assert_rejected(json.dumps(trial(expected=[value])))
            with self.subTest(value=value, where="receipt"):
                self.assert_rejected(json.dumps(trial(phone=[(value, 5)])))


class Privacy(unittest.TestCase):
    SECRET = "SENTINEL-private-note"

    def test_errors_never_echo_input(self):
        s = self.SECRET
        extra_key = trial()
        extra_key[s] = 1
        extra_channel = trial()
        extra_channel["receipts"][s] = []
        inputs = {
            "bad JSON": s,
            "id": json.dumps(trial(expected=[s])),
            "receipt id": json.dumps(trial(phone=[(s, 1)])),
            "elapsed": json.dumps(trial(phone=[("c01", s)])),
            "key": json.dumps(extra_key),
            "channel": json.dumps(extra_channel),
            "repeated key": '{"%s": 1, "%s": 2}' % (s, s),
        }
        for name, raw in inputs.items():
            with self.subTest(name):
                code, out, err = run(raw)
                self.assertEqual((code, out), (2, ""))
                self.assertTrue(err.startswith("error: "), err)
                self.assertNotIn(s, err)

    def test_unknown_argument_not_echoed(self):
        for argv in ([self.SECRET], ["--" + self.SECRET],
                     ["--demo=" + self.SECRET]):
            with self.subTest(argv=argv):
                code, out, err = run(b"", argv)
                self.assertEqual((code, out), (2, ""))
                self.assertTrue(err.startswith("error: "), err)
                self.assertNotIn(self.SECRET, err)

    def test_success_report_omits_case_ids(self):
        code, out, _ = run(json.dumps(
            trial(expected=["c4821"], phone=[("c4821", 5), ("c7391", 6)])))
        self.assertEqual(code, 0)
        self.assertIn("extra_duplicates", out)
        self.assertNotIn("c4821", out)
        self.assertNotIn("c7391", out)


class CommandLine(unittest.TestCase):
    def cli(self, *args, stdin=b""):
        script = os.path.abspath(cc.__file__)
        return subprocess.run([sys.executable, "-B", script, *args],
                              input=stdin, capture_output=True, timeout=30)

    def test_real_process_reads_stdin(self):
        done = self.cli(stdin=json.dumps(
            trial(expected=["c01"], discord=[("c01", 42)])).encode())
        self.assertEqual((done.returncode, done.stderr), (0, b""))
        channels = json.loads(done.stdout)["channels"]
        self.assertEqual(channels["discord"]["median_first_receipt_ms"], 42)
        self.assertEqual(channels["phone_shortcut"]["missed"], 1)

    def test_real_process_signals_failure(self):
        done = self.cli(stdin=b"not json")
        self.assertEqual((done.returncode, done.stdout), (2, b""))
        self.assertTrue(done.stderr.startswith(b"error: "))

    def test_demo_ignores_stdin_and_is_labelled_synthetic(self):
        code, out, err = run(b"not json", ["--demo"])
        self.assertEqual((code, err), (0, ""))
        report = json.loads(out)
        self.assertIs(report["synthetic_demo"], True)
        # Hand-counted from the demo table in the module docstring.
        self.assertEqual(report["channels"], {
            "phone_shortcut": {"missed": 1, "extra_duplicates": 0,
                               "unexpected": 0,
                               "median_first_receipt_ms": 900},
            "discord": {"missed": 0, "extra_duplicates": 1, "unexpected": 1,
                        "median_first_receipt_ms": 1450},
        })

    def test_help_shows_usage(self):
        code, out, _ = run(b"", ["--help"])
        self.assertEqual(code, 0)
        self.assertIn("--demo", out)
        self.assertIn("expected_cases", out)


if __name__ == "__main__":
    unittest.main()