"""Test of ledger_step.py: the planted defects, part 3 of 3. One of the files of the ledger step test (#343), which share test_ledger_step.py.

    python engines/morning-check/tests/test_ledger_step_plants_3.py

The checks and the table of defects are in test_ledger_step.py. Each defect replaces one rule of ledger_step.py and must
fail the check it names.
"""
import unittest

from test_ledger_step import check_planted_defects, defects_of_part


class PlantedDefectsPart3(unittest.TestCase):
    def test_each_planted_defect_fails_the_check_it_names(self):
        check_planted_defects(self, defects_of_part(__file__))


if __name__ == "__main__":
    unittest.main()
