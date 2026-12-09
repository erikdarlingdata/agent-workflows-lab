"""Runs a real component for the offline test and records the call: `record_step.py <step name> <command...>`.

It passes standard input to the command unchanged, appends {"step", "body", "real", "exit", "answer", "status", "continue"}
to $STUB_DIR/calls.jsonl (call_log.py), and hands the command's output and exit code back to the runner. It changes nothing
in between. `answer` is the step's own output. `status` and `continue` are the two words that the runner puts on the top
level of its answer for that output and exit code (GW10 of #148, #179): they come from the runner's own rule, `top_level` of
engines/step-runner/step_runner.py, so a row of the file is the runner's envelope and not only the step's output. Readers
that take `step`, `body`, `real`, `exit` and `answer` see no change.
"""

import json
import subprocess
import sys
from pathlib import Path

import call_log

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "step-runner"))
from step_runner import top_level  # noqa: E402

name, command = sys.argv[1], sys.argv[2:]
raw = sys.stdin.read()
p = subprocess.run(command, input=raw, capture_output=True, text=True)
try:
    answer = json.loads(p.stdout)
except ValueError:
    answer = None
try:
    body = json.loads(raw or "null")
except ValueError:
    body = None
status, goes_on, _ = top_level(p.returncode, answer)
# call_log.append: the line goes in under the call log's lock, as two steps can end at once (#719).
call_log.append({"step": name, "body": body, "real": True, "exit": p.returncode, "answer": answer, "status": status,
                 "continue": goes_on})
sys.stdout.write(p.stdout)
sys.stderr.write(p.stderr)
sys.exit(p.returncode)
