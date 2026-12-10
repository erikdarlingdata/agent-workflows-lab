"""A log read that stops with no collection_log (test code, #210).

    python engines/oncall/tests/read_gives.py line | none

It stands in for morning-check-read-collection-log and answers with an error and continue false, so the answer of the runner has
no collection_log:

* line: the output carries a message, so the answer has a stop line (the messages of the output).
* none: the output carries no message, and the step wrote nothing to stderr and gave no error, so the answer has no line that
  says why.

The flow must write the text of a failed log read (#192) for the collector, with the stop line or with the text for no line.
"""
import json
import sys

MODES = ("line", "none")
mode = sys.argv[1] if sys.argv[1:] else ""
if mode not in MODES:
    sys.exit("usage: python engines/oncall/tests/read_gives.py " + " | ".join(MODES))
out = {"status": "error", "continue": False}
if mode == "line":
    out["messages"] = ["the log tool refused the read (test)"]
sys.stdout.write(json.dumps(out) + "\n")
