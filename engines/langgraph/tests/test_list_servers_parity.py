"""The text of a list_servers answer that LangGraph writes, checked against the fixture that the Windmill engine reads too (#7):
`python engines/langgraph/tests/test_list_servers_parity.py`, and `... --print` to write the fixture again (it prints the file
between FIXTURE-BEGIN and FIXTURE-END).

The Windmill flow ports LangGraph's text handling for list_servers (one_line, cut_whole_escapes, token_walked, the token finder
and the text of the list step). Windmill's CI does not install LangGraph, so its cases cannot import morning_check.py. Both
engines read engines/windmill/tests/list_servers_parity.json instead: inputs that this file generates from a fixed seed, each
with the bytes that LangGraph writes for it. This file checks every row of the fixture against morning_check.py, and the
Windmill case (ListServersStatus.test_the_text_of_each_row_of_the_shared_fixture_is_the_text_of_langgraph in
engines/windmill/tests/test_morning_check_flow_list_servers.py) checks the same rows against lite_call.py and the flow's
"List servers failed" expression. A change to one side that the other does not follow fails the check of the side that did
not change, and a change of LangGraph that the fixture does not follow fails here. It prints one FLAG line for each point and
exits 1 if one fails:
- parity-one_line, parity-cut_whole_escapes, parity-token_walked: each function of the fixture on its rows. The token is in
  the rows in each form of token_pattern, in two letter cases, split by a format character, and as a part that is not a token.
- parity-list_servers-lite: each row is a result of list_servers as Lite gives it (a result with data, an isError text that is a
  string or an object, and the answers LiteMCP reads as failed calls), read by LiteMCP through a stand-in OPENER and by
  the real list_servers.run (the interpreter runs morning-check.json up to the build): the message of the stand-in record.
  The Windmill case runs the same result through lite_call.py and the flow.
- parity-list_servers-data: each row is the data of an answer with no servers, read the same way. These rows hold no
  token, except the four named exceptions, whose "flow_want" is the text that the flow writes (the flow keeps a token whole
  for build_findings, and leaves out whole a word that the cut would split). The Windmill case runs them without lite_call.py.
  Two more rows are kept by name (NAMED_ROWS): a status of "" and no status, which the generator may leave out.
- parity-fixture-generated: the text of the file is what --print writes, so it holds no byte that the seed and LangGraph did not
  make (#119: the key-like scan of the Windmill tests reads the file with the test token taken out, and trusts that).
- parity-fixture-reach: the fixture holds rows that hide the token, rows that write an escape, and rows that the cut at
  each limit shortens, so a fixture of plain words cannot pass.
The generated texts never put a cut inside a word of printable ASCII (the flow leaves such a word out whole, so it differs by
design): the rows that do are the exceptions, which are named by hand.
"""

import hashlib
import io
import json
import random
import sys
import types
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE.parents[1] / "morning-check"))
import interpreter  # noqa: E402
import list_servers  # noqa: E402
import morning_check as mc  # noqa: E402
import step_records  # noqa: E402

FIXTURE = HERE.parents[1] / "windmill" / "tests" / "list_servers_parity.json"
WORKFLOW = HERE.parents[2] / "workflows" / "morning-check.json"
TOKEN = "test-lite-token-632"
SEED = 7
WINDOW = "morning-check-run-window"
LIST_STEP, BUILD = "morning-check-list-servers", "morning-check-build-findings"
BUILT = []
ANSWERED = "list_servers answered "

# Pieces of a generated text. HIDDEN are written as escapes by one_line, SHOWN are kept, and a backslash piece is text.
HIDDEN = ["\x1b", "\n", "\t", "\x00", "\x7f", "\u00ad", "\u202e", "\u2028", "\u2029", "\u200b", "\ud800", "\ue000", "\u0378",
          "\U000e0001", "\U000f0000"]
SHOWN = ["\u3164", "\ufe0f", "\u2800", "\U0001f600", "\u00e9", "\u4e2d"]
BACKSLASHED = ["\\u2028", "\\U000e0001", "\\u00", "\\", "\\\\", "\\n", "\\u202"]
WORDS = ["ok", "error", "unavailable", "Bearer", "retry later", "x" * 5, "y" * 17, "a=b&c=d", "/path/to"]


