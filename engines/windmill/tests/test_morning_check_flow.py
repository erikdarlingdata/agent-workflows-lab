"""Test of the Windmill wiring of the morning check: the rules of the built flows, their planted defects, and the fake Lite. One of the files of the flow test (#720), which share flow_support.py.

    python engines/windmill/tests/test_morning_check_flow.py

The checks, the fake servers and the data are in flow_support.py. Windmill is not started. Standard library only.
"""

import ast
import hmac
import json
import os
import re
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from flow_support import (
    ADDRESS,
    BUILT_FILES,
    CONFIG,
    FLOW_DIR,
    FLOW_TEST_PREFIX,
    HERE,
    LoopbackServer,
    NO_PROXY,
    PLANT_PARTS,
    PUSH_PLANTS,
    ROOT,
    STEPS,
    WINDMILL,
    built_flow,
    credential_problems,
    expression_problems,
    inline_file,
    load,
    module,
    modules_of,
    plant_part_files,
    plant_part_problems,
    plant,
    plants_of_part,
    set_expr,
    step_of,
)


SCHEDULE = json.loads((WINDMILL / "f" / "lab" / "morning_check_daily.schedule.json").read_text(encoding="utf-8"))


def schedule_problems(schedule=None, flow=None):
    schedule = SCHEDULE if schedule is None else schedule
    flow = built_flow("morning-check") if flow is None else flow
    problems = []
    # PR 279 review L1: every key of the args is an input of the built flow. A renamed run input would leave the schedule
    # sending a key the flow does not read, and run_window.py reads a missing trigger as manual.
    inputs = flow["schema"]["properties"]
    problems += [f"the schedule sends {key!r}, which is not an input of the built flow" for key in schedule.get("args", {}) if key not in inputs]
    # #148 part 9 step L5b: the time is the config's own.
    hour, minute = CONFIG["schedule_at_utc"].split(":")
    want = {"schedule": f"0 {int(minute)} {int(hour)} * * *", "timezone": "UTC", "script_path": "f/lab/morning_check", "is_flow": True,
            "args": {"trigger": "schedule"}, "enabled": False}
    if schedule != want:
        problems.append(f"the schedule is {schedule} and not {want}")
    return problems


# Windmill writes this one into the schema of each flow. It names a standard, not a system.
ALLOWED_ADDRESSES = {"https://json-schema.org/draft/2020-12/schema", "https://github.com/windmill-labs/windmill/releases/download/v1.899.0/windmill-amd64"}


# The SHA-256 of windmill-amd64 in the release v1.899.0, which the setup of the README checks the download against (#669).
# It is a public hash of a public file, and no key. Any other run of 32 or more hex digits is still refused.
ALLOWED_HASHES = {"7cdc719b3a03836fcb9034fd2e39003ad9b7e63ec1800599d9cc75d8d218f089"}


# The fakes of these tests listen on this machine only, so their files may name the loopback address. The README names it
# as the address of the server of a lab instance (#495). test_workflow_rows.py compares the resume links of those fakes.
LOOPBACK_FILES = {"fake_lite.py", "flow_support.py", "README.md", "test_workflow_rows.py", "test_oncall_rows.py"}


def is_flow_test_file(path):
    return path.name.startswith(FLOW_TEST_PREFIX) or path.name == "flow_support.py"


# The shared fixture of the list_servers text (#7) holds generated texts, each with the test token in upper case or in a form of
# it beside letters and digits, so a run of 32 letters and digits in both cases is in it by construction. The token is a test
# value (LIST_TOKEN), not a key. The key-like scan still runs on the file, twice on each line (key_like_texts_beside_token): once
# with the token and its forms taken out, and once with each form cut to its edges (edges_of, for a key that shares characters
# with the token where they meet). So a key-shaped text that a later `--print` or an edit adds to the fixture is found. The addresses
# and the hex-run checks apply to the whole line.
TOKEN_FORM_FILES = {"list_servers_parity.json"}


LIST_TOKEN = "test-lite-token-632"


