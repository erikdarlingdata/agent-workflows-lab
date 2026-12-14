"""Cases of the Lite token's shape (#525): `python engines/langgraph/tests/test_token_shape.py`.

morning_check.py refuses a LITE_MCP_TOKEN that is not empty and not printable ASCII with no space, quote, apostrophe or
backslash on one line, 1,024 characters at most (the rule of TOKEN_SHAPE of
engines/step-runner/agents/claude_cli.py, cap included, #547),
before any request and before the checkpoint file is opened. Each token is a test value built at run time from two
parts, each odd character with chr(). It prints one FLAG line for each case and exits 1 if one fails or does not run:
- refused-<form>: `run` with --lite-url and a token of the form exits 1 with the one stop line of the rule, sends no
  request to the test Lite or to the runner (one test server stands in for both), makes no checkpoint file, and holds
  no part of the token (no four characters of either part) in its stdout or stderr. The forms: two lines, a final line
  feed, a folded line (a line feed that a space follows), a tab, a NUL, a leading space, a trailing space, a letter
  outside ASCII, U+2028, a zero-width space, a quote, an apostrophe, a backslash and U+212A KELVIN SIGN (which
  re.IGNORECASE would take as a K). The environment of a process cannot hold a NUL, so these cases import
  the engine in a process of their own and set os.environ to a plain dict around main(). main() gets a stand-in build
  (stand_in: one node that posts one step to the test server), as interpreter.py gives it the build of a workflow file:
  a night that the token check lets through sends that one request and makes the checkpoint file.
- refused-from-the-environment: the same for the two-line token in the environment of a process that runs the engine
  file's main_or_stopped with the stand-in build (this file's `--launch`).
- refused-every-command: resume with --approval, resume, resume --listen and state refuse the two-line token the same
  way; their checkpoint file, which is there, gets no byte, and nothing listens on the port of --resume-url.
- cap-taken: a token of the rule of exactly 1,024 characters (#547) is not refused: `run` opens the checkpoint file.
- refused-over-cap: `run` with a token of the rule of 1,025 characters exits 1 with the one stop line of the rule,
  sends no request to the test Lite or to the runner and makes no checkpoint file.
- refused-1mb: the same for a token of the rule of 1 MB (1,048,576 characters), within 10 s.
- over-cap-no-part: no 12-character slice of either long token (each slice of the 1,025-character one, every 12th
  of the 1 MB one) and no four characters of either part is in their stdout or stderr. Each long token is PART_A,
  characters of the rule from a seeded random.Random and PART_B, built at run time (long_token).
- empty-token-goes-on: an empty token with --lite-url is not checked: `run` opens the checkpoint file.
- replay-not-checked: `run` with --lite-replay and the two-line token is not refused, since it sends no token.
- echo-forms-hidden: one_line hides a token of the rule with a slash, a plus, a percent sign and an equals sign in an
  echo as it is, in upper case, in repr, in JSON (as Python writes it, \\/ for the slash, \\u002B for the plus, \\uXXXX
  for each character in either letter case, and \\uXXXX for each character of the token in the other letter case),
  %-encoded (the reserved characters, or each character, in either letter case), in JSON inside a JSON string
  (\\\\/ for the slash, \\\\u002B for the plus, \\\\uXXXX for each character) and %-encoded twice.
- echo-in-object-hidden: LiteMCP, with a stand-in OPENER, on an isError result whose text is not a string: the token
  in a string of it, as it is, with \\/ for the slash, with \\u002B for the plus, and with each of the two and
  %-encoding applied twice (\\\\/, \\\\u002B, %252F), is hidden in an object, a list, an object in a list, a key, a
  tuple and bytes (a tuple and bytes, which JSON cannot give, through a stand-in json.loads), and in the string
  control; a text with no token keeps its str; a text nested past WALK_DEPTH (40 lists or 40 objects) or holding more
  than WALK_SIZE values gives TEXT_TOO_BIG, and so do 5000 nested objects (through the stand-in json.loads), also with
  WALK_DEPTH lifted, where the walk meets the recursion limit of Python.
- rule-of-read-token: lite_token_refused against the test's own copy of the rule on a list of inputs (which holds a
  token of exactly 1,024 characters and one of 1,025), and that copy against TOKEN_SHAPE of claude_cli, which must
  exist, give the same answer for every input, cap included (#547), and have the same pattern string as
  LITE_TOKEN_SHAPE of morning_check.py.
- good-token-runs-the-night: a token of the rule runs the night to the wait for approval through the real runner and a
  test Lite, which gets "Bearer <token>" in its calls.
- cap-token-reaches-lite: a token of the rule of exactly 1,024 characters runs the night the same way, and each call
  the test Lite gets carries "Bearer <token>" with the whole token.
- plants-caught: each of PLANTS applied to a copy of morning_check.py makes the refusal cases fail, and each of
  CONTROLS keeps them passing. Empty PLANTS or CONTROLS fail.
- split-shapes-hidden (#620): one_line and token_walked hide the token in each shape of PR 634: split by a run of
  format characters (raw, \\uXXXX, \\UXXXXXXXX, JSON surrogates, %XX bytes, in either letter case) and with its
  characters as \\u00XX, \\U000000XX or %XX, URL-escaped, and in the other letter case of a character.
- split-look-alike-kept: a text that only looks like the token (an escape of another character, a broken escape, a \\u of
  8 digits, a \\U of 4) is kept.
- split-next-to-kept: a run of format characters before or after the token stays; only the token becomes [hidden].
- split-start-inside-a-form-kept: a split token whose first characters stand inside the written form of a format
  character is not found: the six texts of PR 634 and one for each look-behind distance from 1 to 11 (10 included, #685).
- split-same-as-mc-common: split_token_regex, format_run_units and inside_a_unit of the engine equal those of
  engines/morning-check/mc_common.py, and token_pattern starts with split_token_regex, for 8 shapes of PR 634 and one
  token for each character of the token rule as its first character; INSIDE_A_UNIT, ESCAPE_U and ESCAPE_BIG_U of the
  two files are equal.
- split-time: a search of token_pattern that finds nothing takes under 2 s of CPU on each time shape of PR 634 at
  200,000 and 400,000 characters.
- split-plants-caught: each of SPLIT_PLANTS (each look-behind distance left out, the Cf run dropped, each escape decode
  dropped, the URL form dropped, and more) applied to a copy of morning_check.py fails the case it names.
"""
import contextlib
import http.server
import importlib.util
import io
import json
import os
import random
import re
import socket
import subprocess
import shutil
import sys
import tempfile
import threading
import time
import types
import urllib.parse
from pathlib import Path
from typing import TypedDict

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_offline as t  # noqa: E402
import test_checkpoints as c  # noqa: E402

sys.path.insert(0, str(t.ENGINE))
import interpreter  # noqa: E402
from langgraph.graph import END, START, StateGraph  # noqa: E402

ENGINE_FILE = t.ENGINE / "morning_check.py"
REFUSED = "Not run: LITE_MCP_TOKEN is not printable ASCII with no space, quote, apostrophe or backslash on one line"
# The two parts of each test token; no four characters of either occur in a line the engine prints by itself.
PART_A = "q7Zx" + "Jk2w"
PART_B = "m4Vb" + "Rt8y"
GOOD = PART_A + "-" + PART_B
FORMS = {
    "two-lines": PART_A + chr(10) + PART_B,
    "final-line-feed": PART_A + PART_B + chr(10),
    "folded": PART_A + chr(10) + chr(32) + PART_B,
    "tab": PART_A + chr(9) + PART_B,
    "nul": PART_A + chr(0) + PART_B,
    "leading-space": chr(32) + PART_A + PART_B,
    "trailing-space": PART_A + PART_B + chr(32),
    "non-ascii": PART_A + chr(0xE9) + PART_B,
    "line-separator": PART_A + chr(0x2028) + PART_B,
    "zero-width-space": PART_A + chr(0x200B) + PART_B,
    "quote": PART_A + chr(0x22) + PART_B,
    "apostrophe": PART_A + chr(0x27) + PART_B,
    "backslash": PART_A + chr(0x5C) + PART_B,
    "kelvin-sign": PART_A + chr(0x212A) + PART_B,
}
CAP = 1024
NIGHT = {"tsn": "2026-12-01T06:00:00Z", "tsc": "2026-12-01T06:00:00Z"}
c.MINE.update(NIGHT)

