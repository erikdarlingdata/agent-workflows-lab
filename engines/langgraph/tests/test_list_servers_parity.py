"""The text handling of a list_servers answer, checked against the fixture that the Windmill engine reads too (#7):
`python engines/langgraph/tests/test_list_servers_parity.py`.

The Windmill flow ports the text handling for list_servers (one_line, cut_whole_escapes, token_walked and the token finder).
Windmill's CI does not install LangGraph, so its cases cannot import morning_check.py. Both engines read
engines/windmill/tests/list_servers_parity.json instead: a committed file of inputs, each with the bytes that the functions
write for it. This file checks the function rows of the fixture against the engine's one_line and token_walked and against
mc_common's cut_whole_escapes, and the Windmill case (ListServers.test_each_row_of_the_shared_fixture_is_read_by_the_step_as_the_fixture_says
in engines/windmill/tests/test_morning_check_flow_list_servers.py) reads the "list_servers" rows through lite_call.py and the
step list_servers.py, against "step_want" where a row has one, else against "want". A change to one side that the other does
not follow fails the check of the side that did not change. The hand graph that generated the "list_servers" rows is gone (#148), so nothing here writes the file again. It
prints one FLAG line for each point and exits 1 if one fails:
- parity-fixture-token: the token of the fixture is the one that the rows were written with.
- parity-one_line, parity-cut_whole_escapes, parity-token_walked: each function of the fixture on its rows. The token is in
  the rows in each form of token_pattern, in two letter cases, split by a format character, and as a part that is not a token.
- parity-fixture-reach: the fixture holds rows that hide the token, rows that write an escape, and rows that the cut at
  each limit shortens, so a fixture of plain words cannot pass.
- parity-list_servers-lite: each row of mode "lite" is a result of list_servers as Lite gives it (a result with data, an isError
  text that is a string or an object, and the answers LiteMCP reads as failed calls). morning_check.LiteMCP reads it through a
  stand-in OPENER, as the interpreter's `lite` (interpreter.build_from on workflows/morning-check.json, run in this process
  and stopped after the step morning-check-list-servers), and the real step list_servers.py reads what LiteMCP gave. The
  step's message must be the row's "step_want", else its "want". The step cuts at 200 and writes the escapes again, so it hides
  LiteMCP's own cut at 300 and its own escapes: each isError row is also read straight from LiteMCP, whose message must be what
  mc_common.shown cuts and escapes at 300 after the token is hidden. LiteMCP is the Lite client of every real run of
  interpreter.py, and this point is what runs it on the generated rows (the hand graph that did is gone, #148).
"""

import hashlib
import io
import json
import re
import sys
import types
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import morning_check as mc  # noqa: E402

sys.path.insert(0, str(HERE.parents[1] / "morning-check"))
import list_servers  # noqa: E402  the real step that reads Lite's answer
import mc_common  # noqa: E402
import interpreter  # noqa: E402

FIXTURE = HERE.parents[1] / "windmill" / "tests" / "list_servers_parity.json"
TOKEN = "test-lite-token-632"


def flag(name, ok, detail):
    print(f"FLAG {name} {'PASS' if ok else 'FAIL'}: {detail}", flush=True)
    return ok


def differing(rows, got):
    """The rows whose answer is not the fixture's: (index, ascii of the want, ascii of the got), at most three."""
    return [(i, ascii(r["want"])[:120], ascii(g)[:120]) for i, (r, g) in enumerate(zip(rows, map(got, rows))) if g != r["want"]]


WINDOW = "morning-check-run-window"
LEDGER = "run-ledger"
LIST_STEP = "morning-check-list-servers"
CONFIG = mc_common.load_config()


class Stop(Exception):
    """Raised by the test's step once the list step has answered."""


def stopped_list_answer(lite):
    """What the real step list_servers.py says of the answer that `lite` gives to the interpreter's list_servers call: the
    interpreter builds workflows/morning-check.json with `lite`, the steps before the list step answer as a run that goes on,
    and the run is stopped (Stop) at the list step, after the step answered."""
    data, doc, refused = interpreter.checked(HERE.parents[2] / "workflows" / "morning-check.json")
    if refused:
        raise RuntimeError(refused)
    seen = []

    def step(name, body, tries=1):
        if name == WINDOW:
            return {"status": "ok", "continue": True, "exit_code": 0,
                    "output": {"status": "ok", "continue": True, "window_hours": 24, "window_end": "2026-12-01T06:00:00Z",
                               "run_key": "r1", "expected_collectors": ["c1"], "ledger_run_key": "r1"}}
        if name == LEDGER:
            return {"status": "ok", "continue": True, "exit_code": 0, "output": {"status": "ok", "continue": True}}
        if name == LIST_STEP:
            seen.append(list_servers.run(body, CONFIG, token_reader=lambda: TOKEN))
        raise Stop(name)

    build = interpreter.build_from(doc, hashlib.sha256(data).hexdigest(), interpreter.MAX_BODY_BYTES)
    try:
        build(step, lite, "t7").compile().invoke({"request": {}})
    except Stop:
        pass
    return seen[0] if seen else None


