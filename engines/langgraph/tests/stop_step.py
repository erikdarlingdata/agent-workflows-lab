"""A planted stop for the workflow parity test: `stop_step.py <word> <contains> <command...>` (#179).

It reads the body on standard input. When the text of the body holds `contains` (`-` matches every body), it answers a stop:
the status word `word`, `continue` false and no output other than a message, exit code 0, and runs no command. Any other
body goes to the command unchanged, and its output and exit code come back unchanged, so a stop planted for one server or one
finding leaves the other items of a loop running, as a real stop in one item does.
"""

import json
import subprocess
import sys

word, contains, command = sys.argv[1], sys.argv[2], sys.argv[3:]
raw = sys.stdin.read()
if contains == "-" or contains in raw:
    print(json.dumps({"status": word, "continue": False, "message": "planted stop"}))
    sys.exit(0)
p = subprocess.run(command, input=raw, capture_output=True, text=True)
sys.stdout.write(p.stdout)
sys.stderr.write(p.stderr)
sys.exit(p.returncode)