def token_texts():
    """The token as a text of Lite may write it: as it is, in other letter cases, as each family of token_pattern writes it, split
    by a format character, and the parts that are no token."""
    t = TOKEN
    return [t, t.upper(), t.title(), t[:9] + "\u200b" + t[9:], t[:9] + "\\u200b" + t[9:], t[:9] + "%e2%80%8b" + t[9:],
            "".join(f"\\u{ord(c):04x}" for c in t), "".join(f"\\u{ord(c):04X}" for c in t),
            "".join(f"%{b:02x}" for b in t.encode("ascii")), "".join(f"%{b:02X}" for b in t.encode("ascii")),
            "".join(f"\\\\u{ord(c):04x}" for c in t), "".join(f"%25{b:02x}" for b in t.encode("ascii")),
            repr(t), json.dumps(t), t[:9], t[:-1], t[3:]]


def text_of(rng, token=True, fill=None):
    """A generated text of a few pieces, with `fill` characters of short words before them when it is not None."""
    pieces = []
    for _ in range(rng.randint(1, 9)):
        kind = rng.random()
        if kind < 0.30:
            pieces.append(rng.choice(WORDS))
        elif kind < 0.50:
            pieces.append(rng.choice(HIDDEN))
        elif kind < 0.60:
            pieces.append(rng.choice(SHOWN))
        elif kind < 0.70:
            pieces.append(rng.choice(BACKSLASHED))
        elif kind < 0.78:
            pieces.append("z" * rng.randint(1, 30))
        elif token:
            pieces.append(rng.choice(token_texts()))
        else:
            pieces.append(rng.choice(WORDS))
    text = "".join(piece + rng.choice([" ", " ", "", ": ", "\n"]) for piece in pieces)
    if fill is not None:
        text = "x " * fill + text
    return text


