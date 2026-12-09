"""A stand-in for alarm.py, for test_run_alarm.py.

It copies the input file to the path in FAKE_ALARM_SCENARIO's copy_to, then waits, writes the
given text to standard output and standard error, and exits with the given code. When the scenario has environment_to, it also writes
the names of the SQLCMD variables in its environment there (in upper case, sorted), so a test can see what the step passed on.
"""
import json
import os
import shutil
import sys
import time


def main(args):
    with open(os.environ["FAKE_ALARM_SCENARIO"], encoding="utf-8") as handle:
        scenario = json.load(handle)
    shutil.copyfile(args[0], scenario["copy_to"])
    if scenario.get("environment_to"):
        with open(scenario["environment_to"], "w", encoding="utf-8") as handle:
            json.dump(sorted(name.upper() for name in os.environ if name.upper().startswith("SQLCMD")), handle)
    if scenario.get("sleep"):
        time.sleep(scenario["sleep"])
    sys.stdout.write(scenario.get("stdout", ""))
    sys.stderr.write(scenario.get("stderr", ""))
    return scenario.get("exit", 0)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
