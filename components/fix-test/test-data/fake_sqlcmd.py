"""A stand-in for sqlcmd, for the offline tests of fix-test.

The test puts a `sqlcmd` shim that runs this file first on PATH. Each call does what the next
entry of the scenario file says, and appends what it was given to the log file: the arguments,
the batch that -i named, SQLCMDPASSWORD, and the names of every SQLCMD* variable it saw.

    FAKE_SCENARIO  a JSON list of {"stdout": text, "stderr": text, "exit": number, "sleep": seconds, "echo_password": bool,
                   "output_first": bool, "marker": path}. With output_first the call prints its stdout, flushes it, and only then
                   sleeps, like a sqlcmd that is killed after it printed the check row. With marker it also writes that file
                   once the flush is done, so a test can wait for the row instead of guessing how long a process takes to start.
                   The sqlcmd of the ODBC tools ends a batch at its -t limit with exit 0 and "Timeout expired" on stderr, which a
                   scenario gives with "exit": 0 and "stderr": "Timeout expired", after the stdout it wants.
                   The stdout of the call that prints the check row has its cells cut at 256 characters, as sqlcmd cuts a (max) value
                   (sqlcmd_width.py, #93 N4).
    FAKE_LOG       the file that records each call, one JSON object a line
"""
import json
import os
import sys
import time

import sqlcmd_width

log_path = os.environ["FAKE_LOG"]
with open(os.environ["FAKE_SCENARIO"], encoding="utf-8") as f:
    scenario = json.load(f)
calls = 0
if os.path.exists(log_path):
    with open(log_path, encoding="utf-8") as f:
        calls = sum(1 for _ in f)
args = sys.argv[1:]
batch = None
if "-i" in args:
    with open(args[args.index("-i") + 1], encoding="ascii") as f:
        batch = f.read()
with open(log_path, "a", encoding="utf-8") as f:
    f.write(json.dumps({"args": args, "batch": batch, "password": os.environ.get("SQLCMDPASSWORD"),
                        "sqlcmd_variables": sorted(k for k in os.environ if k.upper().startswith("SQLCMD"))}) + "\n")
step = scenario[min(calls, len(scenario) - 1)]
if step.get("output_first"):
    sys.stdout.buffer.write(sqlcmd_width.cut_check_row(batch, step.get("stdout", "")).encode("utf-8"))
    sys.stdout.buffer.flush()
    if step.get("marker"):
        with open(step["marker"], "w", encoding="ascii") as marker:
            marker.write("flushed")
time.sleep(step.get("sleep", 0))
if not step.get("output_first"):
    sys.stdout.buffer.write(sqlcmd_width.cut_check_row(batch, step.get("stdout", "")).encode("utf-8"))
err = step.get("stderr", "")
if step.get("echo_password"):
    err += " password was " + os.environ.get("SQLCMDPASSWORD", "")
sys.stderr.buffer.write(err.encode("utf-8"))
sys.exit(step.get("exit", 0))
