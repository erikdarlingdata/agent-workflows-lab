"""Reads Lite's list_servers answer for the morning check, and gives the server list and the flat rows of a workflow file (#168, part 2a of #148).

    python engines/morning-check/list_servers.py < input.json

Input (JSON object):
    list        the answer of Lite's list_servers: the JSON object, a string that holds it, or the text block that an MCP
                client step hands over, as every step of this folder reads a Lite answer
    collectors  optional list of the collector names of the run window (window.output.expected_collectors). The default is
                expected_collectors of config.json.

Output: status, continue, servers, rows, messages.
    ok            servers is Lite's list in Lite's order, one {server, display_name} for each row (display_name is null when
                  Lite gave none or gave something that is not text). rows is flat, one {server, display_name, collector}
                  for each server and each collector, server by server: a workflow file loops over it once, with no loop
                  inside a loop (GW15 on #148). continue is true.
    empty         Lite listed no server (an empty list, or Lite's own empty). servers and rows are empty, continue is false.
    the word of Lite's answer (unavailable, not_collected, precondition or error)
                  servers and rows are empty, continue is false, and the message says what Lite answered. Lite's refusals
                  (invalid, refused), an answer that is not JSON, an answer with no servers list and a status that no
                  one documents are `error`.
    error         also when a row is not an object or names no server (no text with a character that is not white space),
                  as the Windmill flow reads such a list. No server is read then, so no server is skipped without a word.
    precondition  the input is not valid (no list, or collectors that are not a list of names). servers and rows are empty.

The reading of the answer is mc_common.classify, which build_findings reads Lite's answers with, so Lite's token is hidden in
Lite's text in the messages (#457) and the text is cut after its escapes. The same three wirings read the list today: the
LangGraph read_servers, the n8n nodes "Servers listed?", "Servers" and "Server rows", and the Windmill modules
"servers_listed" and "server_rows". Their server lists equal this one on a list of well formed rows (the parity rows of
engines/morning-check/tests/test_list_servers.py, on the nights of engines/lite-replay for n8n and Windmill, and on
lab-night-1 for LangGraph, whose test reads that night only).
"""
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "step-runner" / "agents"))
import mc_common as mc  # noqa: E402
import lite_to_gate  # noqa: E402

NO_SERVERS = "Lite listed no servers"
BAD_ROW = "list_servers gave a row that names no server, so no server was read"


def stop(status, messages):
    return {"status": status, "continue": False, "servers": [], "rows": [], "messages": messages}


def run(doc, config, token_reader=None):
    """token_reader takes no argument and gives Lite's token, or raises. The command line passes lite_to_gate.runner_token.
    Without one, no token is hidden, as for a test that calls run."""
    if "list" not in doc:
        return stop("precondition", ["list is required"])
    collectors = doc.get("collectors", config["expected_collectors"])
    if not isinstance(collectors, list) or not collectors or not all(isinstance(c, str) and c for c in collectors):
        return stop("precondition", ["collectors must be a list of names"])

    token, token_messages = mc.lite_token(token_reader)
    word, payload = mc.classify(doc["list"], "servers", limit=200, token=token)
    if word == "empty":
        return stop("empty", [NO_SERVERS] + token_messages)
    if word != "data":
        status = word if word in mc.WORST_FIRST else "error"
        return stop(status, [f"list_servers answered {word}: {payload}"] + token_messages)

    servers = []
    for row in payload["servers"]:
        name = row.get("server_name") if isinstance(row, dict) else None
        if not isinstance(name, str) or not name.strip():
            return stop("error", [BAD_ROW] + token_messages)
        display = row.get("display_name")
        servers.append({"server": name, "display_name": display if isinstance(display, str) else None})
    rows = [{**s, "collector": c} for s in servers for c in collectors]
    return {"status": "ok", "continue": True, "servers": servers, "rows": rows, "messages": token_messages}


if __name__ == "__main__":
    sys.exit(mc.main(lambda doc, config: run(doc, config, token_reader=lite_to_gate.runner_token)))