def token_forms(token):
    """The token as the fixture writes it, as a pattern for a search in any letter case: as it is, as \\uXXXX escapes (a JSON
    file writes each backslash twice, and a text inside a text twice more), as %XX, and as %25XX (the %XX form written again)."""
    return [re.escape(token), "".join(rf"\\+u00{ord(c):02x}" for c in token), "".join(f"%{ord(c):02x}" for c in token),
            "".join(f"%25{ord(c):02x}" for c in token)]


TOKEN_FORMS = re.compile("|".join(token_forms(LIST_TOKEN)), re.IGNORECASE)


TOKEN_EDGE = 5  # how many characters of a token form stay beside it in the second scan (#137)


def edge_dashes(piece):
    return re.sub(r"[A-Za-z0-9+_=-]", "-", piece)


def edges_of(m):
    """What the second scan leaves of one token form: its first and last TOKEN_EDGE characters as dashes, with a space between
    them. Each piece comes with the index in the line of its first character, None for the space.

    A key that shares 1 to 5 characters with the token where they meet (it starts with the last k characters of the token, or ends
    with its first k) loses those characters when the whole form is taken out, falls under the 32 floor, and is not found by the
    first scan (#137). The edges keep the length of those characters, as dashes: a dash is a key character with no case and no
    digit, so the token adds nothing to the case and digit check of the text beside it (a run of x after the token in the fixture
    is no key). The space keeps the token itself from joining the text on either side into one run. A run of 27 to 31 key
    characters with both cases and a digit, right beside a form, reaches 32 with the dashes: it is a problem, and its text starts
    (or ends) with them."""
    form = m.group()
    return [(edge_dashes(form[:TOKEN_EDGE]), m.start()), (" ", None), (edge_dashes(form[-TOKEN_EDGE:]), m.end() - TOKEN_EDGE)]


def rewrite_token_forms(line, replace):
    """The line with each token form swapped for the pieces replace(match) gives, and for each character of the result the
    index of the character it came from in the line (-1 for one the swap added)."""
    text, origin, at = [], [], 0
    for m in TOKEN_FORMS.finditer(line):
        text.append(line[at:m.start()])
        origin.extend(range(at, m.start()))
        for piece, start in replace(m):
            text.append(piece)
            origin.extend(range(start, start + len(piece)) if start is not None else [-1] * len(piece))
        at = m.end()
    text.append(line[at:])
    origin.extend(range(at, len(line)))
    return "".join(text), origin


LONG_TOKEN = re.compile(r"[A-Za-z0-9+_=-]{32,}")


def is_key_like(text):
    return bool(re.search(r"[a-z]", text) and re.search(r"[A-Z]", text) and re.search(r"\d", text))


def key_like_texts(text):
    """The runs of 32 or more key characters in the text that have both cases and a digit."""
    return [t for t in LONG_TOKEN.findall(text) if is_key_like(t)]


def key_like_spans(line, replace):
    """Each key-like text of the line after the swap, with the first and last index of the line that it covers."""
    text, origin = rewrite_token_forms(line, replace)
    return [(m.group(), origin[m.start()], origin[m.end() - 1]) for m in LONG_TOKEN.finditer(text) if is_key_like(m.group())]


def key_like_texts_beside_token(line):
    """The key-like texts of a line of a token-form file, found by either scan: the line with the token forms taken out, and
    the line with each form cut to its edges. A key that touches a token form is in both scans, as texts of different
    lengths (the first holds the characters after the form, the second holds the dashes), so a hit of the second scan is
    dropped when the part of the line it covers overlaps a hit of the first (#123). Two keys with only a token form between
    them are one run in the first scan and are one text."""
    first = key_like_spans(line, lambda m: [])
    second = key_like_spans(line, edges_of)
    return [t for t, _, _ in first] + [t for t, s, e in second if not any(s <= fe and fs <= e for _, fs, fe in first)]


HEX_RUN = re.compile(r"\b[0-9A-Fa-f]{32,}\b")


