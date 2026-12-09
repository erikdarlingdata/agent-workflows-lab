"""Runs a real component for the offline test and records the call: `record_step.py <step name> <command...>`.

It passes standard input to the command unchanged, appends {"step", "body", "real", "exit", "answer"} to
$STUB_DIR/calls.jsonl (call_log.py), and hands the command's output and exit code back to the runner. It changes nothing
in between.
"""

import json
import subprocess
import sys

import call_log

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
# call_log.append: the line goes in under the call log's lock, as two steps can end at once (#719).
call_log.append({"step": name, "body": body, "real": True, "exit": p.returncode, "answer": answer})
sys.stdout.write(p.stdout)
sys.stderr.write(p.stderr)
sys.exit(p.returncode)
