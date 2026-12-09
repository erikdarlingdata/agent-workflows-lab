"""Test of list_servers.py (morning-check-list-servers, #168): every case in cases/list_servers, the rules a case cannot show,
the parity rows against the wirings (n8n and Windmill on the nights of engines/lite-replay, LangGraph on lab-night-1 in test_offline.py), and a planted defect for each rule.

    python engines/morning-check/tests/test_list_servers.py

The parity rows read each wiring's own text, not a copy of it: the expressions of the n8n workflow and of the Windmill flow
run under node (a test that finds no node skips, and prints the skip), and LangGraph's row is in
engines/langgraph/tests/test_offline.py, where the graph reads the same night over MCP.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import casebase as cb

sys.path.insert(0, str(cb.MC))
import list_servers  # noqa: E402
import mc_common  # noqa: E402

CONFIG = mc_common.load_config()
ROOT = cb.MC.parents[1]
NIGHTS = ROOT / "engines" / "lite-replay" / "nights"
N8N = json.loads((ROOT / "engines" / "n8n" / "workflows" / "morning-check.json").read_text(encoding="utf-8"))
FLOW = json.loads((ROOT / "engines" / "windmill" / "f" / "lab" / "morning_check.flow" / "flow.json").read_text(encoding="utf-8"))
NODE = shutil.which("node")
TOKEN = "test-lite-token-168"


def case_of(stem):
    return cb.load(cb.MC / "cases" / "list_servers" / f"{stem}.json")


def problem_of(module, stem):
    """What differs from the expectation of the case `stem` in the output of `module` (list_servers or a planted copy), or None.
    A module that raises on the input has a problem too."""
    case = case_of(stem)
    try:
        return cb.mismatch(case["expect"], module.run(case["input"], {**CONFIG, **case.get("config", {})}))
    except Exception as e:
        return f"raised {e.__class__.__name__}"


def list_servers_path():
    return cb.MC / "list_servers.py"


def command_line_with_token(script):
    """(exit code, output) of `script` (list_servers.py or a copy of it) as the runner starts it, with a token command that gives
    TOKEN and a Lite message that holds it. A copy in another folder finds the steps through PYTHONPATH."""
    doc = {"list": {"status": "error", "message": f"bad key {TOKEN}"}, "collectors": ["deadlocks"]}
    with tempfile.TemporaryDirectory() as tmp:
        config = cb.runner_config(tmp, [sys.executable, "-c", f"print({TOKEN!r})"])
        env = dict(os.environ, STEP_RUNNER_CONFIG=str(config), PYTHONPATH=str(cb.MC))
        r = subprocess.run([sys.executable, str(script)], input=json.dumps(doc).encode("utf-8"), capture_output=True,
                           cwd=str(ROOT), env=env)
    return r.returncode, json.loads(r.stdout.decode("utf-8"))


class Cases(unittest.TestCase):
    def test_the_folder_holds_the_cases(self):
        self.assertGreaterEqual(len(cb.cases("list_servers")), 15)

    def test_each_case_gets_its_result(self):
        for path in cb.cases("list_servers"):
            with self.subTest(case=path.stem):
                case = cb.load(path)
                out = list_servers.run(case["input"], {**CONFIG, **case.get("config", {})})
                self.assertIsNone(cb.mismatch(case["expect"], out), case["description"])


class Rules(unittest.TestCase):
    def test_the_collectors_default_to_the_config_and_the_rows_follow_them(self):
        out = list_servers.run({"list": {"servers": [{"server_name": "test-a"}, {"server_name": "test-b"}]}}, CONFIG)
        wanted = CONFIG["expected_collectors"]
        self.assertEqual(out["status"], "ok")
        self.assertEqual([(r["server"], r["collector"]) for r in out["rows"]],
                         [(s, c) for s in ("test-a", "test-b") for c in wanted])
        self.assertEqual([s["server"] for s in out["servers"]], ["test-a", "test-b"])

    def test_no_row_holds_a_list(self):
        out = list_servers.run({"list": {"servers": [{"server_name": "test-a"}]}, "collectors": ["a", "b"]}, CONFIG)
        for row in out["rows"]:
            self.assertEqual(sorted(row), ["collector", "display_name", "server"])
            self.assertTrue(all(not isinstance(v, (list, dict)) for v in row.values()))

    def test_each_word_of_lite_stays_and_each_other_word_is_error(self):
        for word, status in (("unavailable", "unavailable"), ("not_collected", "not_collected"), ("precondition", "precondition"),
                             ("error", "error"), ("invalid", "error"), ("refused", "error"), ("weird", "error")):
            with self.subTest(word=word):
                out = list_servers.run({"list": {"status": word, "message": "said"}, "collectors": ["deadlocks"]}, CONFIG)
                self.assertEqual((out["status"], out["continue"], out["servers"], out["rows"]), (status, False, [], []))
                self.assertIn(word, out["messages"][0])

    def test_the_forms_of_each_engine_give_one_output(self):
        answer = {"servers": [{"server_name": "test-a", "display_name": "A"}]}
        outputs = [list_servers.run({"list": form(answer), "collectors": ["deadlocks"]}, CONFIG) for _, form in cb.ENGINE_FORMS]
        outputs.append(list_servers.run({"list": json.dumps(answer), "collectors": ["deadlocks"]}, CONFIG))
        self.assertTrue(all(o == outputs[0] for o in outputs))
        self.assertEqual(outputs[0]["status"], "ok")

    def test_the_token_is_hidden_in_lites_message_and_a_token_that_cannot_be_read_hides_the_text(self):
        doc = {"list": {"status": "error", "message": f"bad key {TOKEN}"}, "collectors": ["deadlocks"]}
        out = list_servers.run(doc, CONFIG, token_reader=lambda: TOKEN)
        self.assertEqual(out["messages"], ["list_servers answered error: bad key [hidden]"])
        self.assertEqual(cb.leaks(out, TOKEN), [])

        def broken():
            raise RuntimeError("no token command")
        out = list_servers.run(doc, CONFIG, token_reader=broken)
        self.assertEqual(out["status"], "error")
        self.assertIn(mc_common.NOT_SHOWN, out["messages"][0])
        self.assertEqual(len(out["messages"]), 2)

    def test_a_message_of_lite_is_cut_at_200_characters(self):
        out = list_servers.run({"list": {"status": "error", "message": "x" * 300}, "collectors": ["deadlocks"]}, CONFIG)
        self.assertEqual(out["messages"], ["list_servers answered error: " + "x" * 200])

    def test_the_command_line_hides_the_token_of_the_token_command(self):
        code, out = command_line_with_token(list_servers_path())
        self.assertEqual((code, out["status"]), (1, "error"))
        self.assertEqual(out["messages"], ["list_servers answered error: bad key [hidden]"])
        self.assertEqual(cb.leaks(out, TOKEN), [])

    def test_a_command_line_that_reads_no_token_would_leak_it(self):
        # The command line passes lite_to_gate.runner_token as the token reader. A copy of the file without it shows the token,
        # so the test above is the one that catches the line being dropped.
        source = list_servers_path().read_text(encoding="utf-8")
        old = "token_reader=lite_to_gate.runner_token"
        self.assertEqual(source.count(old), 1)
        with tempfile.TemporaryDirectory() as tmp:
            copy = Path(tmp) / "list_servers.py"
            copy.write_text(source.replace(old, "token_reader=None"), encoding="utf-8")
            code, out = command_line_with_token(copy)
        self.assertNotEqual(cb.leaks(out, TOKEN), [])

    def test_the_command_line_exits_1_on_a_stop_and_0_otherwise(self):
        code, out = cb.run_command_line("list_servers.py", {"list": {"servers": []}})
        self.assertEqual((code, out["status"]), (1, "empty"))
        code, out = cb.run_command_line("list_servers.py", {"list": {"servers": [{"server_name": "test-a"}]}})
        self.assertEqual((code, out["status"], len(out["rows"])), (0, "ok", len(CONFIG["expected_collectors"])))


def js(expr, **variables):
    """The value of a JavaScript expression of a wiring, under node, with the variables named. None for undefined."""
    script = ("const d = JSON.parse(require('fs').readFileSync(0, 'utf8'));"
              "const f = new Function(...Object.keys(d.vars), 'return (' + d.expr + ');');"
              "console.log(JSON.stringify(f(...Object.values(d.vars)) ?? null));")
    r = subprocess.run([NODE, "-e", script], input=json.dumps({"expr": expr, "vars": variables}).encode(), capture_output=True)
    if r.returncode != 0:
        raise AssertionError(r.stderr.decode("utf-8", "replace")[-300:])
    return json.loads(r.stdout.decode("utf-8"))


def find(node, key, value):
    """The first object under `node` (a parsed JSON file) whose `key` is `value`."""
    if isinstance(node, dict):
        if node.get(key) == value:
            return node
        node = list(node.values())
    if isinstance(node, list):
        for item in node:
            found = find(item, key, value)
            if found is not None:
                return found
    return None


def night_list(night):
    """The answer of list_servers that the replay of the night gives."""
    return json.loads((NIGHTS / night / "list_servers.json").read_text(encoding="utf-8"))["_"]


def pairs(servers):
    return [(s["server"], s["display_name"]) for s in servers]


def n8n_servers(answer):
    """The servers that the n8n workflow reads from the answer: "Servers listed?" must say yes, "Servers" splits the field it
    names, and "Server rows" reads server and display_name of each item (n8n gives the text block with its text read as JSON)."""
    node = {n["name"]: n["parameters"] for n in N8N["nodes"]}
    item = {"content": [{"type": "text", "text": answer}]}
    condition = node["Servers listed?"]["conditions"]["conditions"][0]["leftValue"]
    assert condition.startswith("={{ ") and condition.endswith(" }}"), condition
    if js(condition[4:-3], **{"$json": item}) is not True:
        return None
    assert node["Servers"]["fieldToSplitOut"] == "content[0].text.servers"
    rows = item["content"][0]["text"]["servers"]
    wanted = {a["name"]: a["value"] for a in node["Server rows"]["assignments"]["assignments"]}
    assert wanted["server"] == "={{ $json.server_name }}" and wanted["display_name"] == "={{ $json.display_name }}"
    return [(js(wanted["server"][4:-3], **{"$json": r}), js(wanted["display_name"][4:-3], **{"$json": r})) for r in rows]


def windmill_servers(answer):
    """The servers that the Windmill flow reads: the condition of "servers_listed" and the expression of "server_rows"."""
    results = {"list_servers": {"content": [{"type": "text", "text": answer}]}, "settings": {"collectors": ["deadlocks"]}}
    branch = find(FLOW, "id", "servers_listed")["value"]["branches"][0]
    if js(branch["expr"], results=results) is not True:
        return None
    expr = find(branch, "id", "server_rows")["value"]["input_transforms"]["value"]["expr"]
    return [(r["server"], r["display_name"]) for r in js(expr, results=results)]


@unittest.skipIf(NODE is None, "node is not on the PATH, so the expressions of the n8n workflow and the Windmill flow cannot run")
class Parity(unittest.TestCase):
    """The server list of the step equals what each wiring parses today, on each night of the replay (#148 part 2a)."""

    def nights(self):
        found = sorted(p.name for p in NIGHTS.iterdir() if (p / "list_servers.json").is_file())
        self.assertGreaterEqual(len(found), 2)
        return found

    def test_the_step_and_the_n8n_workflow_read_the_same_servers_on_each_night(self):
        for night in self.nights():
            with self.subTest(night=night):
                out = list_servers.run({"list": night_list(night), "collectors": ["deadlocks"]}, CONFIG)
                self.assertEqual(out["status"], "ok")
                self.assertEqual(pairs(out["servers"]), n8n_servers(night_list(night)))

    def test_the_step_and_the_windmill_flow_read_the_same_servers_on_each_night(self):
        for night in self.nights():
            with self.subTest(night=night):
                out = list_servers.run({"list": night_list(night), "collectors": ["deadlocks"]}, CONFIG)
                self.assertEqual(pairs(out["servers"]), windmill_servers(night_list(night)))

    def test_the_rows_of_each_night_are_the_servers_times_the_collectors(self):
        for night in self.nights():
            with self.subTest(night=night):
                names = [s["server_name"] for s in night_list(night)["servers"]]
                out = list_servers.run({"list": night_list(night)}, CONFIG)
                self.assertEqual([(r["server"], r["collector"]) for r in out["rows"]],
                                 [(s, c) for s in names for c in CONFIG["expected_collectors"]])

    def test_a_wiring_that_read_another_list_would_differ(self):
        # The row reads what it compares: a night with one server fewer is not the list of the wiring.
        night = self.nights()[0]
        answer = night_list(night)
        fewer = {**answer, "servers": answer["servers"][:-1]}
        out = list_servers.run({"list": fewer, "collectors": ["deadlocks"]}, CONFIG)
        self.assertNotEqual(pairs(out["servers"]), n8n_servers(answer))
        self.assertNotEqual(pairs(out["servers"]), windmill_servers(answer))


# Each plant: what it breaks, the text it replaces in list_servers.py, the text that stands in, and the check that must fail:
# a case of cases/list_servers (by its file name) or a function of the module that finds a problem.
def token_problem(module):
    out = module.run({"list": {"status": "error", "message": f"bad key {TOKEN}"}, "collectors": ["deadlocks"]}, CONFIG,
                     token_reader=lambda: TOKEN)
    return cb.leaks(out, TOKEN) or None


def cut_problem(module):
    out = module.run({"list": {"status": "error", "message": "x" * 300}, "collectors": ["deadlocks"]}, CONFIG)
    return None if out["messages"] == ["list_servers answered error: " + "x" * 200] else out["messages"]


PLANTS = [
    ("the servers come in reverse", "for row in payload[\"servers\"]:", "for row in reversed(payload[\"servers\"]):",
     "a-list-gives-the-servers-in-lites-order"),
    ("the flat rows go collector by collector", "rows = [{**s, \"collector\": c} for s in servers for c in collectors]",
     "rows = [{**s, \"collector\": c} for c in collectors for s in servers]", "two-servers-and-two-collectors-give-four-flat-rows"),
    ("an empty list is ok", "return stop(\"empty\", [NO_SERVERS] + token_messages)", "return stop(\"ok\", [NO_SERVERS] + token_messages)",
     "an-empty-list-is-empty-and-stops"),
    ("a stop continues", "return {\"status\": status, \"continue\": False, \"servers\": [], \"rows\": [], \"messages\": messages}",
     "return {\"status\": status, \"continue\": True, \"servers\": [], \"rows\": [], \"messages\": messages}",
     "a-failed-read-keeps-lites-word"),
    ("Lite's refusal words are passed on", "status = word if word in mc.WORST_FIRST else \"error\"", "status = word",
     "a-refused-read-is-an-error"),
    ("a blank name passes", " or not name.strip()", "", "a-row-with-a-blank-name-stops-the-whole-list"),
    ("a row that is not an object is skipped", "name = row.get(\"server_name\") if isinstance(row, dict) else None",
     "name = row.get(\"server_name\") if isinstance(row, dict) else \"skipped\"", "a-row-that-is-not-an-object-stops-the-whole-list"),
    ("a display name that is not text is passed on", "display if isinstance(display, str) else None", "display",
     "a-display-name-that-is-not-text-is-null"),
    ("a list that is not a list is read as empty", "mc.classify(doc[\"list\"], \"servers\", limit=200, token=token)",
     "mc.classify({**doc[\"list\"], \"servers\": doc[\"list\"].get(\"servers\") if isinstance(doc[\"list\"].get(\"servers\"), list) else []} "
     "if isinstance(doc[\"list\"], dict) and \"status\" not in doc[\"list\"] else doc[\"list\"], \"servers\", limit=200, token=token)",
     "an-answer-that-is-not-a-list-is-an-error"),
    ("the text block is not unwrapped", "word, payload = mc.classify(doc[\"list\"],", "word, payload = mc.classify(json.dumps(doc[\"list\"]),",
     "the-text-block-of-an-mcp-client-gives-the-same-list"),
    ("a missing list is not refused", "if \"list\" not in doc:", "if False:", "no-list-is-a-precondition"),
    ("empty collectors pass", "or not collectors or", "or", "collectors-that-are-not-names-are-a-precondition"),
    ("the token is not hidden", "limit=200, token=token)", "limit=200, token=\"\")", token_problem),
    ("the message of Lite is not cut", "limit=200, token=token)", "limit=None, token=token)", cut_problem),
    ("a server name that is not text passes", "not isinstance(name, str) or not name.strip()", "not str(name).strip()",
     "a-server-name-that-is-not-text-stops-the-whole-list"),
    ("collectors given as one string pass", "not isinstance(collectors, list) or", "", "collectors-given-as-one-string-are-a-precondition"),
    ("a precondition holds no servers key", "return stop(\"precondition\", [\"list is required\"])",
     "return {\"status\": \"precondition\", \"continue\": False, \"messages\": [\"list is required\"]}", "no-list-is-a-precondition"),
]


class PlantedDefects(unittest.TestCase):
    def test_each_planted_defect_fails_the_check_that_names_it(self):
        for description, old, new, check in PLANTS:
            with self.subTest(defect=description):
                plant = cb.planted("list_servers.py", old, new)
                plant.json = json
                if callable(check):
                    self.assertIsNone(check(list_servers), "the check fails without a defect")
                    self.assertIsNotNone(check(plant), f"the planted defect {description!r} passed its check")
                else:
                    self.assertIsNone(problem_of(list_servers, check), "the case fails without a defect")
                    self.assertIsNotNone(problem_of(plant, check), f"the planted defect {description!r} passed {check}")


if __name__ == "__main__":
    unittest.main()