def file_problems(paths):
    """An address or a text that looks like a key in the files. A key-like text has 32 or more letters and digits with both
    cases and a digit in it, or is a run of 32 or more hex digits."""
    problems = []
    for path in paths:
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            seen = line
            for allowed in ALLOWED_ADDRESSES | ALLOWED_HASHES:
                seen = seen.replace(allowed, "")
            if path.name in LOOPBACK_FILES or is_flow_test_file(path):
                seen = seen.replace("http://127.0.0.1", "").replace("127.0.0.1", "")
            if is_flow_test_file(path) and re.match(r"\s*(ADDRESS|ALLOWED_ADDRESSES|ALLOWED_HASHES|LOOPBACK_FILES|LONG_TOKEN|HEX_RUN) = ", line):
                continue
            where = f"{path.relative_to(ROOT)}:{number}"
            if ADDRESS.search(seen):
                problems.append(f"{where} names an address: {line.strip()[:100]}")
            for token in key_like_texts_beside_token(seen) if path.name in TOKEN_FORM_FILES else key_like_texts(seen):
                problems.append(f"{where} holds a key-like text: {token[:6]}...")
            if HEX_RUN.search(seen):
                problems.append(f"{where} holds a run of hex digits like a key")
    return problems


def built_modules(modules):
    """Every module of a flow that workflow_flow.py built, with those inside a branch or a loop."""
    for m in modules:
        yield m
        v = m["value"]
        arms = [b["modules"] for b in v["branches"]] + [v["default"]] if v["type"] == "branchone" else [v.get("modules", [])]
        for arm in arms:
            yield from built_modules(arm)


def windmill_files():
    return sorted(p for p in WINDMILL.rglob("*") if p.is_file() and "__pycache__" not in p.parts)


CONTAINERS = ("branchone", "forloopflow", "whileloopflow")


def python_module_problems(flow):
    """Every module that is not a container runs Python from a file beside the flow."""
    problems = []
    for m in built_modules(flow["value"]["modules"]):
        value = m["value"]
        if value["type"] not in CONTAINERS and ((value["type"], value.get("language")) != ("rawscript", "python3") or inline_file(m) is None):
            problems.append(f"{m['id']} does not run Python from a file beside the flow")
    return problems


def step_problems(flow):
    """The runner steps of the flow that steps.json does not name."""
    steps = {step_of(p[0]["module"]) for p in modules_of(flow).values()} - {None}
    return [f"step {s} is not in steps.json" for s in sorted(steps - set(STEPS))]


def wait_problems(flow, waits):
    """Only wait_for_approval suspends, it suspends for the limit of the approval plus one minute, it sits in a loop, and decide
    comes only after that loop ends. A flow with no wait (waits false) has no module that suspends."""
    found, problems = modules_of(flow), []
    suspending = sorted(mid for mid, places in found.items() for p in places if p["module"].get("suspend"))
    if suspending != (["wait_for_approval"] if waits else []):
        problems.append(f"the modules that suspend are {suspending}")
    if waits and "wait_for_approval" in found:
        if found["wait_for_approval"][0]["module"].get("suspend", {}).get("timeout") != 7260:
            problems.append("the wait does not last 7260 seconds")
        arm = found["wait_for_approval"][0]["around"][-1]
        if arm[1] != "loop":
            problems.append("wait_for_approval is not in a loop")
        elif "decide" not in found or any(p["start"] < found[arm[0]][0]["end"] for p in found["decide"]):
            problems.append("decide is missing or runs before the wait loop ends")
    return problems


def move_to_front(flow, mid):
    place = modules_of(flow)[mid][0]
    place["siblings"].remove(place["module"])
    place["siblings"].insert(0, place["module"])


def add_suspend(flow, mid):
    module(flow, mid)["suspend"] = {"required_events": 1, "timeout": 7260, "continue_on_disapprove_timeout": True}


