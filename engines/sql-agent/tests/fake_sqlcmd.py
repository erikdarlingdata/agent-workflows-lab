"""A stand-in for sqlcmd, for test_run_alarm.py.

It reads its script from the file named in FAKE_SQLCMD_SCENARIO: for each workflow, the text to
print, the exit code, and how long to wait first. It writes each call to the calls file and one
line to the events file, so a test can see what was asked and in which order.

It also does what the real sqlcmd does when it is not told otherwise: without `-y 0` it cuts a
result at 256 characters, and without `-f 65001` it writes in the code page of a
console (cp850 here), so a letter outside ASCII is not UTF-8. It prints a header line first unless the call has
`-y 0` or `-h -1`. A call also records whether SQLCMDPASSWORD was set, and the names of the SQLCMD variables in its
environment.

What the fake refuses, each with exit code 1, a message on standard error and nothing on standard output:
- `-h` with `-y 0`, in either order, with any `-h` value, and in the joined forms `-h-1` and `-y0`. Also `-y 0` with the
  environment variable SQLCMDHEADERS set, which sqlcmd reads as `-h`.
- `-W` with `-y`, in both forms of `-y` and with any `-y` value, not only `-y 0`.
These come from runs of the sqlcmd utility that ships with the ODBC Driver 17 package (file version 15.0.4298.1, which prints the
messages below), where each joined form was taken like the two-argument form and each refusal came before any connection. The
-h message of the ODBC sqlcmd 17.11 and 18.7 is the same, and the 17.11 message for -W reads "The W and the y options are mutually
exclusive." The header rule (no header line for `-h -1` alone) is from runs of 17.11 and 18.7.

The -W refusal with any -y value (`-y 5`, `-y5`, `-Y 5`, `-Y5` and `-y 0`) was run on sqlcmd 18.7 and on 17.11 (exit 1 before any connection
on both). On both, `-y N` sets the width of the header line, the dash line and the value to N (`-y 5` prints `resul`, `-----` and `aaaaa`),
which is why the fake refuses it.

The fake also refuses `-y` with a value other than 0 and no `-W`, with exit code 2 and a message that says so. No run of sqlcmd stands
behind this one: the fake does not model such a call, so a call that passes one fails its test and is never tested against output that
the tool does not give.

What it does not model: `-Y` (the refusal message names it, but the fake reads only `-y`, so `-Y` is ignored), and the value of
SQLCMDHEADERS (the fake takes the variable as `-h` when it exists, with any value, even an empty one or `0`). run_alarm.py removes
the variable before it starts sqlcmd, so no call reads the value.
"""
import json
import os
import re
import sys
import time


def option_value(args, letter):
    """The value of an option that takes one, in the two-argument form (`-y 0`) or the joined form (`-y0`). None if it is not there."""
    for at, arg in enumerate(args):
        if arg == "-" + letter:
            return args[at + 1] if at + 1 < len(args) else ""
        if arg.startswith("-" + letter) and len(arg) > 2:
            return arg[2:]
    return None


def main(args):
    with open(os.environ["FAKE_SQLCMD_SCENARIO"], encoding="utf-8") as handle:
        scenario = json.load(handle)
    query = args[args.index("-Q") + 1]
    name = re.search(r"@workflow_name = N'((?:[^']|'')*)'", query).group(1).replace("''", "'")
    window = re.search(r"@window_start = '([^']*)', @window_end = '([^']*)'", query)
    with open(scenario["calls"], "a", encoding="utf-8") as handle:
        handle.write(json.dumps({"workflow": name, "start": window.group(1), "end": window.group(2), "args": args, "password_seen": bool(os.environ.get("SQLCMDPASSWORD")),
                                 "sqlcmd_variables": sorted(name.upper() for name in os.environ if name.upper().startswith("SQLCMD"))}) + "\n")
    with open(scenario["events"], "a", encoding="utf-8") as handle:
        handle.write("sqlcmd\n")
    y = option_value(args, "y")
    h = option_value(args, "h")
    unlimited = y == "0"
    if unlimited and (h is not None or "SQLCMDHEADERS" in os.environ):
        sys.stderr.write("Sqlcmd: The -h and the -y 0 options are mutually exclusive.\n")
        return 1
    if y is not None and "-W" in args:
        sys.stderr.write("Sqlcmd: The -W and the -y/-Y options are mutually exclusive.\n")
        return 1
    if y not in (None, "0"):
        sys.stderr.write("Sqlcmd fake: -y with a value other than 0 is not modeled by the fake.\n")
        return 2
    entry = scenario["workflows"][name]
    if entry.get("sleep"):
        time.sleep(entry["sleep"])
    text = json.dumps(entry["result"], ensure_ascii=False) if "result" in entry else entry["text"]
    if not unlimited:
        text = text[:256]
        if h != "-1":
            text = "result\n------\n" + text
    utf8 = "-f" in args and args[args.index("-f") + 1] == "65001"
    sys.stdout.buffer.write((text + "\n").encode("utf-8" if utf8 else "cp850", errors="replace"))
    sys.stdout.buffer.flush()
    return entry.get("exit", 0)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