# Each plant: (what it changes, [(text of morning_check.py, its replacement)]). Each must make the refusal cases fail,
# or make rule_agrees fail (the rule of the copy no longer the rule of read_token).
PLANTS = [
    ("no check", [('refused = lite_token_refused(os.environ.get("LITE_MCP_TOKEN", "")) if a.lite_url else None',
                   "refused = None")]),
    ("match, not fullmatch", [("LITE_TOKEN_SHAPE.fullmatch(token)", "LITE_TOKEN_SHAPE.match(token)")]),
    ("an anchored search", [(r're.compile(r"[\x21\x23-\x26\x28-\x5b\x5d-\x7e]{1,1024}")',
                             r're.compile(r"^[\x21\x23-\x26\x28-\x5b\x5d-\x7e]{1,1024}$")'),
                            ("LITE_TOKEN_SHAPE.fullmatch(token)", "LITE_TOKEN_SHAPE.search(token)")]),
    ("strip first", [("    return LITE_TOKEN_REFUSED if token and",
                      "    token = token.strip()\n    return LITE_TOKEN_REFUSED if token and")]),
    ("a space allowed", [(r"[\x21\x23", r"[\x20\x21\x23")]),
    ("the rule without the quote, apostrophe and backslash out", [(r"[\x21\x23-\x26\x28-\x5b\x5d-\x7e]{1,1024}", r"[\x21-\x7e]{1,1024}")]),
    ("re.IGNORECASE on the rule", [(r're.compile(r"[\x21\x23-\x26\x28-\x5b\x5d-\x7e]{1,1024}")',
                                    r're.compile(r"[\x21\x23-\x26\x28-\x5b\x5d-\x7e]{1,1024}", re.IGNORECASE)')]),
    ("the check also without --lite-url", [("if a.lite_url else None", "if a.lite_url or a.lite_replay else None")]),
    ("one_line finds the token as it is only", [('re.sub(token_pattern(token), "[hidden]"',
                                                 're.sub(re.escape(token), "[hidden]"')]),
    ("no %-encoded form", [("for spell in (json_forms, percent_forms, ", "for spell in (json_forms, "),
                           ("for ways in (unicode_ways, percent_ways)]", "for ways in (unicode_ways,)]")]),
    ("no JSON form of a slash", [(r'        forms.add("\\/")', "        pass")]),
    ("no JSON inside a JSON string", [("json_forms, percent_forms, json_twice_forms, percent_twice_forms",
                                       "json_forms, percent_forms, percent_twice_forms")]),
    ("no %-encoding applied twice", [("json_forms, percent_forms, json_twice_forms, percent_twice_forms",
                                      "json_forms, percent_forms, json_twice_forms")]),
    ("the u-escape of the character's own letter case only", [("for x in (c.lower(), c.upper())", "for x in (c,)"),
        ("    return [x for x in dict.fromkeys((c, c.lower(), c.upper())) if len(x) == 1]\n", "    return [c]\n")]),
    ("the walk skipped", [("shown = first if isinstance(first, str) else token_walked(first, self.token)",
                           "shown = first")]),
    ("the walk on values only, keys left", [("{walk(k, depth + 1): walk(v, depth + 1)", "{k: walk(v, depth + 1)")]),
    ("objects not counted toward the depth", [("{walk(k, depth + 1): walk(v, depth + 1)",
                                               "{walk(k, depth): walk(v, depth)")]),
    ("the guard takes OverflowError only", [("    except (OverflowError, RecursionError):\n        return TEXT_TOO_BIG",
                                             "    except OverflowError:\n        return TEXT_TOO_BIG")]),
    ("isprintable for the rule", [("not LITE_TOKEN_SHAPE.fullmatch(token)", "not token.isprintable()")]),
    ("the line holds a part", [("return LITE_TOKEN_REFUSED if", "return LITE_TOKEN_REFUSED + token[:4] if")]),
    ("the cap taken out, + put back", [(']{1,1024}")', ']+")')]),
    ("a cap of 1,025", [("{1,1024}", "{1,1025}")]),
    ("one character dropped from the class of the rule", [(r"\x28-\x5b", r"\x28-\x3f\x41-\x5b")]),
    ("the token in the line", [("return LITE_TOKEN_REFUSED if", "return LITE_TOKEN_REFUSED + token[500:520] if")]),
    ("a cap of 1,023", [("{1,1024}", "{1,1023}")]),
    ("an empty token refused", [("if token and not LITE_TOKEN_SHAPE", "if not LITE_TOKEN_SHAPE")]),
    ("run only", [("if a.lite_url else None", 'if a.lite_url and a.command == "run" else None')]),
    ("the checkpoint file first", [('        print(json.dumps({"stopped": refused}))',
                                    '        checkpoint_file(a.checkpoints, a.command).close()\n'
                                    '        print(json.dumps({"stopped": refused}))')]),
    ("a request first", [('        print(json.dumps({"stopped": refused}))',
                          '        LiteMCP(a.lite_url, "")("list_servers", {})\n'
                          '        print(json.dumps({"stopped": refused}))')]),
]
# Each control: a change that keeps the rule. Each must keep the refusal cases passing.
CONTROLS = [
    ("the same set written as characters", [(r"[\x21\x23-\x26\x28-\x5b\x5d-\x7e]", r"[!#-&(-\[\]-~]")]),
    ("the function renamed", [("lite_token_refused", "token_shape_refused")]),
]
REFUSAL_CASES = len(FORMS) + 10


def flag(name, ok, detail):
    print(f"FLAG {name} {'PASS' if ok else 'FAIL'}: {detail}", flush=True)
    return ok


class Counter(http.server.BaseHTTPRequestHandler):
    """Stands in for Lite and the runner: counts every request and answers 500."""

    def answer(self):
        self.server.count += 1
        self.send_response(500)
        self.send_header("Content-Length", "0")
        self.end_headers()

    do_GET = do_POST = answer

    def log_message(self, *args):
        pass


def leaked(text):
    """True when the text holds four characters in a row of either part of the token."""
    return any(p[i:i + 4] in text for p in (PART_A, PART_B) for i in range(len(p) - 3))


def long_token(size):
    """A token of the rule of `size` characters: PART_A, characters of the rule from a seeded random.Random, PART_B."""
    allowed = [chr(i) for i in range(0x21, 0x7F) if i not in (0x22, 0x27, 0x5C)]
    middle = random.Random(547).choices(allowed, k=size - len(PART_A) - len(PART_B))
    return PART_A + "".join(middle) + PART_B


def sliced(token, text):
    """True when the text holds four characters of either part or a 12-character slice of the token (each slice of
    a token of 4,096 characters or less, every 12th of a longer one, so any 23 characters of it in a row)."""
    step = 1 if len(token) <= 4096 else 12
    return leaked(text) or any(token[i:i + 12] in text for i in range(0, len(token) - 11, step))


def refusal(rc, out, err):
    """(ok, detail) of a refused command: exit 1, the one stop line of the rule, no part of the token."""
    lines = out.strip().splitlines()
    line = "refusal" if lines == [json.dumps({"stopped": REFUSED})] else f"other({len(lines)} lines)"
    leak = leaked(out + err)
    return rc == 1 and line == "refusal" and not leak, f"rc={rc} line={line} token_part_out={leak}"


