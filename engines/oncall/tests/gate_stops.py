"""morning-check-lite-to-gate that stops (test code, #148 part 8a).

It stands in for the step and answers as the step does for an input it refuses: status precondition, continue false, with a message
and no gate_input. The real step stops only on an input that the on-call window step never makes (a window end after as_of, logs that
are no list of records), so the case to-gate-stops of flow_driver.py uses this stand-in. The run must end at the step with no
report, because the file's entry to_gate has on_false end.
"""
import json
import sys

sys.stdin.read()
sys.stdout.write(json.dumps({"status": "precondition", "continue": False, "messages": ["logs must be a list of {row, log} records"]}) + "\n")
