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
"""

import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import morning_check as mc  # noqa: E402

sys.path.insert(0, str(HERE.parents[1] / "morning-check"))
import mc_common  # noqa: E402

FIXTURE = HERE.parents[1] / "windmill" / "tests" / "list_servers_parity.json"
TOKEN = "test-lite-token-632"


def flag(name, ok, detail):
    print(f"FLAG {name} {'PASS' if ok else 'FAIL'}: {detail}", flush=True)
    return ok


def differing(rows, got):
    """The rows whose answer is not the fixture's: (index, ascii of the want, ascii of the got), at most three."""
    return [(i, ascii(r["want"])[:120], ascii(g)[:120]) for i, (r, g) in enumerate(zip(rows, map(got, rows))) if g != r["want"]]


def check(fixture):
    ok = flag("parity-fixture-token", fixture["token"] == TOKEN, f"token={fixture['token']!r}")
    functions = fixture["functions"]
    for name, got in (("one_line", lambda r: mc.one_line(r["text"], r["limit"], r["token"])),
                      ("cut_whole_escapes", lambda r: mc_common.cut_whole_escapes(r["text"], r["limit"])),
                      ("token_walked", lambda r: mc.token_walked(r["value"], r["token"]))):
        bad = differing(functions[name], got)
        ok &= flag(f"parity-{name}", not bad and len(functions[name]) >= 40, f"{len(functions[name])} rows, differ: {bad[:3]}")
    rows = fixture["list_servers"]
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