def load(path):
    spec = importlib.util.spec_from_file_location("morning_check_under_test", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class StandInState(TypedDict, total=False):
    sent: bool


def stand_in(step, lite, thread_id, resume_base=None):
    """The `build` of these cases: one node that posts one step to the runner and
    ends. A night that the token check let through reaches that node and is counted by the test server, as the first step of
    a real night would be."""
    def send(state):
        step("run-ledger", {})
        return {"sent": True}

    g = StateGraph(StandInState)
    g.add_node("stand_in", send)
    g.add_edge(START, "stand_in")
    g.add_edge("stand_in", END)
    return g


def launch(engine, args):
    """main_or_stopped of the engine file with the stand-in build: the process of `--launch` (what a command line of the
    engine's own file would run, with the stand-in in place of the build of a workflow file)."""
    return load(engine).main_or_stopped(args, build=stand_in, pick_up=lambda *a: None, ended=interpreter.ended)


def in_process(mc, token, args):
    """main_or_stopped of the module, on the stand-in build, with LITE_MCP_TOKEN set in a plain dict that stands for os.environ."""
    out, err, saved = io.StringIO(), io.StringIO(), os.environ
    os.environ = {**saved, "LITE_MCP_TOKEN": token}
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = mc.main_or_stopped(args, build=stand_in, pick_up=lambda *a: None, ended=interpreter.ended)
    except BaseException as e:  # argparse's SystemExit or a crash: the case fails, and the line names the class only
        rc = f"raised-{type(e).__name__}"
    finally:
        os.environ = saved
    return rc, out.getvalue(), err.getvalue()


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def refusals(engine):
    """The refusal cases against the engine file `engine`; exit 0 only when all REFUSAL_CASES pass."""
    mc = load(engine)
    d = lab_folder("lg-token-shape-")
    (d / "key").write_text("test-runner-key", encoding="utf-8")
    (d / "request.json").write_text(json.dumps({"window_end": "2026-12-02T06:00:00Z"}), encoding="utf-8")
    (d / "approval.json").write_text("{}", encoding="utf-8")
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Counter)
    srv.count = 0
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_address[1]}"
    common = ["--runner", url, "--key-file", str(d / "key"), "--steps", str(t.ROOT / "engines" / "step-runner" /
              "steps.json"), "--lite-url", url + "/mcp"]
    run = lambda name, cp: ["run", "--thread", f"ts-{name}", "--checkpoints", str(cp), *common,  # noqa: E731
                            "--request", str(d / "request.json")]
    results = []
    try:
        for name, token in FORMS.items():
            cp, before = d / f"cp-{name}.sqlite", srv.count
            ok, why = refusal(*in_process(mc, token, run(name, cp)))
            sent, made = srv.count - before, cp.exists()
            results.append(flag(f"refused-{name}", ok and sent == 0 and not made,
                                f"{why} requests={sent} checkpoint_file={made}"))
        cp, before, token = d / "cp-cap.sqlite", srv.count, long_token(CAP)
        rc, out, err = in_process(mc, token, run("cap", cp))
        line = out.strip().splitlines()[-1:] if out.strip() else []
        results.append(flag("cap-taken", len(token) == CAP and line != [json.dumps({"stopped": REFUSED})]
                            and cp.exists(), f"rc={rc} length={len(token)} refused={line == [json.dumps({'stopped': REFUSED})]} "
                            f"checkpoint_file={cp.exists()} requests={srv.count - before}"))
        outputs = []
        for name, size in (("refused-over-cap", CAP + 1), ("refused-1mb", 1 << 20)):
            token, cp, before = long_token(size), d / f"cp-{name}.sqlite", srv.count
            started = time.monotonic()
            rc, out, err = in_process(mc, token, run(name, cp))
            took = time.monotonic() - started
            ok, why = refusal(rc, out, err)
            sent, made = srv.count - before, cp.exists()
            outputs.append((token, out + err))
            results.append(flag(name, ok and len(token) == size and sent == 0 and not made and took < 10,
                                f"{why} length={len(token)} requests={sent} checkpoint_file={made} seconds={took:.2f}"))
        found = [len(token) for token, text in outputs if sliced(token, text)]
        results.append(flag("over-cap-no-part", len(outputs) == 2 and not found,
                            f"no part of {len(outputs) - len(found)} of {len(outputs)} long tokens out; part out for "
                            f"lengths {found}"))
        cp, before = d / "cp-env.sqlite", srv.count
        p = subprocess.run([sys.executable, str(Path(__file__).resolve()), "--launch", str(engine), *run("env", cp)],
                           capture_output=True, text=True, timeout=120,
                           env={**os.environ, "LITE_MCP_TOKEN": FORMS["two-lines"]})
        ok, why = refusal(p.returncode, p.stdout, p.stderr)
        sent, made = srv.count - before, cp.exists()
        results.append(flag("refused-from-the-environment", ok and sent == 0 and not made,
                            f"{why} requests={sent} checkpoint_file={made}"))
        cp, port = d / "cp-there.sqlite", free_port()
        cp.write_bytes(b"")
        resume = ["resume", "--thread", "ts-there", "--checkpoints", str(cp), *common]
        commands = {"resume-approval": resume + ["--approval", str(d / "approval.json")], "resume": resume,
                    "resume-listen": resume + ["--listen", "--resume-url", f"http://127.0.0.1:{port}/lg"],
                    "state": ["state", "--thread", "ts-there", "--checkpoints", str(cp), "--lite-url", url + "/mcp"]}
        bad, before = [], srv.count
        for name, args in commands.items():
            ok, why = refusal(*in_process(mc, FORMS["two-lines"], args))
            if not ok:
                bad.append(f"{name}: {why}")
        with socket.socket() as s:
            listens = s.connect_ex(("127.0.0.1", port)) == 0
        sent, size = srv.count - before, cp.stat().st_size
        results.append(flag("refused-every-command", not bad and sent == 0 and size == 0 and not listens,
                            f"refused {len(commands) - len(bad)} of {len(commands)} {bad} requests={sent} "
                            f"checkpoint_bytes={size} listens={listens}"))
        cp = d / "cp-empty.sqlite"
        rc, out, err = in_process(mc, "", run("empty", cp))
        line = out.strip().splitlines()[-1:] if out.strip() else []
        results.append(flag("empty-token-goes-on", line != [json.dumps({"stopped": REFUSED})] and cp.exists(),
                            f"rc={rc} refused={line == [json.dumps({'stopped': REFUSED})]} checkpoint_file={cp.exists()} "
                            f"requests={srv.count - before - sent}"))
        (d / "replay.json").write_text("{}", encoding="utf-8")
        cp = d / "cp-replay.sqlite"
        rc, out, err = in_process(mc, FORMS["two-lines"], ["run", "--thread", "ts-replay", "--checkpoints", str(cp),
                                                           *common[:-2], "--lite-replay", str(d / "replay.json"),
                                                           "--request", str(d / "request.json")])
        line = out.strip().splitlines()[-1:] if out.strip() else []
        results.append(flag("replay-not-checked", line != [json.dumps({"stopped": REFUSED})] and cp.exists(),
                            f"rc={rc} refused={line == [json.dumps({'stopped': REFUSED})]} checkpoint_file={cp.exists()}"))
        results.append(echo_forms_hidden(mc))
        results.append(echo_in_object_hidden(mc))
    finally:
        srv.shutdown()
    return 0 if len(results) == REFUSAL_CASES and all(results) else 1


def echo_forms_hidden(mc):
    """FLAG line of one_line on an echo of a token of the rule in each form that it hides."""
    tok, bs = PART_A + "/+%=" + PART_B, chr(0x5C)
    every = lambda spell, text=tok: "".join(spell.format(ord(ch)) for ch in text)  # noqa: E731
    echoes = {"as-it-is": (tok, "[hidden]"), "upper-case": (tok.upper(), "[hidden]"),
              "repr": (repr(tok), "'[hidden]'"), "json": (json.dumps(tok), '"[hidden]"'),
              "json-slash": (tok.replace("/", bs + "/"), "[hidden]"),
              "json-plus": (tok.replace("+", bs + "u002B"), "[hidden]"),
              "json-every-character": (every(bs + "u{:04x}"), "[hidden]"),
              "json-every-character-upper": (every(bs + "u{:04X}"), "[hidden]"),
              "json-every-character-other-case": (every(bs + "u{:04x}", tok.swapcase()), "[hidden]"),
              "json-twice-slash": (tok.replace("/", bs + bs + "/"), "[hidden]"),
              "json-twice-plus": (tok.replace("+", bs + bs + "u002B"), "[hidden]"),
              "json-twice-every-character": (every(bs + bs + "u{:04x}"), "[hidden]"),
              "percent": (urllib.parse.quote(tok, safe=""), "[hidden]"),
              "percent-lower": (urllib.parse.quote(tok, safe="").lower(), "[hidden]"),
              "percent-every-character": (every("%{:02X}"), "[hidden]"),
              "percent-twice": (urllib.parse.quote(urllib.parse.quote(tok, safe=""), safe=""), "[hidden]")}
    missed = [name for name, (form, hidden) in echoes.items()
              if mc.one_line(f"Bearer {form} was refused", 300, tok) != f"Bearer {hidden} was refused"]
    return flag("echo-forms-hidden", not missed, f"{len(echoes) - len(missed)} of {len(echoes)} forms hidden; missed={missed}")


