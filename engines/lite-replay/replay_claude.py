"""A recorded Claude CLI: a stand-in for `claude -p` that answers the two model steps of the morning check from the answers
written for one night, so a seat with no model sign-in can run the whole check. Test data only.

    "claude_command": ["<the full path of Python>", "<the full path of>/engines/lite-replay/replay_claude.py"],
    "model": "replay"                                                                  (in the runner's config.json)

Give the full path of Python too: claude_cli.py starts the command as it is and does not map `python` to the runner's Python
(the runner maps it only in the commands of steps.json), so a box with `python3` and no `python` gets the error "the CLI did
not start: FileNotFoundError". The `model` key is the name that the runner records for the step, so its output says `replay`
and does not read as a run of a model. The stand-in ends in an error result, and answers nothing, unless `--model` is `replay`,
so a config that sets `claude_command` to it and leaves `model` at the committed default fails at once and does not log a
replayed answer as a run of that model at cost 0.

The step runner (engines/step-runner/agents/claude_cli.py) starts it in place of the CLI, with the arguments it gives the
CLI, the prompt on stdin and the Lite token in LITE_MCP_TOKEN. It prints the stream-json events that parse_stream and
read_stream of claude_cli.py read: an init event, then for each recorded Lite call an assistant event with the tool_use
block and a user event with its tool_result, then the answer through the StructuredOutput call, then the result event.

It finds the answer by the component (the folder of --system-prompt-file) and the finding id of the input:
nights/<night>/model/<component>/<finding id>.json, with the night from LITE_REPLAY_NIGHT (default lab-night-1):

    {"tool_calls": [{"tool": "get_blocking_stats", "arguments": {"server_name": "lab-b", ...}}, ...],
     "answer": {...what the step's schema.json asks for...},
     "original_sql": "..."}        (query-variants only: the text the variants were written for)

Each listed call is made for real, through the url of --mcp-config with the token of the environment, and its text goes
into the stream as the CLI would put it. So the checks of the steps (the schema, the echo of the finding, the count of
calls, tool_data, then the number check) run on the answer against real tool data. The tool_calls list is the calls the
answer rests on. The answer is never changed here.

A finding with no answer, a recorded call that is not on the allow list, a recorded call that Lite answers with isError or
does not answer, and a query-variants input whose original_sql is not the text the answer was written for each end in an
error result that names the component and the finding, with exit code 1. Never an empty or a made-up answer. The result event
of such an end is written as the real CLI writes an `error_*` result: the reason is in `errors`, a list of strings, and there
is no `result` key.

Python 3.10 or later, standard library only.
"""
import argparse
import http.client
import json
import os
import re
import sys
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
NIGHTS = HERE / "nights"
NIGHT_ENV = "LITE_REPLAY_NIGHT"
TOKEN_ENV = "LITE_MCP_TOKEN"
DEFAULT_NIGHT = "lab-night-1"
ANSWER_TOOL = "StructuredOutput"  # the CLI answers a --json-schema run through a call of this tool
SAFE_NAME = re.compile(r"[A-Za-z0-9_.-]+")  # a component or finding id that is a file name, never a path
SESSION = "replay-session"
CALL_TIMEOUT_SECONDS = 60
# An error of Lite that nests more levels than this is not shown (#677). hide_in_value recurses, and Python 3.10 and 3.11 run out of
# stack at about 500 levels of it. Lite's own errors nest 3 levels at most.
ERROR_DEPTH = 50


