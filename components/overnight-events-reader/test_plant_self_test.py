"""CI check for plant_defects.py: runs its --self-test, which needs no SQL Server (#596).

plant_defects.py is not a test file, so CI never ran it. Two broken versions of it passed CI because of that: one with newlines
inside string literals, so the file did not parse, and one with a plant whose search text had left install.sql, so that plant could
not apply. Both are caught by `python components/overnight-events-reader/plant_defects.py --self-test`, which this file runs as a
test file, so tools/ci_select.py picks it up under the one rule that every change runs every test file.

Python 3.10 or later, standard library only:

    python components/overnight-events-reader/test_plant_self_test.py
"""

import os
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
PLANT_TOOL = os.path.join(HERE, "plant_defects.py")
SELF_TEST_SECONDS = 300


def run_self_test(tool=PLANT_TOOL):
    """(exit code, the output lines) of the tool's --self-test. Output is stdout and stderr in one stream, so the traceback of a
    file that does not parse is part of it. A run that outlasts the limit has code 124 and says so."""
    try:
        proc = subprocess.run([sys.executable, tool, "--self-test"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              timeout=SELF_TEST_SECONDS)
    except subprocess.TimeoutExpired:
        return 124, ["--self-test ran longer than %d seconds" % SELF_TEST_SECONDS]
    text = proc.stdout.decode("utf-8", "replace")
    return proc.returncode, text.splitlines()


def assert_self_test_ok(case, code, lines):
    """Fails `case` unless the self-test ran its checks and said so: no FAIL line, exit 0, at least one PASS line, then the verdict."""
    # The FAIL lines first: each names its check, or the plant whose text is no longer in install.sql.
    failed = [line[:200] for line in lines if line.startswith("FAIL ") or line.startswith("SELF TEST FAILED")]
    # The lines go in the message: assertEqual on two lists cuts a long one to "[N chars]" and the plant number is lost.
    case.assertFalse(failed, "the self-test of plant_defects.py reported failed checks:\n" + "\n".join(failed))
    # No FAIL line and a non-zero exit is a file that did not run: a syntax error, a crash, a timeout. Show its last lines.
    shown = "\n".join(line[:200] for line in lines[-15:])
    case.assertEqual(code, 0, "plant_defects.py --self-test exited %s, last lines:\n%s" % (code, shown))
    # Exit 0 with no verdict line is a self-test that printed nothing, which checks nothing.
    last = [line for line in lines if line.strip()][-1:]
    case.assertEqual(last, ["SELF TEST PASSED"], "the last line of --self-test must be the verdict, last lines:\n" + shown)
    # The verdict alone is not enough: a self-test that quit with exit 0 right after printing it ran no check. Every check prints PASS.
    case.assertTrue(any(line.startswith("PASS ") for line in lines),
                    "plant_defects.py --self-test printed the verdict with no PASS line before it, last lines:\n" + shown)


class PlantSelfTest(unittest.TestCase):
    def test_the_plant_tool_parses_and_its_self_test_passes(self):
        code, lines = run_self_test()
        assert_self_test_ok(self, code, lines)

    def run_stand_in(self, source):
        """Runs a stand-in for plant_defects.py, written to a temp folder, through the same run_self_test."""
        with tempfile.TemporaryDirectory() as folder:
            tool = os.path.join(folder, "stand_in.py")
            with open(tool, "w", encoding="utf-8") as handle:
                handle.write(source)
            return run_self_test(tool)

    def test_a_self_test_that_quits_with_exit_0_after_the_verdict_is_refused(self):
        # The verdict is flushed first: os._exit skips the flush at exit, and a pipe would lose the line.
        code, lines = self.run_stand_in("import os\nprint('SELF TEST PASSED', flush=True)\nos._exit(0)\n")
        self.assertEqual((code, lines), (0, ["SELF TEST PASSED"]))
        with self.assertRaises(AssertionError):
            assert_self_test_ok(self, code, lines)

    def test_a_self_test_with_a_pass_line_then_the_verdict_is_accepted(self):
        code, lines = self.run_stand_in("print('PASS one check')\nprint('SELF TEST PASSED')\n")
        self.assertEqual((code, lines), (0, ["PASS one check", "SELF TEST PASSED"]))
        assert_self_test_ok(self, code, lines)


if __name__ == "__main__":
    unittest.main()