def echo_in_object_hidden(mc):
    """FLAG line of LiteMCP on an isError result whose text is not a string, through a stand-in OPENER (and json.loads for
    a tuple and bytes, which JSON cannot give)."""
    tok, bs = PART_A + "/+%=" + PART_B, chr(0x5C)

    def message(value, native=False):
        doc = {"jsonrpc": "2.0", "id": 1, "result": {"isError": True, "content": [{"type": "text", "text": value}]}}
        body = b"{}" if native else json.dumps(doc).encode("utf-8")
        saved = mc.OPENER, mc.json
        mc.OPENER = types.SimpleNamespace(open=lambda request, timeout=None: io.BytesIO(body))
        if native:
            mc.json = types.SimpleNamespace(dumps=json.dumps, loads=lambda text: doc)
        try:
            return mc.LiteMCP("http://127.0.0.1:9/mcp", tok)("list_servers", {}).get("message", "")
        finally:
            mc.OPENER, mc.json = saved

    echoes = {"as-it-is": tok, "json-slash": tok.replace("/", bs + "/"), "json-plus": tok.replace("+", bs + "u002B"),
              "json-twice-slash": tok.replace("/", bs + bs + "/"),
              "json-twice-plus": tok.replace("+", bs + bs + "u002B"),
              "percent-twice": urllib.parse.quote(urllib.parse.quote(tok, safe=""), safe="")}
    shapes = {"string": (lambda e: f"Bearer {e} was refused", False),
              "object": (lambda e: {"error": f"Bearer {e} was refused"}, False),
              "list": (lambda e: [f"Bearer {e} was refused"], False),
              "object-in-list": (lambda e: [{"detail": {"said": f"Bearer {e}"}}], False),
              "key": (lambda e: {f"Bearer {e}": 1}, False),
              "tuple": (lambda e: (f"Bearer {e}",), True),
              "bytes": (lambda e: f"Bearer {e}".encode("ascii"), True)}
    missed = []
    for shape, (make, native) in shapes.items():
        for form, echo in echoes.items():
            said = message(make(echo), native)
            if leaked(said) or "[hidden]" not in said:
                missed.append(f"{shape}/{form}")
    plain = {"error": "no token here", "n": [1, None, True, 1.5]}
    if message(plain) != mc.one_line(str(plain), 300, tok):
        missed.append("no-token-keeps-its-str")
    deep = deep_objects = past_the_stack = f"Bearer {tok}"
    for _ in range(40):
        deep, deep_objects = [deep], {"said": deep_objects}
    for _ in range(5000):
        past_the_stack = {"said": past_the_stack}
    bound = getattr(mc, "WALK_DEPTH", None)
    for name, value, native, depth in (("past-depth", deep, False, bound),
                                       ("past-depth-objects", deep_objects, False, bound),
                                       ("past-size", [f"Bearer {tok}"] * 20000, False, bound),
                                       ("past-the-stack", past_the_stack, True, bound),
                                       ("past-the-stack-with-no-depth-bound", past_the_stack, True, 10 ** 6)):
        mc.WALK_DEPTH = depth
        try:
            said = message(value, native)
        except RecursionError:
            said = "RecursionError"
        finally:
            mc.WALK_DEPTH = bound
        if leaked(said) or said != getattr(mc, "TEXT_TOO_BIG", None):
            missed.append(name)
    checks = len(shapes) * len(echoes) + 6
    return flag("echo-in-object-hidden", not missed, f"{checks - len(missed)} of {checks} hidden; missed={missed}")


def run_refusals(engine):
    """(exit code, passed, failed) of the refusal cases against `engine` in a process of their own."""
    p = subprocess.run([sys.executable, str(Path(__file__).resolve()), "--refusals", str(engine)], capture_output=True,
                       text=True, timeout=300)
    lines = [line for line in p.stdout.splitlines() if line.startswith("FLAG ")]
    return p.returncode, sum(" PASS:" in line for line in lines), sum(" FAIL:" in line for line in lines), lines


def rule_agrees(engine):
    """(agrees, detail): lite_token_refused of the engine file against the test's own copy of the rule on a list of
    inputs, and that copy against TOKEN_SHAPE of claude_cli, which must exist, give the same answer for every input (the
    cap of 1,024 characters included, #547) and have the same pattern as LITE_TOKEN_SHAPE, so a drift on a character
    that none of the inputs holds fails too."""
    mc = load(engine)
    allowed = set(range(0x21, 0x7F)) - {0x22, 0x27, 0x5C}
    rule = lambda s: bool(s) and len(s) <= CAP and all(ord(ch) in allowed for ch in s)  # noqa: E731
    shape = None
    try:
        sys.path.insert(0, str(t.ROOT / "engines" / "step-runner" / "agents"))
        import claude_cli
        shape = getattr(claude_cli, "TOKEN_SHAPE", None)
        imported = True
    except Exception:  # noqa: BLE001 - an import error fails the case
        imported = False
    inputs = ["", "a", GOOD, chr(0x21), chr(0x7E), chr(0x20), chr(0x7F), chr(0x80), PART_A + chr(0x5C) + PART_B,
              PART_A + chr(13) + chr(10) + PART_B, PART_A + chr(13) + PART_B, PART_A + chr(11) + PART_B,
              PART_A + chr(12) + PART_B, PART_A + chr(0xA0) + PART_B, PART_A + chr(0xAD) + PART_B,
              PART_A + chr(0xFEFF) + PART_B, PART_A + chr(0xFF21) + PART_B, chr(0x22), chr(0x27), chr(0x5C),
              chr(0x23), chr(0x26), chr(0x28), chr(0x5B), chr(0x5D), PART_A + chr(0x212A) + PART_B,
              PART_A + chr(0x131) + PART_B, PART_A + chr(0x17F) + PART_B, long_token(CAP), long_token(CAP + 1), *FORMS.values()]
    wrong = [i for i, s in enumerate(inputs) if (mc.lite_token_refused(s) is not None) != bool(s and not rule(s))]
    differ = [i for i, s in enumerate(inputs) if s and shape is not None and bool(shape.fullmatch(s)) != rule(s)]
    lite_shape = getattr(mc, "LITE_TOKEN_SHAPE", None)
    same_pattern = shape is not None and lite_shape is not None and shape.pattern == lite_shape.pattern
    compared = (f"TOKEN_SHAPE of claude_cli compared, {len(differ)} differ, same pattern={same_pattern}"
                if shape is not None else "claude_cli has no TOKEN_SHAPE")
    return (imported and shape is not None and not wrong and not differ and same_pattern and len(inputs) == 44,
            f"{len(inputs) - len(wrong)} of {len(inputs)} inputs as the rule; claude_cli imported={imported}; {compared}")


def rule_of_read_token():
    """The agreement of the engine file with the rule and with TOKEN_SHAPE of claude_cli (see rule_agrees)."""
    agrees, detail = rule_agrees(ENGINE_FILE)
    return flag("rule-of-read-token", agrees, detail)


class TokenLite(c.LiteServer):
    """The test Lite of test_checkpoints.py, which also counts the calls that carried the good token."""

    def do_POST(self):
        self.server.posts += 1
        if self.headers.get("Authorization") == "Bearer " + self.server.token:
            self.server.bearer += 1
        super().do_POST()


def good_token_night(d, port, token=GOOD, name="good-token-runs-the-night", thread="tsn"):
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), TokenLite)
    srv.answers, srv.calls, srv.bearer = t.lite_replay(NIGHT[thread]), d / f"calls-{thread}.jsonl", 0
    srv.token, srv.posts = token, 0
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    os.environ["LITE_MCP_TOKEN"] = token
    try:
        rc, st, err = c.command(d, port, "run", "--thread", thread, lite_url=f"http://127.0.0.1:{srv.server_address[1]}/")
    finally:
        os.environ.pop("LITE_MCP_TOKEN", None)
        srv.shutdown()
    return flag(name, rc == 0 and st.get("next") == ["wait_for_approval"] and srv.bearer == srv.posts > 0,
                f"rc={rc} next={st.get('next')} length={len(token)} bearer_calls={srv.bearer} of {srv.posts} "
                f"stopped={'stopped' in st}")


def changed(changes, text):
    """The text with each change made, or None when a change's text is not in it."""
    for old, new in changes:
        if old not in text:
            return None
        text = text.replace(old, new)
    return text


