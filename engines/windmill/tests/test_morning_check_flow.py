"""Test of the Windmill wiring of the morning check: the flow checks, their planted defects, wait_end and the fake Lite. One of the files of the flow test (#720), which share flow_support.py.

    python engines/windmill/tests/test_morning_check_flow.py

The checks, the fake servers and the data are in flow_support.py. Windmill is not started. Standard library only,
and the cases that run Node.js are skipped without node.
"""

import ast
import copy
import hmac
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from flow_support import (
    ADDRESS,
    CONFIG,
    FINISH_CASES,
    FLOW,
    FLOW_DIR,
    FLOW_TEST_PREFIX,
    HERE,
    HTTP,
    LoopbackServer,
    MCP,
    N8N,
    N8N_NODES,
    N8N_TO_WINDMILL,
    NO_PROXY,
    PLANT_PARTS,
    PLANTS,
    PUSH_PLANTS,
    ROOT,
    STEPS,
    WINDMILL,
    approval_problems,
    arm_problems,
    branch_problems,
    call_problems,
    credential_problems,
    expression_problems,
    finish_status_problems,
    inline_file,
    load,
    loop_problems,
    mapping_problems,
    module,
    modules_of,
    n8n_step,
    order_problems,
    plant,
    plant_part_files,
    plant_part_problems,
    plants_of_part,
    resume_loop_problems,
    retry_problems,
    set_expr,
    set_problems,
    step_of,
    stop_problems,
    tool_of,
    top_level_fields,
    transforms,
)


SCHEDULE = json.loads((WINDMILL / "f" / "lab" / "morning_check_daily.schedule.json").read_text(encoding="utf-8"))


def schedule_problems(flow=None, schedule=None):
    schedule = SCHEDULE if schedule is None else schedule
    problems = []
    cron = N8N_NODES["Every day at 07:00 UTC"]["parameters"]["rule"]["interval"][0]["expression"]
    hour, minute = CONFIG["schedule_at_utc"].split(":")
    if cron != f"{int(minute)} {int(hour)} * * *":
        problems.append(f"the n8n trigger runs at {cron}, not at {CONFIG['schedule_at_utc']} of the config")
    want = {"schedule": "0 " + cron, "timezone": N8N["settings"]["timezone"], "script_path": "f/lab/morning_check", "is_flow": True,
            "args": {"trigger": "schedule"}, "enabled": False}
    if schedule != want:
        problems.append(f"the schedule is {schedule} and not {want}")
    trigger = (flow or FLOW)["schema"]["properties"].get("trigger", {})
    if trigger.get("enum") != ["webhook", "schedule"] or trigger.get("default") != "webhook":
        problems.append("the flow input trigger is not webhook by default, with schedule for the schedule")
    return problems


CHECKS = [mapping_problems, order_problems, loop_problems, arm_problems, branch_problems, call_problems, set_problems,
          stop_problems, retry_problems, approval_problems, resume_loop_problems, expression_problems, credential_problems,
          schedule_problems]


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
# value (LIST_TOKEN), not a key. The key-like scan still runs on the file, on each line with the token and its forms taken out
# (token_free), so a key-shaped text that a later `--print` or an edit adds to the fixture is found. The addresses and the
# hex-run checks apply to the whole line.
TOKEN_FORM_FILES = {"list_servers_parity.json"}


LIST_TOKEN = "test-lite-token-632"


def token_forms(token):
    """The token as the fixture writes it, as a pattern for a search in any letter case: as it is, as \\uXXXX escapes (a JSON
    file writes each backslash twice, and a text inside a text twice more), as %XX, and as %25XX (the %XX form written again)."""
    return [re.escape(token), "".join(rf"\\+u00{ord(c):02x}" for c in token), "".join(f"%{ord(c):02x}" for c in token),
            "".join(f"%25{ord(c):02x}" for c in token)]


TOKEN_FORMS = re.compile("|".join(token_forms(LIST_TOKEN)), re.IGNORECASE)


def token_free(line):
    """The line with the test token and its escaped, percent and doubled forms taken out, in any letter case."""
    return TOKEN_FORMS.sub("", line)


LONG_TOKEN = re.compile(r"[A-Za-z0-9+_=-]{32,}")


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
            for token in LONG_TOKEN.findall(token_free(seen) if path.name in TOKEN_FORM_FILES else seen):
                if re.search(r"[a-z]", token) and re.search(r"[A-Z]", token) and re.search(r"\d", token):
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


# The flows that workflow_flow.py builds, which are the flows Windmill runs (#148 part 9): the rules below read these, not a
# hand-written flow.
BUILT_FILES = {"morning-check": ROOT / "workflows" / "morning-check.json", "oncall": ROOT / "workflows" / "oncall.json",
               "effect": WINDMILL / "tests" / "effect_flow.json"}