class FollowNoRedirect(urllib.request.HTTPRedirectHandler):
    """Follows no redirect. urllib's own handler follows a 301, a 302 or a 303 as a GET with the same headers, so it would send
    the token to the new address, which can be another host. With no new request, urllib raises the answer as an HTTPError."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


# The one opener of the call that carries the token (#635, as #485 for lite_call.py). The empty ProxyHandler keeps the token off
# any proxy that the environment names. A redirect is an HTTPError, which run turns into "the call did not get an answer".
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), FollowNoRedirect)


def plain_name(text):
    """True for a night, a component or a finding id that is one plain file name. `.` and `..` match SAFE_NAME and are the
    folder itself and its parent, so they are not names (#229)."""
    return SAFE_NAME.fullmatch(text) is not None and text not in (".", "..")


class Refused(Exception):
    """Ends the run in an error result. The text names the component and the finding, and holds no token."""


def parser():
    """Every argument that build_command of claude_cli.py gives the CLI. A new one there is refused here, so the stand-in
    cannot drift from the runner without a test saying so."""
    p = argparse.ArgumentParser(prog="replay_claude.py", allow_abbrev=False, description="A recorded claude -p. Test data only.")
    p.add_argument("-p", dest="print_mode", action="store_true", required=True)
    p.add_argument("--output-format", choices=["stream-json"], required=True)
    for flag in ("--verbose", "--no-session-persistence", "--strict-mcp-config", "--disable-slash-commands"):
        p.add_argument(flag, action="store_true")
    for flag in ("--model", "--json-schema", "--max-budget-usd", "--permission-prompts", "--tools", "--setting-sources",
                 "--settings", "--allowedTools", "--disallowedTools", "--max-turns"):
        p.add_argument(flag)
    p.add_argument("--mcp-config", required=True)
    p.add_argument("--system-prompt-file", required=True)
    return p


def emit(out, event):
    out.write(json.dumps(event) + "\n")
    out.flush()


def input_doc(prompt):
    """The JSON document in the prompt: the intro of the step, then the input. The intro holds no brace."""
    start = prompt.find("{")
    if start < 0:
        raise Refused("the prompt holds no JSON input")
    try:
        doc, _ = json.JSONDecoder().raw_decode(prompt[start:])
    except ValueError:
        raise Refused("the JSON input of the prompt cannot be read") from None
    if not isinstance(doc, dict):
        raise Refused("the JSON input of the prompt is not an object")
    return doc


def finding_id_of(doc):
    """The id of the finding: finding.id of an investigation input, finding_id of a query-variants input."""
    finding = doc.get("finding")
    found = finding.get("id") if isinstance(finding, dict) else doc.get("finding_id")
    if not isinstance(found, str) or not found:
        raise Refused("the input holds no finding id")
    return found


def load_answer(night, component, finding_id):
    """The recorded answer for this component and finding. Raises Refused for no file, or a file the replay cannot use."""
    where = f"{component} for finding {finding_id} in night {night}"
    if not (plain_name(night) and plain_name(component) and plain_name(finding_id)):
        raise Refused(f"no recorded answer of {where}")
    path = NIGHTS / night / "model" / component / f"{finding_id}.json"
    if not path.is_file():
        raise Refused(f"no recorded answer of {where}")
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise Refused(f"the recorded answer of {where} cannot be read as JSON") from None
    calls = doc.get("tool_calls") if isinstance(doc, dict) else None
    if (not isinstance(doc, dict) or not isinstance(doc.get("answer"), dict) or not isinstance(calls, list)
            or not all(isinstance(c, dict) and isinstance(c.get("tool"), str) and isinstance(c.get("arguments"), dict)
                       for c in calls)):
        raise Refused(f"the recorded answer of {where} must be an object with a tool_calls list "
                      "of {tool, arguments} and an answer object")
    return doc


def lite_server(mcp_config):
    """(the name, the url) of the one MCP server of --mcp-config, or (None, None) when it names none."""
    try:
        servers = json.loads(mcp_config).get("mcpServers")
    except (ValueError, AttributeError):
        servers = None
    for name, server in (servers.items() if isinstance(servers, dict) else []):
        if isinstance(server, dict) and isinstance(server.get("url"), str):
            return name, server["url"]
    return None, None


def hide_token(text, token):
    """The text with the token written as [hidden] in any letter case, as the first rule of lite_text() in
    engines/step-runner/agents/claude_cli.py does (a copy, because this stand-in imports nothing from the runner). A Lite that
    echoes the Authorization header in an error must not put the token in the tool result or the reason (#635). The token is
    one plain header value, so it has no white space or hidden character that the runner's token_regex() also handles."""
    if not token:
        return text
    return re.sub(re.escape(token), "[hidden]", text, flags=re.IGNORECASE)


def hide_in_value(value, token):
    """The JSON value with the token hidden in every string of it, the keys too. json.dumps writes a letter that only a case-insensitive
    match folds to a token letter (U+017F for s, U+212A for K) as a backslash-u escape, so the hide must run on these decoded strings before the
    JSON step, and not only on the JSON text after it (#660). Two keys that are equal after the hide become one key of the result, so an
    error with the keys `<token>`, `<TOKEN>` and `[hidden]` gives one entry, and the reason can lose values. No part of the token is
    left in what remains (#677)."""
    if isinstance(value, str):
        return hide_token(value, token)
    if isinstance(value, list):
        return [hide_in_value(v, token) for v in value]
    if isinstance(value, dict):
        return {hide_token(k, token): hide_in_value(v, token) for k, v in value.items()}
    return value


def nested_deeper_than(value, limit):
    """True when the lists and dicts in the JSON value nest more than `limit` levels deep, as claude_cli.nested_deeper_than counts: only a
    list or a dict is a level, so a string inside `limit` lists is `limit` levels and is shown. It goes level by level and never
    recurses, so a value of any depth gets its answer (#677)."""
    level = [value] if isinstance(value, (dict, list)) else []
    for _ in range(limit):
        children = [c for item in level for c in (item.values() if isinstance(item, dict) else item)]
        level = [c for c in children if isinstance(c, (dict, list))]
        if not level:
            return False
    return True


def call_lite(url, token, tool, arguments):
    """One tools/call of the recorded Lite. Returns (text, is_error). A JSON-RPC error is an error result with its text. The token
    is hidden in every text that this returns from Lite."""
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                       "params": {"name": tool, "arguments": arguments}}).encode("utf-8")
    headers = {"Authorization": "Bearer " + token, "Content-Type": "application/json",
               "Accept": "application/json, text/event-stream"}
    with OPENER.open(urllib.request.Request(url, body, headers), timeout=CALL_TIMEOUT_SECONDS) as r:
        reply = json.loads(r.read().decode("utf-8"))
    # A reply that is JSON but not an object (a list, a number, a string, null) has no "error" or "result" to read (#652).
    if not isinstance(reply, dict):
        return "the answer is not a JSON-RPC object", True
    if "error" in reply:
        # An error nested past ERROR_DEPTH is refused before hide_in_value recurses into it. Lite did answer, so the reason says it
        # refused the call, and not that the call got no answer from a RecursionError (#677). The text holds no part of the error.
        if nested_deeper_than(reply["error"], ERROR_DEPTH):
            return f"Lite refused the call: the error nests more than {ERROR_DEPTH} levels, so it is not shown", True
        # The token is hidden on the decoded strings, then on the JSON text, and both before the cut, so the cut cannot leave a part
        # of it (#635, #660). The JSON text hide reaches what the first one cannot: a token that Lite writes as a JSON number (#677).
        return f"Lite refused the call: {hide_token(json.dumps(hide_in_value(reply['error'], token)), token)[:200]}", True
    result = reply.get("result") or {}
    if not isinstance(result, dict):
        return "the result of the answer is not an object", True
    texts = [c.get("text") for c in result.get("content") or [] if isinstance(c, dict) and c.get("type") == "text"]
    if len(texts) != 1 or not isinstance(texts[0], str):
        return "the answer has no single text block", True
    # A tool result that quotes the header goes through the same rule, before the cut of the reason in run() (#651).
    return hide_token(texts[0], token), bool(result.get("isError"))