def plants_caught():
    source = ENGINE_FILE.read_text(encoding="utf-8")
    d = lab_folder("lg-token-plants-")
    missed, wrong = [], []
    for kind, items, want_fail in (("plant", PLANTS, True), ("control", CONTROLS, False)):
        for i, (description, changes) in enumerate(items):
            text = changed(changes, source)
            if text is None or text == source:
                (missed if want_fail else wrong).append(f"{description} (text not found)")
                continue
            # ROOT of a copy is parents[2] of its file (the repository root in the real layout). Keep each copy two
            # folders down in a folder of its own, so the temp folder that holds the checkpoints of the refusal cases
            # is not inside that ROOT (the refusal of a checkpoint inside the repository would stop them, #267).
            path = d / f"{kind}-{i}" / "engines" / "langgraph" / "morning_check.py"
            path.parent.mkdir(parents=True)
            path.write_text(text, encoding="utf-8")
            rc, passed, failed, _ = run_refusals(path)
            if want_fail and (rc == 0 or failed == 0) and rule_agrees(path)[0]:
                missed.append(description)
            if not want_fail and (rc != 0 or passed != REFUSAL_CASES):
                wrong.append(f"{description} (passed {passed}, failed {failed})")
            print(f"  {kind} {description}: exit {rc}, {passed} PASS, {failed} FAIL", flush=True)
    return flag("plants-caught", bool(PLANTS) and bool(CONTROLS) and not missed and not wrong,
                f"{len(PLANTS) - len(missed)} of {len(PLANTS)} plants fail the refusal cases, "
                f"{len(CONTROLS) - len(wrong)} of {len(CONTROLS)} controls pass; missed={missed} wrong={wrong}"
                + ("; PLANTS is empty" if not PLANTS else "") + ("; CONTROLS is empty" if not CONTROLS else ""))


# The cases of #620 for the finder of token_pattern: a token split by a run of format characters (Unicode category Cf) or
# written as escapes, the shapes of the cases of PR 634 in engines/morning-check/tests/test_mc_common.py. Each case takes
# the module, the path of its file and `only` (the time cases whose text starts with it) and gives (ok, detail).
SPLIT_TOKEN = "f1Tok" + ".en+Q7x9"
ZWSP = chr(0x200B)


def split_shapes(t):
    """The echoes of the token t that split_token_regex hides: split by format characters, raw or written, and written as
    escapes or %XX, in either letter case."""
    escaped = [f"\\u{ord(c):04x}" for c in t]
    return {
        "a raw zero width space in the middle": t[:5] + ZWSP + t[5:],
        "a raw zero width space between every two characters": ZWSP.join(t),
        "raw U+200D, U+FEFF and U+2060 in a run": (chr(0x200D) + chr(0xFEFF) + chr(0x2060)).join(t),
        "a literal \\u200b in the middle": t[:5] + "\\u200b" + t[5:],
        "a literal \\u200b between every two characters": "\\u200b".join(t),
        "a literal \\u200B in capital letters": "\\u200B".join(t),
        "the escapes of U+2060 and U+FEFF in a run": "\\u2060\\ufeff".join(t),
        "the escape of U+E0001 that one_line writes": "\\U000e0001".join(t),
        "the escape of U+E0001 in capital letters": "\\U000E0001".join(t),
        "the surrogates that JSON writes for U+E0001": "\\udb40\\udc01".join(t),
        "a raw character and each escape in one run": (ZWSP + "\\u200b\\udb40\\udc01\\U000e0001").join(t),
        "every character as \\u00XX": "".join(escaped),
        "every character as \\u00XX in capital letters": "".join(f"\\u{ord(c):04X}" for c in t),
        "some characters as \\u00XX": t[:3] + escaped[3] + t[4:7] + escaped[7] + t[8:],
        "\\u00XX with the escape of a format character between": "\\u200b".join(escaped),
        "URL-escaped as urllib.parse.quote writes it": urllib.parse.quote(t, safe=""),
        "every character as %XX": "".join(f"%{ord(c):02X}" for c in t),
        "every character as %xx in lower case": "".join(f"%{ord(c):02x}" for c in t),
        "%XX with a raw zero width space between": ZWSP.join(f"%{ord(c):02x}" for c in t),
        "split by a zero width space and URL-escaped": urllib.parse.quote(t[:5] + ZWSP + t[5:], safe=""),
        "%XX bytes of a zero width space between every two characters": "%E2%80%8B".join(t),
        "%XX bytes of U+E0001 and of U+00AD in a run": "%F3%A0%80%81%C2%AD".join(t),
        "the escape \\U0000200b in the middle": t[:5] + "\\U0000200b" + t[5:],
        "the escape \\U0000200B in capital letters between every two characters": "\\U0000200B".join(t),
        "every character as \\U000000XX": "".join(f"\\U{ord(c):08x}" for c in t),
        "\\U000000XX with the escape of a format character between": "\\U0000feff".join(f"\\U{ord(c):08x}" for c in t),
        "a character as the escape of its other letter case": t[:2] + "\\u0074" + t[3] + "\\u004b" + t[5:],
        "a character as the %XX of its other letter case": t[:2] + "%74" + t[3] + "%4B" + t[5:],
        "a character as the escape \\U00000074 of its other letter case": t[:2] + "\\U00000074" + t[3:],
    }


def hides(mc, text, token, hidden):
    """The names of the two finders of the engine (one_line, token_walked) whose answer for `text` is not the one with
    `hidden` in its place: one_line's of `hidden`, and the str of an object that holds `hidden`."""
    bad = []
    if mc.one_line(text, 2000, token) != mc.one_line(hidden, 2000):
        bad.append("one_line")
    if mc.token_walked({"m": [text]}, token) != str({"m": [hidden]}):
        bad.append("token_walked")
    return bad


def split_shapes_hidden(mc, path, only):
    t, missed = SPLIT_TOKEN, []
    for shape, echo in split_shapes(t).items():
        bad = hides(mc, f"bad {echo} given", t, "bad [hidden] given")
        missed += [f"{shape} ({'/'.join(bad)})"] if bad else []
    return not missed, f"{len(split_shapes(t)) - len(missed)} of {len(split_shapes(t))} shapes hidden; missed={missed}"


SLASH_TOKEN = "f1Tok/en+Q7x9"


def slash_shapes(t):
    """#698: the token with a slash, split by format characters and with the slash written as a backslash and a slash, as
    a JSON encoder that escapes the slash (PHP's json_encode) writes it. SLASH_TOKEN is a test value."""
    slash = "\\/"
    return {
        "the slash as \\/ and no run": t[:5] + slash + t[6:],
        "a raw zero width space, then the slash as \\/": t[:5] + ZWSP + slash + t[6:],
        "the slash as \\/, then a raw zero width space": t[:5] + slash + ZWSP + t[6:],
        "the escape \\u200b, then the slash as \\/ (what json_encode writes)": t[:5] + "\\u200b" + slash + t[6:],
        "a raw zero width space between every two characters and the slash as \\/": ZWSP.join(slash if c == "/" else c for c in t),
        "the surrogates of JSON, then the slash as \\/": t[:5] + "\\udb40\\udc01" + slash + t[6:],
        "%E2%80%8B, then the slash as \\/": t[:5] + "%E2%80%8B" + slash + t[6:],
        "every character as \\u00XX and the slash as \\/": "".join(slash if c == "/" else f"\\u{ord(c):04x}" for c in t),
        "every character as %XX and the slash as \\/": "".join(slash if c == "/" else f"%{ord(c):02x}" for c in t),
        # Review of PR 714, round 1: the two shapes that only the family of Unicode escapes reads with the slash as \/ (this
        # engine's own JSON forms read the one with no run, so a plant needs a run or the 8-digit escape).
        "every character as \\u00XX with \\u200b between and the slash as \\/":
            "\\u200b".join(slash if c == "/" else f"\\u{ord(c):04x}" for c in t),
        "every character as \\U000000XX and the slash as \\/": "".join(slash if c == "/" else f"\\U{ord(c):08x}" for c in t),
    }


def split_slash_shapes_hidden(mc, path, only):
    t, missed = SLASH_TOKEN, []
    for shape, echo in slash_shapes(t).items():
        bad = hides(mc, f"bad {echo} given", t, "bad [hidden] given")
        missed += [f"{shape} ({'/'.join(bad)})"] if bad else []
    return not missed, f"{len(slash_shapes(t)) - len(missed)} of {len(slash_shapes(t))} shapes hidden; missed={missed}"


# A token that starts with a slash and one that holds two. A copy that reads \/ only at the first slash of a token, or only
# between two of its characters, passes the token f1Tok/en+Q7x9 (review of PR 714, round 1).
SLASH_TOKENS = ("/en+Q7x9Tok", "f1/Tok/en")


