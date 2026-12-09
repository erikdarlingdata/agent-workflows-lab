"""Runs one test file the way `python <file>` does and counts the cases that passed, for `ci_select.py run` (#572).

    python tools/ci_case_runner.py <count file> <test file> [<argument> ...]

The count file is written when the test file ends, by an exit, a SystemExit (unittest.main() ends in one) or an exception, and
holds {"started": N, "passed": N}. A file that quits through os._exit never reaches the write, and a missing count file fails the
file in `run`, so a summary the file printed itself proves nothing. A case counts as passed when its result gets addSuccess or
addExpectedFailure (or a subtest that passed). A case that only skipped is started and not passed, so a file whose every case
skipped, whatever its setUpClass or subtests did, has passed 0 (its summary can read `Ran 1 ... OK (skipped=3)`).

Only the outermost run is counted. A test that builds its own TestResult to plant a defect and run a case against it (several test
files do) starts its inner cases while an outer case is running, and those are not counted. Python 3.10 or later, standard library
only.
"""

import json
import os
import runpy
import sys
import unittest


def count_cases():
    """Wrap the methods of unittest.TestResult that a run of any result class reaches, and return the dict the wrappers fill. A result
    class that overrides one of them without calling the parent leaves its cases uncounted, which fails the file loudly."""
    counts = {"started": 0, "passed": 0}
    depth = [0]
    base = unittest.TestResult
    start, stop = base.startTest, base.stopTest
    success, expected, subtest = base.addSuccess, base.addExpectedFailure, base.addSubTest

    def startTest(self, test):
        if depth[0] == 0:
            counts["started"] += 1
        depth[0] += 1
        return start(self, test)

    def stopTest(self, test):
        depth[0] -= 1
        return stop(self, test)

    def addSuccess(self, test):
        if depth[0] == 1:
            counts["passed"] += 1
        return success(self, test)

    def addExpectedFailure(self, test, err):
        if depth[0] == 1:
            counts["passed"] += 1
        return expected(self, test, err)

    def addSubTest(self, test, subtest_case, err):
        if err is None and depth[0] == 1:
            counts["passed"] += 1
        return subtest(self, test, subtest_case, err)

    base.startTest, base.stopTest, base.addSuccess = startTest, stopTest, addSuccess
    base.addExpectedFailure, base.addSubTest = addExpectedFailure, addSubTest
    return counts


def main(argv):
    if len(argv) < 3:
        print("usage: ci_case_runner.py <count file> <test file> [<argument> ...]", file=sys.stderr)
        return 2
    count_file, path = argv[1], os.path.abspath(argv[2])
    counts = count_cases()
    # What `python <file>` sets up: the file's folder first on the path, and its own name and arguments.
    sys.path[0] = os.path.dirname(path)
    sys.argv = [path] + argv[3:]
    try:
        runpy.run_path(path, run_name="__main__")
    finally:
        with open(count_file, "w", encoding="utf-8") as handle:
            json.dump(counts, handle)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