# (what is planted, a change of the built morning-check flow, the check that must find it)
BUILT_RULE_PLANTS = [
    ("an expression with return", lambda f: set_expr(f, "listed", "body", "(() => { return { list: [] }; })()"), expression_problems),
    ("n8n syntax left in", lambda f: set_expr(f, "to_gate_now", "value", "({ now: $json.now })"), expression_problems),
    ("the item of a loop read outside every loop", lambda f: set_expr(f, "listed", "body", "({ server: flow_input.iter.value })"),
     expression_problems),
    ("a runner key written into the flow", lambda f: module(f, "gate")["value"]["input_transforms"]["runner_key"].update(
        value="test-key-not-a-variable"), credential_problems),
    ("an address in a static input", lambda f: module(f, "list")["value"]["input_transforms"]["lite_url"].update(
        value="http://127.0.0.1:5151/"), credential_problems),
    ("an address written in an expression", lambda f: set_expr(f, "list", "arguments", "({ url: 'http://127.0.0.1:5151/' })"),
     credential_problems),
    ("a step that steps.json does not name", lambda f: module(f, "gate")["value"]["input_transforms"]["step"].update(
        value="no-such-step"), step_problems),
    ("a module that runs JavaScript", lambda f: module(f, "gate")["value"].update(language="deno"), python_module_problems),
    ("a module with its script written into the flow", lambda f: module(f, "gate")["value"].update(content="print(1)"),
     python_module_problems),
    ("a wait that lasts one minute less", lambda f: module(f, "wait_for_approval")["suspend"].update(timeout=7200),
     lambda f: wait_problems(f, True)),
    ("a wait that does not suspend", lambda f: module(f, "wait_for_approval").pop("suspend"), lambda f: wait_problems(f, True)),
    ("a second module that suspends", lambda f: add_suspend(f, "decide"), lambda f: wait_problems(f, True)),
    ("decide moved before the wait", lambda f: move_to_front(f, "decide"), lambda f: wait_problems(f, True)),
]


# The values that the setup of the README gives the server (#495). Windmill's own default for SERVER_BIND_ADDR is in no file
# of this repository, so the setup names the loopback address, a port, and a base URL at that address and port.
README_BASE_URL = re.compile(r"`BASE_URL` and `BASE_INTERNAL_URL` are then `" + re.escape("http://127.0.0.1") + r":(\d+)`")


def readme_setup_problems(text):
    """What the step of the setup that starts the server leaves out: SERVER_BIND_ADDR=127.0.0.1, a PORT, and BASE_URL and
    BASE_INTERNAL_URL at the loopback address and that port."""
    setup = text.split("## Set up a lab instance", 1)[-1].split("\n## ", 1)[0]
    start = next((line for line in setup.splitlines() if "MODE=server" in line), "")
    problems = []
    if "`SERVER_BIND_ADDR=127.0.0.1`" not in start:
        problems.append("the server is not given SERVER_BIND_ADDR=127.0.0.1")
    port = re.search(r"`PORT=(\d+)`", start)
    base = README_BASE_URL.search(start)
    if not port:
        problems.append("the server is not given a PORT")
    if not base or (port and base.group(1) != port.group(1)):
        problems.append("BASE_URL and BASE_INTERNAL_URL are not given as the loopback address at the PORT of the server")
    return problems


# ---- the tests ----