def split_slash_tokens_hidden(mc, path, only):
    slash, missed, n = "\\/", [], 0
    for token in SLASH_TOKENS:
        echoes = {"each slash as \\/ and no run": token.replace("/", slash),
                  "each slash as \\/ and a raw zero width space between every two characters":
                      ZWSP.join(slash if c == "/" else c for c in token),
                  "each slash as \\/ and \\u200b between every two characters":
                      "\\u200b".join(slash if c == "/" else c for c in token),
                  "every character as %XX and each slash as \\/": "".join(slash if c == "/" else f"%{ord(c):02x}" for c in token)}
        for shape, echo in echoes.items():
            n += 1
            bad = hides(mc, f"bad {echo} given", token, "bad [hidden] given")
            missed += [f"{token} {shape} ({'/'.join(bad)})"] if bad else []
    return not missed, f"{n - len(missed)} of {n} shapes hidden; missed={missed}"


def split_slash_look_alike_kept(mc, path, only):
    # Two copies of \/, a backslash with no slash after it, a character between the backslash and the slash or in front of a
    # plain slash, and four backslashes before a slash are not the token. The split token written twice (\\u200b and \\/, or
    # URL-escaped twice) stays as written in this engine: it has no search of the text with one level undone (#698). That holds
    # for the two passes of an encoder that escapes the slash too (\\u200b and \\\/), which mc_common.py finds by reading a
    # backslash and a slash as a slash in that search.
    t = SLASH_TOKEN
    texts = ["f1Tok\\/\\/en+Q7x9", "f1Tok\\en+Q7x9", "f1Tok/\\en+Q7x9", "f1Tok:/en+Q7x9", "f1Tok\\\\\\\\/en+Q7x9",
             t[:5] + "\\\\u200b\\\\/" + t[6:], t[:5] + "\\\\u200b\\\\\\/" + t[6:], t[:5] + "\\\\\\/" + t[6:],
             urllib.parse.quote(urllib.parse.quote(t[:5] + ZWSP + t[5:], safe=""), safe="")]
    changed = [ascii(x) for x in texts if hides(mc, x, t, x)]
    return not changed, f"{len(texts) - len(changed)} of {len(texts)} texts kept; changed={changed}"


def split_look_alike_kept(mc, path, only):
    # An escape of a character that is not a format character, a character left out, a broken escape and a %XX of another
    # character stand where the token has its next character; a \u of 8 digits and a \U of 4 are no escape. The engine's
    # JSON forms read \U0066 as \u0066 (re.IGNORECASE), so a text that starts the token with it is not one of these.
    texts = ("f1Tok\\u0041.en+Q7x9", "f1To" + ZWSP + ".en+Q7x9", "f1Tok\\u200.en+Q7x9", "f1Tok%41.en+Q7x9",
             "f1Tok\\u000e0001.en+Q7x9", "f1Tok\\u0000200b.en+Q7x9", "f1Tok\\U200b.en+Q7x9", "f1Tok\\U0001.en+Q7x9")
    changed = [ascii(x) for x in texts if hides(mc, x, SPLIT_TOKEN, x)]
    return not changed, f"{len(texts) - len(changed)} of {len(texts)} texts kept; changed={changed}"


def split_next_to_kept(mc, path, only):
    # A run of format characters before or after the token is not a part of it, whatever the form of each.
    t, changed, n = SPLIT_TOKEN, [], 0
    echoes = {"split": t[:5] + ZWSP + t[5:], "u-escaped": "".join(f"\\u{ord(c):04x}" for c in t),
              "percent": "".join(f"%{ord(c):02x}" for c in t), "plain": t}
    for next_to in (ZWSP, ZWSP + chr(0xFEFF), "\\u200b", "\\U000e0001", "\\U0000200b", "\\udb40\\udc01", "%E2%80%8B"):
        for shape, echo in echoes.items():
            n += 1
            if hides(mc, f"bad {next_to}{echo}{next_to} given", t, f"bad {next_to}[hidden]{next_to} given"):
                changed.append(f"{ascii(next_to)}/{shape}")
    return not changed, f"{n - len(changed)} of {n} kept the text next to the token; changed={changed}"


def inside_a_form_echoes():
    """(name, token, echo): a split token whose first characters stand inside the written form of a format character, so
    a reader reads the form and not the token. The six of PR 634, then one for each distance back from the first
    character of the token to the start of the form, 1 to 11, each guarded only by the look-behind of that distance
    (#685 pins distance 10): \\u200b (6 characters) for 1 to 5, \\U000e0001 (10) for 6 to 9, the JSON surrogates of
    U+E0001 and its %XX bytes (12) for 10 and 11."""
    rows = [("634-u20", "0b3f9a2c7d", "\\u20" + "0b3" + ZWSP + "f9a2c7d"),
            ("634-U000e00", "01a2b3c4d5", "\\U000e00" + "01a2" + ZWSP + "b3c4d5"),
            ("634-percent", "8b3f9a2c7d", "%E2%80%" + "8b3f9" + ZWSP + "a2c7d"),
            ("634-backslash", "u200b3f9a2c", "\\" + "u200b3f" + ZWSP + "9a2c"),
            ("634-percent-lead", "%80%8b3f9a", "%E2" + "%80%8b3f" + ZWSP + "9a"),
            ("634-pair", "udc01b3f9a", "\\udb40\\" + "udc01b3" + ZWSP + "f9a")]
    forms = [(k, "\\u200b") for k in range(1, 6)] + [(k, "\\U000e0001") for k in range(6, 10)]
    forms += [(k, f) for k in (10, 11) for f in ("\\udb40\\udc01", "%F3%A0%80%81")]
    for k, form in forms:
        rows.append((f"distance-{k}-{form}", form[k:] + "Q1x9z", form + "Q1" + ZWSP + "x9z"))
    return rows


def split_start_inside_a_form_kept(mc, path, only):
    changed = [name for name, token, echo in inside_a_form_echoes() if hides(mc, f"bad {echo} given", token,
                                                                             f"bad {echo} given")]
    n = len(inside_a_form_echoes())
    return not changed, f"{n - len(changed)} of {n} texts kept; changed={changed}"


def split_same_as_mc_common(mc, path, only):
    """split_token_regex of the engine builds the pattern of split_token_regex of mc_common for each token, and
    token_pattern starts with it, so the engine hides every form that mc_common hides. The tokens are 8 shapes of PR 634
    and one token for each character of the token rule as its first character (c + "Q1x"), since INSIDE_A_UNIT acts on
    the first character only; INSIDE_A_UNIT, ESCAPE_U and ESCAPE_BIG_U of the two files are also compared as they are."""
    spec = importlib.util.spec_from_file_location("mc_common_for_token_split", t.ROOT / "engines" / "morning-check" /
                                                  "mc_common.py")
    mcc = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mcc)
    tokens = [SPLIT_TOKEN, SLASH_TOKEN, *SLASH_TOKENS, "/", "%80%8BQ1x", "0b3f9a2c7d", "u200b3f9a2c", "U000e0001Q1x", "a/b+c=d%e", "Z",
              long_token(CAP)]
    tokens += [chr(n) + "Q1x" for n in range(0x21, 0x7F) if mc.LITE_TOKEN_SHAPE.fullmatch(chr(n))]
    differ = [tok[:12] for tok in tokens if mc.split_token_regex(tok) != mcc.split_token_regex(tok)
              or not mc.token_pattern(tok).startswith(mcc.split_token_regex(tok) + "|")]
    same_units = mc.format_run_units() == mcc.format_run_units() and mc.inside_a_unit() == mcc.inside_a_unit()
    same_constants = [name for name in ("INSIDE_A_UNIT", "ESCAPE_U", "ESCAPE_BIG_U")
                      if getattr(mc, name) == getattr(mcc, name)]
    ok = not differ and same_units and len(same_constants) == 3
    return ok, (f"{len(tokens) - len(differ)} of {len(tokens)} tokens the same; differ={differ} units_same={same_units}"
                f" constants_same={same_constants}")


