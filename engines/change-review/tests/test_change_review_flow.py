"""Test of the reference flow of the change review (#147 sections 2 and 6, #191, #193): flow_driver.py runs the real steps through the
step runner's run_step against a fresh replay of lab-change-1 and a recording ledger stub, and the rows it makes are the shared fixture
parity.json.

    python -B engines/change-review/tests/test_change_review_flow.py
"""
import json
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import flow_driver as d  # noqa: E402


def names(row):
    return [c["step"] for c in row["calls"]]


def ledger_calls(row):
    return [c["call"]["call"] for c in row["ledger"]]


class TheFirstCase(unittest.TestCase):
    def test_a_ready_change_is_noted_and_the_run_succeeds(self):
        row = d.play(d.CASES[0])
        self.assertEqual((row["outcome"], row["run_status"]), ("noted", "succeeded"))
        self.assertEqual(ledger_calls(row), ["start_run", "begin_step", "finish_step", "finish_run"])


if __name__ == "__main__":
    unittest.main()