def built_flow(name):
    builder = load(WINDMILL / "workflow_flow.py", "workflow_flow_for_rules")
    return builder.build(json.loads(BUILT_FILES[name].read_text(encoding="utf-8")))


def built_plant(name, change):
    flow = built_flow(name)
    change(flow)
    return flow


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
    def test_every_check_passes_on_the_flow(self):
        for check in CHECKS:
            with self.subTest(check=check.__name__):
                self.assertEqual(check(FLOW), [])

    def test_the_flow_runs_every_step_of_the_runner_that_the_n8n_wiring_runs_and_each_one_is_in_steps_json(self):
        windmill = {step_of(p[0]["module"]) for p in modules_of(FLOW).values()} - {None}
        n8n = {n8n_step(n) for n in N8N["nodes"] if n["type"] == HTTP}
        self.assertEqual(windmill, n8n)
        self.assertTrue(windmill <= set(STEPS), windmill - set(STEPS))

    def test_the_steps_of_every_built_flow_are_in_steps_json(self):
        for name in BUILT_FILES:
            with self.subTest(flow=name):
                flow = built_flow(name)
                self.assertEqual(step_problems(flow), [])
                self.assertTrue({step_of(p[0]["module"]) for p in modules_of(flow).values()} - {None} <= set(STEPS))

    def test_the_flow_calls_every_tool_of_lite_that_the_n8n_wiring_calls(self):
        windmill = sorted(tool_of(p[0]["module"]) for p in modules_of(FLOW).values() if tool_of(p[0]["module"]))
        n8n = sorted(n["parameters"]["tool"]["value"] for n in N8N["nodes"] if n["type"] == MCP)
        self.assertEqual(windmill, n8n)

    def test_the_gate_result_pairs_each_server_with_the_gate_of_its_own_pass(self):
        fields = dict(top_level_fields(transforms(module(FLOW, "gate_result"))["value"]["expr"]))
        self.assertEqual(fields, {"server": "flow_input.iter.value.server", "gate": "results.gate.output ?? results.gate"})

    def test_the_fix_test_gets_the_entry_of_its_own_pass_as_it_is(self):
        self.assertEqual(transforms(module(FLOW, "fix_test"))["body"]["expr"], "flow_input.iter.value")
        self.assertEqual(module(FLOW, "loop_approved")["value"]["iterator"]["expr"], "results.decide.output.approved")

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
        used = {inline_file(p[0]["module"]) for p in modules_of(FLOW).values()} - {None}
        # The scripts that only the flow built from the workflow file runs (workflow_flow.py, part 6a of #148) sit beside the
        # hand flow's: each one must be run by the built flow, so a script that nothing runs is still found.
        builder = load(WINDMILL / "workflow_flow.py", "workflow_flow_for_scripts")
        built = builder.build(json.loads((ROOT / "workflows" / "morning-check.json").read_text(encoding="utf-8")))
        used |= {inline_file(m) for m in built_modules(built["value"]["modules"])} - {None}
        # part 8b of #148: the effect, on_false end and the effect's scripts are run by the flow of a file that has them
        built = builder.build(json.loads((WINDMILL / "tests" / "effect_flow.json").read_text(encoding="utf-8")))
        used |= {inline_file(m) for m in built_modules(built["value"]["modules"])} - {None}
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


def n8n_param(name, key, value):
    """A copy of the n8n node `name` with one parameter set to value."""
    node = copy.deepcopy(N8N_NODES[name])
    node["parameters"][key] = value
    return node


