"""Require real tests in each suite; only the documented v1 assertion may fail."""
import argparse
import os
import sys
import unittest
from pathlib import Path

LEGACY = 'test_intent.Upgrade.test_known_gap_job_captured_under_v1_and_replayed_under_v2'

class Result(unittest.TextTestResult):
    def addExpectedFailure(self, test, err):
        if test.id() != LEGACY or not issubclass(err[0], AssertionError):
            self.addError(test, err)
        else:
            super().addExpectedFailure(test, err)


def cases(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from cases(item)
        else:
            yield item


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('suite', choices=['root', 'dm'])
    dm = parser.parse_args().suite == 'dm'
    base = Path(__file__).resolve().parent
    os.chdir(base / 'dm' if dm else base)
    sys.path[0] = str(Path.cwd())
    suite = unittest.defaultTestLoader.discover('.')
    names = {case.__class__.__module__ for case in cases(suite)}
    missing = sorted(p.name for p in Path.cwd().glob('test*.py') if p.stem not in names)
    if missing:
        print('No tests discovered in:', missing, file=sys.stderr)
        return 1
    result = unittest.TextTestRunner(resultclass=Result, verbosity=0).run(suite)
    expected = [case.id() for case, _ in result.expectedFailures]
    if expected != ([LEGACY] if dm else []):
        print('Unexpected legacy failure inventory:', expected, file=sys.stderr)
        return 1
    return int(not result.wasSuccessful() or not result.testsRun or bool(result.skipped))

if __name__ == '__main__':
    sys.exit(main())
