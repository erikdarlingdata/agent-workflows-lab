"""A stand-in for sqlcmd that behaves like the run ledger, for the tests of ledger_step.py. Not a copy of the ledger: it keeps
the runs and the claims in a JSON file and answers the four procedures with the result rows of install.sql.

The folder is in FAKE_SQLCMD_DIR. It holds state.json (the runs and the claims) and calls.jsonl (one line for each call: the
arguments after the program name, the SQLCMDPASSWORD the child saw, and what the call asked for). FAKE_SQLCMD_FAIL is a JSON
object {procedure: mode} that makes that procedure fail:
    error      exit code 1 with an error text, as -b gives for an error of the procedure
    timeout    sleeps for 5 seconds
    garbage    exit code 0 and text with no result row
    decision:X answers with the decision X
"""
import json
import os
import re
import sys
import time
from pathlib import Path

folder = Path(os.environ["FAKE_SQLCMD_DIR"])
state_file = folder / "state.json"
state = json.loads(state_file.read_text()) if state_file.exists() else {"runs": {}, "claims": {}}
args = sys.argv[1:]
tsql = args[args.index("-Q") + 1] if "-Q" in args else ""
procedure = (re.search(r"run_ledger_(\w+)", tsql) or [None, "none"])[1]


def param(name):
    m = re.search(rf"@{name} = N?'([^']*)'", tsql)
    return m.group(1) if m else None


def number(name):
    m = re.search(rf"@{name} = (\d+)", tsql)
    return int(m.group(1)) if m else None


with (folder / "calls.jsonl").open("a") as log:
    log.write(json.dumps({"args": args, "password_seen": os.environ.get("SQLCMDPASSWORD"), "procedure": procedure,
                          "run_key": param("run_key"), "effect_key": param("effect_key"), "attempt": number("attempt"),
                          "step_status": param("step_status"), "run_status": param("run_status"),
                          "scheduled_for": param("scheduled_for"), "tsql": tsql}) + "\n")

mode = json.loads(os.environ.get("FAKE_SQLCMD_FAIL", "{}")).get(procedure)
if mode == "error":
    print("Msg 50033, Level 16, State 1, Server test, Line 1")
    print("The ledger refused this call.")
    sys.exit(1)
if mode == "timeout":
    time.sleep(5)
if mode == "garbage":
    print("nothing that looks like a result")
    sys.exit(0)


def row(*fields):
    # sqlcmd pads each column to its width, and the tests must not depend on that
    print("~".join(str(f).ljust(24) for f in ("ok", *fields)))
    sys.exit(0)


forced = mode.split(":", 1)[1] if mode and mode.startswith("decision:") else None
if procedure == "start_run":
    key = param("run_key")
    before = state["runs"].get(key)
    decision = forced or {None: "started", "running": "resumed", "failed": "restarted", "incomplete": "restarted", "succeeded": "already_succeeded"}[before]
    state["runs"].setdefault(key, "running")
    if before in ("failed", "incomplete"):
        state["runs"][key] = "running"
    state_file.write_text(json.dumps(state))
    row(decision, key, "morning-check", param("scheduled_for") or "NULL", "2026-12-05 07:00:01.000 +00:00",
        state["runs"][key], 1, "manual" if param("scheduled_for") is None else "schedule")
if procedure == "finish_run":
    key = param("run_key")
    state["runs"][key] = param("run_status")
    state_file.write_text(json.dumps(state))
    row(1, key, state["runs"][key], "2026-12-05 07:05:00.000 +00:00")
if procedure == "begin_step":
    effect = param("effect_key")
    claim = state["claims"].get(effect)
    if forced:
        decision, attempts = forced, (claim or {}).get("attempts", 1)
    elif claim is None or claim["status"] == "failed":
        attempts = (claim or {}).get("attempts", 0) + 1
        state["claims"][effect] = {"status": "started", "run_key": param("run_key"), "attempts": attempts}
        decision = "go"
    else:
        decision, attempts = {"finished": "already_done", "started": "in_progress"}[claim["status"]], claim["attempts"]
    state_file.write_text(json.dumps(state))
    holder = state["claims"].get(effect, {}).get("run_key", "NULL")
    row(decision, effect, holder, "write-report", "2026-12-05 07:00:02.000 +00:00", "NULL", attempts)
if procedure == "finish_step":
    effect = param("effect_key")
    claim = state["claims"].get(effect)
    if claim is None or claim["attempts"] != number("attempt"):
        print("Msg 50041, Level 16, State 1, Server test, Line 1")
        print("This attempt does not hold the claim.")
        sys.exit(1)
    claim["status"] = param("step_status")
    state_file.write_text(json.dumps(state))
    row(1, effect, claim["status"], "2026-12-05 07:00:03.000 +00:00")
print("Msg 50000: unknown procedure")
sys.exit(1)
