"""The plants of test_change_review_file.py, run as a test file so a CI job runs them (#123, from the review of PR 294).

test_change_review_file.py runs its plants only with --plants or --plant, and CI runs a test file with no argument, so the plants ran in
no job. This file runs all of them: each plant is a text change of workflows/change-review.json that the case named beside it must
catch, and a plant that the case no longer catches is a FAIL line and a nonzero exit.
"""
import sys

import test_change_review_file as review

if __name__ == "__main__":
    sys.exit(review.main(["--plants"]))