def near(rng, limit):
    """A count of "x " pairs that puts the pieces after it near character `limit`, or far from it."""
    return rng.randint(max(0, limit // 2 - 8), limit // 2 + 3) if rng.random() < 0.6 else rng.randint(0, 12)


def splits(text, limit):
    """A cut at `limit` that falls inside a word of printable ASCII. The flow leaves such a word out whole, so a row that holds
    one is not a row of the parity."""
    return len(text) > limit and "!" <= text[limit - 1] <= "~" and "!" <= text[limit] <= "~"


def json_value(rng, depth=0):
    """A value of JSON with the token in keys and strings."""
    kind = rng.random()
    if depth >= 3 or kind < 0.45:
        return rng.choice([text_of(rng), text_of(rng), rng.randint(-5, 10 ** 12), 1.5, True, False, None])
    if kind < 0.75:
        return [json_value(rng, depth + 1) for _ in range(rng.randint(0, 3))]
    return {text_of(rng): json_value(rng, depth + 1) for _ in range(rng.randint(0, 3))}


def nested(depth):
    value = "x"
    for _ in range(depth):
        value = [value]
    return value


def status_text(value, limit):
    """The text of a word or a message of the gate message of a stand-in record, before the cut: one_line at 300."""
    return mc.one_line(value, 300, TOKEN) if isinstance(value, str) else None


def shape_ok(listed):
    """No word of a status or a message text that the cuts of read_servers would split inside a word of printable ASCII."""
    for key, limit in (("status", 40), ("message", 200)):
        shown = status_text(listed.get(key), limit) if isinstance(listed, dict) else None
        if shown is not None and splits(shown, limit):
            return False
    return True


def listed_of(rng, token=True):
    """A generated answer of Lite with no servers: a status and a message of text, now and then of another type."""
    kind = rng.random()
    word = (text_of(rng, token, near(rng, 40)) if rng.random() < 0.5 else rng.choice(["error", "unavailable", "ok"]))
    said = text_of(rng, token, near(rng, 200))
    if kind < 0.08:
        word = rng.choice([None, "", 7, 0, False, True, ["a\x1b", 7], {"k": "v"}])
    elif kind < 0.16:
        said = rng.choice([None, 5, ["x\x1b"], {"k": 1}])
    listed = {"status": word, "message": said}
    if listed["status"] is None and rng.random() < 0.5:
        del listed["status"]
    return listed


def lite_results(rng):
    """The generated results of list_servers, as the Windmill case runs them through lite_call.py."""
    results = []
    while len(results) < 50:
        listed = listed_of(rng)
        if shape_ok(listed):
            results.append({"content": [{"type": "text", "text": json.dumps(listed)}]})
    while len(results) < 90:
        text = text_of(rng, True, near(rng, 200))
        if rng.random() < 0.2:
            text = json.dumps({"status": "unavailable", "message": text})
        if not splits(mc.one_line(text, 300, TOKEN), 200):
            results.append({"content": [{"type": "text", "text": text}], "isError": True})
    while len(results) < 105:
        value = json_value(rng)
        if not splits(mc.one_line(mc.token_walked(value, TOKEN), 300, TOKEN), 200):
            results.append({"content": [{"type": "text", "text": value}], "isError": True})
    results += [{"content": [{"type": "text", "text": nested(depth)}], "isError": True} for depth in (31, 32, 33)]
    results += [{}, {"content": "boom"}, {"content": []}, {"content": [{"type": "image", "data": "eA==", "mimeType": "image/png"}]},
                {"content": [{"type": "text", "text": 5}]}, {"content": [{"type": "text", "text": "An error occurred"}]},
                {"content": [{"type": "text"}]}, {"content": [{"type": "text", "text": '{"servers": []}'}], "isError": 1}]
    return results


# The rows where the flow writes another text than read_servers, because the flow keeps the token whole for build_findings
# (it is not in scope in the expression) and leaves out whole a word that the cut would split. Name -> (the answer, what the flow
# writes). The rows are the four of LIST_LANGGRAPH_TEXT in the Windmill test.
EXCEPTIONS = {
    "message-token-case": ({"status": "error", "message": "Bearer " + TOKEN.upper() + " is not valid"},
                           ANSWERED + "error: Bearer " + TOKEN.upper() + " is not valid"),
    "message-token-cut": ({"status": "error", "message": "x" * 190 + " " + TOKEN + " end"},
                          ANSWERED + "error: " + "x" * 190 + " "),
    "word-token-cut": ({"status": TOKEN.upper() + "x" * 60 + "\x1b", "message": "m"}, ANSWERED + ": m"),
    "message-word-cut": ({"status": "error", "message": "ok " + "y" * 300}, ANSWERED + "error: ok "),
}


# Rows kept by name because the generator picks these two shapes at 8 percent of the rows that it varies (listed_of), so a seed
# may give none, and read_servers answers "Lite listed no servers" for each of them: a status of "" and no status at all. A
# drop of the `word == ""` test or of the `word is None` test of read_servers is seen only by a row of its own. They have no
# "flow_want": the flow writes the same text. Name -> the answer.
NAMED_ROWS = {
    "status-empty": {"status": "", "message": "m"},
    "status-missing": {"message": "m"},
}


def workflow_build():
    """The builder of morning-check.json (checked once: the checker runs as a process)."""
    if not BUILT:
        data, doc, refused = interpreter.checked(str(WORKFLOW))
        if refused:
            raise RuntimeError(refused)
        BUILT.append(interpreter.build_from(doc, hashlib.sha256(data).hexdigest(), interpreter.MAX_BODY_BYTES))
    return BUILT[0]


def lite_step(seen, token):
    """The steps before the list answer as a run that goes on, and morning-check-list-servers is the real list_servers.run on
    the body the interpreter sent (with Lite's token for the hiding of its text); the next step keeps its name and body in
    `seen` and ends the run."""

    def step(name, body, tries=1):
        if name == WINDOW:
            return {"status": "ok", "continue": True, "exit_code": 0,
                    "output": {"status": "ok", "continue": True, "window_hours": 24, "window_end": "2026-12-01T06:00:00Z",
                               "run_key": "r1", "expected_collectors": ["c"], "ledger_run_key": "r1"}}
        if name == "run-ledger":
            return {"status": "ok", "continue": True, "exit_code": 0, "output": {"status": "ok", "continue": True}}
        if name == LIST_STEP:
            answered = list_servers.run(body, {"expected_collectors": None}, token_reader=lambda: token)
            return {"status": answered["status"], "continue": answered["continue"], "exit_code": 0, "output": answered}
        seen.append((name, body))
        raise Stop(name)
    return step


class Stop(Exception):
    pass


def message_of(lite):
    """The message of the stand-in record for the Lite stand-in: the interpreter runs morning-check.json up to the build, the list
    step is the real list_servers.run, and the record is the one step_records.stand_in_of makes for build_findings from the
    `listed` the build body carries (the interpreter gave the hand graph's "(server list)" record to build_findings that way)."""
    seen = []
    try:
        workflow_build()(lite_step(seen, getattr(lite, "token", "")), lite, "t7").compile().invoke({"request": {}})
    except Stop:
        pass
    name, body = seen[0]
    if name != BUILD:
        raise RuntimeError(f"the run stopped at {name}, not at {BUILD}")
    return step_records.stand_in_of(body["listed"])["gate"]["messages"][0]


class DataLite:
    token = TOKEN

    def __init__(self, listed):
        self.listed = listed

    def __call__(self, tool, args):
        return self.listed if tool == "list_servers" else {}


def message_of_result(result):
    """The message for a result of list_servers, read by LiteMCP through a stand-in OPENER."""
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "result": result}).encode("utf-8")
    saved = mc.OPENER
    mc.OPENER = types.SimpleNamespace(open=lambda request, timeout=None: io.BytesIO(body))
    try:
        return message_of(mc.LiteMCP("http://127.0.0.1:1/mcp", TOKEN))
    finally:
        mc.OPENER = saved


