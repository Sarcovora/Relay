"""Compare phone-shortcut and Discord capture trials, offline.

Usage:
    python3 -B compare_capture.py < trials.json
    python3 -B compare_capture.py --demo
    python3 -B compare_capture.py --help

Input is one JSON object on stdin (at most 1,000,000 bytes):

    {
      "expected_cases": ["c01", "c02"],
      "receipts": {
        "phone_shortcut": [{"case_id": "c01", "elapsed_ms": 800}],
        "discord": [{"case_id": "c01", "elapsed_ms": 1200}]
      }
    }

Case IDs are synthetic: "c" plus 2 to 4 digits. Never derive one from a real
message. expected_cases is non-empty with no repeats. Both channels are
required but may be empty. elapsed_ms is a whole number from 0 to 86400000,
measured from sending that case. All other keys are rejected.

Output is JSON with these counts for each channel:

    missed                   expected cases with no receipt
    extra_duplicates         receipts beyond the first for an expected case
    unexpected               receipts for a case that was not expected
    median_first_receipt_ms  median of the earliest receipt per received
                             expected case; null if none were received

Case IDs and input values are never printed, including in errors.
Exit status is 0 for a report and 2 for rejected input or arguments.

--demo ignores stdin and reports on this made-up trial of c01, c02 and c03:

    phone_shortcut  c01 at 800, c02 at 1000
    discord         c01 at 1200 and 1300, c02 at 1450, c03 at 2100, c77 at 500
"""

import json
import re
import statistics
import sys

CHANNELS = ("phone_shortcut", "discord")
MAX_INPUT_BYTES = 1_000_000
MAX_ELAPSED_MS = 86_400_000  # 24 hours
CASE_ID = re.compile(r"c[0-9]{2,4}")

DEMO = {
    "expected_cases": ["c01", "c02", "c03"],
    "receipts": {
        "phone_shortcut": [
            {"case_id": "c01", "elapsed_ms": 800},
            {"case_id": "c02", "elapsed_ms": 1000},
        ],
        "discord": [
            {"case_id": "c01", "elapsed_ms": 1200},
            {"case_id": "c01", "elapsed_ms": 1300},
            {"case_id": "c02", "elapsed_ms": 1450},
            {"case_id": "c03", "elapsed_ms": 2100},
            {"case_id": "c77", "elapsed_ms": 500},
        ],
    },
}


class InputError(Exception):
    """Rejected input. Messages are fixed text and never contain input."""


def _unique_keys(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise InputError("an object repeats a key")
    return result


def parse(raw):
    """Decode JSON bytes, rejecting oversized input and repeated keys."""
    if len(raw) > MAX_INPUT_BYTES:
        raise InputError("input is too large")
    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_keys)
    except (ValueError, RecursionError):
        # The original error may quote the input, so do not chain it.
        raise InputError("input is not valid UTF-8 JSON") from None


def _require_keys(value, keys, where):
    if not isinstance(value, dict) or set(value) != set(keys):
        raise InputError(
            f"{where} must be an object with exactly: {', '.join(keys)}")


def _require_case_id(value):
    if not isinstance(value, str) or not CASE_ID.fullmatch(value):
        raise InputError('case IDs must be "c" followed by 2 to 4 digits')


def validate(data):
    """Raise InputError unless data matches the documented schema."""
    _require_keys(data, ("expected_cases", "receipts"), "input")

    expected = data["expected_cases"]
    if not isinstance(expected, list) or not expected:
        raise InputError("expected_cases must be a non-empty list")
    for case_id in expected:
        _require_case_id(case_id)
    if len(set(expected)) != len(expected):
        raise InputError("expected_cases must not repeat a case")

    _require_keys(data["receipts"], CHANNELS, "receipts")
    for channel in CHANNELS:
        receipts = data["receipts"][channel]
        if not isinstance(receipts, list):
            raise InputError(f"{channel} receipts must be a list")
        for receipt in receipts:
            _require_keys(receipt, ("case_id", "elapsed_ms"), "each receipt")
            _require_case_id(receipt["case_id"])
            elapsed = receipt["elapsed_ms"]
            # type() rather than isinstance(): bool is a subclass of int.
            if type(elapsed) is not int or not 0 <= elapsed <= MAX_ELAPSED_MS:
                raise InputError("elapsed_ms must be a whole number "
                                 f"from 0 to {MAX_ELAPSED_MS}")


def _summarize(expected, receipts):
    first = {}
    duplicates = unexpected = 0
    for receipt in receipts:
        case_id, elapsed = receipt["case_id"], receipt["elapsed_ms"]
        if case_id not in expected:
            unexpected += 1
        elif case_id in first:
            duplicates += 1
            first[case_id] = min(first[case_id], elapsed)
        else:
            first[case_id] = elapsed
    return {
        "missed": len(expected) - len(first),
        "extra_duplicates": duplicates,
        "unexpected": unexpected,
        "median_first_receipt_ms":
            statistics.median(first.values()) if first else None,
    }


def compare(data):
    """Validate a trial and return its aggregate, ID-free report."""
    validate(data)
    expected = set(data["expected_cases"])
    return {
        "expected_cases": len(expected),
        "channels": {channel: _summarize(expected, data["receipts"][channel])
                     for channel in CHANNELS},
    }


def main(argv=None, stdin=None, stdout=None, stderr=None):
    argv = sys.argv[1:] if argv is None else argv
    stdin = stdin or sys.stdin.buffer
    stdout = stdout or sys.stdout
    stderr = stderr or sys.stderr
    try:
        # Not argparse: its errors echo the unrecognized argument.
        if argv in (["--help"], ["-h"]):
            print(__doc__.strip(), file=stdout)
            return 0
        if argv == ["--demo"]:
            report = {"synthetic_demo": True, **compare(DEMO)}
        elif argv:
            raise InputError("unrecognized arguments; see --help")
        else:
            report = compare(parse(stdin.read(MAX_INPUT_BYTES + 1)))
    except InputError as error:
        print(f"error: {error}", file=stderr)
        return 2
    print(json.dumps(report, indent=2), file=stdout)
    return 0


if __name__ == "__main__":
    sys.exit(main())