def answer_of_result(result):
    """The list step's answer for a result of list_servers, read by LiteMCP through a stand-in OPENER."""
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "result": result}).encode("utf-8")
    saved = mc.OPENER
    mc.OPENER = types.SimpleNamespace(open=lambda request, timeout=None: io.BytesIO(body))
    try:
        return stopped_list_answer(mc.LiteMCP("http://127.0.0.1:1/mcp", TOKEN))
    finally:
        mc.OPENER = saved


def served(result):
    """What LiteMCP gives for a call of list_servers that Lite answers with `result`, through the stand-in OPENER."""
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "result": result}).encode("utf-8")
    saved = mc.OPENER
    mc.OPENER = types.SimpleNamespace(open=lambda request, timeout=None: io.BytesIO(body))
    try:
        return mc.LiteMCP("http://127.0.0.1:1/mcp", TOKEN)("list_servers", {})
    finally:
        mc.OPENER = saved


def error_message(result):
    """The message that LiteMCP must give for an isError result that has a first text, written by mc_common.shown (the
    engine-free copy of one_line's rule) at 300 with the token hidden; None for a result of another kind. A first text that is
    not a string is written by token_walked first, which the "token_walked" rows of the fixture check on their own."""
    content = result.get("content")
    if result.get("isError") is not True or not isinstance(content, list):
        return None
    texts = [b.get("text") for b in content if isinstance(b, dict) and b.get("type") == "text"]
    if not texts:
        return None
    first = texts[0] if isinstance(texts[0], str) else mc.token_walked(texts[0], TOKEN)
    # The token is hidden by token_pattern (the "one_line" rows of the fixture check that), the cut and the escapes are shown's:
    # mc_common.token_regex reads other forms than token_pattern does, so it is not used here.
    return mc_common.shown(re.sub(mc.token_pattern(TOKEN), "[hidden]", first, flags=re.IGNORECASE), 300)


def lite_message(row):
    """The message of the list step's stop for a "lite" row, or what went wrong: a step that did not run, or an answer that is
    not the stop of a list with no server."""
    out = answer_of_result(row["result"])
    if out is None:
        return "the list step was not reached"
    if out["continue"] is not False or out["servers"] or out["rows"] or len(out["messages"]) != 1:
        return f"not a stop with one message: {ascii(out)[:120]}"
    return out["messages"][0]


def check(fixture):
    ok = flag("parity-fixture-token", fixture["token"] == TOKEN, f"token={fixture['token']!r}")
    functions = fixture["functions"]
    for name, got in (("one_line", lambda r: mc.one_line(r["text"], r["limit"], r["token"])),
                      ("cut_whole_escapes", lambda r: mc_common.cut_whole_escapes(r["text"], r["limit"])),
                      ("token_walked", lambda r: mc.token_walked(r["value"], r["token"]))):
        bad = differing(functions[name], got)
        ok &= flag(f"parity-{name}", not bad and len(functions[name]) >= 40, f"{len(functions[name])} rows, differ: {bad[:3]}")
    rows = fixture["list_servers"]
    lite = [r for r in rows if r["mode"] == "lite"]
    bad = differing([{**r, "want": r.get("step_want", r["want"])} for r in lite], lite_message)
    # The step cuts at 200 and writes the escapes again, so LiteMCP's own cut at 300 and its own escapes are not seen through the
    # step: the isError rows are also read straight from LiteMCP's answer.
    errors = [{**r, "want": error_message(r["result"])} for r in lite if error_message(r["result"]) is not None]
    direct = differing([{**r, "want": {"status": "error", "message": r["want"]}} for r in errors], lambda r: served(r["result"]))
    ok &= flag("parity-list_servers-lite", not bad and not direct and len(lite) >= 100 and len(errors) >= 60,
               f"{len(lite)} rows, differ: {bad[:3]}; {len(errors)} isError rows read from LiteMCP, differ: {direct[:3]}")
    wants = [r["want"] for r in rows] + [r["want"] for r in functions["one_line"]]
    hidden = sum("[hidden]" in w for w in wants)
    escapes = sum("\\u" in w or "\\U" in w for w in wants)
    cut = sum(len(r["want"]) < len(r["text"]) for r in functions["one_line"] if r["limit"] in (40, 200, 300))
    ok &= flag("parity-fixture-reach", hidden >= 30 and escapes >= 30 and cut >= 15, f"hidden={hidden} escapes={escapes} cut={cut}")
    return ok


def main(argv):
    text = FIXTURE.read_text(encoding="utf-8")
    return 0 if check(json.loads(text)) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