def split_time_cases():
    """(what, token, unit, characters, end): the time shapes of PR 634. Only the text with an end holds the token."""
    t, miss = SPLIT_TOKEN, SPLIT_TOKEN[:-1]
    return [
        ("each copy of a token prefix followed by 400 raw zero width spaces", t, miss + ZWSP * 400, 200_000, ""),
        ("each copy of a token prefix followed by 60 escapes", t, miss + "\\u200b" * 60, 200_000, ""),
        ("each copy of a token prefix followed by a mixed run", t,
         miss + (ZWSP + "\\u200b" + chr(0x2060) + "\\ufeff\\udb40\\udc01\\U000e0001") * 25, 200_000, ""),
        ("a run of \\ufeff escapes and a token that starts with f", t, "\\ufeff" * 33_333, 200_000, ""),
        ("a run of \\u200b escapes and a token that starts with b", "b1Tok.en+Q7x9", "\\u200b" * 33_333, 200_000, ""),
        ("a run of \\U000e0001 escapes and a token that starts with 1", "1Tok.en+Q7x9", "\\U000e0001" * 20_000, 200_000, ""),
        ("a run of surrogate pairs and a token that starts with 1", "1Tok.en+Q7x9", "\\udb40\\udc01" * 16_666, 200_000, ""),
        ("a run of %E2%80%8B and a token that starts with b", "b1Tok.en+Q7x9", "%E2%80%8B" * 22_222, 200_000, ""),
        ("the near miss of the token repeated", t, miss, 200_000, ""),
        ("plain text", t, "lorem ipsum dolor sit amet. ", 200_000, ""),
        ("400,000 characters of \\ufeff escapes", t, "\\ufeff" * 66_666, 400_000, ""),
        ("400,000 characters of the near miss repeated", t, miss, 400_000, ""),
        ("400,000 characters of \\u0066 escapes", t, "\\u0066" * 66_666, 400_000, ""),
        ("400,000 characters of %2566", t, "%2566" * 80_000, 400_000, ""),
        ("a run of \\u200b escapes and a token that starts with 0b", "0b3f9a2c7d", "\\u200b" * 33_333, 200_000, ""),
        ("a run of \\ufeff escapes and a token that starts with ff", "ff3a9c2d7b", "\\ufeff" * 33_333, 200_000, ""),
        ("a run of \\U0000200b escapes and a token that starts with 0b", "0b3f9a2c7d", "\\U0000200b" * 20_000, 200_000, ""),
        ("a run of \\U000e0001 escapes and a token that starts with 01", "01a2b3c4d5", "\\U000e0001" * 20_000, 200_000, ""),
        ("a run of %E2%80%8B and a token that starts with 8b", "8b3f9a2c7d", "%E2%80%8B" * 22_222, 200_000, ""),
        ("a run of surrogate pairs and a token that starts with 01", "01a2b3c4d5", "\\udb40\\udc01" * 16_666, 200_000, ""),
        ("a run of %F3%A0%80%81 and a token that starts with 81", "81a2b3c4d5", "%F3%A0%80%81" * 16_666, 200_000, ""),
        ("a run of \\U000e0001 escapes, a Q and the token 01Q", "01Q", "\\U000e0001" * 20_000, 200_000, "Q"),
        ("a run of \\u200b escapes and a token that starts with u200b", "u200b3f9a2c", "\\u200b" * 33_333, 200_000, ""),
        ("a run of \\u200b escapes and a token that starts with a backslash", "\\u200bQ1x", "\\u200b" * 33_333, 200_000, ""),
        ("a run of %E2%80%8B and a token that starts with %80%8B", "%80%8BQ1x", "%E2%80%8B" * 22_222, 200_000, ""),
        # #698: the slash written as \/ . The near miss of the slash token with \/ in it, alone and before a run, a run of \/
        # and a token that starts with a slash, and a long run of backslashes before a token that starts with a slash.
        ("the near miss of a token with its slash as \\/ repeated", SLASH_TOKEN, SLASH_TOKEN[:-1].replace("/", "\\/"), 200_000, ""),
        ("each copy of a near miss with its slash as \\/ followed by 60 escapes", SLASH_TOKEN,
         SLASH_TOKEN[:-1].replace("/", "\\/") + "\\u200b" * 60, 200_000, ""),
        ("a run of \\/ and a token that starts with a slash", "/en+Q7x9Tok", "\\/", 200_000, ""),
        # One run of 200,000 backslashes and a q (the text of 200,001 characters is the unit once). A way that reads the slash
        # after any number of backslashes (\\+/) reads the run to its end from each backslash, and takes the square of the
        # text (review of PR 714, round 1: runs of 20,000 took the square of the run only, 1.4 s, under the bar).
        ("a run of backslashes and a token that starts with a slash", "/en+Q7x9Tok", "\\" * 200_000 + "q", 200_001, ""),
    ]


# The child of split_time: it loads the engine file of argv[1], reads the cases on stdin and prints the CPU seconds of
# one search of token_pattern over each text, the pattern compiled first.
TIME_CHILD = """
import importlib.util, json, re, sys, time
spec = importlib.util.spec_from_file_location("morning_check_timed", sys.argv[1])
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
out = []
for token, unit, size, end in json.loads(sys.stdin.read()):
    text = (unit * (size // len(unit) + 1))[:size] + end
    pattern = re.compile(mod.token_pattern(token), re.IGNORECASE)
    start = time.process_time()
    found = pattern.search(text)
    out.append([time.process_time() - start, found is not None])
print(json.dumps(out))
"""


def split_time(mc, path, only):
    """A search that finds nothing takes CPU time in step with the text: under 2 s for each time shape of PR 634 at
    200,000 and 400,000 characters, and the child that runs them all ends within 10 s for each case."""
    cases = [c for c in split_time_cases() if c[0].startswith(only)]
    try:
        r = subprocess.run([sys.executable, "-I", "-c", TIME_CHILD, str(path)], capture_output=True,
                           input=json.dumps([c[1:] for c in cases]).encode("utf-8"), timeout=10 * len(cases))
    except subprocess.TimeoutExpired:
        return False, f"the child took over {10 * len(cases)} s for {len(cases)} cases"
    if r.returncode != 0:
        return False, "the child failed: " + r.stderr.decode("utf-8", "replace")[-200:]
    times = json.loads(r.stdout)
    slow = [f"{c[0]}: {s:.3f} s" for c, (s, _) in zip(cases, times) if s >= 2]
    # Only the text with an end holds the token: the plain token 01Q stands at the end of the last \\U000e0001 and the Q.
    found = [c[0] for c, (_, f) in zip(cases, times) if f != bool(c[4])]
    worst = max(times)[0] if times else 0.0
    return bool(cases) and not slow and not found, (f"{len(cases) - len(slow)} of {len(cases)} under 2 s CPU, the most "
                                                    f"{worst:.3f} s; slow={slow} found_not_as_expected={found}")


SPLIT_CASES = {"split-shapes-hidden": split_shapes_hidden, "split-look-alike-kept": split_look_alike_kept,
               "split-next-to-kept": split_next_to_kept, "split-start-inside-a-form-kept": split_start_inside_a_form_kept,
               "split-same-as-mc-common": split_same_as_mc_common, "split-time": split_time,
               "split-slash-shapes-hidden": split_slash_shapes_hidden, "split-slash-look-alike-kept": split_slash_look_alike_kept,
               "split-slash-tokens-hidden": split_slash_tokens_hidden}