def generate():
    """The fixture, from the fixed seed: the rows with the answers of LangGraph."""
    rng = random.Random(SEED)
    one_line = []
    while len(one_line) < 120:
        limit = rng.choice([1, 2, 5, 40, 40, 200, 200, 300, 300, rng.randint(1, 320)])
        token = TOKEN if rng.random() < 0.85 else ""
        text = text_of(rng, True, near(rng, limit))
        one_line.append({"text": text, "limit": limit, "token": token, "want": mc.one_line(text, limit, token)})
    cut = []
    while len(cut) < 60:
        limit = rng.choice([40, 200, rng.randint(1, 120)])
        text = mc.one_line(text_of(rng, True, near(rng, limit)), 300, TOKEN) if rng.random() < 0.7 else text_of(rng, False)
        cut.append({"text": text, "limit": limit, "want": mc.cut_whole_escapes(text, limit)})
    walked = []
    while len(walked) < 40:
        value, token = json_value(rng), TOKEN if rng.random() < 0.9 else ""
        walked.append({"value": value, "token": token, "want": mc.token_walked(value, token)})
    walked.append({"value": nested(40), "token": TOKEN, "want": mc.token_walked(nested(40), TOKEN)})
    rows = []
    for i, result in enumerate(lite_results(rng)):
        rows.append({"name": f"lite-{i}", "mode": "lite", "result": result, "want": message_of_result(result)})
    count = 0
    while count < 24:
        listed = listed_of(rng, token=False)
        if shape_ok(listed):
            rows.append({"name": f"data-{count}", "mode": "data", "listed": listed, "want": message_of(DataLite(listed))})
            count += 1
    for name, (listed, flow) in EXCEPTIONS.items():
        rows.append({"name": name, "mode": "data", "listed": listed, "want": message_of(DataLite(listed)), "flow_want": flow})
    for name, listed in NAMED_ROWS.items():
        rows.append({"name": name, "mode": "data", "listed": listed, "want": message_of(DataLite(listed))})
    return {"token": TOKEN, "functions": {"one_line": one_line, "cut_whole_escapes": cut, "token_walked": walked},
            "list_servers": rows}