class TheFlow(unittest.TestCase):
    def test_the_steps_of_every_built_flow_are_in_steps_json(self):
        for name in BUILT_FILES:
            with self.subTest(flow=name):
                flow = built_flow(name)
                self.assertEqual(step_problems(flow), [])
                self.assertTrue({step_of(p[0]["module"]) for p in modules_of(flow).values()} - {None} <= set(STEPS))

    def test_the_wait_lasts_the_limit_of_the_approval_plus_one_minute(self):
        self.assertEqual(module(built_flow("morning-check"), "wait_for_approval")["suspend"]["timeout"], 7260)

    def test_only_wait_for_approval_suspends_and_decide_comes_after_the_wait_loop(self):
        for name in BUILT_FILES:
            with self.subTest(flow=name):
                self.assertEqual(wait_problems(built_flow(name), name == "morning-check"), [])

    def test_every_built_flow_follows_the_rules_of_expressions_and_credentials(self):
        for name in BUILT_FILES:
            flow = built_flow(name)
            for check in (expression_problems, credential_problems):
                with self.subTest(flow=name, check=check.__name__):
                    self.assertEqual(check(flow), [])

    def test_every_inline_script_is_beside_the_flow_and_uses_the_standard_library_only(self):
        # Each script beside the flow must be run by a flow that workflow_flow.py builds (#148 part 9), so a script that
        # nothing runs is still found.
        used = set()
        for name in BUILT_FILES:
            used |= {inline_file(m) for m in built_modules(built_flow(name)["value"]["modules"])} - {None}
        beside = {p.name for p in FLOW_DIR.glob("*.py")}
        self.assertEqual(used, beside)
        for name in sorted(beside):
            tree = ast.parse((FLOW_DIR / name).read_text(encoding="utf-8"))
            roots = {a.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
            roots |= {n.module.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module}
            with self.subTest(script=name):
                self.assertTrue(roots <= set(sys.stdlib_module_names), roots - set(sys.stdlib_module_names))
                self.assertIn("main", {n.name for n in tree.body if isinstance(n, ast.FunctionDef)})

    def test_every_module_runs_python_from_a_file_beside_the_flow(self):
        for name in BUILT_FILES:
            with self.subTest(flow=name):
                self.assertEqual(python_module_problems(built_flow(name)), [])

    def test_the_files_of_the_wiring_name_no_address_and_hold_no_key(self):
        self.assertEqual(file_problems(windmill_files()), [])

    def test_the_setup_gives_the_server_the_loopback_address_a_port_and_a_base_url_at_both(self):
        # #495: the setup named SERVER_BIND_ADDR and PORT with no value.
        text = (WINDMILL / "README.md").read_text(encoding="utf-8")
        self.assertEqual(readme_setup_problems(text), [])
        line = next(line for line in text.splitlines() if "MODE=server" in line)
        plants = [
            ("the values left out, as before #495", lambda s: re.sub(r"`SERVER_BIND_ADDR=[^`]*`", "`SERVER_BIND_ADDR`", s)),
            # The address of every interface, written so that the file check reads no address here.
            ("every interface", lambda s: s.replace("SERVER_BIND_ADDR=127.0.0.1", "SERVER_BIND_ADDR=" + ".".join("0000"))),
            ("a base URL at another port", lambda s: s.replace("are then `http://127.0.0.1:8011`", "are then `http://127.0.0.1:8000`")),
        ]
        for plant, change in plants:
            with self.subTest(plant=plant):
                self.assertNotEqual(readme_setup_problems(text.replace(line, change(line))), [])


class Plants(unittest.TestCase):
    def test_each_planted_defect_fails_its_check_on_the_built_flow(self):
        for name, change, check in BUILT_RULE_PLANTS:
            with self.subTest(plant=name):
                self.assertEqual(check(built_flow("morning-check")), [])
                self.assertNotEqual(check(plant(change, "morning-check")), [], f"{name} was not found")

    def test_a_suspending_module_in_a_flow_with_no_wait_fails(self):
        self.assertEqual(wait_problems(built_flow("effect"), False), [])
        self.assertNotEqual(wait_problems(plant(lambda f: add_suspend(f, "window"), "effect"), False), [])

    def test_a_schedule_that_is_switched_on_or_at_another_hour_fails(self):
        self.assertEqual(schedule_problems(), [])
        self.assertNotEqual(schedule_problems(dict(SCHEDULE, enabled=True)), [])
        self.assertNotEqual(schedule_problems(dict(SCHEDULE, schedule="0 0 6 * * *")), [])

    def test_a_run_input_renamed_in_the_workflow_file_fails_the_schedule_check(self):
        text = BUILT_FILES["morning-check"].read_text(encoding="utf-8")
        renamed = text.replace('"rerun", "trigger"]', '"rerun", "trigger_kind"]').replace('"$run.trigger"', '"$run.trigger_kind"')
        self.assertEqual(text.count('"$run.trigger"'), 1)
        self.assertNotEqual(renamed, text)
        flow = load(WINDMILL / "workflow_flow.py", "workflow_flow_for_the_schedule").build(json.loads(renamed))
        self.assertNotEqual(schedule_problems(flow=flow), [])
        self.assertEqual(schedule_problems(), [])

    def test_the_file_check_finds_an_address_and_a_key(self):
        with tempfile.TemporaryDirectory() as folder:
            bad = Path(folder) / "bad.py"
            bad.write_text("URL = 'htt" + "p://test-host." + "internal'\nKEY = '" + "Ab1" * 12 + "'\n", encoding="utf-8")
            with mock.patch.object(sys.modules[__name__], "ROOT", Path(folder)):
                found = file_problems([bad])
        self.assertTrue(any("names an address" in p for p in found), found)
        self.assertTrue(any("key-like" in p for p in found), found)

    def test_the_key_scan_of_the_list_servers_fixture_leaves_out_the_test_token_only(self):
        # #7: the fixture holds the test token in upper case beside letters. The scan takes the token and its forms out of each
        # line, so the file stays scanned: a key-shaped text added to it, or written beside the token, is still found.
        fixture = HERE / "list_servers_parity.json"
        self.assertEqual(file_problems([fixture]), [])
        key = "Zq9" * 12  # not hex digits, so only the key-like scan sees it
        for name, planted in (("alone", key), ("beside the token", LIST_TOKEN.upper() + key)):
            with self.subTest(planted=name), tempfile.TemporaryDirectory() as folder:
                copy = Path(folder) / fixture.name
                copy.write_text(fixture.read_text(encoding="utf-8") + '{"text":"' + planted + '"}\n', encoding="utf-8")
                with mock.patch.object(sys.modules[__name__], "ROOT", Path(folder)):
                    found = file_problems([copy])
                self.assertEqual(len(found), 1, found)
                self.assertIn("key-like", found[0])

    def test_the_key_scan_finds_a_key_that_shares_characters_with_the_token_where_they_meet(self):
        # #137: a 32-character key that starts with the last k characters of the token (right after the token's other
        # characters), or ends with its first k, loses those k characters when the whole token is taken out, and 32 - k are left.
        fixture = HERE / "list_servers_parity.json"
        for k in range(1, 6):
            rest = ("Zq9" * 12)[:32 - k]
            planted = {
                f"starts with the last {k}": LIST_TOKEN + rest,
                f"ends with the first {k}": rest + LIST_TOKEN,
                f"starts with the last {k}, token in capitals": LIST_TOKEN.upper() + rest,
            }
            for name, text in planted.items():
                with self.subTest(planted=name), tempfile.TemporaryDirectory() as folder:
                    copy = Path(folder) / fixture.name
                    copy.write_text('{"text":"' + text + '"}\n', encoding="utf-8")
                    with mock.patch.object(sys.modules[__name__], "ROOT", Path(folder)):
                        found = file_problems([copy])
                    self.assertEqual(len(found), 1, found)
                    self.assertIn("key-like", found[0])
        with tempfile.TemporaryDirectory() as folder:
            alone = Path(folder) / fixture.name
            alone.write_text('{"text":"' + LIST_TOKEN + '"}\n{"text":"' + LIST_TOKEN.upper() + '"}\n', encoding="utf-8")
            with mock.patch.object(sys.modules[__name__], "ROOT", Path(folder)):
                self.assertEqual(file_problems([alone]), [])

    def lines_found(self, text):
        fixture = HERE / "list_servers_parity.json"
        with tempfile.TemporaryDirectory() as folder:
            copy = Path(folder) / fixture.name
            copy.write_text('{"text":"' + text + '"}\n', encoding="utf-8")
            with mock.patch.object(sys.modules[__name__], "ROOT", Path(folder)):
                return file_problems([copy])

    def test_a_key_that_touches_a_token_is_reported_once(self):
        # #123 (310 review): the first scan holds the key and the characters after the token, the second holds the key and the
        # dashes of the token's edge. Those texts differ, and a substring test took them for two keys.
        key = ("Zq9" * 12)[:32]
        for name, text, count in (
            ("a key, the token, then 3 characters", key + LIST_TOKEN + "abc", 1),
            ("3 characters, the token, then a key", "abc" + LIST_TOKEN + key, 1),
            ("two keys with only the token between them", key + LIST_TOKEN + key, 1),
            ("two keys with a space each side of the token", key + " " + LIST_TOKEN + " " + key, 2),
        ):
            with self.subTest(planted=name):
                self.assertEqual(len(self.lines_found(text)), count, self.lines_found(text))

    def test_the_edge_of_the_token_is_five_characters_and_a_space(self):
        # #123 (310 review): TOKEN_EDGE 6 and an edge with no space between its two pieces each pass the cases above.
        run26, run27 = ("Zq9" * 9)[:26], ("Zq9" * 9)[:27]
        small = ("Zq9" * 4)[:12]
        # The edge is dashes, so it adds no case and no digit to the run beside it: 28 characters with no lower case, or with no
        # digit, stay no key with the 5 characters of the edge (an edge of x or of kept digits makes them one). An edge of 19 is
        # still dashes, so these rows pass with it: the rows of 26 characters below are what fail for it.
        no_lower, no_digit = "Z9" * 14, "Zq" * 14
        for name, text, count in (
            ("28 characters with no lower case after the token", LIST_TOKEN + no_lower, 0),
            ("28 characters with no lower case before the token", no_lower + LIST_TOKEN, 0),
            ("28 characters with no digit after the token", LIST_TOKEN + no_digit, 0),
            ("28 characters with no digit before the token", no_digit + LIST_TOKEN, 0),
            ("26 key characters after the token: 31 with the edge", LIST_TOKEN + run26, 0),
            ("26 key characters before the token: 31 with the edge", run26 + LIST_TOKEN, 0),
            ("27 key characters after the token: 32 with the edge", LIST_TOKEN + run27, 1),
            ("27 key characters before the token: 32 with the edge", run27 + LIST_TOKEN, 1),
            ("12 key characters on each side of the token: the space keeps them apart", small + LIST_TOKEN + small, 0),
        ):
            with self.subTest(planted=name):
                self.assertEqual(len(self.lines_found(text)), count, self.lines_found(text))


# (what is wrong with the plants files, the numbers in their names, the count of parts): each must be named by plant_part_problems.
PLANT_PART_PLANTS = [
    ("a part has no file", [1, 3], 3),
    ("the last part has no file after PLANT_PARTS grew", [1, 2, 3], 4),
    ("a file stays after PLANT_PARTS shrank", [1, 2, 3], 2),
    ("a copy of a part keeps its number", [1, 2, 2, 3], 3),
    ("a file of part 0", [0, 1, 2, 3], 3),
    ("there are no plants files", [], 3),
]


def plants_a_part_hands_over(test, path):
    """The plants that the part file at the path hands to check_push_plants when its test runs (#347), with the check swapped for one
    that keeps them and runs none. plants_of_part reads the number in the file name, so a body that hands over [], another part's
    plants or [:-1] is seen only here."""
    part = load(path, Path(path).stem)
    handed = []
    with mock.patch.object(part, "check_push_plants", lambda _test, plants: handed.extend(plants)):
        result = unittest.TestResult()
        unittest.defaultTestLoader.loadTestsFromModule(part).run(result)
    test.assertEqual((result.testsRun, result.errors, result.failures, result.skipped), (1, [], [], []), Path(path).name)
    return handed


class PlantParts(unittest.TestCase):
    """#720: the plants of push.py run in the files test_morning_check_flow_push_plants_<k>.py, each from the k in its name. A file
    left out, or two with one number, drops plants or runs them twice and every other case stays green."""

    def test_the_plants_files_beside_flow_support_are_the_parts_one_to_the_last_once_each(self):
        self.assertEqual(plant_part_problems(plant_part_files(HERE), PLANT_PARTS), [])
        self.assertEqual(plant_part_files(HERE), list(range(1, PLANT_PARTS + 1)))

    def test_each_plant_of_the_parts_is_named(self):
        self.assertEqual(plant_part_problems([1, 2, 3], 3), [])
        for name, numbers, parts in PLANT_PART_PLANTS:
            with self.subTest(plant=name):
                self.assertNotEqual(plant_part_problems(numbers, parts), [], name)

    def test_the_parts_run_every_push_plant_once_and_a_file_that_is_no_part_runs_none(self):
        # What each part's test hands over, not what its name selects (#347): a body that hands over [], another part's plants
        # or all but the last runs a plant in no part or in two.
        ran = [plant for k in range(1, PLANT_PARTS + 1)
               for plant in plants_a_part_hands_over(self, HERE / f"test_morning_check_flow_push_plants_{k}.py")]
        self.assertEqual(len(ran), len(PUSH_PLANTS))
        self.assertEqual(sorted(map(id, ran)), sorted(map(id, PUSH_PLANTS)))
        self.assertEqual(plants_of_part(HERE / "test_morning_check_flow_push_plants_x.py"), [])


class FakeLite(unittest.TestCase):
    def setUp(self):
        self.fake = load(HERE / "fake_lite.py", "fake_lite")
        self.token = "test-lite-token"
        night = self.fake.Night("2026-12-05T06:00:00Z")
        self.server = LoopbackServer(("127.0.0.1", 0), self.fake.make_handler(night, self.token, None))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/"
        patcher = mock.patch.dict(os.environ, NO_PROXY)
        patcher.start()
        self.addCleanup(patcher.stop)

    def call(self, tool, arguments, token=None):
        import urllib.error
        import urllib.request
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": arguments}}).encode()
        req = urllib.request.Request(self.url, body, {"Authorization": "Bearer " + (token or self.token), "Content-Type": "application/json"})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(req, timeout=10) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, None

    def test_a_call_without_the_token_gets_401(self):
        self.assertEqual(self.call("list_servers", {}, token="wrong")[0], 401)
        self.assertFalse(hmac.compare_digest("a", "b"))

    def test_an_unrecorded_tool_gets_an_error_that_names_it(self):
        code, doc = self.call("get_wait_stats", {"server_name": "fixture-a"})
        self.assertEqual(code, 200)
        self.assertIn("get_wait_stats", doc["error"]["message"])

    def test_the_night_has_one_server_that_fails_the_gate_and_two_findings_on_another(self):
        logs = json.loads(self.call("get_collection_log", {"server_name": "fixture-c", "collector_name": "blocked_process_report",
                                                           "as_of": "2026-12-05T06:00:00Z", "hours_back": 1})[1]["result"]["content"][0]["text"])
        self.assertEqual(logs["run_count"], 0)
        blocking = json.loads(self.call("get_blocked_process_reports", {"server_name": "fixture-a"})[1]["result"]["content"][0]["text"])
        self.assertEqual(blocking["reports_returned"], 2)
        quiet = json.loads(self.call("get_deadlocks", {"server_name": "fixture-b"})[1]["result"]["content"][0]["text"])
        self.assertEqual(quiet["status"], "empty")

    def test_the_regression_of_the_night_is_one_cost_row(self):
        # build_approvals takes only a row whose regression_reason holds cost (#340), and the full run's one request is this row.
        page = json.loads(self.call("get_query_store_regressions", {"server_name": "fixture-a", "hours_back": 24, "full_text": True})
                          [1]["result"]["content"][0]["text"])
        self.assertEqual([r.get("regression_reason") for r in page["regressions"]], ["cost"])


if __name__ == "__main__":
    unittest.main()
