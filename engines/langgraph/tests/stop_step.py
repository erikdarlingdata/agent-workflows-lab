"""A planted stop for the workflow parity test: `stop_step.py <word> <contains> <command...>` (#179).

It reads the body on standard input. When the text of the body holds `contains` (`-` matches every body), it answers a stop:
the status word `word`, `continue` false and no output other than a message, exit code 0, and runs no command. Any other
body goes to the command unchanged, and its output and exit code come back unchanged, so a stop planted for one server or one
finding leaves the other items of a loop running, as a real stop in one item does. A `contains` of the form
`"server": "<name>"` matches a body whose own top-level `server` is that name (a body with no top-level `server`: by its text),
so the stop is that server's alone where every server's body also carries the run-level logs of all servers (the
interpreter's to_gate, PR 201's difference 5).
"""

import json
import re
import subprocess
import sys

word, contains, command = sys.argv[1], sys.argv[2], sys.argv[3:]
raw = sys.stdin.read()


def planted():
    if contains == "-":
        return True
    server = re.fullmatch(r'"server": "([^"]+)"', contains)
    if server:
        try:
            body = json.loads(raw)
        except ValueError:
            body = None
        if isinstance(body, dict) and isinstance(body.get("server"), str):
            return body["server"] == server.group(1)
    return contains in raw


if planted():
    print(json.dumps({"status": word, "continue": False, "message": "planted stop"}))
    sys.exit(0)
p = subprocess.run(command, input=raw, capture_output=True, text=True)
sys.stdout.write(p.stdout)
sys.stderr.write(p.stderr)
sys.exit(p.returncode)