def dump(fixture):
    """One row on each line, so a change of the fixture reads as a change of rows. ensure_ascii writes a lone surrogate."""
    def line(row):
        return "    " + json.dumps(row, ensure_ascii=True, separators=(",", ":"))

    def block(rows):
        return "[\n" + ",\n".join(line(r) for r in rows) + "\n  ]"

    functions = ",\n".join(f'  "{name}": {block(rows)}' for name, rows in fixture["functions"].items())
    return ('{\n"token": ' + json.dumps(fixture["token"]) + ',\n"functions": {\n' + functions + '\n},\n"list_servers": '
            + block(fixture["list_servers"]) + "\n}\n")


def flag(name, ok, detail):
    print(f"FLAG {name} {'PASS' if ok else 'FAIL'}: {detail}", flush=True)
    return ok


def differing(rows, got):
    """The rows whose answer is not the fixture's: (index, ascii of the want, ascii of the got), at most three."""
    return [(i, ascii(r["want"])[:120], ascii(g)[:120]) for i, (r, g) in enumerate(zip(rows, map(got, rows))) if g != r["want"]]


def check(fixture, text=None):
    ok = flag("parity-fixture-token", fixture["token"] == TOKEN, f"token={fixture['token']!r}")
    if text is not None:
        # #119: the file holds no byte that the seed and LangGraph did not write, which is what lets the key-like scan of the
        # Windmill tests read it with the token taken out and nothing else.
        ok &= flag("parity-fixture-generated", text == dump(generate()), "the file is the text of --print")
    functions = fixture["functions"]
    for name, got in (("one_line", lambda r: mc.one_line(r["text"], r["limit"], r["token"])),
                      ("cut_whole_escapes", lambda r: mc.cut_whole_escapes(r["text"], r["limit"])),
                      ("token_walked", lambda r: mc.token_walked(r["value"], r["token"]))):
        bad = differing(functions[name], got)
        ok &= flag(f"parity-{name}", not bad and len(functions[name]) >= 40, f"{len(functions[name])} rows, differ: {bad[:3]}")
    rows = fixture["list_servers"]
    lite = [r for r in rows if r["mode"] == "lite"]
    data = [r for r in rows if r["mode"] == "data"]
    bad = differing(lite, lambda r: message_of_result(r["result"]))
    ok &= flag("parity-list_servers-lite", not bad and len(lite) >= 100, f"{len(lite)} rows, differ: {bad[:3]}")
    bad = differing(data, lambda r: message_of(DataLite(r["listed"])))
    named = {r["name"] for r in data if "flow_want" in r}
    kept = {r["name"]: r["listed"] for r in data if r["name"] in NAMED_ROWS}
    ok &= flag("parity-list_servers-data", not bad and len(data) >= 20 and named == set(EXCEPTIONS) and kept == NAMED_ROWS
               and all(r["want"] == "Lite listed no servers" for r in data if r["name"] in NAMED_ROWS)
               and all(r["flow_want"] != r["want"] for r in data if "flow_want" in r), f"{len(data)} rows, differ: {bad[:3]}")
    wants = [r["want"] for r in rows] + [r["want"] for r in functions["one_line"]]
    hidden = sum("[hidden]" in w for w in wants)
    escapes = sum("\\u" in w or "\\U" in w for w in wants)
    cut = sum(len(r["want"]) < len(r["text"]) for r in functions["one_line"] if r["limit"] in (40, 200, 300))
    ok &= flag("parity-fixture-reach", hidden >= 30 and escapes >= 30 and cut >= 15, f"hidden={hidden} escapes={escapes} cut={cut}")
    return ok


def main(argv):
    if argv[1:] == ["--print"]:
        # stdout, so a run on another computer hands the file back; the markers keep the log lines out of it.
        print("FIXTURE-BEGIN\n" + dump(generate()) + "FIXTURE-END", flush=True)
        return 0
    text = FIXTURE.read_text(encoding="utf-8")  # a Windows checkout's CRLF reads as the LF that --print writes
    return 0 if check(json.loads(text), text) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