LOOK_BEHINDS = 'for k in range(1, max(units)))\n'
# Each plant: (what it changes, [(text of morning_check.py, its replacement)], the case that must fail on the changed copy,
# with `:what` for the time cases whose text starts with what).
SPLIT_PLANTS = [
    (f"the look-behind of distance {k} left out", [(LOOK_BEHINDS, f"for k in range(1, max(units)) if k != {k})\n")],
     "split-start-inside-a-form-kept") for k in range(1, 12)
] + [
    ("the Cf strip dropped: no run of format characters between two characters",
     [('    run = "(?:" + format_run_unit() + ")*"\n', '    run = ""\n')], "split-shapes-hidden"),
    ("a raw format character is not part of a run",
     [('    units = {1: ["[" + "".join(re.escape(chr(c)) for c in chars) + "]"],\n', '    units = {1: ["(?!)"],\n')],
     "split-shapes-hidden"),
    ("the escape decode dropped for a format character up to U+FFFF",
     [('             6: [ESCAPE_U + hex_alternatives([f"{c:04x}" for c in chars if c <= 0xFFFF])],\n',
       '             6: ["(?!)"],\n')], "split-shapes-hidden"),
    ("the escape decode dropped for the 8 digits of a format character",
     [('             10: [ESCAPE_BIG_U + hex_alternatives([f"{c:08x}" for c in chars])]}\n', '             10: ["(?!)"]}\n')],
     "split-shapes-hidden"),
    ("the escape decode dropped for the JSON surrogates of a format character",
     [('        units[12] = [ESCAPE_U + f"{high:04x}" + ESCAPE_U + hex_alternatives(lows) for high, lows in sorted(pairs.items())]\n',
       "        units[12] = []\n")], "split-shapes-hidden"),
    ("the escape decode dropped for the %XX bytes of a format character",
     [('        units.setdefault(3 * size, []).append(hex_alternatives(codes))\n', "        pass\n")], "split-shapes-hidden"),
    ("the escape decode dropped for a character of the token (\\u00XX and \\U000000XX)",
     [('                ways += [rf"{ESCAPE_U}{ord(x):04x}", rf"{ESCAPE_BIG_U}{ord(x):08x}"]\n', "                pass\n")],
     "split-shapes-hidden"),
    ("the URL form dropped from the split finder", [("for ways in (unicode_ways, percent_ways)]", "for ways in (unicode_ways,)]")],
     "split-shapes-hidden"),
    ("the split finder left out of token_pattern",
     [('    return "|".join([split_token_regex(token)] + forms)\n', '    return "|".join(forms + [re.escape(token)])\n')],
     "split-shapes-hidden"),
    ("the escape of the other letter case dropped",
     [("    return [x for x in dict.fromkeys((c, c.lower(), c.upper())) if len(x) == 1]\n", "    return [c]\n")],
     "split-shapes-hidden"),
    ("any escape of 4 digits stands for a format character",
     [('             6: [ESCAPE_U + hex_alternatives([f"{c:04x}" for c in chars if c <= 0xFFFF])],\n',
       '             6: [ESCAPE_U + "[0-9a-f]{4}"],\n')], "split-look-alike-kept"),
    ("the u of an escape of 4 digits read in either letter case", [('ESCAPE_U = r"(?-i:\\\\u)"\n', 'ESCAPE_U = r"\\\\u"\n')],
     "split-look-alike-kept"),
    ("a run may stand after the last character of the token",
     [('    return re.escape(token) + "|" + "|".join(chains)\n',
       '    return re.escape(token) + "|" + "|".join(chain + run for chain in chains)\n')], "split-next-to-kept"),
    ("a run may stand before the first character of the token",
     [('    return re.escape(token) + "|" + "|".join(chains)\n',
       '    return re.escape(token) + "|" + "|".join(run + chain for chain in chains)\n')], "split-next-to-kept"),
    ("the mirror drifts: a percent sign no longer guarded", [('INSIDE_A_UNIT = frozenset("0123456789abcdefABCDEFuU%\\\\")',
                                                             'INSIDE_A_UNIT = frozenset("0123456789abcdefABCDEFuU\\\\")')],
     "split-same-as-mc-common"),
    ("the mirror drifts: c no longer guarded", [('INSIDE_A_UNIT = frozenset("0123456789abcdefABCDEFuU%\\\\")',
                                                'INSIDE_A_UNIT = frozenset("0123456789abdefABCDEFuU%\\\\")')],
     "split-same-as-mc-common"),
    ("the mirror drifts: 9 and E no longer guarded", [('INSIDE_A_UNIT = frozenset("0123456789abcdefABCDEFuU%\\\\")',
                                                       'INSIDE_A_UNIT = frozenset("012345678abcdefABCDFuU%\\\\")')],
     "split-same-as-mc-common"),
    ("the run is a repeat of a repeat",
     [('    run = "(?:" + format_run_unit() + ")*"\n', '    run = "(?:(?:" + format_run_unit() + ")+)*"\n')],
     "split-time:each copy of a token prefix followed by 400"),
    ("every look-behind left out", [(LOOK_BEHINDS, "for k in ())\n")],
     "split-time:a run of \\u200b escapes and a token that starts with 0b"),
    ("a match may start at the first character of a form",
     [('    return "(?!" + longer_than(1) + ")" + "".join(', '    return "".join(')],
     "split-time:a run of \\u200b escapes and a token that starts with a backslash"),
    # #698: the slash written as \/ .
    ("a slash is not looked for as \\/ in the family of escapes of Unicode",
     [('    ways = [plain_way(c, first)] + ([JSON_SLASH] if c == "/" else [])\n', "    ways = [plain_way(c, first)]\n")],
     "split-slash-shapes-hidden"),
    ("a slash is not looked for as \\/ in the family of %XX",
     [('    return ways if c == "%" else [plain_way(c, first)] + ([JSON_SLASH] if c == "/" else []) + ways\n',
       '    return ways if c == "%" else [plain_way(c, first)] + ways\n')],
     "split-slash-shapes-hidden"),
    ("any character before a slash reads as the backslash of \\/", [('JSON_SLASH = r"\\\\/"\n', 'JSON_SLASH = r".?/"\n')],
     "split-slash-look-alike-kept"),
    ("the slash is read after any number of backslashes", [('JSON_SLASH = r"\\\\/"\n', 'JSON_SLASH = r"\\\\+/"\n')],
     "split-time:a run of backslashes and a token that starts with a slash"),
    ("this copy of the way of a slash differs from the one of mc_common.py",
     [('JSON_SLASH = r"\\\\/"\n', 'JSON_SLASH = r"\\\\\\\\/"\n')], "split-same-as-mc-common"),
]


def split_cases(mc, path, only="", quiet=False):
    """The results of SPLIT_CASES on the module `mc` of the file `path`, one FLAG line each unless `quiet`."""
    results = {}
    for name, case in SPLIT_CASES.items():
        try:
            ok, detail = case(mc, path, only)
        except Exception as e:  # a planted copy may break a case: it fails, and the line names the class
            ok, detail = False, f"raised {type(e).__name__}"
        results[name] = flag(name, ok, detail) if not quiet else ok
    return results


def split_plants_caught():
    source = ENGINE_FILE.read_text(encoding="utf-8")
    d = lab_folder("lg-token-split-plants-")
    missed = []
    for i, (description, changes, case) in enumerate(SPLIT_PLANTS):
        name, _, only = case.partition(":")
        text = changed(changes, source)
        if text is None or text == source:
            missed.append(f"{description} (text not found)")
            continue
        path = d / f"split-plant-{i}" / "morning_check.py"
        path.parent.mkdir()
        path.write_text(text, encoding="utf-8")
        try:
            mod = load(path)
            ok, detail = SPLIT_CASES[name](mod, path, only)
        except Exception as e:  # the planted copy does not load or the case breaks: the plant is caught
            ok, detail = False, f"raised {type(e).__name__}"
        print(f"  split plant {description}: {name} {'PASS' if ok else 'FAIL'}", flush=True)
        if ok:
            missed.append(description)
    return flag("split-plants-caught", bool(SPLIT_PLANTS) and not missed,
                f"{len(SPLIT_PLANTS) - len(missed)} of {len(SPLIT_PLANTS)} plants fail their case; missed={missed}")


def main():
    rc, passed, failed, lines = run_refusals(ENGINE_FILE)
    for line in lines:
        print(line, flush=True)
    results = [flag("refusal-cases", rc == 0 and passed == REFUSAL_CASES and failed == 0,
                    f"{passed} of {REFUSAL_CASES} pass, {failed} fail, exit {rc}"), rule_of_read_token()]
    d = lab_folder("lg-token-night-")
    runner, port = c.start(d)
    if runner is None:
        results.append(flag("good-token-runs-the-night", False, "the runner did not answer /health"))
        results.append(flag("cap-token-reaches-lite", False, "the runner did not answer /health"))
    else:
        try:
            results.append(good_token_night(d, port))
            results.append(good_token_night(d, port, long_token(CAP), "cap-token-reaches-lite", "tsc"))
        finally:
            runner.terminate()
            runner.wait(timeout=15)
    results.append(plants_caught())
    results += list(split_cases(load(ENGINE_FILE), ENGINE_FILE).values())
    results.append(split_plants_caught())
    return 0 if len(results) == 6 + len(SPLIT_CASES) and all(results) else 1


MADE_FOLDERS = []


def lab_folder(prefix):
    """A temp folder that run_and_clean removes when the run ends."""
    made = Path(tempfile.mkdtemp(prefix=prefix))
    MADE_FOLDERS.append(made)
    return made


def run_and_clean(run, *args, keep_failed=True):
    """Runs run(*args) and removes the folders that lab_folder made once it ends. A run that fails (a result that is not 0, or an
    exception) keeps them and prints their paths, so the failure can be read."""
    code = 1
    try:
        code = run(*args)
        return code
    finally:
        keep = bool(code) and keep_failed
        for made in MADE_FOLDERS:
            if keep:
                print(f"FLAG kept the folder of the failed run: {made}", file=sys.stderr)
            else:
                shutil.rmtree(made, ignore_errors=True)
        MADE_FOLDERS.clear()


if __name__ == "__main__":
    if sys.argv[1:2] == ["--refusals"]:
        sys.exit(run_and_clean(refusals, Path(sys.argv[2]), keep_failed=False))
    if sys.argv[1:2] == ["--launch"]:
        sys.exit(launch(Path(sys.argv[2]), sys.argv[3:]))
    sys.exit(run_and_clean(main))
