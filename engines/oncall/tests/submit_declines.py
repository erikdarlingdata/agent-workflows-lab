"""oncall_submit that stops before it sends anything (test code, #193).

    python engines/oncall/tests/submit_declines.py not_served | bad_input

The two ends after which the flow driver frees the effect key, because the report surely did not go (FREED_AFTER in flow_driver.py):

* not_served: Lite does not serve submit_investigation_report. The step asks tools/list, finds the tool missing and makes no call, so
  its answer is submit_not_served.
* bad_input: the step finds a problem with its input and makes no call, so its answer is bad_input.

Both are the answers of the real step, reached by one change at the point where it decides: nothing else of the step is replaced.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import with_report_dir  # noqa: E402

oc = with_report_dir.oc
MODES = ("not_served", "bad_input")
mode = sys.argv[1] if sys.argv[1:] else ""
if mode not in MODES:
    sys.exit("usage: python engines/oncall/tests/submit_declines.py " + " | ".join(MODES))
del sys.argv[1:]  # the step reads its own command line, and the mode is not an input file
if mode == "not_served":
    oc.ask = lambda name, arguments, call, list_tools, token: ("not_served", None)
else:
    oc.check_fields = lambda doc, required, optional=(): "the submit step was given input that is not valid (test)"
with_report_dir.run_step("oncall_submit")
