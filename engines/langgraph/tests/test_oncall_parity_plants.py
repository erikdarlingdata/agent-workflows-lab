"""The plants of test_oncall_parity.py, run as a test file so a CI job runs them (#123, from the review of PR 294).

test_oncall_parity.py runs its plants only with --plants or --plant, and CI runs a test file with no argument, so the plants ran in
no job. This file runs all of them: each plant is a defect of workflows/oncall.json or of interpreter.py and morning_check.py that the
case named beside it must catch, and a plant that the case no longer catches is a FAIL line and a nonzero exit.
"""
import sys

import test_oncall_parity as parity

if __name__ == "__main__":
    sys.exit(parity.main(["--plants"]))