def run(argv, prompt, environ, out, err):
    """Returns the exit code. Every failure that is a finding or an answer is a result event, so claude_cli.py reads it."""
    args = parser().parse_args(argv)
    started = time.monotonic()
    turns = 0

    def finish(subtype, text, answer=None):
        event = {"type": "result", "subtype": subtype, "is_error": answer is None,
                 "duration_ms": int((time.monotonic() - started) * 1000), "num_turns": turns,
                 "session_id": SESSION, "total_cost_usd": 0.0}
        if answer is not None:
            event["result"] = ""
            event["structured_output"] = answer
        else:
            event["errors"] = [text]  # as the CLI 2.1.337 writes an error_* result: a list of strings, and no `result`
        emit(out, event)
        return 0 if answer is not None else 1

    night = environ.get(NIGHT_ENV) or DEFAULT_NIGHT
    emit(out, {"type": "system", "subtype": "init", "session_id": SESSION, "model": args.model, "tools": []})
    try:
        if args.model != "replay":
            # The runner records config["model"] as the model of the step and logs a cost from the result event. A replayed
            # answer under another name (the committed default is `sonnet`) would be logged as a run of that model, at cost 0.
            raise Refused(f"--model is {str(args.model)[:40]!r}, not 'replay': set \"model\": \"replay\" in the runner's config "
                          "so that a replayed answer is not recorded as a run of a model")
        component = Path(args.system_prompt_file).parent.name
        doc = input_doc(prompt)
        finding_id = finding_id_of(doc)
        recorded = load_answer(night, component, finding_id)
        where = f"{component}, finding {finding_id}"
        if "original_sql" in doc and recorded.get("original_sql") != doc["original_sql"]:
            raise Refused(f"the query text of the input is not the text that the recorded answer of {where} was written for")
        server, url = lite_server(args.mcp_config)
        allowed = [t for t in (args.allowedTools or "").split(",") if t]
        for n, call in enumerate(recorded["tool_calls"], 1):
            name = f"mcp__{server}__{call['tool']}"
            if server is None or name not in allowed:
                raise Refused(f"the recorded call of {call['tool']} for {where} is not on the allow list of the step")
            use_id = f"toolu_replay_{n}"
            emit(out, {"type": "assistant", "message": {"role": "assistant", "content": [
                {"type": "tool_use", "id": use_id, "name": name, "input": call["arguments"]}]}})
            turns += 1
            try:
                text, is_error = call_lite(url, environ.get(TOKEN_ENV, ""), call["tool"], call["arguments"])
            # A url that does not answer, a 401 or a redirect (HTTPError is an OSError), a reply that is not JSON, a reset after the
            # headers or a bad status line (HTTPException), and JSON nested past the limit of the parser (RecursionError).
            except (OSError, ValueError, http.client.HTTPException, RecursionError) as e:
                text, is_error = f"the call did not get an answer: {e.__class__.__name__}", True
            block = {"type": "tool_result", "tool_use_id": use_id, "content": [{"type": "text", "text": text}]}
            if is_error:
                block["is_error"] = True
            emit(out, {"type": "user", "message": {"role": "user", "content": [block]}})
            if is_error:
                raise Refused(f"the recorded call of {call['tool']} for {where} gave an error result: {text[:200]}")
        emit(out, {"type": "assistant", "message": {"role": "assistant", "content": [
            {"type": "tool_use", "id": "toolu_replay_answer", "name": ANSWER_TOOL, "input": recorded["answer"]}]}})
        turns += 1
        emit(out, {"type": "user", "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "toolu_replay_answer", "content": "Structured output provided successfully"}]}})
        return finish("success", "", recorded["answer"])
    except Refused as e:
        err.write(f"replay_claude: {e}\n")
        return finish("error_during_execution", f"replay_claude: {e}")


def main(argv=None):
    prompt = sys.stdin.buffer.read().decode("utf-8")
    return run(sys.argv[1:] if argv is None else argv, prompt, os.environ, sys.stdout, sys.stderr)


if __name__ == "__main__":
    sys.exit(main())