# Each n8n plant is one change of a node of the n8n loop of the wait, and the check named with it must find it on the flow as
# it is: the two engines no longer do the same, or no longer differ for the reason the test names.
N8N_PLANTS = [
    ("n8n's Resume? on the status of check-resume", "Resume?", lambda: (lambda n: n["parameters"]["conditions"]["conditions"][0].update(
        leftValue="={{ $json.output?.status === 'ok' }}") or n)(copy.deepcopy(N8N_NODES["Resume?"])), resume_loop_problems),
    ("n8n's refused answer without the error text of a failed call", "Answer the approver, refused", lambda: n8n_param(
        "Answer the approver, refused", "responseBody", N8N_NODES["Answer the approver, refused"]["parameters"]["responseBody"].replace(
            "[$json.error ?? 'approval-check-resume gave no answer']", "[]")), resume_loop_problems),
    ("n8n's Wait that ends at the expires_at of a request", "Wait for approval", lambda: n8n_param(
        "Wait for approval", "maxDateAndTime", "={{ $('Build approvals').first().json.output.requests[0].request.expires_at }}"),
     approval_problems),
    ("n8n's Wait that ends after a time interval", "Wait for approval", lambda: n8n_param(
        "Wait for approval", "limitType", "afterTimeInterval"), approval_problems),
    ("n8n's Wait that answers at once", "Wait for approval", lambda: n8n_param("Wait for approval", "responseMode", "onReceived"),
     approval_problems),
    ("n8n's Wait that checks no token", "Wait for approval", lambda: n8n_param("Wait for approval", "incomingAuthentication", "none"),
     approval_problems),
    ("n8n's Check resume that sends no body (#521)", "Check resume", lambda: n8n_param("Check resume", "jsonBody", N8N_NODES[
        "Check resume"]["parameters"]["jsonBody"].replace("body: $json.body ?? null, ", "")), call_problems),
    ("n8n's Check resume that sends no authorization", "Check resume", lambda: n8n_param("Check resume", "jsonBody", N8N_NODES[
        "Check resume"]["parameters"]["jsonBody"].replace("authorization: $json.headers.authorization ?? null, ", "")), call_problems),
]


class Plants(unittest.TestCase):
    def test_each_planted_defect_fails_its_check(self):
        saved = dict(N8N_TO_WINDMILL)
        for name, change, check in PLANTS:
            with self.subTest(plant=name):
                try:
                    flow = plant(change)
                    self.assertNotEqual(check(flow), [], f"{check.__name__} did not find: {name}")
                finally:
                    N8N_TO_WINDMILL.clear()
                    N8N_TO_WINDMILL.update(saved)

    def test_each_planted_n8n_defect_of_the_wait_loop_fails_its_check(self):
        for name, node, change, check in N8N_PLANTS:
            with self.subTest(plant=name):
                self.assertEqual(check(FLOW), [])
                with mock.patch.dict(N8N_NODES, {node: change()}):
                    self.assertNotEqual(check(FLOW), [], f"{check.__name__} did not find: {name}")
                self.assertEqual(check(FLOW), [])

    def test_each_planted_defect_fails_its_check_on_the_built_flow(self):
        for name, change, check in BUILT_RULE_PLANTS:
            with self.subTest(plant=name):
                self.assertEqual(check(built_flow("morning-check")), [])
                self.assertNotEqual(check(built_plant("morning-check", change)), [], f"{name} was not found")

    def test_a_suspending_module_in_a_flow_with_no_wait_fails(self):
        self.assertEqual(wait_problems(built_flow("effect"), False), [])
        self.assertNotEqual(wait_problems(built_plant("effect", lambda f: add_suspend(f, "window")), False), [])

    def test_a_schedule_that_is_switched_on_or_at_another_hour_fails(self):
        self.assertNotEqual(schedule_problems(None, dict(SCHEDULE, enabled=True)), [])
        self.assertNotEqual(schedule_problems(None, dict(SCHEDULE, schedule="0 0 6 * * *")), [])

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


# (what is wrong with the plants files, the numbers in their names, the count of parts): each must be named by plant_part_problems.
PLANT_PART_PLANTS = [
    ("a part has no file", [1, 3], 3),
    ("the last part has no file after PLANT_PARTS grew", [1, 2, 3], 4),
    ("a file stays after PLANT_PARTS shrank", [1, 2, 3], 2),
    ("a copy of a part keeps its number", [1, 2, 2, 3], 3),
    ("a file of part 0", [0, 1, 2, 3], 3),
    ("there are no plants files", [], 3),
]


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
        ran = [plant for k in range(1, PLANT_PARTS + 1)
               for plant in plants_of_part(HERE / f"test_morning_check_flow_push_plants_{k}.py")]
        self.assertEqual(len(ran), len(PUSH_PLANTS))
        self.assertEqual(sorted(map(id, ran)), sorted(map(id, PUSH_PLANTS)))
        self.assertEqual(plants_of_part(HERE / "test_morning_check_flow_push_plants_x.py"), [])


@unittest.skipUnless(shutil.which("node"), "Node.js runs the expressions of the flow in these tests, and it is not on PATH")
class FinishStatus(unittest.TestCase):
    """#418: the end status that the flow sends to the run ledger, read from the call that "Report written?" makes for each
    answer of "Write report" in FINISH_CASES. Three plants of PLANTS change "Finish run" or "Finish run, failed", and each
    must fail this check."""

    def test_finish_run_sends_succeeded_only_for_findings_complete_true_and_a_failed_write_still_sends_failed(self):
        self.assertEqual(finish_status_problems(FLOW), [])
        self.assertEqual({status for _, _, status in FINISH_CASES}, {"succeeded", "incomplete", "failed"})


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
