"""#270: a number written in digits outside ASCII in the summary, an evidence value or the fix's why stops the finding.

    python engines/morning-check/tests/test_check_input_non_ascii_digits.py

check_input builds the report from the write-up, and the number check refuses every character outside ASCII that
Unicode classes as a number. Each test runs the real check_input and then the real check.py.
"""
import json
import subprocess
import sys
import unittest

import casebase as cb

sys.path.insert(0, str(cb.MC))
import check_input  # noqa: E402
import mc_common  # noqa: E402

CONFIG = mc_common.load_config()
CHECK = cb.MC.parents[1] / "components" / "number-check" / "check.py"
BASE = cb.MC / "cases" / "check_input" / "builds-data-from-the-slice-and-tool-results.json"
SUMMARY = "There were 2 blocked process reports."


def doc(summary=SUMMARY, value=2, why=None):
    """The base case with one evidence item, and the fix's why when one is given. The data holds 2 and no 99 or 8."""
    out = json.loads(json.dumps(cb.load(BASE)["input"]))
    result = out["investigation"]["result"]
    result["summary"] = summary
    result["evidence"] = [{"tool": "get_blocked_process_reports", "field": "reports_returned", "value": value}]
    if why is not None:
        fix = result.get("proposed_fix") if isinstance(result.get("proposed_fix"), dict) else {}
        result["proposed_fix"] = dict(fix, why=why)
    return out


def number_check(document):
    ready = check_input.run(document, CONFIG)["number_check_input"]
    r = subprocess.run([sys.executable, str(CHECK)], input=json.dumps(ready).encode(), capture_output=True)
    return ready["report"], json.loads(r.stdout)


def refused(out):
    return out["continue"], [entry["number"] for entry in out["unsupported"]]


class NonAsciiDigits(unittest.TestCase):
    def test_the_control_with_ascii_digits_passes(self):
        report, out = number_check(doc(why="The 2 reports point at one blocker."))
        self.assertEqual((out["status"], out["continue"], out["unsupported"]), ("ok", True, []), report)

    def test_full_width_digits_in_the_summary_stop_the_finding(self):
        report, out = number_check(doc(summary=SUMMARY + " Waits \uff19\uff19 ms."))
        self.assertEqual(refused(out), (False, ["U+FF19 U+FF19"]), report)

    def test_arabic_indic_digits_in_an_evidence_value_stop_the_finding(self):
        report, out = number_check(doc(value="\u0669\u0669"))
        self.assertEqual(refused(out), (False, ["U+0669 U+0669"]), report)

    def test_a_roman_numeral_in_the_why_of_the_fix_stops_the_finding(self):
        report, out = number_check(doc(why="The 2 reports point at \u2167 blockers."))
        self.assertEqual(refused(out), (False, ["U+2167"]), report)


if __name__ == "__main__":
    unittest.main()
